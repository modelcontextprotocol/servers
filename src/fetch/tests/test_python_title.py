"""Tests for the page title on the pure-Python extraction path (#5885).

readabilipy's pure-Python extractor keeps the document's ``<title>`` in its
simplified tree as ``<title><p>…</p></title>``. The ``<p>`` tags were read as
text, so the Markdown opened with a raw ``<p>…</p>`` line above the page's
heading. These drive the real server through an MCP client with
``use_readability_js=False``, and compare whole results, so that a title that
is missing, repeated or carrying markup all fail.
"""

from __future__ import annotations

import httpx
import pytest

from .harness import FakeWeb, connect

PAGE = "https://example.com/page"
FAILED = "<error>Page failed to be simplified from HTML</error>"
TEXT = (
    "This page has enough words in its paragraph to count as the main content "
    "of the page for the extractor."
)


async def fetch(web: FakeWeb, html: str) -> str:
    """The Markdown the ``fetch`` tool returns for ``html``, without Node.js."""
    web.add(PAGE, httpx.Response(200, text=html, headers={"content-type": "text/html"}))
    async with connect(ignore_robots_txt=True, use_readability_js=False) as (
        session,
        _,
    ):
        result = await session.call_tool("fetch", {"url": PAGE})
    assert not result.is_error, result
    [content] = result.content
    assert content.type == "text"
    prefix = f"Contents of {PAGE}:\n"
    assert content.text.startswith(prefix)
    return content.text.removeprefix(prefix)


def page(head: str, body: str) -> str:
    return f"<!doctype html><html><head>{head}</head><body>{body}</body></html>"


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        pytest.param(
            page(
                "<title>Smoke page</title>",
                f"<article><h1>Smoke page</h1><p>{TEXT}</p></article>",
            ),
            f"# Smoke page\n\n{TEXT}",
            id="the issue's page",
        ),
        pytest.param(
            page("<title>Smoke page | Site</title>", f"<h1>Smoke page</h1><p>{TEXT}"),
            f"# Smoke page\n\n{TEXT}",
            id="the title adds the site's name",
        ),
        pytest.param(
            page("<title>A document title</title>", f"<h1>Other</h1><p>{TEXT}"),
            f"# A document title\n\n# Other\n\n{TEXT}",
            id="the title differs from the h1",
        ),
        pytest.param(
            page("<title>Smoke page</title>", f"<p>{TEXT}"),
            f"# Smoke page\n\n{TEXT}",
            id="no h1",
        ),
        pytest.param(
            page("<title>Rust</title>", f"<p>Rust is a language. {TEXT}"),
            f"# Rust\n\nRust is a language. {TEXT}",
            id="the first paragraph mentions the title",
        ),
        pytest.param(
            page(
                '<meta property="og:title" content="Social"><title>Doc</title>',
                f"<p>{TEXT}",
            ),
            f"# Social\n\n{TEXT}",
            id="og:title differs from the title",
        ),
        pytest.param(
            page(
                '<title id="t">Using &lt;T&gt; in R&amp;D &lt;/title&gt; __init__</title>',
                f"<p>{TEXT}",
            ),
            f"# Using \\<T\\> in R\\&D \\</title\\> \\_\\_init\\_\\_\n\n{TEXT}",
            id="escaped characters and an attribute",
        ),
        pytest.param(
            page("<title>First</title><title>Second</title>", f"<p>{TEXT}"),
            f"# First\n\n{TEXT}",
            id="two titles in the head",
        ),
        pytest.param(
            page("<title>Page</title>", f"<p>{TEXT}</p><title>Stray</title><p>End"),
            f"# Page\n\n{TEXT}\n\nStray\n\nEnd",
            id="a stray title in the body keeps its text",
        ),
        pytest.param(
            page(
                '<meta property="og:title" content="Page">',
                f"<title>Stray</title><title>Again</title><p>{TEXT}</p>"
                "<title>Last</title>",
            ),
            f"# Page\n\nStray\n\nAgain\n\n{TEXT}\n\nLast",
            id="titles in the body keep their text when the head has none",
        ),
        pytest.param(
            page("<title>Page</title>", f"<title>Stray</title><p>{TEXT}"),
            f"# Page\n\nStray\n\n{TEXT}",
            id="a title opening the body keeps its text",
        ),
        pytest.param(
            page(
                "<title>Page</title>",
                f"<p>{TEXT}</p><svg><title>Icon</title></svg><p>End",
            ),
            f"# Page\n\n{TEXT}\n\nEnd",
            id="an inline SVG goes with its title, as before",
        ),
    ],
)
async def test_title_is_returned_once_as_the_heading(
    web: FakeWeb, html: str, expected: str
) -> None:
    assert await fetch(web, html) == expected


@pytest.mark.parametrize(
    "body",
    [
        "",
        '<div id="root"></div>',
        '<noscript>Enable JavaScript.</noscript><div id="root"></div>',
    ],
)
async def test_page_with_only_a_title_fails_to_simplify(
    web: FakeWeb, body: str
) -> None:
    # A client-rendered page's shell. Its title used to come back as if it
    # were the content; the Readability.js path has always reported a failure.
    assert await fetch(web, page("<title>My App</title>", body)) == FAILED
