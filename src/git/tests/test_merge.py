"""Protocol-level tests for the git_merge tool (#659).

git_merge merges a source into the current branch and either succeeds or
leaves the repository exactly as it was: it refuses a dirty tree, a detached
HEAD and a merge already in progress, allows only a fast-forward unless told
otherwise, and aborts a merge that stops on conflicts. Each test drives the
real server through a client (`conftest.connect`) and checks both the reply
and the repository afterwards.
"""

import os
import subprocess
import unicodedata
from pathlib import Path
from typing import Any

import git
import pytest
from conftest import connect, make_repo, text_result, tool_error, wire

from mcp_server_git.server import (
    _merge_failure,
    _on_disk_spelling,
    _submodules_replaced,
    _unsafe_index_entry,
)


def root_of(repo: git.Repo) -> Path:
    assert repo.working_dir is not None
    return Path(repo.working_dir)


async def merge(
    repo: git.Repo, source: str, *, repository: Path | None = None, **extra: Any
) -> dict[str, Any]:
    async with connect(repository) as session:
        return wire(
            await session.call_tool(
                "git_merge",
                {"repo_path": str(root_of(repo)), "source_branch": source, **extra},
            )
        )


def commit_file(repo: git.Repo, name: str, content: str) -> git.Commit:
    (root_of(repo) / name).write_text(content, newline="\n")
    repo.index.add([name])
    return repo.index.commit(f"write {name}")


def diverge(repo: git.Repo, *, conflicting: bool) -> None:
    """Give `feature` and `main` one commit each since they forked.

    With `conflicting`, both change test.txt; otherwise they touch different
    files. Leaves `main` checked out.
    """
    repo.git.checkout("-b", "feature")
    commit_file(repo, "test.txt" if conflicting else "feature.txt", "feature\n")
    repo.git.checkout("main")
    commit_file(repo, "test.txt" if conflicting else "main.txt", "main\n")


def assert_untouched(repo: git.Repo, head: str) -> None:
    assert repo.head.commit.hexsha == head
    assert repo.active_branch.name == "main"
    assert not (Path(repo.git_dir) / "MERGE_HEAD").exists()
    assert not repo.is_dirty(untracked_files=True)


async def test_fast_forward(repo: git.Repo):
    repo.git.checkout("-b", "feature")
    tip = commit_file(repo, "feature.txt", "feature\n")
    repo.git.checkout("main")

    result = await merge(repo, "feature")

    assert result == text_result(
        f"Fast-forwarded 'main' to 'feature' ({tip.hexsha[:7]})"
    )
    assert repo.active_branch.name == "main"
    assert repo.head.commit == tip
    assert (root_of(repo) / "feature.txt").read_text() == "feature\n"


async def test_repeating_a_merge_changes_nothing(repo: git.Repo):
    # Why the tool is annotated idempotent: once merged, the source is an
    # ancestor of HEAD, so the same call again is a no-op.
    repo.git.checkout("-b", "feature")
    commit_file(repo, "feature.txt", "feature\n")
    repo.git.checkout("main")
    await merge(repo, "feature")
    head = repo.head.commit.hexsha

    assert await merge(repo, "feature") == text_result(
        "Already up to date: 'main' already contains 'feature'"
    )
    assert_untouched(repo, head)


async def test_diverged_with_fast_forward_only_is_refused(repo: git.Repo):
    diverge(repo, conflicting=False)
    head = repo.head.commit.hexsha

    assert await merge(repo, "feature") == tool_error(
        "git_merge",
        "Cannot fast-forward 'main' to 'feature': the branches have diverged. "
        "Nothing was changed. Pass fast_forward_only=false to create a merge "
        "commit.",
    )
    assert_untouched(repo, head)


async def test_diverged_without_fast_forward_only_creates_merge_commit(
    repo: git.Repo,
):
    diverge(repo, conflicting=False)
    main_tip = repo.head.commit
    feature_tip = repo.commit("feature")

    result = await merge(repo, "feature", fast_forward_only=False)

    merged = repo.head.commit
    assert result == text_result(
        f"Merged 'feature' into 'main' with merge commit {merged.hexsha[:7]}"
    )
    assert merged.parents == (main_tip, feature_tip)
    assert repo.active_branch.name == "main"
    assert not repo.is_dirty(untracked_files=True)
    assert (root_of(repo) / "feature.txt").exists()


