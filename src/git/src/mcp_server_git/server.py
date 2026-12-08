# The git MCP server: tools that read and change a Git repository through
# GitPython, and prompts that embed a repository's changes in a message for the
# model (#5195). The argument checks (`--repository`, with `validate_repo_path`
# holding the `repo_path` a call names inside the root fixed at startup, and
# the flag-injection guards), the settings that keep the tools' output
# predictable (`configure_repo`), and the data guards of git_checkout and
# git_merge live beside the handlers because every tool call and prompt must
# pass them before any git command runs. The repository itself is trusted the
# way git trusts it (the README's "Security model", #5839): its own hooks,
# filters and drivers run as they would under git (#5842), its configuration
# is read as git reads it (#5843), and where its contents lead (a `.git` file,
# alternates, a linked worktree, a submodule) is git's business, not checked
# (#5844). A submodule is one entry the server never descends into.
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
import re
import stat
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from functools import wraps
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any, ParamSpec

import git
from git.exc import BadName
from gitdb.exc import ODBError
from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, ToolAnnotations
from pydantic import Field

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
        description=(
            "Number of context lines to show around each change. "
            f"Defaults to {DEFAULT_CONTEXT_LINES}."
        )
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


def _git_text(repo: git.Repo, command: str, *args: str) -> str:
    """Run `git <command> <args>` for a tool that hands git's output to the client.

    Two things about that output are fixed here, for git_status and the three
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

    The `-c` has to come before the subcommand, so it goes through
    `repo.git(c=...)`; `repo.git.status(c=...)` would put it after and fail.
    That call sets the option on the shared `repo.git` until its next command
    runs, which is the one made here.
    """
    output = getattr(repo.git(c="core.quotepath=false"), command)(
        *args, stdout_as_string=False
    )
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
#   into submodules, whose working trees `_submodules_replaced` reasons about
#   without ever running git inside them.
# - `merge.autoStash` off keeps git_merge from stashing behind the tool's
#   back: it merges only from a clean tree, so an abort restores exactly the
#   state the call started from.
# - `pull.twohead=ort` fixes the strategy git_merge's merge of one branch
#   runs, whose file/directory conflict names (`<path>~HEAD`)
#   `_ignored_files_overwritten` predicts.
OUTPUT_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.pager", "cat"),
    ("submodule.recurse", "false"),
    ("status.submoduleSummary", "false"),
    ("merge.autoStash", "false"),
    ("diff.submodule", "short"),
    ("pull.twohead", "ort"),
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


def git_diff_unstaged(
    repo: git.Repo, context_lines: int = DEFAULT_CONTEXT_LINES
) -> str:
    return _git_text(
        repo, "diff", *_DIFF_FLAGS, _NO_SUBMODULE_STATUS, f"--unified={context_lines}"
    )


def git_diff_staged(repo: git.Repo, context_lines: int = DEFAULT_CONTEXT_LINES) -> str:
    return _git_text(
        repo, "diff", *_DIFF_FLAGS, f"--unified={context_lines}", "--cached"
    )


def _validate_diff_target(repo: git.Repo, target: str) -> None:
    """Check that git_diff's target is one revision, or a range of two (#5194).

    `rev_parse` resolves a single revision, so it rejects `main..feature` and
    `main...feature` as a whole although `git diff` accepts them. The target is
    tried whole first, because one revision may itself contain `..` (the
    commit-message search `:/fix..bug`). Only when that fails is it split at
    its first `..` or `...`, and each endpoint is held to the single-revision
    rules: no leading '-', and it must resolve. An empty endpoint means HEAD,
    as in git; both empty (`..`) is not a range.
    """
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
        # The same flag-injection guard the whole target gets in git_diff.
        if endpoint.startswith("-"):
            raise FlagInjectionError(
                f"Invalid target: '{target}' - range endpoint '{endpoint}' "
                "cannot start with '-'"
            )
        repo.rev_parse(endpoint or "HEAD")  # BadName names the bad endpoint


