"""Tests for the limits on simplifying a page's HTML to Markdown.

Simplification (the pure-Python extractor, the hidden-content check, the
Markdown conversion and the title) runs in a worker process that is stopped
when the page's deadline (``simplify.DEADLINE_SECONDS``) passes, and its Markdown is capped at
``simplify.OUTPUT_LIMIT_BYTES``. A table cell's ``colspan`` is clamped before
conversion, so a table's Markdown stays proportional to its HTML.

The limits are lowered with ``monkeypatch`` so that small pages cross them:
the parent passes its limits to the worker, so a lowered limit reaches the
real worker process. No test here burns more than about a second of CPU.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
import time
from typing import Any

import httpx
import pytest
from mcp.types import CallToolResult

import mcp_server_fetch.server as server_module

from .harness import FakeWeb, connect

PAGE = "https://example.com/table"
FAILED = "<error>Page failed to be simplified from HTML</error>"

INTRO = (
    "<p>This paragraph introduces the table below, with enough words in it "
    "to be counted as the main content of the page by either extractor.</p>"
)


def html(body: str) -> httpx.Response:
    return httpx.Response(
        200, content=body.encode(), headers={"content-type": "text/html"}
    )


def page(body: str) -> str:
    return (
        "<html><head><title>Limits</title></head><body><article>"
        f"{INTRO}{body}</article></body></html>"
    )


def wide_cells(count: int) -> str:
    """One row of ``count`` cells, each declaring a very wide colspan."""
    cells = "".join(f'<td colspan="999999999">c{i}</td>' for i in range(count))
    return f"<table><tr>{cells}</tr></table>"


def text_of(result: CallToolResult) -> str:
    data = result.model_dump(
        by_alias=True, mode="json", exclude_none=True, exclude_unset=True
    )
    assert data["isError"] is False
    [content] = data["content"]
    assert content["type"] == "text"
    return content["text"]


async def fetch(web: FakeWeb, body: str, **arguments: Any) -> str:
    web.add(PAGE, html(body))
    async with connect(ignore_robots_txt=True) as (session, _):
        return text_of(await session.call_tool("fetch", {"url": PAGE, **arguments}))


# --- A table's colspans are clamped ---


@pytest.mark.parametrize("extractor", ["python_readability", "node_readability"])
async def test_wide_colspans_are_clamped(
    web: FakeWeb, request: pytest.FixtureRequest, extractor: str
) -> None:
    request.getfixturevalue(extractor)
    body = page(wide_cells(1500))
    text = await fetch(web, body, max_length=999999)
    # The whole page comes back, its Markdown proportional to its HTML.
    assert "start_index" not in text
    assert len(text) < 4 * len(body)
    assert "c1499" in text


@pytest.mark.usefixtures("python_readability")
async def test_an_ordinary_colspan_still_spans_its_columns(web: FakeWeb) -> None:
    table = (
        '<table><tr><th colspan="2">Name</th><th>Age</th></tr>'
        "<tr><td>Ada</td><td>Lovelace</td><td>36</td></tr></table>"
    )
    text = await fetch(web, page(table))
    assert "| Name | | Age |" in text
    assert "| --- | --- | --- |" in text
    assert "| Ada | Lovelace | 36 |" in text


@pytest.mark.usefixtures("python_readability")
async def test_colspans_within_the_allowance_are_kept(web: FakeWeb) -> None:
    # A small table may span more columns than it has cells: up to
    # MIN_EXTRA_COLUMNS extra columns are always allowed.
    text = await fetch(web, page('<table><tr><td colspan="5">wide</td></tr></table>'))
    assert "| wide | | | | |" in text


@pytest.mark.usefixtures("python_readability")
async def test_a_colspan_that_is_not_a_number_spans_one_column(web: FakeWeb) -> None:
    table = '<table><tr><td colspan="²">a</td><td colspan="x">b</td></tr></table>'
    text = await fetch(web, page(table))
    assert "| a | b |" in text


# --- Simplification runs under a time limit ---------------------------------


# A worker that takes longer than any limit a test sets. The real worker's
# job is replaced, not its process: it is started, timed and killed exactly as
# in production.
SLEEPING_WORKER = "import time\ntime.sleep(3600)\n"


@pytest.mark.usefixtures("python_readability")
async def test_simplification_that_runs_too_long_is_stopped(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from mcp_server_fetch import readability_js, simplify

    monkeypatch.setattr(simplify, "WORKER_BOOTSTRAP", SLEEPING_WORKER)
    monkeypatch.setattr(simplify, "DEADLINE_SECONDS", 1.0)
    started = time.monotonic()
    text = await fetch(web, page("<p>body</p>"))
    elapsed = time.monotonic() - started
    assert text == f"Contents of {PAGE}:\n{FAILED}"
    assert elapsed < 1.0 + readability_js.KILL_TIMEOUT_SECONDS + 3
    err = capfd.readouterr().err
    # The worker gets what is left of the deadline when it starts, which is
    # under 1 s by however long the stages before it took (on Windows, in
    # steps of Python 3.11's 15.6 ms clock), so the message may say 0.9 s
    # (#5906). It never says more than the deadline.
    killed = re.search(r"did not finish within (\d+(?:\.\d+)?) s and was killed", err)
    assert killed is not None and 0 < float(killed.group(1)) <= 1.0
    assert "simplifying the page was stopped" in err


@pytest.mark.usefixtures("python_readability")
async def test_prompt_reports_a_stopped_simplification(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_server_fetch import simplify

    monkeypatch.setattr(simplify, "WORKER_BOOTSTRAP", SLEEPING_WORKER)
    monkeypatch.setattr(simplify, "DEADLINE_SECONDS", 1.0)
    web.add(PAGE, html(page("<p>body</p>")))
    async with connect() as (session, _):
        result = await session.get_prompt("fetch", {"url": PAGE})
    [message] = result.messages
    assert message.content.type == "text"
    assert message.content.text == FAILED


@pytest.mark.usefixtures("python_readability")
async def test_a_failed_worker_reports_the_simplification_failure(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from mcp_server_fetch import readability_js

    # The worker exits 1 when it raises, MemoryError included (the worker's
    # memory limit is enforced on Linux).
    def run(argv: list[str], timeout: float, **_: Any) -> Any:
        return subprocess.CompletedProcess(argv, 1, "", "MemoryError\n")

    monkeypatch.setattr(readability_js, "_run", run)
    text = await fetch(web, page("<p>body</p>"))
    assert text == f"Contents of {PAGE}:\n{FAILED}"
    err = capfd.readouterr().err
    assert "MemoryError" in err
    assert "simplifying the page failed (exit 1)" in err


# --- The Markdown is capped ---------------------------------------------------


@pytest.mark.usefixtures("python_readability")
async def test_markdown_over_the_cap_is_truncated(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcp_server_fetch import simplify

    monkeypatch.setattr(simplify, "OUTPUT_LIMIT_BYTES", 2000)
    paragraphs = "".join(
        f"<p>paragraph {i} " + "word " * 40 + "</p>" for i in range(50)
    )
    text = await fetch(web, page(paragraphs), max_length=999999)
    body = text.removeprefix(f"Contents of {PAGE}:\n")
    assert body.endswith(
        "<error>The simplified page was truncated at 2000 bytes.</error>"
    )
    assert len(body.encode()) < 2000 + 100
    assert "paragraph 49" not in body


def test_the_markdown_cap_matches_the_response_cap() -> None:
    from mcp_server_fetch import simplify

    # No more Markdown is kept than twice the HTML the server reads.
    assert simplify.OUTPUT_LIMIT_BYTES == 2 * server_module.MAX_RESPONSE_BYTES


# --- The worker's memory limit ----------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="no resource limits on Windows")
def test_memory_limit_lowers_the_address_space_soft_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_server_fetch import simplify

    calls: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(simplify.resource, "getrlimit", lambda _: (-1, 7 << 30))
    monkeypatch.setattr(
        simplify.resource,
        "setrlimit",
        lambda kind, limits: calls.append((kind, limits)),
    )
    simplify.limit_memory(1 << 30)
    # Lowered to the limit, under a hard limit that stays as it was.
    assert calls == [(simplify.resource.RLIMIT_AS, (1 << 30, 7 << 30))]
    calls.clear()
    simplify.limit_memory(8 << 30)
    # Never above the hard limit.
    assert calls == [(simplify.resource.RLIMIT_AS, (7 << 30, 7 << 30))]


@pytest.mark.skipif(sys.platform == "win32", reason="no resource limits on Windows")
def test_memory_limit_is_skipped_where_the_platform_refuses_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp_server_fetch import simplify

    def refuse(kind: int, limits: tuple[int, int]) -> None:
        # What macOS raises: it does not support lowering RLIMIT_AS.
        raise ValueError("current limit exceeds maximum limit")

    monkeypatch.setattr(simplify.resource, "setrlimit", refuse)
    simplify.limit_memory(1 << 30)


# --- The worker's job, in-process ---------------------------------------------
# A worker process is invisible to coverage, so its entry point and its paths
# are also driven directly here.


def test_worker_main_applies_its_limits_and_frames_the_result(
    monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    import io

    from mcp_server_fetch import simplify

    limits: list[int] = []
    monkeypatch.setattr(simplify, "limit_memory", limits.append)
    request = simplify._frame([page("<p>body</p>"), None, None]).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(request)))
    assert simplify.main(["100000", "123"]) == 0
    assert limits == [123]
    markdown, unhidden, too_large = simplify._unframe(
        capsysbinary.readouterr().out.decode(), 3
    ) or [None, None, None]
    assert markdown is not None and markdown.endswith("\n\nbody")
    assert (unhidden, too_large) == (None, "0")


def test_worker_main_refuses_malformed_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    from mcp_server_fetch import simplify

    monkeypatch.setattr(simplify, "limit_memory", lambda _: None)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"x\n")))
    assert simplify.main(["100000", "123"]) == 2
    assert "input is malformed" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    ["", "no header", "x\na", "1 2\na", "-2 0 0\n", "0 0 0\nextra", "1 1 1\nab"],
)
def test_unframe_rejects_anything_but_a_whole_frame(text: str) -> None:
    from mcp_server_fetch import simplify

    assert simplify._unframe(text, 3) is None


def test_frame_round_trips() -> None:
    from mcp_server_fetch import simplify

    parts: list[str | None] = ["é\n1 2\n", None, ""]
    assert simplify._unframe(simplify._frame(parts), 3) == parts


@pytest.mark.usefixtures("python_readability")
async def test_unreadable_worker_output_is_a_failure(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from mcp_server_fetch import readability_js

    def run(argv: list[str], timeout: float, **_: Any) -> Any:
        return subprocess.CompletedProcess(argv, 0, "5 -1 1\nab", "")

    monkeypatch.setattr(readability_js, "_run", run)
    text = await fetch(web, page("<p>body</p>"))
    assert text == f"Contents of {PAGE}:\n{FAILED}"
    assert "returned unreadable output" in capfd.readouterr().err


def test_truncation_cuts_at_a_character_boundary() -> None:
    from mcp_server_fetch import simplify

    html_page = "<html><body><article><p>" + "é" * 500 + "</p></article></body></html>"
    result = simplify.convert(html_page, None, None, 101)
    # 101 bytes hold 50 two-byte characters; the half character is dropped.
    assert result.markdown == (
        "é" * 50 + "\n\n<error>The simplified page was truncated at 101 bytes.</error>"
    )


def test_an_empty_article_is_a_simplification_failure() -> None:
    from mcp_server_fetch import simplify

    # Readability.js found no article, and nothing is hidden to recover.
    result = simplify.convert("<p>x</p>", "", None, 1000)
    assert result == simplify.Simplified(FAILED)


def test_an_unhidden_page_over_the_limit_is_not_returned() -> None:
    from mcp_server_fetch import simplify

    hidden = "<div hidden><p>" + "hidden words " * 40 + "</p></div>"
    result = simplify.convert(f"<p>shell</p>{hidden}", "<p>shell</p>", None, 200)
    assert result.unhidden is None
    assert result.unhidden_too_large is True


@pytest.mark.usefixtures("node_readability")
async def test_skipped_recovery_is_logged(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from mcp_server_fetch import simplify

    # The page with its hidden content shown is over the (lowered) limit, so
    # Readability.js is not run on it again, and the first result stands.
    monkeypatch.setattr(simplify, "OUTPUT_LIMIT_BYTES", 600)
    hidden = "<div hidden><p>" + "hidden words " * 60 + "</p></div>"
    text = await fetch(web, page(hidden))
    assert "This paragraph introduces" in text
    assert "hidden words" not in text
    assert "is not run on it again" in capfd.readouterr().err


# --- No writable filesystem is needed on the pure-Python path ---------------


@pytest.fixture
def no_temporary_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make creating a temporary directory fail, as on a read-only filesystem."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise FileNotFoundError(2, "No usable temporary directory found")

    monkeypatch.setattr(tempfile, "TemporaryDirectory", refuse)
    monkeypatch.setattr(tempfile, "mkdtemp", refuse)
    monkeypatch.setattr(tempfile, "mkstemp", refuse)


@pytest.mark.usefixtures("python_readability", "no_temporary_directory")
async def test_pure_python_path_needs_no_temporary_directory(web: FakeWeb) -> None:
    text = await fetch(web, page("<p>body</p>"))
    assert "This paragraph introduces the table below" in text
    assert text.endswith("\n\nbody")


@pytest.mark.usefixtures("node_readability", "no_temporary_directory")
async def test_readability_js_without_a_temporary_directory_falls_back(
    web: FakeWeb, capfd: pytest.CaptureFixture[str]
) -> None:
    text = await fetch(web, page("<p>body</p>"))
    assert text.endswith("\n\nbody")
    assert "no temporary directory for Readability.js" in capfd.readouterr().err


def test_limit_colspans_spends_the_allowance_in_document_order() -> None:
    from bs4 import BeautifulSoup

    from mcp_server_fetch import simplify

    soup = BeautifulSoup(
        '<table><tr><td colspan="600">a</td><td colspan="600">b</td>'
        '<td colspan="3">c</td><td>d</td><td colspan="0">e</td></tr></table>',
        "html.parser",
    )
    simplify.limit_colspans(soup)
    spans = [cell.get("colspan") for cell in soup.find_all("td")]
    # 1000 extra columns: 599 to the first cell, the remaining 401 to the
    # second, none left for the third; a zero spans one column.
    assert spans == ["600", "402", "1", None, "1"]


def test_markup_with_no_text_is_a_simplification_failure() -> None:
    from mcp_server_fetch import simplify

    assert simplify.to_markdown("<div></div>") == FAILED