async def test_fast_forward_still_fast_forwards_when_merge_commits_allowed(
    repo: git.Repo,
):
    # merge.ff=false in the config would make a merge commit; the tool passes
    # --ff, so a fast-forward stays a fast-forward.
    with repo.config_writer() as config:
        config.set_value("merge", "ff", "false")
    repo.git.checkout("-b", "feature")
    tip = commit_file(repo, "feature.txt", "feature\n")
    repo.git.checkout("main")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result == text_result(
        f"Fast-forwarded 'main' to 'feature' ({tip.hexsha[:7]})"
    )
    assert repo.head.commit == tip


@pytest.mark.parametrize("target", ["main", "topic=work", "=topic"])
async def test_target_branch_merge_options_cannot_pick_the_strategy(
    repo: git.Repo, target: str
):
    # A `-s` in the target's mergeOptions would make git try that strategy
    # (here `ours`, which drops the source's changes); the tool merges with
    # its own strategy, as described (#5849), whatever the branch is called:
    # a name may hold `=`, which `git -c` would split at.
    diverge(repo, conflicting=False)
    if target != "main":
        repo.git.branch("-m", "main", target)
    repo.git.config(f"branch.{target}.mergeOptions", "-s ours")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert not result.get("isError")
    assert (root_of(repo) / "feature.txt").read_text() == "feature\n"
    assert len(repo.head.commit.parents) == 2


async def test_conflict_is_aborted_and_reported(repo: git.Repo):
    diverge(repo, conflicting=True)
    head = repo.head.commit.hexsha

    assert await merge(repo, "feature", fast_forward_only=False) == tool_error(
        "git_merge",
        "Merge of 'feature' into 'main' stopped on conflicts in: test.txt. "
        "The merge was aborted and the repository is unchanged. "
        "Resolve the conflicts by hand.",
    )
    assert_untouched(repo, head)
    assert (root_of(repo) / "test.txt").read_text() == "main\n"


async def test_conflict_in_non_ascii_file_names_it_as_written(repo: git.Repo):
    name = "日本語.txt"
    commit_file(repo, name, "base\n")
    repo.git.checkout("-b", "feature")
    commit_file(repo, name, "feature\n")
    repo.git.checkout("main")
    commit_file(repo, name, "main\n")
    head = repo.head.commit.hexsha

    assert await merge(repo, "feature", fast_forward_only=False) == tool_error(
        "git_merge",
        f"Merge of 'feature' into 'main' stopped on conflicts in: {name}. "
        "The merge was aborted and the repository is unchanged. "
        "Resolve the conflicts by hand.",
    )
    assert_untouched(repo, head)


async def test_merge_commit_message_names_the_source(repo: git.Repo):
    diverge(repo, conflicting=False)

    await merge(repo, "feature", fast_forward_only=False)

    assert repo.head.commit.message.strip() == "Merge 'feature' into 'main'"


async def test_fetch_head_merges_only_the_commit_it_resolves_to(repo: git.Repo):
    # FETCH_HEAD can list several heads, and `git merge FETCH_HEAD` would
    # merge them all as an octopus. The tool merges only the one it resolved.
    repo.git.checkout("-b", "first")
    first = commit_file(repo, "first.txt", "first\n")
    repo.git.checkout("-b", "second", "main")
    second = commit_file(repo, "second.txt", "second\n")
    repo.git.checkout("main")
    (Path(repo.git_dir) / "FETCH_HEAD").write_text(
        f"{first.hexsha}\t\tbranch 'first' of origin\n"
        f"{second.hexsha}\t\tbranch 'second' of origin\n"
    )

    result = await merge(repo, "FETCH_HEAD", fast_forward_only=False)

    assert result == text_result(
        f"Fast-forwarded 'main' to 'FETCH_HEAD' ({first.hexsha[:7]})"
    )
    assert repo.head.commit == first
    assert not (root_of(repo) / "second.txt").exists()


def test_failed_merge_commit_is_aborted(repo: git.Repo):
    # A merge with no conflicts can still fail to commit (a ref lock held by
    # another process, say), which leaves MERGE_HEAD behind. No hook can make
    # it fail here, since the server runs none, so the merge is stopped before
    # its commit with --no-commit and the failure is handed to _merge_failure.
    diverge(repo, conflicting=False)
    head = repo.head.commit.hexsha
    repo.git.merge("--no-ff", "--no-commit", "feature")
    assert (Path(repo.git_dir) / "MERGE_HEAD").exists()
    error = git.GitCommandError(["git", "merge"], 128, "fatal: merge refused")

    message = _merge_failure(repo, error, "Merge of 'feature' into 'main'")

    assert message == (
        "Merge of 'feature' into 'main' failed. The merge was aborted and the "
        "repository is unchanged. Git reported:\nfatal: merge refused"
    )
    assert_untouched(repo, head)


