"""The `--repository` root is fixed when the server starts: its path and the
directory at that path.

Each call compares the path it is given against the root as resolved at
startup, and refuses once that path is no longer the same directory: the root
renamed away and a symbolic link, or another directory, put in its place.
Resolving the configured path again on each call would follow the swap and
serve whatever repository now sits there. Each test drives the server through
an in-process MCP client and asserts on what comes back.
"""

import os
from pathlib import Path
from typing import Any

import pytest
from conftest import connect, make_repo, text_result, wire

ROOT_TEXT = "root content\n"
OTHER_TEXT = "other content\n"


def repo_with(path: Path, text: str) -> None:
    repo = make_repo(path)
    (path / "f.txt").write_text(text, newline="\n")
    repo.index.add(["f.txt"])
    repo.index.commit("f")
    repo.close()


def swap_symlink(root: Path, other: Path) -> None:
    root.rename(root.with_name("held"))
    root.symlink_to(other, target_is_directory=True)


def swap_directory(root: Path, other: Path) -> None:
    root.rename(root.with_name("held"))
    other.rename(root)


def swap_removed(root: Path, other: Path) -> None:
    root.rename(root.with_name("held"))


@pytest.mark.parametrize("swap", [swap_symlink, swap_directory, swap_removed])
async def test_root_swapped_between_calls_is_refused(tmp_path: Path, swap: Any):
    root = tmp_path / "root"
    other = tmp_path / "other"
    repo_with(root, ROOT_TEXT)
    repo_with(other, OTHER_TEXT)
    show = {"repo_path": str(root), "revision": "HEAD:f.txt"}
    async with connect(root) as session:
        first = await session.call_tool("git_show", show)
        assert wire(first) == text_result(ROOT_TEXT)

        swap(root, other)

        for tool, arguments in (
            ("git_show", show),
            ("git_status", {"repo_path": str(root)}),
        ):
            result = wire(await session.call_tool(tool, arguments))
            assert result["isError"], tool
            text = result["content"][0]["text"]
            assert OTHER_TEXT not in text
            assert "is no longer the directory the server started with" in text


async def test_root_reached_through_a_symlink_keeps_working(tmp_path: Path):
    # `--repository` given as a link to the root: the root is the directory
    # the link resolved to at startup, which stays the same directory.
    root = tmp_path / "root"
    repo_with(root, ROOT_TEXT)
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    async with connect(link) as session:
        for repo_path in (link, root):
            result = await session.call_tool(
                "git_show", {"repo_path": str(repo_path), "revision": "HEAD:f.txt"}
            )
            assert wire(result) == text_result(ROOT_TEXT)


@pytest.mark.skipif(not hasattr(Path, "symlink_to"), reason="needs symbolic links")
async def test_a_link_and_dot_dot_that_resolve_inside_open_what_was_checked(
    tmp_path: Path,
):
    # `<root>/link` points to `<root>/a/b`, so `<root>/link/../../sub` resolves
    # to `<root>/sub`, inside the root, and passes the check. Normalized
    # lexically instead, as GitPython would, the same path is
    # `<tmp>/sub`, a repository outside the root. The call must open the
    # path that was checked.
    root = tmp_path / "root"
    repo_with(root, ROOT_TEXT)
    (root / "a" / "b").mkdir(parents=True)
    (root / "link").symlink_to(root / "a" / "b", target_is_directory=True)
    repo_with(root / "sub", ROOT_TEXT)
    repo_with(tmp_path / "sub", OTHER_TEXT)
    show = {
        "repo_path": str(root / "link" / ".." / ".." / "sub"),
        "revision": "HEAD:f.txt",
    }
    async with connect(root) as session:
        result = wire(await session.call_tool("git_show", show))
    assert OTHER_TEXT not in str(result)
    if os.name == "nt":
        # Windows applies `..` to the path's text before following a link,
        # so the path resolves to `<tmp>/sub` and is refused as outside.
        assert result["isError"]
        assert "is outside the allowed repository" in result["content"][0]["text"]
    else:
        assert result == text_result(ROOT_TEXT)
