"""What `git_commit` records from the index, and what it refuses (#6014).

GitPython decodes every path in an index as strict UTF-8, so one staged file
named in Latin-1 made `git_commit` report that nothing was staged, and one
tracked file so named made it fail for every other file too. Git now compares
the index and writes its tree, and GitPython still writes the commit. These
tests drive the tool through the protocol over such an index, and pin the
behavior around it that the change could have altered: hooks, signing, the
message, the reflog, unmerged, intent-to-add and submodule entries.

The entries are written with `git update-index --index-info`, which takes a
path's bytes without needing the file, because macOS and Windows cannot hold a
file with such a name. The one test that needs the file runs on Linux.
"""

import os
import subprocess
import sys
from pathlib import Path

import git
import pytest
from conftest import connect, posix_only, root_of, text_result, tool_error, wire

LATIN1 = b"caf\xe9.txt"
NOTHING_STAGED = tool_error(
    "git_commit",
    "No changes staged for commit. Use git_add to stage changes first; "
    "git_status shows what is currently staged.",
)


async def call_commit(repo: git.Repo, message: str = "commit it") -> dict[str, object]:
    async with connect(None) as session:
        return wire(
            await session.call_tool(
                "git_commit", {"repo_path": str(root_of(repo)), "message": message}
            )
        )


def committed(repo: git.Repo) -> dict[str, object]:
    return text_result(
        f"Changes committed successfully with hash {repo.head.commit.hexsha}"
    )


def run_git(repo: git.Repo, *args: str, stdin: bytes = b"") -> bytes:
    """Run git with bytes in and out: GitPython would decode the paths."""
    return subprocess.run(
        ["git", *args], cwd=root_of(repo), input=stdin, capture_output=True, check=True
    ).stdout


def stage_entry(repo: git.Repo, path: bytes, *stages: int) -> None:
    """Put `path` in the index, at stage 0 or as an unmerged entry's stages."""
    blob = run_git(repo, "hash-object", "-w", "--stdin", stdin=b"content\n").strip()
    run_git(
        repo,
        "update-index",
        "-z",
        "--index-info",
        stdin=b"".join(
            b"100644 %s %d\t%s\0" % (blob, stage, path) for stage in stages or (0,)
        ),
    )


def tree_paths(repo: git.Repo) -> list[bytes]:
    return run_git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD").split(b"\0")[:-1]


async def test_staged_non_utf8_path_is_committed(repo: git.Repo):
    parent = repo.head.commit
    stage_entry(repo, b"d\xe9p\xf4t/" + LATIN1)

    result = await call_commit(repo)

    assert result == committed(repo)
    assert tree_paths(repo) == [b"d\xe9p\xf4t/" + LATIN1, b"test.txt"]
    assert list(repo.head.commit.parents) == [parent]
    assert run_git(repo, "diff", "--cached", "--name-only") == b""


async def test_tracked_non_utf8_path_does_not_block_other_commits(repo: git.Repo):
    stage_entry(repo, LATIN1)
    run_git(repo, "commit", "-m", "track it")

    # Nothing is staged, though the index holds the name.
    assert await call_commit(repo) == NOTHING_STAGED

    stage_entry(repo, b"new.txt")
    result = await call_commit(repo)

    assert result == committed(repo)
    assert tree_paths(repo) == [LATIN1, b"new.txt", b"test.txt"]


async def test_non_utf8_path_is_committed_on_an_unborn_branch(tmp_path: Path):
    repo = git.Repo.init(tmp_path / "unborn", initial_branch="main")
    try:
        stage_entry(repo, LATIN1)

        result = await call_commit(repo)

        assert result == committed(repo)
        assert tree_paths(repo) == [LATIN1]
        assert repo.head.commit.parents == ()
    finally:
        repo.close()


async def test_merge_of_a_non_utf8_path_is_concluded(repo: git.Repo):
    # The side branch's tip is built from the index alone, and MERGE_HEAD
    # written by hand: a checkout or a merge would have to write the file.
    head = repo.head.commit
    stage_entry(repo, LATIN1)
    tree = run_git(repo, "write-tree").decode().strip()
    side = repo.git.commit_tree(tree, "-p", head.hexsha, "-m", "side")
    merge_head = Path(repo.git_dir) / "MERGE_HEAD"
    merge_head.write_text(f"{side}\n")

    result = await call_commit(repo)

    assert result == committed(repo)
    assert tree_paths(repo) == [LATIN1, b"test.txt"]
    assert [p.hexsha for p in repo.head.commit.parents] == [head.hexsha, side]
    assert not merge_head.exists()