def git_diff(
    repo: git.Repo, target: str, context_lines: int = DEFAULT_CONTEXT_LINES
) -> str:
    # Defense in depth: reject targets starting with '-' to prevent flag injection,
    # even if a malicious ref with that name exists (e.g. via filesystem manipulation)
    if target.startswith("-"):
        raise FlagInjectionError(f"Invalid target: '{target}' - cannot start with '-'")
    # Validates target is a real revision or range, throws BadName if not
    _validate_diff_target(repo, target)
    return _git_text(
        repo,
        "diff",
        *_DIFF_FLAGS,
        _NO_SUBMODULE_STATUS,
        f"--unified={context_lines}",
        target,
    )


def _has_staged_changes(repo: git.Repo) -> bool:
    """Whether the index holds anything git would record as a commit.

    Mirrors `git commit`, which refuses to create an empty commit unless
    --allow-empty is given, but permits one while a merge is in progress.
    """
    if (Path(repo.git_dir) / "MERGE_HEAD").exists():
        return True
    if not repo.head.is_valid():
        # Unborn branch: the first commit, so anything in the index counts.
        return bool(repo.index.entries)
    return bool(repo.index.diff(repo.head.commit))


def _commit_date(repo: git.Repo, role: str) -> str | None:
    """`GIT_<role>_DATE`, as git itself reads it (#5690); None when unset.

    GitPython's `index.commit()` parses these variables with its own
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
    # repo.index.commit() writes a tree unconditionally, so without this check
    # a caller that forgot to stage gets a hash back for an empty commit and no
    # way to tell it apart from a real one.
    if not _has_staged_changes(repo):
        raise ValueError(
            "No changes staged for commit. Use git_add to stage changes first; "
            "git_status shows what is currently staged."
        )
    author_date = _commit_date(repo, "AUTHOR")
    commit_date = _commit_date(repo, "COMMITTER")
    git_dir = Path(repo.git_dir)
    merge_head = git_dir / "MERGE_HEAD"
    if merge_head.exists():
        # Conclude the merge as `git commit` does: HEAD plus every MERGE_HEAD
        # commit as parents, then clear the merge state. index.commit() alone
        # records only HEAD and leaves the repository mid-merge.
        parents = [repo.head.commit] + [
            repo.commit(sha) for sha in merge_head.read_text().split()
        ]
        commit = repo.index.commit(
            message,
            parent_commits=parents,
            skip_hooks=True,
            author_date=author_date,
            commit_date=commit_date,
        )
        for name in ("MERGE_HEAD", "MERGE_MSG", "MERGE_MODE", "AUTO_MERGE"):
            (git_dir / name).unlink(missing_ok=True)
        autostash_note = _apply_merge_autostash(repo)
    else:
        # skip_hooks: GitPython would run the repository's commit hooks
        # itself; git_commit has never run them, and whether it should, as
        # `git commit` does, is a separate decision from #5839.
        commit = repo.index.commit(
            message,
            skip_hooks=True,
            author_date=author_date,
            commit_date=commit_date,
        )
        autostash_note = ""
    return f"Changes committed successfully with hash {commit.hexsha}{autostash_note}"


_AUTOSTASH_KEPT = (
    "\nThe merge's autostash record is not a commit id; it was not applied, "
    "and is left in .git/MERGE_AUTOSTASH."
)


def _apply_merge_autostash(repo: git.Repo) -> str:
    """Reapply a `git merge --autostash` stash, as `git commit` does.

    Mirrors git's sequencer: apply the stash, store it in the stash list if
    that conflicts, then remove MERGE_AUTOSTASH. Returns a note for the reply,
    empty when the merge had no autostash.
    """
    autostash = Path(repo.git_dir) / "MERGE_AUTOSTASH"
    if not autostash.exists():
        return ""
    recorded = autostash.read_text().strip()
    # git reads an all-digit argument to `git stash apply` as `stash@{N}`, so
    # only a full object id is taken, resolved once, and the same id is both
    # checked and applied. Any other record is left in place, unapplied, for
    # the user to look at.
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", recorded):
        return _AUTOSTASH_KEPT
    stash_oid = repo.git.rev_parse(
        "--verify", "--end-of-options", f"{recorded}^{{commit}}"
    )
    if stash_oid != recorded:
        return _AUTOSTASH_KEPT
    # A third parent holds untracked files, which `git merge --autostash`
    # never records, so such a stash did not come from the merge: it is kept
    # in the stash list rather than applied over the working tree.
    if len(repo.git.rev_list("--parents", "-n", "1", stash_oid).split()) > 3:
        repo.git.stash("store", "-m", "autostash", "-q", stash_oid)
        autostash.unlink()
        return (
            "\nThe autostash holds untracked files and was not applied. It is "
            'in the stash; run "git stash pop" or "git stash drop" at any time.'
        )
    try:
        # -q: without it, `git stash apply` ends by printing `git status`,
        # which the reply does not use.
        repo.git.stash("apply", "-q", stash_oid)
        note = "\nApplied autostash."
    except git.GitCommandError:
        repo.git.stash("store", "-m", "autostash", "-q", stash_oid)
        note = (
            "\nApplying autostash resulted in conflicts. Your changes are safe "
            'in the stash; run "git stash pop" or "git stash drop" at any time.'
        )
    autostash.unlink()
    return note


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
    repo.index.reset()
    return "All staged changes reset"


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
        kwargs["since"] = start_timestamp
    if end_timestamp:
        kwargs["until"] = end_timestamp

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
    # such as "append".
    if any(head.name == branch_name for head in repo.heads):
        raise ValueError(
            f"Cannot create branch '{branch_name}': refs/heads/{branch_name} already exists"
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
    repo.rev_parse(
        branch_name
    )  # Validates branch_name is a real git ref, throws BadName if not
    if repo.head.is_valid():
        # A checkout that replaces a submodule deletes its directory, which
        # git does not count as local changes; see _submodules_replaced.
        _refuse_replacing_submodules(
            repo,
            [repo.head.commit.hexsha],
            repo.commit(branch_name).hexsha,
            f"Checkout of '{branch_name}'",
            "check it out again",
        )
    # --quiet: the reply below does not use git's output, and without it git
    # also looks inside each checked-out submodule of the new branch for local
    # changes, where the server treats a submodule as one entry.
    repo.git.checkout("--quiet", branch_name)
    # rev_parse accepts any revision, so branch_name may have been a sha, tag or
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
    exactly the state the call started from. `what` names the merge, as
    "Merge of '<source>' into '<target>'".
    """
    unchanged = "The merge was aborted and the repository is unchanged."
    if not (Path(repo.git_dir) / "MERGE_HEAD").exists():
        # Git refused before changing anything.
        return f"{what} failed. {unchanged} Git reported:\n{_git_stderr(error)}"
    # Through _git_text, so a non-ASCII name prints as written, not as
    # core.quotepath's octal escapes.
    conflicts = _git_text(
        repo, "diff", _NO_SUBMODULE_STATUS, "--name-only", "--diff-filter=U"
    ).splitlines()
    repo.git.merge("--abort")
    if conflicts:
        return (
            f"{what} stopped on conflicts in: {', '.join(conflicts)}. {unchanged} "
            "Resolve the conflicts by hand."
        )
    return f"{what} failed. {unchanged} Git reported:\n{_git_stderr(error)}"


