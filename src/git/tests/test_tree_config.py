"""Configuration a git command writes is refused or re-checked (#5843's cut).

`harden_repo` refuses, when a call opens the repository, a repository whose
own configuration includes a file inside its working tree or Git directory
(`_refuse_includes_git_writes`), or whose configuration file is a link or a
tracked path (`_refuse_config_git_writes`), and `_rewrite_tree` re-checks
after every command that writes the working tree. These checks kept the
program overrides #5842 removed in force; #5843 removes them in turn, and
this file with them. The tests from test_child_config.py, which covered the
include check, the configuration-file check and git_commit's reapplied
autostash, moved here when #5842 retired it.

The end-to-end tests configure a filter that records its run in a marker
file (`Payload`), drive the real server through a client, and assert the
refusal. The payloads are POSIX shell scripts, so those tests skip on
Windows; the tests of the checks themselves run everywhere.
"""

import os
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import git
import pytest
from conftest import Payload, connect, make_repo, root_of, wire

from mcp_server_git import server
from mcp_server_git.server import (
    _apply_merge_autostash,
    _rewrite_tree,
    git_merge,
    harden_repo,
)

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="the payloads are POSIX shell scripts"
)

CONFLICT = (
    "Error executing tool git_merge: Merge of 'feature' into 'main' stopped on "
    "conflicts in: m.txt. The merge was aborted and the repository is "
    "unchanged. Resolve the conflicts by hand."
)


def filter_config(payload: Payload) -> str:
    command = payload.command("filter")
    return f'[filter "x"]\n\tsmudge = {command}\n\tclean = {command}\n'


def diverged(
    repo: git.Repo,
    feature_files: dict[str, str],
    base_files: dict[str, str] | None = None,
) -> None:
    """`feature` writes `feature_files` and conflicts with `main` in m.txt.

    Both branches start from a commit of `base_files`. Every file is under
    `* filter=x`, which is harmless while `x` is undefined.
    """
    root = root_of(repo)
    base_files = base_files or {}
    (root / ".gitattributes").write_text("* filter=x\n")
    (root / "m.txt").write_text("base\n")
    for name, text in base_files.items():
        (root / name).write_text(text)
    repo.index.add([".gitattributes", "m.txt", *base_files])
    repo.index.commit("base")
    repo.git.checkout("-b", "feature")
    (root / "m.txt").write_text("theirs\n")
    for name, text in feature_files.items():
        (root / name).write_text(text)
    repo.index.add(["m.txt", *feature_files])
    repo.index.commit("theirs")
    repo.git.checkout("main")
    (root / "m.txt").write_text("ours\n")
    repo.index.add(["m.txt"])
    repo.index.commit("ours")


def include_evil_cfg(repo: git.Repo) -> None:
    """Add `[include] path = ../evil.cfg` to the repository's own config."""
    with open(Path(repo.git_dir) / "config", "a") as config:
        config.write("[include]\n\tpath = ../evil.cfg\n")


async def merge(repo: git.Repo, repository: Path | None) -> dict[str, object]:
    async with connect(repository) as session:
        result = await session.call_tool(
            "git_merge",
            {
                "repo_path": str(root_of(repo)),
                "source_branch": "feature",
                "fast_forward_only": False,
            },
        )
    return wire(result)


@posix_only
@pytest.mark.parametrize("confined", [False, True])
@pytest.mark.anyio
async def test_include_a_conflicting_merge_would_create_is_refused(
    tmp_path: Path, confined: bool
) -> None:
    # The include names a file that only the merged branch adds, untracked
    # on `main`, so the call opens the repository. The merge then tracks it,
    # and the check after the merge refuses the repository before any other
    # git command (the `git merge --abort` included) runs.
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    diverged(repo, {"evil.cfg": filter_config(payload)})
    include_evil_cfg(repo)

    result = await merge(repo, root_of(repo) if confined else None)

    assert payload.runs() == []
    assert result["isError"] is True
    assert "The repository's configuration includes" in str(result["content"])
    # The merge ran and stopped where git left it: nothing ran after it.
    assert (Path(repo.git_dir) / "MERGE_HEAD").exists()
    repo.close()


@posix_only
@pytest.mark.anyio
async def test_config_linked_into_the_tree_is_refused(
    tmp_path: Path,
) -> None:
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    root = root_of(repo)
    config = Path(repo.git_dir) / "config"
    # The repository's configuration is a tracked file; the merged branch
    # adds a filter to it.
    original = config.read_text()
    diverged(
        repo,
        {"repo.cfg": original + filter_config(payload)},
        {"repo.cfg": original},
    )
    config.unlink()
    os.symlink(root / "repo.cfg", config)

    result = await merge(repo, None)

    # Refused when the repository is opened (`_refuse_config_git_writes`).
    assert payload.runs() == []
    assert result["isError"] is True
    assert "keeps its configuration in a file that is a link" in str(result["content"])
    repo.close()


