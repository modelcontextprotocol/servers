"""Tests for MathML in the fetch tool's Markdown (#5859).

markdownify ran a ``<math>`` element's children together, so the fraction
``<mfrac><mn>17</mn><mn>64</mn></mfrac>`` came back as "1764", and the
pure-Python extractor dropped the equation altogether. ``mathml`` now writes
each ``<math>`` element out as linear text first. The protocol-level tests
drive the real server with the issue's page on both extractor paths; the unit
tests pin each layout element's form.
"""

from __future__ import annotations

import httpx
import pytest
from bs4 import BeautifulSoup
from mcp import ClientSession
from mcp.types import CallToolResult

from mcp_server_fetch.mathml import linearize_math, linearize_math_html

from .harness import FakeWeb, connect

PAGE = "https://example.com/probability"
ROBOTS = "https://example.com/robots.txt"

# The page from #5859.
ISSUE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>A finite probability exercise</title></head><body><main><article>
<h1>A finite probability exercise</h1>
<p>A simulation puts equally likely numbered cards in a bag. The experiment
labels an event A. The following exact probability is the course's result.</p>
<p>The supplied fraction is the value to use when calculating how often A
should occur in a long series of independent draws with replacement.</p>
<p><math xmlns="http://www.w3.org/1998/Math/MathML" display="block"><mrow>
<mi>P</mi><mo>(</mo><mi>A</mi><mo>)</mo><mo>=</mo><mfrac><mn>17</mn><mn>64</mn></mfrac>
</mrow></math></p>
<h2>Practice</h2><p>Use the displayed probability to find the expected count
of A in 128 independent draws. Explain the distinction between the expected
count and a guaranteed count. Keep the exact fraction in the worked example.</p>
</article></main></body></html>"""


def text_of(result: CallToolResult) -> str:
    assert not result.is_error, result
    data = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    return data["content"][0]["text"]


async def fetch(web: FakeWeb, **arguments: object) -> str:
    web.add(ROBOTS, httpx.Response(404))
    web.add(
        PAGE,
        httpx.Response(200, text=ISSUE_PAGE, headers={"content-type": "text/html"}),
    )
    async with connect() as (session, _):
        assert isinstance(session, ClientSession)
        result = await session.call_tool(
            "fetch", {"url": PAGE, "max_length": 20000, **arguments}
        )
    return text_of(result)


@pytest.mark.usefixtures("node_readability", "private_tempdir")
async def test_readability_js_keeps_the_fraction(web: FakeWeb) -> None:
    text = await fetch(web)
    assert "P(A)=17/64" in text
    assert "1764" not in text


@pytest.mark.usefixtures("python_readability")
async def test_pure_python_extractor_keeps_the_fraction(web: FakeWeb) -> None:
    text = await fetch(web)
    assert "P(A)=17/64" in text
    assert "1764" not in text


@pytest.mark.usefixtures("python_readability")
async def test_raw_output_keeps_the_mathml(web: FakeWeb) -> None:
    text = await fetch(web, raw=True)
    assert "<mfrac><mn>17</mn><mn>64</mn></mfrac>" in text


def linear(mathml: str) -> str:
    soup = BeautifulSoup(f"<p>{mathml}</p>", "html.parser")
    linearize_math(soup)
    return soup.get_text()


@pytest.mark.parametrize(
    ("mathml", "expected"),
    [
        ("<math><mfrac><mn>17</mn><mn>64</mn></mfrac></math>", "17/64"),
        (
            (
                "<math><mfrac><mrow><mi>a</mi><mo>+</mo><mi>b</mi></mrow>"
                "<mn>2</mn></mfrac></math>"
            ),
            "(a+b)/2",
        ),
        ("<math><msup><mi>x</mi><mn>2</mn></msup></math>", "x^2"),
        (
            "<math><msup><mi>e</mi><mrow><mo>-</mo><mi>x</mi></mrow></msup></math>",
            "e^(-x)",
        ),
        ("<math><msub><mi>a</mi><mi>i</mi></msub></math>", "a_i"),
        ("<math><msub><mi>a</mi><mn>1.5</mn></msub></math>", "a_1.5"),
        (
            "<math><mfrac><mrow><mi>x</mi><mi>y</mi></mrow><mi>π</mi></mfrac></math>",
            "(xy)/π",
        ),
        (
            "<math><msubsup><mi>x</mi><mi>i</mi><mn>2</mn></msubsup></math>",
            "x_i^2",
        ),
        ("<math><munder><mo>lim</mo><mi>n</mi></munder></math>", "lim_n"),
        ("<math><mover><mi>x</mi><mo>¯</mo></mover></math>", "x^¯"),
        (
            "<math><munderover><mo>∑</mo><mi>i</mi><mi>n</mi></munderover></math>",
            "∑_i^n",
        ),
        ("<math><msqrt><mn>2</mn></msqrt></math>", "sqrt(2)"),
        # A fraction with no line is a stacked pair, not a division.
        (
            (
                '<math><mrow><mo>(</mo><mfrac linethickness="0"><mn>5</mn><mn>2</mn>'
                "</mfrac><mo>)</mo></mrow></math>"
            ),
            "( 5 atop 2 )",
        ),
        (
            '<math><mfrac linethickness="0.0em"><mn>5</mn><mn>2</mn></mfrac></math>',
            "5 atop 2",
        ),
        (
            '<math><mfrac linethickness="0.1em"><mn>5</mn><mn>2</mn></mfrac></math>',
            "5/2",
        ),
        (
            '<math><mfrac linethickness="thin"><mn>5</mn><mn>2</mn></mfrac></math>',
            "5/2",
        ),
        # A denominator with the MathML minus or times sign is grouped.
        (
            (
                "<math><mfrac><mn>1</mn><mrow><mi>a</mi><mo>−</mo><mi>b</mi></mrow>"
                "</mfrac></math>"
            ),
            "1/(a−b)",
        ),
        (
            (
                "<math><mfrac><mrow><mn>2</mn><mo>×</mo><mn>3</mn></mrow><mn>4</mn>"
                "</mfrac></math>"
            ),
            "(2×3)/4",
        ),
        # A layout element never runs into its neighbour's digits.
        (
            "<math><mrow><mn>2</mn><mfrac><mn>1</mn><mn>3</mn></mfrac></mrow></math>",
            "2 1/3",
        ),
        (
            (
                "<math><mrow><mfrac><mn>1</mn><mn>2</mn></mfrac>"
                "<mfrac><mn>1</mn><mn>4</mn></mfrac></mrow></math>"
            ),
            "1/2 1/4",
        ),
        (
            "<math><mrow><msup><mi>x</mi><mn>2</mn></msup><mi>y</mi></mrow></math>",
            "x^2 y",
        ),
        # Wrapped in a row or <semantics>, a fraction still stays apart.
        (
            (
                "<math><mrow><mn>2</mn><mrow><mfrac><mn>1</mn><mn>3</mn></mfrac>"
                "</mrow></mrow></math>"
            ),
            "2 1/3",
        ),
        (
            (
                "<math><mrow><mrow><mfrac><mn>1</mn><mn>2</mn></mfrac></mrow>"
                "<semantics><mfrac><mn>1</mn><mn>4</mn></mfrac></semantics></mrow></math>"
            ),
            "1/2 1/4",
        ),
        # A square root's radicand is a row too.
        (
            "<math><msqrt><mn>2</mn><mfrac><mn>1</mn><mn>3</mn></mfrac></msqrt></math>",
            "sqrt(2 1/3)",
        ),
        # A compound base is grouped, though its text is all letters and digits.
        (
            "<math><msup><mrow><mn>2</mn><mi>x</mi></mrow><mn>2</mn></msup></math>",
            "(2x)^2",
        ),
        ("<math><msup><mrow><mi>x</mi></mrow><mn>2</mn></msup></math>", "x^2"),
        (
            "<math><msup><mfrac><mn>1</mn><mn>2</mn></mfrac><mn>2</mn></msup></math>",
            "(1/2)^2",
        ),
        # Tokens side by side are a product, as written.
        ("<math><mrow><mn>2</mn><mi>x</mi></mrow></math>", "2x"),
        # but operators sit next to it as before.
        (
            (
                "<math><mrow><mi>y</mi><mo>=</mo><mfrac><mn>1</mn><mn>3</mn></mfrac>"
                "<mo>+</mo><mn>1</mn></mrow></math>"
            ),
            "y=1/3+1",
        ),
        (
            "<math><msqrt><mi>x</mi><mo>+</mo><mn>1</mn></msqrt></math>",
            "sqrt(x+1)",
        ),
        ("<math><mroot><mi>x</mi><mn>3</mn></mroot></math>", "x^(1/3)"),
        (
            (
                "<math><semantics><mfrac><mn>1</mn><mn>2</mn></mfrac>"
                '<annotation encoding="application/x-tex">\\frac{1}{2}</annotation>'
                "</semantics></math>"
            ),
            "1/2",
        ),
        (
            (
                "<math><mrow><annotation-xml>ignored</annotation-xml>"
                "<mn>3</mn></mrow></math>"
            ),
            "3",
        ),
        ("<math><mtext>if  and\n only if</mtext></math>", "if and only if"),
        # Spacing in <mtext> (no-break spaces included) keeps prose apart.
        (
            (
                "<math><mrow><mi>x</mi><mtext>\u00a0if\u00a0</mtext><mi>y</mi>"
                "<mo>&gt;</mo><mn>0</mn></mrow></math>"
            ),
            "x if y>0",
        ),
        # A token's text is kept whole, markup inside it included.
        ("<math><mtext>for <b>all</b> x</mtext></math>", "for all x"),
        # Other tokens lose padding.
        ("<math><mrow><mi> x </mi><mo> = </mo><mn> 1 </mn></mrow></math>", "x=1"),
        # Text between layout elements is not part of the formula.
        ("<math><mrow>stray<mn>1</mn></mrow></math>", "1"),
        # A malformed fraction (one child) is the text of what it has.
        ("<math><mfrac><mn>5</mn></mfrac></math>", "5"),
        # An empty <semantics> is empty.
        ("<math><semantics></semantics></math>", ""),
        # A <math> inside another is written out as part of the outer one.
        (
            "<math><mfrac><math><mn>1</mn></math><mn>2</mn></mfrac></math>",
            "1/2",
        ),
    ],
)
def test_linear_forms(mathml: str, expected: str) -> None:
    assert linear(mathml) == expected


def test_page_without_mathml_is_returned_unchanged() -> None:
    page = "<p>No  maths <b>here</b></p>"
    assert linearize_math_html(page) is page


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # Adjacent display equations stay apart.
        (
            (
                '<p><math display="block"><mfrac><mn>1</mn><mn>2</mn></mfrac></math>'
                '<math display="block"><mfrac><mn>1</mn><mn>4</mn></mfrac></math></p>'
            ),
            "1/2 1/4",
        ),
        # So do a number and an equation, either way round.
        ("<p>2<math><mfrac><mn>1</mn><mn>3</mn></mfrac></math></p>", "2 1/3"),
        ("<p><math><mn>1</mn></math><b>5</b></p>", "1 5"),
        # Punctuation and spaces around an equation are left as they are.
        ("<p>So <math><mn>1</mn></math>, then</p>", "So 1, then"),
        ("<p><math><mn>1</mn></math><!-- c --></p>", "1"),
        # Nor does an inline element around the equation or its neighbour,
        (
            "<p>2<span><math><mfrac><mn>1</mn><mn>3</mn></mfrac></math></span></p>",
            "2 1/3",
        ),
        (
            (
                "<p><em><math><mfrac><mn>1</mn><mn>2</mn></mfrac></math></em>"
                "<em><math><mfrac><mn>1</mn><mn>4</mn></mfrac></math></em></p>"
            ),
            "1/2 1/4",
        ),
        # while a block element ends the search.
        (
            "<div>2<p><math><mfrac><mn>1</mn><mn>3</mn></mfrac></math></p></div>",
            "21/3",
        ),
        # Empty markup or a comment between them does not hide a neighbour.
        (
            (
                "<p>2<span></span><!-- c --><math><mfrac><mn>1</mn><mn>3</mn></mfrac>"
                "</math></p>"
            ),
            "2 1/3",
        ),
        (
            (
                "<p><math><mfrac><mn>1</mn><mn>2</mn></mfrac></math><span></span>"
                "<math><mfrac><mn>1</mn><mn>4</mn></mfrac></math></p>"
            ),
            "1/2 1/4",
        ),
    ],
)
def test_equations_keep_apart_from_their_neighbours(html: str, expected: str) -> None:
    soup = BeautifulSoup(html, "html.parser")
    linearize_math(soup)
    assert soup.get_text() == expected


def test_page_with_mathml_has_it_written_out() -> None:
    page = "<p>Half is <math><mfrac><mn>1</mn><mn>2</mn></mfrac></math>.</p>"
    assert linearize_math_html(page) == "<p>Half is 1/2.</p>"
