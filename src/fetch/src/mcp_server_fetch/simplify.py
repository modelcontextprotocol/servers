# Simplifies a page's HTML to Markdown in a worker process, so that the work
# has a wall-clock limit and a memory limit.
#
# Simplification is CPU-bound Python: readabilipy's pure-Python extractor,
# the check for content Readability.js dropped as hidden (#3878), markdownify,
# and the page title (`title.py`). A thread cannot be stopped, so it runs in a
# child process that is killed, with anything it started, when the page's
# deadline passes. The child is started with `readability_js._run`, so
# it gets the same handling as the Node.js child: its own process group, and
# bounded stdout and stderr that never reach the server's stdout.
#
# The worker never starts a process itself, and it writes no files: the page
# goes to it on its stdin, and the Markdown comes back on its stdout, so the
# pure-Python path needs no writable filesystem (a read-only container works
# as before). Readability.js runs in the server (`readability_js`, under its
# own timeout), and the worker is given its article along with the page. When
# the worker finds hidden content worth recovering it also returns the page
# with that content unhidden; the server runs Readability.js on that and then
# the worker once more (the second pass of `extract_content_from_html` in
# `server.py`).
#
# Limits, each passed from the server to the worker on its command line:
#
# - Time: one deadline per page, DEADLINE_SECONDS from when the page has been
#   read, that every stage draws from (#5866): waiting for an extraction slot
#   (`server.py`), each Readability.js run, and each worker run. Before, each
#   stage had a budget of its own, and they added up to two minutes. The
#   worker is killed when the deadline passes, and the page is reported as
#   failing to simplify. A Readability.js run takes at most half of what is
#   left (and never more than its own 30 s), so that the worker always has
#   time to fall back on the pure-Python extractor. A request the client
#   cancels stops sooner: the worker is killed then, and no later stage starts
#   (#5838; see `readability_js`).
# - Output: the Markdown is cut at OUTPUT_LIMIT_BYTES (twice the HTML the
#   server reads), with a note saying so, and the server reads no more than
#   the worker may write.
# - Memory: MEMORY_LIMIT_BYTES on every platform (#5866). On Linux the worker
#   lowers its own address-space limit (RLIMIT_AS) before it reads the page,
#   and an allocation past it fails. macOS refuses that limit, so the server
#   watches the worker's footprint and kills it once it is over; on Windows
#   the server puts the worker in a job object with that memory limit
#   (`memory.py`). Either way the page is reported as failing to simplify.
#
# MathML is written out as linear text (`17/64`) before conversion, and before
# the pure-Python extractor reads the page (`mathml.py`, #5859).
#
# `limit_colspans` clamps table cells' colspans before conversion, so that a
# table's Markdown stays proportional to its HTML: a page's cells may add, in
# all, as many columns beyond one per cell as it has cells, or
# MIN_EXTRA_COLUMNS if that is more. Ordinary tables are unchanged.
#
# The worker is started without the package's `__init__`, which imports the
# MCP SDK and the HTTP client: a stub package pointing at this directory stands
# in for it (WORKER_BOOTSTRAP), which saves about a quarter of a second per page.

from __future__ import annotations

import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

import markdownify
import readabilipy.simple_json
from bs4 import BeautifulSoup, Tag

from . import readability_js
from .mathml import linearize_math, linearize_math_html
from .title import with_page_title

if sys.platform != "win32":  # pragma: no branch  # Windows has no resource module
    import resource

# The page's deadline: how long simplifying it may take, from when it has been
# read, across every stage (see above).
DEADLINE_SECONDS = 60.0
# The most Markdown kept, in UTF-8 bytes: twice the 5 MiB of HTML the server
# reads of a page (`server.MAX_RESPONSE_BYTES`), which no ordinary page's
# Markdown approaches.
OUTPUT_LIMIT_BYTES = 10 * 1024 * 1024
# The worker's address-space limit, where the platform enforces one.
MEMORY_LIMIT_BYTES = 2 * 1024 * 1024 * 1024
# The extra columns a page's colspans may always add, however few cells it has.
MIN_EXTRA_COLUMNS = 1000

FAILED = "<error>Page failed to be simplified from HTML</error>"

WORKER_BOOTSTRAP = """\
import sys, types
package = types.ModuleType("mcp_server_fetch")
package.__path__ = [sys.argv[1]]
sys.modules["mcp_server_fetch"] = package
from mcp_server_fetch.simplify import main
sys.exit(main(sys.argv[2:]))
"""


