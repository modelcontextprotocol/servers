"""Where git works for a call stays where `open_repo` checked it.

The git directory, common directory and working tree resolved when a call
opens the repository are pinned for every git command of the call
(`_pin_git_locations`), so configuration read later cannot move them.

Each test wraps `validate_opened_repo` so that configuration written after
the check sets `core.worktree` to a directory outside, before the tool's own
git command runs. Each test drives the
real server through an in-process client and asserts that nothing outside was
read or written, and the layouts that resolve their working tree through
configuration (linked worktrees, submodules, bare repositories) still work.
"""

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import git
import pytest
from conftest import connect, make_repo, wire

from mcp_server_git import server as git_server

MARKER = "OUTSIDE-MARKER\n"


def plain_git(*args: str) -> str:
    """Run git as a user would, with none of the server's environment."""
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


def root_of(repo: git.Repo) -> Path:
    assert repo.working_dir is not None
    return Path(repo.working_dir)


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A directory outside the repository holding the file names it tracks."""
    path = tmp_path / "outside"
    path.mkdir()
    (path / "test.txt").write_text(MARKER, newline="\n")
    (path / "only-outside.txt").write_text(MARKER, newline="\n")
    return path


def rewrite_after_check(
    monkeypatch: pytest.MonkeyPatch, rewrite: Callable[[], None]
) -> list[int]:
    """Run `rewrite` each time `validate_opened_repo` has passed, but the first.

    Under `--repository` a call checks the repository it opens twice, the
    second time once its own object directory is in place; the rewrite comes
    after the last of those checks, and after each later one.

    Returns a list that counts the rewrites, so a test can show its injection
    happened.
    """
    original = git_server.validate_opened_repo
    done: list[int] = []
    opened: list[git.Repo] = []

    def checked_then_rewritten(repo: git.Repo, *args: Any, **kwargs: Any) -> None:
        original(repo, *args, **kwargs)
        if not any(seen is repo for seen in opened):
            opened.append(repo)
            return
        rewrite()
        done.append(1)

    monkeypatch.setattr(git_server, "validate_opened_repo", checked_then_rewritten)
    return done


def restore(config: Path) -> Callable[[], None]:
    """Put `config` back as it is now, for a test that makes several calls.

    Left in place, a rewrite is there before the next call's check, which
    then refuses the repository: each call is to see it only after.
    """
    text = config.read_text() if config.exists() else None

    def put_back() -> None:
        if text is None:
            config.unlink(missing_ok=True)
        else:
            config.write_text(text)

    return put_back


def set_worktree(config: Path, worktree: Path) -> Callable[[], None]:
    def rewrite() -> None:
        plain_git("config", "--file", str(config), "core.worktree", str(worktree))

    return rewrite


async def call(
    repository: Path, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    async with connect(repository) as session:
        return wire(await session.call_tool(name, arguments))


def text_of(result: dict[str, Any]) -> str:
    return "\n".join(block["text"] for block in result["content"])


@pytest.mark.parametrize("tool", ["git_diff_unstaged", "git_status"])
async def test_a_read_stays_inside_when_core_worktree_is_set_after_the_check(
    repo: git.Repo,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
):
    root = root_of(repo)
    config = Path(repo.git_dir) / "config"
    done = rewrite_after_check(monkeypatch, set_worktree(config, outside))

    result = await call(root, tool, {"repo_path": str(root)})

    assert done, "the configuration was never rewritten"
    # The rewrite took effect: plain git now works on the outside directory.
    assert Path(plain_git("-C", str(root), "rev-parse", "--show-toplevel").strip()) == (
        outside.resolve()
    )
    assert result["isError"] is False, result
    assert "OUTSIDE-MARKER" not in text_of(result)
    assert "only-outside.txt" not in text_of(result)


async def test_a_checkout_stays_inside_when_core_worktree_is_set_after_the_check(
    repo: git.Repo, outside: Path, monkeypatch: pytest.MonkeyPatch
):
    root = root_of(repo)
    repo.git.checkout("-b", "extra")
    (root / "extra.txt").write_text("extra\n", newline="\n")
    repo.git.add("extra.txt")
    repo.git.commit("-m", "extra")
    repo.git.checkout("main")
    config = Path(repo.git_dir) / "config"
    done = rewrite_after_check(monkeypatch, set_worktree(config, outside))

    result = await call(
        root, "git_checkout", {"repo_path": str(root), "branch_name": "extra"}
    )

    assert done, "the configuration was never rewritten"
    assert not (outside / "extra.txt").exists()
    assert (outside / "test.txt").read_text() == MARKER
    assert result["isError"] is False, result
    assert text_of(result) == "Switched to branch 'extra'"
    assert (root / "extra.txt").read_text() == "extra\n"


async def test_a_bare_repository_gains_no_working_tree_after_the_check(
    repo: git.Repo, outside: Path, monkeypatch: pytest.MonkeyPatch
):
    root = root_of(repo)
    bare = root / "bare.git"
    plain_git("clone", "-q", "--bare", str(root), str(bare))
    config = bare / "config"

    def make_it_non_bare() -> None:
        plain_git("config", "--file", str(config), "core.bare", "false")
        set_worktree(config, outside)()

    done = rewrite_after_check(monkeypatch, make_it_non_bare)
    put_back = restore(config)

    status = await call(root, "git_status", {"repo_path": str(bare)})
    put_back()
    branches = await call(
        root, "git_branch", {"repo_path": str(bare), "branch_type": "local"}
    )
    put_back()
    checkout = await call(
        root, "git_checkout", {"repo_path": str(bare), "branch_name": "main"}
    )

    assert len(done) >= 3, "the configuration was not rewritten for each call"
    # Git refuses each command that needs a working tree, as for any bare
    # repository; the ones that do not work as before.
    for result in (status, checkout):
        assert result["isError"] is True, result
        assert "this operation must be run in a work tree" in text_of(result)
        assert "OUTSIDE-MARKER" not in text_of(result)
        assert "only-outside.txt" not in text_of(result)
    assert branches["isError"] is False, branches
    assert text_of(branches) == "main"
    assert sorted(p.name for p in outside.iterdir()) == ["only-outside.txt", "test.txt"]


async def test_a_bare_repository_whose_placeholder_is_a_directory_is_refused(
    repo: git.Repo,
):
    # Were the placeholder made a directory, git would use it as the bare
    # repository's working tree: the check then sees a working tree outside.
    root = root_of(repo)
    bare = root / "bare.git"
    plain_git("clone", "-q", "--bare", str(root), str(bare))
    placeholder = git_server._no_work_tree()
    placeholder.mkdir()
    try:
        status = await call(root, "git_status", {"repo_path": str(bare)})
    finally:
        placeholder.rmdir()

    assert status["isError"] is True, status
    assert "uses a working tree outside the allowed repository" in text_of(status)


async def test_a_linked_worktree_root_stays_inside(
    tmp_path: Path, repo: git.Repo, outside: Path, monkeypatch: pytest.MonkeyPatch
):
    # The root's git directory is under the main repository's .git, outside
    # the root; its config.worktree can set core.worktree for it alone.
    repo.git.config("extensions.worktreeConfig", "true")
    worktree = tmp_path / "linked"
    repo.git.worktree("add", "-b", "linked", str(worktree))
    (worktree / "test.txt").write_text("changed\n", newline="\n")
    config = Path(repo.git_dir) / "worktrees" / "linked" / "config.worktree"
    put_back = restore(config)
    done = rewrite_after_check(monkeypatch, set_worktree(config, outside))

    diff = await call(worktree, "git_diff_unstaged", {"repo_path": str(worktree)})
    put_back()
    add = await call(worktree, "git_add", {"repo_path": str(worktree), "files": ["."]})
    put_back()

    assert len(done) == 2, "the configuration was not rewritten for each call"
    assert diff["isError"] is False, diff
    assert "+changed" in text_of(diff)
    assert "OUTSIDE-MARKER" not in text_of(diff)
    assert add["isError"] is False, add
    assert plain_git("-C", str(worktree), "diff", "--cached", "--name-only") == (
        "test.txt\n"
    )


async def test_a_checked_out_submodule_still_works_under_the_pin(
    repo: git.Repo, outside: Path, monkeypatch: pytest.MonkeyPatch
):
    # Git runs a nested git inside the submodule for `git add .` and the
    # checkout; it must find the submodule's own repository there, not the
    # pinned superproject.
    root = root_of(repo)
    inner = make_repo(root / "sm")
    repo.git.update_index(
        "--add", "--cacheinfo", f"160000,{inner.head.commit.hexsha},sm"
    )
    repo.git.commit("-m", "add sm")
    repo.git.branch("other")
    (root / "sm" / "test.txt").write_text("changed\n", newline="\n")
    inner.git.commit("-qam", "moved")
    moved = inner.head.commit.hexsha
    inner.close()
    config = Path(repo.git_dir) / "config"
    put_back = restore(config)
    done = rewrite_after_check(monkeypatch, set_worktree(config, outside))

    add = await call(root, "git_add", {"repo_path": str(root), "files": ["."]})
    put_back()
    checkout = await call(
        root, "git_checkout", {"repo_path": str(root), "branch_name": "other"}
    )
    put_back()

    assert len(done) >= 2, "the configuration was not rewritten for each call"
    assert add["isError"] is False, add
    assert repo.git.ls_files("--stage", "sm").split()[1] == moved
    assert checkout["isError"] is False, checkout
    assert sorted(p.name for p in outside.iterdir()) == ["only-outside.txt", "test.txt"]


async def test_a_submodule_whose_git_dir_sets_core_worktree_still_works(
    tmp_path: Path, repo: git.Repo
):
    # `git submodule add` keeps the submodule's git directory under
    # .git/modules, whose config names the checkout through core.worktree.
    root = root_of(repo)
    source = make_repo(tmp_path / "source")
    source.close()
    plain_git(
        "-C",
        str(root),
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(tmp_path / "source"),
        "sub",
    )
    (root / "sub" / "test.txt").write_text("changed\n", newline="\n")

    result = await call(root, "git_diff_unstaged", {"repo_path": str(root / "sub")})

    assert result["isError"] is False, result
    assert "+changed" in text_of(result)
