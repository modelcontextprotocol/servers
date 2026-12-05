# The git MCP server: tools that read and change a Git repository through
# GitPython, and prompts that embed a repository's changes in a message for the
# model (#5195). Repository confinement (`--repository`, `validate_repo_path` on
# the path given, `validate_opened_repo` on the directories git then uses), the
# overrides that keep a repository's own configuration from running programs
# (`harden_repo`), and the flag-injection guards live beside the handlers
# because every tool call and prompt must pass them before any git command runs.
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

import atexit
import logging
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import unicodedata
from collections.abc import Callable, Collection, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from enum import Enum
from functools import cache, wraps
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

if sys.platform == "win32":  # pragma: no cover  # the coverage gate runs on Linux
    import _winapi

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


# Configuration that names a program git would run, overridden for every git
# command the server runs in a repository it opens (`harden_repo`). A
# repository's own `.git/config` is not trusted: it travels with the
# repository (an unpacked archive, a shared folder, a vendored tree), so
# honoring it would let the repository run code as the server's user on a
# read-only call such as git_status. The overrides go in through
# GIT_CONFIG_COUNT (git 2.31+), which outranks every config file and is
# inherited by the git processes git itself starts, inside a submodule only
# from git 2.33 (`_MIN_SUBMODULE_GIT`, required where one is checked out).
#
# - `core.fsmonitor` is run on every index refresh (status, diff, add).
# - `core.hooksPath` pointing at the null device leaves no hook to find, so
#   no hook script runs (post-checkout, pre-merge-commit, reference-transaction,
#   ...). Hooks defined in configuration (git 2.54+) are turned off by name
#   instead (`_LISTED_KEYS`).
#   GitPython's `index.commit` runs hooks itself; git_commit skips them.
# - `core.pager` is never started without a terminal; pinned all the same.
# - `commit.gpgSign` and `merge.verifySignatures` would run `gpg.program` on
#   a merge commit or a merge.
# - The signing programs themselves (`gpg.program` and the per-format
#   `gpg.openpgp.program`, `gpg.x509.program`, `gpg.ssh.program`) point at
#   the null device, so nothing that verifies a signature runs one: a merge
#   whose message lists a signed tag of the merged commit (`merge.log`), or a
#   listing sorted by signature (`branch.sort=signature`). `merge.log` is
#   off as well, and git_merge passes `--no-log`.
# - `submodule.recurse` would carry checkout and merge into submodules, whose
#   own configuration this override cannot neutralize (see `_LISTED_KEYS`).
# - `merge.autoStash` keeps git_merge from stashing behind the tool's back.
# - `core.untrackedCache` names no program, but the cache it turns on lives
#   in the repository's own index and lists directories by name for git
#   status to read: a forged one names `..` and lists what is outside the
#   working tree. Off, git ignores the cache and scans the working tree.
# - `diff.submodule` set to `diff` makes git diff run a nested git diff inside
#   each changed submodule, without `_DIFF_FLAGS`, so the submodule's own
#   `diff.external` and textconv drivers would run; `short` starts nothing.
# - `maintenance.auto` keeps a merge (or any other command that ends in
#   `git maintenance run --auto`) from starting git's automatic maintenance,
#   whose cruft repacks (git 2.42+) run each command the repository's
#   `gc.recentObjectsHook` names. Stopping the launch covers every task,
#   including a geometric repack the repository enables, which its own
#   `maintenance.<task>.auto` gates; `gc.auto` is a backstop for the gc task
#   only, so it does not replace `maintenance.auto`.
#   That hook cannot be emptied like a driver: it is multi-valued, and an
#   empty override adds a value rather than replacing the repository's.
#
# - `pull.twohead` picks the strategy git_merge's `git merge` of one branch
#   runs. `resolve` is a script that starts further git processes after
#   writing the tree (`checkout-index`, `update-index`), each reading the
#   configuration afresh; `ort` does the merge in one process. `pull.octopus`
#   is pinned to git's own default so the repository cannot choose another
#   strategy there either (git_merge never merges more than one branch).
#
# External diff programs and textconv filters are turned off per command
# (`_DIFF_FLAGS`), and filter and merge drivers per repository (`_LISTED_KEYS`).
HARDENED_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("core.pager", "cat"),
    ("commit.gpgSign", "false"),
    ("merge.verifySignatures", "false"),
    ("gpg.program", os.devnull),
    ("gpg.openpgp.program", os.devnull),
    ("gpg.x509.program", os.devnull),
    ("gpg.ssh.program", os.devnull),
    ("merge.log", "false"),
    ("submodule.recurse", "false"),
    ("status.submoduleSummary", "false"),
    ("merge.autoStash", "false"),
    ("core.untrackedCache", "false"),
    ("diff.submodule", "short"),
    ("maintenance.auto", "false"),
    ("gc.auto", "0"),
    ("pull.twohead", "ort"),
    ("pull.octopus", "octopus"),
)

# A filter driver (`filter.<name>.clean`/`smudge`/`process`, applied by
# `.gitattributes` on add, checkout and status) or merge driver
# (`merge.<name>.driver`) is a command too, under a name the repository
# chooses, so each one the repository's own configuration defines is
# overridden with an empty command, which git skips (a filter) or reports as
# a conflict (a merge driver). `branch.<name>.mergeOptions` is emptied the
# same way: git merge reads it as command-line options, which outrank the
# overrides above (`--gpg-sign` there would run `gpg.program` whatever
# `commit.gpgSign` says). Drivers and options from the user's global or
# system configuration (git-lfs, say) are the user's own and keep working.
# A hook defined in configuration (`hook.<name>.command`, run on the event
# `hook.<name>.event` names, git 2.54+) is a command too, and `core.hooksPath`
# does not reach it: each hook name the repository's own configuration gives
# a command or an event is turned off with `hook.<name>.enabled=false`
# (`_override`), an empty command being an error rather than a no-op.
# `harden_repo` lists these keys, and `core.hooksPath`, whose command-scope
# value shows that git applied the overrides. A driver's name may be empty
# (`[filter ""]`, read back as `filter..clean`, selected by `filter=`), so
# the name is matched with `.*`, not `.+`.
#
# A trusted driver can still read the repository's configuration itself.
# Git LFS's does: it runs `lfs.extension.<name>.clean` and `.smudge` on every
# file it filters, and a transfer agent (`lfs.customtransfer.<name>.path`
# and `.args`, picked by `lfs.standalonetransferagent`) when it downloads an
# object, so those keys are emptied the same way. An emptied extension makes
# Git LFS fail the command rather than run anything. A download also runs
# programs no key in this list names (`core.sshCommand`, `credential.helper`
# and `core.askpass`, for an endpoint the repository picks), so `harden_repo`
# turns downloads off (`_LFS_ENV`) instead.
_LISTED_KEYS = (
    r"^(core\.hookspath|filter\..*\.(clean|smudge|process)|merge\..*\.driver"
    r"|branch\..+\.mergeoptions|lfs\.extension\..*\.(clean|smudge)"
    r"|lfs\.customtransfer\..*\.(path|args)|lfs\.standalonetransferagent"
    r"|hook\..*\.(command|event))$"
)


def _override(key: str) -> tuple[str, str]:
    """The override that disarms `key`, one `_LISTED_KEYS` lists.

    A configured hook's `command` or `event` turns the whole hook off; every
    other key is emptied.
    """
    if key.startswith("hook.") and key.endswith((".command", ".event")):
        return (f"{key.rpartition('.')[0]}.enabled", "false")
    return (key, "")


# GIT_LFS_SKIP_SMUDGE=1 makes Git LFS's smudge filter write each file's
# pointer instead of its content, so a checkout or merge never downloads an
# object, and never starts the programs a download runs. The repository's
# configuration cannot turn it back on: Git LFS reads it from the environment
# only.
_LFS_ENV = {"GIT_LFS_SKIP_SMUDGE": "1"}

# Scopes whose configuration the user wrote rather than the repository.
_TRUSTED_SCOPES = frozenset({"system", "global", "command"})

# For every diff whose output is the patch: `--no-ext-diff` turns off
# `diff.external` and `diff.<driver>.command`, `--no-textconv` the
# `diff.<driver>.textconv` filters git diff applies by default.
_DIFF_FLAGS = ("--no-ext-diff", "--no-textconv")

# A command that compares the working tree looks inside each submodule by
# running `git status` there, under the submodule's own configuration, whose
# filter drivers `harden_repo` never sees. `dirty` still reports a submodule
# whose checked-out commit moved, without that look inside. The flag outranks
# `submodule.<name>.ignore`, which the repository could set to `none`.
_NO_SUBMODULE_STATUS = "--ignore-submodules=dirty"

# A repository that declares a promisor remote has git fetch any object it is
# missing from that remote, by itself, on a read-only command (git show, git
# status with HEAD's tree gone). The fetch runs a transport program the
# repository's configuration names (`remote.<name>.uploadpack`,
# `core.sshCommand`, an `ext::` URL), and no override can pin it by name,
# since the remote's name is the repository's choice; `protocol.allow=never`
# is no help either, as a repository-level `protocol.<name>.allow` outranks
# it. GIT_NO_LAZY_FETCH=1 turns the fetch off, so a missing object is an
# error. Git honors it from 2.45.1 and the maintenance releases made with it
# (2.39.4, 2.40.2, ..., 2.44.1), mapped here as minor -> first patch; an
# older git ignores it, so `harden_repo` refuses a repository with a promisor
# remote there. Any of these keys declares one; git also reads a
# `remote.promisor` with no remote name, as a promisor remote named "".
_NO_LAZY_FETCH_SINCE = {39: 4, 40: 2, 41: 1, 42: 2, 43: 4, 44: 1, 45: 1}
_PROMISOR_KEYS = (
    r"^(extensions\.partialclone|remote\.(.+\.)?(promisor|partialclonefilter))$"
)


def _honors_no_lazy_fetch(version: tuple[int, ...]) -> bool:
    """Whether git at `version` honors GIT_NO_LAZY_FETCH."""
    major, minor, patch = (tuple(version) + (0, 0, 0))[:3]
    if (major, minor) > (2, 45):
        return True
    since = _NO_LAZY_FETCH_SINCE.get(minor) if major == 2 else None
    return since is not None and patch >= since