async def test_git_refusal_before_merging_is_reported(repo: git.Repo):
    # An untracked file the merge would overwrite: git refuses before it
    # changes anything, so there is no merge state to abort.
    repo.git.checkout("-b", "feature")
    commit_file(repo, "new.txt", "feature\n")
    repo.git.checkout("main")
    head = repo.head.commit.hexsha
    (root_of(repo) / "new.txt").write_text("untracked\n")

    result = await merge(repo, "feature")

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert text.startswith(
        "Error executing tool git_merge: Merge of 'feature' into 'main' failed. "
        "The merge was aborted and the repository is unchanged. Git reported:\n"
    )
    assert "untracked working tree files would be overwritten" in text
    assert repo.head.commit.hexsha == head
    assert (root_of(repo) / "new.txt").read_text() == "untracked\n"


async def test_ignored_file_the_source_tracks_is_not_overwritten(repo: git.Repo):
    # is_dirty() does not see an ignored file, and git overwrites one by
    # default; the tool passes --no-overwrite-ignore so git refuses instead.
    commit_file(repo, ".gitignore", ".env\n")
    repo.git.checkout("-b", "feature")
    (root_of(repo) / ".env").write_text("tracked\n")
    repo.git.add("-f", ".env")
    repo.index.commit("track .env")
    repo.git.checkout("main")
    head = repo.head.commit.hexsha
    (root_of(repo) / ".env").write_text("SECRET=local\n")

    result = await merge(repo, "feature")

    assert result["isError"] is True
    assert "would be overwritten by merge" in result["content"][0]["text"]
    assert repo.head.commit.hexsha == head
    assert (root_of(repo) / ".env").read_text() == "SECRET=local\n"


def ignored_local(repo: git.Repo, ignore: str, tracked: dict[str, str]) -> str:
    """Ignore `ignore` on main, track `tracked` on a diverged `feature`.

    Leaves `main` checked out with one commit of its own, so merging
    `feature` makes a merge commit. Returns main's head sha.
    """
    commit_file(repo, ".gitignore", ignore)
    repo.git.checkout("-b", "feature")
    for name, content in tracked.items():
        path = root_of(repo) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, newline="\n")
        repo.git.add("-f", name)
    repo.index.commit("track ignored paths")
    repo.git.checkout("main")
    return commit_file(repo, "main.txt", "main\n").hexsha


async def test_merge_commit_refuses_to_overwrite_an_ignored_file(repo: git.Repo):
    # Git does not honor --no-overwrite-ignore when it makes a merge commit,
    # so the tool checks the incoming paths itself before git runs.
    head = ignored_local(repo, ".env\n", {".env": "tracked\n"})
    (root_of(repo) / ".env").write_text("SECRET=local\n")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result == tool_error(
        "git_merge",
        "Merge of 'feature' into 'main' refused: it would overwrite ignored "
        "local files: .env. Nothing was changed. Move or remove them first.",
    )
    assert repo.head.commit.hexsha == head
    assert not (Path(repo.git_dir) / "MERGE_HEAD").exists()
    assert (root_of(repo) / ".env").read_text() == "SECRET=local\n"


async def test_merge_commit_refuses_ignored_files_in_a_directory_it_replaces(
    repo: git.Repo,
):
    # The source tracks a file where an ignored directory is, and a file
    # under an ignored file: both would destroy the ignored content.
    head = ignored_local(
        repo, "cache\nlocal.cfg\n", {"cache": "file\n", "local.cfg/x": "x\n"}
    )
    (root_of(repo) / "cache").mkdir()
    (root_of(repo) / "cache" / "data").write_text("keep\n")
    (root_of(repo) / "local.cfg").write_text("keep\n")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result == tool_error(
        "git_merge",
        "Merge of 'feature' into 'main' refused: it would overwrite ignored "
        "local files: cache/data, local.cfg. Nothing was changed. Move or "
        "remove them first.",
    )
    assert repo.head.commit.hexsha == head
    assert (root_of(repo) / "cache" / "data").read_text() == "keep\n"
    assert (root_of(repo) / "local.cfg").read_text() == "keep\n"


