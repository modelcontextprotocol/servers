# Writes MathML out as linear text before a page is converted to Markdown, so
# that an equation keeps its meaning (#5859).
#
# markdownify, and readabilipy's pure-Python extractor, read a `<math>` element
# as ordinary markup: each layout element's children are run together, so
# `<mfrac><mn>17</mn><mn>64</mn></mfrac>` became "1764", a different number
# with nothing to show it changed (the pure-Python extractor dropped the
# equation altogether). Here each `<math>` element is replaced, in place, by
# the text a reader would type for it: `17/64`, `x^2`, `a_i`, `sqrt(2)`,
# `x^(1/3)`.
#
# Each element is rendered to its text together with whether it is a single
# token (one `<mi>`, `<mn>`, `<mo>` or `<mtext>`, possibly inside wrappers
# such as `<mrow>` with nothing else in them). The layout elements whose
# children are not read side by side are written out with an operator
# (fractions, scripts, roots, under- and overscripts), and any operand of
# theirs that is not a single number, name or character is parenthesised, so
# `(a+b)/2`, `1/(a−b)` and `(2x)^2` are not misread. Every other element is
# its children's text in order, so `<mo>=</mo>` stays "=", and a space goes
# only where two pieces that are not both single tokens would run together
# (`2 1/3`, not `21/3`), however deeply a fraction is wrapped. Annotations
# (`<annotation>`, `<annotation-xml>`, such as a LaTeX source in
# `<semantics>`) are dropped: the presentation markup is what the page shows.
# A token element's text is read whole, markup inside it included, and an
# `<mtext>` keeps a space at its edges (`x if y`). An equation gets a space
# between it and the nearest visible neighbour it would otherwise run into
# (two display equations `1/2` and `1/4`, or a number before one), however
# much empty markup lies between them.

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple

from bs4 import BeautifulSoup, Comment, Tag
from bs4.element import PageElement

# A token that needs no parentheses as an operand: a number or a name
# (letters, digits and dots, in any script), or any single character.
# Anything else, an operator such as `+` or the MathML minus `−` included, is
# parenthesised.
_ATOM = re.compile(r"[\w.]+|.")
_ANNOTATIONS = frozenset({"annotation", "annotation-xml"})
# The token elements: their text is read whole, whatever markup it holds.
_TOKENS = frozenset({"mi", "mn", "mo", "mtext", "ms"})
# The characters at a boundary between two pieces that would run together.
_JOINS = re.compile(r"[\w.()]")


class _Rendered(NamedTuple):
    text: str
    # A single token element, so its text is all one operand.
    token: bool


def _operand(part: _Rendered) -> str:
    """``part`` as an operand of a fraction, script or root."""
    if part.token and _ATOM.fullmatch(part.text):
        return part.text
    return f"({part.text})"


def _join(parts: list[_Rendered]) -> _Rendered:
    """``parts`` run together, as a row reads, with a space wherever two
    pieces that are not both single tokens would merge (`2 1/3`, `1/2 1/4`),
    never between tokens (`P(A)=17/64`, `2x`)."""
    parts = [p for p in parts if p.text]
    out = ""
    for i, part in enumerate(parts):
        if (
            i
            and not (part.token and parts[i - 1].token)
            and _JOINS.match(out[-1])
            and _JOINS.match(part.text[0])
        ):
            out += " "
        out += part.text
    return _Rendered(out, len(parts) == 1 and parts[0].token)


def _render(node: Tag) -> _Rendered:
    """The MathML element ``node`` as linear text."""
    name = node.name
    if name in _ANNOTATIONS:
        return _Rendered("", False)
    if name in _TOKENS:
        # A token's text, even when it holds HTML formatting (`for <b>all</b>
        # x`). Whitespace runs collapse to one space; `<mtext>` keeps a space
        # at its edges (`x if y`, often written with no-break spaces), the
        # others none.
        text = re.sub(r"\s+", " ", node.get_text())
        return _Rendered(text if name == "mtext" else text.strip(), True)
    # Text between child elements is ignored, as MathML layout ignores it.
    parts = [_render(child) for child in node.children if isinstance(child, Tag)]
    o = [_operand(p) for p in parts]
    # A layout element with too few children is malformed: read as a row.
    if name == "mfrac" and len(o) >= 2:
        return _Rendered(f"{o[0]}/{o[1]}", False)
    if name in ("msup", "mover") and len(o) >= 2:
        return _Rendered(f"{o[0]}^{o[1]}", False)
    if name in ("msub", "munder") and len(o) >= 2:
        return _Rendered(f"{o[0]}_{o[1]}", False)
    if name in ("msubsup", "munderover") and len(o) >= 3:
        return _Rendered(f"{o[0]}_{o[1]}^{o[2]}", False)
    if name == "msqrt":
        return _Rendered(f"sqrt({_join(parts).text})", False)
    if name == "mroot" and len(o) >= 2:
        return _Rendered(f"{o[0]}^(1/{o[1]})", False)
    if name == "semantics" and parts:
        return parts[0]
    if parts:
        return _join(parts)
    # Any other element with no child elements: its text, as a token.
    return _Rendered(" ".join(node.get_text().split()), True)


def linearize_math(soup: BeautifulSoup) -> None:
    """Replace each `<math>` element in ``soup`` with its linear text."""
    for math in soup.find_all("math"):
        # A `<math>` inside another is written out as part of the outer one.
        if math.find_parent("math") is None:
            text = _render(math).text
            # Two equations side by side (`1/2` then `1/4`), or a number and
            # an equation, would run together: keep a space between them.
            if text and _merges(_edge(math.previous_siblings, -1), text[0]):
                text = " " + text
            if text and _merges(text[-1], _edge(math.next_siblings, 0)):
                text += " "
            math.replace_with(text)


def _edge(siblings: Iterable[PageElement], index: int) -> str:
    """The first (``index`` 0) or last (-1) character of the nearest sibling
    with visible text, looking past empty elements and comments; "" when
    there is none."""
    for node in siblings:
        if isinstance(node, Comment):
            continue
        text = node.get_text() if isinstance(node, Tag) else str(node)
        if text:
            return text[index]
    return ""


def _merges(left: str, right: str) -> bool:
    """Whether text ending in ``left`` runs into text starting with ``right``
    (digits, letters, brackets; a full stop after an equation does not)."""
    return bool(
        left and right and re.match(r"[\w)]", left) and re.match(r"[\w(]", right)
    )


def linearize_math_html(html: str) -> str:
    """``html`` with each `<math>` element replaced by its linear text; the
    page unchanged when it has no MathML."""
    if "<math" not in html.lower():
        return html
    soup = BeautifulSoup(html, "html.parser")
    linearize_math(soup)
    return str(soup)
