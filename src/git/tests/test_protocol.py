"""Characterization tests for mcp-server-git, driven through the protocol.

Each test runs the real `serve()` in-process (see `conftest.connect`) and
asserts on what a client receives: the wire JSON of the tool list and of each
tool result. They pin the server's *current* behavior on `mcp` 1.x, bugs
included, as the regression net for the SDK v2 port (#4851). A test that pins a
known bug says so and cites the issue (or says "no issue"); fixing the bug
means changing that test.
"""

import json
import re
import sys
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any
from unittest import mock
from unittest.mock import patch

import anyio
import git
import pytest
from conftest import commit_file, connect, make_repo, text_result, tool_error, wire
from mcp.client.session import ClientRequestContext
from mcp.shared.exceptions import MCPError
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp.types import INVALID_PARAMS, JSONRPCRequest, ListRootsResult, Root
from pydantic import FileUrl

from mcp_server_git.server import serve

SNAPSHOTS = Path(__file__).parent / "snapshots"

# What the server advertises in either era. MCPServer serves prompt and
# resource lists (the git prompts, #5195; no resources), so both appear;
# nothing ever changes, so no listChanged.
CAPABILITIES = {
    "prompts": {"listChanged": False},
    "resources": {"listChanged": False, "subscribe": False},
    "tools": {"listChanged": False},
}


def root_of(repo: git.Repo) -> Path:
    assert repo.working_dir is not None
    return Path(repo.working_dir)


async def call(
    repository: Path | None, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """One tool call against a fresh server, as wire JSON."""
    async with connect(repository) as session:
        return wire(await session.call_tool(name, arguments))


def staged_paths(repo: git.Repo) -> set[str]:
    return set(repo.git.diff("--cached", "--name-only").splitlines())


# --------------------------------------------------------------------------
# Initialization and the tool list
# --------------------------------------------------------------------------


async def test_initialize_reports_package_version_as_server_version(repo: git.Repo):
    # #360: serverInfo.version is this package's version (from pyproject.toml
    # via the installed metadata), not the `mcp` SDK's.
    async with connect(root_of(repo), initialize=False) as session:
        init = wire(await session.initialize())
    assert init["serverInfo"] == {
        "name": "mcp-git",
        "version": version("mcp-server-git"),
    }
    assert version("mcp") != version("mcp-server-git")
    # MCPServer (#5174) always serves prompts/list and resources/list (the
    # resource list is empty here), so it advertises both beside tools.
    assert init["capabilities"] == CAPABILITIES


async def test_list_tools_matches_wire_snapshot():
    expected = json.loads((SNAPSHOTS / "list_tools.json").read_text())
    async with connect(None) as session:
        tools = wire(await session.list_tools())
    assert tools == expected


async def test_list_tools_names_in_order():
    async with connect(None) as session:
        tools = wire(await session.list_tools())["tools"]
    assert [t["name"] for t in tools] == [
        "git_status",
        "git_diff_unstaged",
        "git_diff_staged",
        "git_diff",
        "git_diff_summary",
        "git_commit",
        "git_add",
        "git_reset",
        "git_log",
        "git_create_branch",
        "git_checkout",
        "git_merge",
        "git_show",
        "git_branch",
        "git_remote",
    ]


async def test_every_tool_input_property_has_a_description():
    # #5647: a property with no description shows the model only its name.
    async with connect(None) as session:
        tools = wire(await session.list_tools())["tools"]
    missing = [
        f"{tool['name']}.{name}"
        for tool in tools
        for name, schema in tool["inputSchema"]["properties"].items()
        if not schema.get("description")
    ]
    assert missing == []


# --------------------------------------------------------------------------
# Protocol-level errors common to every tool
# --------------------------------------------------------------------------


async def test_missing_required_argument_is_input_validation_error(repo: git.Repo):
    # #5174: MCPServer validates arguments against the signature-derived
    # schema and reports pydantic's message, prefixed with the tool name.
    result = await call(None, "git_status", {})
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert text.startswith(
        "Error executing tool git_status: 1 validation error for statusArguments\n"
        "repo_path\n  Field required"
    )


async def test_unknown_tool_is_a_json_rpc_invalid_params_error(repo: git.Repo):
    # #5174: an unknown tool is a protocol error, JSON-RPC -32602, as the spec
    # requires (server/tools, "Error Handling"), not an isError result.
    async with connect(None) as session:
        with pytest.raises(MCPError) as exc:
            await session.call_tool("git_nope", {"repo_path": str(root_of(repo))})
    assert exc.value.error.code == INVALID_PARAMS
    assert exc.value.error.message == "Unknown tool: git_nope"


async def test_unknown_tool_without_repo_path_is_unknown_tool():
    # The name is checked before any argument is read, so a missing repo_path
    # does not mask it (#4994).
    async with connect(None) as session:
        with pytest.raises(MCPError) as exc:
            await session.call_tool("git_nope", {})
    assert exc.value.error.code == INVALID_PARAMS
    assert exc.value.error.message == "Unknown tool: git_nope"


async def test_nonexistent_repo_path_error_is_the_bare_path(tmp_path: Path):
    # NoSuchPathError's message is just the path.
    missing = tmp_path / "missing"
    assert await call(None, "git_status", {"repo_path": str(missing)}) == (
        tool_error("git_status", str(missing))
    )


async def test_non_repository_repo_path_error_is_the_bare_path(tmp_path: Path):
    # InvalidGitRepositoryError's message is just the path.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert await call(None, "git_status", {"repo_path": str(plain)}) == (
        tool_error("git_status", str(plain))
    )


async def test_repo_path_subdirectory_is_not_a_repository(repo: git.Repo):
    # git.Repo() is opened without search_parent_directories, so a directory
    # inside a working tree is rejected even though git itself accepts it.
    sub = root_of(repo) / "sub"
    sub.mkdir()
    assert await call(None, "git_status", {"repo_path": str(sub)}) == tool_error(
        "git_status", str(sub)
    )


# --------------------------------------------------------------------------
# git_status
# --------------------------------------------------------------------------


async def test_git_status_clean(repo: git.Repo):
    assert await call(None, "git_status", {"repo_path": str(root_of(repo))}) == (
        text_result(
            "Repository status:\nOn branch main\nnothing to commit, working tree clean"
        )
    )


