"""A checked-out submodule's git directory is held to the `--repository` boundary.

Under `--repository`, the git directory and common directory of each
checked-out submodule (and each submodule inside one) must lie inside the
allowed repository, or be absorbed under `modules/` in the opened
repository's own, and hold nothing that resolves outside it, as the opened
repository's own must.

Each test drives the real server through an in-process client
(`conftest.connect`) and asserts on what comes back, and that the file
outside the allowed repository is unchanged.
"""

import os
import sys
import time
from pathlib import Path
from typing import Any

import git
import pytest
from conftest import connect, make_repo, wire
from test_submodule_config import embed, record_gitlink, root_of

from mcp_server_git import server as git_server
from mcp_server_git.server import validate_opened_repo

needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symbolic link needs a privilege"
)


async def call(
    name: str, arguments: dict[str, Any], repository: Path
) -> dict[str, Any]:
    async with connect(repository) as session:
        return wire(await session.call_tool(name, arguments))


LEADS_OUTSIDE = "in its git directory, which leads outside it"
GIT_DIR_OUTSIDE = "uses a git directory outside the allowed repository"
NOT_UNDER_DOT_GIT = "uses a git directory that is not under a .git directory"
WORKING_TREE_ELSEWHERE = "uses a submodule whose working tree is not its own directory"


def refused(result: dict[str, Any], why: str, hidden: Path) -> bool:
    """Whether `result` is a refusal saying `why`, without naming `hidden`."""
    text = result["content"][0]["text"]
    return result["isError"] is True and why in text and str(hidden) not in text


def outside_index(tmp_path: Path) -> Path:
    """The index of a repository outside the allowed one, which must stay intact."""
    outside = make_repo(tmp_path / "outside")
    outside.close()
    return tmp_path / "outside" / ".git" / "index"


def link_index_outside(submodule: git.Repo, index: Path) -> None:
    """Make `submodule`'s index a link to `index`, with its working tree changed."""
    own = Path(submodule.git_dir) / "index"
    own.unlink()
    try:
        own.symlink_to(index)
    except OSError:
        pytest.skip("symlinks are not available")
    submodule.git.config("core.splitIndex", "true")
    submodule.git.config("status.renames", "false")
    time.sleep(1.1)  # a later mtime, so git does not trust the cached stat
    with (root_of(submodule) / "test.txt").open("a") as f:
        f.write("changed\n")


@needs_symlinks
@pytest.mark.parametrize("files", [["."], ["sm"]])
async def test_a_submodule_index_linked_outside_is_refused(
    tmp_path: Path, repo: git.Repo, files: list[str]
):
    index = outside_index(tmp_path)
    before = index.read_bytes()
    sm = embed(repo, "sm")
    link_index_outside(sm, index)
    sm.close()
    (root_of(repo) / "test.txt").write_text("more\n")

    result = await call(
        "git_add", {"repo_path": str(root_of(repo)), "files": files}, root_of(repo)
    )

    assert refused(result, LEADS_OUTSIDE, index.resolve()), result
    assert index.read_bytes() == before


def nest(repo: git.Repo) -> git.Repo:
    """A submodule `sm` of `repo` with its own submodule `inner`, both recorded.

    `sm` is recorded at the commit that adds `inner`, so git sees no new
    commit in it and looks inside it for changes instead.
    """
    sm = make_repo(root_of(repo) / "sm")
    embed(sm, "inner").close()
    record_gitlink(repo, "sm", sm.head.commit.hexsha)
    repo.git.commit("-m", "add sm")
    return sm


@needs_symlinks
async def test_a_nested_submodule_index_linked_outside_is_refused(
    tmp_path: Path, repo: git.Repo
):
    index = outside_index(tmp_path)
    before = index.read_bytes()
    sm = nest(repo)
    inner = git.Repo(root_of(sm) / "inner")
    link_index_outside(inner, index)
    inner.close()
    sm.close()
    # A change in the outer submodule too, so git looks inside it first.
    (root_of(repo) / "sm" / "test.txt").write_text("changed\n")

    result = await call(
        "git_add", {"repo_path": str(root_of(repo)), "files": ["."]}, root_of(repo)
    )

    assert refused(result, LEADS_OUTSIDE, index.resolve()), result
    assert index.read_bytes() == before