def _on_disk_spelling(root: Path, path: str) -> str:
    """`path`, an existing entry under `root`, as the directory listings spell it.

    On a case-insensitive or normalization-insensitive filesystem (macOS,
    Windows) the path a source tracks can name an entry whose name is spelled
    differently (`.ENV` for `.env`, or decomposed for precomposed Unicode).
    Git matches a pathspec to its own spelling, so each component is replaced
    with the listed name of the same file (by device and inode).
    """
    parent = root
    spelled: list[str] = []
    for name in path.split("/"):
        names = os.listdir(parent)
        if name not in names:
            wanted = os.lstat(parent / name)
            listed = next(
                (
                    entry
                    for entry in names
                    if os.path.samestat(os.lstat(parent / entry), wanted)
                ),
                None,
            )
            if listed is None:
                # `name` exists but is no entry of `parent` (`..` or `.`);
                # the caller refuses such paths first, so this is a backstop.
                raise ValueError(f"Invalid path {path!r} in the working tree")
            name = listed
        spelled.append(name)
        parent = parent / name
    return "/".join(spelled)


def _unsafe_source_path(repo: git.Repo, head: str, source: str) -> str | None:
    """The first path a merge of `source` would write that git refuses, if any.

    A source's tree can name what git never writes itself (an entry `..`,
    `.git`, or on Windows `x:`), and git refuses it only once the merge runs,
    after it has looked on disk for an untracked file in its way: git's reply,
    and the tool's own checks (`_ignored_files_overwritten`), would then tell
    the caller whether something exists outside the working tree. So every
    path the source adds or changes is checked first, by name alone
    (`_unsafe_index_entry`).
    """
    changed = repo.git.diff_tree(
        "-r", "-z", "--no-renames", "--name-only", "--diff-filter=d", head, source
    ).split("\0")
    return next(
        (
            path
            for path in sorted(changed)
            if path and _unsafe_index_entry(os.fsencode(path))
        ),
        None,
    )