# A `<title>` in readabilipy's serialized tree. Its text is escaped, and so is
# a ">" in an attribute, so the first "</title>" is the one that closes it.
_TREE_TITLE = r"<title(?: [^>]*)?>([^<]*(?:<(?!/title>)[^<]*)*)</title>"
# The document's own title or titles, from its `<head>`: they open the tree,
# whose root is a `<div>`, and only the `<body>`, if any is left, follows them.
# With nothing in the head readabilipy unwraps the `<body>`, so a title that
# opens such a tree and is followed by anything else is the body's.
_HEAD_TITLES = re.compile(rf"\A(<div[^>]*>)(?:{_TREE_TITLE})+(?=<body|</div>\Z)")
_ANY_TITLE = re.compile(_TREE_TITLE)


def _without_titles(tree: str) -> str:
    """readabilipy's simplified ``tree`` without its `<title>` elements (#5885).

    readabilipy keeps the document's title as `<title><p>…</p></title>`, whose
    content is parsed as text, so the `<p>` tags reached the Markdown. That
    title is dropped: `with_page_title` writes the page's title. Any other is
    a stray in the page's body; its text is kept as a paragraph, as
    Readability.js keeps it. (An inline SVG's is gone already, with the SVG.)
    """
    return _ANY_TITLE.sub(r"\1", _HEAD_TITLES.sub(r"\1", tree))


def _readability_content(html: str) -> str:
    """readabilipy's pure-Python simplified HTML for ``html``, without its
    `<title>`, or "" when it has none.

    Readability.js is not run through readabilipy (see `readability_js`), so
    this only ever asks it for its pure-Python extractor, which starts no process.
    """
    try:
        ret = readabilipy.simple_json.simple_json_from_html_string(
            html, use_readability=False
        )
    except IndexError:
        # readabilipy's pure-Python extractor wraps its simplified tree with
        # `Tag.append`, which beautifulsoup4 4.13 implements as
        # `self.insert(...)[0]`. A page that simplifies to nothing (an SPA
        # shell, an empty body) inserts nothing, so that index raises (#5158).
        # Under beautifulsoup4 <= 4.12 the same page comes back as an empty
        # tree, reported by the caller as this same failure.
        return ""
    return _without_titles(ret["content"] or "")


def _hiding_declaration(declaration: str) -> bool:
    """Whether one inline-style declaration is one Readability.js treats as hidden."""
    prop, _, value = declaration.partition(":")
    # Lowercased first: CSS keywords, `!important` included, ignore case.
    value = value.lower().replace("!important", "").strip()
    return (prop.strip().lower(), value) in {
        ("display", "none"),
        ("visibility", "hidden"),
    }


def _is_hidden(tag: Tag) -> bool:
    """Whether Readability.js drops ``tag`` as invisible (its `_isProbablyVisible`)."""
    if tag.has_attr("hidden") or tag.get("aria-hidden") == "true":
        return True
    return any(_hiding_declaration(d) for d in str(tag.get("style", "")).split(";"))


# Hidden page furniture that is expected to stay hidden (a collapsed menu, a
# closed dialog): never a hydration container, so never unhidden.
_PAGE_CHROME_TAGS = frozenset({"nav", "header", "footer", "aside", "menu", "dialog"})
_PAGE_CHROME_ROLES = frozenset(
    {
        "navigation",
        "banner",
        "contentinfo",
        "complementary",
        "menu",
        "menubar",
        "dialog",
        "alertdialog",
    }
)


def _is_page_chrome(tag: Tag) -> bool:
    return tag.name in _PAGE_CHROME_TAGS or tag.get("role") in _PAGE_CHROME_ROLES


def _text_length(html: str) -> int:
    """The length of the text in ``html``, whitespace collapsed."""
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    return len(" ".join(text.split()))