async def test_a_submodule_git_file_naming_a_repository_outside_is_refused(
    tmp_path: Path, repo: git.Repo
):
    other = make_repo(tmp_path / "other")
    other.close()
    sm = root_of(repo) / "sm"
    sm.mkdir()
    (sm / ".git").write_text(f"gitdir: {tmp_path / 'other' / '.git'}\n")
    record_gitlink(repo, "sm", repo.head.commit.hexsha)

    result = await call("git_status", {"repo_path": str(root_of(repo))}, root_of(repo))

    other_git_dir = (tmp_path / "other" / ".git").resolve()
    assert refused(result, GIT_DIR_OUTSIDE, other_git_dir), result


async def test_a_submodule_git_dir_file_with_another_hard_link_is_refused(
    tmp_path: Path, repo: git.Repo
):
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("kept\n")
    sm = embed(repo, "sm")
    sm.close()
    reflog = root_of(repo) / "sm" / ".git" / "logs" / "HEAD"
    reflog.unlink()
    try:
        os.link(elsewhere, reflog)
    except OSError:
        pytest.skip("hard links are not available")

    result = await call("git_status", {"repo_path": str(root_of(repo))}, root_of(repo))

    assert refused(result, "a file with more than one hard link", elsewhere), result
    assert elsewhere.read_text() == "kept\n"


async def test_a_submodule_git_dir_in_the_working_tree_is_refused(repo: git.Repo):
    # Inside the allowed repository, but not under a `.git` directory.
    make_repo(root_of(repo) / "store").close()
    (root_of(repo) / "store" / ".git").rename(root_of(repo) / "plain")
    sm = root_of(repo) / "sm"
    sm.mkdir()
    (sm / ".git").write_text("gitdir: ../plain\n")
    record_gitlink(repo, "sm", repo.head.commit.hexsha)

    result = await call("git_status", {"repo_path": str(root_of(repo))}, root_of(repo))

    assert refused(result, NOT_UNDER_DOT_GIT, root_of(repo) / "plain"), result


@needs_symlinks
async def test_a_submodule_common_dir_outside_is_refused_before_any_walk(
    tmp_path: Path, repo: git.Repo
):
    # The submodule's own git directory links into its common directory,
    # which lies outside: the refusal is for the common directory, before
    # anything either one holds is walked or named.
    elsewhere = make_repo(tmp_path / "elsewhere")
    elsewhere.close()
    common = (tmp_path / "elsewhere" / ".git").resolve()
    embed(repo, "sm").close()
    git_dir = root_of(repo) / "sm" / ".git"
    (git_dir / "commondir").write_text(f"{common}\n")
    try:
        (git_dir / "zz").symlink_to(common)
        (common / "leak").symlink_to(tmp_path)
    except OSError:
        pytest.skip("symlinks are not available")

    result = await call("git_status", {"repo_path": str(root_of(repo))}, root_of(repo))

    assert refused(result, GIT_DIR_OUTSIDE, tmp_path / "elsewhere"), result


async def test_a_checked_out_submodule_is_served(repo: git.Repo):
    embed(repo, "sm").close()
    (root_of(repo) / "sm" / "test.txt").write_text("changed\n")
    (root_of(repo) / "test.txt").write_text("more\n")

    result = await call(
        "git_add", {"repo_path": str(root_of(repo)), "files": ["."]}, root_of(repo)
    )

    assert result["isError"] is False, result


