# The git MCP server: tools that read and change a Git repository through
# GitPython, and prompts that embed a repository's changes in a message for the
# model (#5195). The argument checks (`--repository`, with `validate_repo_path`
# holding the `repo_path` a call names inside the root fixed at startup, and
# the flag-injection guards), the settings that keep the tools' output
# predictable (`configure_repo`) live beside the handlers because every tool
# call and prompt must pass them before any git command runs. The repository
# itself is trusted the way git trusts it (the README's "Security model",
# #5839): its own hooks, filters and drivers run as they would under git
# (#5842), its configuration is read as git reads it (#5843), and where its
# contents lead (a `.git` file, alternates, a linked worktree, a submodule) is
# git's business, not checked (#5844). git_merge and git_checkout are no
# stricter than `git merge` and `git checkout` (#5845): what they write into
# the working tree, an ignored file a merge commit overwrites or a replaced
# submodule's files included, is what git writes, and a path git refuses to
# write comes back as git's own error. A submodule is one entry the server
# never descends into.
#
# Built on the MCP Python SDK's high-level `MCPServer` (#5174), the API these
# reference servers are meant to teach: each tool is a typed function, and the
# SDK derives its input schema from the signature and validates arguments
# against it. A failure the model can act on (a git error, a path outside the
# repository, a guard's rejection) is raised as `ToolError`, which the SDK
# returns as an `isError` result carrying the message. An unknown tool name is
# a protocol error, JSON-RPC -32602, as both spec revisions require.
#
# `serve()` serves both protocol eras (#4853): a 2025-11-25 client through the
# initialize handshake, and a 2026-07-28 client sessionlessly. No tool reads
# the session or calls back to the client (roots, sampling, elicitation,
# logging), so nothing differs between them.

import logging
import os
import posixpath
import re
import stat
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from enum import Enum
from functools import wraps
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any, Literal, ParamSpec, TypeVar

import git
from git.exc import BadName, UnmergedEntriesError
from gitdb.exc import ODBError
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, ToolAnnotations
from pydantic import BaseModel, Field

from .transport import run

# The version this server reports in serverInfo, read from the installed
# distribution's metadata (pyproject.toml) so it cannot drift from the
# published version (#360). Without it the SDK reports its own `mcp` version.
SERVER_VERSION = version("mcp-server-git")

# Default number of context lines to show in diff output
DEFAULT_CONTEXT_LINES = 3

# The two parameters most tools share, described once so every tool's input
# schema tells the model what they are (#5647).
RepoPath = Annotated[str, Field(description="The path to the Git repository.")]
ContextLines = Annotated[
    int,
    Field(
        ge=0,
        description=(
            "Number of context lines to show around each change. "
            f"Must be at least 0. Defaults to {DEFAULT_CONTEXT_LINES}."
        ),
    ),
]


class FlagInjectionError(BadName):
    """A flag-injection guard's rejection of a value starting with '-'.

    Still a BadName, but BadName's __str__ wraps its argument as a ref name
    ("Ref '...' did not resolve to an object"), which garbles the guard's own
    message. The message is already complete, so report it as written.
    """

    def __str__(self) -> str:
        return str(self.args[0])


class GitTools(str, Enum):
    STATUS = "git_status"
    DIFF_UNSTAGED = "git_diff_unstaged"
    DIFF_STAGED = "git_diff_staged"
    DIFF = "git_diff"
    DIFF_SUMMARY = "git_diff_summary"
    COMMIT = "git_commit"
    ADD = "git_add"
    RESET = "git_reset"
    LOG = "git_log"
    CREATE_BRANCH = "git_create_branch"
    CHECKOUT = "git_checkout"
    MERGE = "git_merge"
    SHOW = "git_show"

    BRANCH = "git_branch"
    REMOTE = "git_remote"


def _git_text(
    repo: git.Repo, command: str, *args: str, literal_paths: bool = False
) -> str:
    """Run `git <command> <args>` for a tool that hands git's output to the client.

    Two things about that output are fixed here, for git_status and the
    diff tools alike:

    - Paths (#5129). Under git's default `core.quotepath=true`, every byte of a
      path at or above 0x80 prints as an octal escape (`"\\346\\227\\245.txt"`),
      a name the client cannot pass back to git_add. `-c core.quotepath=false`
      prints such names as written, for this one command only: nothing is
      written to the repository's config. Git still C-quotes a name holding a
      control character (a tab, say) or a double quote or backslash; the flag
      governs only the high-bit bytes.
    - Content (#5193). GitPython decodes output with surrogateescape, so a
      non-UTF-8 file (Latin-1, say) leaves lone surrogates that cannot be
      serialized as UTF-8. Take the bytes and replace what does not decode
      with U+FFFD, as git_show does.

    `literal_paths` makes git read each pathspec as the name it spells, with no
    globs and no `:` magic (`--literal-pathspecs`).

    Both options have to come before the subcommand, so they go through
    `repo.git(c=...)`; `repo.git.status(c=...)` would put it after and fail.
    That call sets them on the shared `repo.git` until its next command runs,
    which is the one made here.
    """
    output = getattr(
        repo.git(c="core.quotepath=false", literal_pathspecs=literal_paths), command
    )(*args, stdout_as_string=False)
    return output.decode("utf-8", errors="replace")


# Settings that keep the tools' output and behavior predictable for the model,
# set for every git command the server runs in a repository it opens
# (`configure_repo`). They are a correctness choice, not a security boundary:
# the repository is trusted the way git trusts it (see the README's "Security
# model"), so its own hooks, filters, drivers, Git LFS and signing settings run
# as they would under git itself. They go in through GIT_CONFIG_COUNT (git
# 2.31+), which outranks every config file; older git ignores the variable
# and runs with the repository's own values.
#
# - `core.pager` is never started without a terminal; pinned all the same, so
#   no output is ever held back behind one.
# - `status.submoduleSummary` and `diff.submodule=short` keep git_status and
#   the diff tools reporting a submodule as one line (its commit), as the
#   tools describe, whatever summary or nested diff the configuration asks for.
# - `submodule.recurse` off keeps git_checkout and git_merge from carrying
#   into submodules: the server treats a submodule as one entry and never
#   runs git inside it.
# - `merge.autoStash` off keeps git_merge from stashing behind the tool's
#   back: it merges only from a clean tree, so an abort restores exactly the
#   state the call started from.
OUTPUT_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.pager", "cat"),
    ("submodule.recurse", "false"),
    ("status.submoduleSummary", "false"),
    ("merge.autoStash", "false"),
    ("diff.submodule", "short"),
)

# For every diff whose output is the patch: `--no-ext-diff` turns off
# `diff.external` and `diff.<driver>.command`, `--no-textconv` the
# `diff.<driver>.textconv` filters git diff applies by default, so the model
# always gets git's own patch of the stored content, one it can apply.
_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")

# A command that compares the working tree looks inside each submodule by
# running `git status` there. `dirty` still reports a submodule whose
# checked-out commit moved, without that look inside, so the output names the
# submodule's commit and nothing in it. The flag outranks
# `submodule.<name>.ignore`, which the repository could set to `none`.
_NO_SUBMODULE_STATUS = "--ignore-submodules=dirty"


def _config_env(
    entries: Sequence[tuple[str, str]], base: int | None = None
) -> dict[str, str]:
    """GIT_CONFIG_COUNT variables for `entries`, after the first `base` entries.

    `base` defaults to the entries the user set in the server's environment.
    """
    if base is None:
        base = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    env = {"GIT_CONFIG_COUNT": str(base + len(entries))}
    for i, (key, value) in enumerate(entries, start=base):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def configure_repo(repo: git.Repo) -> None:
    """Set `OUTPUT_CONFIG` for every git command run through `repo.git`."""
    repo.git.update_environment(**_config_env(OUTPUT_CONFIG))


def git_status(repo: git.Repo) -> str:
    return _git_text(repo, "status", _NO_SUBMODULE_STATUS)


def _unified(context_lines: int) -> str:
    """The `--unified=<n>` option for the diff tools, refusing a negative n.

    Defense in depth behind the schema's minimum (#5861): git accepts a
    negative --unified and prints hunk headers whose line numbers point past
    the change, so a negative count would succeed with a misleading diff.
    """
    if context_lines < 0:
        raise ValueError(f"Invalid context_lines: {context_lines} - must be at least 0")
    return f"--unified={context_lines}"


def git_diff_unstaged(
    repo: git.Repo, context_lines: int = DEFAULT_CONTEXT_LINES
) -> str:
    return _git_text(
        repo, "diff", *_DIFF_FLAGS, _NO_SUBMODULE_STATUS, _unified(context_lines)
    )


def git_diff_staged(repo: git.Repo, context_lines: int = DEFAULT_CONTEXT_LINES) -> str:
    return _git_text(repo, "diff", *_DIFF_FLAGS, _unified(context_lines), "--cached")


def _validate_diff_target(repo: git.Repo, target: str) -> None:
    """Check that a diff target is one revision, or a range of two (#5194).

    Shared by git_diff and git_diff_summary, so both accept the same targets.
    `rev_parse` resolves a single revision, so it rejects `main..feature` and
    `main...feature` as a whole although `git diff` accepts them. The target is
    tried whole first, because one revision may itself contain `..` (the
    commit-message search `:/fix..bug`). Only when that fails is it split at
    its first `..` or `...`, and each endpoint is held to the single-revision
    rules: no leading '-', and it must resolve. An empty endpoint means HEAD,
    as in git; both empty (`..`) is not a range.
    """
    # Defense in depth: reject targets starting with '-' to prevent flag injection,
    # even if a malicious ref with that name exists (e.g. via filesystem manipulation)
    if target.startswith("-"):
        raise FlagInjectionError(f"Invalid target: '{target}' - cannot start with '-'")
    try:
        repo.rev_parse(target)
        return
    except (ODBError, ValueError, KeyError):
        # BadName (an ODBError) for an unknown name; ValueError and KeyError
        # for a spec GitPython cannot apply. Re-raise unless it is a range.
        start = target.find("..")
        if start == -1 or target in ("..", "..."):
            raise
    end = start + 3 if target.startswith("...", start) else start + 2
    for endpoint in (target[:start], target[end:]):
        # The same flag-injection guard the whole target gets above.
        if endpoint.startswith("-"):
            raise FlagInjectionError(
                f"Invalid target: '{target}' - range endpoint '{endpoint}' "
                "cannot start with '-'"
            )
        repo.rev_parse(endpoint or "HEAD")  # BadName names the bad endpoint


