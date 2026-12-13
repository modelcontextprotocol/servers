"""git_diff_summary (#5835), driven through the protocol.

The tool lists changed files with their line counts by parsing
`git diff --numstat -z`, so these tests are about what that format makes easy
to get wrong (renames, binary files, names holding a tab, a newline or bytes
that are not UTF-8), about each scope agreeing with the diff tool it stands
for, and about arguments that contradict each other being errors. Every
successful call also checks that the text block carries the same JSON as the
structured content. Both protocol eras are covered in test_eras.py.
"""

import json
import subprocess
from pathlib import Path
from typing import Any

import git
import pytest
from conftest import (
    commit_file,
    connect,
    make_repo,
    posix_only,
    root_of,
    tool_error,
    wire,
)

TOOL = "git_diff_summary"


async def call(repo: git.Repo, **arguments: Any) -> dict[str, Any]:
    """One git_diff_summary call, as wire JSON."""
    async with connect(None) as session:
        return wire(
            await session.call_tool(
                TOOL, {"repo_path": str(root_of(repo)), **arguments}
            )
        )


async def files(repo: git.Repo, **arguments: Any) -> list[dict[str, Any]]:
    """The `files` of a successful call."""
    result = await call(repo, **arguments)
    assert result["isError"] is False, result
    assert len(result["content"]) == 1
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert list(result["structuredContent"]) == ["files"]
    return result["structuredContent"]["files"]


def change(path: str, added: int | None, deleted: int | None) -> dict[str, Any]:
    """A file's entry. With no `old_path`: only a rename or a copy has one."""
    return {"path": path, "added": added, "deleted": deleted}