def _refuse_promisor_remote(repo_git: git.Git, submodule: str | None = None) -> None:
    """Refuse a repository with a promisor remote, for a git that would fetch.

    `repo_git` runs in the repository to check: the opened one, or a
    checked-out submodule (`_submodule_drivers`), whose own promisor remote
    the git that `git add` runs inside it would fetch from. `submodule`,
    the submodule's path, is named in the error.
    """
    try:
        repo_git.config("--get-regexp", _PROMISOR_KEYS)
    except git.GitCommandError as e:
        # Exit 1 is "nothing matched": no promisor remote, nothing to fetch.
        if e.status == 1:
            return
        raise
    where = (
        "a repository with a promisor remote (a partial clone)"
        if submodule is None
        else f"a repository whose submodule '{submodule}' has a promisor remote"
    )
    raise git.GitError(
        "Git 2.45.1 or later (or 2.39.4, 2.40.2, 2.41.1, 2.42.2, 2.43.4, "
        f"2.44.1) is required for {where}: an older git fetches missing "
        "objects from it, and the fetch runs a program the repository's "
        "configuration names"
    )


def _config_env(entries: list[tuple[str, str]]) -> dict[str, str]:
    """GIT_CONFIG_COUNT variables for `entries`, after any the user set."""
    base = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    env = {"GIT_CONFIG_COUNT": str(base + len(entries))}
    for i, (key, value) in enumerate(entries, start=base):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


# Git 2.31 and 2.32 drop GIT_CONFIG_COUNT from the environment of the git
# they run inside a submodule (fixed upstream in 2.33), so none of the
# overrides would reach it.
_MIN_SUBMODULE_GIT = (2, 33)
# `git ls-files --sparse` (2.35) lists a sparse index as it is, without
# expanding it, as the nested `git status` reads it.
_MIN_SPARSE_GIT = (2, 35)


def _is_true(repo_git: git.Git, key: str) -> bool:
    """Whether boolean `key` is set to true in `repo_git`'s configuration."""
    try:
        return repo_git.config("--type=bool", "--get", key) == "true"
    except git.GitCommandError:
        return False  # unset


def _toplevel(repo_git: git.Git) -> Path | None:
    """The working tree git uses for `repo_git`, `core.worktree` applied, or
    None when it has none. GitPython does not apply `core.worktree` to a
    repository it finds through a `.git` in a working directory."""
    try:
        return Path(repo_git.rev_parse("--show-toplevel"))
    except git.GitCommandError:
        return None


def _submodule_drivers(repo: git.Repo) -> set[str]:
    """The `_LISTED_KEYS` each checked-out submodule defines.

    Those are its filter and merge drivers, Git LFS programs and configured
    hooks, which `harden_repo` disarms (`_override`) as it does the opened
    repository's own.

    `git_add ["."]` and `git_checkout` make git run `git status` inside a
    checked-out submodule, under the submodule's own configuration, where a
    filter driver its `.gitattributes` selects would run. The overrides are
    inherited by that nested git, so emptying the drivers by name works there
    too once their names are known. A submodule is found at each gitlink in
    the index, then inside it at each of its own, the way git descends: by
    the type bits of each entry's mode, as git tests them, and each gitlink's
    path taken from the working tree git uses for the index that lists it,
    which a repository's `core.worktree` can move away from its directory.
    A sparse index is listed without expanding it (`--sparse`), as the
    nested git reads it, so an expansion that would fail leaves nothing out;
    git older than 2.35, which cannot list it that way, is refused for an
    index `index.sparse` marks sparse, and for any index it fails to list.
    An index git lists only in part (reported on stderr) is refused, since
    the gitlinks it leaves out could still be checked out.
    Listing them runs only `git config` and `git ls-files`, which start no
    program. Each submodule is opened the way the nested git opens it, with
    `GIT_DIR=.git` in its directory, so no upward search or ownership check
    makes the two disagree. A submodule whose configuration git cannot
    read, or (on git 2.35 or later) whose index it cannot read, is skipped:
    the nested git cannot read it either, and stops before it runs anything
    there.

    Raises `git.GitError` when a checked-out submodule is found and git is
    older than `_MIN_SUBMODULE_GIT`, whose nested git would not inherit the
    overrides. Without one, git never runs inside a submodule, so older git
    is fine. Raises it too when a checked-out submodule declares a promisor
    remote and git is too old to honor GIT_NO_LAZY_FETCH
    (`_refuse_promisor_remote`), as for the opened repository.
    """
    drivers: set[str] = set()
    if repo.working_tree_dir is None:
        return drivers
    top = _toplevel(repo.git)
    if top is None:
        return drivers  # no working tree: git looks inside no submodule
    # The opened repository's own index, then each submodule's.
    pending = [(top, repo.git)]
    seen: set[Path] = set()
    while pending:
        top, top_git = pending.pop()
        sparse_aware = repo.git.version_info[:2] >= _MIN_SPARSE_GIT
        if not sparse_aware and _is_true(top_git, "index.sparse"):
            raise git.GitError(
                f"Git 2.35 or later is required for '{top}', whose index is "
                "sparse: older git cannot list it as the git it runs inside "
                "a submodule reads it"
            )
        try:
            # -z prints `<mode> <object> <stage>\t<path>\0` for each entry.
            # The whole index, with paths from the top of the working tree,
            # wherever in it git runs; `:/` keeps its meaning whatever
            # GIT_LITERAL_PATHSPECS says.
            _, listing, errors = top_git(no_literal_pathspecs=True).ls_files(
                "-z",
                "--stage",
                "--full-name",
                *(["--sparse"] if sparse_aware else []),
                "--",
                ":/",
                with_extended_output=True,
            )
        except git.GitCommandError as e:
            if sparse_aware:
                continue  # an index git cannot read
            # Older git expands a sparse index to list it, and the index
            # itself, not only `index.sparse`, can mark it sparse; the nested
            # git reads it without expanding, so a failure here proves nothing.
            raise git.GitError(
                f"The index of '{top}' could not be listed by this Git, which "
                "is older than 2.35, so its submodules cannot be checked; "
                "Git 2.35 or later lists it"
            ) from e
        if any(line.startswith(("error:", "fatal:")) for line in errors.splitlines()):
            # git can list part of an index and still exit 0, so entries may
            # be missing that the nested git still sees.
            raise git.GitError(
                f"The index of '{top}' could not be read in full, so its "
                f"submodules cannot be checked: {errors.strip()}"
            )
        for entry in listing.split("\0"):
            info, _, path = entry.partition("\t")
            mode = info.partition(" ")[0]
            # Git takes any mode whose type bits are a gitlink's as one
            # (S_ISGITLINK), whatever the other bits say.
            if not mode or (int(mode, 8) & 0o170000) != 0o160000:
                continue
            submodule = top / path
            if not (submodule / ".git").exists():
                continue  # not checked out: git does not look inside
            if repo.git.version_info[:2] < _MIN_SUBMODULE_GIT:
                raise git.GitError(
                    "Git 2.33 or later is required for a repository with a "
                    "checked-out submodule: older git does not pass the "
                    "configuration overrides to the git it runs inside one"
                )
            resolved = submodule.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            # The nested git runs with GIT_DIR=.git in the submodule.
            sub_git = git.Git(submodule)
            sub_git.update_environment(**repo.git.environment(), GIT_DIR=".git")
            try:
                listed = sub_git.config(
                    "--show-scope", "-z", "--get-regexp", _LISTED_KEYS
                )
            except git.GitCommandError:
                continue  # not a repository git can open, or nothing listed
            fields = listed.split("\0")
            for scope, field in zip(fields[0::2], fields[1::2]):
                key = field.partition("\n")[0]
                if key != "core.hookspath" and scope not in _TRUSTED_SCOPES:
                    drivers.add(key)
            # The nested git fetches a missing object from the submodule's
            # own promisor remote just as the opened repository's would.
            if not _honors_no_lazy_fetch(repo.git.version_info):
                _refuse_promisor_remote(
                    sub_git,
                    os.path.relpath(submodule, repo.working_tree_dir).replace(
                        os.sep, "/"
                    ),
                )
            # Its own gitlinks are found where its working tree is.
            sub_top = _toplevel(sub_git)
            if sub_top is not None:
                pending.append((sub_top, sub_git))
    return drivers


# The include directives (`include.path`, `includeIf.<condition>.path`) in a
# repository's configuration, listed whatever their condition.
_INCLUDE_KEYS = r"^include(if\..*)?\.path$"


def _within(directory: Path, roots: set[tuple[int, int]]) -> bool | None:
    """Whether `directory` is a root, or inside one: True if strictly inside,
    False if a root itself, None if neither. Judged by file identity (device
    and inode), so letter case and links make no difference."""
    for depth, ancestor in enumerate((directory, *directory.parents)):
        try:
            found = ancestor.stat()
        except OSError:
            continue
        if (found.st_dev, found.st_ino) in roots:
            return depth > 0
    return None


def _follow(target: Path, roots: set[tuple[int, int]]) -> Path | None:
    """The path reading `target` reads; None when what it reads can change
    with what git writes.

    `roots` are the working tree and the Git directories. The path is
    followed the way the system follows it, link by link, and None is
    returned when it:

    - follows a link that lies inside a root, which a write can change
      (one named `.git` excepted);
    - takes a `..` from a directory strictly inside a root, which a write
      can replace with a link (a root itself cannot be replaced, nor a
      `.git` strictly inside a root or a directory under one);
    - has a `..` after a part that does not exist yet, which could land
      anywhere once something is written there.

    The path returned is the existing part, links resolved, joined with the
    part that does not exist yet.
    """
    current = Path(target.anchor)
    parts = list(target.parts[1:])
    links = 0
    while parts:
        name = parts.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            # A `.git` strictly inside a root, and what is under it, git never writes
            # over.
            if _within(current, roots) and not any(
                ancestor.name.casefold() == ".git" and _within(ancestor, roots)
                for ancestor in (current, *current.parents)
            ):
                return None
            current = current.parent
            continue
        step = current / name
        if step.is_symlink():
            links += 1
            # git writes no path named `.git`, so a link by that name stays.
            if links > 40 or (
                _within(current, roots) is not None and name.casefold() != ".git"
            ):
                return None
            linked = Path(os.readlink(step))
            parts = (
                list(linked.parts[1:] if linked.is_absolute() else linked.parts) + parts
            )
            if linked.is_absolute():
                current = Path(linked.anchor)
            continue
        if not step.exists():
            if ".." in parts:
                return None
            return current.joinpath(name, *parts)
        current = step
    return current