def git_diff(
    repo: git.Repo,
    target: str,
    context_lines: int = DEFAULT_CONTEXT_LINES,
    paths: Sequence[str] = (),
) -> str:
    """The patch against `target`, limited to `paths` when any are given (#6023).

    Each path is a file or directory by its literal name, so one git has under
    a name like `[a].txt` or `:x` can be selected, and none of them matches
    more than it spells. Git itself refuses a path outside the working tree.
    It compares the path as written, without following a link, so a tracked
    link that points outside can still be selected and only its own change is
    shown; git_add's check, which resolves the path first, would refuse it.
    """
    # Validates target is a real revision or range: FlagInjectionError for a
    # leading '-', BadName for a name that does not resolve
    _validate_diff_target(repo, target)
    return _git_text(
        repo,
        "diff",
        *_DIFF_FLAGS,
        _NO_SUBMODULE_STATUS,
        _unified(context_lines),
        target,
        # The target is always a revision or range (validated above), so end
        # the revisions here: without "--", git refuses a target that also
        # names a path in the working tree as ambiguous (#5745). It also keeps
        # a path that starts with "-" from being read as an option.
        "--",
        *paths,
        literal_paths=bool(paths),
    )


# git_diff_summary's result (#5835). The models' docstrings and descriptions
# go into the tool's output schema, so they are written for the client.
class FileChange(BaseModel):
    """One changed file and its line counts."""

    path: str = Field(
        description=(
            "The file's path, relative to the repository root. A byte that is "
            "not valid UTF-8 is shown as U+FFFD"
        )
    )
    added: int | None = Field(description="Lines added; null for a binary file")
    deleted: int | None = Field(description="Lines deleted; null for a binary file")
    # Left out of the result, rather than sent as null, for every other file.
    old_path: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Present only for a file Git reports as renamed or copied: the "
            "path it came from"
        ),
    )


class DiffSummary(BaseModel):
    """The files that changed."""

    # The list is a property of an object, because a client from before
    # 2026-07-28 expects `structuredContent` to be an object.
    files: list[FileChange] = Field(
        description="The changed files, in Git's order; empty when nothing changed"
    )


# What git_diff_summary compares, matching the three diff tools in turn.
DiffScope = Literal["unstaged", "staged", "revision"]


def _parse_numstat(output: str) -> list[FileChange]:
    """The records of `git diff --numstat -z`.

    Each is `<added>\\t<deleted>\\t<path>\\0`, or for a rename or a copy
    `<added>\\t<deleted>\\t\\0<old path>\\0<new path>\\0`, with `-` for both
    counts of a binary file. Under `-z` a path is written as it is, never
    quoted, so it may itself hold a tab or a newline: only the first two tabs
    of a record separate fields, and only a NUL ends one.
    """
    files = []
    fields = iter(output.split("\0")[:-1])  # every field ends in a NUL
    for record in fields:
        added, deleted, path = record.split("\t", 2)
        old_path = None
        if not path:
            old_path, path = next(fields), next(fields)
        files.append(
            FileChange(
                path=path,
                added=None if added == "-" else int(added),
                deleted=None if deleted == "-" else int(deleted),
                old_path=old_path,
            )
        )
    return files


def git_diff_summary(repo: git.Repo, scope: DiffScope, target: str = "") -> DiffSummary:
    """The files git_diff_unstaged, git_diff_staged or git_diff would show, with
    their line counts and none of their content (#5835).

    Each scope passes git the options of the tool it matches, so the two agree
    on submodules, targets and errors. A `target` the scope would ignore, or
    one that is missing, is refused rather than resolved to either reading.
    """
    if scope == "revision":
        if not target:
            raise ValueError("scope 'revision' needs a target: a revision or a range")
        _validate_diff_target(repo, target)
        # "--" ends the revisions, as in git_diff (#5745).
        compared = [_NO_SUBMODULE_STATUS, target, "--"]
    else:
        if target:
            raise ValueError(
                f"target '{target}' cannot be used with scope '{scope}': "
                "pass scope 'revision' to compare with it, or omit target"
            )
        compared = ["--cached"] if scope == "staged" else [_NO_SUBMODULE_STATUS]
    output = _git_text(repo, "diff", *_DIFF_FLAGS, "--numstat", "-z", *compared)
    return DiffSummary(files=_parse_numstat(output))


def _has_staged_changes(repo: git.Repo) -> bool:
    """Whether the index holds anything git would record as a commit.

    Mirrors `git commit`, which refuses to create an empty commit unless
    --allow-empty is given, but permits one while a merge is in progress.

    Git compares the index itself, because GitPython cannot read one that
    holds a path that is not valid UTF-8: its diff comes back empty (#6014).
    On an unborn branch git compares with the empty tree. As in `git commit`,
    a submodule's staged commit counts whatever `submodule.<name>.ignore` or
    `diff.ignoreSubmodules` says.
    """
    if (Path(repo.git_dir) / "MERGE_HEAD").exists():
        return True
    try:
        repo.git.diff(*_DIFF_FLAGS, "--ignore-submodules=none", "--cached", "--quiet")
    except git.GitCommandError as e:
        # --quiet exits 1 for a difference, and higher for a failure.
        if e.status == 1:
            return True
        raise
    return False


def _write_index_tree(repo: git.Repo) -> str:
    """Write the index as a tree object, and return the tree's hash.

    The part of GitPython's `index.commit()` that reads the index, done by git
    because GitPython decodes every path in it as strict UTF-8 (#6014).
    Two of its behaviors are kept: `--missing-ok`, since it does not check that
    the objects the index names are there, and no hook runs. Without
    `core.hooksPath` git would run `post-index-change`, because write-tree also
    caches the hashes of the trees it wrote in the index.
    """
    # Git would refuse unmerged entries too, but names their paths as raw
    # bytes; `_git_text` returns them in a form that can reach the client.
    unmerged = _git_text(repo, "ls_files", "--unmerged", "-z")
    if unmerged:
        raise UnmergedEntriesError(unmerged.split("\0", 1)[0])
    return repo.git(c="core.hooksPath=/dev/null").write_tree("--missing-ok")


def _commit_date(repo: git.Repo, role: str) -> str | None:
    """`GIT_<role>_DATE`, as git itself reads it (#5690); None when unset.

    GitPython's `Commit.create_from_tree()` parses these variables with its own
    `parse_date()`, which rejects formats `git commit` accepts (ISO-8601 with
    `Z`, `+02:00` or `-0500` offsets, fractional seconds). `git var` parses
    them with git's own date parser, so every format and every rejection
    matches `git commit`. The `<timestamp> <offset>` it prints is git's
    internal format, which `parse_date()` accepts as the explicit
    `author_date`/`commit_date`. The placeholder name and email only keep
    `git var` from refusing an unset identity; the date is all that is read.
    `role` is `AUTHOR` or `COMMITTER`.
    """
    variable = f"GIT_{role}_DATE"
    # Unset or empty means "now" to git and to GitPython alike.
    if not os.environ.get(variable):
        return None
    try:
        ident = repo.git.var(
            f"GIT_{role}_IDENT",
            env={f"GIT_{role}_NAME": "-", f"GIT_{role}_EMAIL": "-"},
        )
    except git.GitCommandError as e:
        raise ValueError(f"{variable}: {_git_stderr(e)}") from e
    timestamp, offset = ident.rsplit(" ", 2)[1:]
    return f"{timestamp} {offset}"


def git_commit(repo: git.Repo, message: str) -> str:
    git_dir = Path(repo.git_dir)
    merge_head = git_dir / "MERGE_HEAD"
    if merge_head.exists() and (git_dir / "MERGE_AUTOSTASH").exists():
        # `git merge --autostash` stashed local changes that `git commit`
        # reapplies once the merge is concluded. git_commit does not reapply
        # a stash, so it leaves that merge to git rather than strand them.
        raise ValueError(
            "The merge in progress has an autostash (.git/MERGE_AUTOSTASH) "
            "holding local changes that git_commit does not reapply. Nothing "
            "was changed. Conclude the merge with `git commit`, which "
            "reapplies the autostash."
        )
    # A tree is written whatever the index holds, so without this check a
    # caller that forgot to stage gets a hash back for an empty commit and no
    # way to tell it apart from a real one.
    if not _has_staged_changes(repo):
        raise ValueError(
            "No changes staged for commit. Use git_add to stage changes first; "
            "git_status shows what is currently staged."
        )
    author_date = _commit_date(repo, "AUTHOR")
    commit_date = _commit_date(repo, "COMMITTER")
    # None makes HEAD the only parent, or none on an unborn branch. A merge is
    # concluded as `git commit` does: HEAD plus every MERGE_HEAD commit as
    # parents, then the merge state cleared.
    merging = merge_head.exists()
    parents = None
    if merging:
        parents = [repo.head.commit] + [
            repo.commit(sha) for sha in merge_head.read_text().split()
        ]
    # What repo.index.commit(skip_hooks=True) does, except that git writes the
    # tree (#6014). It runs no commit hook; whether git_commit should, as
    # `git commit` does, is a separate decision from #5839.
    commit = git.Commit.create_from_tree(
        repo,
        _write_index_tree(repo),
        message,
        parent_commits=parents,
        head=True,
        author_date=author_date,
        commit_date=commit_date,
    )
    if merging:
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE"):
            (git_dir / name).unlink(missing_ok=True)
    return f"Changes committed successfully with hash {commit.hexsha}"


def _index_entries(repo: git.Repo, files: list[str]) -> str:
    """Mode, blob and stage of the index entries matching the pathspecs."""
    return repo.git.ls_files("--stage", "--", *files)


def git_add(repo: git.Repo, files: list[str]) -> str:
    if not files:
        # `git add --` with no pathspec is a no-op that exits 0.
        raise ValueError(
            "No files provided to stage. Pass one or more paths, "
            "or ['.'] to stage everything."
        )
    if files == ["."]:
        before = _index_entries(repo, files)
        repo.git.add(".")
    else:
        # Defense in depth: validate each path resolves within the repository
        # working tree to prevent path traversal (e.g. '../../etc/passwd' or an
        # absolute path) from staging files outside repository boundaries.
        repo_root = Path(repo.working_dir).resolve()
        for f in files:
            try:
                resolved = (repo_root / f).resolve()
            except (OSError, RuntimeError):
                raise ValueError(f"Invalid path: '{f}'")
            try:
                resolved.relative_to(repo_root)
            except ValueError:
                raise ValueError(f"Path '{f}' is outside the repository '{repo_root}'")
        before = _index_entries(repo, files)
        # Use '--' to prevent files starting with '-' from being interpreted as options
        repo.git.add("--", *files)
    # `git add` exits 0 when it stages nothing (e.g. '.' on a clean tree), so
    # read the outcome back from the index rather than the exit status.
    if _index_entries(repo, files) == before:
        return (
            "No changes were staged: the given paths had nothing new to stage. "
            "git_status shows what is modified or untracked."
        )
    return "Files staged successfully"


def git_reset(repo: git.Repo) -> str:
    # git's own reset rather than GitPython's index.reset(), which rewrites the
    # index and nothing else: a merge, cherry-pick or revert in progress has to
    # end with it, or the next git_commit records a merge of a branch whose
    # changes were just unstaged (#5973). Git also resets an unborn branch,
    # which has no HEAD tree to read back (#5742), by emptying the index. With
    # no arguments there is no revision a file named HEAD could be mistaken for.
    repo.git.reset()
    return "All staged changes reset"