@pytest.mark.skipif(
    sys.platform != "linux", reason="needs a filesystem that takes any byte in a name"
)
async def test_file_with_a_non_utf8_name_is_added_and_committed(repo: git.Repo):
    # A path's undecodable bytes travel in a str as surrogates.
    (root_of(repo) / os.fsdecode(LATIN1)).write_bytes(b"content\n")
    async with connect(None) as session:
        await session.call_tool(
            "git_add", {"repo_path": str(root_of(repo)), "files": ["."]}
        )

    result = await call_commit(repo)

    assert result == committed(repo)
    assert tree_paths(repo) == [LATIN1, b"test.txt"]
    assert run_git(repo, "status", "--porcelain") == b""


@pytest.mark.parametrize(
    ("path", "shown"), [(b"both.txt", "both.txt"), (LATIN1, "caf\ufffd.txt")]
)
async def test_unmerged_entry_is_refused_by_name(
    repo: git.Repo, path: bytes, shown: str
):
    head = repo.head.commit
    stage_entry(repo, path, 1, 2, 3)
    first = run_git(repo, "ls-files", "--unmerged", "-z").split(b"\t")[0].decode()

    result = await call_commit(repo)

    assert result == tool_error("git_commit", f"{first}\t{shown}")
    assert repo.head.commit == head


async def test_intent_to_add_entry_is_not_recorded(repo: git.Repo):
    # `git add -N` stages no content, so git leaves the file out of the
    # commit; GitPython recorded it as an empty file.
    (root_of(repo) / "later.txt").write_text("not staged yet\n", newline="\n")
    run_git(repo, "add", "--intent-to-add", "later.txt")
    assert await call_commit(repo) == NOTHING_STAGED

    stage_entry(repo, b"new.txt")
    result = await call_commit(repo)

    assert result == committed(repo)
    assert tree_paths(repo) == [b"new.txt", b"test.txt"]


async def test_intent_to_add_alone_is_no_first_commit(tmp_path: Path):
    repo = git.Repo.init(tmp_path / "unborn", initial_branch="main")
    try:
        (root_of(repo) / "later.txt").write_text("not staged yet\n", newline="\n")
        run_git(repo, "add", "--intent-to-add", "later.txt")

        assert await call_commit(repo) == NOTHING_STAGED
        assert not repo.head.is_valid()
    finally:
        repo.close()


async def test_staged_submodule_counts_when_diffs_ignore_submodules(repo: git.Repo):
    # `git commit` records a staged submodule whatever this setting says.
    run_git(repo, "config", "diff.ignoreSubmodules", "all")
    commit = "1" * 40
    run_git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},sub")

    result = await call_commit(repo)

    assert result == committed(repo)
    assert repo.git.ls_tree("HEAD", "sub") == f"160000 commit {commit}\tsub"


@posix_only
async def test_no_hook_runs_and_nothing_is_signed(repo: git.Repo):
    log = Path(repo.git_dir) / "hook-ran"
    hooks = Path(repo.git_dir) / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in (
        "pre-commit",
        "prepare-commit-msg",
        "commit-msg",
        "post-commit",
        "post-index-change",
        "reference-transaction",
    ):
        (hooks / name).write_text(f'#!/bin/sh\necho {name} >> "{log}"\n')
        (hooks / name).chmod(0o755)
    run_git(repo, "config", "commit.gpgSign", "true")
    run_git(repo, "config", "gpg.program", "false")
    stage_entry(repo, b"new.txt")
    assert "post-index-change" in log.read_text()  # the hooks are live
    log.unlink()

    result = await call_commit(repo)

    assert result == committed(repo)
    assert not log.exists()
    assert b"gpgsig" not in run_git(repo, "cat-file", "commit", "HEAD")


@pytest.mark.parametrize("message", ["", "# not a comment\n\n\nbody  \n\n", "caf\xe9"])
async def test_message_is_recorded_as_given(repo: git.Repo, message: str):
    stage_entry(repo, b"new.txt")

    result = await call_commit(repo, message)

    assert result == committed(repo)
    raw = run_git(repo, "cat-file", "commit", "HEAD")
    assert raw.split(b"\n\n", 1)[1] == message.encode()
    # The reflog carries the message's first line, with no "commit: " before it.
    reflog = (Path(repo.git_dir) / "logs" / "HEAD").read_bytes()
    assert reflog.endswith(b"\t" + message.split("\n")[0].encode() + b"\n")


async def test_unreadable_index_is_reported_as_gits_error(repo: git.Repo):
    head = repo.head.commit
    (Path(repo.git_dir) / "index").write_bytes(b"not an index")

    result = await call_commit(repo)

    assert result["isError"] is True
    assert "index file smaller than expected" in str(result["content"])
    assert repo.head.commit == head