async def test_merge_commit_into_an_ignored_directory_is_allowed(repo: git.Repo):
    # A new file inside an ignored directory replaces nothing that is there.
    ignored_local(repo, "build/\n", {"build/tracked.txt": "tracked\n"})
    (root_of(repo) / "build").mkdir()
    (root_of(repo) / "build" / "local.txt").write_text("keep\n")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result == text_result(
        f"Merged 'feature' into 'main' with merge commit {repo.head.commit.hexsha[:7]}"
    )
    assert (root_of(repo) / "build" / "local.txt").read_text() == "keep\n"
    assert (root_of(repo) / "build" / "tracked.txt").read_text() == "tracked\n"


def refused(*paths: str) -> dict[str, Any]:
    return tool_error(
        "git_merge",
        "Merge of 'feature' into 'main' refused: it would overwrite ignored "
        f"local files: {', '.join(paths)}. Nothing was changed. Move or remove "
        "them first.",
    )


@pytest.mark.parametrize("renames", [None, "true"])
async def test_merge_commit_does_not_follow_a_directory_rename_onto_an_ignored_file(
    repo: git.Repo, renames: str | None
):
    # HEAD renamed d/ to e/ since the fork, and the source adds d/new. With
    # directory-rename detection git would write e/new, a path in neither
    # tree; the tool turns it off, so the file lands at d/new.
    commit_file(repo, ".gitignore", "new\n")
    (root_of(repo) / "d").mkdir()
    commit_file(repo, "d/kept.txt", "kept\n")
    repo.git.checkout("-b", "feature")
    commit_file(repo, "d/new", "feature\n")
    repo.git.checkout("main")
    repo.git.mv("d", "e")
    repo.index.commit("rename d to e")
    if renames is not None:
        with repo.config_writer() as config:
            config.set_value("merge", "directoryRenames", renames)
    (root_of(repo) / "e" / "new").write_text("LOCAL\n")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result == text_result(
        f"Merged 'feature' into 'main' with merge commit {repo.head.commit.hexsha[:7]}"
    )
    assert (root_of(repo) / "e" / "new").read_text() == "LOCAL\n"
    assert (root_of(repo) / "d" / "new").read_text() == "feature\n"


async def test_merge_commit_refuses_an_ignored_file_at_a_file_directory_side_name(
    repo: git.Repo,
):
    # HEAD tracks a file p where the source tracks a directory p/: git moves
    # HEAD's file to p~HEAD, which would replace an ignored file of that name.
    commit_file(repo, ".gitignore", "*~*\n")
    repo.git.checkout("-b", "feature")
    (root_of(repo) / "p").mkdir()
    commit_file(repo, "p/x", "feature\n")
    repo.git.checkout("main")
    head = commit_file(repo, "p", "main\n").hexsha
    (root_of(repo) / "p~HEAD").write_text("LOCAL\n")

    assert await merge(repo, "feature", fast_forward_only=False) == refused("p~HEAD")
    assert repo.head.commit.hexsha == head
    assert (root_of(repo) / "p~HEAD").read_text() == "LOCAL\n"


async def test_merge_commit_refuses_an_ignored_file_at_the_source_side_name(
    repo: git.Repo,
):
    # The other way round: the source's file q moves to q~<source sha>.
    commit_file(repo, ".gitignore", "*~*\n")
    repo.git.checkout("-b", "feature")
    sha = commit_file(repo, "q", "feature\n").hexsha
    repo.git.checkout("main")
    (root_of(repo) / "q").mkdir()
    head = commit_file(repo, "q/y", "main\n").hexsha
    (root_of(repo) / f"q~{sha}").write_text("LOCAL\n")

    assert await merge(repo, "feature", fast_forward_only=False) == refused(f"q~{sha}")
    assert repo.head.commit.hexsha == head
    assert (root_of(repo) / f"q~{sha}").read_text() == "LOCAL\n"


def spelling_insensitive(directory: Path, stored: str, other: str) -> bool:
    """Whether the filesystem under `directory` finds `stored` as `other`."""
    probe = directory / stored
    probe.write_text("")
    try:
        return (directory / other).exists() and other not in os.listdir(directory)
    finally:
        probe.unlink()


NFC = unicodedata.normalize("NFC", "caf\u00e9.env")
NFD = unicodedata.normalize("NFD", NFC)