def _day_bound(value: str, time_of_day: str) -> str:
    """A plain `YYYY-MM-DD` date with `time_of_day` added; others unchanged.

    Git fills in the current time of day for a date without a time, so a
    filter on a plain date returned different commits at each hour (#6041).
    The space around a plain date is dropped, because git ignores it too.
    Reading the date stays git's job: it uses the server process's time zone,
    takes a day's length from it across a clock change, and moves a day the
    month does not have into the next month (2025-02-30 is March 2).
    """
    date = value.strip()
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
        return f"{date}T{time_of_day}"
    return value


def git_log(
    repo: git.Repo,
    max_count: int = 10,
    start_timestamp: str | None = None,
    end_timestamp: str | None = None,
) -> list[str]:
    # Defense in depth: reject timestamps starting with '-' to prevent flag injection
    if start_timestamp and start_timestamp.startswith("-"):
        raise ValueError(
            f"Invalid start_timestamp: '{start_timestamp}' - cannot start with '-'"
        )
    if end_timestamp and end_timestamp.startswith("-"):
        raise ValueError(
            f"Invalid end_timestamp: '{end_timestamp}' - cannot start with '-'"
        )

    # Defense in depth: git reads a negative -n as "no limit" and 0 as nothing,
    # so a count below 1 would silently return the wrong set of commits
    if max_count < 1:
        raise ValueError(f"Invalid max_count: {max_count} - must be at least 1")

    kwargs: dict[str, Any] = {"max_count": max_count}
    if start_timestamp:
        kwargs["since"] = _day_bound(start_timestamp, "00:00:00")
    if end_timestamp:
        # Git stores whole seconds and includes the one --until names, so this
        # is the last second of the day.
        kwargs["until"] = _day_bound(end_timestamp, "23:59:59")

    commits = list(repo.iter_commits(**kwargs))
    log = []
    for commit in commits:
        log.append(
            f"Commit: {commit.hexsha}\n"
            f"Author: {commit.author}\n"
            f"Date: {commit.authored_datetime}\n"
            f"Message: {commit.message}\n"
        )
    return log


def git_create_branch(
    repo: git.Repo, branch_name: str, base_branch: str | None = None
) -> str:
    # Defense in depth: reject names starting with '-' to prevent flag injection
    if branch_name.startswith("-"):
        raise FlagInjectionError(
            f"Invalid branch name: '{branch_name}' - cannot start with '-'"
        )
    if base_branch and base_branch.startswith("-"):
        raise FlagInjectionError(
            f"Invalid base branch: '{base_branch}' - cannot start with '-'"
        )
    # GitPython's create_head writes the ref file itself and accepts names
    # `git branch` refuses: a branch "HEAD" would shadow the real HEAD (#5974).
    # So ask git. It exits 0 for "@{-1}" too, but prints the branch that stands
    # for, so a valid name is one git prints back unchanged. create_head takes
    # a leading "refs/heads/" as the ref's own prefix, so check what follows it.
    short_name = branch_name.removeprefix("refs/heads/")
    try:
        valid = repo.git.check_ref_format("--branch", short_name) == short_name
    except (git.GitCommandError, ValueError):
        # ValueError: a NUL character, which cannot be passed to a command.
        valid = False
    if not valid:
        raise ValueError(
            f"Invalid branch name: '{branch_name}' - not a valid git branch name"
        )
    # The base is a reference (a branch, tag or remote-tracking ref) when one
    # has that name, otherwise any commit-ish (a SHA, `HEAD~2`). With no base,
    # it is the current branch, or the current commit on a detached HEAD, where
    # GitPython's `active_branch` would raise TypeError. The reply names the
    # base the branch was created from.
    base: git.SymbolicReference | str
    if base_branch:
        try:
            base = repo.references[base_branch]
            base_label = f"'{base.name}'"
        except IndexError:
            try:
                base = repo.commit(base_branch).hexsha
            except (ODBError, ValueError) as e:
                # BadName for an unknown name, ValueError for an object that
                # is not a commit (a tree, say).
                raise ValueError(
                    f"Unknown base branch or commit: '{base_branch}'"
                ) from e
            base_label = f"commit {base[:7]}"
    elif repo.head.is_detached:
        base = repo.head.commit.hexsha
        base_label = f"commit {base[:7]}"
    else:
        base = repo.active_branch
        base_label = f"'{base.name}'"

    # GitPython's create_head accepts a name that already points at the base
    # commit, so check first rather than report a branch that was not created.
    # Compare names: `in repo.heads` also matches IterableList attributes
    # such as "append". Heads are named without "refs/heads/", so compare the
    # short name (#6043).
    if any(head.name == short_name for head in repo.heads):
        raise ValueError(
            f"Cannot create branch '{branch_name}': refs/heads/{short_name} already exists"
        )
    repo.create_head(branch_name, base)
    return f"Created branch '{branch_name}' from {base_label}"


def git_checkout(repo: git.Repo, branch_name: str) -> str:
    # Defense in depth: reject branch names starting with '-' to prevent flag injection,
    # even if a malicious ref with that name exists (e.g. via filesystem manipulation)
    if branch_name.startswith("-"):
        raise FlagInjectionError(
            f"Invalid branch name: '{branch_name}' - cannot start with '-'"
        )
    # Git resolves the name, not GitPython's `rev_parse`: that one takes a
    # `<sha>-dirty` name for the commit <sha>, which git does not (#5972).
    try:
        repo.git.rev_parse("--verify", "--quiet", branch_name)
    except git.GitCommandError as e:
        raise BadName(branch_name) from e
    # --quiet: the reply below does not use git's output, and without it git
    # also looks inside each checked-out submodule of the new branch for local
    # changes, where the server treats a submodule as one entry.
    # "--": the name is only ever a revision. Without it, git takes a name that
    # is no revision as a path, and overwrites that file's uncommitted changes
    # with the staged copy. With it, git also refuses a revision that is not a
    # commit (a tree or a blob).
    repo.git.checkout("--quiet", branch_name, "--")
    # Any revision is accepted, so branch_name may have been a sha, tag or
    # remote-tracking ref rather than a branch. Report what actually happened instead of
    # claiming a branch switch; a detached HEAD is easy to commit onto by mistake.
    if repo.head.is_detached:
        return f"HEAD is now detached at {repo.head.commit.hexsha[:7]}"
    return f"Switched to branch '{repo.active_branch.name}'"


def _git_stderr(error: git.GitCommandError) -> str:
    """Git's own message from a failed command, without GitPython's framing.

    GitPython formats `stderr` as `\n  stderr: '<message>'`.
    """
    message = str(error.stderr).strip().removeprefix("stderr: '").removesuffix("'")
    return message or str(error)


def _merge_failure(repo: git.Repo, error: git.GitCommandError, what: str) -> str:
    """Why `git merge` failed, after undoing whatever it left behind.

    A merge that stops on conflicts, or fails to write its merge commit,
    leaves MERGE_HEAD and a half-merged index and working tree. The tool
    required a clean tree before merging, so `git merge --abort` restores
    the tracked files and HEAD the call started from. As with `git merge`,
    it cannot restore an ignored file the merge overwrote before it stopped,
    or a replaced submodule's files, and the reply says so. `what` names the
    merge, as "Merge of '<source>' into '<target>'".
    """
    unchanged = "The merge was aborted and the repository is unchanged."
    if not (Path(repo.git_dir) / "MERGE_HEAD").exists():
        # Git refused before changing anything.
        return f"{what} failed. {unchanged} Git reported:\n{_git_stderr(error)}"
    aborted = (
        "The merge was aborted: HEAD and the tracked files are as they were, "
        "but, as with `git merge --abort`, an ignored file the merge "
        "overwrote or a replaced submodule's files are not restored."
    )
    # Through _git_text, so a non-ASCII name prints as written, not as
    # core.quotepath's octal escapes.
    conflicts = _git_text(
        repo, "diff", _NO_SUBMODULE_STATUS, "--name-only", "--diff-filter=U"
    ).splitlines()
    repo.git.merge("--abort")
    if conflicts:
        return (
            f"{what} stopped on conflicts in: {', '.join(conflicts)}. {aborted} "
            "Resolve the conflicts by hand."
        )
    return f"{what} failed. {aborted} Git reported:\n{_git_stderr(error)}"


def git_merge(
    repo: git.Repo,
    source_branch: str,
    fast_forward_only: bool = True,
) -> str:
    """Merge `source_branch` into the current branch, or change nothing.

    Conservative by design (#659): the merge goes into the branch HEAD is on,
    never another, and it starts only from a clean working tree, so a merge
    that stops on conflicts is aborted and the repository is left as it was.
    The conflicts are reported for the caller to resolve by hand. By default
    only a fast-forward is allowed; `fast_forward_only=False` lets git create
    a merge commit when the branches have diverged.
    """
    # Defense in depth: reject sources starting with '-' to prevent flag
    # injection, even if a malicious ref with that name exists.
    if source_branch.startswith("-"):
        raise FlagInjectionError(
            f"Invalid source branch: '{source_branch}' - cannot start with '-'"
        )
    if repo.head.is_detached:
        raise ValueError(
            "HEAD is detached; check out the branch to merge into first (git_checkout)"
        )
    target = repo.active_branch.name
    if not repo.head.is_valid():
        raise ValueError(f"Branch '{target}' has no commits yet; nothing to merge into")
    if (Path(repo.git_dir) / "MERGE_HEAD").exists():
        raise ValueError(
            "A merge is already in progress; conclude it with git_commit first"
        )
    # Not `repo.is_dirty()`, whose `git diff` looks inside submodules: the
    # server treats a submodule as one entry (_NO_SUBMODULE_STATUS). A
    # submodule's local work is therefore invisible here, as it is to `git
    # merge`, which deletes it if the source replaces the submodule.
    if repo.git.status("--porcelain", "--untracked-files=no", _NO_SUBMODULE_STATUS):
        raise ValueError(
            f"Cannot merge into '{target}': the working tree has uncommitted "
            "changes. Commit or discard them first, so a failed merge can be "
            "undone cleanly."
        )
    # Resolves the revision (BadName if unknown) and requires a commit.
    source = repo.commit(source_branch)
    head = repo.head.commit
    if repo.is_ancestor(source, head):
        return f"Already up to date: '{target}' already contains '{source_branch}'"
    fast_forward = repo.is_ancestor(head, source)
    if fast_forward_only and not fast_forward:
        raise ValueError(
            f"Cannot fast-forward '{target}' to '{source_branch}': the branches "
            "have diverged. Nothing was changed. Pass fast_forward_only=false "
            "to create a merge commit."
        )
    # The flags pin the outcome this tool describes, whatever the user's
    # config says (merge.ff, branch.<name>.mergeOptions): --ff/--ff-only
    # choose fast-forwarding, --commit and --no-squash make a merge that
    # succeeds a completed one that moves HEAD, and --no-edit keeps git from
    # opening an editor for the message. --no-gpg-sign and
    # --no-verify-signatures keep the merge from waiting on a signing or
    # verification prompt the model cannot answer, and --no-log keeps the
    # message to the one line below, without a list of the merged commits.
    # --no-overwrite-ignore keeps a fast-forward from replacing an ignored
    # local file (a `.env`, say) that the source tracks, which the clean-tree
    # check cannot see. Git honors it only on a fast-forward: a merge commit
    # overwrites such a file, as `git merge` does (#5845).
    #
    # Git is given the commit validated above, not the name: a name can stand
    # for more than one commit (`git merge FETCH_HEAD` merges every head
    # FETCH_HEAD lists, as an octopus), and only the one checked is merged.
    # With a sha, git's default message would name the sha, so the message
    # names what the caller asked for.
    #
    # The target branch's own `branch.<name>.mergeOptions` is emptied for the
    # merge: git reads it as command-line options before these, so a `-s`
    # there would add a strategy to try (`ours`, say, which keeps none of the
    # source's changes), whose result the description above does not cover.
    #
    # A path git refuses to write (a tree entry `..` or `.git`) is git's to
    # refuse: it stops before changing anything, and its error is reported.
    mode = "--ff-only" if fast_forward_only else "--ff"
    what = f"Merge of '{source_branch}' into '{target}'"
    try:
        # The setting is for this command only, through GIT_CONFIG_COUNT
        # after the entries `configure_repo` set, so a branch name may hold
        # any character (`git -c` splits at the first `=`).
        repo.git.merge(
            mode,
            "--commit",
            "--no-squash",
            "--no-edit",
            "--no-gpg-sign",
            "--no-verify-signatures",
            "--no-log",
            "--no-overwrite-ignore",
            "-m",
            f"Merge '{source_branch}' into '{target}'",
            source.hexsha,
            env=_config_env(
                [(f"branch.{target}.mergeOptions", "")],
                base=int(repo.git.environment().get("GIT_CONFIG_COUNT", "0")),
            ),
        )
    except git.GitCommandError as e:
        raise ValueError(_merge_failure(repo, e, what)) from e
    merged = repo.head.commit
    if fast_forward:
        return f"Fast-forwarded '{target}' to '{source_branch}' ({merged.hexsha[:7]})"
    return (
        f"Merged '{source_branch}' into '{target}' with merge commit "
        f"{merged.hexsha[:7]}"
    )