def _identity(path: str | os.PathLike[str]) -> tuple[int, int]:
    found = os.stat(path)
    return (found.st_dev, found.st_ino)


class _Tracked:
    """The paths the repository's index tracks, read once when first asked.

    Compared case-folded and NFC-normalized, so a filesystem that ignores
    case or normalization cannot make a tracked path look untracked.
    """

    def __init__(self, repo: git.Repo) -> None:
        self._repo = repo
        self._paths: set[str] | None = None
        assert repo.working_tree_dir is not None
        self.tree = _identity(repo.working_tree_dir)

    @staticmethod
    def _key(path: str) -> str:
        return unicodedata.normalize("NFC", path).casefold()

    def __contains__(self, path: Path) -> bool:
        """Whether `path` is a tracked path of the working tree."""
        for ancestor in (path, *path.parents):
            try:
                if _identity(ancestor) != self.tree:
                    continue
            except OSError:
                continue
            relative = path.relative_to(ancestor)
            if not relative.parts or any(
                part.casefold() == ".git" for part in relative.parts
            ):
                return False  # git writes no path with a `.git` component
            relative = relative.as_posix()
            if self._paths is None:
                listed = self._repo.git.ls_files("-z", "--full-name")
                self._paths = {self._key(p) for p in listed.split("\0") if p}
            return self._key(relative) in self._paths
        return False


def _refuse_config_git_writes(repo: git.Repo, tracked: _Tracked) -> None:
    """Refuse a repository whose own configuration file its content can rewrite.

    A configuration file that is a path the index tracks is rewritten by a
    checkout or a merge, and the git processes such a command starts read it
    afresh, before `_rewrite_tree` can read the drivers again; a link, or the
    same file under another name (a hard link), can be pointed at one. So
    the repository's configuration files (`config` and `config.worktree`, in
    its Git directory and, for a linked worktree, its common directory) must
    not be links, must have no other name, must not be reached through a
    link inside the working tree (other than `.git`), and must not be tracked.
    """
    for directory in {Path(repo.git_dir), Path(repo.common_dir)}:
        for name in ("config", "config.worktree"):
            config = directory / name
            if not os.path.lexists(config):
                continue
            # Links above the working tree are the user's; one inside it
            # (`_follow`) is one a checkout can change.
            followed = _follow(config, {tracked.tree})
            if (
                config.is_symlink()
                or config.stat().st_nlink > 1
                or followed is None
                or followed in tracked
            ):
                raise git.GitError(
                    f"The repository at '{repo.working_tree_dir}' keeps its "
                    "configuration in a file that is a link, has another "
                    "name, or is tracked in its working tree, where a Git "
                    "command could rewrite it while it runs; such a "
                    "repository is not opened."
                )


def _refuse_includes_git_writes(repo: git.Repo, tracked: _Tracked | None) -> None:
    """Refuse a repository whose configuration includes a file git writes.

    The overrides are read once, before a command runs, and only the drivers
    named then are emptied. A command can write a file the repository's
    configuration includes (git skips an include whose file is missing): a
    checkout or a merge writes each path the index tracks, and git writes
    `MERGE_MSG` and others in the Git directory. The git processes that
    command starts itself read the configuration afresh, before
    `_rewrite_tree` can read the drivers again. So an include from the
    repository's own configuration is refused before anything runs when it
    names a file in the Git directory, a path the index tracks, a file with
    another name (a hard link), or a link to a file in the working tree,
    or when what it names can change with a write
    (`_follow`); and so is one in a file it includes, at any depth and
    whatever the conditions on the way. A file in the working tree that the
    index does not track is read as it is: a branch that starts tracking it
    is caught by `_rewrite_tree`'s re-check. Includes from the user's global
    or system configuration are the user's.
    """
    git_dirs = {_identity(repo.git_dir), _identity(repo.common_dir)}
    roots = git_dirs | ({tracked.tree} if tracked is not None else set())
    try:
        listed = repo.git.config(
            "--show-scope", "--show-origin", "-z", "--get-regexp", _INCLUDE_KEYS
        )
    except git.GitCommandError as e:
        if e.status != 1:  # 1 is "nothing matched"
            raise
        return
    # -z prints `<scope>\0file:<origin>\0<key>\n<value>\0` for each entry,
    # the origin relative to the directory git ran in.
    fields = listed.split("\0")
    pending = [
        (entry.partition("\n")[2], Path(repo.working_dir) / origin[len("file:") :])
        for scope, origin, entry in zip(fields[0::3], fields[1::3], fields[2::3])
        if scope not in _TRUSTED_SCOPES
    ]
    seen: set[tuple[int, int]] = set()  # files listed, by identity
    while pending:
        value, including = pending.pop()
        target = Path(os.path.expanduser(value))
        if not target.is_absolute():
            target = including.parent / target
        followed = _follow(target, roots)
        if (
            followed is None
            or _within(followed, git_dirs) is not None
            or (target.is_file() and target.stat().st_nlink > 1)
            or (
                tracked is not None
                and (
                    followed in tracked
                    or (
                        target.is_symlink()
                        and _within(Path(os.path.realpath(target)), {tracked.tree})
                        is not None
                    )
                )
            )
        ):
            raise git.GitError(
                f"The repository's configuration includes '{value}', a file "
                "in its Git directory, a link, or a file its working tree "
                "tracks, which a Git command could write while it runs; such "
                "a repository is not opened. Move the included file "
                "elsewhere, or remove the include."
            )
        # Its own includes, which git reads only when a condition holds.
        if not target.is_file():
            continue
        found = _identity(target)
        if found in seen:
            continue  # a file that includes itself, under another spelling
        seen.add(found)
        try:
            nested = repo.git.config(
                "--no-includes",
                "--file",
                str(target),
                "-z",
                "--get-regexp",
                _INCLUDE_KEYS,
            )
        except git.GitCommandError as e:
            if e.status != 1:
                raise
            continue
        pending += [
            (entry.partition("\n")[2], target) for entry in nested.split("\0") if entry
        ]


def harden_repo(repo: git.Repo) -> None:
    """Keep every git command run for `repo` from running a program it names.

    Sets `HARDENED_CONFIG` and `_LFS_ENV` on the repository's git, then reads
    which filter and merge drivers, Git LFS programs and configured hooks
    (`_LISTED_KEYS`) the
    repository's own configuration (its `.git/config`,
    a worktree's `config.worktree`, and files they include) defines, and
    overrides each with an empty command, or turns the hook off
    (`_override`). The same read checks that git
    applied the overrides: git older than 2.31 ignores GIT_CONFIG_COUNT, and
    is refused rather than run unprotected; so is git older than 2.33 for a
    repository with a checked-out submodule (`_submodule_drivers`). Lazy
    fetching is turned off (GIT_NO_LAZY_FETCH). A repository whose own
    configuration includes a file a git command can write is refused
    (`_refuse_includes_git_writes`), as is one whose configuration file is a
    link or a tracked path (`_refuse_config_git_writes`), and a repository
    with a promisor remote, or a checked-out submodule with one, is refused
    on a git too old to honor that (`_PROMISOR_KEYS`).
    """
    entries = list(HARDENED_CONFIG)
    repo.git.update_environment(
        GIT_NO_LAZY_FETCH="1", **_LFS_ENV, **_config_env(entries)
    )
    try:
        listed = repo.git.config("--show-scope", "-z", "--get-regexp", _LISTED_KEYS)
    except git.GitCommandError as e:
        # Exit 1 is "nothing matched", which a git that applied the
        # overrides never reports, since core.hooksPath always matches.
        if e.status != 1:
            raise
        listed = ""
    applied = False
    drivers: set[str] = set()
    # -z prints `<scope>\0<key>\n<value>\0` for each entry.
    fields = listed.split("\0")
    for scope, entry in zip(fields[0::2], fields[1::2]):
        key, _, value = entry.partition("\n")
        if key == "core.hookspath":
            applied = applied or (scope == "command" and value == os.devnull)
        elif scope not in _TRUSTED_SCOPES:
            drivers.add(key)
    if not applied:
        raise git.GitError(
            "Git 2.31 or later is required: this git ignores the configuration "
            "overrides that keep a repository's own configuration from running "
            "programs"
        )
    tracked = _Tracked(repo) if repo.working_tree_dir is not None else None
    if tracked is not None:
        _refuse_config_git_writes(repo, tracked)
    _refuse_includes_git_writes(repo, tracked)
    drivers |= _submodule_drivers(repo)
    if drivers:
        entries += sorted({_override(key) for key in drivers})
        repo.git.update_environment(**_config_env(entries))
    if not _honors_no_lazy_fetch(repo.git.version_info):
        _refuse_promisor_remote(repo.git)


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


def git_commit(
    repo: git.Repo, message: str, *, allowed_repository: Path | None = None
) -> str:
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
        autostash_note = _apply_merge_autostash(repo, allowed_repository)
    else:
        # skip_hooks: GitPython runs the repository's hooks itself, ignoring
        # the core.hooksPath override (`harden_repo`).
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


def _apply_merge_autostash(
    repo: git.Repo, allowed_repository: Path | None = None
) -> str:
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
    # A third parent holds untracked files, which `git stash apply` restores
    # with further git processes (`read-tree`, `checkout-index`) that read the
    # configuration afresh. `git merge --autostash` never records one, so
    # such a stash is kept in the stash list rather than applied.
    if len(repo.git.rev_list("--parents", "-n", "1", stash_oid).split()) > 3:
        repo.git.stash("store", "-m", "autostash", "-q", stash_oid)
        autostash.unlink()
        return (
            "\nThe autostash holds untracked files and was not applied. It is "
            'in the stash; run "git stash pop" or "git stash drop" at any time.'
        )
    try:
        # Through _rewrite_tree although nothing after it runs a driver today
        # (`git stash store` runs none): any later git command must be safe.
        # -q: without it, `git stash apply` ends by running `git status`,
        # a second process that reads the configuration afresh.
        _rewrite_tree(
            repo,
            "stash",
            "apply",
            "-q",
            stash_oid,
            allowed_repository=allowed_repository,
        )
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