def _unhidden_page(html: str, article: str) -> str | None:
    """``html`` with its hidden content shown, when Readability.js should run
    on it again (#3878), else None.

    Progressive server-side rendering streams a visible loading shell first,
    then the real page in a container hidden (``visibility: hidden``,
    ``display: none``, ``hidden``) until the client hydrates it. Readability.js
    discards hidden nodes, so only the shell's text survived. When a hidden
    element holds more text than the whole ``article``, those elements are
    unhidden. A page whose hidden elements are smaller than its article, or
    are page furniture (navigation, menus, dialogs), gives None.
    """
    extracted = _text_length(article)
    soup = BeautifulSoup(html, "html.parser")
    larger = [
        tag
        for tag in soup.find_all(_is_hidden)
        # Outermost only: unhiding a container exposes what it holds, and
        # anything hidden inside it stays hidden.
        if not any(_is_hidden(parent) for parent in tag.parents)
        # Furniture, or anything inside it (`<nav><div hidden>`), stays hidden.
        and not _is_page_chrome(tag)
        and not any(_is_page_chrome(parent) for parent in tag.parents)
        and len(" ".join(tag.get_text(" ").split())) > extracted
    ]
    if not larger:
        return None
    for tag in larger:
        del tag["hidden"]
        del tag["aria-hidden"]
        style = [
            d
            for d in str(tag.get("style", "")).split(";")
            if not _hiding_declaration(d)
        ]
        tag["style"] = ";".join(style)
    return str(soup)


def limit_colspans(soup: BeautifulSoup) -> None:
    """Clamp the colspans in ``soup`` so that its cells add, in all, no more
    columns beyond one per cell than it has cells (or MIN_EXTRA_COLUMNS).

    Cells are granted their colspan in document order until that allowance
    is spent. A colspan that is not a number spans one column, as markdownify
    reads it.
    """
    cells = soup.find_all(["td", "th"])
    allowance = max(MIN_EXTRA_COLUMNS, len(cells))
    for cell in cells:
        if not cell.has_attr("colspan"):
            continue
        value = str(cell["colspan"])
        span = int(value) if value.isascii() and value.isdigit() else 1
        span = max(1, min(span, 1 + allowance))
        allowance -= span - 1
        cell["colspan"] = str(span)


def to_markdown(content_html: str) -> str:
    """The Markdown for ``content_html``, or FAILED when there is none."""
    if not content_html:
        return FAILED
    # What `markdownify.markdownify` does, with the colspans clamped first.
    soup = BeautifulSoup(content_html, "html.parser")
    # MathML as linear text (`17/64`), not its digits run together (#5859).
    linearize_math(soup)
    limit_colspans(soup)
    content = markdownify.MarkdownConverter(heading_style=markdownify.ATX).convert_soup(
        soup
    )
    # Without Node, readabilipy's pure-Python extractor never returns empty
    # content: an empty page comes back as "<div></div>", which converts to an
    # empty string. Report that as the same simplification failure the Node
    # path reports, rather than letting it reach pagination as an exhausted page.
    if not content.strip():
        return FAILED
    return content


def _capped(markdown: str, limit: int) -> str:
    data = markdown.encode("utf-8")
    if len(data) <= limit:
        return markdown
    # Cut at a character boundary.
    kept = data[:limit].decode("utf-8", errors="ignore")
    return (
        f"{kept}\n\n<error>The simplified page was truncated at {limit} bytes.</error>"
    )


@dataclass
class Simplified:
    """What one worker run returns."""

    markdown: str
    # The page with its hidden content shown, for Readability.js to run on
    # again (first pass only); None when there is nothing to recover.
    unhidden: str | None = None
    # Recovery was called for, but the unhidden page was over the output limit.
    unhidden_too_large: bool = False


def convert(
    html: str,
    article: str | None,
    recovered: str | None,
    output_limit: int,
) -> Simplified:
    """Simplify the page ``html`` to Markdown (the worker's job).

    With no ``article`` (Readability.js did not run, or failed) the
    pure-Python extractor is used. With an ``article`` and no ``recovered``,
    that article is converted, and the unhidden page is returned if the page
    hides more text than the article holds. With both, the one with more text
    is converted.
    """
    unhidden: str | None = None
    too_large = False
    if article is None:
        # The pure-Python extractor drops MathML; its linear text is kept.
        content = _readability_content(linearize_math_html(html))
    elif recovered is None:
        content = article
        unhidden = _unhidden_page(html, article)
        if unhidden is not None and len(unhidden.encode("utf-8")) > output_limit:
            unhidden, too_large = None, True
    elif _text_length(recovered) > _text_length(article):
        content = recovered
    else:
        content = article
    markdown = _capped(with_page_title(html, to_markdown(content)), output_limit)
    return Simplified(markdown, unhidden, too_large)


