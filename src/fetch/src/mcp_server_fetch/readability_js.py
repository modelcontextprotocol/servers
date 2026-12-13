# Runs Mozilla's Readability.js (readabilipy's `ExtractArticle.js`) under
# Node.js in a subprocess the server controls, instead of through readabilipy's
# own wrapper (`simple_json_from_html_string(use_readability=True)`).
#
# readabilipy's wrapper had four defects for a stdio MCP server, each fixed
# here rather than worked around at the call site:
#
# - No timeout (#5306). Its `subprocess.run` calls wait forever, so a Node.js
#   or npm that hangs stalled the tool call. Every process here runs under a
#   timeout, and on timeout its whole process tree is killed (a process group
#   on POSIX, `taskkill /T` on Windows), so nothing is left running.
# - Child output on fd 1 (#5310). Its `npm install` inherits the server's
#   stdout, which over stdio is the JSON-RPC channel, and it `print`s Node's
#   stderr to stdout on a failure. Here every child gets stdin from the null
#   device (it must never read the server's JSON-RPC input either) and pipes
#   for stdout and stderr; whatever a child prints is forwarded to stderr.
# - npm not found on Windows (#5313). It runs a bare `npm`, which Windows'
#   `CreateProcess` does not resolve to `npm.cmd`. Here `node` and `npm` are
#   resolved to a full path with `find_on_path`, which honours `PATHEXT`.
#
# `find_on_path` walks only the absolute entries of `PATH`, never the current
# directory (#5752). `shutil.which` cannot be used for this: on Windows it
# searches the working directory before `PATH` (Python 3.11 always, 3.12+
# unless `NoDefaultCurrentDirectoryInExePath` is set), so a `node.exe` or
# `npm.cmd` in the directory the server was started from would run instead.
# For the same reason `taskkill` is started by its full path in System32, and
# each child on Windows gets `NoDefaultCurrentDirectoryInExePath=1`, so that a
# `cmd.exe` running `npm.cmd` does not look in its working directory either.
# - A failed Readability.js run raised out of the tool call. Here any failure
#   (no Node.js, an old one, no npm, a failed install, a timeout, a crash, bad
#   output) returns None, and the caller falls back to readabilipy's
#   pure-Python extractor, with the reason written to stderr.
#
# readabilipy >= 0.3.0 ships only `package.json` for its JavaScript and runs
# `npm install` on first use, which reaches the npm registry during a tool call
# (#4830). That stays the behaviour (the README states it), but the install now
# runs at most once per process, under a lock and a timeout. It installs into
# readabilipy's own `javascript` directory, so dependencies an operator
# installed there ahead of time (the README says how) are found and nothing is
# fetched.
#
# What a child produces is read only up to a limit: its stdout and stderr are
# collected into bounded buffers (the rest is drained and dropped, so the child
# is never blocked on a full pipe), and Readability.js's article.json is read
# up to ARTICLE_LIMIT_BYTES, over which the run counts as failed.
#
# Everything here is synchronous: the caller runs extraction in a worker
# thread (`asyncio.to_thread`), so the server's event loop never waits on it.
#
# A thread cannot be cancelled, so the caller passes each request's work a
# `cancel` event and sets it when the client cancels the request (#5838).
# `_run` checks it before it starts a process and every POLL_INTERVAL_SECONDS
# while it waits for one; once it is set, the process tree is killed and reaped
# as on a timeout, and `ExtractionCancelled` is raised. Raising, where every
# other failure returns None, is what keeps a cancelled request from falling
# back on the next extractor, or logging that it does.
#
# The Node.js probe and its one-time npm install are the exception: they are
# the process's, not the request's. Their result is kept for every later
# request, others may be waiting for them, and a client that gives up sooner
# than npm needs would otherwise kill each attempt and never get one
# finished. So a cancel lets them run on, under their own timeouts, and the
# request whose thread runs them stops when they end. A request that is only
# waiting for another's probe stops waiting at once.

from __future__ import annotations

import json
import ntpath
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import IO, Any

import readabilipy

from . import memory