@pytest.mark.parametrize(
    ("local", "tracked"), [(".env", ".ENV"), (NFC, NFD)], ids=["case", "unicode"]
)
async def test_merge_commit_refuses_an_ignored_file_spelled_differently(
    repo: git.Repo, local: str, tracked: str
):
    # On a case- or normalization-insensitive filesystem the source's spelling
    # names the same file; the check matches it by identity, not by name.
    if not spelling_insensitive(root_of(repo), local, tracked):
        pytest.skip("the filesystem tells these spellings apart")
    commit_file(repo, ".gitignore", "*.env\n.env\n")
    repo.git.checkout("-b", "feature")
    (root_of(repo) / tracked).write_text("feature\n")
    repo.git.add("-f", "--", tracked)
    repo.index.commit("track")
    (root_of(repo) / tracked).unlink()
    repo.git.checkout("main")
    head = commit_file(repo, "main.txt", "main\n").hexsha
    (root_of(repo) / local).write_text("LOCAL\n")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result["isError"] is True
    assert (
        "refused: it would overwrite ignored local files"
        in (result["content"][0]["text"])
    )
    assert repo.head.commit.hexsha == head
    assert (root_of(repo) / local).read_text() == "LOCAL\n"


def git_input(repo: git.Repo, text: str, *args: str) -> str:
    """Run `git <args>` in `repo` with `text` on its standard input."""
    # Bytes, not text: a text-mode pipe on Windows would write each "\n" as
    # "\r\n", which git would take as part of a name.
    return (
        subprocess.run(
            ["git", *args],
            cwd=root_of(repo),
            input=text.encode(),
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )


def forged_source(repo: git.Repo, entries: str, *, diverged: bool = True) -> str:
    """Branch `feature` at a commit whose tree is `entries` (mktree input).

    No git command writes a tree like this, but `git mktree` stores whatever
    it is given, and a fetched commit can carry one. The tree keeps HEAD's
    `test.txt`. With `diverged`, `main` gets a commit of its own, so merging
    `feature` needs a merge commit; otherwise it fast-forwards. Returns HEAD's
    sha.
    """
    test_blob = repo.git.rev_parse("HEAD:test.txt")
    tree = git_input(repo, f"100644 blob {test_blob}\ttest.txt\n{entries}", "mktree")
    forged = repo.git.commit_tree(tree, "-p", "HEAD", "-m", "forged")
    repo.git.branch("feature", forged)
    if not diverged:
        return repo.head.commit.hexsha
    return commit_file(repo, "main.txt", "main\n").hexsha


def invalid_path(path: str) -> dict[str, Any]:
    return tool_error(
        "git_merge",
        "Merge of 'feature' into 'main' refused: the source tracks an invalid "
        f"path {path!r}. Nothing was changed.",
    )


async def test_merge_commit_refuses_a_source_path_with_a_dot_dot_component(
    repo: git.Repo,
):
    # The check for ignored files refuses such a path before it touches the
    # filesystem, instead of crashing while looking up its on-disk spelling.
    blob = git_input(repo, "forged\n", "hash-object", "-w", "--stdin")
    head = forged_source(repo, f"100644 blob {blob}\t..\n")

    assert await merge(repo, "feature", fast_forward_only=False) == invalid_path("..")
    assert_untouched(repo, head)


@pytest.mark.parametrize(
    ("diverged", "fast_forward_only"),
    [(True, False), (False, False), (False, True)],
    ids=["merge-commit", "fast-forward", "fast-forward-only"],
)
@pytest.mark.parametrize("present", [True, False], ids=["present", "absent"])
async def test_merge_answers_the_same_whatever_exists_outside(
    repo: git.Repo, present: bool, diverged: bool, fast_forward_only: bool
):
    # A `..` directory in the source names a path outside the working tree.
    # The reply must be the same whether or not anything is there, whether
    # the tool's own check or git's would look first.
    outside = root_of(repo).parent / "outside-name"
    if present:
        outside.write_text("outside\n")
    blob = git_input(repo, "forged\n", "hash-object", "-w", "--stdin")
    inner = git_input(repo, f"100644 blob {blob}\toutside-name\n", "mktree")
    head = forged_source(repo, f"040000 tree {inner}\t..\n", diverged=diverged)

    result = await merge(repo, "feature", fast_forward_only=fast_forward_only)

    assert result == invalid_path("../outside-name")
    assert_untouched(repo, head)
    assert outside.exists() is present


def test_on_disk_spelling_refuses_a_name_no_listing_holds(tmp_path: Path):
    # `..` exists but is no entry of the directory: a clear error, not the
    # bare StopIteration of an exhausted search.
    with pytest.raises(ValueError, match=r"Invalid path '\.\./x'"):
        _on_disk_spelling(tmp_path, "../x")


@pytest.mark.parametrize("options", ["--no-commit", "--squash"])
async def test_configured_merge_options_still_complete_the_merge(
    repo: git.Repo, options: str
):
    # branch.<name>.mergeOptions could make git stop short of a commit (or
    # squash); the tool overrides them, so a reported merge commit is real.
    diverge(repo, conflicting=False)
    with repo.config_writer() as config:
        config.set_value('branch "main"', "mergeOptions", options)
    main_tip = repo.head.commit
    feature_tip = repo.commit("feature")

    result = await merge(repo, "feature", fast_forward_only=False)

    merged = repo.head.commit
    assert result == text_result(
        f"Merged 'feature' into 'main' with merge commit {merged.hexsha[:7]}"
    )
    assert merged.parents == (main_tip, feature_tip)
    assert not (Path(repo.git_dir) / "MERGE_HEAD").exists()
    assert not repo.is_dirty(untracked_files=True)


async def test_dirty_working_tree_is_refused(repo: git.Repo):
    repo.git.checkout("-b", "feature")
    commit_file(repo, "feature.txt", "feature\n")
    repo.git.checkout("main")
    head = repo.head.commit.hexsha
    (root_of(repo) / "test.txt").write_text("edited\n")

    assert await merge(repo, "feature") == tool_error(
        "git_merge",
        "Cannot merge into 'main': the working tree has uncommitted changes. "
        "Commit or discard them first, so a failed merge can be undone cleanly.",
    )
    assert repo.head.commit.hexsha == head
    assert (root_of(repo) / "test.txt").read_text() == "edited\n"


async def test_merge_in_progress_is_refused(repo: git.Repo):
    diverge(repo, conflicting=False)
    repo.git.merge("--no-commit", "--no-ff", "feature")

    assert await merge(repo, "feature") == tool_error(
        "git_merge",
        "A merge is already in progress; conclude it with git_commit first",
    )
    assert (Path(repo.git_dir) / "MERGE_HEAD").exists()


async def test_detached_head_is_refused(repo: git.Repo):
    repo.git.checkout("--detach")

    assert await merge(repo, "main") == tool_error(
        "git_merge",
        "HEAD is detached; check out the branch to merge into first (git_checkout)",
    )


async def test_unborn_branch_is_refused(repo: git.Repo):
    repo.git.checkout("--orphan", "empty")
    repo.git.rm("-rf", "--cached", ".")

    assert await merge(repo, "main") == tool_error(
        "git_merge", "Branch 'empty' has no commits yet; nothing to merge into"
    )


async def test_unknown_source_is_error(repo: git.Repo):
    assert await merge(repo, "nope") == tool_error(
        "git_merge", "Ref 'nope' did not resolve to an object"
    )


async def test_source_that_is_not_a_commit_is_error(repo: git.Repo):
    result = await merge(repo, "HEAD^{tree}")
    assert result["isError"] is True
    assert repo.head.commit.hexsha == repo.commit("main").hexsha


async def test_rejects_flag_injection(repo: git.Repo):
    assert await merge(repo, "--abort") == tool_error(
        "git_merge", "Invalid source branch: '--abort' - cannot start with '-'"
    )


async def test_repo_path_outside_repository_is_refused(repo: git.Repo, tmp_path: Path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    git.Repo.init(allowed).close()

    result = await merge(repo, "main", repository=allowed)

    assert result["isError"] is True
    assert "is outside the allowed repository" in result["content"][0]["text"]


def submodule_refused(tool: str, what: str, path: str, retry: str) -> dict[str, Any]:
    return tool_error(
        tool,
        f"{what} refused: it would replace the checked-out submodule {path!r} "
        "and delete the files in its directory. Nothing was changed. Save any "
        f"work in it, then deinitialize it (git submodule deinit {path}) and "
        f"{retry}.",
    )


def assert_submodule_kept(repo: git.Repo, head: str, path: str) -> None:
    assert repo.head.commit.hexsha == head
    sub = root_of(repo) / path
    assert (sub / "test.txt").read_text().endswith("LOCAL EDIT\n")
    assert (sub / "untracked.txt").read_text() == "LOCAL\n"
    assert (sub / "key.secret").read_text() == "LOCAL\n"


def submodule_replaced(
    tmp_path: Path, repo: git.Repo, path: str, replaced: str, *, diverged: bool
) -> str:
    """Check out a submodule at `path`, and branch `feature` to replace it.

    `feature` removes the submodule and commits a file at `replaced`: `path`
    itself, or a directory above it. The submodule then holds local work: an
    edited tracked file, an untracked file and an ignored one. With
    `diverged`, `main` gets a commit of its own. Returns HEAD's sha.
    """
    source = make_repo(tmp_path / "source")
    commit_file(source, ".gitignore", "*.secret\n")
    source.close()
    repo.git(c="protocol.file.allow=always").submodule(
        "add", str(tmp_path / "source"), path
    )
    repo.git.commit("-m", "add submodule")
    repo.git.checkout("-b", "feature")
    repo.git.rm("-q", path)
    target = root_of(repo) / replaced
    if target.is_dir():
        target.rmdir()
    commit_file(repo, replaced, "a file now\n")
    repo.git.checkout("main")
    repo.git(c="protocol.file.allow=always").submodule("update", "--init", "-q")
    if diverged:
        commit_file(repo, "main.txt", "main\n")
    sub = root_of(repo) / path
    with (sub / "test.txt").open("a") as edited:
        edited.write("LOCAL EDIT\n")
    (sub / "untracked.txt").write_text("LOCAL\n")
    (sub / "key.secret").write_text("LOCAL\n")
    return repo.head.commit.hexsha


@pytest.mark.parametrize(
    ("path", "replaced"),
    [("sub", "sub"), ("a/sub", "a")],
    ids=["at-the-path", "above-it"],
)
@pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "commit"])
async def test_merge_refuses_to_replace_a_checked_out_submodule(
    tmp_path: Path, repo: git.Repo, path: str, replaced: str, diverged: bool
):
    # Git deletes the submodule's directory, local work and all, to write the
    # file, and the clean-tree check does not look inside a submodule.
    head = submodule_replaced(tmp_path, repo, path, replaced, diverged=diverged)

    result = await merge(repo, "feature", fast_forward_only=not diverged)

    assert result == submodule_refused(
        "git_merge", "Merge of 'feature' into 'main'", path, "merge again"
    )
    assert_submodule_kept(repo, head, path)


@pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "commit"])
async def test_merge_replaces_a_submodule_that_is_not_checked_out(
    tmp_path: Path, repo: git.Repo, diverged: bool
):
    # Its directory is empty, so the merge deletes nothing.
    submodule_replaced(tmp_path, repo, "sub", "sub", diverged=diverged)
    repo.git.submodule("deinit", "-q", "-f", "sub")

    result = await merge(repo, "feature", fast_forward_only=not diverged)

    assert result["isError"] is False, result
    assert (root_of(repo) / "sub").read_text() == "a file now\n"


async def test_merge_removing_a_checked_out_submodule_keeps_its_files(
    tmp_path: Path, repo: git.Repo
):
    # Removed and not replaced, the submodule's directory is left in place.
    submodule_replaced(tmp_path, repo, "sub", "other.txt", diverged=False)

    result = await merge(repo, "feature")

    assert result["isError"] is False, result
    assert (root_of(repo) / "sub" / "untracked.txt").read_text() == "LOCAL\n"


@pytest.mark.parametrize(
    ("path", "replaced"),
    [("sub", "SUB"), ("a/sub", "A")],
    ids=["at-the-path", "above-it"],
)
@pytest.mark.parametrize("diverged", [False, True], ids=["fast-forward", "commit"])
async def test_merge_refuses_a_submodule_replaced_under_another_spelling(
    tmp_path: Path, repo: git.Repo, path: str, replaced: str, diverged: bool
):
    # On a case-insensitive filesystem `SUB` is the directory `sub`, and git
    # deletes it to write the file; the check compares what is on disk.
    if not spelling_insensitive(root_of(repo), "probe", "PROBE"):
        pytest.skip("the filesystem tells these spellings apart")
    head = submodule_replaced(tmp_path, repo, path, replaced, diverged=diverged)

    result = await merge(repo, "feature", fast_forward_only=not diverged)

    assert result == submodule_refused(
        "git_merge", "Merge of 'feature' into 'main'", path, "merge again"
    )
    assert_submodule_kept(repo, head, path)


