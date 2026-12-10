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
# The layout elements whose children are not read side by side are written
# out with an operator (fractions, scripts, roots, under- and overscripts);
# every other element, `<mrow>` and the token elements included, is the text
# of its children in order, so `<mo>=</mo>` stays "=", with a space only where
# a layout element would otherwise run into a neighbour (`2 1/3`, not `21/3`).
# An operand that is more than a single number, name or character is
# parenthesised, so `(a+b)/2` and `1/(a−b)` are not misread. Annotations (`<annotation>`, `<annotation-xml>`, such as a LaTeX
# source in `<semantics>`) are dropped: the presentation markup is what the
# page shows.

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

# An operand that needs no parentheses: a number or a name (letters, digits
# and dots, in any script), or any single character. Anything else, an
# operator such as `+` or the MathML minus `−` included, is parenthesised.
_ATOM = re.compile(r"[\w.]+|.")
_ANNOTATIONS = frozenset({"annotation", "annotation-xml"})
# The layout elements written out with an operator: run together with a
# neighbour, `2` and `1/3` would read as `21/3`.
_LAYOUT = frozenset(
    {
        "mfrac",
        "msup",
        "msub",
        "msubsup",
        "munder",
        "mover",
        "munderover",
        "msqrt",
        "mroot",
    }
)
# The characters at a boundary between two pieces that would run together.
_JOINS = re.compile(r"[\w.()]")


def _wrap(text: str) -> str:
    return text if _ATOM.fullmatch(text) else f"({text})"


def _children(tag: Tag) -> list[str]:
    """The text of each child element of ``tag``, in order (text between
    elements is ignored, as MathML layout elements ignore it)."""
    return [_text(child) for child in tag.children if isinstance(child, Tag)]


def _join(node: Tag, parts: list[str]) -> str:
    """``parts``, the text of ``node``'s child elements, run together, with a
    space wherever a layout element's text would merge with a neighbour's
    (`2 1/3`, `1/2 1/4`), never between plain tokens (`P(A)=17/64`)."""
    layout = [c.name in _LAYOUT for c in node.children if isinstance(c, Tag)]
    out = ""
    for i, part in enumerate(parts):
        if (
            i
            and out
            and part
            and (layout[i] or layout[i - 1])
            and _JOINS.match(out[-1])
            and _JOINS.match(part[0])
        ):
            out += " "
        out += part
    return out


def _text(node: Tag) -> str:
    """The MathML element ``node`` as linear text."""
    name = node.name
    if name in _ANNOTATIONS:
        return ""
    parts = _children(node)
    # A layout element with too few children is malformed: its text is used.
    if name == "mfrac" and len(parts) >= 2:
        return f"{_wrap(parts[0])}/{_wrap(parts[1])}"
    if name == "msup" and len(parts) >= 2:
        return f"{_wrap(parts[0])}^{_wrap(parts[1])}"
    if name == "msub" and len(parts) >= 2:
        return f"{_wrap(parts[0])}_{_wrap(parts[1])}"
    if name == "msubsup" and len(parts) >= 3:
        return f"{_wrap(parts[0])}_{_wrap(parts[1])}^{_wrap(parts[2])}"
    if name == "munder" and len(parts) >= 2:
        return f"{_wrap(parts[0])}_{_wrap(parts[1])}"
    if name == "mover" and len(parts) >= 2:
        return f"{_wrap(parts[0])}^{_wrap(parts[1])}"
    if name == "munderover" and len(parts) >= 3:
        return f"{_wrap(parts[0])}_{_wrap(parts[1])}^{_wrap(parts[2])}"
    if name == "msqrt":
        return f"sqrt({''.join(parts)})"
    if name == "mroot" and len(parts) >= 2:
        return f"{_wrap(parts[0])}^(1/{_wrap(parts[1])})"
    if name == "semantics" and parts:
        return parts[0]
    if any(isinstance(child, Tag) for child in node.children):
        return _join(node, parts)
    # A token element (`<mi>`, `<mn>`, `<mo>`, `<mtext>`) or any other leaf.
    return " ".join(node.get_text().split())


def linearize_math(soup: BeautifulSoup) -> None:
    """Replace each `<math>` element in ``soup`` with its linear text."""
    for math in soup.find_all("math"):
        # A `<math>` inside another is written out as part of the outer one.
        if math.find_parent("math") is None:
            math.replace_with(_text(math))


def linearize_math_html(html: str) -> str:
    """``html`` with each `<math>` element replaced by its linear text; the
    page unchanged when it has no MathML."""
    if "<math" not in html.lower():
        return html
    soup = BeautifulSoup(html, "html.parser")
    linearize_math(soup)
    return str(soup)
