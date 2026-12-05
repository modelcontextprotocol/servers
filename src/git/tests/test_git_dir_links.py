"""What a git directory may link to under `--repository`.

Git follows a symbolic link (or a Windows junction) in its git directory for
writing as well as reading, so a write that goes through a link lands
wherever that link leads. `_check_git_dir_contents` therefore holds every
entry of a git directory to the git directories the server admitted for the
repository:

- a link may lead only into those git directories, not merely into the
  working tree, since a checkout can put a link to anywhere in the working
  tree before git writes through it;
- `hooks` is judged like any other entry, since a reflog can be written
  through it;
- a refusal names the entry found in the git directory, never where it
  resolves.

Each test drives the real server through a client. The controls keep the
layouts that are legitimate working: a submodule's git directory under
`.git/modules`, a linked worktree, and a link that stays in the git
directory.
"""

import os
import subprocess
from pathlib import Path
from typing import Any

import git
import pytest
from conftest import connect, make_repo, rmtree, wire

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="symbolic links need privileges on Windows"
)

ORIGINAL = "ORIGINAL-OUTSIDE-CONTENT\n"


def root_of(repo: git.Repo) -> Path:
    assert repo.working_dir is not None
    return Path(repo.working_dir)


async def call(
    repository: Path, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    async with connect(repository) as session:
        return wire(await session.call_tool(tool, arguments))


def text(result: dict[str, Any]) -> str:
    return result["content"][0]["text"]


def refuses(result: dict[str, Any], entry: Path) -> bool:
    """The result is the refusal naming `entry` in the git directory."""
    return (
        result["isError"] is True
        and f"has '{entry}' in its git directory" in text(result)
        and "not allowed with --repository" in text(result)
    )


def commit(repo: git.Repo, name: str, content: str, message: str) -> None:
    (root_of(repo) / name).write_text(content)
    repo.git.add(name)
    repo.git.commit("-qm", message)


async def test_link_into_the_working_tree_is_refused(tmp_path: Path, repo: git.Repo):
    # `.git/logs` names a directory in the working tree, and a branch tracks
    # `reflogs/HEAD` as a link to a file outside. Checking that branch out
    # puts the link in place, and git then appends the reflog through both.
    root = root_of(repo)
    outside = tmp_path / "outside.txt"
    outside.write_text(ORIGINAL)
    repo.git.checkout("-qb", "payload")
    (root / "reflogs").mkdir()
    (root / "reflogs" / "HEAD").symlink_to(outside)
    repo.git.add("reflogs/HEAD")
    repo.git.commit("-qm", "payload")
    repo.git.checkout("-q", "main")
    assert not (root / "reflogs").exists()
    logs = Path(repo.git_dir) / "logs"
    rmtree(logs)
    logs.symlink_to("../reflogs")
    result = await call(
        root, "git_checkout", {"repo_path": str(root), "branch_name": "payload"}
    )
    assert outside.read_text() == ORIGINAL
    assert refuses(result, logs), result
    assert repo.active_branch.name == "main"


async def test_hooks_is_checked_like_any_other_entry(tmp_path: Path, repo: git.Repo):
    # `.git/hooks` is a link to a file outside, and `logs/refs/heads` leads
    # back to the git directory, so the reflog of a branch named `hooks` is
    # `.git/hooks`: a fast-forward merge appended to the file outside.
    root = root_of(repo)
    outside = tmp_path / "outside.txt"
    outside.write_text(ORIGINAL)
    repo.git.branch("hooks")
    commit(repo, "test.txt", "two\n", "second")
    repo.git.checkout("-q", "hooks")
    git_dir = Path(repo.git_dir)
    rmtree(git_dir / "hooks")
    (git_dir / "hooks").symlink_to(outside)
    rmtree(git_dir / "logs" / "refs" / "heads")
    (git_dir / "logs" / "refs" / "heads").symlink_to("../..")
    result = await call(
        root, "git_merge", {"repo_path": str(root), "source_branch": "main"}
    )
    assert outside.read_text() == ORIGINAL
    assert result["isError"] is True, result
    assert repo.head.commit.message.strip() == "initial commit"


async def test_hooks_linked_outside_is_refused(tmp_path: Path, repo: git.Repo):
    root = root_of(repo)
    shared = tmp_path / "shared-hooks"
    shared.mkdir()
    hooks = Path(repo.git_dir) / "hooks"
    rmtree(hooks)
    hooks.symlink_to(shared, target_is_directory=True)
    result = await call(root, "git_status", {"repo_path": str(root)})
    assert refuses(result, hooks), result


async def test_refusal_names_the_entry_not_where_it_resolves(
    tmp_path: Path, repo: git.Repo
):
    # The link names a path that is itself a link elsewhere: the refusal
    # names the entry in the git directory only.
    root = root_of(repo)
    private = tmp_path / "private-vault" / "keys"
    private.mkdir(parents=True)
    well_known = tmp_path / "well-known"
    well_known.symlink_to(private, target_is_directory=True)
    probe = Path(repo.git_dir) / "refs" / "probe"
    probe.symlink_to(well_known, target_is_directory=True)
    result = await call(root, "git_status", {"repo_path": str(root)})
    assert refuses(result, probe), result
    assert "private-vault" not in text(result)
    assert str(well_known) not in text(result)


async def test_submodule_is_accepted(tmp_path: Path, repo: git.Repo):
    # The submodule's git directory is `.git/modules/<name>` of the
    # superproject, which its checkout's `.git` file names.
    source = make_repo(tmp_path / "source")
    source.close()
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
    for repository, repo_path in ((root, root), (root, root / "sm")):
        result = await call(repository, "git_status", {"repo_path": str(repo_path)})
        assert result["isError"] is False, (repo_path, result)


async def test_linked_worktree_is_accepted(tmp_path: Path, repo: git.Repo):
    worktree = tmp_path / "worktree"
    repo.git.worktree("add", "-q", str(worktree))
    result = await call(worktree, "git_status", {"repo_path": str(worktree)})
    assert result["isError"] is False, result


async def test_links_within_the_git_directory_are_accepted(repo: git.Repo):
    # A link that stays in the git directory leads nowhere new, and neither
    # does one whose target is gone.
    root = root_of(repo)
    git_dir = Path(repo.git_dir)
    (git_dir / "head-link").symlink_to(git_dir / "HEAD")
    (git_dir / "refs-again").symlink_to(git_dir / "refs", target_is_directory=True)
    (git_dir / "gone").symlink_to(git_dir / "no-such-file")
    result = await call(root, "git_status", {"repo_path": str(root)})
    assert result["isError"] is False, result


def run_git(cwd: Path, *args: str, stdin: str | None = None, **env: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        input=stdin,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def branch_with_link(root: Path, path: str, target: Path, name: str) -> None:
    """Make branch `name`: `main` plus `path`, a link to `target`.

    Built with a private index, so nothing is written to the working tree or
    the repository's own index.
    """
    index = str(root.parent / f"{name}.index")
    blob = run_git(root, "hash-object", "-w", "--stdin", stdin=str(target))
    run_git(root, "read-tree", "main", GIT_INDEX_FILE=index)
    run_git(
        root,
        "update-index",
        "--add",
        "--cacheinfo",
        f"120000,{blob},{path}",
        GIT_INDEX_FILE=index,
    )
    tree = run_git(root, "write-tree", GIT_INDEX_FILE=index)
    commit = run_git(root, "commit-tree", tree, "-p", "main", "-m", name)
    run_git(root, "update-ref", f"refs/heads/{name}", commit)


IN_THE_TREE = "is not under a .git directory, where a checkout can write into it"


async def test_git_dir_in_the_working_tree_is_refused(tmp_path: Path):
    # The root's git directory is an ordinary folder, `store`, which a
    # checkout writes like any other: a branch tracking `store/logs/HEAD` as
    # a link outside had git_checkout append its reflog through it.
    outside = tmp_path / "outside.txt"
    outside.write_text(ORIGINAL)
    repo = make_repo(tmp_path / "root")
    root = root_of(repo)
    repo.close()
    (root / ".git").rename(root / "store")
    (root / ".git").write_text("gitdir: store\n")
    branch_with_link(root, "store/logs/HEAD", outside, "payload")
    (root / "store" / "logs" / "HEAD").unlink()
    result = await call(
        root, "git_checkout", {"repo_path": str(root), "branch_name": "payload"}
    )
    assert outside.read_text() == ORIGINAL
    assert result["isError"] is True and IN_THE_TREE in text(result), result
    assert not (root / "store" / "logs" / "HEAD").exists()


async def test_nested_git_dir_in_the_working_tree_is_refused(
    tmp_path: Path, repo: git.Repo
):
    # A nested repository whose `.git` file names a folder elsewhere in the
    # allowed tree.
    root = root_of(repo)
    nested = make_repo(root / "nested")
    nested.close()
    (root / "nested" / ".git").rename(root / "store")
    (root / "nested" / ".git").write_text(f"gitdir: {root / 'store'}\n")
    result = await call(root, "git_status", {"repo_path": str(root / "nested")})
    assert result["isError"] is True and IN_THE_TREE in text(result), result
    assert str(root / "store") not in text(result)


async def test_common_dir_in_the_working_tree_is_refused(
    tmp_path: Path, repo: git.Repo
):
    # A nested repository whose own `.git` is in place but whose `commondir`
    # names a folder elsewhere in the allowed tree.
    root = root_of(repo)
    store = make_repo(root / "elsewhere")
    store.close()
    nested = make_repo(root / "nested")
    nested.close()
    (root / "nested" / ".git" / "commondir").write_text("../../elsewhere-store\n")
    (root / "elsewhere" / ".git").rename(root / "elsewhere-store")
    result = await call(root, "git_status", {"repo_path": str(root / "nested")})
    assert result["isError"] is True and IN_THE_TREE in text(result), result


async def test_bare_repository_root_is_accepted(tmp_path: Path, repo: git.Repo):
    # A bare repository is its own git directory and has no working tree.
    bare = tmp_path / "bare.git"
    run_git(tmp_path, "clone", "-q", "--bare", str(root_of(repo)), str(bare))
    result = await call(bare, "git_log", {"repo_path": str(bare)})
    assert result["isError"] is False, result


async def test_refusal_of_a_git_dir_outside_names_no_resolved_path(
    tmp_path: Path, repo: git.Repo
):
    # `.git` is a link, through a well-known path, to another repository's.
    root = root_of(repo)
    secret = make_repo(tmp_path / "hidden" / "deep" / "secretrepo")
    secret.close()
    well_known = tmp_path / "well-known"
    well_known.symlink_to(tmp_path / "hidden", target_is_directory=True)
    (root / "nested").mkdir()
    (root / "nested" / ".git").symlink_to(
        well_known / "deep" / "secretrepo" / ".git", target_is_directory=True
    )
    result = await call(root, "git_status", {"repo_path": str(root / "nested")})
    assert result["isError"] is True, result
    assert "uses a git directory outside the allowed repository" in text(result)
    assert "hidden" not in text(result)
    assert "well-known" not in text(result)


async def test_refusal_of_a_working_tree_outside_names_no_resolved_path(
    tmp_path: Path, repo: git.Repo
):
    # `core.worktree` names a link, through a well-known path, to elsewhere.
    root = root_of(repo)
    (tmp_path / "hidden" / "deep" / "elsewhere").mkdir(parents=True)
    well_known = tmp_path / "well-known"
    well_known.symlink_to(tmp_path / "hidden", target_is_directory=True)
    nested = make_repo(root / "nested")
    with nested.config_writer() as config:
        config.set_value("core", "worktree", str(well_known / "deep" / "elsewhere"))
    nested.close()
    result = await call(root, "git_status", {"repo_path": str(root / "nested")})
    assert result["isError"] is True, result
    assert "uses a working tree outside the allowed repository" in text(result)
    assert "hidden" not in text(result)
    assert "well-known" not in text(result)


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0,
    reason="needs POSIX permissions that bind the caller",
)
async def test_unreadable_directory_is_refused_not_crashed(repo: git.Repo):
    # `hooks` is walked now, and may hold a directory the server cannot list.
    root = root_of(repo)
    unreadable = Path(repo.git_dir).resolve() / "hooks" / "locked"
    unreadable.mkdir(parents=True)
    unreadable.chmod(0)
    try:
        result = await call(root, "git_status", {"repo_path": str(root)})
    finally:
        unreadable.chmod(0o700)
    assert result["isError"] is True, result
    assert f"has '{unreadable}' in its git directory, which cannot be read" in text(
        result
    ), result
