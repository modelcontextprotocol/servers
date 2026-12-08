"""Under `--repository`, every command uses the repository that was checked.

`open_repo` checks the repository again once it has set GIT_OBJECT_DIRECTORY,
which can change which directory git takes as the Git directory, and
`validate_opened_repo` refuses a repository that git and GitPython open as
two different ones. Through the server, the pinned locations keep git on the
bare repository first, so the protocol tests assert that outcome and the
repository's state, and the comparison is tested on its own.
"""

import shutil
from pathlib import Path
from typing import Any

import git
import pytest
from conftest import connect, make_repo, rmtree, wire

from mcp_server_git.server import configure_repo, validate_opened_repo

DISAGREE = "is read by Git as"


def bare_holding_a_dot_git(tmp_path: Path) -> Path:
    """A bare repository whose directory also holds a `.git` without objects.

    The `.git` is a working repository's, with a commit of `tracked.txt` and
    the change `tracked.txt` holds now, unstaged.
    """
    top = tmp_path / "top"
    git.Repo.init(top, bare=True).close()
    inner = make_repo(tmp_path / "inner")
    (tmp_path / "inner" / "tracked.txt").write_text("committed\n")
    inner.git.add("tracked.txt")
    inner.git.commit("-m", "tracked")
    inner.close()
    shutil.move(tmp_path / "inner" / ".git", top / ".git")
    rmtree(top / ".git" / "objects")
    (top / "tracked.txt").write_text("changed\n")
    return top


async def call(repository: Path | None, tool: str, arguments: dict[str, Any]) -> Any:
    async with connect(repository) as session:
        return wire(await session.call_tool(tool, arguments))


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("git_status", {}),
        ("git_diff_unstaged", {}),
        ("git_add", {"files": ["tracked.txt"]}),
    ],
)
async def test_a_repository_the_object_variable_reveals_is_refused(
    tmp_path: Path, tool: str, arguments: dict[str, Any]
):
    top = bare_holding_a_dot_git(tmp_path)
    index = (top / ".git" / "index").read_bytes()

    result = await call(top, tool, {"repo_path": str(top), **arguments})

    assert result["isError"] is True, result
    # The pinned locations keep git in the bare repository, which has no
    # working tree.
    assert "must be run in a work tree" in result["content"][0]["text"]
    # Nothing was staged in the repository in `.git`.
    assert (top / ".git" / "index").read_bytes() == index


async def test_the_bare_repository_alone_still_opens(tmp_path: Path):
    # Without the `.git`, the same bare repository is served as before.
    top = bare_holding_a_dot_git(tmp_path)
    rmtree(top / ".git")
    (top / "tracked.txt").unlink()

    result = await call(
        top, "git_branch", {"repo_path": str(top), "branch_type": "local"}
    )

    assert result["isError"] is False, result


def test_validate_refuses_git_and_gitpython_disagreeing(tmp_path: Path):
    top = bare_holding_a_dot_git(tmp_path)
    repo = git.Repo(top, expand_vars=False)
    configure_repo(repo)
    # Agreeing, as `open_repo` finds it before the variable is set.
    validate_opened_repo(repo, top, top)

    repo.git.update_environment(GIT_OBJECT_DIRECTORY=str(top / "objects"))
    with pytest.raises(ValueError, match=DISAGREE):
        validate_opened_repo(repo, top, top)
    repo.close()
