"""Tests for the limits #5866 adds to simplifying a fetched page.

The follow-up to GHSA-3xw7-4r9f-3qf8 left three gaps, each pinned here:

- One deadline per page (``simplify.DEADLINE_SECONDS``) that every stage
  draws from: the wait for a slot, each Readability.js run and each worker
  run. Before, each stage had its own budget and they added up.
- The worker's memory is bounded on every platform: the server watches it on
  macOS (``memory.watcher``) and puts it in a job object on Windows
  (``memory.limit_child``); Linux's RLIMIT_AS is tested in
  test_extraction_limits.py. The real limit runs on the platform that has it;
  the watching loop is driven everywhere with a fake reader.
- At most ``--max-concurrent-extractions`` pages are simplified at once; the
  rest wait, and one that gets no slot within the deadline fails as busy.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from typing import Any
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
from mcp.types import CallToolResult

import mcp_server_fetch
import mcp_server_fetch.server as server_module
from mcp_server_fetch import memory, readability_js, simplify
from mcp_server_fetch.concurrency import (
    DEFAULT_MAX_CONCURRENT_EXTRACTIONS,
    MAX_CONCURRENT_EXTRACTIONS_ENV,
    max_concurrent_extractions_from_env,
)

from .harness import FakeWeb, connect

PAGE = "https://example.com/page"
FAILED = simplify.FAILED
BODY = "<p>" + "Enough words to count as the content of the page. " * 4 + "</p>"
HTML = (
    f"<html><head><title>T</title></head><body><article>{BODY}</article></body></html>"
)


@pytest.fixture(autouse=True)
def no_cap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # A developer's own setting must not leak in, nor main()'s write out.
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, "")
    monkeypatch.delenv(MAX_CONCURRENT_EXTRACTIONS_ENV)


def text_of(result: CallToolResult) -> str:
    data = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    return data["content"][0]["text"]


def html_page(web: FakeWeb, url: str = PAGE) -> None:
    web.add(
        url,
        httpx.Response(
            200, content=HTML.encode(), headers={"content-type": "text/html"}
        ),
    )


class FakeClock:
    """A `time` stand-in for server.py whose clock the fake stages advance."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


# --- One deadline per page ------------------------------------------------------


def test_every_stage_draws_from_one_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(server_module, "time", clock)
    calls: list[tuple[str, float]] = []

    def extract_article(
        html: str, timeout: float | None = None, cancel: Any = None
    ) -> str:
        assert timeout is not None
        calls.append(("js", timeout))
        clock.now += timeout  # a run that uses all it was given
        return "<p>short</p>" if html == "page" else "<p>" + "long " * 50 + "</p>"

    def run_worker(
        html: str,
        article: str | None,
        recovered: str | None = None,
        timeout: float | None = None,
        cancel: Any = None,
    ) -> simplify.Simplified:
        assert timeout is not None
        calls.append(("worker", timeout))
        clock.now += 1
        if recovered is None:
            return simplify.Simplified("first", unhidden="unhidden page")
        return simplify.Simplified("second")

    monkeypatch.setattr(server_module, "extract_article", extract_article)
    monkeypatch.setattr(simplify, "run_worker", run_worker)
    result = server_module.extract_content_from_html("page", True, clock.now + 40)
    assert result == "second"
    # Each Readability.js run gets half of what is left; each worker the rest.
    assert calls == [("js", 20), ("worker", 20), ("js", 9.5), ("worker", 9.5)]