def _ignored_files_overwritten(repo: git.Repo, head: str, source: str) -> list[str]:
    """The ignored files in the working tree a merge of `source` would replace.

    Git does not honor `--no-overwrite-ignore` when it makes a merge commit (a
    fast-forward does), so `git_merge` checks before it runs. The tree is
    clean, so every untracked path is one HEAD does not track, and the merge
    writes only such a path when it is one of:

    - a path the source tracks and HEAD does not. This includes one HEAD
      deleted since the merge base: if the source changed it, the
      modify/delete conflict writes the source's version, so it must be
      counted, not filtered out against the merge base. (The merge runs with
      `merge.directoryRenames=false`, so git does not move a path the source
      adds into a directory HEAD renamed, a path in neither tree.)
    - the side name of a file/directory conflict: HEAD's file `<path>` moved
      to `<path>~HEAD`, or the source's to `<path>~<source sha>`.

    For each, what is in the way is whatever exists there (a file, a link, or
    a directory and everything in it) or the nearest existing ancestor that is
    not a directory. The ignored files among those are returned; an untracked
    file that is not ignored is left for git to refuse, as it does.
    """
    root = Path(repo.working_dir)
    changes = repo.git.diff_tree(
        "-r", "-z", "--no-renames", "--name-status", "--diff-filter=AD", head, source
    ).split("\0")
    added: set[str] = set()
    deleted: set[str] = set()
    for status, path in zip(changes[0::2], changes[1::2]):
        (added if status == "A" else deleted).add(path)
    deleted_dirs = {
        "/".join(parts[:depth])
        for parts in (path.split("/") for path in deleted)
        for depth in range(1, len(parts))
    }
    written = set(added)
    for path in added:
        parts = path.split("/")
        for depth in range(1, len(parts)):
            if (prefix := "/".join(parts[:depth])) in deleted:
                written.add(f"{prefix}~HEAD")
        if path in deleted_dirs:
            written.add(f"{path}~{source}")
    # `git_merge` refused any added path that leaves the working tree
    # (`_unsafe_source_path`), so none reaches the lookups below.
    in_the_way: set[str] = set()
    for path in written:
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            target = root / prefix
            if not os.path.lexists(target):
                break
            if depth == len(parts) or target.is_symlink() or not target.is_dir():
                in_the_way.add(_on_disk_spelling(root, prefix))
                break
    if not in_the_way:
        return []
    listed = repo.git.ls_files(
        "-z",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--",
        *(f":(top,literal){path}" for path in sorted(in_the_way)),
    )
    return sorted(filter(None, listed.split("\0")))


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
    # submodule's local work is therefore invisible here; a merge that would
    # delete it is refused below (`_refuse_replacing_submodules`).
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
    _refuse_replacing_submodules(
        repo,
        _merge_bases(
            repo,
            head.hexsha,
            source.hexsha,
            what=f"Merge of '{source_branch}' into '{target}'",
        ),
        source.hexsha,
        f"Merge of '{source_branch}' into '{target}'",
        "merge again",
    )
    # The flags pin the outcome this tool describes, whatever the user's
    # config says (merge.ff, branch.<name>.mergeOptions): --ff/--ff-only
    # choose fast-forwarding, --commit and --no-squash make a merge that
    # succeeds a completed one that moves HEAD, and --no-edit keeps git from
    # opening an editor for the message. --no-gpg-sign and
    # --no-verify-signatures keep the merge from waiting on a signing or
    # verification prompt the model cannot answer, and --no-log keeps the
    # message to the one line below, without a list of the merged commits.
    # --no-overwrite-ignore refuses to replace an ignored local file (a
    # `.env`, say) that the source tracks: `is_dirty()` cannot see one, and
    # git would overwrite it unrecoverably. Git honors it only on a
    # fast-forward, so a merge commit is checked first
    # (`_ignored_files_overwritten`), and runs with directory-rename detection
    # off, so it writes no path that check cannot predict.
    #
    # Git is given the commit validated above, not the name: a name can stand
    # for more than one commit (`git merge FETCH_HEAD` merges every head
    # FETCH_HEAD lists, as an octopus), and only the one checked is merged.
    # With a sha, git's default message would name the sha, so the message
    # names what the caller asked for.
    #
    # The target branch's own `branch.<name>.mergeOptions` is emptied for the
    # merge: git reads it as command-line options before these, so a `-s`
    # there would add a strategy to try (`ours`, `subtree`), whose result
    # neither the description above nor `_ignored_files_overwritten`'s ort
    # prediction covers.
    mode = "--ff-only" if fast_forward_only else "--ff"
    what = f"Merge of '{source_branch}' into '{target}'"
    invalid = _unsafe_source_path(repo, head.hexsha, source.hexsha)
    if invalid is not None:
        # Fast-forward or not, before git or any check looks on disk. repr:
        # escaped, the source's own name carries no line breaks or control
        # sequences into the result.
        raise ValueError(
            f"{what} refused: the source tracks an invalid path {invalid!r}. "
            "Nothing was changed."
        )
    if not fast_forward:
        ignored = _ignored_files_overwritten(repo, head.hexsha, source.hexsha)
        if ignored:
            raise ValueError(
                f"{what} refused: it would overwrite ignored local files: "
                f"{', '.join(ignored)}. Nothing was changed. Move or remove "
                "them first."
            )
    try:
        # The two settings are for this command only, through
        # GIT_CONFIG_COUNT after the entries `configure_repo` set, so a branch
        # name may hold any character (`git -c` splits at the first `=`).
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
                [
                    ("merge.directoryRenames", "false"),
                    (f"branch.{target}.mergeOptions", ""),
                ],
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