async def test_merge_keeps_a_submodule_only_the_current_branch_added(
    tmp_path: Path, repo: git.Repo
):
    # `main` turned the file `sub` into a submodule and `feature` never
    # touched it: the merge keeps the submodule, so nothing is refused.
    commit_file(repo, "sub", "a file\n")
    repo.git.checkout("-b", "feature")
    commit_file(repo, "feature.txt", "feature\n")
    repo.git.checkout("main")
    repo.git.rm("-q", "sub")
    source = make_repo(tmp_path / "source")
    source.close()
    repo.git(c="protocol.file.allow=always").submodule(
        "add", str(tmp_path / "source"), "sub"
    )
    repo.git.commit("-m", "sub is a submodule now")
    (root_of(repo) / "sub" / "untracked.txt").write_text("LOCAL\n")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result["isError"] is False, result
    assert (root_of(repo) / "sub" / "untracked.txt").read_text() == "LOCAL\n"


async def test_checkout_refuses_to_replace_a_checked_out_submodule(
    tmp_path: Path, repo: git.Repo
):
    # Checking out a branch that has a file where the submodule is deletes
    # its directory just as a merge would.
    head = submodule_replaced(tmp_path, repo, "sub", "sub", diverged=True)

    async with connect(None) as session:
        result = wire(
            await session.call_tool(
                "git_checkout",
                {"repo_path": str(root_of(repo)), "branch_name": "feature"},
            )
        )

    assert result == submodule_refused(
        "git_checkout", "Checkout of 'feature'", "sub", "check it out again"
    )
    assert repo.active_branch.name == "main"
    assert_submodule_kept(repo, head, "sub")