async def test_a_nested_submodule_is_served(repo: git.Repo):
    nest(repo).close()
    (root_of(repo) / "sm" / "inner" / "test.txt").write_text("changed\n")
    (root_of(repo) / "sm" / "test.txt").write_text("changed\n")
    (root_of(repo) / "test.txt").write_text("more\n")

    result = await call(
        "git_add", {"repo_path": str(root_of(repo)), "files": ["."]}, root_of(repo)
    )

    assert result["isError"] is False, result


def add_submodule(superproject: git.Repo, source: Path, path: str) -> None:
    """`git submodule add`, which absorbs the git directory into `.git/modules`."""
    superproject.git.execute(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            str(source),
            path,
        ]
    )
    superproject.git.commit("-m", f"add {path}")


async def test_an_absorbed_submodule_is_served(tmp_path: Path, repo: git.Repo):
    make_repo(tmp_path / "source").close()
    add_submodule(repo, tmp_path / "source", "sm")
    (root_of(repo) / "sm" / "test.txt").write_text("changed\n")
    (root_of(repo) / "test.txt").write_text("more\n")

    result = await call(
        "git_add", {"repo_path": str(root_of(repo)), "files": ["."]}, root_of(repo)
    )

    assert result["isError"] is False, result


async def test_a_submodule_root_with_its_own_absorbed_submodule_is_served(
    tmp_path: Path,
):
    # The root is a submodule checkout whose git directory lives in its
    # superproject's `.git/modules/`, outside the root; its own submodule's
    # git directory lives inside that one, and so is the root's own too.
    make_repo(tmp_path / "leaf").close()
    middle = make_repo(tmp_path / "middle")
    add_submodule(middle, tmp_path / "leaf", "leaf")
    middle.close()
    top = make_repo(tmp_path / "top")
    add_submodule(top, tmp_path / "middle", "middle")
    top.git.execute(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "update",
            "--init",
            "--recursive",
        ]
    )
    root = tmp_path / "top" / "middle"
    assert (tmp_path / "top" / ".git" / "modules" / "middle" / "modules").is_dir()
    try:
        result = await call("git_add", {"repo_path": str(root), "files": ["."]}, root)
        assert result["isError"] is False, result
    finally:
        top.close()


async def test_a_submodule_that_is_not_checked_out_is_served(repo: git.Repo):
    record_gitlink(repo, "absent", repo.head.commit.hexsha)
    (root_of(repo) / "empty").mkdir()
    record_gitlink(repo, "empty", repo.head.commit.hexsha)
    (root_of(repo) / "test.txt").write_text("more\n")

    result = await call(
        "git_add",
        {"repo_path": str(root_of(repo)), "files": ["test.txt"]},
        root_of(repo),
    )

    assert result["isError"] is False, result


def moved_worktree(repo: git.Repo, index: Path, worktree: Path) -> None:
    """A nested submodule `sm` whose `core.worktree` names `worktree`.

    `worktree` holds a copy of `sm`'s files and its own `inner`, a repository
    whose index is linked to `index`.
    """
    sm = nest(repo)
    worktree.mkdir()
    (worktree / "test.txt").write_text((root_of(sm) / "test.txt").read_text())
    copy = make_repo(worktree / "inner")
    link_index_outside(copy, index)
    copy.close()
    sm.git.config("core.worktree", str(worktree))
    sm.close()
    (worktree / "test.txt").write_text("changed\n")


@needs_symlinks
@pytest.mark.parametrize("where", ["inside", "outside"])
async def test_a_submodule_working_tree_elsewhere_is_refused(
    tmp_path: Path, repo: git.Repo, where: str
):
    index = outside_index(tmp_path)
    before = index.read_bytes()
    worktree = (root_of(repo) if where == "inside" else tmp_path) / "elsewhere"
    moved_worktree(repo, index, worktree)
    (root_of(repo) / "test.txt").write_text("more\n")

    result = await call(
        "git_add", {"repo_path": str(root_of(repo)), "files": ["."]}, root_of(repo)
    )

    assert refused(result, WORKING_TREE_ELSEWHERE, worktree), result
    assert index.read_bytes() == before