def _recheck_includes(
    repo: git.Repo, command: str, allowed_repository: Path | None
) -> None:
    """`refuse_outside_includes` again, after git `command` wrote the tree.

    A write can change an included file inside the repository so that it
    includes one outside, and `harden_repo` reads the configuration with its
    includes, so this runs first. A refusal stops the call as
    `_rewrite_tree`'s re-check does.
    """
    try:
        refuse_outside_includes(repo, Path(repo.working_dir), allowed_repository)
    except (ValueError, git.GitCommandError) as e:
        raise git.GitError(
            f"Stopped: after git {command} changed the working tree, the "
            "repository no longer passes the --repository check. The "
            f"working tree was left as git {command} wrote it (a merge may "
            "still be in progress), and no further git command was run: "
            f"{e}"
        ) from e


def _rewrite_tree(
    repo: git.Repo,
    command: str,
    *args: str,
    allowed_repository: Path | None = None,
    config: str | None = None,
) -> str:
    """Run `git <command> <args>`, which writes the working tree, then re-check.

    `config`, a `name=value`, is passed as `git -c` for this command only.

    `harden_repo` reads the repository's configuration when the call opens
    the repository, but that configuration can depend on the working tree: an
    `includeIf "onbranch:..."` that a branch switch satisfies, or an include
    of an untracked path that the write starts tracking. (An include of a
    tracked path or a file in the Git directory, and a configuration file
    that is a link or a tracked path, are refused at open; this re-check
    refuses them once a write makes them so.) A
    command that writes the tree can so create or change configuration. Git
    reads configuration once per process, at start, so the command itself
    runs under what was read, provided it starts no further git process
    after its write (the strategy and the autostash are pinned so that none
    does), but every git command after it in the same call reads afresh,
    and would find filter or merge drivers that were never overridden. Every command
    that writes the tree therefore goes through here, and the drivers are
    read again before any other git command runs, whether or not it failed:
    a failed merge has written files too, and its cleanup runs git next.

    If that read fails, the overrides may be incomplete, so the call stops
    with a `GitError`, which a caller's `except GitCommandError` cleanup does
    not catch, and no further git command runs.

    The same holds for where git operates (#5599). `open_repo` checked the
    directories git uses against `allowed_repository` (`--repository`) before
    the write, and the write can change the configuration that decides them
    (above). `_pin_git_locations` keeps configuration read later from moving
    them, but the write can also change what the git directory and the index
    hold. So
    `validate_opened_repo` runs again too, after the drivers are read, as at
    open (it sees the pinned directories). A repository that no longer
    passes stops the call the same way: no git command can be trusted to
    stay inside, the cleanup included, so the tree stays as written.
    """
    try:
        runner = repo.git(c=config) if config is not None else repo.git
        return getattr(runner, command)(*args)
    finally:
        _recheck_includes(repo, command, allowed_repository)
        try:
            harden_repo(repo)
        except git.GitCommandError as e:
            raise git.GitError(
                "Stopped: the repository's configuration could not be read "
                f"again after git {command} changed the working tree. The working "
                f"tree was left as git {command} wrote it (a merge may still be in "
                f"progress), and no further git command was run: {e}"
            ) from e
        if allowed_repository is not None:
            try:
                validate_opened_repo(repo, Path(repo.working_dir), allowed_repository)
            except (ValueError, OSError, git.GitError) as e:
                raise git.GitError(
                    f"Stopped: after git {command} changed the working tree, the "
                    "repository no longer passes the --repository check. The "
                    f"working tree was left as git {command} wrote it (a merge may "
                    "still be in progress), and no further git command was run: "
                    f"{e}"
                ) from e


def git_checkout(
    repo: git.Repo, branch_name: str, *, allowed_repository: Path | None = None
) -> str:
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
    # --quiet: without it, git checks each checked-out submodule of the new
    # branch for local changes, running git inside it under its own
    # configuration; the reply below does not use git's output.
    _rewrite_tree(
        repo, "checkout", "--quiet", branch_name, allowed_repository=allowed_repository
    )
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


def _merge_failure(
    repo: git.Repo,
    error: git.GitCommandError,
    what: str,
    allowed_repository: Path | None = None,
) -> str:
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
    # Through _rewrite_tree although it is the last git command here, so a git
    # command added after it reads drivers the restored tree defines.
    _rewrite_tree(repo, "merge", "--abort", allowed_repository=allowed_repository)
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
    path the source adds or changes is checked first, by name alone, the way
    `_unsafe_index_entry` checks an index entry.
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
    *,
    allowed_repository: Path | None = None,
) -> str:
    """Merge `source_branch` into the current branch, or change nothing.

    Conservative by design (#659): the merge goes into the branch HEAD is on,
    never another, and it starts only from a clean working tree, so a merge
    that stops on conflicts is aborted and the repository is left as it was.
    The conflicts are reported for the caller to resolve by hand. By default
    only a fast-forward is allowed; `fast_forward_only=False` lets git create
    a merge commit when the branches have diverged.

    `allowed_repository` is the `--repository` the call was opened under,
    checked again after each write to the working tree (`_rewrite_tree`).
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
    # Not `repo.is_dirty()`, whose `git diff` looks inside submodules
    # (_NO_SUBMODULE_STATUS), running git under each one's own configuration.
    # A submodule's local work is therefore invisible here; a merge that would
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
    # --no-verify-signatures keep `gpg.program` from running whatever asks
    # for it (see `_LISTED_KEYS`), and --no-log keeps the message from
    # listing (and verifying) a signed tag of the merged commit.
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
        _rewrite_tree(
            repo,
            "merge",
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
            allowed_repository=allowed_repository,
            config="merge.directoryRenames=false",
        )
    except git.GitCommandError as e:
        raise ValueError(_merge_failure(repo, e, what, allowed_repository)) from e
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
        # HEAD's tree matches the index (the tree is clean), and every index
        # entry was checked when the repository was opened.
        unsafe = _unsafe_index_entry(os.fsencode(path))
        if unsafe:  # pragma: no cover  # ruled out on open, see above
            raise ValueError(f"Invalid submodule path {path!r}")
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


def validate_repo_path(repo_path: Path, allowed_repository: Path | None) -> None:
    """Validate that repo_path is within the allowed repository path.

    `allowed_repository` is the repository root `--repository` resolved to at
    startup. When it is None (the server was started without `--repository`),
    no restriction is configured and this check passes for every path, so a
    tool call may reach any repository the server process can reach.
    """
    if allowed_repository is None:
        return  # No restriction configured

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


# The git directory and common directory of each `--repository` root, as
# `record_root_git_dirs` found them when its server was created, or None when
# the root may use no git directory outside itself. Fixing the pair then, rather
# than reopening the root on every call, keeps a `.git` or `commondir` written
# into the root afterwards from naming a different repository as its own.
_ROOT_GIT_DIRS: dict[Path, tuple[Path, Path] | None] = {}


class _RootGit(git.Git):
    """`git.Git` run in its working directory as given, never env-expanded.

    `git.Git` expands `$NAME` and `~` in a str working directory whatever
    `expand_vars` says, and runs in the current directory when the expansion
    does not exist; it takes a `Path` as it is.
    """

    def __init__(self, working_dir: str | os.PathLike[str] | None = None) -> None:
        super().__init__(None if working_dir is None else Path(working_dir))


class _RootRepo(git.Repo):
    """`git.Repo` whose git commands and object reads run through `_RootGit`.

    Set as the wrapper type, so the object database and the environment
    `git.Repo` sets up use it too.
    """

    GitCommandWrapperType = _RootGit


def record_root_git_dirs(allowed_repository: Path) -> tuple[Path, Path] | None:
    """Record the git directories the `--repository` root may use outside itself.

    A root's git directory and common directory are its own when both lie
    inside it, or when the git directory outside names the root back, which
    only its owner can write:

    - a linked worktree: its git directory is `<common dir>/worktrees/<name>`,
      and that directory's `gitdir` file, which `git worktree add` writes in
      the main repository, names the root's `.git`;
    - a git directory that is its own common directory and whose own
      `config` sets `core.worktree` to the root, as `git submodule` writes it
      for a submodule checkout (`<super>/.git/modules/<name>`).

    Any other git directory outside the root (a `.git` file naming another
    repository, a `commondir` outside, `git init --separate-git-dir`) is not
    the root's own, since nothing outside the root confirms it: None is
    recorded, and every call that would use it is refused.

    A root `harden_repo` refuses records nothing: the refusal is logged, and
    the next use records the root again, so a root put right is served
    without a restart.
    """
    allowed = fixed_root(allowed_repository)
    own: tuple[Path, Path] | None = None
    try:
        with _RootRepo(allowed, expand_vars=False) as repo:
            try:
                harden_repo(repo)
            except git.GitError as refused:
                # Its refusals are plain GitErrors; a failing git command
                # (a subclass) is recorded as before.
                if type(refused) is not git.GitError:
                    raise
                logging.getLogger(__name__).warning(f"{allowed_repository}: {refused}")
                _ROOT_GIT_DIRS.pop(allowed_repository, None)
                return None
            git_dir, common_dir = (
                Path(p).resolve()
                for p in repo.git.rev_parse(
                    "--path-format=absolute", "--git-dir", "--git-common-dir"
                ).splitlines()
            )
            seen_by_gitpython = (
                Path(repo.git_dir).resolve(),
                Path(repo.common_dir).resolve(),
            )
            if seen_by_gitpython == (git_dir, common_dir) and (
                (git_dir.is_relative_to(allowed) and common_dir.is_relative_to(allowed))
                or _is_linked_worktree_of(allowed, git_dir, common_dir)
                or _is_submodule_of(repo, allowed, git_dir, common_dir)
            ):
                own = (git_dir, common_dir)
    except (git.GitError, OSError, ValueError):
        pass
    _ROOT_GIT_DIRS[allowed_repository] = own
    return own


def _is_linked_worktree_of(allowed: Path, git_dir: Path, common_dir: Path) -> bool:
    """Whether `git_dir` is the main repository's record of worktree `allowed`."""
    if git_dir.parent != common_dir / "worktrees":
        return False
    try:
        named = (git_dir / "gitdir").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    # Relative when written with `worktree.useRelativePaths`.
    return (git_dir / named).resolve() == allowed / ".git"