async def test_git_status_reports_untracked_and_modified(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text("changed\n", newline="\n")
    (root / "new.txt").write_text("new\n", newline="\n")
    result = await call(None, "git_status", {"repo_path": str(root)})
    assert result == text_result(f"Repository status:\n{repo.git.status()}")
    text = result["content"][0]["text"]
    assert "modified:   test.txt" in text
    assert "new.txt" in text


# --------------------------------------------------------------------------
# git_diff_unstaged / git_diff_staged
# --------------------------------------------------------------------------


async def test_git_diff_unstaged(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text(
        "line 1\nline 2\nCHANGED\nline 4\nline 5\n", newline="\n"
    )
    result = await call(None, "git_diff_unstaged", {"repo_path": str(root)})
    assert result == text_result("Unstaged changes:\n" + repo.git.diff("--unified=3"))
    assert "-line 3\n+CHANGED" in result["content"][0]["text"]
    assert " line 1\n" in result["content"][0]["text"]


async def test_git_diff_unstaged_honors_context_lines(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text(
        "line 1\nline 2\nCHANGED\nline 4\nline 5\n", newline="\n"
    )
    result = await call(
        None, "git_diff_unstaged", {"repo_path": str(root), "context_lines": 0}
    )
    text = result["content"][0]["text"]
    assert "@@ -3 +3 @@" in text
    assert "\n line 1\n" not in text


async def test_git_diff_unstaged_empty(repo: git.Repo):
    assert await call(
        None, "git_diff_unstaged", {"repo_path": str(root_of(repo))}
    ) == text_result("Unstaged changes:\n")


async def test_git_diff_staged(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text(
        "line 1\nline 2\nCHANGED\nline 4\nline 5\n", newline="\n"
    )
    repo.index.add(["test.txt"])
    result = await call(None, "git_diff_staged", {"repo_path": str(root)})
    assert result == text_result(
        "Staged changes:\n" + repo.git.diff("--unified=3", "--cached")
    )
    assert "-line 3\n+CHANGED" in result["content"][0]["text"]


async def test_git_diff_staged_honors_context_lines(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text(
        "line 1\nline 2\nCHANGED\nline 4\nline 5\n", newline="\n"
    )
    repo.index.add(["test.txt"])
    result = await call(
        None, "git_diff_staged", {"repo_path": str(root), "context_lines": 0}
    )
    text = result["content"][0]["text"]
    assert "@@ -3 +3 @@" in text
    assert "\n line 2\n" not in text


async def test_git_diff_staged_empty(repo: git.Repo):
    assert await call(
        None, "git_diff_staged", {"repo_path": str(root_of(repo))}
    ) == text_result("Staged changes:\n")


# --------------------------------------------------------------------------
# git_diff
# --------------------------------------------------------------------------


async def test_git_diff_against_branch(repo: git.Repo):
    root = root_of(repo)
    repo.git.checkout("-b", "feature")
    (root / "test.txt").write_text(
        "line 1\nline 2\nFEATURE\nline 4\nline 5\n", newline="\n"
    )
    repo.index.add(["test.txt"])
    repo.index.commit("feature commit")
    result = await call(None, "git_diff", {"repo_path": str(root), "target": "main"})
    assert result == text_result(
        "Diff with main:\n" + repo.git.diff("--unified=3", "main")
    )
    assert "+FEATURE" in result["content"][0]["text"]


async def test_git_diff_honors_context_lines(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text(
        "line 1\nline 2\nCHANGED\nline 4\nline 5\n", newline="\n"
    )
    result = await call(
        None,
        "git_diff",
        {"repo_path": str(root), "target": "HEAD", "context_lines": 0},
    )
    assert result == text_result(
        "Diff with HEAD:\n" + repo.git.diff("--unified=0", "HEAD")
    )


@pytest.mark.parametrize("target", ["dev", "main..dev"])
async def test_git_diff_target_named_like_a_tracked_path(repo: git.Repo, target: str):
    """A branch that shares its name with a tracked file is still read as the
    revision (#5745): without "--" after it, git refused it as ambiguous."""
    root = root_of(repo)
    (root / "dev").write_text("dev v1\n", newline="\n")
    repo.index.add(["dev"])
    repo.index.commit("add dev")
    repo.git.branch("dev")
    repo.git.checkout("dev")
    (root / "dev").write_text("dev v2\n", newline="\n")
    repo.index.add(["dev"])
    repo.index.commit("change dev")
    repo.git.checkout("main")
    (root / "dev").write_text("dev v3\n", newline="\n")

    result = await call(None, "git_diff", {"repo_path": str(root), "target": target})
    assert result == text_result(
        f"Diff with {target}:\n" + repo.git.diff("--unified=3", target, "--")
    )
    text = result["content"][0]["text"]
    # Against the dev branch the working tree's v3 replaces dev's v2; across
    # main..dev the branch's v2 replaces main's v1.
    assert ("-dev v2\n+dev v3" in text) is (target == "dev")
    assert ("-dev v1\n+dev v2" in text) is (target == "main..dev")


@pytest.mark.parametrize(
    ("tool", "args", "model"),
    [
        ("git_diff_unstaged", {}, "diff_unstagedArguments"),
        ("git_diff_staged", {}, "diff_stagedArguments"),
        ("git_diff", {"target": "HEAD"}, "diffArguments"),
    ],
)
async def test_diff_tools_reject_negative_context_lines(
    repo: git.Repo, tool: str, args: dict[str, str], model: str
):
    # #5861: git accepts a negative --unified and prints hunk headers whose
    # line numbers point past the change. The schema's minimum makes
    # MCPServer reject it before the tool runs.
    root = root_of(repo)
    (root / "test.txt").write_text(
        "line 1\nline 2\nCHANGED\nline 4\nline 5\n", newline="\n"
    )
    result = await call(
        None, tool, {"repo_path": str(root), "context_lines": -1, **args}
    )
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith(
        f"Error executing tool {tool}: 1 validation error for {model}\n"
        "context_lines\n  Input should be greater than or equal to 0"
    )


async def test_git_diff_unknown_target_is_error(repo: git.Repo):
    assert await call(
        None, "git_diff", {"repo_path": str(root_of(repo)), "target": "nope"}
    ) == tool_error("git_diff", "Ref 'nope' did not resolve to an object")


async def test_git_diff_rejects_flag_injection(repo: git.Repo):
    assert await call(
        None,
        "git_diff",
        {"repo_path": str(root_of(repo)), "target": "--output=/tmp/evil"},
    ) == tool_error(
        "git_diff", "Invalid target: '--output=/tmp/evil' - cannot start with '-'"
    )


def _diverge(repo: git.Repo) -> None:
    """Give `main` and a new `feature` branch one commit each past their base."""
    root = root_of(repo)
    repo.git.checkout("-b", "feature")
    (root / "feature.txt").write_text("FEATURE\n", newline="\n")
    repo.index.add(["feature.txt"])
    repo.index.commit("feature commit")
    repo.git.checkout("main")
    (root / "main.txt").write_text("MAIN\n", newline="\n")
    repo.index.add(["main.txt"])
    repo.index.commit("main commit")


@pytest.mark.parametrize("target", ["main..feature", "main...feature"])
async def test_git_diff_accepts_revision_range(repo: git.Repo, target: str):
    """A range reaches `git diff` as given (#5194); rev_parse refuses it whole."""
    _diverge(repo)
    result = await call(
        None, "git_diff", {"repo_path": str(root_of(repo)), "target": target}
    )
    assert result == text_result(
        f"Diff with {target}:\n" + repo.git.diff("--unified=3", target)
    )
    text = result["content"][0]["text"]
    assert "+FEATURE" in text
    # Two dots compare the tips, so main's own commit shows as removed; three
    # dots start from the merge base, so it does not appear at all.
    assert ("-MAIN" in text) is (target == "main..feature")


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("main..nope", "Ref 'nope' did not resolve to an object"),
        ("nope...main", "Ref 'nope' did not resolve to an object"),
        (
            "main..-output=/tmp/evil",
            (
                "Invalid target: 'main..-output=/tmp/evil' - range endpoint "
                "'-output=/tmp/evil' cannot start with '-'"
            ),
        ),
        ("..", "Ref '..' did not resolve to an object"),
    ],
)
async def test_git_diff_range_endpoints_are_validated(
    repo: git.Repo, target: str, message: str
):
    """Each endpoint gets the single-target checks: it resolves, no leading '-'."""
    assert await call(
        None, "git_diff", {"repo_path": str(root_of(repo)), "target": target}
    ) == tool_error("git_diff", message)


def _diffed(result: dict[str, Any]) -> list[str]:
    """The `diff --git` header lines of a git_diff result."""
    assert result["isError"] is False
    lines = result["content"][0]["text"].splitlines()
    return [line for line in lines if line.startswith("diff --git ")]


def _change_files(repo: git.Repo, *names: str) -> None:
    """Commit each named file, then change each in the working tree."""
    root = root_of(repo)
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("before\n", newline="\n")
    repo.git.add("--all")
    repo.index.commit("add files")
    for name in names:
        (root / name).write_text("after\n", newline="\n")


@pytest.mark.parametrize(
    ("paths", "selected"),
    [
        # The case the issue reports: one package's file, without the others'.
        (["packages/chart/legend.js"], ["packages/chart/legend.js"]),
        # A directory, with and without a trailing slash, takes all under it.
        (["packages/chart"], ["packages/chart/legend.js", "packages/chart/sub/a.js"]),
        (["packages/chart/"], ["packages/chart/legend.js", "packages/chart/sub/a.js"]),
        # Several paths, in git's order; one that repeats another adds nothing.
        (
            ["packages/table/labels.js", "packages/chart/sub", "packages/chart/sub"],
            ["packages/chart/sub/a.js", "packages/table/labels.js"],
        ),
        # "." is every change, and ".." is fine while it stays inside.
        (
            ["."],
            [
                "packages/chart/legend.js",
                "packages/chart/sub/a.js",
                "packages/table/labels.js",
            ],
        ),
        (["packages/chart/../table"], ["packages/table/labels.js"]),
        # Unchanged, unknown, or below a file: nothing to show, not an error.
        (["test.txt"], []),
        (["nope.txt"], []),
        (["test.txt/below"], []),
    ],
)
async def test_git_diff_limited_to_paths(
    repo: git.Repo, paths: list[str], selected: list[str]
):
    """`paths` limits the patch to the files and directories named (#6023)."""
    _change_files(
        repo,
        "packages/chart/legend.js",
        "packages/chart/sub/a.js",
        "packages/table/labels.js",
    )
    result = await call(
        None,
        "git_diff",
        {"repo_path": str(root_of(repo)), "target": "HEAD", "paths": paths},
    )
    assert _diffed(result) == [f"diff --git a/{f} b/{f}" for f in selected]


async def test_git_diff_with_no_paths_is_the_whole_diff(repo: git.Repo):
    _change_files(repo, "a.txt", "b/c.txt")
    args = {"repo_path": str(root_of(repo)), "target": "HEAD"}
    omitted = await call(None, "git_diff", args)
    assert omitted == text_result(
        "Diff with HEAD:\n" + repo.git.diff("--unified=3", "HEAD")
    )
    assert await call(None, "git_diff", {**args, "paths": []}) == omitted


async def test_git_diff_paths_are_literal_names(repo: git.Repo):
    """No glob and no `:` magic: a name selects the file that has it, even one
    that would be read as a pattern, magic or an option, and nothing else."""
    odd = ["[a].txt", "--output=evil.txt"]
    if sys.platform != "win32":  # Windows allows no "*" or ":" in a name
        odd += ["*.txt", ":!a.txt", ":x"]
    _change_files(repo, "a.txt", *odd)
    args = {"repo_path": str(root_of(repo)), "target": "HEAD"}
    for name in odd:
        result = await call(None, "git_diff", {**args, "paths": [name]})
        assert _diffed(result) == [f"diff --git a/{name} b/{name}"]
    # With no file of that name, a pattern matches nothing.
    result = await call(None, "git_diff", {**args, "paths": ["[a-z].txt", ":/", "**"]})
    assert _diffed(result) == []
    assert not (root_of(repo) / "evil.txt").exists()


async def test_git_diff_paths_deleted_or_only_in_the_target(repo: git.Repo):
    root = root_of(repo)
    _diverge(repo)
    (root / "test.txt").unlink()
    args = {"repo_path": str(root), "paths": ["test.txt", "feature.txt"]}
    # test.txt is gone from the working tree; feature.txt was never on main.
    result = await call(None, "git_diff", {**args, "target": "feature"})
    assert _diffed(result) == [
        "diff --git a/feature.txt b/feature.txt",
        "diff --git a/test.txt b/test.txt",
    ]
    assert result["content"][0]["text"].count("deleted file mode") == 2
    # A range is limited in the same way: main.txt changed in it too.
    result = await call(None, "git_diff", {**args, "target": "main..feature"})
    assert _diffed(result) == ["diff --git a/feature.txt b/feature.txt"]


async def test_git_diff_takes_the_paths_git_diff_summary_lists(repo: git.Repo):
    """A summary's paths select the same files, a rename's two included."""
    root = root_of(repo)
    # Windows allows no tab in a name.
    names = ["日本語.txt"] + (["tab\tname.txt"] if sys.platform != "win32" else [])
    _change_files(repo, *names, "other.txt")
    repo.git.mv("test.txt", "renamed.txt")
    args = {"repo_path": str(root), "target": "HEAD"}
    summary = await call(None, "git_diff_summary", {**args, "scope": "revision"})
    files = {f["path"]: f for f in summary["structuredContent"]["files"]}
    assert files["renamed.txt"]["old_path"] == "test.txt"

    for name in names:
        assert name in files
        result = await call(None, "git_diff", {**args, "paths": [name]})
        assert len(_diffed(result)) == 1
        assert "-before\n+after" in result["content"][0]["text"]
    both = await call(None, "git_diff", {**args, "paths": ["test.txt", "renamed.txt"]})
    assert "rename from test.txt\nrename to renamed.txt" in both["content"][0]["text"]
    # git pairs a rename only within the paths it is given.
    new = await call(None, "git_diff", {**args, "paths": ["renamed.txt"]})
    assert "new file mode" in new["content"][0]["text"]


@pytest.mark.parametrize("extra", [[], ["test.txt"], ["../another.txt"]])
async def test_git_diff_refuses_paths_outside_the_repository(
    repo: git.Repo, extra: list[str]
):
    """git's own refusal, relative or absolute, alone or beside other paths:
    two outside paths do not become a comparison of two files (--no-index)."""
    root = root_of(repo)
    outside = root.parent / "outside.txt"
    outside.write_text("SECRET\n", newline="\n")
    (root.parent / "another.txt").write_text("ANOTHER\n", newline="\n")
    for path in ("../outside.txt", str(outside)):
        result = await call(
            root,
            "git_diff",
            {"repo_path": str(root), "target": "HEAD", "paths": [path, *extra]},
        )
        assert result["isError"] is True
        text = result["content"][0]["text"]
        assert "is outside repository" in text
        assert "SECRET" not in text


async def test_git_diff_absolute_path_inside_the_repository(repo: git.Repo):
    _change_files(repo, "a.txt", "b.txt")
    root = root_of(repo)
    result = await call(
        None,
        "git_diff",
        {"repo_path": str(root), "target": "HEAD", "paths": [str(root / "a.txt")]},
    )
    assert _diffed(result) == ["diff --git a/a.txt b/a.txt"]


@pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symbolic link needs a privilege"
)
async def test_git_diff_path_of_a_link_is_the_link_itself(repo: git.Repo):
    """A link is selected by its own name wherever it points, and a path never
    goes through one, so what lies behind it is not read."""
    root = root_of(repo)
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET\n", newline="\n")
    (root / "link").symlink_to("test.txt")
    repo.git.add("link")
    repo.index.commit("add link")
    (root / "link").unlink()
    (root / "link").symlink_to(outside)

    args = {"repo_path": str(root), "target": "HEAD"}
    result = await call(root, "git_diff", {**args, "paths": ["link"]})
    assert _diffed(result) == ["diff --git a/link b/link"]
    assert (
        f"-test.txt\n\\ No newline at end of file\n+{outside}"
        in (result["content"][0]["text"])
    )
    result = await call(root, "git_diff", {**args, "paths": ["link/secret.txt"]})
    assert result == text_result("Diff with HEAD:\n")


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("", "empty string is not a valid pathspec"),
        # Python's own words: "null byte", or "null character" on Windows.
        ("a\0b", "embedded null "),
    ],
)
async def test_git_diff_refuses_a_path_that_names_nothing(
    repo: git.Repo, path: str, message: str
):
    # An empty entry is refused, not read as the whole repository.
    _change_files(repo, "a.txt")
    result = await call(
        None,
        "git_diff",
        {"repo_path": str(root_of(repo)), "target": "HEAD", "paths": ["a.txt", path]},
    )
    assert result["isError"] is True
    assert message in result["content"][0]["text"]


async def test_git_diff_paths_in_a_linked_worktree(repo: git.Repo, tmp_path: Path):
    """Paths are relative to the worktree `repo_path` names, not the main one."""
    _change_files(repo, "a.txt", "b.txt")
    linked = tmp_path / "linked"
    repo.git.worktree("add", "--detach", str(linked))
    (linked / "a.txt").write_text("linked\n", newline="\n")
    args = {"repo_path": str(linked), "target": "HEAD"}
    result = await call(None, "git_diff", {**args, "paths": ["a.txt"]})
    assert _diffed(result) == ["diff --git a/a.txt b/a.txt"]
    assert "+linked" in result["content"][0]["text"]
    # The main worktree's copy is outside this one.
    outside = str(root_of(repo) / "a.txt")
    result = await call(None, "git_diff", {**args, "paths": [outside]})
    assert result["isError"] is True


async def test_git_diff_of_non_utf8_content_is_a_normal_result(repo: git.Repo):
    """A Latin-1 file's diff reaches the client with U+FFFD in place of the
    undecodable bytes, as git_show's does, and serializes as UTF-8 (#5193)."""
    root = root_of(repo)
    (root / "latin1.txt").write_bytes(b"caf\xe9\n")
    repo.index.add(["latin1.txt"])
    repo.index.commit("add Latin-1 file")
    (root / "latin1.txt").write_bytes(b"caf\xe9 na\xefve\n")
    result = await call(None, "git_diff_unstaged", {"repo_path": str(root)})
    assert result["isError"] is False
    text = result["content"][0]["text"]
    assert text.startswith("Unstaged changes:\ndiff --git a/latin1.txt b/latin1.txt")
    assert "-caf�\n+caf� na�ve" in text
    json.dumps(result, ensure_ascii=False).encode("utf-8")  # no lone surrogates


async def test_git_status_non_ascii_path_round_trips_through_git_add(
    repo: git.Repo,
):
    """Under git's default core.quotepath=true the name still comes back as
    written, so a client can pass it straight to git_add (#5129)."""
    root = root_of(repo)
    with repo.config_writer() as config:
        config.set_value("core", "quotepath", "true")
    (root / "日本語.txt").write_text("new\n", newline="\n")
    status = await call(None, "git_status", {"repo_path": str(root)})
    assert "\t日本語.txt\n" in status["content"][0]["text"]
    added = await call(
        None, "git_add", {"repo_path": str(root), "files": ["日本語.txt"]}
    )
    assert added["isError"] is False
    # Read the index directly: `staged_paths` lists through git, which would
    # octal-escape the name under the pinned core.quotepath.
    assert "日本語.txt" in {path for path, _stage in repo.index.entries}


# --------------------------------------------------------------------------
# git_commit
# --------------------------------------------------------------------------


async def test_git_commit_records_staged_changes(repo: git.Repo):
    root = root_of(repo)
    (root / "new.txt").write_text("new\n", newline="\n")
    repo.index.add(["new.txt"])
    result = await call(
        None, "git_commit", {"repo_path": str(root), "message": "add new"}
    )
    head = repo.head.commit
    assert result == text_result(
        f"Changes committed successfully with hash {head.hexsha}"
    )
    assert head.message == "add new"
    assert "new.txt" in head.stats.files


async def test_git_commit_with_nothing_staged_is_refused(repo: git.Repo):
    # #4762: with nothing staged, git_commit refuses, as `git commit` does
    # without --allow-empty, instead of writing an empty commit.
    root = root_of(repo)
    (root / "test.txt").write_text("edited but not staged\n", newline="\n")
    before = repo.head.commit
    result = await call(
        None, "git_commit", {"repo_path": str(root), "message": "claims a fix"}
    )
    assert result == tool_error(
        "git_commit",
        "No changes staged for commit. Use git_add to stage changes first; "
        "git_status shows what is currently staged.",
    )
    assert repo.head.commit == before
    assert repo.is_dirty()


# --------------------------------------------------------------------------
# git_add
# --------------------------------------------------------------------------


async def test_git_add_specific_files(repo: git.Repo):
    root = root_of(repo)
    (root / "a.txt").write_text("a\n", newline="\n")
    (root / "b.txt").write_text("b\n", newline="\n")
    result = await call(None, "git_add", {"repo_path": str(root), "files": ["a.txt"]})
    assert result == text_result("Files staged successfully")
    assert staged_paths(repo) == {"a.txt"}


async def test_git_add_dot_stages_everything(repo: git.Repo):
    root = root_of(repo)
    (root / "a.txt").write_text("a\n", newline="\n")
    (root / "b.txt").write_text("b\n", newline="\n")
    result = await call(None, "git_add", {"repo_path": str(root), "files": ["."]})
    assert result == text_result("Files staged successfully")
    assert staged_paths(repo) == {"a.txt", "b.txt"}


async def test_git_add_dot_never_stages_git_dir(repo: git.Repo):
    # Regression guard for #628: `git add .` must not stage `.git` itself.
    root = root_of(repo)
    (root / "a.txt").write_text("a\n", newline="\n")
    await call(None, "git_add", {"repo_path": str(root), "files": ["."]})
    entries = [str(path) for path, _stage in repo.index.entries]
    assert not any(p == ".git" or p.startswith(".git/") for p in entries)
    assert "a.txt" in entries


async def test_git_add_absolute_path_inside_repository(repo: git.Repo):
    root = root_of(repo)
    (root / "a.txt").write_text("a\n", newline="\n")
    result = await call(
        None, "git_add", {"repo_path": str(root), "files": [str(root / "a.txt")]}
    )
    assert result == text_result("Files staged successfully")
    assert staged_paths(repo) == {"a.txt"}


async def test_git_add_file_starting_with_dash_is_a_path(repo: git.Repo):
    # `--` separates the pathspec, so a dash-named file is staged, not parsed
    # as an option.
    root = root_of(repo)
    (root / "-n").write_text("dash\n", newline="\n")
    result = await call(None, "git_add", {"repo_path": str(root), "files": ["-n"]})
    assert result == text_result("Files staged successfully")
    assert staged_paths(repo) == {"-n"}


async def test_git_add_empty_list_is_rejected(repo: git.Repo):
    # #4763: `files: []` would run `git add --`, a no-op. The schema's
    # minItems makes MCPServer reject it before the tool runs.
    root = root_of(repo)
    (root / "test.txt").write_text("edited\n", newline="\n")
    result = await call(None, "git_add", {"repo_path": str(root), "files": []})
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith(
        "Error executing tool git_add: 1 validation error for addArguments\n"
        "files\n  List should have at least 1 item after validation, not 0"
    )
    assert staged_paths(repo) == set()


async def test_git_add_dot_on_clean_tree_reports_nothing_staged(repo: git.Repo):
    # #4763: nothing to stage, and the result says so.
    result = await call(
        None, "git_add", {"repo_path": str(root_of(repo)), "files": ["."]}
    )
    assert result == text_result(
        "No changes were staged: the given paths had nothing new to stage. "
        "git_status shows what is modified or untracked."
    )
    assert staged_paths(repo) == set()


async def test_git_add_nonexistent_file_is_git_error(repo: git.Repo):
    result = await call(
        None, "git_add", {"repo_path": str(root_of(repo)), "files": ["nope.txt"]}
    )
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "cmdline: git add -- nope.txt" in text
    assert "pathspec 'nope.txt' did not match any files" in text


async def test_git_add_rejects_relative_traversal(repo: git.Repo):
    # CVE-2026-27735: a path escaping the working tree is refused before git
    # runs.
    root = root_of(repo)
    (root.parent / "outside.txt").write_text("secret\n", newline="\n")
    result = await call(
        None, "git_add", {"repo_path": str(root), "files": ["../outside.txt"]}
    )
    assert result == tool_error(
        "git_add", f"Path '../outside.txt' is outside the repository '{root.resolve()}'"
    )
    assert staged_paths(repo) == set()


async def test_git_add_rejects_absolute_path_outside(repo: git.Repo):
    root = root_of(repo)
    outside = root.parent / "outside.txt"
    outside.write_text("secret\n", newline="\n")
    result = await call(
        None, "git_add", {"repo_path": str(root), "files": [str(outside)]}
    )
    assert result == tool_error(
        "git_add", f"Path '{outside}' is outside the repository '{root.resolve()}'"
    )


async def test_git_add_rejects_symlink_out_of_repository(repo: git.Repo):
    root = root_of(repo)
    outside = root.parent / "outside.txt"
    outside.write_text("secret\n", newline="\n")
    (root / "link.txt").symlink_to(outside)
    result = await call(
        None, "git_add", {"repo_path": str(root), "files": ["link.txt"]}
    )
    assert result == tool_error(
        "git_add", f"Path 'link.txt' is outside the repository '{root.resolve()}'"
    )


async def test_git_add_unresolvable_path_is_invalid_path(repo: git.Repo):
    # Path.resolve() raising (a symlink loop on some Pythons, an OS error)
    # becomes "Invalid path". Simulated so the test does not depend on which
    # Python versions raise for a loop.
    root = root_of(repo)
    real_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "unresolvable":
            raise OSError("simulated")
        return real_resolve(self, strict)

    with mock.patch.object(Path, "resolve", resolve):
        result = await call(
            None, "git_add", {"repo_path": str(root), "files": ["unresolvable"]}
        )
    assert result == tool_error("git_add", "Invalid path: 'unresolvable'")


# --------------------------------------------------------------------------
# git_reset
# --------------------------------------------------------------------------


async def test_git_reset_unstages_everything(repo: git.Repo):
    root = root_of(repo)
    (root / "a.txt").write_text("a\n", newline="\n")
    (root / "test.txt").write_text("edited\n", newline="\n")
    repo.index.add(["a.txt", "test.txt"])
    assert staged_paths(repo) == {"a.txt", "test.txt"}
    result = await call(None, "git_reset", {"repo_path": str(root)})
    assert result == text_result("All staged changes reset")
    assert staged_paths(repo) == set()
    # The working tree is untouched.
    assert (root / "test.txt").read_text() == "edited\n"


async def test_git_reset_on_an_unborn_branch(tmp_path: Path):
    """With no commits yet there is no HEAD to reset to (#5742): the index is
    emptied, the staged files become untracked, and their contents stay."""
    unborn = git.Repo.init(tmp_path / "unborn", initial_branch="main")
    try:
        root = root_of(unborn)
        (root / "hello.txt").write_text("hello\n", newline="\n")
        (root / "sub").mkdir()
        (root / "sub" / "b.txt").write_text("b\n", newline="\n")
        await call(None, "git_add", {"repo_path": str(root), "files": ["."]})
        assert set(unborn.index.entries) == {("hello.txt", 0), ("sub/b.txt", 0)}
        # A further edit after staging is kept too.
        (root / "hello.txt").write_text("edited\n", newline="\n")

        result = await call(None, "git_reset", {"repo_path": str(root)})
        assert result == text_result("All staged changes reset")
        assert not unborn.head.is_valid()
        assert unborn.index.entries == {}
        assert set(unborn.untracked_files) == {"hello.txt", "sub/b.txt"}
        assert (root / "hello.txt").read_text() == "edited\n"

        # Nothing staged: a second reset is still a success.
        result = await call(None, "git_reset", {"repo_path": str(root)})
        assert result == text_result("All staged changes reset")
    finally:
        unborn.close()


# What git keeps in the git directory while an operation is in progress.
IN_PROGRESS_STATE = (
    "MERGE_HEAD",
    "MERGE_MODE",
    "MERGE_MSG",
    "MERGE_AUTOSTASH",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
)


def in_progress_state(repo: git.Repo) -> set[str]:
    return {name for name in IN_PROGRESS_STATE if (Path(repo.git_dir) / name).exists()}


def diverge(repo: git.Repo) -> None:
    """Commit conflicting edits of test.txt on `side` and on `main`."""
    repo.git.checkout("-b", "side")
    commit_file(repo, "test.txt", "side\n")
    repo.git.checkout("main")
    commit_file(repo, "test.txt", "main\n")
    commit_file(repo, "test.txt", "main again\n")


@pytest.mark.parametrize(
    ("operation", "state"),
    [
        (("merge", "side"), {"MERGE_HEAD", "MERGE_MODE", "MERGE_MSG"}),
        (("cherry-pick", "side"), {"CHERRY_PICK_HEAD", "MERGE_MSG"}),
        (("revert", "--no-edit", "HEAD~1"), {"REVERT_HEAD", "MERGE_MSG"}),
    ],
    ids=["merge", "cherry-pick", "revert"],
)
async def test_git_reset_ends_an_operation_in_progress(
    repo: git.Repo, operation: tuple[str, ...], state: set[str]
):
    """As `git reset` does (#5973). A MERGE_HEAD left behind would make the
    next git_commit record a merge, even with nothing staged."""
    diverge(repo)
    head = repo.head.commit
    with pytest.raises(git.GitCommandError):
        repo.git.execute(["git", *operation])
    assert in_progress_state(repo) == state
    conflicted = (root_of(repo) / "test.txt").read_text()
    assert "<<<<<<<" in conflicted

    path = str(root_of(repo))
    result = await call(None, "git_reset", {"repo_path": path})
    assert result == text_result("All staged changes reset")
    assert in_progress_state(repo) == set()
    assert staged_paths(repo) == set()
    assert repo.index.unmerged_blobs() == {}
    # The working tree is untouched, conflict markers included.
    assert (root_of(repo) / "test.txt").read_text() == conflicted

    result = await call(None, "git_commit", {"repo_path": path, "message": "regular"})
    assert result["isError"] is True
    assert "No changes staged for commit" in result["content"][0]["text"]
    assert repo.head.commit == head


async def test_git_reset_keeps_the_autostash_of_the_merge_it_ends(repo: git.Repo):
    """The local changes `git merge --autostash` set aside are moved to the
    stash list, as `git reset` does, not dropped with the merge state."""
    commit_file(repo, "other.txt", "other\n")
    diverge(repo)
    (root_of(repo) / "other.txt").write_text("local edit\n", newline="\n")
    with pytest.raises(git.GitCommandError):
        repo.git.merge("--autostash", "side")
    assert "MERGE_AUTOSTASH" in in_progress_state(repo)

    result = await call(None, "git_reset", {"repo_path": str(root_of(repo))})
    assert result == text_result("All staged changes reset")
    assert in_progress_state(repo) == set()
    assert repo.git.show("stash@{0}:other.txt") == "local edit"


async def test_git_reset_ends_a_cherry_pick_on_an_unborn_branch(repo: git.Repo):
    diverge(repo)
    repo.git.checkout("--orphan", "unborn")
    repo.git.rm("-rf", ".")
    with pytest.raises(git.GitCommandError):
        repo.git.execute(["git", "cherry-pick", "side"])
    assert in_progress_state(repo) == {"CHERRY_PICK_HEAD", "MERGE_MSG"}

    result = await call(None, "git_reset", {"repo_path": str(root_of(repo))})
    assert result == text_result("All staged changes reset")
    assert in_progress_state(repo) == set()
    assert not repo.head.is_valid()
    assert repo.index.entries == {}
    assert (root_of(repo) / "test.txt").read_text() == "side\n"


async def test_git_reset_in_a_linked_worktree(repo: git.Repo, tmp_path: Path):
    # Its index and MERGE_HEAD are its own, under `.git/worktrees/`; the main
    # worktree's are left alone.
    diverge(repo)
    repo.git.worktree("add", "-b", "linked", str(tmp_path / "linked"))
    (root_of(repo) / "staged.txt").write_text("staged\n", newline="\n")
    repo.git.add("staged.txt")
    with git.Repo(tmp_path / "linked") as linked:
        with pytest.raises(git.GitCommandError):
            linked.git.merge("side")
        assert "MERGE_HEAD" in in_progress_state(linked)

        result = await call(None, "git_reset", {"repo_path": str(root_of(linked))})
        assert result == text_result("All staged changes reset")
        assert in_progress_state(linked) == set()
        assert staged_paths(linked) == set()
    assert staged_paths(repo) == {"staged.txt"}


async def test_git_reset_with_a_file_named_head(repo: git.Repo):
    # `git reset HEAD` would be refused as ambiguous here.
    commit_file(repo, "HEAD", "committed\n")
    (root_of(repo) / "HEAD").write_text("edited\n", newline="\n")
    repo.git.add("HEAD")
    assert staged_paths(repo) == {"HEAD"}

    result = await call(None, "git_reset", {"repo_path": str(root_of(repo))})
    assert result == text_result("All staged changes reset")
    assert staged_paths(repo) == set()
    assert (root_of(repo) / "HEAD").read_text() == "edited\n"


# --------------------------------------------------------------------------
# git_log
# --------------------------------------------------------------------------


def log_entry(commit: git.Commit) -> str:
    return (
        f"Commit: {commit.hexsha}\n"
        f"Author: {commit.author}\n"
        f"Date: {commit.authored_datetime}\n"
        f"Message: {commit.message}\n"
    )


def add_commits(repo: git.Repo, n: int) -> list[git.Commit]:
    root = root_of(repo)
    commits = []
    for i in range(n):
        (root / f"f{i}.txt").write_text(f"{i}\n", newline="\n")
        repo.index.add([f"f{i}.txt"])
        commits.append(repo.index.commit(f"commit {i}\n\nbody {i}"))
    return commits


# #5552: what git_log returns when a timestamp filter matches nothing.
NO_COMMITS_IN_RANGE = (
    "Commit history:\n"
    "No commits match the given start_timestamp/end_timestamp. "
    "Omit both to see the latest commits."
)


async def test_git_log_default(repo: git.Repo):
    commits = add_commits(repo, 2)
    initial = repo.head.commit.parents[0].parents[0]
    result = await call(None, "git_log", {"repo_path": str(root_of(repo))})
    assert result == text_result(
        "Commit history:\n"
        + "\n".join(log_entry(c) for c in [commits[1], commits[0], initial])
    )
    text = result["content"][0]["text"]
    assert "Author: Test User\n" in text
    assert "Message: commit 1\n\nbody 1\n" in text


async def test_git_log_max_count(repo: git.Repo):
    commits = add_commits(repo, 3)
    result = await call(
        None, "git_log", {"repo_path": str(root_of(repo)), "max_count": 1}
    )
    assert result == text_result("Commit history:\n" + log_entry(commits[2]))


@pytest.mark.parametrize("max_count", [-1, 0])
async def test_git_log_rejects_non_positive_max_count(repo: git.Repo, max_count: int):
    # #5214: git reads a negative -n as "no limit" and 0 as nothing, so either
    # used to succeed with the wrong commits. The schema's minimum makes
    # MCPServer reject them before the tool runs.
    add_commits(repo, 3)
    result = await call(
        None, "git_log", {"repo_path": str(root_of(repo)), "max_count": max_count}
    )
    assert result["isError"] is True
    assert result["content"][0]["text"].startswith(
        "Error executing tool git_log: 1 validation error for logArguments\n"
        "max_count\n  Input should be greater than or equal to 1"
    )


async def test_git_log_max_count_beyond_history_returns_all(repo: git.Repo):
    # #5214: the bound is a minimum only; a count above the history's length
    # still returns every commit rather than an error.
    commits = add_commits(repo, 2)
    initial = repo.head.commit.parents[0].parents[0]
    result = await call(
        None, "git_log", {"repo_path": str(root_of(repo)), "max_count": 100}
    )
    assert result == text_result(
        "Commit history:\n"
        + "\n".join(log_entry(c) for c in [commits[1], commits[0], initial])
    )


async def test_git_log_timestamps_filter(repo: git.Repo):
    root = str(root_of(repo))
    future = await call(
        None, "git_log", {"repo_path": root, "start_timestamp": "2099-01-01"}
    )
    assert future == text_result(NO_COMMITS_IN_RANGE)
    past = await call(
        None, "git_log", {"repo_path": root, "end_timestamp": "2000-01-01"}
    )
    assert past == text_result(NO_COMMITS_IN_RANGE)
    both = await call(
        None,
        "git_log",
        {
            "repo_path": root,
            "start_timestamp": "2000-01-01",
            "end_timestamp": "2099-01-01",
        },
    )
    assert both == text_result("Commit history:\n" + log_entry(repo.head.commit))


# US Eastern as a POSIX rule, so no time zone database is needed.
EASTERN = "EST5EDT,M3.2.0,M11.1.0"


def commit_at(repo: git.Repo, date: str, *, root: bool = False) -> None:
    """An empty commit dated `date`, with the date as its message."""
    when = datetime.fromisoformat(date)
    repo.index.commit(
        date, parent_commits=[] if root else None, author_date=when, commit_date=when
    )


async def logged_subjects(repo: git.Repo, **filters: str) -> list[str]:
    result = await call(
        None, "git_log", {"repo_path": str(root_of(repo)), "max_count": 50, **filters}
    )
    text = result["content"][0]["text"]
    return [
        line.removeprefix("Message: ")
        for line in reversed(text.splitlines())
        if line.startswith("Message: ")
    ]


@pytest.mark.parametrize("asked_at", ["00:00:00", "09:00:00", "23:59:59"])
@pytest.mark.parametrize(
    ("tz", "day", "before", "within", "after"),
    [
        (
            "UTC",
            "2025-03-28",
            "2025-03-27T23:59:59+00:00",
            [
                "2025-03-28T00:00:00+00:00",
                "2025-03-28T12:00:00+00:00",
                "2025-03-28T23:59:59+00:00",
            ],
            "2025-03-29T00:00:00+00:00",
        ),
        # The day is the server's, not the one the commit was made in: these
        # are written in UTC, where the last two fall on March 29.
        (
            EASTERN,
            "2025-03-28",
            "2025-03-28T03:59:59+00:00",
            [
                "2025-03-28T04:00:00+00:00",
                "2025-03-29T00:00:00+00:00",
                "2025-03-29T03:59:59+00:00",
            ],
            "2025-03-29T04:00:00+00:00",
        ),
        # Clocks go forward: a 23-hour day.
        (
            EASTERN,
            "2025-03-09",
            "2025-03-08T23:59:59-05:00",
            ["2025-03-09T00:00:00-05:00", "2025-03-09T23:59:59-04:00"],
            "2025-03-10T00:00:00-04:00",
        ),
        # Clocks go back: a 25-hour day.
        (
            EASTERN,
            "2025-11-02",
            "2025-11-01T23:59:59-04:00",
            ["2025-11-02T00:00:00-04:00", "2025-11-02T23:59:59-05:00"],
            "2025-11-03T00:00:00-05:00",
        ),
    ],
    ids=["utc", "eastern", "eastern-23h-day", "eastern-25h-day"],
)
async def test_git_log_plain_date_covers_the_whole_local_day(
    repo: git.Repo,
    monkeypatch: pytest.MonkeyPatch,
    asked_at: str,
    tz: str,
    day: str,
    before: str,
    within: list[str],
    after: str,
):
    # #6041: git gives a date without a time the current time of day, so the
    # same call returned different commits at each hour. GIT_TEST_DATE_NOW is
    # the clock git reads, so the result here is proved for three hours.
    now = datetime.fromisoformat(f"2025-12-30T{asked_at}+00:00")
    monkeypatch.setenv("GIT_TEST_DATE_NOW", str(int(now.timestamp())))
    monkeypatch.setenv("TZ", tz)
    commit_at(repo, before, root=True)
    for date in [*within, after]:
        commit_at(repo, date)

    assert await logged_subjects(repo, start_timestamp=day, end_timestamp=day) == within
    assert await logged_subjects(repo, start_timestamp=day) == [*within, after]
    assert await logged_subjects(repo, end_timestamp=day) == [before, *within]
    # Git ignores the space around a date, so it is still a plain date.
    padded = f" {day}\n"
    assert (
        await logged_subjects(repo, start_timestamp=padded, end_timestamp=padded)
        == within
    )


async def test_git_log_plain_date_the_month_does_not_have(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    # Git moves February 30 to March 2 rather than refusing it. That is still
    # how it is read; only the time of day is no longer the clock's.
    monkeypatch.setenv("TZ", "UTC")
    day = ["2025-03-02T00:00:00+00:00", "2025-03-02T23:59:59+00:00"]
    commit_at(repo, "2025-03-01T23:59:59+00:00", root=True)
    for date in [*day, "2025-03-03T00:00:00+00:00"]:
        commit_at(repo, date)

    assert (
        await logged_subjects(
            repo, start_timestamp="2025-02-30", end_timestamp="2025-02-30"
        )
        == day
    )


async def test_git_log_other_formats_reach_git_unchanged(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    # Asked at 09:00 on 2025-03-29. Only YYYY-MM-DD means a whole day: a date
    # in another form without a time still takes the current time of day.
    now = datetime.fromisoformat("2025-03-29T09:00:00+00:00")
    monkeypatch.setenv("GIT_TEST_DATE_NOW", str(int(now.timestamp())))
    monkeypatch.setenv("TZ", "UTC")
    early, exact, late = (f"2025-03-28T{h}:00:00+00:00" for h in ("08", "09", "10"))
    commit_at(repo, early, root=True)
    commit_at(repo, exact)
    commit_at(repo, late)

    for value in (
        "2025-03-28T09:00:00",
        "2025-03-28T11:00:00+02:00",
        "Mar 28 2025",
        "2025/03/28",
        "yesterday",
        "1 day ago",
    ):
        assert await logged_subjects(repo, start_timestamp=value) == [exact, late]
        assert await logged_subjects(repo, end_timestamp=value) == [early, exact]


async def test_git_log_empty_window_names_the_filter(repo: git.Repo):
    # #5552: a small model asked for the latest commit passed "now" for both
    # timestamps, got a bare "Commit history:" and concluded the repository
    # had no commits. The reply now says the filter matched nothing.
    add_commits(repo, 2)
    root = str(root_of(repo))
    # Committed a moment ago, so the window that ends before them is empty.
    result = await call(
        None,
        "git_log",
        {
            "repo_path": root,
            "max_count": 1,
            "start_timestamp": "2000-01-01",
            "end_timestamp": "2000-01-02",
        },
    )
    assert result == text_result(NO_COMMITS_IN_RANGE)
    # The same call with no filter returns the newest commit, with no hint.
    latest = await call(None, "git_log", {"repo_path": root, "max_count": 1})
    assert latest == text_result("Commit history:\n" + log_entry(repo.head.commit))


async def test_git_log_description_states_order_and_optional_filters():
    # #5552: the description is where a model decides its arguments, so it
    # says the order and that both timestamps can be left out.
    async with connect(None) as session:
        tools = wire(await session.list_tools())["tools"]
    log = next(t for t in tools if t["name"] == "git_log")
    assert "newest commit first" in log["description"]
    assert "optional" in log["description"]
    assert log["inputSchema"]["required"] == ["repo_path"]
    for name in ("start_timestamp", "end_timestamp"):
        assert log["inputSchema"]["properties"][name]["description"].startswith(
            "Optional: "
        )


async def test_git_log_rejects_timestamp_flag_injection(repo: git.Repo):
    root = str(root_of(repo))
    assert await call(
        None, "git_log", {"repo_path": root, "start_timestamp": "--all"}
    ) == tool_error(
        "git_log", "Invalid start_timestamp: '--all' - cannot start with '-'"
    )
    assert await call(
        None, "git_log", {"repo_path": root, "end_timestamp": "--all"}
    ) == tool_error("git_log", "Invalid end_timestamp: '--all' - cannot start with '-'")


# --------------------------------------------------------------------------
# git_create_branch
# --------------------------------------------------------------------------


async def test_git_create_branch_from_active_branch(repo: git.Repo):
    root = root_of(repo)
    result = await call(
        None, "git_create_branch", {"repo_path": str(root), "branch_name": "feat"}
    )
    assert result == text_result("Created branch 'feat' from 'main'")
    assert repo.heads["feat"].commit == repo.heads["main"].commit
    # Creating a branch does not switch to it.
    assert repo.active_branch.name == "main"


async def test_git_create_branch_from_base_branch(repo: git.Repo):
    root = root_of(repo)
    repo.git.checkout("-b", "base")
    add_commits(repo, 1)
    repo.git.checkout("main")
    result = await call(
        None,
        "git_create_branch",
        {"repo_path": str(root), "branch_name": "derived", "base_branch": "base"},
    )
    assert result == text_result("Created branch 'derived' from 'base'")
    assert repo.heads["derived"].commit == repo.heads["base"].commit


async def test_git_create_branch_from_a_base_branch_named_null(repo: git.Repo):
    # #5176: SDKs before 2.4 JSON-decoded the string "null" to None, so the new
    # branch silently started from the current branch instead of this one.
    repo.git.checkout("-b", "null")
    add_commits(repo, 1)
    repo.git.checkout("main")
    result = await call(
        None,
        "git_create_branch",
        {
            "repo_path": str(root_of(repo)),
            "branch_name": "derived",
            "base_branch": "null",
        },
    )
    assert result == text_result("Created branch 'derived' from 'null'")
    assert repo.heads["derived"].commit == repo.heads["null"].commit


async def test_git_create_branch_unknown_base_is_error(repo: git.Repo):
    assert await call(
        None,
        "git_create_branch",
        {"repo_path": str(root_of(repo)), "branch_name": "x", "base_branch": "nope"},
    ) == tool_error("git_create_branch", "Unknown base branch or commit: 'nope'")


async def test_git_create_branch_existing_name_at_same_commit_is_error(
    repo: git.Repo,
):
    # GitPython's create_head accepts an existing branch that already points
    # at the base commit; the server rejects it rather than report a creation.
    assert await call(
        None,
        "git_create_branch",
        {"repo_path": str(root_of(repo)), "branch_name": "main"},
    ) == tool_error(
        "git_create_branch",
        "Cannot create branch 'main': refs/heads/main already exists",
    )


async def test_git_create_branch_name_matching_list_attribute(repo: git.Repo):
    # The existence check compares head names, so a new branch named like an
    # attribute of GitPython's IterableList ("append") is still created.
    assert await call(
        None,
        "git_create_branch",
        {"repo_path": str(root_of(repo)), "branch_name": "append"},
    ) == text_result("Created branch 'append' from 'main'")
    assert repo.commit("refs/heads/append") == repo.heads["main"].commit


async def test_git_create_branch_existing_name_at_other_commit_is_error(
    repo: git.Repo,
):
    repo.git.branch("old")
    add_commits(repo, 1)
    result = await call(
        None,
        "git_create_branch",
        {"repo_path": str(root_of(repo)), "branch_name": "old"},
    )
    assert result["isError"] is True
    assert "refs/heads/old" in result["content"][0]["text"]
    assert "already exist" in result["content"][0]["text"]


async def test_git_create_branch_on_detached_head_uses_current_commit(
    repo: git.Repo,
):
    # With no base_branch the base is the active branch, which a detached HEAD
    # does not have (GitPython would raise TypeError, a crash under MCPServer).
    # #5192: the tool branches from the current commit and names it.
    head = repo.head.commit
    repo.git.checkout("--detach")
    result = await call(
        None,
        "git_create_branch",
        {"repo_path": str(root_of(repo)), "branch_name": "x"},
    )
    assert result == text_result(f"Created branch 'x' from commit {head.hexsha[:7]}")
    assert repo.heads["x"].commit == head
    assert repo.head.is_detached


async def test_git_create_branch_from_commit_sha(repo: git.Repo):
    first = repo.head.commit
    add_commits(repo, 1)
    result = await call(
        None,
        "git_create_branch",
        {
            "repo_path": str(root_of(repo)),
            "branch_name": "x",
            "base_branch": first.hexsha,
        },
    )
    assert result == text_result(f"Created branch 'x' from commit {first.hexsha[:7]}")
    assert repo.heads["x"].commit == first


async def test_an_unanticipated_exception_is_reported_generically(repo: git.Repo):
    # #5174: only the failures listed in ANTICIPATED_ERRORS reach the model
    # with their message. Anything else is a crash: MCPServer withholds its
    # text and logs the traceback.
    with mock.patch(
        "mcp_server_git.server.git_status", side_effect=RuntimeError("internal")
    ):
        result = await call(None, "git_status", {"repo_path": str(root_of(repo))})
    assert result == text_result("Error executing tool git_status", is_error=True)


async def test_overlapping_tool_calls_run_one_at_a_time(repo: git.Repo):
    # #5175 review: MCPServer runs a synchronous tool in a worker thread, so
    # two calls can overlap, and a git operation is a check and then a change
    # on a shared index. The server runs one tool call at a time.
    active = 0
    peak = 0
    guard = threading.Lock()

    def slow_status(_repo: git.Repo) -> str:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.2)
        with guard:
            active -= 1
        return "clean"

    root = str(root_of(repo))
    with mock.patch("mcp_server_git.server.git_status", side_effect=slow_status):
        async with connect(None) as session, anyio.create_task_group() as tg:
            for _ in range(3):
                tg.start_soon(session.call_tool, "git_status", {"repo_path": root})
    assert peak == 1


async def test_git_create_branch_rejects_flag_injection(repo: git.Repo):
    root = str(root_of(repo))
    assert await call(
        None, "git_create_branch", {"repo_path": root, "branch_name": "-f"}
    ) == tool_error(
        "git_create_branch", "Invalid branch name: '-f' - cannot start with '-'"
    )
    assert await call(
        None,
        "git_create_branch",
        {"repo_path": root, "branch_name": "x", "base_branch": "--track"},
    ) == tool_error(
        "git_create_branch", "Invalid base branch: '--track' - cannot start with '-'"
    )


async def test_git_create_branch_rejects_reserved_name_head(repo: git.Repo):
    # #5974: GitPython would write refs/heads/HEAD, which then shadows HEAD.
    root = str(root_of(repo))
    refs = repo.git.for_each_ref()

    assert await call(
        None, "git_create_branch", {"repo_path": root, "branch_name": "HEAD"}
    ) == tool_error(
        "git_create_branch",
        "Invalid branch name: 'HEAD' - not a valid git branch name",
    )

    assert repo.git.for_each_ref() == refs


# --------------------------------------------------------------------------
# git_checkout
# --------------------------------------------------------------------------


async def test_git_checkout_branch(repo: git.Repo):
    repo.git.branch("feature")
    result = await call(
        None,
        "git_checkout",
        {"repo_path": str(root_of(repo)), "branch_name": "feature"},
    )
    assert result == text_result("Switched to branch 'feature'")
    assert repo.active_branch.name == "feature"


@pytest.mark.parametrize("revision", ["sha", "tag", "HEAD~1", "refs/heads/feature"])
async def test_git_checkout_non_branch_reports_detached_head(
    repo: git.Repo, revision: str
):
    # #4804: any revision rev_parse accepts is checked out, detaching HEAD, and
    # the reply says so with the short sha instead of claiming a branch switch.
    add_commits(repo, 1)
    repo.git.branch("feature")
    repo.create_tag("v1", ref="HEAD~1")
    name = {
        "sha": repo.head.commit.hexsha[:7],
        "tag": "v1",
    }.get(revision, revision)
    target = repo.commit(name).hexsha
    result = await call(
        None, "git_checkout", {"repo_path": str(root_of(repo)), "branch_name": name}
    )
    assert repo.head.is_detached
    assert repo.head.commit.hexsha == target
    assert result == text_result(f"HEAD is now detached at {target[:7]}")


async def test_git_checkout_unknown_branch_is_error(repo: git.Repo):
    assert await call(
        None,
        "git_checkout",
        {"repo_path": str(root_of(repo)), "branch_name": "nope"},
    ) == tool_error("git_checkout", "Ref 'nope' did not resolve to an object")
    assert repo.active_branch.name == "main"


async def test_git_checkout_never_takes_the_name_as_a_path(repo: git.Repo):
    # #5972: GitPython reads `<sha>-dirty` as the commit <sha>; git does not,
    # and took the name as a path, restoring the tracked file over its
    # uncommitted edit while the reply claimed a branch switch.
    name = f"{repo.head.commit.hexsha[:7]}-dirty"
    path = root_of(repo) / name
    path.write_text("committed\n", newline="\n")
    repo.git.add(name)
    repo.git.commit("-m", "add the file")
    head = repo.head.commit.hexsha
    path.write_text("uncommitted\n", newline="\n")
    assert await call(
        None, "git_checkout", {"repo_path": str(root_of(repo)), "branch_name": name}
    ) == tool_error("git_checkout", f"Ref '{name}' did not resolve to an object")
    assert path.read_text() == "uncommitted\n"
    assert repo.active_branch.name == "main"
    assert repo.head.commit.hexsha == head


async def test_git_checkout_branch_sharing_a_files_name_switches(repo: git.Repo):
    # The name is the branch, and the file's uncommitted edit comes along.
    path = root_of(repo) / "feature"
    path.write_text("committed\n", newline="\n")
    repo.git.add("feature")
    repo.git.commit("-m", "add the file")
    repo.git.branch("feature")
    path.write_text("uncommitted\n", newline="\n")
    assert await call(
        None,
        "git_checkout",
        {"repo_path": str(root_of(repo)), "branch_name": "feature"},
    ) == text_result("Switched to branch 'feature'")
    assert repo.active_branch.name == "feature"
    assert path.read_text() == "uncommitted\n"


@pytest.mark.parametrize("revision", ["HEAD^{tree}", "HEAD:test.txt"])
async def test_git_checkout_refuses_a_revision_that_is_not_a_commit(
    repo: git.Repo, revision: str
):
    path = root_of(repo) / "test.txt"
    path.write_text("uncommitted\n", newline="\n")
    result = await call(
        None, "git_checkout", {"repo_path": str(root_of(repo)), "branch_name": revision}
    )
    assert result["isError"] is True
    assert path.read_text() == "uncommitted\n"
    assert repo.active_branch.name == "main"


async def test_git_checkout_rejects_flag_injection(repo: git.Repo):
    assert await call(
        None,
        "git_checkout",
        {"repo_path": str(root_of(repo)), "branch_name": "--orphan=evil"},
    ) == tool_error(
        "git_checkout", "Invalid branch name: '--orphan=evil' - cannot start with '-'"
    )


# --------------------------------------------------------------------------
# git_show
# --------------------------------------------------------------------------


def show_text(result: dict[str, Any]) -> str:
    assert result["isError"] is False
    return result["content"][0]["text"]


def show_header(commit: git.Commit) -> str:
    # git_show's header follows `git show --date=iso`.
    date = commit.authored_datetime.strftime("%Y-%m-%d %H:%M:%S %z")
    lines = str(commit.message).rstrip("\n").split("\n")
    return (
        f"commit {commit.hexsha}\n"
        "Author: Test User <test@example.com>\n"
        f"Date:   {date}\n"
        "\n" + "".join(f"    {line}\n" for line in lines)
    )


async def test_git_show_commit_with_parent(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text(
        "line 1\nline 2\nSHOWN\nline 4\nline 5\n", newline="\n"
    )
    repo.index.add(["test.txt"])
    commit = repo.index.commit("show me")
    result = await call(
        None, "git_show", {"repo_path": str(root), "revision": commit.hexsha}
    )
    assert show_text(result) == (
        show_header(commit)
        + "\n--- a/test.txt\n+++ b/test.txt\n"
        + "@@ -1,5 +1,5 @@\n line 1\n line 2\n-line 3\n+SHOWN\n line 4\n line 5\n"
    )
    text = show_text(result)
    assert text.startswith(
        f"commit {commit.hexsha}\nAuthor: Test User <test@example.com>\n"
    )
    assert re.search(
        r"\nDate:   \d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4}\n\n    show me\n", text
    )


async def test_git_show_multiline_message_is_indented(repo: git.Repo):
    root = root_of(repo)
    (root / "test.txt").write_text("changed\n")
    repo.index.add(["test.txt"])
    commit = repo.index.commit("subject\n\nbody line\n")
    result = await call(None, "git_show", {"repo_path": str(root), "revision": "HEAD"})
    text = show_text(result)
    assert text.startswith(show_header(commit))
    assert "\n\n    subject\n    \n    body line\n\n--- a/test.txt\n" in text


async def test_git_show_initial_commit_diffs_against_empty_tree(repo: git.Repo):
    # With no parent the commit is diffed against NULL_TREE. An added file has
    # no a_path, so the header prints /dev/null, as git does.
    initial = repo.head.commit
    result = await call(
        None, "git_show", {"repo_path": str(root_of(repo)), "revision": "HEAD"}
    )
    assert show_text(result) == (
        show_header(initial)
        + "\n--- /dev/null\n+++ b/test.txt\n"
        + "@@ -0,0 +1,5 @@\n+line 1\n+line 2\n+line 3\n+line 4\n+line 5\n"
    )


def write_and_commit(repo: git.Repo, name: str, text: str) -> git.Commit:
    (root_of(repo) / name).write_text(text, encoding="utf-8", newline="\n")
    repo.index.add([name])
    return repo.index.commit(f"write {name}")


def merge_commit(
    repo: git.Repo, first: git.Commit, *others: git.Commit, **files: str
) -> git.Commit:
    """A merge of `others` into `first`: the files of each, then `files`, the
    text the merge itself gives a path (a resolution, or an unrelated edit)."""
    repo.git.checkout("--detach", first.hexsha)
    for other in others:
        for item in other.diff(repo.merge_base(first, other)[0]):
            assert item.a_path is not None
            repo.git.checkout(other.hexsha, "--", item.a_path)
    for stem, text in files.items():
        path = f"{stem}.txt"
        (root_of(repo) / path).write_text(text, encoding="utf-8", newline="\n")
        repo.git.add(path)
    repo.index.update()
    return repo.index.commit("merge\n\nbody", parent_commits=[first, *others])


def as_git_shows(repo: git.Repo, revision: str) -> str:
    """What `git show --date=iso` prints, every newline kept."""
    return repo.git(c="core.quotepath=false").show(
        "--date=iso", "--no-color", revision, strip_newline_in_stdout=False
    )


async def show(repo: git.Repo, revision: str) -> str:
    return show_text(
        await call(
            None, "git_show", {"repo_path": str(root_of(repo)), "revision": revision}
        )
    )


@pytest.mark.parametrize("abbrev", [None, "12", "no"])
async def test_git_show_clean_merge_names_its_parents_and_has_no_patch(
    repo: git.Repo, abbrev: str | None
):
    # #6026: the first-parent patch presented the merged branch's changes as
    # the merge commit's own, and nothing said the commit was a merge.
    base = repo.head.commit
    side = write_and_commit(repo, "side.txt", "side\n")
    repo.git.checkout("--detach", base.hexsha)
    main = write_and_commit(repo, "main.txt", "main\n")
    merge = merge_commit(repo, main, side)
    if abbrev is not None:
        with repo.config_writer() as config:
            config.set_value("core", "abbrev", abbrev)
    text = await show(repo, merge.hexsha)
    short = {None: 7, "12": 12, "no": 40}[abbrev]
    commit_line, rest = show_header(merge).split("\n", 1)
    assert re.fullmatch(
        rf"Merge: {main.hexsha[:short]}\w* {side.hexsha[:short]}\w*",
        text.splitlines()[1],
    )
    assert text == f"{commit_line}\n{text.splitlines()[1]}\n{rest}\n"
    assert text == as_git_shows(repo, merge.hexsha)
    # The description and README send the model here for what was merged.
    brought_in = await call(
        None,
        "git_diff",
        {
            "repo_path": str(root_of(repo)),
            "target": f"{merge.hexsha}^..{merge.hexsha}",
        },
    )
    assert "+++ b/side.txt" in show_text(brought_in)
    assert "main.txt" not in show_text(brought_in)


async def test_git_show_octopus_merge_names_every_parent(repo: git.Repo):
    base = repo.head.commit
    heads = []
    for name in ("one", "two", "three"):
        repo.git.checkout("--detach", base.hexsha)
        heads.append(write_and_commit(repo, f"{name}.txt", f"{name}\n"))
    merge = merge_commit(repo, *heads)
    text = await show(repo, merge.hexsha)
    named = text.splitlines()[1].removeprefix("Merge: ").split(" ")
    assert len(named) == 3
    for short, head in zip(named, heads, strict=True):
        assert head.hexsha.startswith(short)
    assert "+++" not in text
    assert text == as_git_shows(repo, merge.hexsha)


async def test_git_show_resolved_conflict_is_a_combined_diff(repo: git.Repo):
    # Only the resolution differs from both parents. The merged-in clean.txt
    # does not, so it is left out. The non-ASCII name prints as written, and
    # configured colors and prefixes stay out of the patch.
    base = repo.head.commit
    write_and_commit(repo, "clean.txt", "clean\n")
    side = write_and_commit(repo, "é.txt", "side\n")
    repo.git.checkout("--detach", base.hexsha)
    main = write_and_commit(repo, "é.txt", "main\n")
    merge = merge_commit(repo, main, side, é="resolved\n")
    expected = as_git_shows(repo, merge.hexsha)
    with repo.config_writer() as config:
        config.set_value("color", "ui", "always")
        config.set_value("diff", "noprefix", "true")
    text = await show(repo, merge.hexsha)
    assert text.endswith(
        "\n--- a/é.txt\n+++ b/é.txt\n@@@ -1,1 -1,1 +1,1 @@@\n"
        "- main\n -side\n++resolved\n"
    )
    assert "clean.txt" not in text
    assert text == expected


async def test_git_show_clean_merge_of_nearby_edits_has_a_patch(repo: git.Repo):
    # Git merges these edits by itself, but they fall in one hunk, which then
    # differs from both parents: a patch does not prove there was a conflict.
    lines = [f"line {n}\n" for n in range(1, 6)]
    base = repo.head.commit
    side = write_and_commit(
        repo, "test.txt", "".join([*lines[:2], "side\n", *lines[3:]])
    )
    repo.git.checkout("--detach", base.hexsha)
    write_and_commit(repo, "test.txt", "".join(["main\n", *lines[1:]]))
    repo.git.merge("--no-ff", "-m", "merge", side.hexsha)
    text = await show(repo, "HEAD")
    assert "\n -line 1\n +main\n" in text
    assert "\n- line 3\n+ side\n" in text
    assert text == as_git_shows(repo, "HEAD")


async def test_git_show_edit_made_while_merging_is_shown(repo: git.Repo):
    # A change neither parent has, made in the merge commit itself.
    base = repo.head.commit
    side = write_and_commit(repo, "side.txt", "side\n")
    repo.git.checkout("--detach", base.hexsha)
    main = write_and_commit(repo, "main.txt", "main\n")
    merge = merge_commit(repo, main, side, extra="extra\n")
    text = await show(repo, merge.hexsha)
    assert "\n+++ b/extra.txt\n@@@ -1,0 -1,0 +1,1 @@@\n++extra\n" in text
    assert "side.txt" not in text
    assert text == as_git_shows(repo, merge.hexsha)


@pytest.mark.parametrize("merge_tip", [False, True])
async def test_git_show_shallow_boundary_is_shown_as_a_root(
    repo: git.Repo, tmp_path: Path, merge_tip: bool
):
    # The commit names parents a depth-1 clone never fetched. Git shows such a
    # commit as one with no parents; the tool failed on the missing object.
    base = repo.head.commit
    tip = write_and_commit(repo, "tip.txt", "tip\n")
    if merge_tip:
        repo.git.checkout("--detach", base.hexsha)
        tip = merge_commit(repo, write_and_commit(repo, "main.txt", "main\n"), tip)
    repo.git.branch("tip", tip.hexsha)
    url = root_of(repo).as_uri()
    with git.Repo.clone_from(
        url, tmp_path / "shallow", depth=1, branch="tip"
    ) as shallow:
        text = await show(shallow, "HEAD")
    assert text.startswith(show_header(tip) + "\n--- /dev/null\n")
    assert "+++ b/test.txt\n" in text
    assert "+++ b/tip.txt\n" in text


async def test_git_show_deleted_file_diffs_to_dev_null(repo: git.Repo):
    repo.index.remove(["test.txt"], working_tree=True)
    commit = repo.index.commit("delete")
    result = await call(
        None, "git_show", {"repo_path": str(root_of(repo)), "revision": "HEAD"}
    )
    assert show_text(result) == (
        show_header(commit)
        + "\n--- a/test.txt\n+++ /dev/null\n"
        + "@@ -1,5 +0,0 @@\n-line 1\n-line 2\n-line 3\n-line 4\n-line 5\n"
    )


async def test_git_show_patch_applies_with_git_apply(repo: git.Repo):
    # The a/ and b/ prefixes make the output a patch `git apply` accepts as
    # is: without them its default -p1 strips `logic/` from a nested path
    # (#5107). Reverse-applying the commit's own patch must check clean.
    root = root_of(repo)
    (root / "logic").mkdir()
    (root / "logic" / "a.py").write_bytes(b"x = 1\n")
    repo.index.add(["logic/a.py"])
    repo.index.commit("add logic/a.py")
    (root / "logic" / "a.py").write_bytes(b"x = 2\n")
    repo.index.add(["logic/a.py"])
    commit = repo.index.commit("change logic/a.py")
    result = await call(None, "git_show", {"repo_path": str(root), "revision": "HEAD"})
    text = show_text(result)
    assert text == (
        show_header(commit)
        + "\n--- a/logic/a.py\n+++ b/logic/a.py\n"
        + "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )
    patch_file = root.parent / "show.patch"
    patch_file.write_bytes(text.encode())
    repo.git.apply("-R", "--check", str(patch_file))


async def test_git_show_rename_only_commit_has_header_and_no_patch(repo: git.Repo):
    # A pure rename yields a diff entry whose patch is empty bytes.
    repo.index.move(["test.txt", "renamed.txt"])
    commit = repo.index.commit("rename only")
    result = await call(
        None, "git_show", {"repo_path": str(root_of(repo)), "revision": "HEAD"}
    )
    assert show_text(result) == (
        show_header(commit) + "\n--- a/test.txt\n+++ b/renamed.txt\n"
    )


async def test_git_show_binary_commit(repo: git.Repo):
    root = root_of(repo)
    (root / "blob.bin").write_bytes(bytes(range(256)))
    repo.index.add(["blob.bin"])
    commit = repo.index.commit("binary")
    result = await call(None, "git_show", {"repo_path": str(root), "revision": "HEAD"})
    assert show_text(result) == (
        show_header(commit)
        + "\n--- /dev/null\n+++ b/blob.bin\n"
        + "Binary files /dev/null and b/blob.bin differ\n"
    )


async def test_git_show_non_utf8_patch_is_decoded_with_replacement(repo: git.Repo):
    # A Latin-1 text file's patch is not valid UTF-8; the undecodable byte
    # becomes U+FFFD and the rest of the commit is still shown.
    root = root_of(repo)
    (root / "latin.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    repo.index.add(["latin.txt"])
    commit = repo.index.commit("latin-1")
    result = await call(None, "git_show", {"repo_path": str(root), "revision": "HEAD"})
    assert show_text(result) == (
        show_header(commit)
        + "\n--- /dev/null\n+++ b/latin.txt\n"
        + "@@ -0,0 +1 @@\n+caf\ufffd\n"
    )


async def test_git_show_revision_path_shows_the_file(repo: git.Repo):
    # `<rev>:<path>` names a blob; git_show returns its content (#1682).
    result = await call(
        None,
        "git_show",
        {"repo_path": str(root_of(repo)), "revision": "HEAD:test.txt"},
    )
    # Compared with the raw bytes: the fixture writes text, so CRLF on Windows.
    expected = (root_of(repo) / "test.txt").read_bytes().decode()
    assert result == text_result(expected)


async def test_git_show_revision_path_to_a_directory_lists_it(repo: git.Repo):
    # `<rev>:<dir>` names a tree; git_show lists it, subdirectories with `/`.
    root = root_of(repo)
    (root / "logic").mkdir()
    (root / "logic" / "infos.py").write_text("print('infos')\n")
    repo.index.add(["logic/infos.py"])
    repo.index.commit("add infos")
    result = await call(None, "git_show", {"repo_path": str(root), "revision": "HEAD:"})
    assert result == text_result("logic/\ntest.txt")


def _add_logic_dir(repo: git.Repo) -> Path:
    root = root_of(repo)
    (root / "logic" / "deep").mkdir(parents=True)
    (root / "logic" / "infos.py").write_text("print('infos')\n", newline="\n")
    (root / "logic" / "deep" / "x.txt").write_text("x\n", newline="\n")
    repo.index.add(["logic/infos.py", "logic/deep/x.txt"])
    repo.index.commit("add logic")
    return root


@pytest.mark.parametrize(
    ("revision", "expected"),
    [
        # The trailing-slash form git_show's own listing prints (#5863).
        ("HEAD:logic/", "deep/\ninfos.py"),
        ("HEAD:logic/deep/", "x.txt"),
        # A path relative to the working tree's root, as git reads `./`.
        ("HEAD:./", "logic/\ntest.txt"),
        ("HEAD:./logic/", "deep/\ninfos.py"),
        ("HEAD:./logic/infos.py", "print('infos')\n"),
        ("HEAD~0:./logic/deep/x.txt", "x\n"),
    ],
)
async def test_git_show_accepts_the_paths_git_accepts(
    repo: git.Repo, revision: str, expected: str
):
    root = _add_logic_dir(repo)
    result = await call(
        None, "git_show", {"repo_path": str(root), "revision": revision}
    )
    assert result == text_result(expected)


async def test_git_show_listing_round_trips(repo: git.Repo):
    """Every directory git_show lists can be passed back to it as printed."""
    root = _add_logic_dir(repo)
    listing = await call(
        None, "git_show", {"repo_path": str(root), "revision": "HEAD:"}
    )
    directories = [
        name for name in listing["content"][0]["text"].split("\n") if name.endswith("/")
    ]
    assert directories == ["logic/"]
    result = await call(
        None, "git_show", {"repo_path": str(root), "revision": f"HEAD:{directories[0]}"}
    )
    assert result == text_result("deep/\ninfos.py")


@pytest.mark.parametrize(
    ("revision", "message"),
    [
        # git refuses these too: `.` without a slash, and a leading `/`.
        ("HEAD:.", "\"Blob or Tree named '.' not found\""),
        ("HEAD:/test.txt", "\"Blob or Tree named '' not found\""),
        ("HEAD:nope/", "\"Blob or Tree named 'nope' not found\""),
        ("HEAD:./nope.txt", "\"Blob or Tree named '.' not found\""),
    ],
)
async def test_git_show_refuses_the_paths_git_refuses(
    repo: git.Repo, revision: str, message: str
):
    root = _add_logic_dir(repo)
    with pytest.raises(git.GitCommandError):
        repo.git.rev_parse("--verify", "--quiet", revision)
    result = await call(
        None, "git_show", {"repo_path": str(root), "revision": revision}
    )
    assert result == tool_error("git_show", message)


@pytest.fixture(params=["bare", "configured"])
def gitlinks(repo: git.Repo, request: pytest.FixtureRequest) -> dict[str, str]:
    """Two gitlinks, with and without a `.gitmodules` entry, by path: one to a
    commit this repository does not have, one to a commit it does."""
    links = {"sub": "1" * 40, "deep/own": repo.head.commit.hexsha}
    modules = root_of(repo) / ".gitmodules"
    if request.param == "configured":
        modules.write_text(
            "".join(
                f'[submodule "name of {path}"]\n\tpath = {path}\n\turl = ../x\n'
                for path in links
            )
        )
        repo.git.add(".gitmodules")
    for path, sha in links.items():
        repo.git.update_index("--add", "--cacheinfo", f"160000,{sha},{path}")
    repo.git.commit("-m", "add gitlinks")
    return links


@pytest.mark.parametrize("path", ["sub", "deep/own"])
@pytest.mark.parametrize("spec", ["HEAD:{}", "HEAD:{}/", "HEAD:./{}", ":{}", ":./{}"])
async def test_git_show_submodule_path_is_an_error_naming_its_commit(
    repo: git.Repo, gitlinks: dict[str, str], path: str, spec: str
):
    # #6022: this was an AttributeError from GitPython's repr, or, through the
    # index, the raw commit object when this repository had one with that SHA.
    revision = spec.format(path)
    result = await call(
        None, "git_show", {"repo_path": str(root_of(repo)), "revision": revision}
    )
    assert result == tool_error(
        "git_show",
        f"'{revision}' is a submodule (gitlink), not a file or directory: it "
        f"records commit {gitlinks[path]} of the submodule's own repository, "
        "which git_show does not read",
    )


@pytest.mark.usefixtures("gitlinks")
async def test_git_show_lists_a_directory_holding_a_submodule(repo: git.Repo):
    # Named by path, as git lists it, not by the name `.gitmodules` gives it.
    listed = (await show(repo, "HEAD:")).split("\n")
    assert [name for name in listed if name != ".gitmodules"] == [
        "deep/",
        "sub",
        "test.txt",
    ]
    for revision in ("HEAD:deep", "HEAD:deep/", "HEAD:./deep/"):
        assert await show(repo, revision) == "own"


@pytest.mark.usefixtures("gitlinks")
async def test_git_show_commit_that_adds_a_submodule(repo: git.Repo):
    text = await show(repo, "HEAD")
    assert f"+++ b/sub\n@@ -0,0 +1 @@\n+Subproject commit {'1' * 40}\n" in text


async def test_git_show_revision_path_not_found_is_error(repo: git.Repo):
    result = await call(
        None,
        "git_show",
        {"repo_path": str(root_of(repo)), "revision": "HEAD:nope.txt"},
    )
    assert result == tool_error(
        "git_show", "\"Blob or Tree named 'nope.txt' not found\""
    )


async def test_git_show_unknown_revision_is_error(repo: git.Repo):
    assert await call(
        None, "git_show", {"repo_path": str(root_of(repo)), "revision": "nope"}
    ) == tool_error("git_show", "Ref 'nope' did not resolve to an object")


async def test_git_show_rejects_flag_injection(repo: git.Repo):
    assert await call(
        None, "git_show", {"repo_path": str(root_of(repo)), "revision": "--format=x"}
    ) == tool_error(
        "git_show", "Invalid revision: '--format=x' - cannot start with '-'"
    )


# --------------------------------------------------------------------------
# git_branch
# --------------------------------------------------------------------------


async def test_git_branch_local(repo: git.Repo):
    repo.git.branch("feature")
    assert await call(
        None, "git_branch", {"repo_path": str(root_of(repo)), "branch_type": "local"}
    ) == text_result("feature\nmain")


async def test_git_branch_remote_and_all(tmp_path: Path, repo: git.Repo):
    clone = repo.clone(str(tmp_path / "clone"))
    try:
        clone.git.branch("local-only")
        clone_root = root_of(clone)
        remote = await call(
            None, "git_branch", {"repo_path": str(clone_root), "branch_type": "remote"}
        )
        # The remote's symbolic HEAD is one bare name too, not `git branch`'s
        # `origin/HEAD -> origin/main` (#5641).
        assert remote == text_result("origin/HEAD\norigin/main")
        everything = await call(
            None, "git_branch", {"repo_path": str(clone_root), "branch_type": "all"}
        )
        assert everything == text_result(
            "local-only\nmain\nremotes/origin/HEAD\nremotes/origin/main"
        )
    finally:
        clone.close()


async def test_git_branch_contains_and_not_contains(repo: git.Repo):
    root = str(root_of(repo))
    repo.git.checkout("-b", "feature")
    commit = add_commits(repo, 1)[0]
    repo.git.checkout("main")
    contains = await call(
        None,
        "git_branch",
        {"repo_path": root, "branch_type": "local", "contains": commit.hexsha},
    )
    assert contains == text_result("feature")
    not_contains = await call(
        None,
        "git_branch",
        {"repo_path": root, "branch_type": "local", "not_contains": commit.hexsha},
    )
    assert not_contains == text_result("main")


@pytest.mark.parametrize(
    ("argument", "expected"), [("contains", "null"), ("not_contains", "main")]
)
async def test_git_branch_filters_by_a_branch_named_null(
    repo: git.Repo, argument: str, expected: str
):
    # #5176: SDKs before 2.4 JSON-decoded the string "null" to None, which
    # dropped the filter and listed every branch.
    repo.git.checkout("-b", "null")
    add_commits(repo, 1)
    repo.git.checkout("main")
    result = await call(
        None,
        "git_branch",
        {"repo_path": str(root_of(repo)), "branch_type": "local", argument: "null"},
    )
    assert result == text_result(expected)


async def test_git_branch_keeps_names_holding_unicode_line_separators(
    repo: git.Repo,
):
    # Git allows U+2028 and U+0085 in a ref name; a listing split with
    # str.splitlines() would cut such a name into pieces that resolve to nothing.
    root = str(root_of(repo))
    name = "a\u2028b\u0085c"
    repo.git.branch(name)
    listed = await call(None, "git_branch", {"repo_path": root, "branch_type": "local"})
    assert listed == text_result(f"{name}\nmain")
    assert (await call(None, "git_show", {"repo_path": root, "revision": name}))[
        "isError"
    ] is False


async def test_git_branch_names_are_bare_refs_downstream_tools_accept(
    tmp_path: Path, repo: git.Repo
):
    # #5641: `git branch` marked the current branch `* `, a branch checked out
    # in a linked worktree `+ `, colored both under `color.branch=always`, and
    # listed a detached HEAD as `(HEAD detached at ...)`. None of that is a
    # ref, so a name kept from git_branch failed in every tool that takes one.
    root = str(root_of(repo))
    repo.git.branch("in-worktree")
    repo.git.branch("topic")
    repo.git.worktree("add", str(tmp_path / "linked"), "in-worktree")
    with repo.config_writer() as config:
        config.set_value("color", "branch", "always")
    repo.git.checkout("--detach")

    listed = await call(None, "git_branch", {"repo_path": root, "branch_type": "all"})
    assert listed == text_result("in-worktree\nmain\ntopic")
    names = listed["content"][0]["text"].splitlines()

    # Out of the detached HEAD by name, so git_merge has a branch to merge into.
    # `in-worktree` is checked out in the linked worktree, so git refuses it here.
    for name in ("topic", "main"):
        assert name in names
        assert await call(
            None, "git_checkout", {"repo_path": root, "branch_name": name}
        ) == text_result(f"Switched to branch '{name}'")
    for name in names:
        for tool, arguments in (
            ("git_show", {"revision": name}),
            ("git_diff", {"target": name}),
            ("git_merge", {"source_branch": name}),
        ):
            result = await call(None, tool, {"repo_path": root, **arguments})
            assert result["isError"] is False, (tool, name, result)


async def test_git_branch_unknown_type_is_error(repo: git.Repo):
    assert await call(
        None, "git_branch", {"repo_path": str(root_of(repo)), "branch_type": "bogus"}
    ) == tool_error("git_branch", "Invalid branch type: bogus")


async def test_git_branch_rejects_flag_injection(repo: git.Repo):
    root = str(root_of(repo))
    assert await call(
        None,
        "git_branch",
        {"repo_path": root, "branch_type": "local", "contains": "--x"},
    ) == tool_error(
        "git_branch", "Invalid contains value: '--x' - cannot start with '-'"
    )
    assert await call(
        None,
        "git_branch",
        {"repo_path": root, "branch_type": "local", "not_contains": "--x"},
    ) == tool_error(
        "git_branch", "Invalid not_contains value: '--x' - cannot start with '-'"
    )


# --------------------------------------------------------------------------
# Repository restriction (--repository) and the #4550 concerns
# --------------------------------------------------------------------------


def outside_error(repo_path: Path | str, allowed: Path) -> dict[str, Any]:
    return tool_error(
        "git_status",
        f"Repository path '{repo_path}' is outside the allowed repository '{allowed}'",
    )


async def test_without_repository_any_repository_is_reachable(tmp_path: Path):
    # Pins #4550: with no --repository, validate_repo_path is a no-op and every
    # tool reaches any repository on the filesystem. Restricting this changes
    # this test.
    first = make_repo(tmp_path / "first")
    second = make_repo(tmp_path / "second")
    try:
        async with connect(None) as session:
            for r in (first, second):
                result = wire(
                    await session.call_tool(
                        "git_status", {"repo_path": str(root_of(r))}
                    )
                )
                assert result["isError"] is False
    finally:
        first.close()
        second.close()


async def test_restricted_server_serves_its_repository(repo: git.Repo):
    root = root_of(repo)
    assert (await call(root, "git_status", {"repo_path": str(root)}))[
        "isError"
    ] is False


async def test_restricted_server_rejects_other_repository(
    tmp_path: Path, repo: git.Repo
):
    root = root_of(repo)
    other = make_repo(tmp_path / "other")
    try:
        assert await call(
            root, "git_status", {"repo_path": str(root_of(other))}
        ) == outside_error(root_of(other), root)
    finally:
        other.close()


async def test_restricted_server_rejects_sibling_with_shared_prefix(
    tmp_path: Path, repo: git.Repo
):
    # `/x/repo-evil` starts with the string `/x/repo` but is not inside it; the
    # check compares path components, not string prefixes.
    root = root_of(repo)
    evil = make_repo(tmp_path / "repo-evil")
    try:
        assert await call(
            root, "git_status", {"repo_path": str(root_of(evil))}
        ) == outside_error(root_of(evil), root)
    finally:
        evil.close()


async def test_restricted_server_rejects_dotdot_traversal(
    tmp_path: Path, repo: git.Repo
):
    root = root_of(repo)
    other = make_repo(tmp_path / "other")
    try:
        sneaky = f"{root}/../other"
        # The server echoes the path as `Path(repo_path)` renders it: unchanged
        # on POSIX, with backslash separators on Windows.
        assert await call(root, "git_status", {"repo_path": sneaky}) == outside_error(
            Path(sneaky), root
        )
    finally:
        other.close()


async def test_restricted_server_rejects_symlink_escape(tmp_path: Path, repo: git.Repo):
    root = root_of(repo)
    other = make_repo(tmp_path / "other")
    link = root / "escape"
    link.symlink_to(root_of(other))
    try:
        assert await call(
            root, "git_status", {"repo_path": str(link)}
        ) == outside_error(link, root)
    finally:
        other.close()


async def test_restricted_server_rejects_a_symlink_earlier_in_the_path(
    tmp_path: Path, repo: git.Repo
):
    # The link is a directory the given path passes through, not its last
    # component: `<root>/up` leads to the root's parent, so `<root>/up/other`
    # is the repository beside the allowed one. Links anywhere in the path are
    # resolved before the path is compared with the root.
    root = root_of(repo)
    other = make_repo(tmp_path / "other")
    (root / "up").symlink_to(tmp_path, target_is_directory=True)
    sneaky = root / "up" / "other"
    try:
        for tool, arguments in (
            ("git_status", {}),
            ("git_log", {}),
            ("git_create_branch", {"branch_name": "escaped"}),
        ):
            result = await call(root, tool, {"repo_path": str(sneaky), **arguments})
            assert result == tool_error(
                tool,
                f"Repository path '{sneaky}' is outside the allowed repository "
                f"'{root}'",
            ), (tool, result)
        assert "escaped" not in {head.name for head in other.heads}
    finally:
        other.close()


async def test_restricted_server_merges_and_checks_out(tmp_path: Path) -> None:
    # The tools that write the working tree, under --repository: a
    # fast-forward merge and a checkout report what they did.
    repo = make_repo(tmp_path / "repo")
    root = root_of(repo)
    repo.git.checkout("-b", "feature")
    (root / "new.txt").write_text("new\n")
    repo.index.add(["new.txt"])
    commit = repo.index.commit("new")
    repo.git.checkout("main")
    try:
        async with connect(root) as session:
            merged = wire(
                await session.call_tool(
                    "git_merge", {"repo_path": str(root), "source_branch": "feature"}
                )
            )
            switched = wire(
                await session.call_tool(
                    "git_checkout", {"repo_path": str(root), "branch_name": "feature"}
                )
            )
        assert merged == text_result(
            f"Fast-forwarded 'main' to 'feature' ({commit.hexsha[:7]})"
        )
        assert switched == text_result("Switched to branch 'feature'")
    finally:
        repo.close()


def add_submodule(superproject: git.Repo, source: Path, path: str) -> None:
    """`git submodule add`, which absorbs the git directory into `.git/modules`."""
    superproject.git(c="protocol.file.allow=always").submodule(
        "add", "-q", str(source), path
    )
    superproject.git.commit("-m", f"add {path}")


async def test_restricted_server_serves_a_repository_with_a_submodule(
    tmp_path: Path, repo: git.Repo
):
    # The submodule is one entry of the superproject, staged by its commit;
    # the submodule's own checkout is served as a root of its own.
    make_repo(tmp_path / "source").close()
    add_submodule(repo, tmp_path / "source", "sm")
    root = root_of(repo)
    (root / "sm" / "test.txt").write_text("changed\n")
    (root / "test.txt").write_text("more\n")
    added = await call(root, "git_add", {"repo_path": str(root), "files": ["."]})
    assert added == text_result("Files staged successfully")
    submodule = root / "sm"
    status = await call(submodule, "git_status", {"repo_path": str(submodule)})
    assert status["isError"] is False, status
    assert "test.txt" in status["content"][0]["text"]


async def test_restricted_server_serves_a_linked_worktree(tmp_path: Path):
    # A linked worktree's git directory lives under the main repository's
    # `.git`, outside the worktree, and is still the allowed repository's own.
    main = make_repo(tmp_path / "main")
    worktree = tmp_path / "worktree"
    main.git.worktree("add", str(worktree))
    try:
        result = await call(worktree, "git_status", {"repo_path": str(worktree)})
        assert result["isError"] is False
    finally:
        main.close()


@pytest.mark.parametrize("restricted", [False, True])
async def test_a_shared_clone_reads_its_alternates(tmp_path: Path, restricted: bool):
    # A clone made with --shared reads its objects from the store its
    # `objects/info/alternates` names, outside it, as git does: the
    # repository is trusted the way git trusts it (#5844), and --repository
    # holds only the path a call names.
    source = make_repo(tmp_path / "source")
    clone = tmp_path / "clone"
    git.Git(tmp_path).clone("-q", "--shared", str(root_of(source)), str(clone))
    assert (clone / ".git" / "objects" / "info" / "alternates").is_file()
    try:
        result = await call(
            clone if restricted else None,
            "git_show",
            {"repo_path": str(clone), "revision": "HEAD:test.txt"},
        )
        assert result == text_result("line 1\nline 2\nline 3\nline 4\nline 5\n"), result
    finally:
        source.close()


async def test_restricted_server_accepts_empty_alternates(repo: git.Repo):
    # An alternates file holding only comments and blank lines names nothing.
    root = root_of(repo)
    alternates = Path(repo.git_dir) / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text("# no alternates\n\n", newline="\n")
    result = await call(root, "git_status", {"repo_path": str(root)})
    assert result["isError"] is False


async def test_restricted_server_accepts_git_dir_symlinks_that_stay_inside(
    repo: git.Repo,
):
    # A link within the git directory leads nowhere new.
    root = root_of(repo)
    git_dir = Path(repo.git_dir)
    (git_dir / "head-link").symlink_to(git_dir / "HEAD")
    result = await call(root, "git_status", {"repo_path": str(root)})
    assert result["isError"] is False


async def test_restricted_server_accepts_nested_bare_repository(repo: git.Repo):
    # A bare repository has no working tree; its git directory is inside.
    root = root_of(repo)
    bare = git.Repo.init(root / "bare.git", bare=True)
    bare.close()
    result = await call(
        root,
        "git_branch",
        {"repo_path": str(root / "bare.git"), "branch_type": "local"},
    )
    assert result["isError"] is False


async def test_restricted_server_accepts_nested_repository(repo: git.Repo):
    # Characterization: the restriction is a path containment check, so a
    # separate repository nested inside the allowed one is served.
    root = root_of(repo)
    nested = make_repo(root / "vendor" / "nested")
    try:
        result = await call(root, "git_status", {"repo_path": str(root_of(nested))})
        assert result["isError"] is False
    finally:
        nested.close()


async def test_restricted_server_subdirectory_passes_check_but_is_not_a_repo(
    repo: git.Repo,
):
    root = root_of(repo)
    sub = root / "sub"
    sub.mkdir()
    assert await call(root, "git_status", {"repo_path": str(sub)}) == tool_error(
        "git_status", str(sub)
    )


async def test_restricted_server_resolves_relative_repo_path_against_cwd(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    root = root_of(repo)
    monkeypatch.chdir(root)
    assert (await call(root, "git_status", {"repo_path": "."}))["isError"] is False
    monkeypatch.chdir(root.parent)
    assert await call(root, "git_status", {"repo_path": "."}) == outside_error(
        ".", root
    )


async def test_restricted_server_unresolvable_repo_path_is_invalid_path(
    repo: git.Repo,
):
    root = root_of(repo)
    real_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "unresolvable":
            raise RuntimeError("simulated symlink loop")
        return real_resolve(self, strict)

    target = root / "unresolvable"
    with mock.patch.object(Path, "resolve", resolve):
        result = await call(root, "git_status", {"repo_path": str(target)})
    assert result == tool_error("git_status", f"Invalid path: {target}")


# --------------------------------------------------------------------------
# Roots
# --------------------------------------------------------------------------


# The client side of this test offers Roots, which SDK v2 deprecates as of
# 2026-07-28 (SEP-2577); the warning is about the test's client, not the server.
@pytest.mark.filterwarnings("ignore::mcp.shared.exceptions.MCPDeprecationWarning")
async def test_server_never_requests_roots(tmp_path: Path, repo: git.Repo):
    # The server ignores Roots entirely: it never sends roots/list, not even
    # after notifications/roots/list_changed, and a repository outside every
    # root the client offers is still served. (The unreachable `list_repos`
    # helper that read roots was removed as dead code in #4855.)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    calls: list[object] = []

    async def list_roots(context: ClientRequestContext) -> ListRootsResult:
        calls.append(context)
        return ListRootsResult(roots=[Root(uri=FileUrl(elsewhere.as_uri()))])

    async with connect(None, list_roots_callback=list_roots) as session:
        await session.send_roots_list_changed()
        result = wire(
            await session.call_tool("git_status", {"repo_path": str(root_of(repo))})
        )
        assert result["isError"] is False
        # A request after the notification proves it was processed.
        await session.send_ping()
    assert calls == []


async def test_server_without_client_roots_behaves_the_same(repo: git.Repo):
    async with connect(None) as session:
        result = wire(
            await session.call_tool("git_status", {"repo_path": str(root_of(repo))})
        )
    assert result["isError"] is False


# ---------------------------------------------------------------------------
# Protocol era
# ---------------------------------------------------------------------------


async def test_server_discover_answers_the_2026_07_28_era() -> None:
    # #4853: serve() serves the 2026-07-28 era beside the 2025-11-25 handshake.
    # A `server/discover` carrying the per-request `_meta` envelope opens it.
    # Asserted on the raw JSON-RPC response, so the fields the 2026-07-28
    # spec requires on a result (resultType, ttlMs, cacheScope) are pinned as
    # the server sends them, not as a client model would default them. Era by
    # era behavior through a real client is in test_eras.py.
    #
    # Replaces #4851's test_modern_era_is_not_served, which pinned this request
    # being refused with -32601 "Method not found" until this issue landed.
    discover = JSONRPCRequest(
        jsonrpc="2.0",
        id=1,
        method="server/discover",
        params={
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    )
    response: SessionMessage | Exception | None = None
    async with create_client_server_memory_streams() as (
        (client_read, client_write),
        server_streams,
    ):

        @asynccontextmanager
        async def fake_stdio_server() -> AsyncIterator[Any]:
            yield server_streams

        with patch("mcp.server.mcpserver.server.stdio_server", fake_stdio_server):
            async with anyio.create_task_group() as tg:
                tg.start_soon(serve, None)
                await client_write.send(SessionMessage(discover))
                with anyio.fail_after(5):
                    response = await client_read.receive()
                tg.cancel_scope.cancel()

    assert isinstance(response, SessionMessage)
    assert response.message.model_dump(by_alias=True, exclude_none=True) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "capabilities": CAPABILITIES,
            "supportedVersions": ["2026-07-28"],
            "resultType": "complete",
            "ttlMs": 0,
            "cacheScope": "private",
            "_meta": {
                "io.modelcontextprotocol/serverInfo": {
                    "name": "mcp-git",
                    "version": version("mcp-server-git"),
                }
            },
        },
    }
