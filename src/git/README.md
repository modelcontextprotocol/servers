# mcp-server-git: A git MCP server

<!-- mcp-name: io.github.modelcontextprotocol/server-git -->

## Overview

A Model Context Protocol server for Git repository interaction and automation. This server provides tools to read, search, and manipulate Git repositories via Large Language Models.

Source: https://github.com/modelcontextprotocol/servers/tree/main/src/git

Requires MCP Python SDK 2.x (`mcp>=2.3,<3`). The server is built on the SDK's high-level `MCPServer`: each tool is a typed Python function, and the SDK derives its input schema from the signature.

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
     - `context_lines` (number, optional): Number of context lines to show (default: 3)
   - Returns: Diff output of unstaged changes

3. `git_diff_staged`
   - Shows changes that are staged for commit
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `context_lines` (number, optional): Number of context lines to show (default: 3)
   - Returns: Diff output of staged changes

4. `git_diff`
   - Shows differences between branches or commits, or across a revision range
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `target` (string): Target branch or commit to compare with, or a revision range: `a..b` (from `a` to `b`) or `a...b` (from the merge base of `a` and `b` to `b`). An omitted endpoint means `HEAD`; each endpoint must resolve and cannot start with `-`
     - `context_lines` (number, optional): Number of context lines to show (default: 3)
   - Returns: Diff output comparing the working tree with target, or the two endpoints of a range with each other

5. `git_commit`
   - Records changes to the repository
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `message` (string): Commit message
   - Returns: Confirmation with new commit hash; an error if nothing is staged (as `git commit` without `--allow-empty`), except while a merge is in progress (`MERGE_HEAD` present), where git also allows an empty commit. While a merge is in progress the commit concludes it: its parents are `HEAD` and every `MERGE_HEAD` commit, and the merge state is cleared

6. `git_add`
   - Adds file contents to the staging area
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `files` (string[]): Non-empty array of file paths to stage; `["."]` stages everything
   - Returns: Confirmation of staged files, or a message saying nothing was staged when the call left the index unchanged

7. `git_reset`
   - Unstages all staged changes
   - Input:
     - `repo_path` (string): Path to Git repository
   - Returns: Confirmation of reset operation

8. `git_log`
   - Shows the commit log, newest commit first. With only `repo_path` it returns the latest commits; the two timestamps are optional filters for a date range
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `max_count` (number, optional): Maximum number of commits to show, at least 1 (default: 10)
     - `start_timestamp` (string, optional): Only show commits at or after this time; omit for no lower bound. Accepts ISO 8601 format (e.g., '2024-01-15T14:30:25'), relative dates (e.g., '2 weeks ago', 'yesterday'), or absolute dates (e.g., '2024-01-15', 'Jan 15 2024')
     - `end_timestamp` (string, optional): Only show commits at or before this time; omit for no upper bound. Accepts ISO 8601 format (e.g., '2024-01-15T14:30:25'), relative dates (e.g., '2 weeks ago', 'yesterday'), or absolute dates (e.g., '2024-01-15', 'Jan 15 2024')
   - Returns: `Commit history:` followed by one entry per commit (hash, author, date and message), newest first. When a timestamp filter matches no commits, the text says so and suggests omitting both timestamps, rather than returning an empty history

9. `git_create_branch`
   - Creates a new branch
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `branch_name` (string): Name of the new branch
     - `base_branch` (string, optional): Branch, tag or commit SHA to create from (defaults to the current branch, or to the current commit when HEAD is detached)
   - Returns: Confirmation of branch creation, naming the base branch, or the short SHA when the base is a commit
10. `git_checkout`
   - Switches branches
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `branch_name` (string): Name of branch to checkout
   - Returns: Confirmation of branch switch, or `HEAD is now detached at <short sha>` when `branch_name` is not a branch (a sha, tag or other revision)
   - Refuses a target that has a file (or anything but a directory) at a checked-out submodule's path or at a directory above it, under any spelling the filesystem treats as the same name: Git would delete the submodule's directory, with any edited, untracked or ignored files in it. Save that work and run `git submodule deinit <path>` first