def test_a_failed_re_read_stops_the_call(repo: git.Repo) -> None:
    failure = git.GitCommandError(["git", "config"], 128)
    with (
        mock.patch.object(server, "harden_repo", side_effect=failure),
        pytest.raises(git.GitError) as raised,
    ):
        _rewrite_tree(repo, "status")
    # Not a GitCommandError, which git_merge's cleanup would catch and then
    # run more git commands under incomplete overrides.
    assert not isinstance(raised.value, git.GitCommandError)
    assert "could not be read again after git status" in str(raised.value)


def test_a_failed_re_read_after_a_conflicting_merge_runs_no_cleanup(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    diverged(repo, {})
    failure = git.GitCommandError(["git", "config"], 128)
    with (
        mock.patch.object(server, "harden_repo", side_effect=failure),
        pytest.raises(git.GitError) as raised,
    ):
        git_merge(repo, "feature", fast_forward_only=False)
    # Not git_merge's cleanup (`_merge_failure`, a ValueError), which would
    # run more git commands under incomplete overrides.
    assert not isinstance(raised.value, (git.GitCommandError, ValueError))
    # The failed re-read, raised while the merge's own failure propagated.
    assert raised.value.__cause__ is failure
    merge_failure = failure.__context__
    assert isinstance(merge_failure, git.GitCommandError)
    assert "merge" in merge_failure.command
    assert "a merge may still be in progress" in str(raised.value)
    # `git merge --abort` never ran.
    assert (Path(repo.git_dir) / "MERGE_HEAD").exists()
    repo.close()


needs_symlinks = pytest.mark.skipif(
    sys.platform == "win32", reason="creating a symbolic link needs a privilege"
)

REFUSED = "The repository's configuration includes"
LINKED = "keeps its configuration in a file that is a link"


def write(repo: git.Repo, name: str, text: str) -> None:
    (root_of(repo) / name).write_text(text, newline="\n")


async def call(
    repo: git.Repo, tool: str, arguments: dict[str, object], confined: bool
) -> dict[str, object]:
    async with connect(root_of(repo) if confined else None) as session:
        result = await session.call_tool(
            tool, {"repo_path": str(root_of(repo)), **arguments}
        )
    return wire(result)


def commit_tracked(repo: git.Repo, name: str, text: str = "[user]\n") -> None:
    """Commit `name`, so the index tracks it."""
    write(repo, name, text)
    repo.git.add(name)
    repo.git.commit("-m", f"track {name}")


def link_config_to(repo: git.Repo, name: str) -> None:
    """Make `.git/config` a link to the tracked file `name`."""
    config = Path(repo.git_dir) / "config"
    config.unlink()
    os.symlink(root_of(repo) / name, config)


# --------------------------------------------------------------------------
# A pending autostash that git_commit reapplies
# --------------------------------------------------------------------------


def mid_merge_with_autostash(
    repo: git.Repo, stashed_name: str, stashed_text: str
) -> None:
    """A merge of `side` in progress, its autostash holding `stashed_name`.

    The autostash also holds an edit to a.txt, which `* filter=x` covers, so
    the `git status` that `git stash apply` would run reads a.txt through
    the filter.
    """
    write(repo, ".gitattributes", "*.txt filter=x\n")
    write(repo, "a.txt", "a1\na2\n")
    repo.git.add(".gitattributes", "a.txt")
    repo.git.commit("-m", "base")
    repo.git.checkout("-b", "side")
    write(repo, "s.dat", "side\n")
    repo.git.add("s.dat")
    repo.git.commit("-m", "side")
    repo.git.checkout("main")
    write(repo, "a.txt", "a1 edited\na2\n")
    write(repo, stashed_name, stashed_text)
    repo.git.add("a.txt", stashed_name)
    repo.git.merge("--autostash", "--no-ff", "--no-commit", "side")
    assert (Path(repo.git_dir) / "MERGE_AUTOSTASH").exists()


@posix_only
@pytest.mark.parametrize("confined", [False, True])
async def test_autostash_include_is_refused(tmp_path: Path, confined: bool):
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    mid_merge_with_autostash(repo, "late.cfg", filter_config(payload))
    repo.git.config("include.path", "../late.cfg")

    result = await call(repo, "git_commit", {"message": "merge"}, confined)

    assert result["isError"] is True, result
    assert REFUSED in str(result["content"])
    assert payload.runs() == []
    repo.close()


@posix_only
@needs_symlinks
async def test_autostash_reapplied_into_linked_config_is_refused(tmp_path: Path):
    # `.git/config` is the tracked repo.cfg, and the autostash holds a
    # repo.cfg that defines the filter: applying it rewrites the config.
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    config = (Path(repo.git_dir) / "config").read_text()
    write(repo, "repo.cfg", config)
    repo.git.add("repo.cfg")
    repo.git.commit("-m", "config")
    link_config_to(repo, "repo.cfg")
    mid_merge_with_autostash(repo, "repo.cfg", config + filter_config(payload))
    payload.canary.unlink(missing_ok=True)  # the setup's own git ran it

    result = await call(repo, "git_commit", {"message": "merge"}, False)

    assert result["isError"] is True, result
    assert LINKED in str(result["content"])
    assert payload.runs() == []
    assert (Path(repo.git_dir) / "MERGE_AUTOSTASH").exists()
    repo.close()


def stash_with_untracked(
    repo: git.Repo, tracked: dict[str, str], untracked: dict[str, str]
) -> str:
    """A stash commit with a third, untracked-files parent, left unlisted."""
    for name, text in tracked.items():
        write(repo, name, text)
    repo.git.add(*tracked)
    for name, text in untracked.items():
        write(repo, name, text)
    repo.git.stash("push", "-u", "-m", "untracked")
    oid = repo.git.rev_parse("stash@{0}")
    repo.git.stash("drop", "-q")
    return oid


@posix_only
async def test_autostash_with_untracked_files_is_kept_not_applied(tmp_path: Path):
    # Restoring untracked files starts `read-tree` and `checkout-index`,
    # further git processes that would read the configuration afresh.
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    write(repo, ".gitattributes", "*.txt filter=x\n")
    repo.git.add(".gitattributes")
    repo.git.commit("-m", "attributes")
    repo.git.checkout("-b", "side")
    write(repo, "s.dat", "side\n")
    repo.git.add("s.dat")
    repo.git.commit("-m", "side")
    repo.git.checkout("main")
    oid = stash_with_untracked(repo, {"tracked.dat": "staged\n"}, {"u.txt": "new\n"})
    repo.git.merge("--no-ff", "--no-commit", "side")
    (Path(repo.git_dir) / "MERGE_AUTOSTASH").write_text(oid + "\n")
    payload.canary.unlink(missing_ok=True)

    result = await call(repo, "git_commit", {"message": "merge"}, False)

    assert result["isError"] is False, result
    assert "holds untracked files and was not applied" in str(result["content"])
    assert payload.runs() == []
    assert not (root_of(repo) / "u.txt").exists()
    assert repo.git.rev_parse("stash@{0}") == oid
    assert not (Path(repo.git_dir) / "MERGE_AUTOSTASH").exists()
    repo.close()


@posix_only
@pytest.mark.parametrize("record", ["0", "stash@{0}", "nonsense", "annotated tag"])
async def test_an_autostash_record_that_is_not_a_commit_id_is_not_applied(
    tmp_path: Path, record: str
):
    # git reads `git stash apply 0` as `stash@{0}`; a tag named `0` on an
    # ordinary commit must not let a stash with untracked files through.
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    write(repo, ".gitattributes", "*.txt filter=x\n")
    repo.git.add(".gitattributes")
    repo.git.commit("-m", "attributes")
    repo.git.tag("0")
    repo.git.checkout("-b", "side")
    write(repo, "s.dat", "side\n")
    repo.git.add("s.dat")
    repo.git.commit("-m", "side")
    repo.git.checkout("main")
    write(repo, "u.txt", "new\n")
    repo.git.stash("push", "-u", "-m", "untracked")
    if record == "annotated tag":
        # A full object id, but of a tag: it peels to a different commit.
        repo.git.tag("-a", "-m", "stash", "peeled", "stash@{0}")
        record = repo.git.rev_parse("refs/tags/peeled")
    repo.git.merge("--no-ff", "--no-commit", "side")
    autostash = Path(repo.git_dir) / "MERGE_AUTOSTASH"
    autostash.write_text(record + "\n")

    result = await call(repo, "git_commit", {"message": "merge"}, False)

    assert result["isError"] is False, result
    assert "not a commit id; it was not applied, and is left in" in str(
        result["content"]
    )
    assert not (root_of(repo) / "u.txt").exists()
    assert autostash.read_text() == record + "\n"  # left for the user
    assert payload.runs() == []
    repo.close()


# --------------------------------------------------------------------------
# A merge strategy that starts git processes (pull.twohead=resolve)
# --------------------------------------------------------------------------


def diverged_for_resolve(repo: git.Repo, side_files: dict[str, str]) -> None:
    """`side` and `main` change different lines of a.txt, which `read-tree`
    alone cannot merge, so `resolve` runs `git-merge-one-file` on it."""
    write(repo, ".gitattributes", "*.txt filter=x\n")
    write(repo, "a.txt", "l1\nl2\nl3\nl4\nl5\n")
    repo.git.add(".gitattributes", "a.txt")
    repo.git.commit("-m", "base")
    repo.git.checkout("-b", "side")
    write(repo, "a.txt", "L1\nl2\nl3\nl4\nl5\n")
    for name, text in side_files.items():
        write(repo, name, text)
    repo.git.add("a.txt", *side_files)
    repo.git.commit("-m", "side")
    repo.git.checkout("main")
    write(repo, "a.txt", "l1\nl2\nl3\nl4\nL5\n")
    repo.git.commit("-am", "main")


MERGE = {"source_branch": "side", "fast_forward_only": False}


@posix_only
@pytest.mark.parametrize("confined", [False, True])
async def test_resolve_merge_include_is_refused(tmp_path: Path, confined: bool):
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    diverged_for_resolve(repo, {"late.cfg": filter_config(payload)})
    repo.git.config("pull.twohead", "resolve")
    repo.git.config("include.path", "../late.cfg")

    result = await call(repo, "git_merge", MERGE, confined)

    assert result["isError"] is True, result
    assert REFUSED in str(result["content"])
    assert payload.runs() == []
    repo.close()


@posix_only
@needs_symlinks
async def test_merge_into_linked_config_is_refused(tmp_path: Path):
    # `.git/config` is the tracked repo.cfg, which asks for the resolve
    # strategy; the merged branch adds the filter to it.
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    config = (Path(repo.git_dir) / "config").read_text()
    config += "[pull]\n\ttwohead = resolve\n"
    write(repo, "repo.cfg", config)
    repo.git.add("repo.cfg")
    repo.git.commit("-m", "config")
    link_config_to(repo, "repo.cfg")
    diverged_for_resolve(repo, {"repo.cfg": config + filter_config(payload)})
    payload.canary.unlink(missing_ok=True)

    result = await call(repo, "git_merge", MERGE, False)

    assert result["isError"] is True, result
    assert LINKED in str(result["content"])
    assert payload.runs() == []
    repo.close()


# --------------------------------------------------------------------------
# The include check
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "../late.cfg",  # a tracked file, relative to .git
        "sub/late.cfg",  # the Git directory
        "MERGE_MSG",  # a file git itself writes there
        "{root}/deep/er.cfg",  # a tracked file, absolute
        "{outside}/to-tree.cfg",  # outside, a link to a file in the tree
        "../s/../../late.cfg",  # `..` after `s`, which a write could link
        "{upper}/late.cfg",  # a tracked file in other letter case
        # `..` from a directory inside the tree, which a write could replace
        # with a link, even though it lands outside as things stand.
        "{root}/d/../../elsewhere.cfg",
    ],
)
def test_includes_into_the_tree_or_git_directory_are_refused(
    tmp_path: Path, repo: git.Repo, path: str
):
    (tmp_path / "outside").mkdir()
    if "to-tree" in path:
        if sys.platform == "win32":
            pytest.skip("creating a symbolic link needs a privilege")
        os.symlink(
            root_of(repo) / "untracked.cfg", tmp_path / "outside" / "to-tree.cfg"
        )
    (root_of(repo) / "d").mkdir()
    (root_of(repo) / "deep").mkdir()
    for tracked in ("late.cfg", "deep/er.cfg"):
        commit_tracked(repo, tracked)
    upper = Path(str(root_of(repo)).upper())
    if "{upper}" in path and not (upper.exists() and upper.samefile(root_of(repo))):
        pytest.skip("the filesystem is case-sensitive")
    value = path.format(root=root_of(repo), outside=tmp_path / "outside", upper=upper)
    repo.git.config("includeIf.onbranch:other.path", value)
    with pytest.raises(git.GitError, match=REFUSED):
        harden_repo(repo)


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links")
def test_an_include_through_a_link_above_the_tree_is_kept(
    tmp_path: Path, repo: git.Repo
):
    # A link outside the working tree, to its root: git writes neither the
    # link nor the untracked file it reaches.
    os.symlink(root_of(repo), tmp_path / "spelled")
    write(repo, "untracked.cfg", "[user]\n")
    repo.git.config("include.path", str(tmp_path / "spelled" / "untracked.cfg"))
    harden_repo(repo)


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links")
async def test_a_repository_opened_through_a_link_above_it_is_served(
    tmp_path: Path,
):
    repo = make_repo(tmp_path / "real" / "repo")
    write(repo, "untracked.cfg", "[user]\n")
    repo.git.config("include.path", "../untracked.cfg")
    os.symlink(tmp_path / "real", tmp_path / "spelled")
    repo.close()
    linked = git.Repo(tmp_path / "spelled" / "repo")
    assert linked.working_tree_dir == str(tmp_path / "spelled" / "repo")
    harden_repo(linked)
    linked.close()


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links")
def test_a_git_directory_linked_as_dot_git_is_served(tmp_path: Path):
    kept = make_repo(tmp_path / "kept")
    kept.close()
    (tmp_path / "tree").mkdir()
    os.symlink(tmp_path / "kept" / ".git", tmp_path / "tree" / ".git")
    repo = git.Repo(tmp_path / "tree")
    harden_repo(repo)
    repo.close()


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links")
def test_a_dot_git_link_in_other_letter_case_is_followed(tmp_path: Path):
    # git refuses a `.git` component in any letter case, so the link is kept
    # however the path spells it.
    (tmp_path / "kept").mkdir()
    (tmp_path / "kept" / "config").write_text("")
    tree = tmp_path / "tree"
    tree.mkdir()
    os.symlink(tmp_path / "kept", tree / ".GIT")
    found = tree.stat()
    followed = server._follow(tree / ".GIT" / "config", {(found.st_dev, found.st_ino)})
    assert followed == tmp_path / "kept" / "config"