def _is_submodule_of(
    repo: git.Repo, allowed: Path, git_dir: Path, common_dir: Path
) -> bool:
    """Whether `git_dir` is a submodule's git directory checked out at `allowed`.

    Only `git_dir`'s own `config` is read (`--file`, so no other scope and no
    include contributes); `core.worktree` there is relative to `git_dir`.
    """
    if git_dir != common_dir:
        return False
    try:
        named = repo.git.config(
            "--file", str(git_dir / "config"), "--get", "core.worktree"
        )
    except git.GitCommandError:
        return False
    return (git_dir / named).resolve() == allowed


@cache
def _no_work_tree() -> Path:
    """A working tree for a bare repository, which git reports but never uses.

    Git refuses every command that needs a working tree when `GIT_WORK_TREE`
    is not a directory, as it does in a bare repository. The path is a name
    nothing creates, in a directory of the server's own (0700, made once and
    removed at exit), so that no other user can make it a directory.
    """
    directory = Path(tempfile.mkdtemp(prefix="mcp-git-no-work-tree-"))
    atexit.register(shutil.rmtree, directory, ignore_errors=True)
    return directory.resolve() / "none"


def validate_opened_repo(
    repo: git.Repo, repo_path: Path, allowed_repository: Path | None
) -> None:
    """Validate that the directories git opened are within the allowed repository.

    `validate_repo_path` checks only the path the caller passed. Git can then
    follow a `.git` file (`gitdir:`), a `commondir` file or `core.worktree` to
    a directory anywhere else, so the working tree, git directory and common
    directory git actually uses are checked too. The working tree must lie
    inside the allowed repository. The two git directories must lie inside it,
    or be the allowed repository's own as a pair (`record_root_git_dirs`,
    fixed when the server is created), opened from the allowed repository
    itself: a linked worktree's git directory lives under the main
    repository's `.git`, outside the worktree it serves, and only that
    worktree may use it. A repository nested inside a linked worktree whose
    `.git` names the main repository's git directory is refused.

    Both git's answer (`rev-parse`, which the tools' git commands follow) and
    GitPython's (which some tools read directly) are checked: GitPython does
    not apply `core.worktree`, so the two can differ.

    Their Git directories and common directories must be the same.

    A git directory or common directory inside the allowed repository must
    lie under a `.git` component of its path (`.git`, `.git/worktrees/<name>`,
    `.git/modules/<name>`), which git never checks out into. Anywhere else it
    is a working-tree path, and a checkout can put a link there (a tracked
    `store/logs/HEAD`) before git writes through it in the same command. A
    bare repository has no working tree, so its own directory is allowed.

    Git also reaches past those directories from inside them, so
    `_check_git_dir_contents` holds the links they contain to those git
    directories themselves, and `_check_index_entries` the paths the index
    names in the working tree.

    A refusal names only `repo_path` and what kind of directory was refused,
    never where git resolved it: that would tell the client where a link it
    cannot read leads.
    """
    if allowed_repository is None:
        return

    allowed = fixed_root(allowed_repository)

    def outside(kind: str) -> ValueError:
        return ValueError(
            f"Repository path '{repo_path}' uses a {kind} outside the allowed "
            f"repository '{allowed_repository}'"
        )

    git_dir, common_dir, bare = repo.git.rev_parse(
        "--path-format=absolute",
        "--git-dir",
        "--git-common-dir",
        "--is-bare-repository",
    ).splitlines()
    toplevel = None if bare == "true" else repo.git.rev_parse("--show-toplevel")
    no_work_tree = _no_work_tree()
    if (
        toplevel is not None
        and Path(toplevel).resolve() == no_work_tree
        and not no_work_tree.is_dir()
    ):
        # A bare repository under `_pin_git_locations`: git reports the
        # pinned path as its working tree, but uses none.
        bare, toplevel = "true", None
    working_trees = [] if toplevel is None else [toplevel]
    if repo.working_tree_dir is not None:
        working_trees.append(str(repo.working_tree_dir))
    for working_tree in map(Path, working_trees):
        if not working_tree.resolve().is_relative_to(allowed):
            raise outside("working tree")

    git_dirs = [Path(git_dir), Path(repo.git_dir)]
    common_dirs = [Path(common_dir), Path(repo.common_dir)]
    # The server reads the repository through GitPython too (its working
    # tree, which `_submodule_drivers` walks, and its object store), so both
    # must have opened the same one.
    for used, seen in (git_dirs, common_dirs):
        if used.resolve() != seen.resolve():
            raise ValueError(
                f"Repository path '{repo_path}' is read by Git as '{used}' "
                f"but by the server as '{seen}'; such a repository is not "
                "opened under --repository"
            )
    escaped = [
        p for p in git_dirs + common_dirs if not p.resolve().is_relative_to(allowed)
    ]
    if escaped:
        if allowed_repository in _ROOT_GIT_DIRS:
            own = _ROOT_GIT_DIRS[allowed_repository]
        else:
            own = record_root_git_dirs(allowed_repository)
        is_own = (
            own is not None
            and bool(working_trees)
            and all(Path(w).resolve() == allowed for w in working_trees)
            and all(p.resolve() == own[0] for p in git_dirs)
            and all(p.resolve() == own[1] for p in common_dirs)
        )
        if not is_own:
            raise outside("git directory")

    if bare != "true" and any(
        _in_working_tree_path(p.resolve(), allowed) for p in git_dirs + common_dirs
    ):
        raise _not_under_dot_git(repo_path)

    admitted = {p.resolve() for p in git_dirs + common_dirs}
    for directory in admitted:
        _check_git_dir_contents(repo_path, directory, admitted)

    _check_shared_files(repo_path, {p.resolve() for p in git_dirs + common_dirs})

    if bare != "true":
        _check_index_entries(repo, repo_path, Path(working_trees[0]))
        _check_submodule_git_dirs(repo, repo_path, allowed, outside)

    _check_outside_path_settings(repo, repo_path, allowed, git_dirs + common_dirs)


def _in_working_tree_path(directory: Path, allowed: Path) -> bool:
    """Whether `directory`, resolved, is inside `allowed` but under no `.git`."""
    return directory.is_relative_to(allowed) and not any(
        part.lower() == ".git" for part in directory.relative_to(allowed).parts
    )


def _not_under_dot_git(repo_path: Path) -> ValueError:
    return ValueError(
        f"Repository path '{repo_path}' uses a git directory that is not under "
        "a .git directory, where a checkout can write into it: not allowed "
        "with --repository"
    )


def _check_submodule_git_dirs(
    repo: git.Repo,
    repo_path: Path,
    allowed: Path,
    outside: Callable[[str], ValueError],
) -> None:
    """Hold each checked-out submodule's git directories to the allowed repository.

    Git uses a checked-out submodule's git directory as well as the opened
    repository's own, so it is held to the same boundary. A submodule whose
    `.git` is a directory in the working tree, or a file naming a git
    directory elsewhere, lies outside the directories `validate_opened_repo`
    has walked.

    A submodule is found at each gitlink in the index, then inside it at each
    of its own, the way git descends, and opened as the nested git opens it,
    with `GIT_DIR=.git` in its directory. Its git directory and common
    directory must lie inside the allowed repository, or under `modules/` in
    the opened repository's own git directory, where git absorbs a
    submodule's (a submodule root's and a linked worktree's git directory lie
    outside the root), and one inside the allowed repository must lie under
    a `.git` component of its path too. Only once both pass do
    `_check_git_dir_contents` and `_check_shared_files` hold what they
    contain to the same rules as the opened repository's own, with the
    submodule's own git directories admitted. Its working tree must be its
    own directory, where git checks it out and where an absorbed one's
    `core.worktree` points, since git descends into the submodules its
    working tree holds. A submodule git cannot open, or with no working
    tree, is not descended into: the nested git cannot look inside it either.
    """
    absorbed = Path(repo.git_dir).resolve() / "modules"
    # Called only for a repository with a working tree, which `working_dir` is.
    pending = [(Path(repo.working_dir), repo.git)]
    seen: set[Path] = set()
    while pending:
        top, top_git = pending.pop()
        try:
            # -z prints `<mode> <object> <stage>\t<path>\0` for each entry.
            listing = top_git.ls_files("-z", "--stage")
        except git.GitCommandError:
            continue  # an index git cannot read, nor can the nested git
        for entry in listing.split("\0"):
            info, _, path = entry.partition("\t")
            if not info.startswith("160000 "):
                continue
            submodule = top / path
            if not (submodule / ".git").exists():
                continue  # not checked out: git does not look inside
            resolved = submodule.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            sub_git = git.Git(submodule)
            sub_git.update_environment(**repo.git.environment(), GIT_DIR=".git")
            try:
                used = sub_git.rev_parse(
                    "--path-format=absolute", "--git-dir", "--git-common-dir"
                ).splitlines()
            except git.GitCommandError:
                continue  # not a repository git can open
            # Every directory passes the boundary before either is walked, as
            # in `validate_opened_repo`: a walk follows links into any
            # admitted directory.
            sub_admitted = list(dict.fromkeys(Path(p).resolve() for p in used))
            for directory in sub_admitted:
                if not (
                    directory.is_relative_to(allowed)
                    or directory.is_relative_to(absorbed)
                ):
                    raise outside("git directory")
                if _in_working_tree_path(directory, allowed):
                    raise _not_under_dot_git(repo_path)
            for directory in sub_admitted:
                _check_git_dir_contents(repo_path, directory, sub_admitted)
            _check_shared_files(repo_path, sub_admitted)
            try:
                # Separate from the call above, which a submodule with no
                # working tree still answers.
                toplevel = Path(sub_git.rev_parse("--show-toplevel")).resolve()
            except git.GitCommandError:
                continue  # no working tree to look inside
            if toplevel != resolved:
                raise ValueError(
                    f"Repository path '{repo_path}' uses a submodule whose "
                    "working tree is not its own directory: not allowed with "
                    "--repository"
                )
            pending.append((submodule, sub_git))


