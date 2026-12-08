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
from conftest import connect, make_repo, wire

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


async def test_bare_repository_root_is_accepted(tmp_path: Path, repo: git.Repo):
    # A bare repository is its own git directory and has no working tree.
    bare = tmp_path / "bare.git"
    run_git(tmp_path, "clone", "-q", "--bare", str(root_of(repo)), str(bare))
    result = await call(bare, "git_log", {"repo_path": str(bare)})
    assert result["isError"] is False, result