async def test_merge_of_unrelated_histories_is_refused_by_git(repo: git.Repo):
    # No merge base, so the submodule check has nothing to compare; git's own
    # refusal comes back, with the repository unchanged.
    head = repo.head.commit.hexsha
    repo.git.checkout("--orphan", "feature")
    commit_file(repo, "feature.txt", "feature\n")
    repo.git.checkout("main")

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert "refusing to merge unrelated histories" in text
    assert "The merge was aborted and the repository is unchanged." in text
    assert_untouched(repo, head)


async def test_merge_is_refused_when_the_merge_base_cannot_be_read(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    # A failure other than "no common ancestor" (exit 128: an unreadable
    # object, a failed fetch) leaves the submodule check undone, so the merge
    # is refused rather than run unchecked.
    diverge(repo, conflicting=False)
    head = repo.head.commit.hexsha
    call_process = git.Git._call_process

    def failing_merge_base(self: git.Git, method: str, *args: Any, **kwargs: Any):
        # Only the bases listing: `is_ancestor` runs merge-base too.
        if method == "merge_base" and "--all" in args:
            return (128, "", "fatal: could not read commit\n")
        return call_process(self, method, *args, **kwargs)

    monkeypatch.setattr(git.Git, "_call_process", failing_merge_base)

    result = await merge(repo, "feature", fast_forward_only=False)

    assert result == tool_error(
        "git_merge",
        "Merge of 'feature' into 'main' refused: could not determine the merge "
        "base to check it against. Nothing was changed. Git reported:\n"
        "fatal: could not read commit",
    )
    assert_untouched(repo, head)


# A path a source's tree names that git never writes itself, which git_merge
# refuses before git or any check looks on disk (`_unsafe_source_path`).
@pytest.mark.parametrize(
    ("entry", "posix", "windows"),
    [
        (b"src/main.py", False, False),
        (b"a.git/b..c/.gitignore", False, False),
        (b"..", True, True),
        (b"../x", True, True),
        (b"/x", True, True),
        (b"x/", True, True),
        (b".Git/config", True, True),
        (b"..\\x", False, True),
        (b"sub\\.git\\config", False, True),
        (b"C:x", False, True),
        (b"a/.../b", False, True),
        (b"a/.. /b", False, True),
        (b"a/.git./b", False, True),
    ],
)
def test_unsafe_index_entry(entry: bytes, posix: bool, windows: bool):
    assert _unsafe_index_entry(entry, windows=False) is posix
    assert _unsafe_index_entry(entry, windows=True) is windows


def test_a_gitlink_at_a_path_git_never_writes_is_not_looked_up(repo: git.Repo):
    # A tree can record a gitlink at `..`, which git never checks out. The
    # submodule guard skips it rather than look at the directory above the
    # working tree, which is not empty.
    commit = repo.head.commit.hexsha
    tree = subprocess.run(
        ["git", "mktree"],
        cwd=repo.working_dir,
        input=f"160000 commit {commit}\t..\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    head = repo.git.commit_tree(tree, "-m", "gitlink at ..")
    assert _submodules_replaced(repo, head, [head], commit) == []