def _submodules_replaced(
    repo: git.Repo, head: str, bases: list[str], target: str
) -> list[str]:
    """The checked-out submodules moving the working tree to `target` deletes.

    Where `target` has something other than a directory at a submodule's
    path (a file, a link), or at a directory above it, git deletes the
    submodule's directory to write it, with every file in it: edits, untracked
    and ignored files, and a `.git` directory that is not absorbed. The
    clean-tree check cannot see any of these, since it does not look inside a
    submodule. A submodule that is only removed, or replaced by a directory,
    keeps its directory, and one that is not checked out has an empty one.

    The paths written are those `target` changed since each of `bases`: for a
    merge, the merge bases (on a fast-forward, HEAD itself), not a diff of
    HEAD against the source, which would count the current branch's own
    changes as the source's; for a checkout, HEAD. Each is matched to a submodule's directory, or a directory above
    it, by identity on disk (`os.path.samestat`), so a spelling a case- or
    normalization-insensitive filesystem treats as the same name (`SUB` for
    `sub`) matches too, as it does for git.

    Returns each such submodule whose directory is not empty. Git is never run
    inside one: the paths come from the superproject's trees alone.
    """
    root = Path(repo.working_dir)
    # Each checked-out submodule HEAD tracks, with the identity of its
    # directory and of each directory above it, outermost first.
    chains: dict[str, list[os.stat_result]] = {}
    listed = repo.git.ls_tree("-r", "-z", "--full-tree", head)
    for entry in listed.split("\0"):
        info, _, path = entry.partition("\t")
        if not info.startswith("160000 "):
            continue
        if _unsafe_index_entry(os.fsencode(path)):
            # Git never checks a submodule out at a path it refuses to write
            # (`..`, say), so there is no directory to lose, and nothing is
            # looked up there.
            continue
        directory = root / path
        if (
            directory.is_dir()
            and not directory.is_symlink()
            and any(directory.iterdir())
        ):
            parts = path.split("/")
            chains[path] = [
                os.lstat(root / "/".join(parts[:depth]))
                for depth in range(1, len(parts) + 1)
            ]
    if not chains:
        return []
    replaced: set[str] = set()
    for base in bases:
        changes = repo.git.diff_tree(
            "-r", "-z", "--no-renames", "--raw", base, target
        ).split("\0")
        for info, path in zip(changes[0::2], changes[1::2]):
            # `:<old mode> <new mode> <old sha> <new sha> <status>`
            new_mode = info.removeprefix(":").split(" ")[1]
            # A deletion writes nothing, and a path git refuses to write is
            # never looked up: git stops the merge on it anyway.
            if new_mode == "000000" or _unsafe_index_entry(os.fsencode(path)):
                continue
            try:
                written = os.lstat(root / path)
            except OSError:
                continue  # nothing there to be replaced
            for submodule, chain in chains.items():
                for depth, directory in enumerate(chain, 1):
                    # A gitlink written at the submodule's own path updates
                    # it; git leaves its working tree alone.
                    if os.path.samestat(written, directory) and not (
                        depth == len(chain) and new_mode == "160000"
                    ):
                        replaced.add(submodule)
    return sorted(replaced)