def _is_gitlink(obj: git.Object) -> bool:
    """Whether a path resolved to a submodule's entry, a commit of another
    repository. GitPython gives a Submodule for one found in a tree, and a
    Blob with a gitlink's mode for one found in the index (`:<path>`). A Blob
    looked up by its id alone has no mode, and raises when asked for it."""
    return isinstance(obj, git.Submodule) or (
        isinstance(obj, git.Blob)
        and getattr(obj, "mode", None) == git.Submodule.k_default_mode
    )


def _resolve_show_revision(repo: git.Repo, revision: str) -> git.Object:
    """Resolve git_show's revision, taking `<rev>:<path>` paths as git does.

    GitPython's `rev_parse` walks a `<rev>:<path>` path one name at a time, so
    it refuses forms git accepts (#5863): a trailing slash (`HEAD:sub/`, as
    git_show's own tree listing prints a directory) and a path relative to
    the working tree's root (`HEAD:./`, `HEAD:./README.md`). When it refuses
    a spec with a path, git's own rev-parse resolves it to an object id
    instead, so git_show accepts exactly the paths git does. A spec git
    refuses too raises GitPython's original error.

    A submodule's path is looked for first, in the same two forms: git gives
    only the SHA it records, which says nothing of being a submodule's, and
    refuses the trailing slash (#6022).
    """
    try:
        return repo.rev_parse(revision)
    except (ODBError, ValueError, KeyError) as error:
        # BadName (an ODBError) for an unknown name; KeyError for a path not
        # in the tree; ValueError for a spec GitPython cannot apply.
        if ":" not in revision:
            raise
        rev, _, path = revision.partition(":")
        with suppress(ODBError, ValueError, KeyError):
            entry = repo.rev_parse(f"{rev}:{posixpath.normpath(path)}")
            if _is_gitlink(entry):
                return entry
        try:
            # The caller already refused a leading '-', so the spec cannot be
            # read as an option.
            sha = repo.git.rev_parse("--verify", "--quiet", revision)
        except git.GitCommandError:
            raise error from None
        obj = repo.rev_parse(sha)
        if isinstance(obj, git.Tree):
            # A tree looked up by id carries no path, which GitPython needs
            # to list its entries; git_show prints only their names.
            return git.Tree(repo, obj.binsha, path="")
        return obj


def _parents(repo: git.Repo, commit: git.Commit) -> tuple[list[str], str]:
    """A commit's parents as git sees them: their full SHAs, and the
    abbreviated ones `git show` prints on its `Merge:` line.

    Git is asked, not `commit.parents`, for two reasons. It alone abbreviates
    as `git show` does (`core.abbrev`, and longer where a prefix is
    ambiguous). And at the edge of a shallow clone the commit still names
    parents that were never fetched; git treats it as having none.
    """
    # rev-list prints a `commit <sha>` line above the format's own.
    line = repo.git.rev_list("--no-walk", "--format=%P:%p", commit.hexsha)
    full, _, short = line.splitlines()[-1].partition(":")
    return full.split(), short


def git_show(repo: git.Repo, revision: str) -> str:
    # Defense in depth: reject revisions starting with '-' to prevent flag injection,
    # even if a malicious ref with that name exists (e.g. via filesystem manipulation)
    if revision.startswith("-"):
        raise FlagInjectionError(
            f"Invalid revision: '{revision}' - cannot start with '-'"
        )
    obj = _resolve_show_revision(repo, revision)
    if _is_gitlink(obj):
        # Never looked up here, even when this repository happens to hold a
        # commit with that SHA: it would read as this repository's own.
        raise ValueError(
            f"'{revision}' is a submodule (gitlink), not a file or directory: it "
            f"records commit {obj.hexsha} of the submodule's own repository, "
            "which git_show does not read"
        )
    if isinstance(obj, git.Blob):
        return obj.data_stream.read().decode("utf-8", errors="replace")
    if isinstance(obj, git.Tree):
        # The name comes from the path: a Submodule's `name` is the one its
        # configuration gives it, and raises when there is none (#6022).
        return "\n".join(
            posixpath.basename(item.path) + ("/" if isinstance(item, git.Tree) else "")
            for item in obj
        )
    commit = repo.commit(revision)
    message = commit.message
    if isinstance(message, bytes):  # pragma: no cover
        # GitPython already decodes the message, falling back to errors="replace".
        message = message.decode("utf-8", errors="replace")
    # The header follows `git show --date=iso`: the sha, `Name <email>`, an
    # ISO date, and the message indented by four spaces. A merge commit names
    # its parents under the sha.
    parents, short_parents = _parents(repo, commit)
    is_merge = len(parents) > 1
    output = [
        f"commit {commit.hexsha}\n"
        + (f"Merge: {short_parents}\n" if is_merge else "")
        + f"Author: {commit.author.name} <{commit.author.email}>\n"
        f"Date:   {commit.authored_datetime.strftime('%Y-%m-%d %H:%M:%S %z')}\n"
        "\n" + "".join(f"    {line}\n" for line in message.rstrip("\n").split("\n"))
    ]
    if is_merge:
        # A diff against the first parent would present everything the merge
        # brought in as its own change (#6026). Show git's combined diff, as
        # `git show` does: only the hunks that differ from every parent (a
        # resolved conflict, an edit made while merging, or edits from two
        # parents that git merged close together), so usually nothing for a
        # clean merge. diff-tree ignores the display settings (color, prefixes)
        # `git show` would take from the configuration.
        combined = _git_text(
            repo,
            "diff_tree",
            "--cc",
            "-M",
            "--no-commit-id",
            *_DIFF_FLAGS,
            commit.hexsha,
        )
        # GitPython drops the output's last newline.
        output.append(f"\n{combined}\n" if combined else "\n")
        return "".join(output)
    if parents:
        diff = repo.commit(parents[0]).diff(commit, create_patch=True)
    else:
        diff = commit.diff(git.NULL_TREE, create_patch=True)
    for d in diff:
        # git prints /dev/null for the missing side of an added or deleted file,
        # and prefixes an existing side with a/ or b/, which `git apply` and
        # `patch -p1` strip as the first path component.
        a_path = "/dev/null" if d.new_file or d.a_path is None else f"a/{d.a_path}"
        b_path = "/dev/null" if d.deleted_file or d.b_path is None else f"b/{d.b_path}"
        output.append(f"\n--- {a_path}\n+++ {b_path}\n")
        if d.diff is None:
            continue  # pragma: no cover  # with create_patch=True GitPython always assigns the patch as bytes
        if isinstance(d.diff, bytes):
            # A non-UTF-8 file (Latin-1, say) must not fail the whole call.
            output.append(d.diff.decode("utf-8", errors="replace"))
        else:  # pragma: no cover  # with create_patch=True GitPython always assigns the patch as bytes
            output.append(d.diff)
    return "".join(output)


# Each `--repository` root as it was when its server was created: the path it
# resolved to, and the identity (device, inode) of the directory there. Keyed
# by the configured path. Resolving the configured path again on each call
# would follow the root renamed away and a link, or another directory, put in
# its place, and serve whatever repository then sits there.
_ROOTS: dict[Path, tuple[Path, tuple[int, int]]] = {}


def record_root(allowed_repository: Path) -> Path:
    """Fix the `--repository` root: resolve it and record its identity."""
    resolved = allowed_repository.resolve()
    st = os.stat(resolved)
    _ROOTS[allowed_repository] = (resolved, (st.st_dev, st.st_ino))
    return resolved


def fixed_root(allowed_repository: Path) -> Path:
    """The `--repository` root as fixed at startup, still the same directory.

    Raises ValueError when the path the root resolved to is no longer the
    directory that was there (a link now, or another directory), so that a
    call made after the root was replaced does not reach what replaced it. A
    replacement that races a call already past this check is not caught: the
    call goes on to use the path by name. A root not yet recorded (a check called
    with no server created) is recorded now.
    """
    if allowed_repository not in _ROOTS:
        return record_root(allowed_repository)
    resolved, identity = _ROOTS[allowed_repository]
    try:
        st = os.lstat(resolved)
        same = not stat.S_ISLNK(st.st_mode) and (st.st_dev, st.st_ino) == identity
    except OSError:
        same = False
    if not same:
        raise ValueError(
            f"The allowed repository '{resolved}' is no longer the directory "
            "the server started with; restart the server to use the directory "
            "now at this path"
        )
    return resolved


