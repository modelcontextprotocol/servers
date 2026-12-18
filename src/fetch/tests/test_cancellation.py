"""A cancelled fetch stops the work it started (#5838).

The simplification of a page runs in a thread, which cannot be cancelled, so
the server tells it through an event. These tests cancel a request while each
kind of process is running (Readability.js, the simplify worker), or while it
is waiting for something (a slot, a thread, another request's npm install),
and check three things: the process tree dies, no later stage starts, and the
server is left as it was for the next request (its slot free, its knowledge of
Node.js intact).

Most drive ``serve()`` through a client, whose cancelled call sends
``notifications/cancelled``. Every test orders its steps on something that
happened (a file a fake process wrote, a thread that ended), never on a sleep
being long enough: PATIENCE bounds a wait that is going to fail, and the
processes to be killed would otherwise run for an hour.
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from mcp import ClientSession

import mcp_server_fetch.server as server_module
from mcp_server_fetch import memory, readability_js, simplify
from mcp_server_fetch.concurrency import MAX_CONCURRENT_EXTRACTIONS_ENV

from .harness import FakeWeb, connect

PAGE = "https://example.com/article"
TEXT = "This paragraph has enough words to count as the main content of the page."
HTML = f"<html><head><title>T</title></head><body><article><p>{TEXT}</p></article></body></html>"

# How long a wait may go on before the test fails. Never reached when it passes.
PATIENCE = 60.0

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake node and npm are POSIX shell scripts"
)


async def until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + PATIENCE
    while not condition():
        assert time.monotonic() < deadline, f"waited {PATIENCE:g} s for {what}"
        await anyio.sleep(0.02)


def gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def dead(pid: int) -> bool:
    """Gone, or a zombie: a killed grandchild stays one where PID 1 reaps
    nothing, as in some containers. The server's own child must be `gone`."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return gone(pid)
    return stat.rpartition(")")[2].split()[0] == "Z"


def written(path: Path) -> bool:
    return path.exists() and path.read_text().endswith("\n")


