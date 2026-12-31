# mcp-server-git: A git MCP server

<!-- mcp-name: io.github.modelcontextprotocol/server-git -->

## Overview

A Model Context Protocol server for Git repository interaction and automation. This server provides tools to read, search, and manipulate Git repositories via Large Language Models.

Source: https://github.com/modelcontextprotocol/servers/tree/main/src/git

Requires MCP Python SDK 2.x (`mcp>=2.4,<3`). The server is built on the SDK's high-level `MCPServer`: each tool is a typed Python function, and the SDK derives its input schema from the signature.

Please note that mcp-server-git is currently in early development. The functionality and available tools are subject to change and expansion as we continue to develop and improve the server.

### Tools

Every tool's `repo_path` is taken literally: neither a leading `~` nor `$NAME` or `${NAME}` is expanded, and a relative path is relative to the server's working directory.

1. `git_status`
   - Shows the working tree status
   - Input:
     - `repo_path` (string): Path to Git repository
   - Returns: Current status of working directory as text output

2. `git_diff_unstaged`
   - Shows changes in working directory not yet staged
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `context_lines` (number, optional): Number of context lines to show, at least 0 (default: 3)
   - Returns: Diff output of unstaged changes

3. `git_diff_staged`
   - Shows changes that are staged for commit
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `context_lines` (number, optional): Number of context lines to show, at least 0 (default: 3)
   - Returns: Diff output of staged changes

4. `git_diff`
   - Shows differences between branches or commits, or across a revision range
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `target` (string): Target branch or commit to compare with, or a revision range: `a..b` (from `a` to `b`) or `a...b` (from the merge base of `a` and `b` to `b`). An omitted endpoint means `HEAD`; each endpoint must resolve and cannot start with `-`
     - `context_lines` (number, optional): Number of context lines to show, at least 0 (default: 3)
     - `paths` (string[], optional): Limit the diff to these files and directories, relative to the repository root (or absolute inside it). Omitted or empty, the diff covers every change
   - Returns: Diff output comparing the working tree with target, or the two endpoints of a range with each other
   - Each of `paths` is a literal name, not a pattern: `*.txt` selects only a file with that name, and `[a].txt` or `:x` can be selected by its own. A directory selects everything under it, and `.` the whole repository. The paths `git_diff_summary` lists can be passed as they are
   - A path with no changes, or one that does not exist, adds nothing to the diff and is not an error. A path outside the repository is refused, and a symbolic link is selected as itself, never followed. A renamed file appears as a rename only when both its old and its new path are selected; with one of them it appears as deleted or as new

5. `git_diff_summary`
   - Lists the changed files with their added and deleted line counts, and none of their content: which files changed, and by how much, without the patch
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `scope` (string): What to summarize: `unstaged` (the changes `git_diff_unstaged` shows), `staged` (those `git_diff_staged` shows) or `revision` (those `git_diff` shows for `target`)
     - `target` (string, optional): The revision or revision range to compare with, as for `git_diff`. Required with scope `revision`; an error with any other scope, rather than ignored
   - Returns: Structured content that follows the tool's `outputSchema`, with the same JSON in the text block:

     ```json
     {
       "files": [
         { "path": "src/example.py", "added": 4, "deleted": 2 },
         { "path": "image.bin", "added": null, "deleted": null },
         { "path": "new-name.txt", "added": 0, "deleted": 0, "old_path": "old-name.txt" }
       ]
     }
     ```

   - The counts are those of `git diff --numstat`. They are `null` for a binary file, and `old_path` is present only for a file Git reports as renamed or copied. Every changed file is listed, with no filtering or truncation; `files` is empty when nothing changed. As in the other diff tools, untracked files are not included and a submodule is one entry, for its commit
   - A path is given as it is, relative to the repository root, with no quoting, so it can contain a tab or a newline. Each byte sequence in it that is not valid UTF-8 is shown as U+FFFD (`�`), as in the other tools' output, so such a path cannot be passed back to `git_add`
   - While a merge has conflicts, a conflicted file is listed with counts of 0 (Git marks it as unmerged), and with scope `unstaged` it is listed a second time with the counts of its working-tree content against the current branch's version