11. `git_merge`
   - Merges a branch into the current branch, or changes nothing
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `source_branch` (string): Branch, tag or commit to merge into the current branch (check out the branch to merge into first with `git_checkout`)
     - `fast_forward_only` (boolean, optional): Only fast-forward, failing if the branches have diverged (default `true`). `false` lets Git create a merge commit when they have
   - Returns: `Fast-forwarded`, `Merged ... with merge commit <short sha>`, or `Already up to date`
   - Refuses a detached HEAD, a working tree with uncommitted changes, a merge already in progress, a merge that would overwrite an ignored local file, whether it fast-forwards or makes a merge commit, and a source whose tree names a path Git refuses to write (one with an empty, `.`, `..` or `.git` component), before any such path is looked up on disk. A merge that stops on conflicts is aborted (`git merge --abort`) and the error names the conflicting files, so the repository is left as it was
   - Directory renames are not followed: a file the source adds in a directory the current branch renamed is merged at the path the source gave it
   - Refuses, whether it fast-forwards or makes a merge commit, a source that has changed a checked-out submodule's path, or a directory above it, into a file (or anything but a directory), under any spelling the filesystem treats as the same name: Git would delete the submodule's directory, with any edited, untracked or ignored files in it. Save that work and run `git submodule deinit <path>` first. A submodule that is not checked out, that the source only removes, or that only the current branch added, is merged as usual
12. `git_show`
   - Shows the contents of a commit, or of a file or directory at a revision
   - Inputs:
     - `repo_path` (string): Path to Git repository
     - `revision` (string): The revision (commit hash, branch name, tag) or object spec (`HEAD:path/to/file`) to show
   - Returns: Contents of the specified commit, file content, or directory listing

13. `git_branch`
   - List Git branches
   - Inputs:
     - `repo_path` (string): Path to the Git repository.
     - `branch_type` (string): Whether to list local branches ('local'), remote branches ('remote') or all branches('all').
     - `contains` (string, optional): The commit sha that branch should contain. Do not pass anything to this param if no commit sha is specified
     - `not_contains` (string, optional): The commit sha that branch should NOT contain. Do not pass anything to this param if no commit sha is specified
   - Returns: One branch name per line, with none of `git branch`'s markers, colors or detached-HEAD entry, so each can be passed as is to `git_checkout`, `git_diff`, `git_show` or `git_merge`. Local branches are bare (`main`); remote ones are `origin/main` for 'remote' and `remotes/origin/main` for 'all'. A remote's default-branch pointer is listed as `origin/HEAD`