@pytest.fixture
def page(web: FakeWeb, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page to fetch, from a server that simplifies one page at a time: a
    slot that is not given back blocks the next fetch."""
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, "1")
    web.add(
        PAGE,
        httpx.Response(
            200, content=HTML.encode(), headers={"content-type": "text/html"}
        ),
    )


class FakeNode:
    """A `node` and an `npm` of shell script, and what they recorded.

    `node` appends its pid and its child's to ``runs`` and hangs, unless
    ``fast`` exists, when it writes an article, or ``exits`` does, when it
    exits and leaves its child running. `npm` writes ``installing`` and
    installs once ``finish`` exists.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.jsdir = root / "javascript"
        self.jsdir.mkdir()
        self.runs = root / "runs"
        self.fast = root / "fast"
        self.exits = root / "exits"
        self.installing = root / "installing"
        self.finish = root / "finish"
        self.paths = {
            "node": self._script(
                "node",
                'if [ "$1" = "-v" ]; then echo v24.0.0; exit 0; fi\n'
                f'if [ -e "{self.fast}" ]; then echo fast >> "{self.runs}"; '
                'echo \'{"content": "<p>From Readability.js</p>"}\' > "$5"; exit 0; fi\n'
                f'sleep 3600 &\necho "$$ $!" >> "{self.runs}"\n'
                f'if [ ! -e "{self.exits}" ]; then wait; fi\n',
            ),
            "npm": self._script(
                "npm",
                f'echo "$$" >> "{self.installing}"\n'
                f'while [ ! -e "{self.finish}" ]; do sleep 0.05; done\n'
                + "".join(
                    f'mkdir -p "node_modules/{name}"\n'
                    f'echo "{{}}" > "node_modules/{name}/package.json"\n'
                    for name in readability_js.JS_DEPENDENCIES
                ),
            ),
        }

    def _script(self, name: str, body: str) -> str:
        path = self.root / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

    def install(self) -> None:
        self.finish.touch()
        subprocess.run([self.paths["npm"]], cwd=self.jsdir, check=True)
        self.finish.unlink()
        self.installing.unlink()


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeNode:
    root = tmp_path / "fake node"
    root.mkdir()
    fake = FakeNode(root)
    monkeypatch.setattr(readability_js, "find_on_path", fake.paths.get)
    monkeypatch.setattr(readability_js, "javascript_dir", lambda: fake.jsdir)
    monkeypatch.setattr(readability_js, "_probed", False)
    monkeypatch.setattr(readability_js, "_node", None)
    return fake


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    """The article each simplify worker that was started was given."""
    started: list[str | None] = []
    run_worker = simplify.run_worker

    def spy(html: str, article: str | None, *args: Any, **kwargs: Any) -> Any:
        started.append(article)
        return run_worker(html, article, *args, **kwargs)

    monkeypatch.setattr(simplify, "run_worker", spy)
    return started


async def fetch(session: ClientSession, kind: str) -> str:
    if kind == "prompt":
        prompt = await session.get_prompt("fetch", {"url": PAGE})
        return prompt.messages[0].model_dump(mode="json")["content"]["text"]
    result = await session.call_tool("fetch", {"url": PAGE})
    return result.model_dump(mode="json")["content"][0]["text"]


class Call:
    """A fetch in flight, which `cancel` cancels as a client does."""

    def __init__(
        self, tg: anyio.abc.TaskGroup, session: ClientSession, kind: str = "tool"
    ) -> None:
        self.session = session
        self.scope = anyio.CancelScope()
        self.ended = anyio.Event()
        self.text: str | None = None
        tg.start_soon(self._run, session, kind)

    async def _run(self, session: ClientSession, kind: str) -> None:
        with self.scope:
            self.text = await fetch(session, kind)
        self.ended.set()

    async def cancel(self) -> None:
        self.scope.cancel()
        await self.ended.wait()
        assert self.text is None
        # Answered after the server has taken in the cancel sent before it.
        await self.session.list_tools()


# --- A running process is killed ----------------------------------------------


@posix_only
@pytest.mark.parametrize("kind", ["tool", "prompt"])
@pytest.mark.usefixtures("page")
async def test_cancelling_kills_readability_js_and_starts_nothing_more(
    node: FakeNode,
    workers: list[str | None],
    kind: str,
    capfd: pytest.CaptureFixture[str],
) -> None:
    node.install()
    async with connect(ignore_robots_txt=True) as (session, _):
        async with anyio.create_task_group() as tg:
            call = Call(tg, session, kind)
            await until(lambda: written(node.runs), "node to start")
            await call.cancel()
        # node, and the process it started.
        pid, child = map(int, node.runs.read_text().split())
        await until(lambda: gone(pid) and dead(child), "node's tree to be killed")
        # The only slot is free again, and the next page gets Readability.js:
        # the cancel was not taken for a Node.js that does not work.
        node.fast.touch()
        assert "From Readability.js" in await fetch(session, kind)
    assert workers == ["<p>From Readability.js</p>"]
    err = capfd.readouterr().err
    assert "node was working for a cancelled request and was killed" in err
    assert "pure-Python extractor" not in err


@posix_only
@pytest.mark.usefixtures("page")
async def test_cancelling_ends_the_wait_for_output_node_left_open(
    node: FakeNode,
    workers: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # node has exited, and the server is reading its output to the end, which
    # a process it started keeps open. The cancel gives the slot back without
    # waiting for that process, which is not killed: node's pid, and so its
    # group's id, may be another process's by then.
    monkeypatch.setattr(readability_js, "DRAIN_TIMEOUT_SECONDS", 2 * PATIENCE)
    node.install()
    node.exits.touch()
    child = None
    try:
        async with (
            connect(ignore_robots_txt=True) as (session, _),
            anyio.create_task_group() as tg,
        ):
            call = Call(tg, session)
            await until(lambda: written(node.runs), "node to start")
            pid, child = map(int, node.runs.read_text().split())
            await until(lambda: gone(pid), "node to exit")
            await call.cancel()
            node.fast.touch()
            # Well before the drain's own timeout would have freed the slot.
            with anyio.fail_after(PATIENCE):
                assert "From Readability.js" in await fetch(session, "tool")
    finally:
        if child is not None:
            os.kill(child, signal.SIGKILL)
    assert workers == ["<p>From Readability.js</p>"]


@pytest.mark.usefixtures("page", "python_readability")
async def test_cancelling_kills_the_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    pidfile = tmp_path / "worker.pid"
    bootstrap = simplify.WORKER_BOOTSTRAP
    monkeypatch.setattr(
        simplify,
        "WORKER_BOOTSTRAP",
        "import os, time\n"
        f"with open({str(pidfile)!r}, 'w') as f: f.write(f'{{os.getpid()}}\\n')\n"
        "time.sleep(3600)\n",
    )
    async with connect(ignore_robots_txt=True) as (session, _):
        async with anyio.create_task_group() as tg:
            call = Call(tg, session)
            await until(lambda: written(pidfile), "the worker to start")
            await call.cancel()
        # Its slot is given back only once the worker has been killed and
        # reaped, so the next fetch cannot run beside it.
        monkeypatch.setattr(simplify, "WORKER_BOOTSTRAP", bootstrap)
        assert TEXT in await fetch(session, "tool")
        if sys.platform != "win32":
            assert gone(int(pidfile.read_text()))
    err = capfd.readouterr().err
    assert "was working for a cancelled request and was killed" in err
    assert "simplifying the page was stopped" not in err


@pytest.mark.parametrize("watched", [False, True])
def test_a_cancel_ends_the_wait_with_and_without_the_memory_watch(
    monkeypatch: pytest.MonkeyPatch,
    watched: bool,
    capfd: pytest.CaptureFixture[str],
) -> None:
    cancel = threading.Event()
    started: list[subprocess.Popen[bytes]] = []
    supervise = readability_js._supervise

    def cancelled_once_started(
        proc: subprocess.Popen[bytes], *args: Any, **kwargs: Any
    ) -> Any:
        started.append(proc)
        threading.Timer(0.2, cancel.set).start()
        return supervise(proc, *args, **kwargs)

    monkeypatch.setattr(readability_js, "_supervise", cancelled_once_started)
    monkeypatch.setattr(memory, "limit_child", lambda pid, limit: lambda: None)
    monkeypatch.setattr(memory, "watcher", lambda: (lambda pid: 0) if watched else None)
    with pytest.raises(readability_js.ExtractionCancelled):
        readability_js._run(
            [sys.executable, "-c", "import time; time.sleep(3600)"],
            timeout=PATIENCE,
            memory_limit=10,
            cancel=cancel,
        )
    [proc] = started
    # Reaped, not only killed.
    assert proc.returncode is not None and proc.returncode != 0
    # By the cancel, and not by the timeout.
    assert "was working for a cancelled request" in capfd.readouterr().err


# --- A cancel that lands between processes ------------------------------------


def test_nothing_is_started_once_cancelled(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def popen(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a process was started")

    monkeypatch.setattr(readability_js.subprocess, "Popen", popen)
    monkeypatch.setattr(readability_js, "_probed", False)
    cancel = threading.Event()
    cancel.set()
    for stage in (
        lambda: readability_js._run(["x"], timeout=5, cancel=cancel),
        lambda: readability_js.node_path(cancel),
        # Out of time as well: the cancel comes first, with nothing logged.
        lambda: readability_js.extract_article(HTML, 0, cancel),
        lambda: simplify.run_worker(HTML, None, timeout=0, cancel=cancel),
        lambda: server_module.extract_content_from_html(HTML, cancel=cancel),
    ):
        with pytest.raises(readability_js.ExtractionCancelled):
            stage()
    assert capfd.readouterr().err == ""


def test_a_process_that_fails_as_the_cancel_lands_is_not_fallen_back_from(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    cancel = threading.Event()

    def crashed(proc: subprocess.Popen[bytes], argv: list[str], *_: Any) -> Any:
        proc.communicate()
        cancel.set()
        return subprocess.CompletedProcess(argv, 1, "", "TypeError")

    monkeypatch.setattr(readability_js, "node_path", lambda cancel: sys.executable)
    monkeypatch.setattr(readability_js, "_supervise", crashed)
    with pytest.raises(readability_js.ExtractionCancelled):
        readability_js.extract_article(HTML, 60, cancel)
    assert capfd.readouterr().err == ""


def test_a_process_that_cannot_start_as_the_cancel_lands_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    cancel = threading.Event()

    def popen(*args: Any, **kwargs: Any) -> None:
        cancel.set()
        raise OSError("no more processes")

    monkeypatch.setattr(readability_js.subprocess, "Popen", popen)
    with pytest.raises(readability_js.ExtractionCancelled):
        readability_js._run(["x"], timeout=5, cancel=cancel)
    assert capfd.readouterr().err == ""


# --- The probe and the npm install are shared -----------------------------------


@posix_only
@pytest.mark.usefixtures("page")
async def test_cancelling_does_not_stop_the_shared_install(
    node: FakeNode,
    workers: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    # The first request starts the one-time install and is cancelled; the
    # second is waiting for that install, and gets it.
    monkeypatch.setenv(MAX_CONCURRENT_EXTRACTIONS_ENV, "2")
    node.fast.touch()
    waiting = threading.Event()
    probe = readability_js.node_path

    def spy(cancel: threading.Event | None = None) -> str | None:
        if node.installing.exists():
            waiting.set()
        return probe(cancel)

    monkeypatch.setattr(readability_js, "node_path", spy)
    async with (
        connect(ignore_robots_txt=True) as (session, _),
        anyio.create_task_group() as tg,
    ):
        try:
            first = Call(tg, session)
            await until(lambda: written(node.installing), "npm to start")
            second = Call(tg, session)
            await until(waiting.is_set, "the second request to want Node.js")
            await first.cancel()
            assert not gone(int(node.installing.read_text()))
        finally:
            # Nothing else ends npm, which a failure here would leave waiting.
            node.finish.touch()
        await second.ended.wait()
        assert second.text is not None and "From Readability.js" in second.text
    # One install, and only the second request went on to extract its page.
    assert len(node.installing.read_text().split()) == 1
    assert node.runs.read_text() == "fast\n"
    assert workers == ["<p>From Readability.js</p>"]
    assert "pure-Python extractor" not in capfd.readouterr().err


def test_a_cancelled_request_stops_waiting_for_anothers_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(readability_js, "_probed", False)
    cancel = threading.Event()
    raised: list[bool] = []

    def wait_for_node() -> None:
        with pytest.raises(readability_js.ExtractionCancelled):
            readability_js.node_path(cancel)
        raised.append(True)

    # Held for the whole test, as by a request running the install.
    with readability_js._probe_lock:
        waiter = threading.Thread(target=wait_for_node, daemon=True)
        waiter.start()
        waiter.join(0.2)
        assert waiter.is_alive()
        cancel.set()
        waiter.join(PATIENCE)
        assert raised == [True]
    # And it did not release a lock it never had.
    assert not readability_js._probe_lock.locked()


# --- The slot is released exactly once ------------------------------------------


async def test_cancelling_the_wait_for_a_slot_takes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def extract(*args: Any) -> str:
        raise AssertionError("the page was extracted")

    monkeypatch.setattr(server_module, "extract_content_from_html", extract)
    slots = asyncio.Semaphore(1)
    await slots.acquire()
    task = asyncio.ensure_future(server_module._simplify(PAGE, HTML, True, slots))
    await asyncio.sleep(0)  # it runs up to the wait
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    slots.release()
    # Exactly one slot: it can be taken, and then there is no other.
    assert not slots.locked()
    await slots.acquire()
    assert slots.locked()


async def test_cancelling_before_the_thread_starts_extracts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The loop's only worker thread is busy, so the page's work is queued.
    extracted: list[bool] = []
    run_worker = simplify.run_worker

    def spy(*args: Any, **kwargs: Any) -> Any:
        result = run_worker(*args, **kwargs)
        extracted.append(True)
        return result

    monkeypatch.setattr(simplify, "run_worker", spy)
    executor = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(executor)
    unblock = threading.Event()
    blocked = threading.Event()

    def block() -> None:
        blocked.set()
        unblock.wait(PATIENCE)

    executor.submit(block)
    await until(blocked.is_set, "the thread to be busy")
    slots = asyncio.Semaphore(1)
    task = asyncio.ensure_future(server_module._simplify(PAGE, HTML, False, slots))
    await until(lambda: executor._work_queue.qsize() == 1, "the work to be queued")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert slots.locked()
    unblock.set()
    await until(lambda: not slots.locked(), "the slot to be released")
    assert extracted == []
    await slots.acquire()
    assert slots.locked()