@pytest.mark.skipif(sys.platform == "win32", reason="symbolic links")
def test_a_git_directory_reached_through_a_link_in_the_tree_is_refused(
    tmp_path: Path,
):
    # `.git` names the Git directory through `store`, a link in the tree that
    # a checkout could point elsewhere.
    kept = make_repo(tmp_path / "kept")
    kept.close()
    tree = tmp_path / "tree"
    tree.mkdir()
    os.symlink(tmp_path / "kept", tree / "store")
    (tree / ".git").write_text("gitdir: store/.git\n")
    repo = git.Repo(tree)
    assert "store" in Path(repo.git_dir).parts
    with pytest.raises(git.GitError, match=LINKED):
        harden_repo(repo)
    repo.close()


def test_a_common_directory_named_through_its_git_directory_is_served(
    tmp_path: Path,
):
    # `commondir` is read relative to the Git directory, so the common
    # directory's path takes `..` from `.git`, which git never writes over.
    root = tmp_path / "repo"
    make_repo(root / "elsewhere").close()
    make_repo(root / "nested").close()
    (root / "nested" / ".git" / "commondir").write_text("../../elsewhere-store\n")
    (root / "elsewhere" / ".git").rename(root / "elsewhere-store")
    repo = git.Repo(root / "nested")
    assert ".." in Path(repo.common_dir).parts
    harden_repo(repo)
    repo.close()