def validate_repo_path(repo_path: Path, allowed_repository: Path | None) -> Path:
    """Validate that repo_path is within the allowed repository path, and
    return the path to open.

    `allowed_repository` is the repository root `--repository` resolved to at
    startup. When it is None (the server was started without `--repository`),
    no restriction is configured and this check passes for every path, so a
    tool call may reach any repository the server process can reach, and
    `repo_path` is returned as given. Otherwise the resolved path that was
    checked is returned, and is what must be opened: GitPython normalizes a
    `..` lexically, so `<root>/link/../x`, with `link` a symbolic link
    deeper into the root, would otherwise be checked as one directory and
    opened as another, outside the root.
    """
    if allowed_repository is None:
        return repo_path  # No restriction configured

    # The root as fixed at startup, never the configured path resolved again.
    resolved_allowed = fixed_root(allowed_repository)
    # Resolve repo_path to handle symlinks and relative paths
    try:
        resolved_repo = repo_path.resolve()
    except (OSError, RuntimeError):
        raise ValueError(f"Invalid path: {repo_path}")

    # Check if repo_path is the same as or a subdirectory of allowed_repository
    try:
        resolved_repo.relative_to(resolved_allowed)
    except ValueError:
        raise ValueError(
            f"Repository path '{repo_path}' is outside the allowed repository '{allowed_repository}'"
        )
    return resolved_repo


def git_branch(
    repo: git.Repo,
    branch_type: str,
    contains: str | None = None,
    not_contains: str | None = None,
) -> str:
    # Defense in depth: reject values starting with '-' to prevent flag injection
    if contains and contains.startswith("-"):
        raise FlagInjectionError(
            f"Invalid contains value: '{contains}' - cannot start with '-'"
        )
    if not_contains and not_contains.startswith("-"):
        raise FlagInjectionError(
            f"Invalid not_contains value: '{not_contains}' - cannot start with '-'"
        )

    # `git branch` decorates its listing for a terminal: `* ` on the branch
    # checked out here, `+ ` on one checked out in a linked worktree, ANSI
    # color under `color.branch=always`, and a `(HEAD detached at ...)` entry
    # that is no ref at all. None of that resolves as a revision, so a name a
    # client kept from this tool failed in git_checkout, git_diff, git_show and
    # git_merge (#5641). `for-each-ref` prints the full ref name and nothing
    # else, and takes the same --contains / --no-contains filters; each name
    # is shortened the way `git branch` shortens it (`main`, `origin/main` for
    # 'remote', `remotes/origin/main` for 'all'), so every line is one bare,
    # unambiguous revision. A remote's symbolic HEAD is listed as
    # `origin/HEAD`, which resolves to the branch it points at.
    match branch_type:
        case "local":
            namespaces = (("refs/heads/", "refs/heads/"),)
        case "remote":
            namespaces = (("refs/remotes/", "refs/remotes/"),)
        case "all":
            namespaces = (("refs/heads/", "refs/heads/"), ("refs/remotes/", "refs/"))
        case _:
            raise ValueError(f"Invalid branch type: {branch_type}")

    filters: list[str] = []
    if contains is not None:
        filters += ["--contains", contains]
    if not_contains is not None:
        filters += ["--no-contains", not_contains]

    names: list[str] = []
    for pattern, prefix in namespaces:
        refs = repo.git.for_each_ref("--format=%(refname)", *filters, pattern)
        # Split on git's own LF only: str.splitlines() also breaks on U+2028,
        # U+0085 and other separators a ref name may legally contain.
        names += [ref.removeprefix(prefix) for ref in refs.split("\n") if ref]
    return "\n".join(names)


# A URL with an authority part, `scheme://...`; anything else (an scp-like
# address, a local path) is not a URL and carries no userinfo or query.
_URL_SCHEME = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://")

# The userinfo of a URL's authority (what follows `scheme://` or `//`):
# everything up to the last '@' before the first '/', which is where git itself
# stops reading it. Used with `.match(url, pos)`, which anchors at `pos`, so
# the pattern has no `^` (which would anchor at the start of the string).
_USERINFO = re.compile(r"(?P<userinfo>[^/]*)@")

# An explicit remote-helper address, `<transport>::<address>`
# (`https::https://user:token@host/...`, gitremote-helpers(7)). The address
# after the `::` is whatever the helper reads: a URL for most, but a command
# line for `ext::` and anything at all for a third-party helper, so only an
# address that is a URL (or another helper address) can be redacted in part.
# The transport is matched as git's `transport_get` reads it (through
# `is_urlschemechar`): `[A-Za-z0-9][A-Za-z0-9+.-]*`, looser than a URL scheme,
# or empty (`::<address>` runs `git-remote-`).
_REMOTE_HELPER = re.compile(r"^(?P<transport>(?:[A-Za-z0-9][A-Za-z0-9+.-]*)?)::")

# A scheme-relative address, `//[userinfo@]host...`. git reads it as a local
# path, but it reads like a URL with no scheme, and is redacted like one.
_SCHEME_RELATIVE = "//"

# A scheme followed by `://` anywhere in a value. A value holding one that
# `_URL_SCHEME` does not find at its start (after a space or a tab, say) holds
# a URL that cannot be split from what precedes it.
_EMBEDDED_URL = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")

# What follows `<name>\t` on a line of `git remote -v`: `<url> (fetch|push)`,
# and on a partial clone's fetch line the promisor filter after it
# (` [blob:none]`). `.` matches everything but '\n', so a URL holding another
# line separator (U+2028, say) stays whole. The name is not matched here: it
# may hold a tab itself, so it is taken from the configured names instead.
_REMOTE_ENTRY = re.compile(
    r"^(?P<url>.*) \((?P<direction>fetch|push)\)(?P<filter> \[.*\])?$"
)

# Schemes whose username is an account name rather than a secret, so it is kept
# (`ssh://git@host/...`) and only a password after it is redacted.
_SSH_SCHEMES = frozenset({"ssh", "git+ssh", "ssh+git"})

REDACTED = "<redacted>"


def _redact_query_and_fragment(rest: str) -> str:
    """`rest` (a URL after its userinfo) with query values and fragment redacted.

    A credential can ride in a query parameter (`?private_token=...`) or the
    fragment as easily as in the userinfo (#5508). Every query value is
    redacted, not only those with credential-like names, since no list of names
    is complete; the names stay, so the URL still reads as what it is. A
    parameter with no `=` (`?<token>`) is redacted whole, and so is a non-empty
    fragment. The fragment starts at the first '#', which also ends the query.
    """
    rest, hash_mark, fragment = rest.partition("#")
    rest, question_mark, query = rest.partition("?")
    if question_mark:
        params = []
        for param in query.split("&"):
            name, equals, _ = param.partition("=")
            if equals:
                params.append(f"{name}={REDACTED}")
            else:
                params.append(REDACTED if param else param)
        rest += "?" + "&".join(params)
    if hash_mark:
        rest += "#" + (REDACTED if fragment else "")
    return rest


def redact_url(url: str) -> str:
    """`url` with any credential in it replaced by `<redacted>` (#1611, #5508).

    A remote URL can carry a credential (`https://user:token@host/...`), and
    the tool's output goes to the model, so it must not echo one. Over HTTP(S)
    and every other scheme a token is as often the username as the password
    (`https://<token>@github.com/...`), so the whole userinfo is redacted. An
    SSH username names the account and authenticates nothing, so it stays,
    with only a password after it redacted. Query values and the fragment are
    redacted too (`_redact_query_and_fragment`), except in a `file://` URL,
    where '?' and '#' are characters of a local file name. A path segment is
    kept: a token there cannot be told apart from a repository name. A URL
    whose userinfo would hold a '?' or '#' cannot be split safely and is
    shown as `scheme://<redacted>`. A remote-helper address
    (`<transport>::<address>`) has its address redacted as a URL when it is
    one (`scheme://...` with no whitespace) or as a helper address when it is
    one; any other address, such as the command line of `ext::sh -c '...'`
    or a local path, may carry a credential in a form no rule can find, so it
    is withheld whole as `<transport>::<redacted>`. A value holding `scheme://`
    anywhere but at its start (` https://...`) cannot be split safely either,
    and is withheld whole. A scheme-relative address (`//user:token@host/...`)
    is redacted like a URL with no scheme (`//<redacted>@host/...`, query
    values and fragment too, `//<redacted>` when ambiguous). An scp-like address
    (`git@host:path`) or a local path is not a URL and is returned as is.
    """
    helper = _REMOTE_HELPER.match(url)
    if helper is not None:
        address = url[helper.end() :]
        if _REMOTE_HELPER.match(address) is not None or (
            _URL_SCHEME.match(address) is not None
            and not any(c.isspace() for c in address)
        ):
            return url[: helper.end()] + redact_url(address)
        return url[: helper.end()] + (REDACTED if address else "")
    authority = _URL_SCHEME.match(url)
    if authority is not None:
        scheme, prefix = authority["scheme"], url[: authority.end()]
    elif _EMBEDDED_URL.search(url):
        return REDACTED
    elif url.startswith(_SCHEME_RELATIVE):
        scheme, prefix = "", _SCHEME_RELATIVE
    else:
        return url
    match = _USERINFO.match(url, len(prefix))
    if match is None:
        head, rest = prefix, url[len(prefix) :]
    else:
        userinfo = match["userinfo"]
        if "?" in userinfo or "#" in userinfo:
            # Ambiguous: the '?' or '#' may be in a password or may start a
            # query or fragment holding an '@' (`https://host?t=a@SECRET`), so
            # no split of it is safe. Only the scheme is shown.
            return f"{prefix}{REDACTED}"
        if scheme.lower() in _SSH_SCHEMES:
            user, has_password, _ = userinfo.partition(":")
            kept = f"{user}:{REDACTED}" if has_password else user
        else:
            kept = REDACTED
        head, rest = f"{prefix}{kept}@", url[match.end() :]
    if scheme.lower() == "file":
        return head + rest
    return head + _redact_query_and_fragment(rest)


# The start of a URL inside free text, such as git's stderr in an error
# message: a scheme and `://`, after an optional remote-helper `<transport>::`,
# or the `//` of a scheme-relative address where a word or a quote opens.
_URL_START_IN_TEXT = re.compile(
    r"(?:[A-Za-z0-9][A-Za-z0-9+.-]*::)?[A-Za-z][A-Za-z0-9+.-]*://"
    r"|(?<![^\s'\"])//"
)


def redact_urls_in(text: str) -> str:
    """`text` with any credential in a URL it quotes redacted.

    A failed git command's message can quote the remote URL it used: a
    partial clone's lazy fetch from its promisor remote, failing, reports
    `could not read Password for 'https://<token>@host'` or
    `unable to access 'https://host/r.git?private_token=<token>/'`. Error
    messages go to the model as surely as `git_remote`'s output does, so
    they get the same redaction.

    Where the URL ends is not guessed at: git quotes it raw, so a token in it
    may hold whitespace, a newline or a quote. Everything from the URL's start
    to the end of `text` is handed to `redact_url` as one URL. Text after a
    URL with no credential, or with one only in its userinfo, survives that;
    from a query or a fragment on, everything is withheld, parameter names
    included, since a name cannot be told from a bare `?<token>` once the
    text after it runs on. When a second `//` follows, what belongs to which
    URL is a guess too, so any sign of a credential withholds everything after
    the first one.
    """
    start = _URL_START_IN_TEXT.search(text)
    if start is None:
        return text
    before, url = text[: start.start()], text[start.start() :]
    if "//" in text[start.end() :]:
        if any(sign in url for sign in "@?#"):
            return before + start[0] + REDACTED
        return text
    # `redact_url` has already redacted the userinfo (or withheld a URL whose
    # userinfo holds a '?' or '#'), so the first '?' or '#' left in what it
    # returns starts the query or the fragment.
    redacted = redact_url(url)
    marks = [i for i in (redacted.find("?"), redacted.find("#")) if i >= 0]
    if marks:
        cut = min(marks) + 1
        redacted = redacted[:cut] + REDACTED
    return before + redacted