14. `git_remote`
   - Lists the repository's remotes with their fetch and push URLs, like `git remote -v`
   - Inputs:
     - `repo_path` (string): Path to the Git repository.
   - Returns: One line per remote and direction, `<name>\t<url> (fetch)` or `(push)` (a partial clone's fetch line ends with its filter, such as ` [blob:none]`), or `No remotes configured`
   - A credential embedded in a URL is never returned: the whole userinfo of a URL such as `https://user:token@host/...` or `https://token@host/...` is shown as `<redacted>`, and so is every query value (`?private_token=<redacted>`, keeping the parameter names) and a non-empty fragment (`#<redacted>`). An SSH username (`ssh://git@host/...`) is kept, since it names an account rather than authenticating one; a password after it is redacted. A remote-helper address (`https::https://user:token@host/...`) has its inner URL redacted the same way. A URL where a `?` or `#` comes before the userinfo's `@` (`https://host?t=a@b`) cannot be split safely, so it is shown as `https://<redacted>`. A token carried as a path segment (`https://host/token/SECRET/r.git`) is not redacted, since it cannot be told apart from a repository name. A value that holds a URL anywhere but at its start (` https://user:token@host/...`, with leading whitespace) cannot be split safely, so it is shown as `<redacted>`; a remote name holding a tab is matched against the configured names, so the URL after it is still redacted. scp-style addresses (`git@host:path`) and local paths are shown as configured, and a `file://` URL keeps its `?` and `#` parts, which belong to a local file name. A line that cannot be parsed is shown as `<redacted>`, and if a configured remote URL (or `insteadOf` rewrite) contains a newline, which git itself refuses, the tool returns an error instead of a listing.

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

`--repository` limits which repository a tool call can name; it does not make an untrusted repository safe. What the server does defend against is the model: a tool call whose arguments reach outside `--repository`, inject an option into a Git command, or expose a credential (such as one in a remote URL) is a vulnerability. A repository's own configuration, hooks, attributes or contents making Git run a program, or reach outside the repository, is not, because Git behaves the same way. See [`SECURITY.md`](../../SECURITY.md).

- **Other tools that write files.** If an agent can also write into the repository's `.git` directory (through a filesystem server with that directory allowed, for example), it can change that configuration, and the git server then runs what it names. Do not combine the two unless you accept that.
- **The Docker image** sets `safe.directory '*'`, which turns Git's ownership check off: every repository you mount into it is trusted.

The overrides described under [A repository's own programs](#a-repositorys-own-programs), and the checks under [Configuration](#configuration) on where a repository's own contents lead, predate this model. They are not a security boundary, and they are being removed ([#5839](https://github.com/modelcontextprotocol/servers/issues/5839)).

## Configuration

> [!IMPORTANT]
> **Without `--repository`, the server reads and writes any Git repository the server process can reach.** Each tool call names its own `repo_path`, and that holds for the tools that change a repository too (`git_add`, `git_commit`, `git_reset`, `git_create_branch`, `git_checkout`, `git_merge`). `--repository` is the only confinement the server offers: it never asks the client for Roots, in either protocol era. Set `--repository` whenever the server is used with prompts or content that are not fully trusted. It admits the whole enclosing repository, not only the directory you name, as the next paragraph describes.

`--repository` (`-r`) accepts any path inside a Git working tree. At startup the server walks up to the enclosing repository root, the way `git rev-parse --show-toplevel` does, so `--repository .` works when a shared config is launched from any subdirectory of the repository. A path inside the repository therefore allows tool calls anywhere in that repository, not only under the subdirectory given. A path that does not exist, or is not inside a Git repository, is logged as a one-line error at startup. So is a path inside a Git directory (a repository's `.git`, or a directory laid out as one, which a repository can track), since Git would take that directory's `core.worktree` as the root, which can be any directory, `/` included: the server refuses to start rather than serve that root. The root the server serves is always the path given or one of its ancestors. A bare repository is accepted at its own path, which is its root.

With `--repository` set, the server's `instructions` (in the `initialize` result for a 2025-11-25 client, and the `server/discover` result for a 2026-07-28 client) name that repository root, with symbolic links resolved, and tell the model to pass exactly that path as `repo_path`: for example, `This server is confined to the Git repository at /home/me/project. Pass exactly that path as repo_path to every tool and prompt: a path outside that repository is refused.` A client that gives the server's instructions to its model therefore needs no path in the user's prompt. `repo_path` is still required on every tool and prompt. Without `--repository` the server sends no instructions.

A tool call's `repo_path` must be inside that repository, and so must the directories Git then uses for it: a repository nested inside whose `.git` file, `commondir` or `core.worktree` points outside is refused. The `--repository` root itself may use a Git directory outside it only when that directory names the root back. A linked worktree's Git directory lives under the main repository's `.git` (`.git/worktrees/<name>`), and the main repository's record of the worktree names the root back. Only the worktree itself may use that directory, so a repository nested in the worktree whose `.git` names it, or the main repository's `.git`, is refused. A submodule checkout can be the `--repository` too, or any root whose Git directory's own `config` sets `core.worktree` back to it, as a submodule's (`.git/modules/<name>` in the superproject) does. Any other root whose `.git` file or `commondir` names a directory outside it, including one made with `git init --separate-git-dir`, is refused on every call, and the server logs a warning saying so at startup. The root itself is fixed when the server starts, as the directory its path resolved to then (the path the `instructions` name): if that path is later a symbolic link, another directory or nothing, because the root was renamed or removed, each call made after that is refused rather than served from whatever is there now, until the server is restarted. A replacement that happens while a call is in progress is not covered: that call can still reach what replaced the root. The root's Git directory and common directory are fixed when the server starts too: if the root's `.git` is later replaced, or gains a `commondir`, so that Git would use a different directory outside the root, the call is refused. With `--repository` set, the server also refuses a repository whose Git directory:

- holds a file with more than one hard link, anywhere in it or in what a link in it leads to (other than a linked `hooks` directory), outside its object stores (`objects`, and a submodule's under `modules`). Git appends to a reflog in place, and rewrites files such as `MERGE_MSG` and `COMMIT_EDITMSG` in place, so such a file hard-linked to a file elsewhere would take that write there. A local clone hard-links the object store it clones, which is allowed, so a link that leads into or onto an object store holding such files is refused instead.
- names alternate object stores (`objects/info/alternates` or `objects/info/http-alternates` with any entry), wherever they are. A clone made with `--reference` or `--shared` therefore cannot be used under `--repository`; `git repack -a -d` and then deleting `objects/info/alternates` makes it self-contained.
- holds a symbolic link (at `objects`, `refs`, `logs`, `index`, `HEAD`, `hooks` or anywhere else in it) that resolves outside the repository's Git directories: that Git directory, or, for a linked worktree, the main repository's `.git` it shares. A link into the working tree is refused too, since Git writes through a link and a checkout can change what a working-tree path holds first. A link that stays inside is followed, and what it leads to is checked the same way. `hooks` is no exception, although no hook runs: a `hooks` directory or hook script linked elsewhere, such as to a shared hooks directory or to a script in the working tree, is refused (Git's `core.hooksPath` setting shares hooks without a link).
- holds a Windows directory junction that resolves outside those Git directories, anywhere in it. A junction is judged like a symbolic link: one that stays inside is followed and what it leads to is checked.

The same holds for the Git directory of each checked-out submodule (and each submodule inside one), which Git uses too: a submodule whose `.git` names a Git directory outside the allowed repository, or whose Git directory holds a hard-linked file, a link or a junction that the rules above refuse, or lies inside the allowed repository but not under a `.git` directory (as the next paragraph describes), is refused too, as is a submodule whose working tree (its `core.worktree`) is not its own directory. A submodule's Git directory absorbed into the repository's own (`.git/modules/<name>`, where `git submodule` puts it) is allowed, including when the `--repository` root is itself a submodule checkout or a linked worktree whose Git directory lies outside it.

A Git directory or common directory inside the allowed repository must also lie under a `.git` directory (`.git`, `.git/worktrees/<name>`, `.git/modules/<name>`, and so on), which Git never checks out into. One anywhere else, such as a `.git` file naming `gitdir: store`, or a `commondir` naming a folder elsewhere in the repository, is an ordinary working-tree path that a checkout can write a link into before Git writes through it, so it is refused. A bare repository is its own Git directory and has no working tree, so it is allowed.

A refusal names only the `repo_path` given and the kind of directory refused (a working tree or Git directory outside the allowed repository), or the link or junction found in the Git directory, never where Git resolved it.

It also refuses a repository whose index (`.git/index`) names a path Git would read outside the working tree: an entry that is absolute, or has an empty, `.`, `..` or `.git` component (on Windows also one with a `:`, or with `\` as a separator), which is what `git add` refuses to write; or an unmerged entry (one recorded during a conflict) below a symbolic link in the working tree (on Windows also a directory junction), which Git's diff of a conflicted file reads through the link. Git reads an index as it finds it, so a hand-written one could otherwise make `git_diff_unstaged`, `git_diff`, `git_status` and the prompts show files outside the repository. An entry that is not unmerged is accepted below a link, since Git shows it as deleted rather than read it: a repository that replaced a tracked directory with a link holds such entries until it commits. For the same reason, every Git command the server runs, with or without `--repository`, sets `core.untrackedCache` to `false`: the untracked cache is kept in the index and names the directories `git status` lists, so Git scans the working tree instead.

It also refuses a repository whose own configuration (its `.git/config`, a worktree's `config.worktree`, or a file either includes) sets `core.attributesFile`, `core.excludesFile` or `diff.orderFile` to a file outside the repository and its Git directory. The value is expanded as Git expands it (a leading `~` or `~user`; one starting with `%(prefix)` is refused), and a relative path must stay inside from both the working tree and the Git directory. Git reads those files as it works, so they are held to the same boundary as the rest of the repository. Each checked-out submodule (and each submodule inside one) is held to the same rule, since Git runs inside it under its own configuration; a submodule whose configuration or index Git cannot read is refused. The same settings in your global or system configuration are used as usual.

Under `--repository`, a repository's own configuration (and a checked-out submodule's) may not include a file outside the repository: an `include.path` or `includeIf.<condition>.path` whose target is outside the repository and its Git directory is refused, whatever its condition and whether or not the file exists. Put includes in your global configuration instead.

It also refuses a repository that Git and the server open as two different ones. Under `--repository` the server points Git at an object directory of its own, so that no alternate object store is read, and Git could then take a `.git` inside a bare repository's directory as the repository. The locations pinned below keep Git on the repository that was checked (a command that needs a working tree then fails, as in any bare repository), and the checks run again once that directory is in place, as a second guard.

These checks run when a tool call opens the repository, on the working tree, Git directory and common directory Git resolves then, and those three are then pinned for every Git command of the call (`GIT_WORK_TREE`, `GIT_DIR` and `GIT_COMMON_DIR`, which outrank the configuration and the `.git` and `commondir` files). Configuration Git reads later in the call therefore cannot move them. A bare repository stays without a working tree for the whole call: Git refuses a command that needs one, as in any bare repository. The checks also run again after each Git command in the call that writes the working tree (`git_checkout`, `git_merge` and the `git merge --abort` after a conflict, and the autostash `git_commit` reapplies when it concludes a merge), since such a write can change what the Git directory and the index hold. If the repository no longer passes, the call stops with an error before it runs another Git command, and the working tree stays as that command wrote it; a merge that conflicted is then still in progress rather than aborted.

### A repository's own programs

A repository's configuration and hooks travel with it (an unpacked archive, a shared folder, a vendored tree), so the server never runs a program they name, with or without `--repository`. Every Git command it runs overrides, through `GIT_CONFIG_COUNT`, the settings that would start one:

- `core.fsmonitor` is `false`, and `core.hooksPath` points at the null device, so no hook script runs. Each hook the repository's own configuration defines (`hook.<name>.command` and `hook.<name>.event`, Git 2.54 and later) is turned off with `hook.<name>.enabled=false`, in the repository and in each checked-out submodule; one that reuses the name of a hook from your global or system configuration turns that hook off too. `git_commit` also skips the hooks GitPython would run itself (`pre-commit`, `commit-msg`, `post-commit`).
- Diffs pass `--no-ext-diff` and `--no-textconv`, so `diff.external`, `diff.<driver>.command` and `diff.<driver>.textconv` are ignored.
- Each filter driver (`filter.<name>.clean`, `smudge`, `process`) and merge driver (`merge.<name>.driver`) that the repository's own configuration defines is emptied, including one with an empty name (`[filter ""]`, selected by `filter=`): files are staged and checked out unfiltered, and a file a merge driver would have merged is a conflict, which `git_merge` aborts. Drivers from your global or system configuration, such as Git LFS's, keep working.
- Git LFS's driver, trusted as yours, reads its own settings from the repository's configuration, so each program that configuration names for it is emptied too: an extension's `lfs.extension.<name>.clean` and `smudge`, and a transfer agent's `lfs.customtransfer.<name>.path` and `args` (and `lfs.standalonetransferagent`). A tool that would run an emptied extension fails with Git LFS's error. Git LFS never downloads an object either (`GIT_LFS_SKIP_SMUDGE=1`), since a download runs the SSH command, credential helper and askpass program set for an endpoint the repository chooses: `git_checkout` and `git_merge` write each Git LFS file as its pointer file, and `git lfs pull` (or `git lfs checkout`, when the objects are already local) replaces the pointers with the content afterwards.
- A repository whose own configuration includes (an `[include]` or `[includeIf]` path, whatever the condition, and at any depth of included files) a file in its Git directory, a path its index tracks, a file with another name (a hard link), or a link to a file in its working tree is refused, and so is an include whose target could change with what a Git command writes (a link inside the working tree or Git directory, or a `..` that a written link could redirect). A Git command could rewrite such a file while it runs, and the Git processes it starts would read the drivers it defines before the server could empty them. Paths are compared as files, so a path in another letter case counts too. An untracked file in the working tree is read as it is; a checkout or merge that starts tracking it is refused when the server checks the repository again after it. An include whose target has more than one name (a hard link) is refused wherever that file lives. Includes from your global or system configuration are yours and are not checked.
- A repository whose configuration file (`.git/config`, `config.worktree`, or a linked worktree's common configuration) is a link, has another name (a hard link), or is a path its index tracks is refused, since a checkout or a merge could rewrite it. A Git directory kept inside its working tree under another name (a bare-dotfiles setup) is served as long as the index does not track its configuration files; under `--repository` such a Git directory is refused, since it must lie under a `.git` directory (see above).
- The repository's configuration can still depend on its working tree in another way (an `[includeIf "onbranch:..."]` that a checkout satisfies), so a tool that writes the working tree (`git_checkout`, `git_merge`, and the `git merge --abort` after a conflict) reads the drivers again before it runs any other Git command, and a driver that the files it wrote define is emptied as well. The commands that write the tree start no further Git process that would read it first: `git_merge`'s merge runs in one process (`pull.twohead` is `ort`), and `git_commit` reapplies a merge's autostash with `git stash apply -q`, which skips the `git status` it would otherwise run. An autostash that holds untracked files, which `git merge --autostash` never records and which Git would restore with further processes, is kept in the stash list instead of applied.
- `commit.gpgSign` and `merge.verifySignatures` are `false`, and `git_merge` passes `--no-gpg-sign` and `--no-verify-signatures`. The signing programs (`gpg.program`, `gpg.openpgp.program`, `gpg.x509.program` and `gpg.ssh.program`) point at the null device, so no tool verifies a signature with a program the repository names; `merge.log` is `false` and `git_merge` passes `--no-log`, so a merge message never lists a signed tag. Each `branch.<name>.mergeOptions` the repository's own configuration sets is emptied, since Git reads it as command-line options. `submodule.recurse` and `merge.autoStash` are `false`, and `core.pager` is `cat`.
- Git never fetches a missing object from a promisor remote by itself (`GIT_NO_LAZY_FETCH=1`), since that fetch runs the transport program the repository's configuration names (`remote.<name>.uploadpack`, `core.sshCommand`). In a partial clone, or any repository that declares a promisor remote, a tool that needs an object that is not on disk reports it missing. A Git too old to honor the variable (before 2.45.1, other than the maintenance releases 2.39.4, 2.40.2, 2.41.1, 2.42.2, 2.43.4 and 2.44.1 made with it) refuses a repository that declares a promisor remote (`remote.<name>.promisor`, `remote.<name>.partialCloneFilter` or `extensions.partialClone`, with or without a remote name), and one with a checked-out submodule, at any depth, that declares one.
- `maintenance.auto` is `false` and `gc.auto` is `0`, so no tool starts Git's automatic maintenance (which `git merge` runs when it finishes), whose garbage collection would run the commands a repository's `gc.recentObjectsHook` names. Repositories the server works in are not garbage-collected automatically; your own Git commands still do it.
- `git_status`, `git_diff_unstaged` and `git_diff` pass `--ignore-submodules=dirty`, because looking for changes inside a submodule runs Git under the submodule's own configuration. A submodule whose checked-out commit moved is still reported; changes inside one are not, so run the tool on the submodule's path to see them.
- `diff.submodule` is `short`, so a diff reports a submodule whose commit moved as a `Subproject commit` line rather than running a nested `git diff` inside it, which would not carry the flags above.
- `git_add` lets Git check whether a checked-out submodule changed, which runs Git inside it under its own configuration, so the filter and merge drivers each checked-out submodule (and each submodule inside one) defines are emptied too, and its configured hooks turned off, the same way as the repository's own. A submodule is found the way Git finds one, by the type bits of its index entry's mode, a sparse index is listed as Git reads it, without expanding it, and a repository whose index Git can list only in part is refused, since a submodule it leaves out could still be checked out. Submodules are looked for where Git looks for them: in the working tree it uses for the repository and for each submodule, which `core.worktree` can move away from the repository's own directory. `git_checkout` passes `--quiet`, which skips that check.

This needs Git 2.31 or later (2.32 or later with `--repository`, since older Git reads a `.gitattributes` that is a symbolic link from wherever it leads), 2.33 or later for a repository with a checked-out submodule (older Git does not pass the overrides to the Git it runs inside one), and 2.35 or later for one with a sparse index (older Git cannot list its submodules without expanding it, so a repository whose index it cannot list is refused as well); with an older Git every tool call on such a repository fails with an error saying so, rather than run unprotected.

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