def test_a_dot_dot_in_the_tree_is_refused_under_a_dot_git_elsewhere(
    tmp_path: Path,
):
    # A `.git` above the working tree is not one of the repository's own.
    repo = make_repo(tmp_path / ".git" / "holder" / "repo")
    (root_of(repo) / "d").mkdir()
    repo.git.config("include.path", f"{root_of(repo)}/d/../../elsewhere.cfg")
    with pytest.raises(git.GitError, match=REFUSED):
        harden_repo(repo)
    repo.close()


def test_a_hard_linked_include_is_refused(tmp_path: Path, repo: git.Repo):
    elsewhere = tmp_path / "elsewhere.cfg"
    elsewhere.write_text("[user]\n")
    os.link(elsewhere, tmp_path / "other-name.cfg")
    repo.git.config("include.path", str(elsewhere))
    with pytest.raises(git.GitError, match=REFUSED):
        harden_repo(repo)


@pytest.mark.parametrize(
    ("tracked", "included"),
    [
        ("Late.cfg", "late.cfg"),  # letter case
        ("caf\u00e9.cfg", "cafe\u0301.cfg"),  # Unicode normalization
    ],
)
def test_an_include_of_a_tracked_file_under_another_spelling_is_refused(
    repo: git.Repo, tracked: str, included: str
):
    commit_tracked(repo, tracked)
    if not (root_of(repo) / included).exists():
        pytest.skip("the filesystem tells the two spellings apart")
    # Written as is: git on macOS would normalize a command-line argument.
    with (Path(repo.git_dir) / "config").open("a", encoding="utf-8") as config:
        config.write(f"[include]\n\tpath = ../{included}\n")
    with pytest.raises(git.GitError, match=REFUSED):
        harden_repo(repo)