# The config keys that make a remote a promisor, one a lazy fetch uses.
_PROMISOR_KEYS = (
    r"^(remote\..*\.(promisor|partialclonefilter)|extensions\.partialclone)$"
)


def _lazy_fetch_urls(repo: git.Repo) -> list[str]:
    """The URL git resolves for each remote a lazy fetch in `repo` can use.

    A promisor remote's name, or `extensions.partialClone`, can itself be a
    URL, which no other key holds, so git is asked what each one resolves to.
    `ls-remote --get-url` answers for any name, prints the one URL a fetch
    uses, and contacts nothing, so GitPython's refusal of a `<transport>::`
    argument is lifted.
    `with_exceptions=False`, since this runs while an error is being reported.
    """
    entries = repo.git.config(
        "-z", "--get-regexp", _PROMISOR_KEYS, with_exceptions=False
    )
    names: set[str] = set()
    for entry in filter(None, entries.split("\0")):
        key, _, value = entry.partition("\n")
        if key.startswith("remote."):
            names.add(key[len("remote.") : key.rindex(".")])
        else:
            names.add(value)
    return [
        str(
            repo.git.ls_remote(
                "--get-url",
                "--",
                name,
                with_exceptions=False,
                allow_unsafe_protocols=True,
            )
        )
        for name in sorted(filter(None, names))
    ]


def _legacy_remote_urls(repo: git.Repo) -> list[str]:
    """Every fetch and push URL of the remotes in `.git/remotes/<name>` and
    `.git/branches/<name>` files, as git resolves it.

    `git config` does not read these files and `git remote` does not list
    them, but a hook or filter that git runs can still use one. Few
    repositories have any, so asking git about each costs nothing in most. The
    files are read line by line, so no URL in them holds a newline.
    """
    names: set[str] = set()
    for directory in ("remotes", "branches"):
        try:
            names.update(os.listdir(Path(repo.common_dir) / directory))
        except OSError:
            continue
    urls: list[str] = []
    for name in sorted(names):
        for direction in ((), ("--push",)):
            found = repo.git.remote(
                "get-url", "--all", *direction, "--", name, with_exceptions=False
            )
            urls.extend(found.split("\n"))
    return urls


# The config keys that name the remote to use, each of which can hold a URL in
# place of a name (`git push -u <url>` writes one).
_REMOTE_NAME_KEYS = r"^(branch\..*\.(remote|pushremote)|remote\.pushdefault)$"


def _configured_urls(repo: git.Repo) -> list[str]:
    """Every URL the configuration can give a remote, raw and rewritten.

    A hook or filter that git runs can fetch from or push to any remote, and
    its stderr is in the error when it fails. So this holds each remote's `url`
    and `pushurl`, each value that can be a URL in place of a remote's name
    (`_REMOTE_NAME_KEYS`), each `insteadOf` and `pushInsteadOf` base, and each URL
    joined with every base whose prefix it starts with. git uses only the
    longest prefix, but one address too many hides nothing it should not. They
    are joined here, from NUL-separated values, because `git remote -v` prints
    them in lines and columns that a newline or a tab in a URL breaks.
    """
    entries = repo.git.config(
        "-z",
        "--get-regexp",
        f"{_REMOTE_URL_KEYS}|{_REMOTE_NAME_KEYS}",
        with_exceptions=False,
    )
    urls: list[str] = []
    rewrites: list[tuple[str, str]] = []
    for entry in filter(None, entries.split("\0")):
        key, _, value = entry.partition("\n")
        if key.startswith("url."):
            rewrites.append((key[len("url.") : key.rindex(".")], value))
        else:
            urls.append(value)
    joined = [
        base + url[len(prefix) :]
        for url in urls
        for base, prefix in rewrites
        if url.startswith(prefix)
    ]
    return urls + [base for base, _ in rewrites] + joined


def _withheld_helper_addresses(repos: Sequence[git.Repo]) -> list[str]:
    """The remote-helper addresses `git_remote` withholds whole, in `repos`.

    `git_remote` shows `<transport>::<address>` as `<transport>::<redacted>`
    when the address is no URL it can redact (`http::<token>@host/r.git`, or
    an `ext::` command line). git quotes such an address without its
    `<transport>::` (`url has no scheme: <token>@host/r.git`), so nothing in
    the text marks it as a URL. So the address is taken from every URL a
    remote can have (`_configured_urls`, `_legacy_remote_urls`,
    `_lazy_fetch_urls`), and found in the text literally, whatever git's
    wording or locale. Longest first, so one address inside another is never
    left half shown.
    """
    addresses: set[str] = set()
    for repo in repos:
        for url in (
            *_configured_urls(repo),
            *_legacy_remote_urls(repo),
            *_lazy_fetch_urls(repo),
        ):
            helper = _REMOTE_HELPER.match(url)
            if helper is None:
                continue
            address = url[helper.end() :]
            if address and redact_url(url) == url[: helper.end()] + REDACTED:
                addresses.add(address)
    return sorted(addresses, key=len, reverse=True)


def redact_error(message: str) -> str:
    """An error message as it may reach the client: every URL in it redacted
    (`redact_urls_in`), then every remote-helper address the call's
    repositories withhold (`_withheld_helper_addresses`) replaced.

    In that order: an address can be as short as `/` or `http`, and replaced
    first it could split a URL's `://`, so the URL pass would no longer find
    the URL, or the credential in it. Replaced after, it can only take more
    out of what is left. A very short address does garble the message, which
    a nonsense remote such as `foo::e` earns; no length below which an address
    could be skipped is short enough that no token is.
    """
    message = redact_urls_in(message)
    for address in _withheld_helper_addresses(_OPENED.get() or []):
        message = message.replace(address, REDACTED)
    return message


# The config values `git remote -v` builds its URLs from: each remote's
# `url` and `pushurl`, and the `insteadOf` / `pushInsteadOf` rewrites.
_REMOTE_URL_KEYS = r"^(remote\..*\.(url|pushurl)|url\..*\.(insteadof|pushinsteadof))$"


def _remote_url_has_newline(repo: git.Repo) -> bool:
    """Whether a value `git remote -v` prints from holds a newline.

    Such a URL is split across lines of `git remote -v`, and a fragment can
    look like a whole line (`https://alice:SECRET (fetch)`) with its
    credential's `@` on the next one, so no line parser can redact it. Read
    the raw values NUL-separated (`-z`: `<key>\\n<value>\\0`), where a newline
    cannot hide. `with_exceptions=False` because `--get-regexp` exits 1 when
    nothing matches; a real failure leaves the output empty, and the
    `git remote -v` that follows reports it.
    """
    entries = repo.git.config(
        "-z", "--get-regexp", _REMOTE_URL_KEYS, with_exceptions=False
    )
    return any("\n" in entry.partition("\n")[2] for entry in entries.split("\0"))


def git_remote(repo: git.Repo) -> str:
    """The repository's remotes with their fetch and push URLs, as `git remote -v`.

    Each line is `<name>\\t<url> (fetch|push)`, a partial clone's fetch line
    followed by its promisor filter (` [blob:none]`); the URL goes through
    `redact_url` so no credential reaches the client. Lines are split on
    '\\n' alone, the only separator git prints, not on every separator
    `str.splitlines` knows, which would cut a URL holding U+2028 in two. A
    URL holding a newline itself is refused (`_remote_url_has_newline`).

    A remote name may hold a tab, so the tab that ends it is not the first one
    on the line. Each line's name is the longest configured name (from
    `git remote`, one per line: git allows no newline in a name) that the line
    starts with, followed by a tab. Whatever a shorter name would have left in
    the URL column is then left to `redact_url`, which withholds a value with
    a URL that does not start it.
    """
    if _remote_url_has_newline(repo):
        raise ValueError(
            "A configured remote URL contains a newline, so the remotes cannot "
            "be listed without risking a credential in it; git refuses such "
            "URLs as well"
        )
    names = sorted(
        filter(None, _git_text(repo, "remote").split("\n")), key=len, reverse=True
    )
    output = _git_text(repo, "remote", "-v").rstrip("\n")
    if not output:
        return "No remotes configured"
    lines = []
    for line in output.split("\n"):
        name = next((n for n in names if line.startswith(n + "\t")), None)
        match = None if name is None else _REMOTE_ENTRY.match(line[len(name) + 1 :])
        if name is None or match is None:
            # Not a line in the shape `git remote -v` prints (a URL holding a
            # newline, say, or a name not configured): it cannot be parsed,
            # so none of it is returned.
            lines.append(REDACTED)
            continue
        url = redact_url(match["url"])
        lines.append(f"{name}\t{url} ({match['direction']}){match['filter'] or ''}")
    return "\n".join(lines)


# The failures a tool reports to the model as a `ToolError`, each with the
# message it was raised with: the guards' `ValueError`s and
# `FlagInjectionError`s, git and GitPython errors (`GitError`: a failed
# command, a missing or invalid repository), gitdb's lookup errors (`ODBError`:
# `BadName` for an unknown revision, `BadObject`), and the builtins GitPython
# raises for a failed lookup: `KeyError` for a path not in a tree, `IndexError`
# for a missing ref in `repo.references[...]`, `OSError` for an unreadable
# path. A detached HEAD is checked before `active_branch` (whose TypeError
# would otherwise be a crash), so TypeError stays a crash, as a bug should.
# Anything else escapes as a crash, which the SDK reports only as
# "Error executing tool <name>", logging the traceback.
ANTICIPATED_ERRORS = (
    ValueError,
    KeyError,
    IndexError,
    OSError,
    git.GitError,
    ODBError,
)


@contextmanager
def reported_to_model() -> Iterator[None]:
    """Turn an anticipated failure into a `ToolError` with the same message,
    any credential in it redacted (`redact_error`)."""
    try:
        yield
    except ANTICIPATED_ERRORS as e:
        raise ToolError(redact_error(str(e))) from e


_P = ParamSpec("_P")
_R = TypeVar("_R")


# `MCPServer` runs a synchronous tool in a worker thread, so two calls can
# overlap. A git operation is a check followed by a change (staged changes,
# then the commit), and the index is shared, so one call at a time: the lock
# keeps the serial behavior the server had when tools ran on the event loop.
_GIT_LOCK = threading.Lock()


# The repositories the running tool call opened (`open_repo`), closed when
# the call ends. GitPython keeps `git cat-file` processes running for a
# repository it has read objects from, with their working directory inside
# it, until the repository is closed: left open, they outlive the call, and
# on Windows they keep the directory from being renamed or removed.
_OPENED: ContextVar[list[git.Repo] | None] = ContextVar("_OPENED", default=None)


