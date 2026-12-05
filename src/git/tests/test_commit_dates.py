"""How `git_commit` reads `GIT_AUTHOR_DATE` and `GIT_COMMITTER_DATE` (#5690).

GitPython's `index.commit()` parses these variables with its own
`parse_date()`, which rejected ISO-8601 forms `git commit` accepts, so a
server started with `GIT_AUTHOR_DATE=2026-01-01T00:00:00Z` failed every
commit. `git_commit` now has git parse them (`git var`), so these tests drive
the tool through the protocol with each date format and read the dates back
from the raw commit object, which is what `git commit` would have written.
"""

from pathlib import Path

import git
import pytest
from conftest import connect, text_result, tool_error, wire

DATE_VARS = ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE")


@pytest.fixture(autouse=True)
def clean_date_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no commit date in the environment."""
    for name in DATE_VARS:
        monkeypatch.delenv(name, raising=False)


async def call_commit(repo: git.Repo) -> dict[str, object]:
    """Stage a new file and call git_commit on it; return the wire result."""
    assert repo.working_dir is not None
    root = Path(repo.working_dir)
    (root / "new.txt").write_text("new\n", newline="\n")
    repo.index.add(["new.txt"])
    async with connect(None) as session:
        return wire(
            await session.call_tool(
                "git_commit", {"repo_path": str(root), "message": "add new"}
            )
        )


def recorded_dates(repo: git.Repo) -> tuple[str, str]:
    """HEAD's author and committer `<timestamp> <offset>`, from the raw object."""
    raw = repo.git.cat_file("commit", "HEAD").splitlines()

    def date_of(header: str) -> str:
        line = next(line for line in raw if line.startswith(f"{header} "))
        return " ".join(line.rsplit(" ", 2)[1:])

    return date_of("author"), date_of("committer")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # The report's value: ISO-8601 in UTC with a `Z` suffix.
        ("2026-01-01T00:00:00Z", "1767225600 +0000"),
        ("2026-01-01T00:00:00+02:00", "1767218400 +0200"),
        # A compact offset, and more fractional digits than Python 3.10's
        # fromisoformat() takes; git drops the fraction.
        ("2026-01-01T00:00:00.123456789-0500", "1767243600 -0500"),
        # git's internal format, which GitPython already parsed.
        ("@1700000000 +0100", "1700000000 +0100"),
        # RFC 2822, which GitPython parsed as if the local time were UTC, two
        # hours off here; git applies the offset.
        ("Thu, 07 Apr 2005 22:13:13 +0200", "1112904793 +0200"),
    ],
)
async def test_date_variables_are_parsed_as_git_commit_parses_them(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch, value: str, expected: str
):
    monkeypatch.setenv("GIT_AUTHOR_DATE", value)
    monkeypatch.setenv("GIT_COMMITTER_DATE", value)

    result = await call_commit(repo)

    assert result == text_result(
        f"Changes committed successfully with hash {repo.head.commit.hexsha}"
    )
    assert recorded_dates(repo) == (expected, expected)


async def test_author_date_alone_leaves_the_committer_date_at_now(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")

    await call_commit(repo)

    author, committer = recorded_dates(repo)
    assert author == "1767225600 +0000"
    assert int(committer.split()[0]) > 1767225600


async def test_empty_date_variable_means_now(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    # git and GitPython both treat an empty value as unset.
    monkeypatch.setenv("GIT_COMMITTER_DATE", "")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")

    await call_commit(repo)

    _, committer = recorded_dates(repo)
    assert int(committer.split()[0]) > 1767225600


@pytest.mark.parametrize("variable", DATE_VARS)
async def test_invalid_date_is_refused_without_committing(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch, variable: str
):
    monkeypatch.setenv(variable, "not a date")
    before = repo.head.commit

    result = await call_commit(repo)

    assert result == tool_error(
        "git_commit", f"{variable}: fatal: invalid date format: not a date"
    )
    assert repo.head.commit == before


async def test_merge_commit_takes_the_date_variables(
    repo: git.Repo, monkeypatch: pytest.MonkeyPatch
):
    # The merge path passes the same dates as the plain one.
    assert repo.working_dir is not None
    root = Path(repo.working_dir)
    repo.git.checkout("-b", "side")
    (root / "side.txt").write_text("side only\n", newline="\n")
    repo.git.add("side.txt")
    repo.index.commit("side change")
    repo.git.checkout("main")
    repo.git.merge("side", "--no-commit", "--no-ff")
    monkeypatch.setenv("GIT_AUTHOR_DATE", "2026-01-01T00:00:00Z")
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00+02:00")

    async with connect(None) as session:
        result = wire(
            await session.call_tool(
                "git_commit", {"repo_path": str(root), "message": "merge side"}
            )
        )

    head = repo.head.commit
    assert result == text_result(
        f"Changes committed successfully with hash {head.hexsha}"
    )
    assert len(head.parents) == 2
    assert recorded_dates(repo) == ("1767225600 +0000", "1767218400 +0200")