# Settings naming a file git reads as it works, keyed by the lowercase name
# `git config` lists them under.
_PATH_SETTINGS = {
    "core.attributesfile": "core.attributesFile",
    "core.excludesfile": "core.excludesFile",
    "diff.orderfile": "diff.orderFile",
}


def _expand_config_path(value: str, windows: bool = os.name == "nt") -> str | None:
    """`value` expanded the way git expands a configuration path, or None.

    Git drops a leading `:(optional)`, replaces a leading `~` or `~/` with
    `HOME` and `~user/` with that user's home directory, and a leading
    `%(prefix)/` with its own installation prefix. None stands for a value
    whose expansion is not known here (no `HOME`, an unknown user, git's
    prefix), which the caller refuses. Git for Windows looks up no named
    user, so `~user` is refused there.
    """
    value = value.removeprefix(":(optional)")
    if value.startswith("%(prefix)/"):
        return None
    if not value.startswith("~"):
        return value
    user, separator, rest = value[1:].partition("/")
    if not user:
        home = os.environ.get("HOME")
        return None if home is None else home + separator + rest
    if windows:
        return None
    expanded = os.path.expanduser(value)
    return None if expanded.startswith("~") else expanded


# Git 2.32 stopped following an in-tree `.gitattributes` that is a symbolic
# link (git/git 2ef579e2).
_MIN_REPOSITORY_GIT = (2, 32)


def _outside_path_setting(
    runner: git.Git, bases: list[Path], inside: list[Path]
) -> str | None:
    """The first of `_PATH_SETTINGS` `runner`'s repository sets outside `inside`.

    Only the repository's own scopes are read: the same settings in the
    user's global or system configuration are the user's own. A relative
    value is resolved from each of `bases` (the working tree and the git
    directory, where git may run) and must stay inside from every one.
    """
    try:
        listed = runner.config(
            "--show-scope",
            "-z",
            "--get-regexp",
            r"^(core\.attributesfile|core\.excludesfile|diff\.orderfile)$",
        )
    except git.GitCommandError as e:
        if e.status != 1:  # 1 is "nothing matched"
            raise
        return None
    fields = listed.split("\0")
    # -z prints `<scope>\0<key>\n<value>\0` for each entry.
    for scope, entry in zip(fields[0::2], fields[1::2]):
        key, _, value = entry.partition("\n")
        if scope in _TRUSTED_SCOPES:
            continue
        expanded = _expand_config_path(value)
        if expanded is None or not all(
            any((base / expanded).resolve().is_relative_to(p) for p in inside)
            for base in bases
        ):
            return _PATH_SETTINGS[key]
    return None


def _outside_include(files: list[Path], inside: list[Path]) -> bool:
    """Whether an include in `files` names a target outside `inside`.

    Each `include.path` and `includeIf.<condition>.path` counts, whatever its
    condition and whether or not its target exists, so a refusal says nothing
    about the file. A value is expanded as git expands a path
    (`_expand_config_path`; one whose expansion is not known counts as
    outside) and taken relative to the directory of the file that holds it,
    with symbolic links resolved. A target inside is read in turn, for the
    includes it holds.

    Each file is read with `--no-includes` by a git started in an empty
    directory that is no repository, so git reads that file and nothing the
    repository's own configuration names: an outside file it includes is
    never opened.
    """
    with tempfile.TemporaryDirectory(prefix="mcp-git-config-") as empty:
        reader = git.Git(empty)
        reader.update_environment(GIT_CEILING_DIRECTORIES=str(Path(empty).parent))
        pending = list(files)
        seen: set[Path] = set()
        while pending:
            file = pending.pop()
            resolved = file.resolve()
            if resolved in seen or not resolved.is_file():
                continue
            seen.add(resolved)
            try:
                listed = reader.config(
                    "--file",
                    str(file),
                    "--no-includes",
                    "-z",
                    "--get-regexp",
                    r"^include(if\..*)?\.path$",
                )
            except git.GitCommandError as e:
                if e.status != 1:  # 1 is "nothing matched"
                    raise
                continue
            # -z prints `<key>\n<value>\0` for each entry.
            for entry in filter(None, listed.split("\0")):
                value = entry.partition("\n")[2]
                expanded = _expand_config_path(value)
                if expanded is None:
                    return True
                target = file.parent / expanded
                if not any(target.resolve().is_relative_to(p) for p in inside):
                    return True
                pending.append(target)
    return False


def refuse_outside_includes(
    repo: git.Repo, repo_path: Path, allowed_repository: Path | None
) -> None:
    """Refuse a repository whose own configuration includes a file outside it.

    Under `--repository`, the repository's `.git/config` and a worktree's
    `config.worktree` may include files only inside the allowed repository
    or its git directories (`_outside_include`); includes belong in the
    user's global configuration. Run before any git command reads the
    configuration, so none reads an outside file first. The directories are
    GitPython's, read from the repository's files without running git;
    `validate_opened_repo` checks them afterwards.
    """
    if allowed_repository is None:
        return
    git_dir, common_dir = Path(repo.git_dir), Path(repo.common_dir)
    inside = [allowed_repository.resolve(), git_dir.resolve(), common_dir.resolve()]
    if _outside_include([common_dir / "config", git_dir / "config.worktree"], inside):
        raise ValueError(
            f"Repository path '{repo_path}' includes configuration from a file "
            f"outside the allowed repository '{allowed_repository}'"
        )


def _submodule_git_dirs(submodule: Path) -> tuple[Path, Path] | None:
    """The git and common directories of the submodule checked out at `submodule`.

    Read from its `.git` (a directory, or a file naming one with `gitdir:`)
    and that directory's `commondir`, without running git, so nothing in the
    submodule's configuration is read yet. None when `.git` names no
    directory, which git cannot open either.
    """
    dot_git = submodule / ".git"
    if dot_git.is_dir():
        git_dir = dot_git
    else:
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        if not text.startswith("gitdir: "):
            return None
        git_dir = submodule / text[len("gitdir: ") :].strip()
        if not git_dir.is_dir():
            return None
    common_file = git_dir / "commondir"
    if common_file.is_file():
        text = common_file.read_text(encoding="utf-8", errors="replace").strip()
        return git_dir, git_dir / text
    return git_dir, git_dir


def _check_outside_path_settings(
    repo: git.Repo, repo_path: Path, allowed: Path, git_dirs: list[Path]
) -> None:
    """Refuse a repository whose own configuration points git at files outside it.

    `_PATH_SETTINGS` make git read a file, so the repository's own
    configuration (its `.git/config`, a worktree's `config.worktree`, or a
    file either includes) may name one only inside the allowed repository
    or the repository's git directories, like every other path git uses for
    it (`_outside_path_setting`).

    Git also runs inside each checked-out submodule, under the submodule's
    own configuration (see `_submodule_drivers`), so each one, and each one
    inside it, is held to the same rule. A submodule is found the way
    `_submodule_drivers` finds it, at each gitlink in the index whose
    directory has a `.git`, and opened as the nested git opens it
    (`GIT_DIR=.git`). One whose configuration or index git cannot read is
    refused: the nested git would stop there with an error naming what it
    could not read.

    Git older than 2.32 follows an in-tree `.gitattributes` that is a
    symbolic link, tracked or not, wherever it leads, so it is refused
    (`_MIN_REPOSITORY_GIT`); later git ignores such a link.
    """
    if repo.git.version_info[:2] < _MIN_REPOSITORY_GIT:
        raise git.GitError(
            "Git 2.32 or later is required with --repository: older git reads "
            "a .gitattributes that is a symbolic link from wherever it leads"
        )
    inside = [allowed, *(p.resolve() for p in git_dirs)]

    def refuse(where: str, what: str) -> ValueError:
        return ValueError(f"Repository path '{repo_path}'{where} {what}")

    outside = f"to a file outside the allowed repository '{allowed}'"

    key = _outside_path_setting(
        repo.git, [Path(repo.working_dir), Path(repo.git_dir)], inside
    )
    if key is not None:
        raise refuse("", f"sets {key} {outside}")
    if repo.working_tree_dir is None:
        return
    top = Path(repo.working_tree_dir)
    pending = [(top, repo.git)]
    seen: set[Path] = set()
    while pending:
        directory, runner = pending.pop()
        where = (
            ""
            if directory == top
            else f" has a submodule at {directory.relative_to(top).as_posix()!r} that"
        )
        try:
            # -z prints `<mode> <object> <stage>\t<path>\0` for each entry.
            listing = runner.ls_files("-z", "--stage")
        except git.GitCommandError as e:
            if directory == top:
                raise
            raise refuse(where, "has an index git cannot read") from e
        for entry in listing.split("\0"):
            info, _, path = entry.partition("\t")
            if not info.startswith("160000 "):
                continue
            submodule = directory / path
            dirs = _submodule_git_dirs(submodule)
            if dirs is None:
                continue  # not checked out, or not a repository git can open
            resolved = submodule.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            sub_where = (
                f" has a submodule at {submodule.relative_to(top).as_posix()!r} that"
            )
            sub_files = [dirs[1] / "config", dirs[0] / "config.worktree"]
            try:
                outside_include = _outside_include(sub_files, inside)
            except git.GitCommandError as e:
                raise refuse(sub_where, "has a configuration git cannot read") from e
            if outside_include:
                raise refuse(sub_where, f"includes configuration from a file {outside}")
            sub_git = git.Git(submodule)
            sub_git.update_environment(**repo.git.environment(), GIT_DIR=".git")
            try:
                key = _outside_path_setting(sub_git, [submodule, dirs[0]], inside)
            except git.GitCommandError as e:
                raise refuse(sub_where, "has a configuration git cannot read") from e
            if key is not None:
                raise refuse(sub_where, f"sets {key} {outside}")
            pending.append((submodule, sub_git))