def reports_failures(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Run a tool function alone, inside `reported_to_model()`, and close the
    repositories it opened when it returns.

    `wraps` keeps the signature, which is what `MCPServer` reads to build the
    tool's input schema, and its output schema when it returns a model.
    """

    @wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        opened: list[git.Repo] = []
        token = _OPENED.set(opened)
        try:
            with _GIT_LOCK, reported_to_model():
                return fn(*args, **kwargs)
        finally:
            _OPENED.reset(token)
            for repo in opened:
                repo.close()

    return wrapper


READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def writes(*, destructive: bool, idempotent: bool) -> ToolAnnotations:
    return ToolAnnotations(
        read_only_hint=False,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=False,
    )


TIMESTAMP_FORMATS = (
    "Accepts: ISO 8601 format (e.g., '2024-01-15T14:30:25'), relative dates "
    "(e.g., '2 weeks ago', 'yesterday'), or absolute dates (e.g., '2024-01-15', "
    "'Jan 15 2024'). Without a time, any form but YYYY-MM-DD means the current "
    "time of day on that date."
)


class GitPrompts(str, Enum):
    COMMIT_MESSAGE = "git_commit_message"
    SUMMARIZE_CHANGES = "git_summarize_changes"


def _fenced(text: str, info: str = "diff") -> str:
    """`text` in a Markdown code fence longer than any backtick run inside it.

    A diff can itself hold a ``` line (a Markdown file's code block), which
    would close a fixed three-backtick fence early.
    """
    # One pass for the longest run: growing the fence and searching again for
    # each extra backtick is quadratic in a long run, under the git lock.
    longest = run = 0
    for char in text:
        run = run + 1 if char == "`" else 0
        longest = max(longest, run)
    fence = "`" * max(3, longest + 1)
    body = text.rstrip("\n")
    return f"{fence}{info}\n{body}\n{fence}"


def commit_message_prompt(repo: git.Repo) -> str:
    """The git_commit_message prompt's text: the staged diff and the request."""
    diff = git_diff_staged(repo)
    if not diff.strip():
        return (
            "There are no staged changes in this repository, so there is nothing "
            "to write a commit message for. Tell the user to stage changes first "
            "(git_add); git_status shows what is modified or untracked."
        )
    return (
        "Write a commit message for the staged changes below. Start with an "
        "imperative subject line of at most 72 characters, then a blank line and "
        "a short body explaining what changed and why, only if the subject alone "
        "does not say enough. Follow the repository's existing convention if "
        "its history shows one (git_log).\n\n"
        f"Staged changes:\n{_fenced(diff)}"
    )


def summarize_changes_prompt(repo: git.Repo, target: str | None = None) -> str:
    """The git_summarize_changes prompt's text: the changes and the request."""
    if target:
        # git_diff applies the flag-injection guard and resolves the target.
        diff = git_diff(repo, target)
        scope = f"compared with `{target}`"
        changes = f"Diff against {target}:\n{_fenced(diff)}" if diff.strip() else ""
    else:
        staged = git_diff_staged(repo)
        unstaged = git_diff_unstaged(repo)
        scope = "in the working tree"
        parts = [f"Status:\n{_fenced(git_status(repo), 'text')}"]
        if staged.strip():
            parts.append(f"Staged changes:\n{_fenced(staged)}")
        if unstaged.strip():
            parts.append(f"Unstaged changes:\n{_fenced(unstaged)}")
        # The porcelain status is empty only on a clean tree; an untracked file
        # alone leaves both diffs empty but is still a change to summarize.
        clean = not repo.git.status("--porcelain", _NO_SUBMODULE_STATUS).strip()
        changes = "" if clean else "\n\n".join(parts)
    if not changes:
        return f"There are no changes {scope} to summarize. Tell the user so."
    return (
        f"Summarize the changes {scope} below for a reviewer, in plain "
        "language. Group related changes, explain the intent behind them rather "
        "than restating each line, and point out anything that looks unfinished "
        "or risky.\n\n"
        f"{changes}"
    )


@contextmanager
def reported_as_invalid_params() -> Iterator[None]:
    """Turn an anticipated failure in a prompt into a JSON-RPC -32602 error.

    `prompts/get` has no `isError` result: the spec's error handling for it is
    a JSON-RPC error, and a repository path, target or guard the request named
    is an invalid argument. Without this, MCPServer hides the message behind
    "Internal server error" (-32603). Any credential in the message is
    redacted, as for a tool (`redact_error`), so the repositories the prompt
    opens are recorded for it; the prompt's own `with` closes them.
    """
    token = _OPENED.set([])
    try:
        yield
    except ANTICIPATED_ERRORS as e:
        raise MCPError(code=INVALID_PARAMS, message=redact_error(str(e))) from e
    finally:
        _OPENED.reset(token)


class _LiteralGit(git.Git):
    """A `git.Git` whose working directory is taken literally.

    `git.Git` runs `os.path.expandvars` on a `str` working directory, and
    `git.Repo` hands it one, whatever `expand_vars` the repository was opened
    with. A `Path` is only resolved, so a `$NAME` in it stays as written.
    """

    def __init__(self, working_dir: str | os.PathLike[str] | None = None) -> None:
        super().__init__(None if working_dir is None else Path(working_dir))


class _LiteralRepo(git.Repo):
    """A `git.Repo` whose git commands run in the directory it was opened at.

    Opened with `expand_vars=False` and an absolute path, a repository path is
    taken literally: neither a `$NAME` nor a leading `~` in it becomes the
    value of the server's environment, in the directory opened, in where its
    commands run, or in an error.
    """

    GitCommandWrapperType = _LiteralGit


def server_instructions(repository: Path | None) -> str | None:
    """The `instructions` the server sends a client, naming `repository`.

    Confined by `--repository`, the server tells the model the one
    `repo_path` it accepts before the model's first call, so it does not have
    to guess one and read the allowed repository back from a refusal (#5610).
    The path named is the one `validate_repo_path` compares against (the root
    as fixed at startup, `fixed_root`), so the exact string passes. Unconfined,
    any repository is in scope and there is nothing to name, so the server
    sends none.
    """
    if repository is None:
        return None
    root = fixed_root(repository)
    return (
        f"This server is confined to the Git repository at {root}. Pass "
        "exactly that path as repo_path to every tool and prompt: a path "
        "outside that repository is refused."
    )


def create_server(repository: Path | None) -> MCPServer:
    """The git server, confined to `repository` when one is given."""

    async def reject_unknown_tools(
        ctx: ServerRequestContext[Any, Any], call_next: CallNext
    ) -> HandlerResult:
        # An unknown tool is a protocol error, JSON-RPC -32602 (spec
        # server/tools, "Error Handling"). MCPServer still answers one with an
        # isError result (python-sdk#3659), so the name is checked here,
        # before MCPServer looks it up; remove this once MCPServer does it
        # itself. It also runs before argument validation, so a call without
        # repo_path still reports the unknown tool (#4994).
        if ctx.method == "tools/call" and ctx.params is not None:
            name = ctx.params.get("name")
            if isinstance(name, str) and name not in {
                tool.name for tool in await server.list_tools()
            }:
                raise MCPError(code=INVALID_PARAMS, message=f"Unknown tool: {name}")
        return await call_next(ctx)

    # The root is fixed now, its path and the directory there; each call
    # checks against this, never the configured path resolved again.
    if repository is not None:
        record_root(repository)

    server = MCPServer(
        "mcp-git",
        version=SERVER_VERSION,
        # Both eras deliver it: the 2025-11-25 `initialize` result and the
        # 2026-07-28 `server/discover` result each carry `instructions`.
        instructions=server_instructions(repository),
        middleware=[reject_unknown_tools],
        # The tool list never changes, so `subscriptions/listen` is not
        # served, and the 2026-07-28 capabilities say so (listChanged false).
        subscriptions=False,
    )

    def open_repo(repo_path: str) -> git.Repo:
        """Open the repository a call names, once its path passes the check.

        Only the path the call names is checked (`validate_repo_path`): the
        repository is trusted the way git trusts it, so where its own
        contents lead is git's business (#5844).
        """
        # Opened at exactly the path checked (`validate_repo_path` returns
        # it). GitPython expands a leading `~` in a relative path whatever
        # `expand_vars` says, so it is made absolute first, which leaves
        # nothing for it to expand.
        path = validate_repo_path(Path(repo_path), repository)
        repo = _LiteralRepo(path.absolute(), expand_vars=False)
        # Recorded for the call that opened it: a tool's `reports_failures`
        # closes it when the call ends, and both it and a prompt's
        # `reported_as_invalid_params` read its configuration to redact an
        # error (`redact_error`).
        opened = _OPENED.get()
        if opened is not None:  # pragma: no branch  # every tool and prompt sets it
            opened.append(repo)
        configure_repo(repo)
        return repo

    # Prompts (#5195): each embeds what the repository holds now in one user
    # message, through the same `open_repo` (and so the same confinement) and
    # the same guarded helpers as the tools, under the same lock.
    @server.prompt(
        name=GitPrompts.COMMIT_MESSAGE.value,
        title="Draft a commit message",
        description="Asks the model for a commit message for the staged changes",
    )
    def commit_message(
        repo_path: RepoPath,
    ) -> str:
        with (
            _GIT_LOCK,
            reported_as_invalid_params(),
            open_repo(repo_path) as repo,
        ):
            return commit_message_prompt(repo)

    @server.prompt(
        name=GitPrompts.SUMMARIZE_CHANGES.value,
        title="Summarize changes",
        description=(
            "Asks the model to summarize the working tree's staged and unstaged "
            "changes, or the diff against a branch or commit"
        ),
    )
    def summarize_changes(
        repo_path: RepoPath,
        target: Annotated[
            str | None,
            Field(
                description=(
                    "Branch or commit to diff against. Defaults to the working "
                    "tree's staged and unstaged changes"
                )
            ),
        ] = None,
    ) -> str:
        with (
            _GIT_LOCK,
            reported_as_invalid_params(),
            open_repo(repo_path) as repo,
        ):
            return summarize_changes_prompt(repo, target)

    @server.tool(
        name=GitTools.STATUS.value,
        description="Shows the working tree status",
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def status(repo_path: RepoPath) -> str:
        return f"Repository status:\n{git_status(open_repo(repo_path))}"

    @server.tool(
        name=GitTools.DIFF_UNSTAGED.value,
        description="Shows changes in the working directory that are not yet staged",
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def diff_unstaged(
        repo_path: RepoPath, context_lines: ContextLines = DEFAULT_CONTEXT_LINES
    ) -> str:
        diff = git_diff_unstaged(open_repo(repo_path), context_lines)
        return f"Unstaged changes:\n{diff}"

    @server.tool(
        name=GitTools.DIFF_STAGED.value,
        description="Shows changes that are staged for commit",
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def diff_staged(
        repo_path: RepoPath, context_lines: ContextLines = DEFAULT_CONTEXT_LINES
    ) -> str:
        diff = git_diff_staged(open_repo(repo_path), context_lines)
        return f"Staged changes:\n{diff}"

    @server.tool(
        name=GitTools.DIFF.value,
        description="Shows differences between branches or commits, or across a revision range (main..feature, main...feature)",
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def diff(
        repo_path: RepoPath,
        target: Annotated[
            str,
            Field(
                description=(
                    "A branch, tag, commit SHA or relative revision (HEAD~1) "
                    "to diff the working tree against, or a revision range "
                    "(main..feature, main...feature) to diff between"
                )
            ),
        ],
        context_lines: ContextLines = DEFAULT_CONTEXT_LINES,
        paths: Annotated[
            Sequence[str],
            Field(
                description=(
                    "Limit the diff to these files and directories, relative "
                    "to the repository root. Each is a literal name, not a "
                    "pattern. Omit it, or pass an empty list, for every change"
                )
            ),
        ] = (),
    ) -> str:
        result = git_diff(open_repo(repo_path), target, context_lines, paths)
        return f"Diff with {target}:\n{result}"

    # The one tool with a typed result: the SDK derives an output schema from
    # `DiffSummary`, and sends the same JSON as structured content and as text.
    @server.tool(
        name=GitTools.DIFF_SUMMARY.value,
        description=(
            "Lists the changed files with their added and deleted line counts, "
            "without any file content, for unstaged changes, staged changes, "
            "or a revision or revision range. Untracked files are not listed"
        ),
        annotations=READ_ONLY,
    )
    @reports_failures
    def diff_summary(
        repo_path: RepoPath,
        scope: Annotated[
            DiffScope,
            Field(
                description=(
                    "What to summarize: 'unstaged' (what git_diff_unstaged "
                    "shows), 'staged' (what git_diff_staged shows), or "
                    "'revision' (what git_diff shows for target)"
                )
            ),
        ],
        # A plain `str`, not `str | None`: empty is not a revision, so it can
        # only mean "omitted", and the schema needs no null branch.
        target: Annotated[
            str,
            Field(
                description=(
                    "Required with scope 'revision', and refused with any "
                    "other: a branch, tag, commit SHA or relative revision "
                    "(HEAD~1) to compare the working tree with, or a revision "
                    "range (main..feature, main...feature)"
                )
            ),
        ] = "",
    ) -> DiffSummary:
        return git_diff_summary(open_repo(repo_path), scope, target)

    @server.tool(
        name=GitTools.COMMIT.value,
        description="Records changes to the repository",
        annotations=writes(destructive=False, idempotent=False),
        structured_output=False,
    )
    @reports_failures
    def commit(
        repo_path: RepoPath,
        message: Annotated[str, Field(description="The commit message")],
    ) -> str:
        return git_commit(open_repo(repo_path), message)

    @server.tool(
        name=GitTools.ADD.value,
        description="Adds file contents to the staging area",
        annotations=writes(destructive=False, idempotent=True),
        structured_output=False,
    )
    @reports_failures
    def add(
        repo_path: RepoPath,
        files: Annotated[
            list[str],
            Field(
                min_length=1,
                description=(
                    "Paths of the files to stage, relative to the repository "
                    "root or absolute inside it. ['.'] stages everything"
                ),
            ),
        ],
    ) -> str:
        return git_add(open_repo(repo_path), files)

    @server.tool(
        name=GitTools.RESET.value,
        description="Unstages all staged changes",
        annotations=writes(destructive=True, idempotent=True),
        structured_output=False,
    )
    @reports_failures
    def reset(repo_path: RepoPath) -> str:
        return git_reset(open_repo(repo_path))

    @server.tool(
        name=GitTools.LOG.value,
        # #5552: small models read the old one-line description as "a time
        # window is required" and filtered to an empty one. Say the order and
        # that the filters are optional, where the model picks its arguments.
        description=(
            "Shows the commit log, newest commit first. For the latest "
            "commits, pass only repo_path (and optionally max_count). "
            "start_timestamp and end_timestamp are optional filters for a "
            "date range: omit them unless a specific period is asked for, "
            "because a range that holds no commits returns none."
        ),
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def log(
        repo_path: RepoPath,
        max_count: Annotated[
            int,
            Field(
                ge=1,
                description="Maximum number of commits to show. Must be at least 1.",
            ),
        ] = 10,
        start_timestamp: Annotated[
            str | None,
            Field(
                description=(
                    "Optional: only show commits at or after this time. "
                    "Omit for no lower bound. A YYYY-MM-DD date means the start "
                    f"of that day. {TIMESTAMP_FORMATS}"
                )
            ),
        ] = None,
        end_timestamp: Annotated[
            str | None,
            Field(
                description=(
                    "Optional: only show commits at or before this time. "
                    "Omit for no upper bound. A YYYY-MM-DD date means the end of "
                    f"that day, so the whole day is included. {TIMESTAMP_FORMATS}"
                )
            ),
        ] = None,
    ) -> str:
        entries = git_log(
            open_repo(repo_path),
            max_count,
            start_timestamp,
            end_timestamp,
        )
        if not entries and (start_timestamp or end_timestamp):
            # #5552: an empty history under a filter reads as "the repository
            # has no commits". Name the filter as the cause and the way out.
            return (
                "Commit history:\n"
                "No commits match the given start_timestamp/end_timestamp. "
                "Omit both to see the latest commits."
            )
        return "Commit history:\n" + "\n".join(entries)

    @server.tool(
        name=GitTools.CREATE_BRANCH.value,
        description="Creates a new branch from an optional base branch or commit",
        annotations=writes(destructive=False, idempotent=False),
        structured_output=False,
    )
    @reports_failures
    def create_branch(
        repo_path: RepoPath,
        branch_name: Annotated[
            str, Field(description="The name of the new branch to create")
        ],
        base_branch: Annotated[
            str | None,
            Field(
                description=(
                    "Branch, tag or commit SHA to create the branch from. "
                    "Defaults to the current branch, or to the current commit "
                    "when HEAD is detached"
                )
            ),
        ] = None,
    ) -> str:
        return git_create_branch(open_repo(repo_path), branch_name, base_branch)

    @server.tool(
        name=GitTools.CHECKOUT.value,
        description="Switches branches",
        # Destructive: like `git checkout`, it overwrites an ignored file the
        # branch tracks and deletes the files of a submodule it replaces.
        annotations=writes(destructive=True, idempotent=False),
        structured_output=False,
    )
    @reports_failures
    def checkout(
        repo_path: RepoPath,
        branch_name: Annotated[
            str,
            Field(
                description=(
                    "The branch to switch to. A tag, commit SHA or "
                    "remote-tracking branch is also accepted, and detaches HEAD"
                )
            ),
        ],
    ) -> str:
        return git_checkout(open_repo(repo_path), branch_name)

    @server.tool(
        name=GitTools.MERGE.value,
        description=(
            "Merges a branch into the current branch. Fast-forward only unless "
            "fast_forward_only is false; refuses a dirty working tree, and "
            "aborts a merge that conflicts, restoring HEAD and the tracked "
            "files (as git merge --abort does)"
        ),
        # Destructive: like `git merge`, a merge commit overwrites an ignored
        # file the source tracks, and a merge that replaces a submodule
        # deletes its files.
        annotations=writes(destructive=True, idempotent=True),
        structured_output=False,
    )
    @reports_failures
    def merge(
        repo_path: RepoPath,
        source_branch: Annotated[
            str,
            Field(
                description=("Branch, tag or commit to merge into the current branch")
            ),
        ],
        fast_forward_only: Annotated[
            bool,
            Field(
                description=(
                    "Only fast-forward, failing if the branches have diverged. "
                    "False allows a merge commit"
                )
            ),
        ] = True,
    ) -> str:
        return git_merge(
            open_repo(repo_path),
            source_branch,
            fast_forward_only,
        )

    @server.tool(
        name=GitTools.SHOW.value,
        description=(
            "Shows the contents of a commit, or of a file or directory given as "
            "<revision>:<path>. A merge commit names its parents on a Merge line "
            "and shows only the hunks that differ from every parent, so a clean "
            "merge usually shows no patch; git_diff with target <merge>^..<merge> shows "
            "what the merge brought in"
        ),
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def show(
        repo_path: RepoPath,
        revision: Annotated[
            str,
            Field(
                description=(
                    "The commit to show: a branch, tag, commit SHA or relative "
                    "revision (HEAD~1). <revision>:<path> shows a file's "
                    "contents or a directory's listing at that revision"
                )
            ),
        ],
    ) -> str:
        return git_show(open_repo(repo_path), revision)

    @server.tool(
        name=GitTools.BRANCH.value,
        description="List Git branches",
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def branch(
        repo_path: RepoPath,
        branch_type: Annotated[
            str,
            Field(
                description="Whether to list local branches ('local'), remote branches ('remote') or all branches('all')."
            ),
        ],
        contains: Annotated[
            str | None,
            Field(
                description="The commit sha that branch should contain. Do not pass anything to this param if no commit sha is specified"
            ),
        ] = None,
        not_contains: Annotated[
            str | None,
            Field(
                description="The commit sha that branch should NOT contain. Do not pass anything to this param if no commit sha is specified"
            ),
        ] = None,
    ) -> str:
        return git_branch(
            open_repo(repo_path),
            branch_type,
            contains,
            not_contains,
        )

    @server.tool(
        name=GitTools.REMOTE.value,
        description=(
            "Lists the repository's remotes with their fetch and push URLs, "
            "like `git remote -v`. Credentials embedded in a URL's userinfo, "
            "query values or fragment are shown as <redacted>; path segments "
            "are shown as configured"
        ),
        annotations=READ_ONLY,
        structured_output=False,
    )
    @reports_failures
    def remote(
        repo_path: RepoPath,
    ) -> str:
        return git_remote(open_repo(repo_path))

    return server


async def serve(repository: Path | None, transport: str = "stdio") -> None:
    logger = logging.getLogger(__name__)

    if repository is not None:
        try:
            # Walk up to the enclosing working tree, like `git rev-parse
            # --show-toplevel`, so `--repository .` works from a subdirectory.
            with git.Repo(
                repository, search_parent_directories=True, expand_vars=False
            ) as found:
                root = Path(found.working_dir)
                git_dir = Path(found.git_dir).resolve()
                bare = found.working_tree_dir is None
        except git.NoSuchPathError:
            logger.error(f"{repository} does not exist")
            raise SystemExit(1)
        except git.InvalidGitRepositoryError:
            logger.error(f"{repository} is not a valid Git repository")
            return
        # The root must be the path given or one of its ancestors. A path
        # inside a git directory (a repository's `.git`, or a directory laid
        # out as one, which a repository can track) makes that directory the
        # repository, and its `core.worktree` the root: any directory, `/`
        # included. A bare repository has no working tree, so its git
        # directory is its root.
        given = repository.resolve()
        if not bare and given.is_relative_to(git_dir):
            logger.error(
                f"{repository} is inside the Git directory {git_dir}, "
                "not a working tree"
            )
            return
        if not given.is_relative_to(root.resolve()):
            logger.error(f"{repository} is outside the working tree {root}")
            return
        if root != repository:
            logger.info(f"Resolved --repository {repository} to repository root {root}")
        repository = root
        logger.info(f"Using repository at {repository}")

    await run(create_server(repository), transport)