def _frame(parts: list[str | None]) -> str:
    """``parts`` as one string: a header line with each part's length in
    characters (-1 for None), then the parts themselves."""
    header = " ".join(str(-1 if p is None else len(p)) for p in parts)
    return header + "\n" + "".join(p for p in parts if p is not None)


def _unframe(text: str, count: int) -> list[str | None] | None:
    """The ``count`` parts `_frame` wrote, or None if ``text`` is not
    exactly such a frame (output cut short, say)."""
    header, newline, body = text.partition("\n")
    try:
        lengths = [int(n) for n in header.split(" ")]
    except ValueError:
        return None
    if not newline or len(lengths) != count or any(n < -1 for n in lengths):
        return None
    if sum(max(n, 0) for n in lengths) != len(body):
        return None
    parts: list[str | None] = []
    offset = 0
    for n in lengths:
        if n < 0:
            parts.append(None)
        else:
            parts.append(body[offset : offset + n])
            offset += n
    return parts


def limit_memory(limit: int) -> None:
    """Lower this process's address-space limit to ``limit`` bytes, where the
    platform allows it (Linux enforces it; macOS refuses it)."""
    if sys.platform == "win32":  # pragma: no cover  # no resource limits on Windows
        return
    _, hard = resource.getrlimit(resource.RLIMIT_AS)
    if hard != resource.RLIM_INFINITY:
        limit = min(limit, hard)
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    except (ValueError, OSError):
        pass


def main(argv: list[str]) -> int:
    """The worker's entry point: ``<output limit> <memory limit>``, with the
    page, article and recovered article framed on stdin (`_frame`), and the
    result framed on stdout."""
    output_limit, memory_limit = int(argv[0]), int(argv[1])
    limit_memory(memory_limit)
    request = _unframe(sys.stdin.buffer.read().decode("utf-8"), 3)
    html = request[0] if request is not None else None
    if request is None or html is None:
        print("mcp-server-fetch: the worker's input is malformed", file=sys.stderr)
        return 2
    _, article, recovered = request
    # stdout carries only the result: anything a library prints goes to stderr.
    out = sys.stdout.buffer
    sys.stdout = sys.stderr
    result = convert(html, article, recovered, output_limit)
    out.write(
        _frame(
            [
                result.markdown,
                result.unhidden,
                "1" if result.unhidden_too_large else "0",
            ]
        ).encode("utf-8")
    )
    return 0


def run_worker(
    html: str,
    article: str | None,
    recovered: str | None = None,
    timeout: float | None = None,
    cancel: threading.Event | None = None,
) -> Simplified | None:
    """Run the worker on the page for at most ``timeout`` seconds (default
    DEADLINE_SECONDS), or None when it failed or was stopped (the reason is
    logged to stderr). Once ``cancel`` is set the worker is killed, or not
    started, and `readability_js.ExtractionCancelled` is raised."""
    readability_js.raise_if_cancelled(cancel)
    if timeout is None:
        timeout = DEADLINE_SECONDS
    if timeout <= 0:
        readability_js._log("no time is left to simplify the page")
        return None
    done = readability_js._run(
        [
            sys.executable,
            # Nothing from the working directory is importable.
            "-P",
            "-c",
            WORKER_BOOTSTRAP,
            str(Path(__file__).parent),
            str(OUTPUT_LIMIT_BYTES),
            str(MEMORY_LIMIT_BYTES),
        ],
        timeout=timeout,
        # Enforced by the server where the worker cannot lower its own.
        memory_limit=MEMORY_LIMIT_BYTES,
        input=_frame([html, article, recovered]).encode("utf-8"),
        # The Markdown with its truncation note, and the unhidden page, each
        # within the limit, in UTF-8; a frame cut short is rejected below.
        output_limit=2 * OUTPUT_LIMIT_BYTES + 4096,
        cancel=cancel,
    )
    if done is None:
        readability_js._log("simplifying the page was stopped")
        return None
    if done.returncode != 0:
        readability_js._forward(done.stderr)
        readability_js._log(f"simplifying the page failed (exit {done.returncode})")
        return None
    parts = _unframe(done.stdout, 3) or [None, None, None]
    markdown, unhidden, too_large = parts
    if markdown is None:
        readability_js._log("simplifying the page returned unreadable output")
        return None
    if too_large == "1":
        readability_js._log(
            f"the page with its hidden content shown is over {OUTPUT_LIMIT_BYTES} "
            "bytes, so Readability.js is not run on it again"
        )
    return Simplified(markdown, unhidden, too_large == "1")