def write(repo: git.Repo, name: str, content: str) -> None:
    (root_of(repo) / name).write_text(content, newline="\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Scopes
# --------------------------------------------------------------------------


async def test_each_scope_compares_what_its_diff_tool_compares(repo: git.Repo):
    commit_file(repo, "committed.txt", "1\n2\n")
    write(repo, "staged.txt", "1\n2\n3\n")
    repo.git.add("staged.txt")
    write(repo, "test.txt", "line 1\nCHANGED\n")
    write(repo, "untracked.txt", "never listed\n")

    unstaged = change("test.txt", 1, 4)
    staged = change("staged.txt", 3, 0)
    assert await files(repo, scope="unstaged") == [unstaged]
    assert await files(repo, scope="staged") == [staged]
    # A revision is compared with the working tree, as git_diff does.
    assert await files(repo, scope="revision", target="HEAD") == [staged, unstaged]
    assert await files(repo, scope="revision", target="HEAD~1") == [
        change("committed.txt", 2, 0),
        staged,
        unstaged,
    ]


async def test_no_changes_is_an_empty_list(repo: git.Repo):
    assert await files(repo, scope="unstaged") == []
    assert await files(repo, scope="staged") == []
    assert await files(repo, scope="revision", target="HEAD") == []
    assert await files(repo, scope="revision", target="HEAD..HEAD") == []


async def test_revision_ranges(repo: git.Repo):
    repo.git.checkout("-b", "feature")
    commit_file(repo, "feature.txt", "1\n2\n")
    repo.git.checkout("main")
    commit_file(repo, "main.txt", "unlike feature.txt, so not a rename\n")
    write(repo, "test.txt", "the working tree is not part of a range\n")

    feature = change("feature.txt", 2, 0)
    assert await files(repo, scope="revision", target="main..feature") == [
        feature,
        change("main.txt", 0, 1),
    ]
    # From the merge base, so main's own commit is not in it.
    assert await files(repo, scope="revision", target="main...feature") == [feature]


async def test_unborn_head(tmp_path: Path):
    unborn = git.Repo.init(tmp_path / "unborn", initial_branch="main")
    try:
        write(unborn, "a.txt", "1\n2\n")
        unborn.git.add("a.txt")
        assert await files(unborn, scope="staged") == [change("a.txt", 2, 0)]
        assert await files(unborn, scope="unstaged") == []
        result = await call(unborn, scope="revision", target="HEAD")
        assert result["isError"] is True
        assert "structuredContent" not in result
    finally:
        unborn.close()


# --------------------------------------------------------------------------
# Kinds of change
# --------------------------------------------------------------------------


async def test_binary_file_has_null_counts(repo: git.Repo):
    (root_of(repo) / "blob.bin").write_bytes(b"\x00\x01\x02\n")
    repo.git.add("blob.bin")
    assert await files(repo, scope="staged") == [change("blob.bin", None, None)]


async def test_rename_keeps_the_old_path(repo: git.Repo):
    # Between two plain records, so that a rename's extra fields are shown to
    # be consumed with it, and with a change, so its counts are its own.
    commit_file(repo, "a.txt", "a\n")
    commit_file(repo, "z.txt", "z\n")
    repo.git.mv("test.txt", "renamed.txt")
    write(repo, "renamed.txt", "line 1\nline 2\nline 3\nline 4\nline 5\nline 6\n")
    write(repo, "a.txt", "a\nb\n")
    write(repo, "z.txt", "")
    repo.git.add("-A")
    assert await files(repo, scope="staged") == [
        change("a.txt", 1, 0),
        {**change("renamed.txt", 1, 0), "old_path": "test.txt"},
        change("z.txt", 0, 1),
    ]


async def test_deleted_file(repo: git.Repo):
    (root_of(repo) / "test.txt").unlink()
    assert await files(repo, scope="unstaged") == [change("test.txt", 0, 5)]


async def test_submodule_is_one_entry_for_its_commit(tmp_path: Path, repo: git.Repo):
    make_repo(tmp_path / "source").close()
    repo.git(c="protocol.file.allow=always").submodule(
        "add", "-q", str(tmp_path / "source"), "sm"
    )
    repo.git.commit("-m", "add sm")
    root = root_of(repo)
    # A change inside the submodule is not reported, as in git_diff_unstaged.
    (root / "sm" / "test.txt").write_text("changed\n", newline="\n")
    assert await files(repo, scope="unstaged") == []
    assert await files(repo, scope="revision", target="HEAD") == []

    with git.Repo(root / "sm") as submodule:
        submodule.git(c=["user.name=Test User", "user.email=test@example.com"]).commit(
            "-am", "move the submodule"
        )
    moved = [change("sm", 1, 1)]
    assert await files(repo, scope="unstaged") == moved
    assert await files(repo, scope="revision", target="HEAD") == moved
    repo.git.add("sm")
    assert await files(repo, scope="staged") == moved


async def test_conflicted_file_is_listed_as_git_lists_it(repo: git.Repo):
    repo.git.checkout("-b", "feature")
    commit_file(repo, "test.txt", "feature\n")
    repo.git.checkout("main")
    commit_file(repo, "test.txt", "main\n")
    with pytest.raises(git.GitCommandError):
        repo.git.merge("feature")
    unmerged = change("test.txt", 0, 0)
    # The markers and the other side are the four lines added to ours.
    assert await files(repo, scope="unstaged") == [unmerged, change("test.txt", 4, 0)]
    assert await files(repo, scope="staged") == [unmerged]


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


async def test_unicode_path_is_not_quoted(repo: git.Repo):
    write(repo, "日本 語.txt", "1\n")
    repo.git.add("-A")
    assert await files(repo, scope="staged") == [change("日本 語.txt", 1, 0)]


@posix_only  # Windows cannot create these names
async def test_tab_and_newline_in_paths(repo: git.Repo):
    commit_file(repo, "old\tname\n1.txt", "1\n2\n3\n")
    repo.git.mv("old\tname\n1.txt", "new\tname\n2.txt")
    write(repo, '\t"lead\n', "1\n")
    repo.git.add("-A")
    assert await files(repo, scope="staged") == [
        change('\t"lead\n', 1, 0),
        {**change("new\tname\n2.txt", 0, 0), "old_path": "old\tname\n1.txt"},
    ]


async def test_non_utf8_path_is_shown_with_replacement_characters(repo: git.Repo):
    """A byte that is not UTF-8 becomes U+FFFD, as in the other tools' output
    (#5193). The names go straight into the index, since macOS refuses to
    create such a file."""
    blob = repo.git.rev_parse("HEAD:test.txt").encode()

    def index(entries: bytes) -> None:
        subprocess.run(
            ["git", "update-index", "-z", "--index-info"],
            cwd=root_of(repo),
            input=entries,
            check=True,
        )

    # "\xe2\x82" is a cut-off sequence: the NUL after it still ends the path.
    index(b"100644 " + blob + b"\tcaf\xe9\xe2\x82\x00")
    index(b"0 " + b"0" * 40 + b"\ttest.txt\x00")
    result = await call(repo, scope="staged")
    assert result["structuredContent"]["files"] == [
        {**change("caf��", 0, 0), "old_path": "test.txt"}
    ]
    json.dumps(result, ensure_ascii=False).encode("utf-8")  # no lone surrogates


# --------------------------------------------------------------------------
# Arguments
# --------------------------------------------------------------------------


async def test_a_revision_named_null_is_that_revision(repo: git.Repo):
    """The SDK JSON-decodes a string argument whose type is not exactly `str`,
    which turns "null" into None (#5176): `target` is a plain `str`, so the
    name arrives, and is never read as "no target"."""
    repo.git.branch("null")
    commit_file(repo, "new.txt", "1\n")
    assert await files(repo, scope="revision", target="null") == [
        change("new.txt", 1, 0)
    ]
    assert await call(repo, scope="unstaged", target="null") == tool_error(
        TOOL,
        "target 'null' cannot be used with scope 'unstaged': "
        "pass scope 'revision' to compare with it, or omit target",
    )


@pytest.mark.parametrize("scope", ["unstaged", "staged"])
async def test_target_with_another_scope_is_an_error(repo: git.Repo, scope: str):
    assert await call(repo, scope=scope, target="HEAD") == tool_error(
        TOOL,
        f"target 'HEAD' cannot be used with scope '{scope}': "
        "pass scope 'revision' to compare with it, or omit target",
    )


@pytest.mark.parametrize("arguments", [{}, {"target": ""}])
async def test_revision_scope_without_a_target_is_an_error(
    repo: git.Repo, arguments: dict[str, Any]
):
    assert await call(repo, scope="revision", **arguments) == tool_error(
        TOOL, "scope 'revision' needs a target: a revision or a range"
    )


@pytest.mark.parametrize("arguments", [{}, {"scope": "all"}, {"scope": "null"}])
async def test_scope_must_be_one_of_the_three(
    repo: git.Repo, arguments: dict[str, Any]
):
    result = await call(repo, **arguments)
    assert result["isError"] is True
    assert "1 validation error" in result["content"][0]["text"]
    assert "\nscope\n" in result["content"][0]["text"]


@pytest.mark.parametrize(
    "target",
    ["nope", "main..nope", "..", "--output=x", "-p", "main..--output=x"],
)
async def test_bad_target_is_the_error_git_diff_reports(repo: git.Repo, target: str):
    async with connect(None) as session:
        diff = wire(
            await session.call_tool(
                "git_diff", {"repo_path": str(root_of(repo)), "target": target}
            )
        )
    message = diff["content"][0]["text"].removeprefix("Error executing tool git_diff: ")
    assert diff["isError"] is True
    assert await call(repo, scope="revision", target=target) == tool_error(
        TOOL, message
    )
    assert not (root_of(repo) / "x").exists()


async def test_target_named_like_a_tracked_path(repo: git.Repo):
    # #5745: "--" after the target keeps it a revision.
    repo.git.branch("dev")
    commit_file(repo, "dev", "1\n")
    assert await files(repo, scope="revision", target="dev") == [change("dev", 1, 0)]


async def test_output_schema_describes_the_result():
    async with connect(None) as session:
        tools = wire(await session.list_tools())["tools"]
    tool = next(t for t in tools if t["name"] == TOOL)
    assert tool["outputSchema"]["type"] == "object"
    assert tool["outputSchema"]["required"] == ["files"]
    assert tool["inputSchema"]["required"] == ["repo_path", "scope"]
    target = tool["inputSchema"]["properties"]["target"]
    assert (target["type"], target["default"]) == ("string", "")