# How long one Readability.js run may take before it is killed.
EXTRACT_TIMEOUT_SECONDS = 30.0
# How long the one-time `npm install` of readabilipy's JavaScript may take.
INSTALL_TIMEOUT_SECONDS = 120.0
# How long `node -v` may take.
VERSION_TIMEOUT_SECONDS = 10.0
# How long cleanup after a timeout may wait: for `taskkill`, and for the
# killed child to be reaped.
KILL_TIMEOUT_SECONDS = 5.0
# How often a wait looks at the request's `cancel` event.
POLL_INTERVAL_SECONDS = 0.05
# How much of a child's stdout, and of its stderr, is kept. It is only ever
# logged (npm's progress, Node.js's error), so a megabyte is plenty.
OUTPUT_LIMIT_BYTES = 1024 * 1024
# The most of Readability.js's article.json that is read: several times the
# server's 5 MiB read limit, which an ordinary page's article stays well
# within. A larger one is treated as a failed run, and the pure-Python
# extractor is used.
ARTICLE_LIMIT_BYTES = 20 * 1024 * 1024
# How long reading a child's output may continue after the child exits: a
# process it started can keep the pipes open.
DRAIN_TIMEOUT_SECONDS = 5.0
# readabilipy's `package.json` declares `"engines": {"node": ">=14.0.0"}`.
MIN_NODE_MAJOR = 14
# What `ExtractArticle.js` requires; all three present means installed.
JS_DEPENDENCIES = ("@mozilla/readability", "jsdom", "minimist")

_probe_lock = threading.Lock()
_probed = False
_node: str | None = None


class ExtractionCancelled(Exception):
    """The request this work was for has been cancelled, so the work stopped."""