6. `git_commit`
   - Records changes to the repository
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `message` (string): Commit message
   - Returns: Confirmation with new commit hash; an error if nothing is staged (as `git commit` without `--allow-empty`), except while a merge is in progress (`MERGE_HEAD` present), where git also allows an empty commit. While a merge is in progress the commit concludes it: its parents are `HEAD` and every `MERGE_HEAD` commit, and the merge state is cleared
   - A staged file whose name is not valid UTF-8 is committed like any other. A file added with `git add --intent-to-add` has no staged content, so it is left out of the commit, as under `git commit`
   - Refuses to conclude a merge that has an autostash (`.git/MERGE_AUTOSTASH`, left by `git merge --autostash`), and changes nothing: it does not reapply the stashed changes, so conclude that merge with `git commit`, which does

7. `git_add`
   - Adds file contents to the staging area
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `files` (string[]): Non-empty array of file paths to stage; `["."]` stages everything
   - Returns: Confirmation of staged files, or a message saying nothing was staged when the call left the index unchanged

8. `git_reset`
   - Unstages all staged changes, as `git reset` does: files in the working tree keep their contents, and a merge, cherry-pick or revert in progress is ended (a merge's autostash moves to the stash list)
   - Input:
     - `repo_path` (string): Path to Git repository
   - Returns: Confirmation of reset operation

9. `git_log`
   - Shows the commit log, newest commit first. With only `repo_path` it returns the latest commits; the two timestamps are optional filters for a date range
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `max_count` (number, optional): Maximum number of commits to show, at least 1 (default: 10)
     - `start_timestamp` (string, optional): Only show commits at or after this time; omit for no lower bound. A `YYYY-MM-DD` date means the start of that day. Accepts ISO 8601 format (e.g., '2024-01-15T14:30:25'), relative dates (e.g., '2 weeks ago', 'yesterday'), or absolute dates (e.g., '2024-01-15', 'Jan 15 2024')
     - `end_timestamp` (string, optional): Only show commits at or before this time; omit for no upper bound. A `YYYY-MM-DD` date means the end of that day, so the same date in both timestamps covers that whole day. Accepts ISO 8601 format (e.g., '2024-01-15T14:30:25'), relative dates (e.g., '2 weeks ago', 'yesterday'), or absolute dates (e.g., '2024-01-15', 'Jan 15 2024')
     - Without a time, a date in any form other than `YYYY-MM-DD` means the current time of day on that date. Times are in the time zone of the server's process unless they carry an offset. As in `git log`, the filter compares the commit date, which can differ from the author date shown in the output (after a rebase, for example)
   - Returns: `Commit history:` followed by one entry per commit (hash, author, date and message), newest first. When a timestamp filter matches no commits, the text says so and suggests omitting both timestamps, rather than returning an empty history

10. `git_create_branch`
    - Creates a new branch
    - Inputs:
      - `repo_path` (string): Path to Git repository
      - `branch_name` (string): Name of the new branch. A name `git branch` refuses, such as `HEAD`, is an error
      - `base_branch` (string, optional): Branch, tag or commit SHA to create from (defaults to the current branch, or to the current commit when HEAD is detached)
    - Returns: Confirmation of branch creation, naming the base branch, or the short SHA when the base is a commit
11. `git_checkout`
   - Switches branches
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `branch_name` (string): Name of branch to checkout
   - Returns: Confirmation of branch switch, or `HEAD is now detached at <short sha>` when `branch_name` is not a branch (a sha, tag or other revision)
   - Behaves as `git checkout` does: it overwrites an ignored file the target tracks, and a target that has a file where a checked-out submodule is deletes the submodule's directory, with any edited, untracked or ignored files in it. A path Git refuses to write is reported as Git's error, with nothing changed
12. `git_merge`
   - Merges a branch into the current branch, or changes nothing
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `source_branch` (string): Branch, tag or commit to merge into the current branch (check out the branch to merge into first with `git_checkout`)
     - `fast_forward_only` (boolean, optional): Only fast-forward, failing if the branches have diverged (default `true`). `false` lets Git create a merge commit when they have
   - Returns: `Fast-forwarded`, `Merged ... with merge commit <short sha>`, or `Already up to date`
   - Refuses a detached HEAD, a working tree with uncommitted changes and a merge already in progress. A merge that stops on conflicts is aborted (`git merge --abort`) and the error names the conflicting files, so HEAD and the tracked files are left as they were (as with `git merge --abort`, an ignored file the merge overwrote before stopping, or a replaced submodule's files, are not restored); a merge Git refuses outright (an untracked file in the way, a path Git refuses to write) is reported as Git's error, with nothing changed
   - Otherwise behaves as `git merge` does. A fast-forward does not overwrite an ignored local file the source tracks (`--no-overwrite-ignore`), but a merge commit does, as Git does; and a source that has a file where a checked-out submodule is deletes the submodule's directory, with any edited, untracked or ignored files in it. Move such files, or save that work and run `git submodule deinit <path>`, first
13. `git_show`
   - Shows the contents of a commit, or of a file or directory at a revision
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `revision` (string): The revision (commit hash, branch name, tag) or object spec (`HEAD:path/to/file`) to show. A path is read as `git show` reads it: a directory may end in `/`, as the tool's own directory listing prints it (`HEAD:src/`), and a path starting with `./` is taken from the repository root (`HEAD:./`, `HEAD:./README.md`)
   - Returns: Contents of the specified commit, file content, or directory listing
   - A submodule is listed by name in its directory, with no `/`. Its path (`HEAD:path/to/submodule`) is an error that names the commit it records, since that commit belongs to the submodule's own repository
   - A merge commit is shown as `git show` shows it: a `Merge:` line names its parents, and the patch is Git's combined diff (`diff --cc`), holding only the hunks that differ from every parent, such as a resolved conflict, an edit made while merging, or edits from two parents that Git merged close together. A clean merge therefore usually shows no patch, though it brought changes in: `git_diff` with the target `<merge>^..<merge>` shows them

14. `git_branch`
   - List Git branches
   - Inputs:
     - `repo_path` (string): Path to the Git repository.
     - `branch_type` (string): Whether to list local branches ('local'), remote branches ('remote') or all branches('all').
     - `contains` (string, optional): The commit sha that branch should contain. Do not pass anything to this param if no commit sha is specified
     - `not_contains` (string, optional): The commit sha that branch should NOT contain. Do not pass anything to this param if no commit sha is specified
   - Returns: One branch name per line, with none of `git branch`'s markers, colors or detached-HEAD entry, so each can be passed as is to `git_checkout`, `git_diff`, `git_show` or `git_merge`. Local branches are bare (`main`); remote ones are `origin/main` for 'remote' and `remotes/origin/main` for 'all'. A remote's default-branch pointer is listed as `origin/HEAD`

15. `git_remote`
   - Lists the repository's remotes with their fetch and push URLs, like `git remote -v`
   - Inputs:
     - `repo_path` (string): Path to the Git repository.
   - Returns: One line per remote and direction, `<name>\t<url> (fetch)` or `(push)` (a partial clone's fetch line ends with its filter, such as ` [blob:none]`), or `No remotes configured`
   - A credential embedded in a URL is never returned: the whole userinfo of a URL such as `https://user:token@host/...` or `https://token@host/...` is shown as `<redacted>`, and so is every query value (`?private_token=<redacted>`, keeping the parameter names) and a non-empty fragment (`#<redacted>`). An SSH username (`ssh://git@host/...`) is kept, since it names an account rather than authenticating one; a password after it is redacted. A remote-helper address (`https::https://user:token@host/...`) has its inner URL redacted the same way; an address after `<transport>::` that is not a URL, such as the command line of an `ext::` remote, is shown as `<transport>::<redacted>`. A scheme-relative address (`//user:token@host/...`) is redacted like a URL: its userinfo, query values and fragment are shown as `<redacted>`, and it is shown as `//<redacted>` when a `?` or `#` comes before the userinfo's `@`. A URL where a `?` or `#` comes before the userinfo's `@` (`https://host?t=a@b`) cannot be split safely, so it is shown as `https://<redacted>`. A token carried as a path segment (`https://host/token/SECRET/r.git`) is not redacted, since it cannot be told apart from a repository name. A value that holds a URL anywhere but at its start (` https://user:token@host/...`, with leading whitespace) cannot be split safely, so it is shown as `<redacted>`; a remote name holding a tab is matched against the configured names, so the URL after it is still redacted. scp-style addresses (`git@host:path`) and local paths are shown as configured, and a `file://` URL keeps its `?` and `#` parts, which belong to a local file name. A line that cannot be parsed is shown as `<redacted>`, and if a configured remote URL (or `insteadOf` rewrite) contains a newline, which git itself refuses, the tool returns an error instead of a listing.

### Protocol versions

The server speaks both eras of the Model Context Protocol over stdio, with nothing to configure: a **2026-07-28** client (discovered with `server/discover`, no session) and a **2025-11-25** client (the `initialize` handshake). The client's first request decides which. Tools behave the same in both.

Roots is deprecated in 2026-07-28, and this server never asks a client for Roots in either era: repository access comes from `--repository` alone, or, with no `--repository`, from each tool call's `repo_path`. Methods the 2026-07-28 specification removes, such as `ping`, are answered only on a 2025-11-25 connection.

### Errors

- **A tool that fails** returns a result with `isError: true` whose text is `Error executing tool <name>: <message>`, so the model can read it and correct the call. This covers git errors (an unknown revision, a failed command), a `repo_path` that is not a repository or is outside `--repository`, the flag-injection guards, and arguments that do not match the tool's input schema.
- **An unknown tool name** is a protocol error, JSON-RPC `-32602` (`Unknown tool: <name>`), as the specification requires in both eras. Before 2.0.0 it was an `isError` result.

### Prompts

Beside its tools, the server offers two prompts, which a client typically shows the user as slash commands. Each reads the repository when it is requested and returns one user message that embeds the changes, ready to send to the model. They open the repository the way the tools do, so `--repository` confines them too, and the same flag-injection guards apply. They behave the same in both protocol eras.

1. `git_commit_message`
   - Asks the model for a commit message for the staged changes
   - Arguments:
     - `repo_path` (string, required): Path to the Git repository
   - Returns: A message embedding the staged diff and asking for a commit message, or one saying nothing is staged

2. `git_summarize_changes`
   - Asks the model to summarize the working tree's changes, or the diff against a branch or commit
   - Arguments:
     - `repo_path` (string, required): Path to the Git repository
     - `target` (string, optional): Branch or commit to diff against. Without it, the working tree's status and its staged and unstaged diffs are summarized
   - Returns: A message embedding those changes and asking for a summary, or one saying there are none

A prompt request that fails (a `repo_path` that is not a repository or is outside `--repository`, an unknown `target`, a `target` starting with `-`) is a JSON-RPC `-32602` error carrying the message a tool would report, since `prompts/get` has no `isError` result.

## Installation

Requires **Python 3.11 or newer**. `uvx` fetches a suitable interpreter on its own; with pip, install into an environment on 3.11 or later.

### Using uv (recommended)

When using [`uv`](https://docs.astral.sh/uv/) no specific installation is needed. We will
use [`uvx`](https://docs.astral.sh/uv/guides/tools/) to directly run *mcp-server-git*.

### Using PIP

Alternatively you can install `mcp-server-git` via pip:

```
pip install mcp-server-git
```

After installation, you can run it as a script using:

```
python -m mcp_server_git
```

## Security model

The server follows Git's own security model: the repository it operates on is trusted. Point this server only at repositories you trust as much as you would trust running `git` in them yourself. Like Git, the server runs the programs a repository's configuration and hooks name, and does not consider a repository from an untrusted source safe to work in ([Git's SECURITY section](https://git-scm.com/docs/git#_security)). Git's own ownership check (`safe.directory`) is the boundary: by default Git refuses a repository owned by another user.

`--repository` limits which repository a tool call can name; it does not make an untrusted repository safe. What the server does defend against is the model: a tool call whose arguments reach outside `--repository`, inject an option into a Git command, or expose a credential (such as one in a remote URL) is a vulnerability. Every URL quoted in an error a tool or prompt returns is redacted as `git_remote` redacts its URLs, since a failed Git command can name the remote it used. A repository's own configuration, hooks, attributes or contents making Git run a program, or reach outside the repository, is not, because Git behaves the same way. See [`SECURITY.md`](../../SECURITY.md).

- **Other tools that write files.** If an agent can also write into the repository's `.git` directory (through a filesystem server with that directory allowed, for example), it can change that configuration, and the git server then runs what it names. Do not combine the two unless you accept that.
- **The Docker image** sets `safe.directory '*'`, which turns Git's ownership check off: every repository you mount into it is trusted.

Earlier releases also tried to defend against hostile repository content. That hardening is gone ([#5839](https://github.com/modelcontextprotocol/servers/issues/5839)): a repository's hooks, filters and drivers run, its configuration is read, and what its contents point at is followed, as under Git itself. `git_merge` and `git_checkout` are likewise no stricter than `git merge` and `git checkout` ([#5845](https://github.com/modelcontextprotocol/servers/issues/5845)): a merge commit can overwrite an ignored file the source tracks, and a merge or checkout that replaces a checked-out submodule deletes its files.

## Configuration

> [!IMPORTANT]
> **Without `--repository`, the server reads and writes any Git repository the server process can reach.** Each tool call names its own `repo_path`, and that holds for the tools that change a repository too (`git_add`, `git_commit`, `git_reset`, `git_create_branch`, `git_checkout`, `git_merge`). `--repository` is the only confinement the server offers: it never asks the client for Roots, in either protocol era. Set `--repository` whenever the server is used with prompts or content that are not fully trusted. It admits the whole enclosing repository, not only the directory you name, as the next paragraph describes.

`--repository` (`-r`) accepts any path inside a Git working tree. At startup the server walks up to the enclosing repository root, the way `git rev-parse --show-toplevel` does, so `--repository .` works when a shared config is launched from any subdirectory of the repository. A path inside the repository therefore allows tool calls anywhere in that repository, not only under the subdirectory given. A path that does not exist, or is not inside a Git repository, is logged as a one-line error at startup. So is a path inside a Git directory (a repository's `.git`, or a directory laid out as one, which a repository can track), since Git would take that directory's `core.worktree` as the root, which can be any directory, `/` included: the server refuses to start rather than serve that root. The root the server serves is always the path given or one of its ancestors. A bare repository is accepted at its own path, which is its root.

With `--repository` set, the server's `instructions` (in the `initialize` result for a 2025-11-25 client, and the `server/discover` result for a 2026-07-28 client) name that repository root, with symbolic links resolved, and tell the model to pass exactly that path as `repo_path`: for example, `This server is confined to the Git repository at /home/me/project. Pass exactly that path as repo_path to every tool and prompt: a path outside that repository is refused.` A client that gives the server's instructions to its model therefore needs no path in the user's prompt. `repo_path` is still required on every tool and prompt. Without `--repository` the server sends no instructions.

A tool call's `repo_path` (and a prompt's) must be inside that repository root, and that is what `--repository` checks. The path is resolved first, with symbolic links in it followed, so a `..` or a link anywhere in the path that leads outside the root is refused, as is any other repository. A repository inside the root, the root itself included, is then used as Git opens it: where its own contents lead (a `.git` file or `commondir` naming a Git directory elsewhere, `core.worktree`, alternate object stores such as a `--shared` clone's, a linked worktree's or a submodule's Git directory, links in `.git`) is not checked, as Git does not check it either (see [Security model](#security-model)). A submodule is one entry of its superproject, which the tools report and stage by its commit and never descend into; run a tool on the submodule's own path to work inside it.

The root itself is fixed when the server starts, as the directory its path resolved to then (the path the `instructions` name): if that path is later a symbolic link, another directory or nothing, because the root was renamed or removed, each call made after that is refused rather than served from whatever is there now, until the server is restarted. A replacement that happens while a call is in progress is not covered: that call can still reach what replaced the root.

### A repository's own programs

The server runs Git in a repository the way you would run it yourself (see [Security model](#security-model)): the hooks, filter and merge drivers, Git LFS settings, signing settings and `core.fsmonitor` that a repository's configuration names run as they would under Git itself. What the server still sets, on every Git command it runs, keeps the tools' output and behavior predictable for the model; it is a correctness choice, not a security boundary:

- Diffs pass `--no-ext-diff` and `--no-textconv`, so a diff is Git's own patch of the stored content, not what `diff.external`, `diff.<driver>.command` or a `diff.<driver>.textconv` filter would print.
- `git_status`, `git_diff_unstaged`, `git_diff` and `git_diff_summary` (except with scope `staged`) pass `--ignore-submodules=dirty`, and `status.submoduleSummary` is `false` and `diff.submodule` is `short` (through `GIT_CONFIG_COUNT`), so a submodule is reported by its commit alone: one whose checked-out commit moved is still reported, as a `Subproject commit` line in a diff, but changes inside one are not, so run the tool on the submodule's path to see them.
- `core.pager` is `cat`; `submodule.recurse` and `merge.autoStash` are `false`, so `git_checkout` and `git_merge` do not carry into submodules or stash local changes behind the tool's back; `git_merge` also empties the target branch's `branch.<name>.mergeOptions`, so it cannot add a strategy of its own. `git_merge` also passes `--no-gpg-sign`, `--no-verify-signatures` and `--no-log`, so a merge never waits on a signing prompt the model cannot answer and its message is the one line the tool writes.
- `git_commit` runs no hooks and signs nothing, whatever `commit.gpgSign` says, as it always has. It does not reapply a merge's autostash, so it refuses to conclude a merge that has one (see `git_commit` above).

Git older than 2.31 ignores `GIT_CONFIG_COUNT`, so there the repository's own values of those settings apply. Git LFS files check out as their content, as under `git checkout`, and a partial clone fetches a missing object from its promisor remote as Git does.

### Commit identity

`git_commit` has no identity setting of its own. It takes the author and the committer from the same places `git commit` does, in this order:

1. The server process's environment: `GIT_AUTHOR_NAME` and `GIT_AUTHOR_EMAIL` for the author, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` for the committer. The author and the committer are resolved separately, so set all four (usually to the same name and email).
2. `user.name` and `user.email` from Git config: the repository's `.git/config`, then `~/.gitconfig`, then `$XDG_CONFIG_HOME/git/config` (by default `~/.config/git/config`), then `/etc/gitconfig`.

Unlike `git commit`, the server does not refuse to commit when neither is set. It falls back to the operating-system user and host name, so a commit made in a container is recorded as something like `app <app@3f2a1b9c8d7e>`. A local install usually finds your own `~/.gitconfig`; a Docker container has none, so give it an identity explicitly.

For a local command (`uvx`, `python -m mcp_server_git`), add an `env` block to the server's entry in your client configuration:

```json
"mcpServers": {
  "git": {
    "command": "uvx",
    "args": ["mcp-server-git", "--repository", "path/to/git/repo"],
    "env": {
      "GIT_AUTHOR_NAME": "Your Name",
      "GIT_AUTHOR_EMAIL": "you@example.com",
      "GIT_COMMITTER_NAME": "Your Name",
      "GIT_COMMITTER_EMAIL": "you@example.com"
    }
  }
}
```

For Docker, pass the variables to `docker run` with `-e`, as the Docker examples below do. Alternatively, mount your gitconfig read-only in place of the four `-e` pairs. The image runs as the unprivileged `app` user, whose home is `/home/app`, so it goes at `/home/app/.gitconfig`:

```json
"args": [
  "run", "--rm", "-i",
  "--mount", "type=bind,src=/Users/username/.gitconfig,dst=/home/app/.gitconfig,readonly",
  "--mount", "type=bind,src=/Users/username,dst=/Users/username",
  "mcp/git"
]
```

The commit's dates follow `git commit` too: the current time, unless `GIT_AUTHOR_DATE` or `GIT_COMMITTER_DATE` is set in the server's environment. Git itself parses them, so any format in `git commit`'s DATE FORMATS works (ISO 8601 such as `2026-01-01T00:00:00Z`, RFC 2822, or Git's internal `@<timestamp> <offset>`), and a value Git rejects fails the commit with Git's error.

### Usage with Claude Desktop

Add this to your `claude_desktop_config.json`:

<details>
<summary>Using uvx</summary>

```json
"mcpServers": {
  "git": {
    "command": "uvx",
    "args": ["mcp-server-git", "--repository", "path/to/git/repo"]
  }
}
```
</details>

<details>
<summary>Using docker</summary>

* Note: replace '/Users/username' with a path that you want to be accessible by this tool
* Note: the `-e` lines set the identity `git_commit` records; see [Commit identity](#commit-identity)
* Note: the image runs as the unprivileged `app` user, not root, and trusts every repository mounted into it (`safe.directory '*'`), since a bind mount rarely shows up owned by that user. On a Linux host, where a bind mount keeps the host's file ownership, add `"--user", "1000:1000"` (your own `id -u` and `id -g`) before `mcp/git` so the server can write to the repository and its commits leave files you own; with `--user`, mount a gitconfig at `/.gitconfig` rather than `/home/app/.gitconfig`, or use the `-e` lines. Docker Desktop on macOS and Windows needs neither.

```json
"mcpServers": {
  "git": {
    "command": "docker",
    "args": [
      "run", "--rm", "-i",
      "-e", "GIT_AUTHOR_NAME=Your Name",
      "-e", "GIT_AUTHOR_EMAIL=you@example.com",
      "-e", "GIT_COMMITTER_NAME=Your Name",
      "-e", "GIT_COMMITTER_EMAIL=you@example.com",
      "--mount", "type=bind,src=/Users/username,dst=/Users/username",
      "mcp/git"
    ]
  }
}
```
</details>

<details>
<summary>Using pip installation</summary>

```json
"mcpServers": {
  "git": {
    "command": "python",
    "args": ["-m", "mcp_server_git", "--repository", "path/to/git/repo"]
  }
}
```
</details>

### Usage with VS Code

For quick installation, use one of the one-click install buttons below...

[![Install with UV in VS Code](https://img.shields.io/badge/VS_Code-UV-0098FF?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=git&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22mcp-server-git%22%5D%7D) [![Install with UV in VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-UV-24bfa5?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=git&config=%7B%22command%22%3A%22uvx%22%2C%22args%22%3A%5B%22mcp-server-git%22%5D%7D&quality=insiders)

[![Install with Docker in VS Code](https://img.shields.io/badge/VS_Code-Docker-0098FF?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=git&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22--rm%22%2C%22-i%22%2C%22--mount%22%2C%22type%3Dbind%2Csrc%3D%24%7BworkspaceFolder%7D%2Cdst%3D%2Fworkspace%22%2C%22mcp%2Fgit%22%5D%7D) [![Install with Docker in VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Docker-24bfa5?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=git&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22--rm%22%2C%22-i%22%2C%22--mount%22%2C%22type%3Dbind%2Csrc%3D%24%7BworkspaceFolder%7D%2Cdst%3D%2Fworkspace%22%2C%22mcp%2Fgit%22%5D%7D&quality=insiders)

For manual installation, you can configure the MCP server using one of these methods:

**Method 1: User Configuration (Recommended)**
Add the configuration to your user-level MCP configuration file. Open the Command Palette (`Ctrl + Shift + P`) and run `MCP: Open User Configuration`. This will open your user `mcp.json` file where you can add the server configuration.

**Method 2: Workspace Configuration**
Alternatively, you can add the configuration to a file called `.vscode/mcp.json` in your workspace. This will allow you to share the configuration with others.

> For more details about MCP configuration in VS Code, see the [official VS Code MCP documentation](https://code.visualstudio.com/docs/copilot/customization/mcp-servers).

```json
{
  "servers": {
    "git": {
      "command": "uvx",
      "args": ["mcp-server-git"]
    }
  }
}
```

For Docker installation:

```json
{
  "mcp": {
    "servers": {
      "git": {
        "command": "docker",
        "args": [
          "run",
          "--rm",
          "-i",
          "--mount", "type=bind,src=${workspaceFolder},dst=/workspace",
          "mcp/git"
        ]
      }
    }
  }
}
```

### Usage with [Zed](https://github.com/zed-industries/zed)

Add to your Zed settings.json:

<details>
<summary>Using uvx</summary>

```json
{
  "context_servers": {
    "mcp-server-git": {
      "command": "uvx",
      "args": ["mcp-server-git"]
    }
  }
}
```
</details>

<details>
<summary>Using pip installation</summary>

```json
{
  "context_servers": {
    "mcp-server-git": {
      "command": "python",
      "args": ["-m", "mcp_server_git"]
    }
  }
}
```
</details>

### Usage with [Zencoder](https://zencoder.ai)

1. Go to the Zencoder menu (...)
2. From the dropdown menu, select `Agent Tools`
3. Click on the `Add Custom MCP`
4. Add the name (i.e. git) and server configuration from below, and make sure to hit the `Install` button

<details>
<summary>Using uvx</summary>

```json
{
    "command": "uvx",
    "args": ["mcp-server-git", "--repository", "path/to/git/repo"]
}
```
</details>

## Streamable HTTP

The server talks over stdio by default. With `--transport streamable-http` it
runs on its own as an HTTP service instead, serving one MCP endpoint, `/mcp`,
to any number of clients of either protocol era:

```sh
uvx mcp-server-git --transport streamable-http --repository path/to/git/repo
```

It listens on `127.0.0.1:3001` unless `HOST` and `PORT` say otherwise (for
example `PORT=8080`); `HOST=0.0.0.0` exposes it to every machine that can reach
this one, so set it deliberately. Point a client at the URL, such as
`http://127.0.0.1:3001/mcp`, instead of giving it a command:

```json
{
  "mcpServers": {
    "git": { "type": "http", "url": "http://127.0.0.1:3001/mcp" }
  }
}
```

Every other option works as it does over stdio; `--repository` matters more here, since any client that can reach the port can use the server. A browser page from any origin but localhost is refused with `403`, whatever `HOST` is, to guard against DNS rebinding; on loopback the SDK also checks each request's `Host` header.

## Debugging

You can use the MCP inspector to debug the server. For uvx installations:

```
npx @modelcontextprotocol/inspector uvx mcp-server-git
```

Or if you've installed the package in a specific directory or are developing on it:

```
cd path/to/servers/src/git
npx @modelcontextprotocol/inspector uv run mcp-server-git
```

Running `tail -n 20 -f ~/Library/Logs/Claude/mcp*.log` will show the logs from the server and may
help you debug any issues.

## Development

### Tests and coverage

The test suite drives `serve()` in-process through an MCP `ClientSession`
(see `tests/conftest.py`), and `tests/test_eras.py` runs a `Client` against it
as a 2026-07-28 and as a 2025-11-25 client. From `src/git`:

```bash
uv run --frozen pytest                 # the tests
uv run --frozen pytest --cov --cov-report=term-missing --cov-report=json
```

The second command adds branch coverage of `src/mcp_server_git`, printed per
file and written to `coverage.json` (ignored by git). Every file must stay at
or above 90% of its lines and 90% of its branches. Code that cannot be reached
is marked `# pragma: no cover  # <reason>` rather than lowering that bar.

### Trying changes in a client

There are two ways to try your changes in a client:

1. Run the MCP inspector to test your changes. See [Debugging](#debugging) for run instructions.

2. Test using the Claude desktop app. Add the following to your `claude_desktop_config.json`:

### Docker

```json
{
  "mcpServers": {
    "git": {
      "command": "docker",
      "args": [
        "run",
        "--rm",
        "-i",
        "-e", "GIT_AUTHOR_NAME=Your Name",
        "-e", "GIT_AUTHOR_EMAIL=you@example.com",
        "-e", "GIT_COMMITTER_NAME=Your Name",
        "-e", "GIT_COMMITTER_EMAIL=you@example.com",
        "--mount", "type=bind,src=/Users/username/Desktop,dst=/projects/Desktop",
        "--mount", "type=bind,src=/path/to/other/allowed/dir,dst=/projects/other/allowed/dir,ro",
        "--mount", "type=bind,src=/path/to/file.txt,dst=/projects/path/to/file.txt",
        "mcp/git"
      ]
    }
  }
}
```

### UVX
```json
{
"mcpServers": {
  "git": {
    "command": "uv",
    "args": [
      "--directory",
      "/<path to mcp-servers>/mcp-servers/src/git",
      "run",
      "mcp-server-git"
    ]
    }
  }
}
```

## Build

Docker build:

```bash
cd src/git
docker build -t mcp/git .
```

## License

This MCP server is licensed under the MIT License. This means you are free to use, modify, and distribute the software, subject to the terms and conditions of the MIT License. For more details, please see the LICENSE file in the project repository.