def _refuse_replacing_submodules(
    repo: git.Repo, bases: list[str], target: str, what: str, retry: str
) -> None:
    """Refuse a working-tree write that would delete a submodule's files.

    `what` names the operation ("Merge of 'x' into 'y'"), and `retry` is what
    to do once the submodule is out of the way. See `_submodules_replaced`.
    """
    submodules = _submodules_replaced(repo, repo.head.commit.hexsha, bases, target)
    if submodules:
        path = submodules[0]
        raise ValueError(
            f"{what} refused: it would replace the checked-out submodule "
            f"{path!r} and delete the files in its directory. Nothing was "
            "changed. Save any work in it, then deinitialize it (git submodule "
            f"deinit {path}) and {retry}."
        )


def _merge_bases(repo: git.Repo, head: str, source: str, *, what: str) -> list[str]:
    """Every merge base of `head` and `source`, for `_submodules_replaced`.

    Every base, so a criss-cross merge counts each side's changes. None for
    unrelated histories (`git merge-base` exits 1 with no output), which git
    refuses to merge itself, so there is nothing to check. Any other failure
    (an unreadable object, say) leaves the check undone, so the merge is
    refused rather than run unchecked.
    """
    status, out, err = repo.git.merge_base(
        "--all",
        head,
        source,
        with_exceptions=False,
        with_extended_output=True,
    )
    if status == 0:
        return out.split()
    if status == 1 and not out:
        return []
    raise ValueError(
        f"{what} refused: could not determine the merge base to check it "
        f"against. Nothing was changed. Git reported:\n{err.strip()}"
    )


def git_show(repo: git.Repo, revision: str) -> str:
    # Defense in depth: reject revisions starting with '-' to prevent flag injection,
    # even if a malicious ref with that name exists (e.g. via filesystem manipulation)
    if revision.startswith("-"):
        raise FlagInjectionError(
            f"Invalid revision: '{revision}' - cannot start with '-'"
        )
    obj = repo.rev_parse(revision)
    if isinstance(obj, git.Blob):
        return obj.data_stream.read().decode("utf-8", errors="replace")
    if isinstance(obj, git.Tree):
        return "\n".join(
            f"{item.name}/" if isinstance(item, git.Tree) else item.name for item in obj
        )
    commit = repo.commit(revision)
    message = commit.message
    if isinstance(message, bytes):  # pragma: no cover
        # GitPython already decodes the message, falling back to errors="replace".
        message = message.decode("utf-8", errors="replace")
    # The header follows `git show --date=iso`: the sha, `Name <email>`, an
    # ISO date, and the message indented by four spaces.
    output = [
        f"commit {commit.hexsha}\n"
        f"Author: {commit.author.name} <{commit.author.email}>\n"
        f"Date:   {commit.authored_datetime.strftime('%Y-%m-%d %H:%M:%S %z')}\n"
        "\n" + "".join(f"    {line}\n" for line in message.rstrip("\n").split("\n"))
    ]
    if commit.parents:
        parent = commit.parents[0]
        diff = parent.diff(commit, create_patch=True)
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