async def test_a_linked_worktree_with_an_absorbed_submodule_is_served(
    tmp_path: Path, repo: git.Repo
):
    # Git absorbs a linked worktree's submodule into that worktree's own git
    # directory (`<common>/worktrees/<name>/modules/`), outside the root.
    make_repo(tmp_path / "source").close()
    add_submodule(repo, tmp_path / "source", "sm")
    worktree = tmp_path / "worktree"
    repo.git.worktree("add", str(worktree))
    with git.Repo(worktree) as linked:
        linked.git.execute(
            [
                "git",
                "-c",
                "protocol.file.allow=always",
                "submodule",
                "update",
                "--init",
            ]
        )
        git_dir = Path(linked.git_dir).resolve()
    assert (git_dir / "modules" / "sm").is_dir()
    (worktree / "test.txt").write_text("more\n")

    result = await call(
        "git_add", {"repo_path": str(worktree), "files": ["."]}, worktree
    )

    assert result["isError"] is False, result


def test_a_submodule_with_no_working_tree_is_checked_but_not_descended(
    repo: git.Repo,
):
    sm = nest(repo)
    sm.git.config("core.bare", "true")
    sm.close()
    git_server._ROOT_GIT_DIRS.pop(root_of(repo), None)

    validate_opened_repo(repo, root_of(repo), root_of(repo))


def test_a_submodule_git_cannot_open_is_skipped(repo: git.Repo):
    # Git cannot open it, nor can the nested git, so nothing there is used.
    (root_of(repo) / "broken").mkdir()
    (root_of(repo) / "broken" / ".git").write_text("gitdir: /nonexistent\n")
    record_gitlink(repo, "broken", repo.head.commit.hexsha)
    git_server._ROOT_GIT_DIRS.pop(root_of(repo), None)

    validate_opened_repo(repo, root_of(repo), root_of(repo))


def test_a_submodule_index_git_cannot_read_is_refused(repo: git.Repo):
    # Its git directory is still checked; an index git cannot read is then
    # refused, since the settings the submodule's own checks need cannot be
    # read through it.
    embed(repo, "sm").close()
    (root_of(repo) / "sm" / ".git" / "index").write_bytes(b"not an index")
    git_server._ROOT_GIT_DIRS.pop(root_of(repo), None)

    with pytest.raises(ValueError, match="has an index git cannot read"):
        validate_opened_repo(repo, root_of(repo), root_of(repo))


@needs_symlinks
def test_a_submodule_reached_twice_is_checked_once(repo: git.Repo):
    # A gitlink that resolves to a submodule already visited, here through a
    # link to it, is not descended again, so a link back cannot loop.
    embed(repo, "sm").close()
    try:
        (root_of(repo) / "again").symlink_to(root_of(repo) / "sm")
    except OSError:
        pytest.skip("symlinks are not available")
    record_gitlink(repo, "again", repo.head.commit.hexsha)
    git_server._ROOT_GIT_DIRS.pop(root_of(repo), None)

    validate_opened_repo(repo, root_of(repo), root_of(repo))


async def test_a_linked_worktree_submodule_naming_the_main_git_dir_is_refused(
    tmp_path: Path,
):
    # A linked worktree's common directory lies outside the root and is its
    # own, but only under `modules/` does it hold a submodule's git
    # directory; the common directory itself belongs to the main checkout.
    main = make_repo(tmp_path / "main")
    worktree = tmp_path / "worktree"
    main.git.worktree("add", str(worktree))
    common = Path(main.git_dir).resolve()
    (worktree / "sm").mkdir()
    (worktree / "sm" / ".git").write_text(f"gitdir: {common}\n")
    with git.Repo(worktree) as linked:
        record_gitlink(linked, "sm", linked.head.commit.hexsha)
    try:
        result = await call("git_status", {"repo_path": str(worktree)}, worktree)
        assert refused(result, GIT_DIR_OUTSIDE, common), result
    finally:
        main.close()