def _unsafe_index_entry(entry: bytes, windows: bool = os.name == "nt") -> bool:
    """Whether git would read index entry `entry` from outside the working tree.

    Git reads each entry's file at the working tree joined with the entry, and
    checks the entry only when it writes one (`git add`), never when it reads
    the index. An entry is refused the way `git add` refuses it: absolute, or
    with an empty, `.`, `..` or `.git` component. On Windows `\\` separates
    components too, a `:` makes a drive or stream path, and a component's
    trailing dots and spaces are dropped by the file system, so `...` or
    `.git.` count as well.
    """
    for component in re.split(rb"[/\\]" if windows else rb"/", entry):
        if windows:
            if b":" in component:
                return True
            component = component.rstrip(b". ")
        if component in (b"", b".", b"..") or component.lower() == b".git":
            return True
    return False


# A directory junction's reparse tag. `stat` defines the name only on Windows,
# the one platform whose `lstat` reports `st_reparse_tag`.
_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003


def _linked_component(path: bytes) -> bool | None:
    """What a leading component of an index entry is in the working tree.

    True for a symbolic link, or on Windows a directory junction (which
    `lstat` does not follow either, and reports by its reparse tag); False for
    an ordinary directory, below which the entry's next component is checked;
    None for anything else, missing included, below which git reads nothing.
    """
    try:
        status = os.lstat(path)
    except OSError:
        return None
    if (
        stat.S_ISLNK(status.st_mode)
        or getattr(status, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT
    ):
        return True
    return False if stat.S_ISDIR(status.st_mode) else None


def _behind_a_link(
    working_tree: bytes, entry: bytes, checked: dict[bytes, bool | None]
) -> bool:
    """Whether a leading component of `entry` is a link in `working_tree`.

    `checked` holds each prefix already looked at, so an index with many
    entries in one directory costs one `lstat` per directory, not per entry.
    """
    prefix = b""
    for component in entry.split(b"/")[:-1]:
        prefix = prefix + b"/" + component if prefix else component
        if prefix not in checked:
            checked[prefix] = _linked_component(os.path.join(working_tree, prefix))
        linked = checked[prefix]
        if linked is not False:
            return bool(linked)
    return False


def _check_index_entries(repo: git.Repo, repo_path: Path, working_tree: Path) -> None:
    """Refuse an index naming a path outside the working tree.

    The index is read through `git ls-files`, so a split index's shared part
    and a sparse index's collapsed directories are listed as git uses them.
    `:(top)` lists the whole index wherever GitPython runs git from.

    Every entry is judged by its spelling (`_unsafe_index_entry`). An unmerged
    entry (stage 1, 2 or 3) is also refused when a leading component of it is
    a symbolic link in the working tree: git's combined diff of an entry with
    stages 2 and 3 reads its file through the link, wherever that points. A
    stage-0 entry behind a link is left alone. Git checks the path before it
    reads one (it shows the entry as deleted), and a repository that replaced
    a tracked directory with a link holds such entries until it commits. Git
    makes no unmerged entry behind a link itself: a merge that meets one moves
    the link aside.
    """
    listed = repo.git.ls_files(
        "-z", "--stage", "--full-name", "--", ":(top)", stdout_as_string=False
    )
    root = os.fsencode(working_tree)
    checked: dict[bytes, bool | None] = {}
    for record in listed.split(b"\0"):
        if not record:
            continue
        # `<mode> <object> <stage>\t<path>`: the path is everything after the tab.
        info, _, entry = record.partition(b"\t")
        if _unsafe_index_entry(entry):
            reason = "that git would read outside the working tree"
        elif not info.endswith(b" 0") and _behind_a_link(root, entry, checked):
            reason = "that git would read through a symbolic link in the working tree"
        else:
            continue
        # repr: the name is the repository's own, and escaped it carries
        # no line breaks or terminal control sequences into the result.
        name = entry.decode("utf-8", errors="replace")
        raise ValueError(
            f"Repository path '{repo_path}' has an index entry {name!r} {reason}"
        )


def _check_shared_files(repo_path: Path, admitted: Collection[Path]) -> None:
    """Refuse a file in a git directory that shares its contents with another.

    Git writes some files in a git directory in place: it appends to a reflog
    (`logs/HEAD`, `logs/refs/...`), and truncates and rewrites `MERGE_MSG`,
    `MERGE_HEAD`, `MERGE_MODE`, `COMMIT_EDITMSG` and `FETCH_HEAD`. A file
    hard-linked to one elsewhere takes that write there. (The rest it writes
    to a lock file renamed over the old one, which leaves another link
    alone.) So a regular file with more than one hard link is refused in
    each git directory in `admitted` (the repository's git directory and
    common directory, resolved), and in whatever a link or junction in it
    leads to, as git follows those.

    Object stores (`_in_object_store`) are exempt: a local clone hard-links
    every file of the store it clones, and git only ever adds a file to a
    store, by rename. The exemption holds only where git never writes in
    place, so a link that leads into a store holding shared files, or onto a
    directory holding such a store, is refused too, as is a link to a shared
    file.

    A real `hooks` directory is part of the git directory, so its files are
    checked like any other (without following a link in it); a `hooks` that
    is a link or junction is not followed.
    """

    def refused(entry: str, why: str) -> ValueError:
        return ValueError(
            f"Repository path '{repo_path}' has '{entry}' in its git directory, "
            f"{why}: not allowed with --repository"
        )

    # Directory links, and the store directories holding shared files,
    # judged against each other once the walk has seen them all.
    linked: list[tuple[str, Path]] = []
    shared: set[Path] = set()
    # Each directory to scan, and whether links in it are followed.
    pending = [(d, True) for d in admitted]
    visited = set(admitted)
    while pending:
        current, follow = pending.pop()
        in_store = _in_object_store(current, admitted)
        try:
            with os.scandir(current) as scan:
                entries = list(scan)
        except OSError as err:
            raise refused(str(current), f"which cannot be read ({err.strerror})")
        for entry in entries:
            if entry.is_symlink() or entry.is_dir():
                target = Path(entry.path).resolve()
                if not follow and (entry.is_symlink() or target != Path(entry.path)):
                    continue
                if current in admitted and entry.name == "hooks":
                    if target != Path(entry.path):
                        continue
                    follow_inside = False
                else:
                    follow_inside = follow
                if target.is_dir():
                    if target != Path(entry.path):
                        linked.append((entry.path, target))
                    if target not in visited:
                        visited.add(target)
                        pending.append((target, follow_inside))
                elif target.is_file() and target.stat().st_nlink > 1:
                    raise refused(entry.path, "which leads to a shared file")
            elif os.lstat(entry.path).st_nlink > 1:
                if not in_store:
                    raise refused(entry.path, "a file with more than one hard link")
                shared.add(current)
    for entry_path, target in linked:
        if any(s.is_relative_to(target) or target.is_relative_to(s) for s in shared):
            raise refused(entry_path, "which leads to a shared object store")


def _in_object_store(path: Path, admitted: Collection[Path]) -> bool:
    """Whether directory `path` lies in an object store of a git directory.

    The store is `objects` at the top of an admitted git directory, or at the
    top of a submodule's under its `modules` (`git submodule add` of a local
    path hard-links that one too); nothing under a `logs` directory, where git
    appends, counts. Judged within the innermost admitted directory holding
    `path`: a git directory placed inside another's store (a linked
    worktree's at `<common>/objects/<name>`) is not a store itself, so the
    files git writes in place at its top are checked.
    """
    holders = [d for d in admitted if path.is_relative_to(d)]
    if not holders:
        return False
    parts = path.relative_to(max(holders, key=lambda d: len(d.parts))).parts
    return (
        bool(parts)
        and "logs" not in parts
        and (parts[0] == "objects" or (parts[0] == "modules" and "objects" in parts))
    )


# Files in a git directory that name more object stores for git to read: an
# alternate's objects are read as the repository's own, from wherever it is.
_ALTERNATES = ("alternates", "http-alternates")


@contextmanager
def _own_object_store(repo: git.Repo, *, writes: bool = False) -> Iterator[None]:
    """Run `repo`'s git on its own objects only, whatever its alternates say.

    `_check_git_dir_contents` refuses an alternates entry when the repository
    is opened, but the file can be rewritten before git reads an object, and
    git has no setting that turns alternates off. So git is pointed
    (`GIT_OBJECT_DIRECTORY`) at a new, private directory holding a link to
    each of the repository's loose-object directories and to its `pack`
    directory, and nothing else: git reads the alternates list from that
    directory's `info/alternates`, which does not exist. On Windows the links
    are directory junctions, which need no privilege.

    A loose-object directory the repository lacks yet gets no entry for a
    call that only reads, so git finds nothing there, as in the store
    itself: such a call writes nothing to the repository, and works on a
    store it cannot write to. (`_GIT_LOCK` keeps another call from creating
    one meanwhile.)

    Git follows the links for writing too: a new loose object is written to
    a temporary file in its own `xx` directory and renamed there, and a pack
    in `pack`, so what git writes lands in the repository's store. Git would
    create a missing `xx` inside the private directory, where the object
    would be lost, so for a call that `writes`, every name has an entry:
    each directory the repository lacks is created first, as git would on
    its first write to it, and one that cannot be created is held by an
    empty file, so that a write into it fails as it would in the store.

    GitPython's persistent `git cat-file` processes are stopped before and
    after, so none reads with the environment it does not belong to.
    """
    # Resolved: a linked worktree's common directory reads `<git dir>/../..`,
    # and a junction's target is not a path Windows collapses `..` in.
    objects = Path(repo.common_dir).resolve() / "objects"
    own = Path(tempfile.mkdtemp(prefix="mcp-git-objects-"))
    links: list[Path] = []
    placeholders: list[Path] = []
    try:
        for name in [f"{i:02x}" for i in range(256)] + ["pack"]:
            target = objects / name
            entry = own / name
            if writes:
                try:
                    target.mkdir(exist_ok=True)
                except OSError:
                    pass
            if not target.is_dir():
                if writes:
                    entry.touch()
                    placeholders.append(entry)
                continue
            if sys.platform != "win32":
                os.symlink(target, entry, target_is_directory=True)
            else:  # pragma: no cover  # Windows only; the coverage gate runs on Linux
                _winapi.CreateJunction(str(target), str(entry))
            links.append(entry)
        repo.git.clear_cache()
        with repo.git.custom_environment(GIT_OBJECT_DIRECTORY=str(own)):
            try:
                yield
            finally:
                repo.git.clear_cache()
    finally:
        # Each link is removed as a link, so what it names is never touched.
        for link in links:
            if sys.platform != "win32":
                os.unlink(link)
            else:  # pragma: no cover  # Windows only; the coverage gate runs on Linux
                os.rmdir(link)
        for placeholder in placeholders:
            os.unlink(placeholder)
        os.rmdir(own)


# What a tool call or prompt has to undo when it ends: `open_repo` enters a
# repository's `_own_object_store` here, since most tools never close the
# repository they open.
_CALL: ContextVar[ExitStack | None] = ContextVar("_CALL", default=None)
# Whether the running tool can write objects (`writes_objects`).
_WRITES: ContextVar[bool] = ContextVar("_WRITES", default=False)


@contextmanager
def _one_call() -> Iterator[None]:
    """Scope one tool call or prompt; what it entered in `_CALL` ends with it."""
    with ExitStack() as stack:
        token = _CALL.set(stack)
        try:
            yield
        finally:
            _CALL.reset(token)


def _read_own_objects_for_call(repo: git.Repo) -> None:
    """Run `repo`'s git through `_own_object_store` until the call ends."""
    stack = _CALL.get()
    if stack is None:
        raise RuntimeError("a repository opened under --repository needs _one_call()")
    stack.enter_context(_own_object_store(repo, writes=_WRITES.get()))


def _check_git_dir_contents(
    repo_path: Path, directory: Path, admitted: Collection[Path]
) -> None:
    """Refuse what in a git directory leads git outside it.

    `admitted` holds the git directories `validate_opened_repo` accepted for
    the repository (its git directory and common directory, resolved);
    `directory` is one of them.

    - An alternate object store (`objects/info/alternates`, and
      `http-alternates`), of any kind: under `--repository`, a repository
      reads only its own objects.
    - A symbolic link that resolves outside every admitted git directory: a
      link at `objects`, `refs`, `logs`, `index`, `HEAD`, `hooks` or anything
      else in a git directory is followed by git, for reading and for writing.
      Leading into the working tree is not enough: a checkout can put a link
      to anywhere at that spot before git writes through it in the same
      command (a reflog appended through `logs` into the working tree).
    - A directory that resolves outside them, which is what a Windows
      directory junction is: `is_symlink()` is false for one and `is_dir()`
      true, and git follows it as it follows a link. Every directory is
      judged by where it resolves rather than by detecting a junction
      (`is_junction()` exists only from Python 3.12): an ordinary directory
      resolves to itself, inside the directory being walked, and passes.

    `hooks` gets no exemption: no hook runs (`HARDENED_CONFIG`), but git
    writes through a `hooks` link like any other (a reflog, when `logs`
    leads back into the git directory and a branch is named `hooks`).

    A link or directory that is allowed is walked where it resolves, since
    git follows it there and on into any link inside it; each directory is
    walked once, so a cycle of links ends, and one whose target is gone
    (a dangling link or junction) is not walked.

    A refusal names the entry found in the git directory, never where it
    resolves: resolving follows every link on the way, including ones that
    are not the repository's, and the server would report where they lead.
    """
    for name in _ALTERNATES:
        alternates = directory / "objects" / "info" / name
        if alternates.is_file():
            lines = alternates.read_text(encoding="utf-8", errors="replace")
            if any(
                line.strip() and not line.startswith("#") for line in lines.split("\n")
            ):
                raise ValueError(
                    f"Repository path '{repo_path}' uses '{alternates}': "
                    "alternate object stores are not allowed with --repository"
                )
    pending = [directory]
    visited = {directory}
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as scan:
                entries = list(scan)
        except OSError as err:
            raise ValueError(
                f"Repository path '{repo_path}' has '{current}' in its git "
                f"directory, which cannot be read ({err.strerror}): not allowed "
                "with --repository"
            ) from err
        for entry in entries:
            if not (entry.is_symlink() or entry.is_dir()):
                continue
            target = Path(entry.path).resolve()
            if not any(target.is_relative_to(d) for d in admitted):
                raise ValueError(
                    f"Repository path '{repo_path}' has '{entry.path}' in its "
                    "git directory, which leads outside it: not allowed "
                    "with --repository"
                )
            if target.is_dir() and target not in visited:
                visited.add(target)
                pending.append(target)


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


def reports_failures(fn: Callable[_P, str]) -> Callable[_P, str]:
    """Run a tool function alone, inside `reported_to_model()`.

    `wraps` keeps the signature, which is what `MCPServer` reads to build the
    tool's input schema.
    """

    @wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> str:
        with _GIT_LOCK, _one_call(), reported_to_model():
            return fn(*args, **kwargs)

    return wrapper


def writes_objects(fn: Callable[_P, str]) -> Callable[_P, str]:
    """Mark a tool that writes to the repository, so its object store can be."""

    @wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> str:
        token = _WRITES.set(True)
        try:
            return fn(*args, **kwargs)
        finally:
            _WRITES.reset(token)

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
        self._pinned: frozenset[str] = frozenset()

    def pin(self, **variables: str) -> None:
        """Set `variables` for every git command this runs, for good.

        They describe where this repository is (`_pin_git_locations`), so
        they are not reported by `environment()`: a git run for another
        repository built from it (`_submodule_drivers`) must not inherit them.
        """
        self.update_environment(**variables)
        self._pinned |= frozenset(variables)

    def environment(self) -> dict[str, str]:
        return {
            name: value
            for name, value in super().environment().items()
            if name not in self._pinned
        }


class _LiteralRepo(git.Repo):
    """A `git.Repo` whose git commands run in the directory it was opened at.

    Opened with `expand_vars=False` and an absolute path, a repository path is
    taken literally: neither a `$NAME` nor a leading `~` in it becomes the
    value of the server's environment, in the directory opened, in where its
    commands run, or in an error.
    """

    GitCommandWrapperType = _LiteralGit


def _pin_git_locations(repo: git.Repo, allowed_repository: Path | None) -> None:
    """Fix where git works for the rest of the call, before it is checked.

    The git directory, common directory and working tree git resolves when
    the call opens the repository are pinned for every git command of the
    call (`GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE`, which outrank the
    configuration and the `.git` and `commondir` files), so configuration
    read later cannot move them. `validate_opened_repo`, run next, checks
    exactly what is pinned. A bare repository has no working tree to pin,
    and no git setting keeps one from being configured later, so its working
    tree is pinned to `_no_work_tree()`, where git refuses a command that
    needs one, as in any bare repository. Git clears all three for the git it
    runs inside a submodule, which finds the submodule's own repository as
    before.

    Only under `--repository`, where there is a boundary to keep.
    """
    if allowed_repository is None:
        return
    git_dir, common_dir, bare = repo.git.rev_parse(
        "--path-format=absolute",
        "--git-dir",
        "--git-common-dir",
        "--is-bare-repository",
    ).splitlines()
    work_tree = (
        _no_work_tree() if bare == "true" else repo.git.rev_parse("--show-toplevel")
    )
    # open_repo opens every repository as a _LiteralRepo.
    assert isinstance(repo.git, _LiteralGit)
    repo.git.pin(
        GIT_DIR=str(Path(git_dir).resolve()),
        GIT_COMMON_DIR=str(Path(common_dir).resolve()),
        GIT_WORK_TREE=str(Path(work_tree).resolve()),
    )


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

    # The git directories the root may use outside itself are fixed now, not
    # read again from the root on each call.
    if (
        repository is not None
        and record_root_git_dirs(repository) is None
        # Not recorded when the root was refused, which is logged.
        and repository in _ROOT_GIT_DIRS
    ):
        logging.getLogger(__name__).warning(
            f"{repository}: its Git directory is outside it and is not a "
            "linked worktree's or a submodule's, so tool calls that use it "
            "will be refused"
        )

    def open_repo(repo_path: str) -> git.Repo:
        path = Path(repo_path)
        validate_repo_path(path, repository)
        # Opened at exactly the path checked above. GitPython expands a leading
        # `~` in a relative path whatever `expand_vars` says, so it is made
        # absolute first, which leaves nothing for it to expand.
        repo = _LiteralRepo(path.absolute(), expand_vars=False)
        try:
            refuse_outside_includes(repo, path, repository)
            # First, so that no git command run for the repository, the
            # confinement checks' included, runs a program it names.
            harden_repo(repo)
            _pin_git_locations(repo, repository)
            validate_opened_repo(repo, path, repository)
            if repository is not None:
                # Last, once the directories it links to have been checked.
                _read_own_objects_for_call(repo)
                # Git takes a directory with no `objects` as a Git directory
                # once GIT_OBJECT_DIRECTORY is set, so but for the pinned
                # locations it could find a different repository than the one
                # just hardened and checked. Checked again under the variable
                # every later command runs with, which also confirms git and
                # GitPython still open the same repository.
                validate_opened_repo(repo, path, repository)
        except Exception:
            repo.close()
            raise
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
            _one_call(),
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
            _one_call(),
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
    @writes_objects
    def commit(
        repo_path: RepoPath,
        message: Annotated[str, Field(description="The commit message")],
    ) -> str:
        return git_commit(open_repo(repo_path), message, allowed_repository=repository)

    @server.tool(
        name=GitTools.ADD.value,
        description="Adds file contents to the staging area",
        annotations=writes(destructive=False, idempotent=True),
        structured_output=False,
    )
    @reports_failures
    @writes_objects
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
    @writes_objects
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
            open_repo(repo_path), max_count, start_timestamp, end_timestamp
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
    @writes_objects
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
    @writes_objects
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
        return git_checkout(
            open_repo(repo_path), branch_name, allowed_repository=repository
        )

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
    @writes_objects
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
            allowed_repository=repository,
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
        return git_branch(open_repo(repo_path), branch_type, contains, not_contains)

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