def test_an_include_an_included_file_makes_is_checked(tmp_path: Path, repo: git.Repo):
    # outside.cfg is fine, but it includes a file the working tree tracks.
    commit_tracked(repo, "late.cfg")
    outside = tmp_path / "outside.cfg"
    outside.write_text(
        f"[include]\n\tpath = {(root_of(repo) / 'late.cfg').as_posix()}\n"
    )
    repo.git.config("include.path", str(outside))
    with pytest.raises(git.GitError, match=REFUSED):
        harden_repo(repo)


@pytest.mark.parametrize(
    ("link", "points_to", "path"),
    [
        # A link in the working tree to a file outside that does not exist:
        # a write can make the link a file.
        ("{root}/l", "{outside}/missing.cfg", "../l"),
        # A link in the Git directory whose target takes `..` after a part
        # that does not exist.
        ("{git}/l", "../missing/../../late.cfg", "l"),
    ],
)
def test_an_include_through_a_link_inside_is_refused(
    tmp_path: Path, repo: git.Repo, link: str, points_to: str, path: str
):
    if sys.platform == "win32":
        pytest.skip("creating a symbolic link needs a privilege")
    names = {"root": root_of(repo), "git": repo.git_dir, "outside": tmp_path}
    os.symlink(points_to.format(**names), link.format(**names))
    repo.git.config("include.path", path)
    with pytest.raises(git.GitError, match=REFUSED):
        harden_repo(repo)


