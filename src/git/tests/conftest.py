"""Shared fixtures: temporary repositories and an in-process MCP client.

`connect()` drives the real `serve()` through the protocol without a
subprocess: `stdio_server` is patched to hand `serve()` the server side of a
pair of in-memory streams, and a `ClientSession` talks to the other side. Every
assertion is then made on what a client receives over the wire.
"""

import os
import shlex
import shutil
import stat
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import anyio
import git
import pytest
from mcp import ClientSession
from mcp.client.session import ListRootsFnT
from mcp.shared.memory import create_client_server_memory_streams
from pydantic import BaseModel

from mcp_server_git.server import serve


@pytest.fixture
def test_repository(tmp_path: Path) -> Iterator[git.Repo]:
    repo_path = tmp_path / "temp_test_repo"
    test_repo = git.Repo.init(repo_path)
    disable_autocrlf(test_repo)

    Path(repo_path / "test.txt").write_text("test")
    test_repo.index.add(["test.txt"])
    test_repo.index.commit("initial commit")

    yield test_repo

    # Close GitPython's persistent `git cat-file` processes first: on Windows
    # their cwd is inside the repository, so rmtree fails with WinError 32
    # (#4855, unblocks #1149).
    test_repo.close()
    rmtree(repo_path)


def disable_autocrlf(repo: git.Repo) -> None:
    """Commit and check out bytes unchanged, whatever the host's git config.

    Git for Windows defaults to `core.autocrlf=true`, which rewrites the
    fixtures' LF line endings to CRLF in the working tree, so diffs and `show`
    output carry CRLF there and nowhere else. Set it repo-locally, before
    anything is committed, so every OS sees the same bytes.
    """
    with repo.config_writer() as config:
        config.set_value("core", "autocrlf", "false")


def _clear_readonly_and_retry(func: Any, path: str, _exc_info: Any) -> None:
    # Git writes object files read-only; on Windows that makes them
    # undeletable (WinError 5) until the read-only bit is cleared.
    os.chmod(path, stat.S_IWRITE)
    func(path)


def rmtree(path: Path) -> None:
    """`shutil.rmtree` that also removes git's read-only files on Windows.

    Uses `onerror`, not `onexc`: the server pins Python 3.10, and `onexc` is
    3.12+.
    """
    shutil.rmtree(path, onerror=_clear_readonly_and_retry)


def make_repo(path: Path) -> git.Repo:
    """A repository on branch `main` with one commit of `test.txt`."""
    repo = git.Repo.init(path, initial_branch="main")
    disable_autocrlf(repo)
    with repo.config_writer() as config:
        config.set_value("user", "name", "Test User")
        config.set_value("user", "email", "test@example.com")
    (path / "test.txt").write_text(
        "line 1\nline 2\nline 3\nline 4\nline 5\n", newline="\n"
    )
    repo.index.add(["test.txt"])
    repo.index.commit("initial commit")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[git.Repo]:
    r = make_repo(tmp_path / "repo")
    yield r
    r.close()


@asynccontextmanager
async def connect(
    repository: Path | None,
    *,
    list_roots_callback: ListRootsFnT | None = None,
    initialize: bool = True,
) -> AsyncIterator[ClientSession]:
    """Run `serve(repository)` in-process and yield a connected client.

    The client is initialized unless `initialize=False`, for a test that
    inspects the initialize result itself.
    """
    async with create_client_server_memory_streams() as (
        client_streams,
        server_streams,
    ):

        @asynccontextmanager
        async def fake_stdio_server() -> AsyncIterator[Any]:
            yield server_streams

        with mock.patch("mcp.server.mcpserver.server.stdio_server", fake_stdio_server):
            async with anyio.create_task_group() as tg:
                tg.start_soon(serve, repository)
                async with ClientSession(
                    *client_streams, list_roots_callback=list_roots_callback
                ) as session:
                    if initialize:
                        await session.initialize()
                    yield session
                tg.cancel_scope.cancel()


def wire(model: BaseModel) -> dict[str, Any]:
    """A result as it travels on the wire, independent of SDK attribute names."""
    # exclude_unset: SDK v2 result models default fields the 2025-11-25 wire
    # does not carry (resultType, ttlMs, cacheScope), so only what the server
    # actually sent is compared.
    return model.model_dump(
        by_alias=True, mode="json", exclude_none=True, exclude_unset=True
    )


def text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    """The wire shape of a tool result holding a single text block."""
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def tool_error(tool: str, message: str) -> dict[str, Any]:
    """The wire shape of a tool's `ToolError`, as MCPServer reports it.

    MCPServer prefixes the tool's own message with the tool's name.
    """
    return text_result(f"Error executing tool {tool}: {message}", is_error=True)


posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="the payloads are POSIX shell scripts"
)


def root_of(repo: git.Repo) -> Path:
    assert repo.working_dir is not None
    return Path(repo.working_dir)


def commit_file(repo: git.Repo, name: str, content: str) -> None:
    (root_of(repo) / name).write_text(content, newline="\n")
    repo.git.add(name)
    repo.git.commit("-m", f"write {name}")


def record_gitlink(repo: git.Repo, path: str, sha: str) -> None:
    """Record `path` as a gitlink at `sha`, as a vendored tree carries one.

    No `.gitmodules` entry is needed for git to treat it as a submodule.
    """
    repo.git.update_index("--add", "--cacheinfo", f"160000,{sha},{path}")


def embed(repo: git.Repo, path: str) -> git.Repo:
    """A repository checked out at `path` inside `repo`, committed as a gitlink."""
    inner = make_repo(root_of(repo) / path)
    record_gitlink(repo, path, inner.head.commit.hexsha)
    repo.git.commit("-m", f"add {path}")
    return inner


class Payload:
    """A program that appends its first argument to a canary file.

    Tests that need a git-run program (a filter, a hook) to leave a trace use
    it. As a filter it passes its input through, and as a textconv it prints
    the file it is given, so it behaves like the real thing.
    """

    def __init__(self, directory: Path) -> None:
        directory.mkdir()
        self.canary = directory / "canary"
        self.script = directory / "payload.sh"
        canary = shlex.quote(str(self.canary))
        self.script.write_text(
            "#!/bin/sh\n"
            f'echo "$1" >> {canary}\n'
            'case "$1" in\n'
            "  filter) exec cat ;;\n"
            '  textconv) exec cat "$2" ;;\n'
            "esac\n"
            "exit 0\n"
        )
        self.script.chmod(self.script.stat().st_mode | stat.S_IEXEC)

    def command(self, tag: str) -> str:
        """A shell command line that runs the payload with `tag`."""
        return f"{shlex.quote(str(self.script))} {tag}"

    def install_hooks(self, repo: git.Repo, *names: str) -> None:
        hooks = Path(repo.git_dir) / "hooks"
        hooks.mkdir(exist_ok=True)
        for name in names:
            hook = hooks / name
            hook.write_text(f"#!/bin/sh\n{self.command(name)}\n")
            hook.chmod(hook.stat().st_mode | stat.S_IEXEC)

    def runs(self) -> list[str]:
        if not self.canary.exists():
            return []
        return self.canary.read_text().split()


@pytest.fixture
def payload(tmp_path: Path) -> Payload:
    return Payload(tmp_path / "payload")
