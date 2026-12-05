"""A file in a git directory that shares its contents with another, under `--repository`.

Git appends to a reflog in place, and rewrites the merge and commit message
files (`MERGE_MSG`, `COMMIT_EDITMSG`, ...) in place, so such a file
hard-linked to a file elsewhere takes git's write there. `_check_shared_files`
refuses a regular file with more than one hard link in a git directory,
except in an object store, which a local clone hard-links and git never
writes in place; a link that would lead a write onto such a store is refused
too. The refusal names the entry found in the git directory.

The tests drive the real server through a client, except where only this
check's own answer is in question. The controls keep a local clone, a
submodule cloned from a local path, and a `hooks` linked to a shared
directory (which this check does not walk) working.
"""

import os
from pathlib import Path
from typing import Any

import git
import pytest
from conftest import connect, make_repo, rmtree, wire

from mcp_server_git.server import _check_shared_files

ORIGINAL = "ORIGINAL-OUTSIDE-CONTENT\n"

needs_symlinks = pytest.mark.skipif(
    os.name == "nt", reason="creating a symbolic link needs a privilege"
)


def root_of(repo: git.Repo) -> Path:
    assert repo.working_dir is not None
    return Path(repo.working_dir)


async def call(
    repository: Path, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    async with connect(repository) as session:
        return wire(await session.call_tool(tool, arguments))


def refuses(result: dict[str, Any], entry: Path) -> bool:
    """The result is the refusal naming `entry` in the git directory."""
    text = result["content"][0]["text"]
    return (
        result["isError"] is True
        and f"has '{entry}' in its git directory" in text
        and "not allowed with --repository" in text
    )


def has_shared_file(directory: Path) -> bool:
    return any(p.stat().st_nlink > 1 for p in directory.rglob("*") if p.is_file())


@pytest.mark.parametrize("entry", ["logs/HEAD", "logs/refs/heads/main"])
async def test_hard_linked_reflog_is_refused(
    tmp_path: Path, repo: git.Repo, entry: str
):
    root = root_of(repo)
    outside = tmp_path / "outside.txt"
    outside.write_text(ORIGINAL)
    reflog = Path(repo.git_dir).resolve() / entry
    reflog.unlink()
    os.link(outside, reflog)
    (root / "new.txt").write_text("new\n")
    repo.git.add("new.txt")
    result = await call(
        root, "git_commit", {"repo_path": str(root), "message": "payload"}
    )
    assert outside.read_text() == ORIGINAL
    assert refuses(result, reflog), result


async def test_hard_linked_reflog_is_refused_before_a_checkout(
    tmp_path: Path, repo: git.Repo
):
    root = root_of(repo)
    outside = tmp_path / "outside.txt"
    outside.write_text(ORIGINAL)
    repo.git.branch("other")
    reflog = Path(repo.git_dir).resolve() / "logs" / "HEAD"
    reflog.unlink()
    os.link(outside, reflog)
    result = await call(
        root, "git_checkout", {"repo_path": str(root), "branch_name": "other"}
    )
    assert outside.read_text() == ORIGINAL
    assert refuses(result, reflog), result
    assert repo.active_branch.name == "main"


async def test_local_clone_is_accepted(tmp_path: Path, repo: git.Repo):
    # A local clone hard-links every file of the source's object store.
    repo.git.gc("-q")
    (root_of(repo) / "loose.txt").write_text("loose\n")
    repo.git.add("loose.txt")
    repo.git.commit("-qm", "loose object")
    clone = git.Repo.clone_from(root_of(repo), tmp_path / "clone")
    try:
        assert has_shared_file(Path(clone.git_dir) / "objects")
        clone_root = root_of(clone)
        with clone.config_writer() as config:
            config.set_value("user", "name", "Test User")
            config.set_value("user", "email", "test@example.com")
        (clone_root / "new.txt").write_text("new\n")
        async with connect(clone_root) as session:
            for tool, arguments in (
                ("git_status", {}),
                ("git_add", {"files": ["new.txt"]}),
                ("git_commit", {"message": "in the clone"}),
                ("git_create_branch", {"branch_name": "side"}),
                ("git_checkout", {"branch_name": "side"}),
                ("git_log", {}),
            ):
                result = wire(
                    await session.call_tool(
                        tool, {"repo_path": str(clone_root), **arguments}
                    )
                )
                assert result["isError"] is False, (tool, result)
    finally:
        clone.close()


async def test_submodule_cloned_from_a_local_path_is_accepted(
    tmp_path: Path, repo: git.Repo
):
    # `git submodule add` of a local path hard-links the submodule's objects
    # into `.git/modules/<name>/objects` of the superproject.
    make_repo(tmp_path / "source").close()
    root = root_of(repo)
    repo.git.execute(
        [
            "git",
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(tmp_path / "source"),
            "sm",
        ]
    )
    repo.git.commit("-qm", "add submodule")
    assert has_shared_file(Path(repo.git_dir) / "modules")
    for repo_path in (root, root / "sm"):
        result = await call(root, "git_status", {"repo_path": str(repo_path)})
        assert result["isError"] is False, (repo_path, result)


@needs_symlinks
async def test_link_onto_a_shared_object_store_is_refused(
    tmp_path: Path, repo: git.Repo
):
    # The exemption holds only for the store itself: a link to a shared
    # object file is refused, whether it leads into the store, onto the
    # directory holding it, or to the file.
    clone = git.Repo.clone_from(root_of(repo), tmp_path / "clone")
    clone_root = root_of(clone)
    git_dir = Path(clone.git_dir).resolve()
    clone.close()
    shared = next(
        p
        for p in (git_dir / "objects").rglob("*")
        if p.is_file() and p.stat().st_nlink > 1
    )
    for name, target, is_dir in (
        ("into-store", shared.parent, True),
        ("onto-git-dir", git_dir, True),
        ("onto-file", shared, False),
    ):
        link = git_dir / name
        link.symlink_to(target, target_is_directory=is_dir)
        result = await call(clone_root, "git_status", {"repo_path": str(clone_root)})
        assert refuses(result, link), (name, result)
        link.unlink()


@needs_symlinks
async def test_links_without_shared_files_are_accepted(repo: git.Repo):
    # With no shared object file, a link back to the git directory is as
    # before.
    root = root_of(repo)
    git_dir = Path(repo.git_dir)
    (git_dir / "loop").symlink_to(git_dir, target_is_directory=True)
    result = await call(root, "git_status", {"repo_path": str(root)})
    assert result["isError"] is False, result


@needs_symlinks
async def test_worktree_git_dir_inside_an_object_store_is_not_exempt(
    tmp_path: Path, repo: git.Repo
):
    # A linked worktree's git directory moved to `<common>/objects/nested`
    # holds files git rewrites in place (`MERGE_MSG`); they are judged from
    # that git directory, where they are not in a store.
    root = root_of(repo)
    outside = tmp_path / "outside.txt"
    outside.write_text(ORIGINAL)
    nested = root / "nested"
    repo.git.worktree("add", "-q", "-b", "wtb", str(nested))
    git_dir = Path(repo.git_dir).resolve()
    moved = git_dir / "objects" / "nested"
    (git_dir / "worktrees" / "nested").rename(moved)
    (nested / ".git").write_text(f"gitdir: {moved}\n")
    (moved / "commondir").write_text("../..\n")
    repo.git.branch("other")
    os.link(outside, moved / "MERGE_MSG")
    result = await call(
        root,
        "git_merge",
        {
            "repo_path": str(nested),
            "source_branch": "other",
            "fast_forward_only": False,
        },
    )
    assert outside.read_text() == ORIGINAL
    assert refuses(result, moved / "MERGE_MSG"), result


@needs_symlinks
def test_hooks_linked_to_a_shared_directory_is_not_walked(
    tmp_path: Path, repo: git.Repo
):
    # A shared hooks directory elsewhere may hold anything, a hard-linked
    # file or a directory that cannot be read; this check does not walk it.
    shared_hooks = tmp_path / "shared-hooks"
    shared_hooks.mkdir()
    (tmp_path / "original").write_text("x\n")
    os.link(tmp_path / "original", shared_hooks / "pre-commit")
    git_dir = Path(repo.git_dir).resolve()
    hooks = git_dir / "hooks"
    rmtree(hooks)
    hooks.symlink_to(shared_hooks, target_is_directory=True)
    _check_shared_files(root_of(repo), {git_dir})


@needs_symlinks
async def test_hard_link_in_a_real_hooks_directory_is_refused(
    tmp_path: Path, repo: git.Repo
):
    # A real hooks directory is part of the git directory, so its files are
    # checked like any other.
    root = root_of(repo)
    git_dir = Path(repo.git_dir).resolve()
    (tmp_path / "original").write_text("x\n")
    linked = git_dir / "hooks" / "pre-commit"
    linked.parent.mkdir(exist_ok=True)
    linked.unlink(missing_ok=True)
    os.link(tmp_path / "original", linked)
    result = await call(root, "git_status", {"repo_path": str(root)})
    assert refuses(result, linked), result


@needs_symlinks
def test_links_in_a_real_hooks_directory_are_not_followed(
    tmp_path: Path, repo: git.Repo
):
    # Only the files of a real hooks directory are checked; a link in it
    # leads somewhere this check does not walk.
    shared = tmp_path / "shared"
    shared.mkdir()
    (tmp_path / "original").write_text("x\n")
    os.link(tmp_path / "original", shared / "pre-commit")
    git_dir = Path(repo.git_dir).resolve()
    (git_dir / "hooks" / "shared").symlink_to(shared, target_is_directory=True)
    _check_shared_files(root_of(repo), {git_dir})


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0,
    reason="needs POSIX permissions that bind the caller",
)
async def test_unreadable_directory_is_refused_not_crashed(repo: git.Repo):
    root = root_of(repo)
    unreadable = Path(repo.git_dir).resolve() / "hooks" / "locked"
    unreadable.mkdir(parents=True)
    unreadable.chmod(0)
    try:
        result = await call(root, "git_status", {"repo_path": str(root)})
    finally:
        unreadable.chmod(0o700)
    assert refuses(result, unreadable), result
    assert "which cannot be read" in result["content"][0]["text"]