def test_finding_node_is_not_part_of_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A first-use npm install that takes longer than the whole deadline (or a
    # wait for another call's) still leaves every stage its full budget.
    clock = FakeClock()
    monkeypatch.setattr(server_module, "time", clock)

    def slow_probe(cancel: Any = None) -> None:
        clock.now += 100

    calls: list[tuple[str, float]] = []

    def extract_article(
        html: str, timeout: float | None = None, cancel: Any = None
    ) -> None:
        assert timeout is not None
        calls.append(("js", timeout))

    def run_worker(
        html: str,
        article: str | None,
        recovered: str | None = None,
        timeout: float | None = None,
        cancel: Any = None,
    ) -> simplify.Simplified:
        assert timeout is not None
        calls.append(("worker", timeout))
        return simplify.Simplified("md")

    monkeypatch.setattr(readability_js, "node_path", slow_probe)
    monkeypatch.setattr(server_module, "extract_article", extract_article)
    monkeypatch.setattr(simplify, "run_worker", run_worker)
    assert server_module.extract_content_from_html("p", True, clock.now + 40) == "md"
    assert calls == [("js", 20), ("worker", 40)]


def test_the_deadline_defaults_to_deadline_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(server_module, "time", clock)
    monkeypatch.setattr(simplify, "DEADLINE_SECONDS", 8.0)
    seen: list[float | None] = []

    def run_worker(
        html: str,
        article: str | None,
        recovered: str | None = None,
        timeout: float | None = None,
        cancel: Any = None,
    ) -> simplify.Simplified:
        seen.append(timeout)
        return simplify.Simplified("md")

    monkeypatch.setattr(simplify, "run_worker", run_worker)
    assert server_module.extract_content_from_html("page", False) == "md"
    assert seen == [8.0]


def test_no_second_pass_once_the_deadline_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first worker used up the deadline: the first result stands, and
    # neither Readability.js nor the worker is started again.
    clock = FakeClock()
    monkeypatch.setattr(server_module, "time", clock)
    stages: list[str] = []

    def extract_article(
        html: str, timeout: float | None = None, cancel: Any = None
    ) -> str:
        stages.append("js")
        return "<p>short</p>"

    def run_worker(
        html: str,
        article: str | None,
        recovered: str | None = None,
        timeout: float | None = None,
        cancel: Any = None,
    ) -> simplify.Simplified:
        stages.append("worker")
        clock.now += 100
        return simplify.Simplified("first", unhidden="unhidden page")

    monkeypatch.setattr(server_module, "extract_article", extract_article)
    monkeypatch.setattr(simplify, "run_worker", run_worker)
    assert server_module.extract_content_from_html("p", True, clock.now + 10) == "first"
    assert stages == ["js", "worker"]


def test_no_second_worker_when_the_second_readability_run_used_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(server_module, "time", clock)
    stages: list[str] = []

    def extract_article(
        html: str, timeout: float | None = None, cancel: Any = None
    ) -> str:
        stages.append("js")
        if html != "p":
            clock.now += 100
        return "<p>article</p>"

    def run_worker(
        html: str,
        article: str | None,
        recovered: str | None = None,
        timeout: float | None = None,
        cancel: Any = None,
    ) -> simplify.Simplified:
        stages.append("worker")
        return simplify.Simplified("first", unhidden="unhidden page")

    monkeypatch.setattr(server_module, "extract_article", extract_article)
    monkeypatch.setattr(simplify, "run_worker", run_worker)
    assert server_module.extract_content_from_html("p", True, clock.now + 10) == "first"
    assert stages == ["js", "worker", "js"]


def test_a_page_past_its_deadline_starts_nothing(
    capfd: pytest.CaptureFixture[str],
) -> None:
    deadline = time.monotonic() - 1
    assert server_module.extract_content_from_html(HTML, True, deadline) == FAILED
    err = capfd.readouterr().err
    assert "no time is left for Readability.js" in err
    assert "no time is left to simplify the page" in err


@pytest.mark.usefixtures("in_process_worker")
async def test_a_hung_readability_js_still_leaves_the_worker_time(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Readability.js hangs until it is killed: it may take only half the
    # deadline, so the pure-Python extractor still produces the page.
    monkeypatch.setattr(simplify, "DEADLINE_SECONDS", 0.6)
    given: list[float | None] = []

    def hung(html: str, timeout: float | None = None, cancel: Any = None) -> None:
        given.append(timeout)
        time.sleep(timeout or 0)

    monkeypatch.setattr(server_module, "extract_article", hung)
    html_page(web)
    started = time.monotonic()
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await session.call_tool("fetch", {"url": PAGE})
    assert time.monotonic() - started < 3
    assert "Enough words to count" in text_of(result)
    # Half of what is left, computed from clock readings: `(t + 0.6) - t` can
    # round to a hair over 0.6 (on Windows, Python 3.11's coarse
    # `time.monotonic()` often returns the same reading for every call), so
    # the bound allows for floating-point rounding, not for extra time (#5906).
    assert len(given) == 1 and given[0] is not None and given[0] <= 0.3 + 1e-9


@pytest.mark.usefixtures("python_readability")
async def test_a_stuck_page_fails_within_its_deadline(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A worker that never finishes: the whole fetch ends at the deadline.
    monkeypatch.setattr(simplify, "WORKER_BOOTSTRAP", "import time\ntime.sleep(3600)\n")
    monkeypatch.setattr(simplify, "DEADLINE_SECONDS", 1.0)
    html_page(web)
    started = time.monotonic()
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await session.call_tool("fetch", {"url": PAGE})
    assert text_of(result) == f"Contents of {PAGE}:\n{FAILED}"
    assert time.monotonic() - started < 1.0 + readability_js.KILL_TIMEOUT_SECONDS + 3


def test_extract_article_never_runs_past_its_own_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts: list[float] = []
    monkeypatch.setattr(readability_js, "node_path", lambda cancel=None: "/x/node")

    def run(argv: list[str], timeout: float, **_: Any) -> None:
        timeouts.append(timeout)

    monkeypatch.setattr(readability_js, "_run", run)
    monkeypatch.setattr(readability_js, "EXTRACT_TIMEOUT_SECONDS", 30.0)
    readability_js.extract_article("<p>x</p>", 100)
    readability_js.extract_article("<p>x</p>", 4)
    readability_js.extract_article("<p>x</p>")
    assert timeouts == [30.0, 4, 30.0]


# --- The worker's memory, on every platform -----------------------------------

ALLOCATE = (
    "import sys, time\n"
    "block = bytearray(int(sys.argv[1]))\n"
    "for i in range(0, len(block), 4096): block[i] = 1\n"
    "print('allocated', flush=True)\n"
    "time.sleep(int(sys.argv[2]))\n"
)


def python(*args: str) -> list[str]:
    return [sys.executable, "-c", ALLOCATE, *args]


def test_run_passes_the_worker_its_memory_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[Any] = []

    def run(argv: list[str], timeout: float, **kwargs: Any) -> None:
        seen.append(kwargs.get("memory_limit"))

    monkeypatch.setattr(readability_js, "_run", run)
    assert simplify.run_worker("<p>x</p>", None, timeout=5) is None
    assert seen == [simplify.MEMORY_LIMIT_BYTES]


def test_a_watched_child_over_its_limit_is_killed(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    # Any platform: the reader reports more than the limit.
    pids: list[int] = []

    def reader(pid: int) -> int:
        pids.append(pid)
        return 10**12

    # The watching loop alone: no kernel limit on Windows as well.
    monkeypatch.setattr(memory, "limit_child", lambda pid, limit: lambda: None)
    monkeypatch.setattr(memory, "watcher", lambda: reader)
    started = time.monotonic()
    assert readability_js._run(python("0", "3600"), timeout=60, memory_limit=10) is None
    assert time.monotonic() - started < 10
    assert pids
    assert "used more than 10 bytes of memory and was killed" in capfd.readouterr().err


def test_a_watched_child_under_its_limit_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An unreadable figure (None: the child is exiting) is not a breach.
    readings = iter([None, 5])
    # The watching loop alone: no kernel limit on Windows as well.
    monkeypatch.setattr(memory, "limit_child", lambda pid, limit: lambda: None)
    monkeypatch.setattr(memory, "watcher", lambda: lambda pid: next(readings, 5))
    done = readability_js._run(python("0", "0"), timeout=60, memory_limit=10)
    assert done is not None and done.returncode == 0
    assert "allocated" in done.stdout


def test_a_watched_child_still_times_out(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    # The watching loop alone: no kernel limit on Windows as well.
    monkeypatch.setattr(memory, "limit_child", lambda pid, limit: lambda: None)
    monkeypatch.setattr(memory, "watcher", lambda: lambda pid: 0)
    assert (
        readability_js._run(python("0", "3600"), timeout=0.5, memory_limit=10) is None
    )
    assert "did not finish within 0.5 s and was killed" in capfd.readouterr().err


def test_a_child_without_a_memory_limit_is_not_watched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(pid: int) -> int:
        raise AssertionError("watched")

    # The watching loop alone: no kernel limit on Windows as well.
    monkeypatch.setattr(memory, "limit_child", lambda pid, limit: lambda: None)
    monkeypatch.setattr(memory, "watcher", lambda: never)
    done = readability_js._run(python("0", "0"), timeout=60)
    assert done is not None and done.returncode == 0


def test_a_limit_the_platform_refuses_leaves_the_time_limit(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    released: list[bool] = []

    def refuse(pid: int, limit: int) -> Any:
        raise OSError("job objects are not available")

    monkeypatch.setattr(memory, "limit_child", refuse)
    monkeypatch.setattr(memory, "watcher", lambda: None)
    done = readability_js._run(python("0", "0"), timeout=60, memory_limit=10)
    assert done is not None and done.returncode == 0
    assert "could not limit the memory" in capfd.readouterr().err
    # And a limit that is set is released once the child has exited.
    monkeypatch.setattr(
        memory, "limit_child", lambda pid, limit: lambda: released.append(True)
    )
    readability_js._run(python("0", "0"), timeout=60, memory_limit=10)
    assert released == [True]


def test_no_limit_is_set_where_the_kernel_needs_no_parent() -> None:
    if sys.platform != "win32":
        release = memory.limit_child(os.getpid(), 1)
        release()


@pytest.mark.skipif(sys.platform != "darwin", reason="the footprint watch is macOS's")
def test_macos_kills_a_worker_over_its_footprint(
    capfd: pytest.CaptureFixture[str],
) -> None:
    reader = memory.watcher()
    assert reader is not None
    assert (reader(os.getpid()) or 0) > 0
    assert reader(2**22 + 12345) is None  # no such process
    done = readability_js._run(
        python(str(400 << 20), "3600"), timeout=60, memory_limit=100 << 20
    )
    assert done is None
    assert f"used more than {100 << 20} bytes of memory" in capfd.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows'")
def test_windows_job_refuses_memory_past_the_limit() -> None:
    done = readability_js._run(
        python(str(400 << 20), "0"), timeout=60, memory_limit=100 << 20
    )
    assert done is not None and done.returncode != 0
    assert "MemoryError" in done.stderr


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS watches instead")
def test_no_watch_where_the_kernel_enforces_the_limit() -> None:
    assert memory.watcher() is None


# --- At most N pages simplified at once ---------------------------------------


class Gauge:
    """Counts the extractions running at once, each held for ``hold`` seconds."""

    def __init__(self, hold: float) -> None:
        self.hold = hold
        self.running = 0
        self.peak = 0
        self.lock = threading.Lock()

    def __call__(
        self, html: str, use_js: bool = True, deadline: Any = None, cancel: Any = None
    ) -> str:
        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        time.sleep(self.hold)
        with self.lock:
            self.running -= 1
        return "simplified"


async def fetch_many(web: FakeWeb, count: int) -> list[str]:
    urls = [f"https://example.com/{i}" for i in range(count)]
    for url in urls:
        html_page(web, url)
    texts: dict[str, str] = {}
    async with connect(ignore_robots_txt=True) as (session, _):

        async def one(url: str) -> None:
            texts[url] = text_of(await session.call_tool("fetch", {"url": url}))

        async with anyio.create_task_group() as tg:
            for url in urls:
                tg.start_soon(one, url)
    return [texts[url] for url in urls]


async def test_pages_beyond_the_cap_wait_for_a_slot(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, "2")
    gauge = Gauge(0.2)
    monkeypatch.setattr(server_module, "extract_content_from_html", gauge)
    texts = await fetch_many(web, 5)
    assert all(t.endswith("simplified") for t in texts)
    assert gauge.peak == 2


async def test_a_page_with_no_slot_by_its_deadline_is_refused_as_busy(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, "1")
    monkeypatch.setattr(simplify, "DEADLINE_SECONDS", 0.3)
    monkeypatch.setattr(server_module, "extract_content_from_html", Gauge(1.0))
    texts = await fetch_many(web, 2)
    busy = [t for t in texts if "the server is busy" in t]
    assert len(busy) == 1
    assert "none finished within 0.3 s; try again later" in busy[0]


async def test_a_raw_fetch_takes_no_slot(
    web: FakeWeb, monkeypatch: pytest.MonkeyPatch
) -> None:
    html_page(web)

    async def no_slot(*args: Any) -> str:
        raise AssertionError("a raw fetch asked for a slot")

    monkeypatch.setattr(server_module, "_simplify", no_slot)
    async with connect(ignore_robots_txt=True) as (session, _):
        result = await session.call_tool("fetch", {"url": PAGE, "raw": True})
    assert "<article>" in text_of(result)


async def test_a_cancelled_fetch_keeps_its_slot_until_its_work_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    def blocked(
        html: str, use_js: bool = True, deadline: Any = None, cancel: Any = None
    ) -> str:
        release.wait(10)
        return "done"

    monkeypatch.setattr(server_module, "extract_content_from_html", blocked)
    slots = asyncio.Semaphore(1)
    task = asyncio.ensure_future(server_module._simplify(PAGE, HTML, True, slots))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The thread still runs, so the slot is still held.
    assert slots.locked()
    release.set()
    for _ in range(100):
        if not slots.locked():
            break
        await asyncio.sleep(0.05)
    assert not slots.locked()


async def test_without_slots_nothing_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_module, "extract_content_from_html", lambda *args: "md")
    assert await server_module._simplify(PAGE, HTML, True, None) == "md"


# --- Configuring the cap --------------------------------------------------------


@pytest.mark.parametrize("value", ["", "  "])
def test_unset_cap_is_the_default(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, value)
    assert max_concurrent_extractions_from_env() == DEFAULT_MAX_CONCURRENT_EXTRACTIONS


def test_cap_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, " 8 ")
    assert max_concurrent_extractions_from_env() == 8


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("many", "'many' is not a whole number"),
        ("0", "0 is outside 1..64"),
        ("65", "65 is outside 1..64"),
    ],
)
def test_bad_cap_in_the_environment(
    monkeypatch: pytest.MonkeyPatch, value: str, message: str
) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, value)
    with pytest.raises(
        ValueError, match=f"{MAX_CONCURRENT_EXTRACTIONS_ENV}: {message}"
    ):
        max_concurrent_extractions_from_env()


def run_main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> AsyncMock:
    serve = AsyncMock()
    monkeypatch.setattr(mcp_server_fetch, "serve", serve)
    monkeypatch.setattr(sys, "argv", ["mcp-server-fetch", *argv])
    mcp_server_fetch.main()
    return serve


def test_flag_sets_the_variable_the_server_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, "nonsense")
    run_main(monkeypatch, "--max-concurrent-extractions", "3")
    assert os.environ[MAX_CONCURRENT_EXTRACTIONS_ENV] == "3"


def test_bad_flag_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        run_main(monkeypatch, "--max-concurrent-extractions", "0")
    assert excinfo.value.code == 2
    assert "argument --max-concurrent-extractions:" in capsys.readouterr().err


def test_bad_environment_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, "lots")
    with pytest.raises(SystemExit) as excinfo:
        run_main(monkeypatch)
    assert excinfo.value.code == 2
    assert f"{MAX_CONCURRENT_EXTRACTIONS_ENV}: 'lots'" in capsys.readouterr().err


def test_flag_is_in_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        run_main(monkeypatch, "--help")
    out = capsys.readouterr().out
    assert "--max-concurrent-extractions" in out
    assert MAX_CONCURRENT_EXTRACTIONS_ENV in out