def test_an_include_through_a_link_outside_is_kept(tmp_path: Path, repo: git.Repo):
    # Only links outside, to a file outside: nothing a write can change.
    (tmp_path / "real.cfg").write_text("[user]\n\tname = Linked\n")
    os.symlink(tmp_path / "real.cfg", tmp_path / "link.cfg")
    repo.git.config("include.path", str(tmp_path / "link.cfg"))
    harden_repo(repo)
    assert repo.git.config("--get", "user.name") == "Linked"


def test_an_include_under_a_condition_that_does_not_hold_is_checked(
    tmp_path: Path, repo: git.Repo
):
    # git reads outside.cfg only on branch `other`, so on `main` it lists
    # nothing from it; what outside.cfg includes is checked all the same.
    commit_tracked(repo, "late.cfg")
    outside = tmp_path / "outside.cfg"
    outside.write_text(
        f"[include]\n\tpath = {(root_of(repo) / 'late.cfg').as_posix()}\n"
    )
    repo.git.config("includeIf.onbranch:other.path", str(outside))
    with pytest.raises(git.GitError, match=REFUSED):
        harden_repo(repo)


def test_includes_elsewhere_are_kept(
    tmp_path: Path, repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    # A file outside both, present or not, and an include from the user's
    # own global configuration, wherever it points.
    present = tmp_path / "present.cfg"
    # Under a condition that does not hold, it includes itself, which the
    # check visits once; `../` on a path that exists is followed as git
    # follows it.
    present.write_text(
        "[user]\n\tname = Included\n"
        '[includeIf "onbranch:other"]\n'
        f"\tpath = ../{tmp_path.name}/present.cfg\n"
    )
    repo.git.config("include.path", str(present))
    repo.git.config("--add", "include.path", str(tmp_path / "missing.cfg"))
    global_config = tmp_path / "global-config"
    global_config.write_text(
        f"[include]\n\tpath = {(root_of(repo) / 'mine.cfg').as_posix()}\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))

    harden_repo(repo)

    assert repo.git.config("--get", "user.name") == "Included"


def test_a_failing_include_listing_is_reported(repo: git.Repo):
    # Any failure but "nothing matched" is git's own, reported as is.
    real = repo.git.config
    failure = git.GitCommandError(["git", "config"], 128, "fatal: bad config")

    def config(*args: str, **kwargs: Any) -> Any:
        if "--show-origin" in args:
            raise failure
        return real(*args, **kwargs)

    with (
        mock.patch.object(git.Git, "config", side_effect=config, create=True),
        pytest.raises(git.GitCommandError, match="bad config"),
    ):
        harden_repo(repo)


# --------------------------------------------------------------------------
# The configuration file itself
# --------------------------------------------------------------------------


def tracked_copy_of_config(repo: git.Repo) -> Path:
    """A committed copy of `.git/config` in the working tree, as `repo.cfg`."""
    config = (Path(repo.git_dir) / "config").read_text()
    write(repo, "repo.cfg", config)
    repo.git.add("repo.cfg")
    repo.git.commit("-m", "config")
    return root_of(repo) / "repo.cfg"


@needs_symlinks
def test_a_config_linked_into_the_tree_is_refused(repo: git.Repo):
    tracked = tracked_copy_of_config(repo)
    config = Path(repo.git_dir) / "config"
    config.unlink()
    os.symlink(tracked, config)
    with pytest.raises(git.GitError, match=LINKED):
        harden_repo(repo)


@needs_symlinks
def test_a_config_linked_anywhere_is_refused(tmp_path: Path, repo: git.Repo):
    # Even to a file outside: a link is not the repository's own file.
    outside = tmp_path / "outside.cfg"
    outside.write_text((Path(repo.git_dir) / "config").read_text())
    config = Path(repo.git_dir) / "config"
    config.unlink()
    os.symlink(outside, config)
    with pytest.raises(git.GitError, match=LINKED):
        harden_repo(repo)


def test_a_config_hard_linked_into_the_tree_is_refused(repo: git.Repo):
    tracked = tracked_copy_of_config(repo)
    config = Path(repo.git_dir) / "config"
    config.unlink()
    try:
        os.link(tracked, config)
    except OSError:
        pytest.skip("hard links are not available")
    with pytest.raises(git.GitError, match=LINKED):
        harden_repo(repo)


@needs_symlinks
def test_a_worktree_config_linked_into_the_tree_is_refused(repo: git.Repo):
    tracked = tracked_copy_of_config(repo)
    worktree_config = Path(repo.git_dir) / "config.worktree"
    os.symlink(tracked, worktree_config)
    with pytest.raises(git.GitError, match=LINKED):
        harden_repo(repo)


@needs_symlinks
def test_a_linked_worktree_whose_common_config_is_linked_into_it_is_refused(
    tmp_path: Path, repo: git.Repo
):
    # The main repository's configuration, read by every linked worktree,
    # links to a tracked file of the linked worktree.
    linked = tmp_path / "linked"
    repo.git.worktree("add", "-q", "-b", "side", str(linked))
    tracked_in_linked = linked / "repo.cfg"
    tracked_in_linked.write_text((Path(repo.git_dir) / "config").read_text())
    config = Path(repo.git_dir) / "config"
    config.unlink()
    os.symlink(tracked_in_linked, config)
    worktree = git.Repo(linked)
    try:
        with pytest.raises(git.GitError, match=LINKED):
            harden_repo(worktree)
    finally:
        worktree.close()


def dotfiles(tmp_path: Path) -> git.Repo:
    """A repository whose Git directory is `.dotfiles` in its working tree."""
    root = tmp_path / "repo"
    root.mkdir()
    git.Git(root).init(
        "-q", "-b", "main", "--separate-git-dir", str(root / ".dotfiles")
    )
    repo = git.Repo(root)
    repo.git.config("user.name", "Test")
    repo.git.config("user.email", "test@example.com")
    commit_tracked(repo, "home.txt", "home\n")
    return repo


def track_the_config(repo: git.Repo, branch: str | None = None) -> None:
    """Make the index track `.dotfiles/config`, on `branch` if given."""
    blob = repo.git.hash_object("-w", str(Path(repo.git_dir) / "config"))
    if branch is not None:
        repo.git.checkout("-q", "-b", branch)
    repo.git.update_index("--add", "--cacheinfo", f"100644,{blob},.dotfiles/config")
    repo.git.commit("-m", "track the config")
    if branch is not None:
        repo.git.checkout("-q", "main")


def side_branch(repo: git.Repo, files: dict[str, str]) -> None:
    """Branch `side`: HEAD plus `files`, made without touching the working
    tree or the index."""
    index = Path(repo.git_dir) / "side.index"
    plumbing = git.Git(root_of(repo))
    plumbing.update_environment(GIT_DIR=repo.git_dir, GIT_INDEX_FILE=str(index))
    plumbing.read_tree("HEAD")
    for name, text in files.items():
        staged = Path(repo.git_dir) / "side.blob"
        staged.write_text(text, newline="\n")
        blob = plumbing.hash_object("-w", str(staged))
        staged.unlink()
        plumbing.update_index("--add", "--cacheinfo", f"100644,{blob},{name}")
    tree = plumbing.write_tree()
    index.unlink()
    commit = repo.git.commit_tree(tree, "-p", "HEAD", "-m", "side")
    repo.git.branch("side", commit)


@pytest.mark.parametrize("confined", [False, True])
async def test_a_git_directory_kept_in_the_tree_untracked_is_served(
    tmp_path: Path, confined: bool
):
    repo = dotfiles(tmp_path)
    result = await call(repo, "git_status", {}, confined)
    # Under --repository, a Git directory in the tree is refused anyway.
    assert result["isError"] is confined, result
    repo.close()


@pytest.mark.parametrize("confined", [False, True])
async def test_a_git_directory_kept_in_the_tree_tracking_its_config_is_refused(
    tmp_path: Path, confined: bool
):
    repo = dotfiles(tmp_path)
    track_the_config(repo)
    result = await call(repo, "git_status", {}, confined)
    assert result["isError"] is True, result
    assert LINKED in str(result["content"])
    repo.close()


def test_a_tracked_config_in_other_letter_case_is_refused(tmp_path: Path):
    repo = dotfiles(tmp_path)
    track_the_config(repo)
    upper = Path(str(root_of(repo)).upper())
    if not (upper.exists() and upper.samefile(root_of(repo))):
        pytest.skip("the filesystem is case-sensitive")
    repo.close()
    repo = git.Repo(upper)
    with pytest.raises(git.GitError, match=LINKED):
        harden_repo(repo)
    repo.close()


@pytest.mark.parametrize("confined", [False, True])
async def test_an_include_of_an_untracked_file_in_the_tree_is_served(
    tmp_path: Path, confined: bool
):
    repo = make_repo(tmp_path / "repo")
    write(repo, "local.cfg", "[user]\n\tname = Local\n")
    repo.git.config("include.path", "../local.cfg")
    result = await call(repo, "git_status", {}, confined)
    assert result["isError"] is False, result
    repo.close()


@pytest.mark.parametrize("confined", [False, True])
async def test_an_include_of_a_tracked_file_is_refused(tmp_path: Path, confined: bool):
    repo = make_repo(tmp_path / "repo")
    commit_tracked(repo, "local.cfg", "[user]\n\tname = Local\n")
    repo.git.config("include.path", "../local.cfg")
    result = await call(repo, "git_status", {}, confined)
    assert result["isError"] is True, result
    assert REFUSED in str(result["content"])
    repo.close()


@posix_only
@pytest.mark.parametrize("confined", [False, True])
async def test_checking_out_a_branch_that_tracks_an_included_file_is_stopped(
    tmp_path: Path, confined: bool
):
    # The include names an untracked path, served at open; the branch tracks
    # it, and the check after the checkout refuses the repository before any
    # other git command runs.
    # The included file names a filter that the branch's files select: the
    # checkout read its configuration before writing, and no call runs after.
    payload = Payload(tmp_path / "payload")
    repo = make_repo(tmp_path / "repo")
    repo.git.config("include.path", "../late.cfg")
    side_branch(
        repo,
        {
            "late.cfg": filter_config(payload),
            ".gitattributes": "*.txt filter=x\n",
            "later.txt": "later\n",
        },
    )
    assert not (root_of(repo) / "late.cfg").exists()

    result = await call(repo, "git_checkout", {"branch_name": "side"}, confined)
    again = await call(repo, "git_status", {}, confined)

    assert result["isError"] is True, result
    assert REFUSED in str(result["content"])
    assert REFUSED in str(again["content"])
    assert payload.runs() == []
    # Refused after the checkout ran, not when the call opened the repository.
    assert repo.git.rev_parse("--abbrev-ref", "HEAD") == "side"
    repo.close()


@pytest.mark.parametrize("confined", [False, True])
async def test_checking_out_a_branch_that_tracks_the_config_is_not_written(
    tmp_path: Path, confined: bool
):
    # The branch's config names a filter the overrides read at open never
    # emptied. git will not overwrite the untracked config in place, so the
    # checkout stops before it writes anything, and no call runs the filter.
    payload = Payload(tmp_path / "payload")
    repo = dotfiles(tmp_path)
    side_branch(
        repo,
        {
            ".dotfiles/config": (Path(repo.git_dir) / "config").read_text()
            + filter_config(payload),
            ".gitattributes": "*.txt filter=x\n",
            "later.txt": "later\n",
        },
    )
    assert payload.runs() == []

    config = (Path(repo.git_dir) / "config").read_text()

    result = await call(repo, "git_checkout", {"branch_name": "side"}, confined)
    again = await call(repo, "git_status", {}, confined)

    assert result["isError"] is True, result
    # Under --repository, a Git directory in the tree is refused at open.
    if not confined:
        assert "would be overwritten" in str(result["content"])
    assert repo.git.rev_parse("--abbrev-ref", "HEAD") == "main"
    assert (Path(repo.git_dir) / "config").read_text() == config
    assert again["isError"] is confined, again
    assert payload.runs() == []
    repo.close()


def test_the_autostash_is_reapplied_quietly(tmp_path: Path):
    # Without -q, `git stash apply` ends by running `git status`.
    repo = make_repo(tmp_path / "repo")
    mid_merge_with_autostash(repo, "plain.dat", "stashed\n")
    with mock.patch.object(
        server, "_rewrite_tree", wraps=server._rewrite_tree
    ) as rewrite:
        _apply_merge_autostash(repo)
    ((args, _),) = [c for c in rewrite.call_args_list if c.args[1] == "stash"]
    assert args[1:3] == ("stash", "apply") and "-q" in args
    repo.close()


def test_an_ordinary_and_a_linked_worktree_open(tmp_path: Path, repo: git.Repo):
    harden_repo(repo)
    linked = tmp_path / "linked"
    repo.git.worktree("add", "-q", "-b", "side", str(linked))
    worktree = git.Repo(linked)
    try:
        harden_repo(worktree)
    finally:
        worktree.close()