def raise_if_cancelled(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise ExtractionCancelled


def javascript_dir() -> Path:
    """readabilipy's `javascript` directory: `ExtractArticle.js` and `node_modules`."""
    return Path(readabilipy.__file__).parent / "javascript"


def _log(message: str) -> None:
    # stderr only: stdout is the JSON-RPC channel.
    print(f"mcp-server-fetch: {message}", file=sys.stderr, flush=True)


def _forward(output: str) -> None:
    """Copy a child's captured output to stderr, never to stdout."""
    if output:
        sys.stderr.write(output if output.endswith("\n") else output + "\n")
        sys.stderr.flush()


def find_on_path(name: str, path: str | None = None) -> str | None:
    """The full path of the program ``name`` in an absolute entry of ``path``
    (default: ``PATH``), or None. Relative entries and the current directory
    are never searched; on Windows each ``PATHEXT`` extension is tried, as the
    shell would."""
    if path is None:
        path = os.environ.get("PATH", os.defpath)
    entries = [entry for entry in path.split(os.pathsep) if os.path.isabs(entry)]
    names = [name]
    if sys.platform == "win32":
        extensions = [
            ext
            for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
            if ext
        ]
        if not any(name.lower().endswith(ext.lower()) for ext in extensions):
            names = [name + ext for ext in extensions]
    for entry in entries:
        for candidate in names:
            path = os.path.join(entry, candidate)
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path
    return None


def _taskkill() -> str:
    """The full path of Windows' ``taskkill.exe``, never a lookup of the bare name."""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return ntpath.join(root, "System32", "taskkill.exe")


def _child_env() -> dict[str, str] | None:
    """The environment for a child: the server's own, plus, on Windows,
    ``NoDefaultCurrentDirectoryInExePath`` so a ``cmd.exe`` it runs does not
    search its working directory for programs. None (inherit) elsewhere."""
    if sys.platform != "win32":
        return None
    return {**os.environ, "NoDefaultCurrentDirectoryInExePath": "1"}


def _kill_group(pgid: int) -> None:
    """Kill the process group ``pgid``, if it still has members (POSIX only)."""
    if sys.platform != "win32":
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # No such group, or (macOS's EPERM) only exited processes in it,
            # as when the child ends by itself just before it is killed.
            pass


def _kill_tree(proc: subprocess.Popen[Any]) -> None:
    """Kill ``proc`` and everything it started (npm runs node, `npm.cmd` runs cmd)."""
    if sys.platform == "win32":
        try:
            subprocess.run(
                [_taskkill(), "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=KILL_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError):
            # taskkill could not start or did not finish: the direct child
            # is still killed below.
            pass
    else:
        # start_new_session made the child a process-group leader.
        _kill_group(proc.pid)
    # Whatever the tree kill did, the direct child is certainly gone after this.
    proc.kill()


def _collect(stream: IO[bytes], into: bytearray, limit: int) -> None:
    """Read ``stream`` to its end, keeping at most ``limit`` bytes of it."""
    with stream:
        # os.read returns whatever is available, rather than waiting for a
        # full buffer as the file object's read does.
        while chunk := os.read(stream.fileno(), 65536):
            if len(into) < limit:
                into += chunk[: limit - len(into)]


def _feed(stream: IO[bytes], data: bytes, stop: threading.Event) -> None:
    """Write ``data`` to a child's stdin in chunks, then close it. Stops early
    when ``stop`` is set (the child is being killed) or the child stops reading."""
    try:
        with stream:
            view = memoryview(data)
            while view and not stop.is_set():
                written = os.write(stream.fileno(), view[:65536])
                view = view[written:]
    except OSError:
        # The child exited, or was killed, before reading it all.
        pass


def _join(
    thread: threading.Thread, timeout: float, cancel: threading.Event | None
) -> bool:
    """Wait for ``thread`` to end, or for ``timeout`` seconds: False when
    ``cancel`` is set first, with the thread still running."""
    deadline = time.monotonic() + timeout
    while thread.is_alive() and (remaining := deadline - time.monotonic()) > 0:
        if cancel is not None and cancel.is_set():
            return False
        thread.join(min(POLL_INTERVAL_SECONDS, remaining))
    return True


def _wait(
    proc: subprocess.Popen[Any],
    timeout: float,
    memory_limit: int | None,
    cancel: threading.Event | None,
) -> str | None:
    """Wait for ``proc`` to exit: None when it did, else why it must be killed.

    Where the parent has to watch a child's memory (`memory.watcher`, macOS),
    a ``memory_limit`` is enforced by reading it between short waits; a
    ``cancel`` event is looked at between them too. With neither, it is one
    wait."""
    watch = memory.watcher() if memory_limit is not None else None
    interval = timeout
    if cancel is not None:
        interval = min(interval, POLL_INTERVAL_SECONDS)
    if watch is not None:
        interval = min(interval, memory.POLL_INTERVAL_SECONDS)
    deadline = time.monotonic() + timeout
    while (remaining := deadline - time.monotonic()) > 0:
        if cancel is not None and cancel.is_set():
            return "was working for a cancelled request"
        try:
            proc.wait(timeout=min(interval, remaining))
        except subprocess.TimeoutExpired:
            if watch is None or memory_limit is None:
                continue
            used = watch(proc.pid)
            if used is not None and used > memory_limit:
                return f"used more than {memory_limit} bytes of memory"
        else:
            return None
    return f"did not finish within {round(timeout, 1):g} s"


def _run(
    argv: list[str],
    timeout: float,
    cwd: Path | None = None,
    input: bytes | None = None,
    output_limit: int | None = None,
    memory_limit: int | None = None,
    cancel: threading.Event | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """Run ``argv`` detached from the server's stdio, or None if it could not
    start, did not finish within ``timeout`` seconds, or went over
    ``memory_limit`` bytes where the parent enforces it (it is killed then).

    Its stdin is ``input``, or the null device. Its stdout and stderr are
    returned decoded as UTF-8; stderr is cut at OUTPUT_LIMIT_BYTES, and
    stdout at ``output_limit`` (default OUTPUT_LIMIT_BYTES). A
    ``memory_limit`` is set by the kernel on Windows (`memory.limit_child`)
    and watched by this process on macOS (`memory.watcher`); on Linux the
    child is expected to lower its own limit.

    Raises `ExtractionCancelled` when ``cancel`` is set: without starting
    ``argv`` if it already is, or after killing it if it is set while it runs."""
    raise_if_cancelled(cancel)
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=_child_env(),
            stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # POSIX only (ignored on Windows): its own process group, so a
            # timeout can kill the processes it starts as well.
            start_new_session=True,
        )
    except OSError as e:
        raise_if_cancelled(cancel)
        _log(f"could not start {argv[0]}: {e}")
        return None
    release = _no_limit
    if memory_limit is not None:
        try:
            release = memory.limit_child(proc.pid, memory_limit)
        except OSError as e:
            # The time limit still bounds the child.
            _log(f"could not limit the memory of {Path(argv[0]).name}: {e}")
    try:
        done = _supervise(
            proc, argv, timeout, input, output_limit, memory_limit, cancel
        )
    finally:
        release()
    # Whether it was killed for this, or ended by itself just before: a
    # cancelled request's result, or failure, is not acted on.
    raise_if_cancelled(cancel)
    return done


def _no_limit() -> None:
    return None


def _supervise(
    proc: subprocess.Popen[bytes],
    argv: list[str],
    timeout: float,
    input: bytes | None,
    output_limit: int | None,
    memory_limit: int | None,
    cancel: threading.Event | None,
) -> subprocess.CompletedProcess[str] | None:
    """`_run`'s work once ``proc`` has started: feed it, collect its output,
    and wait for it, killing it on a timeout, over its memory limit, or once
    ``cancel`` is set."""
    out, err = bytearray(), bytearray()
    limits = (
        OUTPUT_LIMIT_BYTES if output_limit is None else output_limit,
        OUTPUT_LIMIT_BYTES,
    )
    # Threads, so that feeding a large input cannot deadlock against a child
    # blocked on writing its output.
    readers = [
        threading.Thread(target=_collect, args=(stream, buffer, limit), daemon=True)
        for stream, buffer, limit in (
            (proc.stdout, out, limits[0]),
            (proc.stderr, err, limits[1]),
        )
        if stream is not None
    ]
    stop_feeding = threading.Event()
    if input is not None and proc.stdin is not None:
        readers.append(
            threading.Thread(
                target=_feed, args=(proc.stdin, input, stop_feeding), daemon=True
            )
        )
    for reader in readers:
        reader.start()
    stopped = _wait(proc, timeout, memory_limit, cancel)
    if stopped is not None:
        stop_feeding.set()
        _kill_tree(proc)
        # Reap the child, but do not wait for the readers: a descendant that
        # left its process group (or survived taskkill) can hold the pipes
        # open forever. The daemon readers end when the pipes close.
        try:
            proc.wait(timeout=KILL_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        _log(f"{Path(argv[0]).name} {stopped} and was killed")
        return None
    for reader in readers:
        if not _join(reader, DRAIN_TIMEOUT_SECONDS, cancel):
            # The child has exited, but something it started holds the pipes.
            # Its process group outlives it on POSIX. On Windows its tree can
            # no longer be found, and its pid may already be another process's,
            # so there the wait only ends.
            _kill_group(proc.pid)
            break
    return subprocess.CompletedProcess(
        argv,
        proc.returncode,
        bytes(out).decode("utf-8", errors="replace"),
        bytes(err).decode("utf-8", errors="replace"),
    )


def read_file_capped(path: Path, limit: int) -> str | None:
    """``path`` decoded as UTF-8, or None when it is missing or over ``limit`` bytes."""
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except FileNotFoundError:
        return None
    if len(data) > limit:
        return None
    return data.decode("utf-8", errors="replace")


def _node_major(version: str) -> int | None:
    """The major version in `node -v` output (``v24.1.0``), or None."""
    head = version.strip().lstrip("v").split(".", 1)[0]
    return int(head) if head.isdigit() else None


def _dependencies_installed(jsdir: Path) -> bool:
    modules = jsdir / "node_modules"
    return all((modules / name / "package.json").is_file() for name in JS_DEPENDENCIES)


def _install_dependencies(jsdir: Path) -> bool:
    """`npm install` readabilipy's JavaScript dependencies; whether it worked."""
    npm = find_on_path("npm")
    if npm is None:
        _log(
            "npm was not found on PATH, so Readability.js's dependencies cannot be "
            f"installed in {jsdir}; using the pure-Python extractor"
        )
        return False
    _log(
        f"installing Readability.js's dependencies with npm in {jsdir} (first use; "
        "this contacts the npm registry)"
    )
    done = _run(
        [npm, "install", "--no-audit", "--no-fund"],
        timeout=INSTALL_TIMEOUT_SECONDS,
        cwd=jsdir,
    )
    if done is None:
        return False
    _forward(done.stdout)
    _forward(done.stderr)
    if done.returncode != 0 or not _dependencies_installed(jsdir):
        _log(
            f"npm install failed (exit {done.returncode}); using the pure-Python extractor"
        )
        return False
    return True


def _find_node() -> str | None:
    """A Node.js ready to run `ExtractArticle.js`, installing its dependencies
    if they are missing, or None (the reason is logged)."""
    node = find_on_path("node")
    if node is None:
        _log("Node.js was not found on PATH; using the pure-Python extractor")
        return None
    done = _run([node, "-v"], timeout=VERSION_TIMEOUT_SECONDS)
    major = _node_major(done.stdout) if done and done.returncode == 0 else None
    if major is None or major < MIN_NODE_MAJOR:
        _log(
            f"Node.js >= {MIN_NODE_MAJOR} is needed for Readability.js "
            f"({node} did not report one); using the pure-Python extractor"
        )
        return None
    jsdir = javascript_dir()
    if not _dependencies_installed(jsdir) and not _install_dependencies(jsdir):
        return None
    return node


def node_path(cancel: threading.Event | None = None) -> str | None:
    """The Node.js to run Readability.js with, or None to use pure Python.

    Probed once per process, under a lock, so concurrent first calls run one
    `npm install` between them. A failed probe is not retried until the server
    restarts, so a missing or broken Node.js costs one probe, not one per call.

    Once ``cancel`` is set, no probe is started and waiting for another call's
    ends, with `ExtractionCancelled`. A probe already running is not stopped:
    its result is every request's (see the top of this file).
    """
    global _probed, _node
    raise_if_cancelled(cancel)
    while not _probe_lock.acquire(timeout=POLL_INTERVAL_SECONDS):
        raise_if_cancelled(cancel)
    try:
        if not _probed:
            raise_if_cancelled(cancel)
            _node = _find_node()
            _probed = True
        return _node
    finally:
        _probe_lock.release()


def extract_article(
    html: str,
    timeout: float | None = None,
    cancel: threading.Event | None = None,
) -> str | None:
    """Readability.js's article HTML for ``html`` ("" when it finds none), or
    None when Readability.js is unavailable or failed, to fall back on.

    It runs for at most EXTRACT_TIMEOUT_SECONDS, or ``timeout`` when that is
    shorter (what is left of the page's deadline). Once ``cancel`` is set it is
    stopped, or not started, and `ExtractionCancelled` is raised."""
    raise_if_cancelled(cancel)
    limit = (
        EXTRACT_TIMEOUT_SECONDS
        if timeout is None
        else min(timeout, EXTRACT_TIMEOUT_SECONDS)
    )
    if limit <= 0:
        _log("no time is left for Readability.js; using the pure-Python extractor")
        return None
    node = node_path(cancel)
    if node is None:
        return None
    jsdir = javascript_dir()
    try:
        workdir = tempfile.TemporaryDirectory(
            prefix="mcp-server-fetch-", ignore_cleanup_errors=True
        )
    except OSError as e:
        # Readability.js reads and writes files; with no writable temporary
        # directory, the pure-Python extractor (which needs none) is used.
        _log(
            f"no temporary directory for Readability.js ({e}); using the "
            "pure-Python extractor for this page"
        )
        return None
    with workdir as tmp:
        page = Path(tmp, "page.html")
        result = Path(tmp, "article.json")
        page.write_text(html, encoding="utf-8")
        done = _run(
            [
                node,
                str(jsdir / "ExtractArticle.js"),
                "-i",
                str(page),
                "-o",
                str(result),
            ],
            timeout=limit,
            cwd=jsdir,
            cancel=cancel,
        )
        if done is None:
            _log(
                "Readability.js was stopped; using the pure-Python extractor for this "
                "page. Start the server with --no-readability-js to never use it."
            )
            return None
        if done.returncode != 0 or not result.is_file():
            _forward(done.stderr)
            _log(
                f"Readability.js failed (exit {done.returncode}); using the "
                "pure-Python extractor for this page"
            )
            return None
        output = read_file_capped(result, ARTICLE_LIMIT_BYTES)
        if output is None:
            _log(
                f"Readability.js wrote more than {ARTICLE_LIMIT_BYTES} bytes; using "
                "the pure-Python extractor for this page"
            )
            return None
        try:
            article = json.loads(output)
        except ValueError:
            _log(
                "Readability.js wrote unreadable output; using the pure-Python extractor"
            )
            return None
    # `Readability.parse()` returns null for a page with no article.
    content = article.get("content") if isinstance(article, dict) else None
    return content if isinstance(content, str) else ""