def _unsafe_index_entry(entry: bytes, windows: bool = os.name == "nt") -> bool:
    """Whether `entry`, a path a tree names, is one git refuses to write.

    The rule is the one `git add` applies to an index entry: absolute, or
    with an empty, `.`, `..` or `.git` component. On Windows `\\` separates
    components too, a `:` makes a drive or stream path, and a component's
    trailing dots and spaces are dropped by the file system, so `...` or
    `.git.` count as well. git_merge's guards look such a path up on disk
    only after this check (`_unsafe_source_path`, `_submodules_replaced`),
    so they never look outside the working tree.
    """
    for component in re.split(rb"[/\\]" if windows else rb"/", entry):
        if windows:
            if b":" in component:
                return True
            component = component.rstrip(b". ")
        if component in (b"", b".", b"..") or component.lower() == b".git":
            return True
    return False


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

# A URL with an authority part: `scheme://[userinfo@]host...`. The userinfo is
# everything up to the last '@' before the first '/', which is where git itself
# stops reading it.
_URL_USERINFO = re.compile(
    r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?P<userinfo>[^/]*)@"
)

# An explicit remote-helper address, `<transport>::<address>`
# (`https::https://user:token@host/...`, gitremote-helpers(7)). The address
# after the `::` is a URL of its own, and is redacted as one.
_REMOTE_HELPER = re.compile(r"^(?P<transport>[A-Za-z][A-Za-z0-9+.-]*)::")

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
    shown as `scheme://<redacted>`. A remote-helper address (`<transport>::<url>`) has its inner URL redacted.
    A value holding `scheme://` anywhere but at its start (` https://...`)
    cannot be split safely either, and is withheld whole. An scp-like address
    (`git@host:path`) or a local path is not a URL and is returned as is.
    """
    helper = _REMOTE_HELPER.match(url)
    if helper is not None:
        return url[: helper.end()] + redact_url(url[helper.end() :])
    authority = _URL_SCHEME.match(url)
    if authority is None:
        return REDACTED if _EMBEDDED_URL.search(url) else url
    scheme = authority["scheme"]
    match = _URL_USERINFO.match(url)
    if match is None:
        head, rest = url[: authority.end()], url[authority.end() :]
    else:
        userinfo = match["userinfo"]
        if "?" in userinfo or "#" in userinfo:
            # Ambiguous: the '?' or '#' may be in a password or may start a
            # query or fragment holding an '@' (`https://host?t=a@SECRET`), so
            # no split of it is safe. Only the scheme is shown.
            return f"{scheme}://{REDACTED}"
        if scheme.lower() in _SSH_SCHEMES:
            user, has_password, _ = userinfo.partition(":")
            kept = f"{user}:{REDACTED}" if has_password else user
        else:
            kept = REDACTED
        head, rest = f"{scheme}://{kept}@", url[match.end() :]
    if scheme.lower() == "file":
        return head + rest
    return head + _redact_query_and_fragment(rest)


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
    """Turn an anticipated failure into a `ToolError` with the same message."""
    try:
        yield
    except ANTICIPATED_ERRORS as e:
        raise ToolError(str(e)) from e


_P = ParamSpec("_P")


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


def reports_failures(fn: Callable[_P, str]) -> Callable[_P, str]:
    """Run a tool function alone, inside `reported_to_model()`, and close the
    repositories it opened when it returns.

    `wraps` keeps the signature, which is what `MCPServer` reads to build the
    tool's input schema.
    """

    @wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> str:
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
    "'Jan 15 2024')"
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
    "Error rendering prompt" (code 0 or -32603, depending on the era).
    """
    try:
        yield
    except ANTICIPATED_ERRORS as e:
        raise MCPError(code=INVALID_PARAMS, message=str(e)) from e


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
        opened = _OPENED.get()
        if opened is not None:
            opened.append(repo)  # a tool call's, closed when it ends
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
    ) -> str:
        result = git_diff(open_repo(repo_path), target, context_lines)
        return f"Diff with {target}:\n{result}"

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
                    f"Omit for no lower bound. {TIMESTAMP_FORMATS}"
                )
            ),
        ] = None,
        end_timestamp: Annotated[
            str | None,
            Field(
                description=(
                    "Optional: only show commits at or before this time. "
                    f"Omit for no upper bound. {TIMESTAMP_FORMATS}"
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
        annotations=writes(destructive=False, idempotent=False),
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
            "aborts a merge that conflicts, leaving the repository unchanged"
        ),
        annotations=writes(destructive=False, idempotent=True),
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
        description="Shows the contents of a commit, or of a file or directory given as <revision>:<path>",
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
