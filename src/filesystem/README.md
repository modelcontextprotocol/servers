# Filesystem MCP Server

Node.js server implementing Model Context Protocol (MCP) for filesystem operations.

Published on npm as [`@modelcontextprotocol/server-filesystem`](https://www.npmjs.com/package/@modelcontextprotocol/server-filesystem).

## Features

- Read/write files
- Create/list directories
- Delete files and empty directories, after the user confirms
- Move files/directories
- Search files
- Get file metadata
- Directory access control from command-line arguments, with [Roots](https://modelcontextprotocol.io/docs/learn/client-concepts#roots) as a deprecated, 2025-era convenience
- Serves both protocol eras on stdio: 2026-07-28 clients (`server/discover`, no handshake) and 2025-era clients (`initialize`)

## Directory Access Control

The server may touch only its **allowed directories**. Pass them on the command line. A 2025-era client that supports [Roots](https://modelcontextprotocol.io/docs/learn/client-concepts#roots) can also replace them at runtime, but Roots is [deprecated as of protocol version 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28/deprecated) and a 2026-07-28 connection cannot use it.

### Method 1: Command-line Arguments (Recommended)

Specify Allowed directories when starting the server:

```bash
mcp-server-filesystem /path/to/dir1 /path/to/dir2
```

Options may come before, between or after the directories: `--read-only`, `--read-only-dir <path>`, `--allow-unconfirmed-delete`, `--compact-tree` (all below), `--confine-roots` (under Method 2) and `--transport` (under [Streamable HTTP](#streamable-http)).

An argument that starts with a dash and is not one of these options, such as a mistyped `--readonly`, stops the server from starting, with an error naming it. To allow a directory whose name starts with a dash, give it after `--`, which ends the options, or write it as a path, such as `./--name`.

This is the only method that works on every protocol version, so it is the one to use.

Each directory, including one given with `--read-only-dir`, must have a path that is valid UTF-8 text: as given, once made absolute (a relative path against the working directory, `~` against the home directory), and once symlinks in it are resolved. The server refuses to start when one does not (its path holds bytes that are not valid UTF-8, or the replacement character U+FFFD), naming the argument, because it could not tell which directory was meant. Rename the directory, and any directory above it, so that its whole path is valid UTF-8; a symlink to it with a valid name is refused too, since its target is resolved.

### Read-only Mode

Add `--read-only` to serve only the tools that cannot change the filesystem:

```bash
mcp-server-filesystem --read-only /path/to/dir1 /path/to/dir2
```

The server then registers only the tools annotated `readOnlyHint: true` in the [Tool annotations](#tool-annotations-mcp-hints) table, the ones that read and list. Every tool not annotated `readOnlyHint: true`, that is every tool that writes (such as `write_file` and `edit_file`), is left out, so a client never lists it and a call to it fails as an unknown tool. A tool added later follows the same rule through its annotation. The server enforces this, whatever the client is configured to allow, and it works the same with `npx` as with Docker. It applies on both protocol eras, and to directories that come from a client's Roots.

The flag may appear anywhere among the arguments. `--` ends the options, so a directory literally named `--read-only` can be given after it.

Read-only mode covers every allowed directory. To make only some of them read-only, use `--read-only-dir` below.

#### Read-only directories

Add `--read-only-dir <path>` to make one directory read-only while the others stay writable. Repeat it for each directory to protect:

```bash
mcp-server-filesystem --read-only-dir /path/to/reference /path/to/workspace
```

- A read-only directory is an allowed directory too, so it need not also be listed on its own.
- Every write tool (`write_file`, `append_file`, `edit_file`, `create_directory`, `move_file`, `copy_file`, `delete_file` and `delete_directory`) stays listed, since the other directories are writable, but refuses a target inside a read-only directory with an error such as `Access denied - read-only directory: /path/to/reference/notes.md is in /path/to/reference, which the server was started with --read-only-dir`. `move_file` is refused when either its source or its destination is inside one or contains one, so a protected directory cannot be carried away by moving its parent; `copy_file` may copy out of one, never into it. `edit_file` is refused there even with `dryRun`.
- The check runs on a path's resolved location, so a symlink in a writable directory cannot route a write into a read-only one, and it follows the directory itself, not only its path. A read-only directory must therefore exist when the server starts: one that cannot be resolved (missing, not a directory, or a dangling symlink) stops the server from starting, rather than leaving a path it could not pin down writable.
- It also holds when a read-only directory is renamed into the place of a directory the server has already checked, between the check and the write: every write tool compares the directory it is about to write in, and each directory above it, with the read-only directories by identity, and refuses a match with the same error before writing anything. On Windows, where the server cannot anchor a write to the directory it checked (see the Windows limit under How It Works), this narrows the window rather than closing it.
- The server keeps each read-only directory open while it runs, so the volume it is on cannot be unmounted until the server stops.
- A path inside any read-only directory is refused, so a directory nested inside a read-only one is read-only too, even if it is also given as a writable directory.
- The marking is fixed at startup and holds on both protocol eras. A 2025-era client's Roots can replace the allowed directories (see Method 2), but Roots say nothing about writing, so they never lift it: a write into a read-only directory is refused whichever directories are in force, with or without `--confine-roots`.
- `list_allowed_directories` lists the read-only directories after the allowed ones, and the server logs them to stderr at startup.

The option may appear anywhere among the arguments, and takes the next argument as its directory, whatever it is. `--read-only-dir=<path>` works too. `--` ends the options, so after it `--read-only-dir` is a directory name. With `--read-only` as well, every write tool is withheld anyway. For defence in depth, make the protected directories read-only at the operating-system level as well, with file permissions or, with Docker, a bind mount's `ro` flag.

### Confirming deletions

`delete_file` and `delete_directory` ask the user before they delete anything, through [elicitation](https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation): the client shows a question naming the path, and only an accepted answer with `confirm` selected deletes it. Declining, cancelling or accepting without `confirm` deletes nothing, and the tool returns an error saying so.

- The path is checked again after the user answers, and the answer counts once, and only for the entry the question named. If that entry was replaced meanwhile, or the path now leads elsewhere, nothing is deleted. A question expires after 10 minutes.
- **A client that cannot be asked cannot delete.** That is a client that does not declare form elicitation, and any 2025-era client over [Streamable HTTP](#streamable-http), where the server has no way to send it a question. The delete is refused with an error saying why.

To let those clients delete without a confirmation, start the server with `--allow-unconfirmed-delete`:

```bash
mcp-server-filesystem --allow-unconfirmed-delete /path/to/dir1
```

The server logs this to stderr at startup. The flag changes nothing for a client that can be asked: its user is still asked. That includes a client that supports elicitation but has nobody to answer, such as an agent running unattended, which typically cancels the question: nothing is deleted. It does not lift any other check either, and with `--read-only` the delete tools are not served at all.

### Compact directory trees

`directory_tree` returns its JSON indented by two spaces. Add `--compact-tree` to return the same JSON without any indentation or line breaks, which costs a model fewer tokens, about half as many on a large tree:

```bash
mcp-server-filesystem --compact-tree /path/to/dir1
```

The entries, `depth` and `excludePatterns` are unchanged: only the formatting whitespace goes, from both the text and the structured content. The flag is off by default, applies to every client of the server and to no other tool, and is logged to stderr at startup.

### Method 2: MCP Roots (Deprecated, 2025-era clients only)

A client that connects with a 2025-era protocol version (the `initialize` handshake) and supports [Roots](https://modelcontextprotocol.io/docs/learn/client-concepts#roots) can dynamically update the Allowed directories.

Roots notified by Client to Server, completely replace any server-side Allowed directories when provided.

#### Confining Roots to the command-line directories

To keep a client's Roots inside the directories you gave on the command line, add `--confine-roots`:

```bash
mcp-server-filesystem --confine-roots /path/to/dir1 /path/to/dir2
```

The client's Roots can then narrow the command-line directories but never replace or widen them. The server allows the overlap of the two:

- A root inside a command-line directory is allowed as given, so a client can narrow access to one project.
- A root that contains a command-line directory (for example `/`) is narrowed to that directory.
- A root outside every command-line directory is ignored and logged. If every root is ignored, the server treats the update as one with no valid roots: before any root has been in force the command-line directories stay; once one has, access is revoked until the client exposes a root inside them again.

This suits an operator who decides what may be shared (the command line) while letting a client say what it wants to work on (its Roots), and it keeps a client from discarding the command-line directories by advertising its working directory. Without command-line directories the flag has no effect, and the server warns at startup. Without the flag, Roots replace the command-line directories as described above.

A Root reached through a symlink is allowed in both its advertised form and its resolved form, as a command-line directory is: a Root of `file:///tmp/project` on macOS allows `/tmp/project` and `/private/tmp/project`. Every requested path is still resolved and checked against the resolved directories, so a symlink inside a Root that points outside it is refused. A path refused for leaving the allowed directories, directly or through a symlink, is answered with `Access denied - path outside allowed directories: <path> not in <directories>`, naming the path as it was requested, never where it leads.

**Important**: If server starts without command-line arguments AND a 2025-era client doesn't support roots protocol, the server fails at initialization: it logs the reason to stderr, closes the connection and exits with status 1. A client that supports roots but provides none (or none that are valid) keeps the connection, with no allowed directories until it sends `roots/list_changed` with valid roots.

The 2026-07-28 protocol has no `initialize` handshake and no server-to-client `roots/list` request, so a 2026-07-28 client's roots are never asked for: the command-line directories are the whole allow-list. A server started with none answers every tool call on such a connection with an error saying so.

### How It Works

The server's directory access control follows this flow:

1. **Server Startup**
   - Server starts with directories from command-line arguments (if provided)
   - If no arguments provided, server starts with empty allowed directories

2. **Client Connection**
   - The client's first message picks the protocol era of the connection
   - A **2026-07-28** client sends `server/discover` (or any request carrying the per-request `_meta` envelope): the server uses the command-line directories, and steps 3 and 4 do not apply
   - A **2025-era** client sends `initialize` with its capabilities, and the server checks whether it supports roots (`capabilities.roots`)
3. **Roots Protocol Handling** (2025-era clients that support roots)
   - **On initialization**: Server requests roots from client via `roots/list`
   - Client responds with its configured roots
   - Server replaces ALL allowed directories with client's roots (with `--confine-roots`, with their overlap with the command-line directories)
   - Tool calls that arrive before the initial roots are loaded wait for them, so they are checked against the client's roots
   - **On runtime updates**: Client can send `notifications/roots/list_changed`
   - Server requests updated roots and replaces allowed directories again
   - Tool calls that arrive while an update is being fetched wait for it, so none runs against a root the client has just withdrawn
   - Once the client's roots are in force, an update with no valid roots revokes access: every path is refused ("Access denied - no allowed directories") until the client exposes a root again. Before any root has been in force, such an update keeps the command-line directories

4. **Fallback Behavior** (2025-era clients that don't support roots)
   - Server continues using command-line directories only
   - No dynamic updates possible
   - With no command-line directories either, the server logs an error, closes the connection and exits with status 1

5. **Access Control**
   - All filesystem operations are restricted to allowed directories
   - Use `list_allowed_directories` tool to see current directories
   - The server also logs the effective allowed directories to stderr, with where they came from (the command line, or the client's Roots and whether those replaced the command-line directories), at startup and whenever they change: after `initialize`, after each Roots update, and when a withdrawal leaves none. For example:
     ```
     Effective allowed directories (from the client's Roots, which replaced the command-line directories):
       /Users/username/project
     ```
   - A path that leaves the allowed directories, directly or through a symlink, is refused with `Access denied - path outside allowed directories: <path> not in <directories>`. The message names the path as it was requested, never a symlink's target. A dangling symlink whose target is inside the allowed directories is reported as `Broken symlink: <path> points to a target that does not exist`
   - Server requires at least ONE allowed directory to operate
   - A path is checked and then used, so on macOS and Linux each write, each read of a file's content or metadata, and each directory listing (`list_directory`, `list_directory_with_sizes`, `directory_tree`, `search_files`) acts from inside the directory that was checked. If a directory on the path is replaced in between, the call is refused with "Access denied - a directory on the path changed during the operation" rather than following the replacement. A listing therefore needs to enter the directory it lists: a directory the server can read but not enter (read permission without execute) is refused with `EACCES`, as an unreadable one is
   - A path that is not valid UTF-8 text is refused with "Access denied - path ... cannot be used: it is not valid UTF-8 text", whether it is the path requested or the real path it resolves to (through a symlink, say). The server receives and resolves names as UTF-8, and a name whose bytes are not valid UTF-8 comes back with the replacement character U+FFFD in place of them, which could name a different entry. So a file or directory whose name is not valid UTF-8, or contains U+FFFD, cannot be used, and a Root whose path is not valid UTF-8 is skipped. Rename it so that its whole path is valid UTF-8
   - On Windows, a name holding an unpaired UTF-16 surrogate, which NTFS permits, comes back with U+FFFD in its place and is refused the same way
   - On Windows, a path naming an NTFS alternate data stream (`file.txt:stream`, `file.txt::$DATA`) is refused with "Access denied - NTFS alternate data stream paths are not supported", even inside an allowed directory: a colon is accepted only as a drive letter's (`C:\`, `\\?\C:\`). A stream holds data that no directory listing or diff of the file shows. On macOS and Linux a colon is an ordinary file-name character and is not refused
   - On Windows, a path any of whose components is a reserved device name (`CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9`, in any case and with or without an extension, such as `NUL.txt`) is refused with "Access denied - Windows reserved device names ... are not supported", and one any of whose components ends in a dot or a space (`file.txt.`, `dir \file.txt`) with "Access denied - Windows path components ending in a dot or a space are not supported". Windows opens the device rather than a file in the directory, and strips trailing dots and spaces so the name refers to a different file. `.` and `..` are not affected. On macOS and Linux these are ordinary file names and are not refused
   - **The boundary is where the server reads and writes, not what an operation costs.** The server does not promise a limit on the time or memory an operation takes on the files inside the allowed directories: a very large file can make a call slow, or use a lot of memory. Some operations are limited so that they stay useful, as the API section says; that is not part of the security boundary (see [SECURITY.md](https://github.com/modelcontextprotocol/servers/blob/main/SECURITY.md))
   - **The boundary is path-based, on every platform.** Each call checks the path it is given, at the time of that call. A file is inside the allowed directories whenever a path to it is, however it got there: a file that another local process or user renames, moves or links into an allowed directory is, from that moment, within the server's reach, and the server can read or write it there. So a local process or user that can create, rename or link entries inside an allowed directory can bring other files within the server's reach. **Do not allow a directory that untrusted local users or processes can write to.** Hard links are one case of this (see the hard-link note under `write_file`), and on Windows a junction swapped in during an operation is another (the limit below)
   - **Limit on Windows: a parent directory swapped during an operation.** A path is checked and then used, and a directory on it could be replaced in between. On Linux and macOS the server anchors every write, every read of a file's content or metadata, and every directory listing, to the directory it validated, so a directory replaced with a symlink after the check cannot redirect the operation. **On Windows it cannot do that, and the operation is not protected**: a second local process that can already write inside an allowed directory can replace a parent directory with a junction (or a directory symlink) between the server's check and its open, and so redirect a read, a write or a directory listing outside the allowed directories. The server still checks the final component there (a write refuses a symlink or junction at the file's own name, and the file opened must be the one the directory holds at that name afterwards), which narrows the window without closing it. A directory listing (`list_directory`, `list_directory_with_sizes`, `directory_tree`, `search_files`) is checked on both sides of the read instead: before and after it, the listed path must have no junction or symlink on it and must name the same directory, or the call is refused with "Access denied - a directory on the path changed during the operation". That refuses a replacement still in place when the read starts or when it ends. One made and undone in between is not detected, and returns the entry names of the directory it pointed to, so this too narrows the window without closing it
     - **What it takes**: a concurrent local process with write access inside an allowed directory, winning a race against the server. No tool of this server creates a junction or a symlink, so it cannot be set up through the server alone
     - **Guidance**: on Windows, do not allow a directory that untrusted local processes or users can write to (the same advice as for the path-based boundary above, which holds on every platform)
     - **Why it is not fixed**: closing the window needs opens relative to a directory handle, which Node does not expose, so it would take native code, and that is out of scope for a reference server ([#5260](https://github.com/modelcontextprotocol/servers/issues/5260)). It may be revisited when Node ships a stable built-in FFI under this package's `engines` floor

**Note**: The server will only allow operations within directories specified either via `args` or, for a 2025-era client, via Roots.

## API

### Resources

Files inside the allowed directories are also [resources](https://modelcontextprotocol.io/specification/2026-07-28/server/resources), so a client application can read one with `resources/read` and decide itself what to do with it (attach it to the model's context, show it to the user), rather than relaying it through a tool result.

- **Resource template** `file://{+path}` (name `file`)
  - Read any file by its absolute `file://` URI, for example `file:///home/user/project/README.md`. A path with spaces or other reserved characters is percent-encoded, as in any `file://` URL.
  - Text files are returned as `text`, with a MIME type from the extension (`text/plain` for an unknown extension whose bytes are UTF-8). Images, audio, PDFs and other binary files are returned as a base64 `blob` with their MIME type (`application/octet-stream` when unknown).
  - Confined exactly as the tools are: a URI outside the allowed directories, or a symlink whose target is outside them, is refused with an `Access denied` error (`-32602`). A missing file is "resource not found" (`-32602` with the URI in the error data), and a directory is not a resource.
  - A file over 7 MiB is refused (`-32602`) with an error that gives its size. So is a smaller text file that would take more than about 9.3 MiB as JSON, such as one made mostly of line breaks.
  - `resources/list` returns nothing: the server never enumerates the disk. Find files with `list_directory`, `directory_tree` or `search_files`, then read them by URI.
  - Results carry a cache hint of `ttlMs: 0`, `cacheScope: "private"` (2026-07-28), since a file can change at any time.

### Tools

Every tool refuses a call with an argument it does not declare, before it reads or writes anything. The error names the argument and lists the names the tool accepts, for example `Unrecognized argument "dry_run" (accepted: path, edits, dryRun)`. The same holds for each item of `edit_file`'s `edits`. The server never guesses which argument was meant. The input schemas say so with `additionalProperties: false`. (Up to 2.6.0 such an argument was ignored, so `dry_run: true` made a real edit; a client that sends extra arguments must stop sending them.)

- **read_text_file**
  - Read complete contents of a file as text
  - Inputs:
    - `path` (string)
    - `head` (non-negative integer, optional): First N lines; `0` returns no lines
    - `tail` (non-negative integer, optional): Last N lines; `0` returns no lines
  - Always decodes the file as UTF-8, whatever its extension or actual encoding.
    Bytes that are not valid UTF-8 come back as the replacement character U+FFFD,
    not as an error. To get the exact bytes of a binary file or a file in another
    encoding, use `read_media_file`, which returns them as base64
  - Without `head` or `tail`, a file over 4 MiB is refused with an error that
    gives its size, rather than read whole or cut short, and so is a binary file
    (one with a NUL byte in its first 8000 bytes, which includes most UTF-16 text)
  - Cannot specify both `head` and `tail` simultaneously
  - Reads only a regular file: a FIFO, socket or device is refused rather
    than read, as it is by every tool and by `resources/read`

- **read_media_file**
  - Read a file and return its bytes as a base64-encoded content block with a MIME type
  - Inputs:
    - `path` (string)
  - The MIME type comes from the file extension alone (in any letter case); the contents
    are not inspected. The extension also decides the kind of content block:

    | Extensions                                                                                                                         | Returned as                                                     |
    | ---------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------- |
    | `.apng`, `.avif`, `.bmp`, `.gif`, `.heic`, `.heif`, `.ico`, `.jpeg`, `.jpg`, `.jxl`, `.png`, `.svg`, `.tif`, `.tiff`, `.webp`      | `image` content                                                 |
    | `.aac`, `.aif`, `.aiff`, `.flac`, `.m4a`, `.mid`, `.midi`, `.mp3`, `.oga`, `.ogg`, `.opus`, `.wav`                                 | `audio` content                                                 |
    | `.mov`, `.mp4`, `.webm`; `.docx`, `.gz`, `.pdf`, `.pptx`, `.xlsx`, `.zip`; `.csv`, `.htm`, `.html`, `.json`, `.md`, `.txt`, `.xml` | An embedded `resource` with the file's MIME type                |
    | Any other extension, or none                                                                                                       | An embedded `resource` with the type `application/octet-stream` |

  - A file over 3.5 MiB is refused with an error that gives its size: as base64,
    carried twice in the result, more would not fit in the 10 MiB message many
    clients accept
  - To read a UTF-8 text file as text, use `read_text_file`

- **read_multiple_files**
  - Read multiple files simultaneously
  - Input: `paths` (string[])
  - Failed reads won't stop the entire operation
  - One call returns at most 4 MiB of files. They are read in the order given,
    and one that does not fit in what is left is reported as an error in its
    place, as is a binary file (see `read_text_file`); read it in another call,
    or with `read_text_file` and `head` or `tail`

- **write_file**
  - Create new file or overwrite existing (exercise caution with this)
  - Inputs:
    - `path` (string): File location
    - `content` (string): File content
  - Does not create directories: when the file's directory does not exist, it
    fails with `Parent directory does not exist: <directory>`; create the
    directory first with `create_directory`. `append_file`, `move_file` and
    `copy_file` fail the same way for a missing destination directory
  - An existing file is overwritten in place, so it keeps its inode, creation
    time, hard links and permissions (`edit_file` writes the same way). The
    overwrite is not atomic: a crash mid-write can leave the file holding parts
    of its old and new content, and a program that reads it during the write can
    see such a mix. A read-only file is refused rather than replaced
  - An overwrite that fails, because the disk or a quota is full, say, is
    undone, and the error ends with "No changes were made. The file still holds
    its original content". If it cannot be undone, the error says "The file may
    be damaged" instead: check the file before using it. (Some network
    filesystems report a lack of space only when the file is closed, which is
    too late to undo.) `edit_file` behaves the same way
  - Allowed-directory checks are path-based: they check the name you pass,
    not every name the file has. A hard link is a real name of the same file,
    so when a file inside an allowed directory is also hard-linked from
    somewhere else (pnpm, for example, hard-links package files into
    `node_modules` from its store), overwriting or editing it changes the
    content at every name, inside the allowed directories or not.
    `get_file_info` reports a file's `hardLinks` count; more than 1 means
    the file has other names

- **append_file**
  - Append text to the end of a file, creating the file if it does not exist
  - Inputs:
    - `path` (string): File location
    - `content` (string): Text to append
  - The text is appended exactly as given: no newline is added before or
    after it. To build a file line by line, end each `content` with `\n`
  - The existing content is never changed. The file is appended to in place,
    so it keeps its inode, creation time, hard links and permissions, and a
    path that is not a regular file (a directory, say) is refused. The same
    hard-link caveat as `write_file` applies

- **edit_file**
  - Make selective edits using advanced pattern matching and formatting
  - Features:
    - Line-based and multi-line content matching
    - Whitespace normalization with indentation preservation
    - Edits only files that are valid UTF-8 text, with or without a byte order mark. A file in another encoding (Windows-1252, Shift_JIS or UTF-16 with a byte order mark, for example) is refused with `Cannot edit <path>: the file is not valid UTF-8 text. No changes were made.`, in a dry run too, since writing it back would replace every byte that is not valid UTF-8. Convert the file to UTF-8 first, or edit it with a program that supports its encoding
    - Multiple simultaneous edits with correct positioning
    - Indentation style detection and preservation: when only whitespace differs, each replacement line takes the indentation of the line it replaces
    - Preserves the file's line endings (LF or CRLF), line by line, even in a file with mixed endings: every line the returned diff shows as unchanged keeps its own ending, including context lines repeated in `oldText` and `newText`; lines the diff replaces one for one keep theirs; and any other line an edit adds takes the file's predominant ending. So the diff (and a dry run) shows every line whose ending changes
    - Git-style diff output with context. In the `---` and `+++` lines, a path containing a backslash (so every Windows path), a double quote, a control character or a non-ASCII character is quoted and escaped as Git does it (`"C:\\dir\\file.txt"`, `"/dir/\303\251.txt"` for `/dir/é.txt`); the `Index:` line shows it as it is
    - Preview changes with dry run mode
    - Concurrent calls on one file within one server process are applied one after the other, each to the file as the one before left it, so neither edit is lost. If another process writes the file between a call's read and its write, the call fails with `Refusing to write: <path> changed after it was read, so the edit was not applied` and the file keeps the other write; read the file again and retry
    - Separate server processes do not coordinate their edits. The check above narrows a race with another process writing at the same moment, but cannot close it: when two servers edit one file at nearly the same instant, both calls can report success while one edit is lost or, with edits of different lengths, the file is left holding parts of both. Edit a file that is changed concurrently through a single server, or do not edit it from two servers at once ([#5903](https://github.com/modelcontextprotocol/servers/issues/5903))
  - Inputs:
    - `path` (string): File to edit
    - `edits` (array): List of edit operations
      - `oldText` (string): Text to search for: an exact substring of the file (line endings aside) or, when there is none, a run of whole lines that differ only in leading and trailing whitespace (see Matching below)
      - `newText` (string): Text to replace with
    - `dryRun` (boolean): Preview changes without applying (default: false)
  - Returns the diff, after a first line that says whether the file was changed: `Applied: …` for a real edit, `Dry run: …` for a preview
  - Matching: `oldText` must match the file's text exactly, except that line endings never matter and, when there is no exact match, a run of whole lines matches if each line is equal once leading and trailing whitespace is ignored. Whitespace inside a line must match; nothing fuzzier is tried. A newline at the end of `oldText` ends its last line rather than adding an empty one, so whole lines copied with their final newline still match when only indentation differs; the matched lines must then be followed by a newline in the file, and that newline is kept only if `newText` also ends with one
  - If any edit has no match, no edits are applied, and the error names the edit, quotes the closest lines of the file with line numbers, and shows the first line that differs (JSON-quoted, so tabs and trailing spaces are visible)
  - An empty `oldText` does not say which text to replace, so it is refused, in a dry run too, and no edits are applied. The exception is a file that is empty, or that an earlier edit in the same call emptied: there `newText` becomes the content. To add text to the end of a file use `append_file`, and to replace all of it use `write_file`
  - Best Practice: Always use dryRun first to preview changes before applying them

- **create_directory**
  - Create new directory or ensure it exists
  - Input: `path` (string)
  - Creates parent directories if needed
  - Succeeds silently if directory exists

- **list_directory**
  - List the entries directly inside a directory, one per line, with [FILE] or [DIR] prefixes
  - Input: `path` (string)
  - A symlink is marked [DIR] when it leads to a directory within the allowed directories; any other symlink, including a dangling one or one leaving the allowed directories, is marked [FILE]
  - For sizes or a size-sorted listing, use `list_directory_with_sizes`; for a recursive view, use `directory_tree`

- **list_directory_with_sizes**
  - List the entries directly inside a directory with [FILE] or [DIR] prefixes, including file sizes
  - Use it when sizes matter (finding the largest files, say); for names only, use `list_directory`, which returns less text
  - Inputs:
    - `path` (string): Directory path to list
    - `sortBy` (string, optional): Sort entries by "name" or "size" (default: "name"; "size" lists the largest first)
  - Returns detailed listing with file sizes and summary statistics
  - Shows total files, directories, and combined size
  - A symlink is marked [DIR], and counted as a directory, when it leads to a directory within the allowed directories; any other symlink is marked [FILE]
  - An entry that cannot be stat'd (unreadable, a dangling symlink, or a symlink leaving the allowed directories) is listed with size `unknown` and left out of the combined size

- **move_file**
  - Move or rename files and directories
  - Inputs:
    - `source` (string)
    - `destination` (string)
  - Fails if destination exists
  - A source that is itself a symbolic link (on Windows, a junction too) is
    refused with `Cannot move: <source> is a symbolic link. Neither the link
nor its target was moved`, wherever the link leads. A link higher up the
    path is resolved, as it is for every tool. To move what a link points to,
    give its real path
  - A directory cannot be moved into itself: a destination inside the source
    directory fails with `Cannot move a directory into itself: <destination>
is inside <source>`, and nothing is moved
  - Across filesystems (the source and destination on different mounts or
    disks), a regular file is moved by copying it to a newly created
    destination, with its permissions and modification time, and then removing
    the source. If the copy fails, the partial destination is removed and the
    source is left in place. A directory cannot be moved across filesystems
    and fails with an error; move its files one at a time instead

- **copy_file**
  - Copy a file to a new location, without its content passing through the
    conversation
  - Inputs:
    - `source` (string): The file to copy
    - `destination` (string): Where to create the copy
  - Fails if destination exists: it never overwrites
  - Copies one regular file, with its permissions and modification time, into
    a newly created destination. A directory, or anything else that is not a
    regular file, is refused; create the directory and copy its files one at a
    time instead. If the copy fails, the partial destination is removed. The
    source is never changed

- **delete_file**
  - Delete one file, permanently: there is no trash and no undo
  - Input: `path` (string)
  - Asks the user to confirm first (see
    [Confirming deletions](#confirming-deletions))
  - Deletes only a regular file. A directory is refused, and so is a symbolic
    link: neither the link nor its target is deleted. A link higher up the
    path is resolved, as it is for every tool, and the question names the
    real path
  - Removes the one name given. A file with other hard links
    (`get_file_info` reports `hardLinks`) keeps its content under those. As
    with any delete, it is the directory's permissions that decide whether it
    is allowed, not the file's own

- **delete_directory**
  - Delete one empty directory, permanently
  - Input: `path` (string)
  - Asks the user to confirm first (see
    [Confirming deletions](#confirming-deletions))
  - A directory that holds anything, hidden files included, is refused: there
    is no recursive delete
  - An allowed directory itself is refused, and so is a symbolic link to a
    directory

- **search_files**
  - Recursively find files/directories by name (a glob over their paths), not
    by content: it never reads or searches inside files
  - Inputs:
    - `path` (string): Starting directory
    - `pattern` (string): Glob matched, case-sensitively, against each entry's
      path relative to `path`: `*.ext` matches entries directly under `path`,
      `**/*.ext` or `**/name` matches at any depth. A leading `#` or `!` is
      part of the name, so `#*` finds names starting with `#` and
      `!important.txt` finds that file; to leave entries out, use
      `excludePatterns`. (`!( )` is an extglob: `!(a|b).txt` matches every
      `.txt` name but those two)
    - `excludePatterns` (string[]): Entries to leave out, read the same way as
      `directory_tree`'s. A bare name such as `node_modules` excludes an entry
      of that name at any depth and everything below it; it matches whole
      names, so `node_modules_old` is kept. Without a `*` the name is literal,
      whatever characters it holds: `[id]`, `(group)`, `{x}`, `a?b`, `#tmp` and
      `!old` each exclude only entries called exactly that, and `routes/[id]`
      that path at any depth. A pattern containing `*` is a glob matched
      against the path relative to `path` as written: `*.log` excludes only
      entries directly under `path`, `**/*.log` at any depth. A glob can also
      use `?`, `[ ]`, `{ }` and extglobs such as `!( )`, so `**/file?.txt`
      excludes `file1.txt` at any depth; a leading `#` or `!` has no other
      special meaning in one, so `#*` excludes names starting with `#`. A glob
      ending in `/**` also excludes the directory it names, so
      `**/node_modules/**` leaves out every `node_modules` directory itself,
      not only what is inside it. An excluded entry is skipped before it is
      resolved or read, so excluding a slow folder keeps the search out of it
      entirely.
  - Glob-style pattern matching
  - Returns full paths to matches
  - When nothing matches, the result begins `No matches found` and goes on to
    name the pattern and the directory searched and to say how the pattern is
    read. For a pattern with no `**`, which only matches at one depth, it also
    suggests the `**/` form that matches at any depth
  - Bounded: see [Slow and very large trees](#slow-and-very-large-trees)
  - A symlink whose target is outside the allowed directories, or missing, is
    left out. On a Linux SMB/CIFS mount a symlink can be listed as a regular
    file (the `mfsymlinks` mount option), so there each matching file is
    resolved before it is returned, which makes a search with many matches
    slower. On macOS, a symlink on an SMB share can be listed as a regular file
    too, and is returned by name whatever its target; its target is never read
  - A subdirectory that cannot be read (no permission, say) is skipped, and the
    result says so: after the matches, a note that the search is incomplete
    lists each unreadable directory with its error code. Paths outside the
    allowed directories are still skipped silently, including a subdirectory
    replaced by a link to one while the search runs.

- **directory_tree**
  - Get recursive JSON tree structure of directory contents
  - Inputs:
    - `path` (string): Starting directory
    - `excludePatterns` (string[]): Entries to leave out, read the same way as
      `search_files`'s: a bare name excludes that name, literally, at any
      depth and the subtree below it, and a pattern containing `*` is a glob
      matched against the path relative to `path` as written. A glob ending in
      `/**` also excludes the directory it names, so it is not listed, even as
      empty, and is never read.
    - `depth` (positive integer, optional): How many levels to descend. `1`
      lists only the entries directly in `path`, `2` adds their children, and
      so on. Omitted, the whole tree is returned
  - Returns:
    - JSON array where each entry contains:
      - `name` (string): File/directory name
      - `type` ('file'|'directory'): Entry type
      - `children` (array): Present only for directories
        - Empty array for empty directories
        - Omitted for files
        - Omitted for directories at the last level when `depth` is set: they
          are not read, so whether they hold anything is not reported
  - A `depth` limit also keeps the walk out of deeper levels entirely, so
    entries below it do not count toward the 100,000-entry bound
  - Output is formatted with 2-space indentation for readability, or without
    any formatting whitespace when the server was started with
    [`--compact-tree`](#compact-directory-trees)
  - Bounded: see [Slow and very large trees](#slow-and-very-large-trees)
- **get_file_info**
  - Get detailed file/directory metadata
  - Input: `path` (string)
  - Returns:
    - Size
    - Creation time
    - Modified time
    - Access time
    - Type (file/directory)
    - Permissions
    - Hard-link count (`hardLinks`): the number of names the file has. More
      than 1 means a write through this name changes the file at its other
      names too (see `write_file`)

- **list_allowed_directories**
  - List all directories the server is allowed to access
  - No input required
  - Returns:
    - Directories that this server can read/write from. A directory reached through a symlink is listed twice, in the form it was given and in its resolved form

### Slow and very large trees

A folder backed by a cloud-storage provider (macOS `~/Library/CloudStorage`,
iCloud Drive) or a slow network mount can make a single filesystem call block
for minutes while the provider fetches metadata. Two fixed limits keep one
request from stalling the server:

- **Resolving a path (in any tool), and each directory read in `search_files`
  and `directory_tree`, waits at most 15 seconds.** A call that takes longer ends
  the request with an error naming the path (`Filesystem call timed out after
15000 ms: ...`). A path whose real location cannot be read in time is
  refused, never admitted.
- **`search_files` and `directory_tree` visit at most 100,000 entries.** A walk
  that reaches the cap ends with an error (`... stopped after visiting 100000
entries ...`) rather than a partial result. Excluded entries do not count.

Either error means: narrow `path`, or name the slow or large folder in
`excludePatterns`. A timed-out call cannot be cancelled and finishes in the
background, so a provider that stalls repeatedly can still slow the server's
other file operations until it answers.

### Tool annotations (MCP hints)

This server sets [MCP ToolAnnotations](https://modelcontextprotocol.io/specification/2025-03-26/server/tools#toolannotations)
on each tool so clients can:

- Distinguish **read‑only** tools from write‑capable tools.
- Understand which write operations are **idempotent** (safe to retry with the same arguments).
- Highlight operations that may be **destructive** (overwriting or heavily mutating data).
- Signal that a tool does **not** reach an open or external world (every filesystem tool sets `openWorldHint: false`).

The mapping for filesystem tools is:

| Tool                        | readOnlyHint | idempotentHint | destructiveHint | Notes                                              |
| --------------------------- | ------------ | -------------- | --------------- | -------------------------------------------------- |
| `read_file`                 | `true`       | `true`         | `false`         | Deprecated alias of `read_text_file`               |
| `read_text_file`            | `true`       | `true`         | `false`         | Pure read                                          |
| `read_media_file`           | `true`       | `true`         | `false`         | Pure read                                          |
| `read_multiple_files`       | `true`       | `true`         | `false`         | Pure read                                          |
| `list_directory`            | `true`       | `true`         | `false`         | Pure read                                          |
| `list_directory_with_sizes` | `true`       | `true`         | `false`         | Pure read                                          |
| `directory_tree`            | `true`       | `true`         | `false`         | Pure read                                          |
| `search_files`              | `true`       | `true`         | `false`         | Pure read                                          |
| `get_file_info`             | `true`       | `true`         | `false`         | Pure read                                          |
| `list_allowed_directories`  | `true`       | `true`         | `false`         | Pure read                                          |
| `create_directory`          | `false`      | `true`         | `false`         | Re‑creating the same dir is a no‑op                |
| `write_file`                | `false`      | `true`         | `true`          | Overwrites existing files                          |
| `append_file`               | `false`      | `false`        | `false`         | Adds to a file; repeating it appends again         |
| `edit_file`                 | `false`      | `false`        | `true`          | Re‑applying edits can fail or double‑apply         |
| `move_file`                 | `false`      | `false`        | `true`          | Deletes source file                                |
| `copy_file`                 | `false`      | `true`         | `false`         | Never overwrites; a repeat fails, changing nothing |
| `delete_file`               | `false`      | `true`         | `true`          | No undo; a repeat fails, changing nothing          |
| `delete_directory`          | `false`      | `true`         | `true`          | Empty directories only; a repeat fails             |

> Note: the MCP spec gives `idempotentHint` and `destructiveHint` meaning only when `readOnlyHint` is `false`, but every tool sets them anyway, so a client that reads them without checking `readOnlyHint` first still sees the truth: a read can be repeated safely and changes nothing. Every tool also sets `openWorldHint: false` — this server only accesses the local filesystem within its allowed directories, never an open or external world.

## Requirements

Node.js 24 or later, when the server runs through `npx` or from source.

The server also runs under Node's [permission model](https://nodejs.org/api/permissions.html)
(`node --permission`), as a second barrier beside its own checks. Start it with
`node` rather than `npx`, and grant read access to the installed packages and to
each allowed directory (the directory itself and `<dir>/*`), and write access to
`<dir>/*`. It can be started from any directory. With only those grants
`--read-only-dir` does not work: the server refuses to start, because that option
also reads every directory above the one it protects.

## Streamable HTTP

The server talks over stdio by default. With `--transport streamable-http` it
runs on its own as an HTTP service instead, serving one MCP endpoint, `/mcp`,
to any number of clients of either protocol era:

```sh
npx -y @modelcontextprotocol/server-filesystem --transport streamable-http /Users/username/Desktop
```

It listens on `127.0.0.1:3001` unless `HOST` and `PORT` say otherwise (for
example `PORT=8080`); `HOST=0.0.0.0` exposes it to every machine that can reach
this one, so set it deliberately. A request from a browser page on any
origin but localhost is refused with `403`, and the endpoint sends no CORS
headers, so it serves clients that are not browser pages. Point a client at the URL, such as
`http://127.0.0.1:3001/mcp`, instead of giving it a command:

```json
{
  "mcpServers": {
    "filesystem": { "type": "http", "url": "http://127.0.0.1:3001/mcp" }
  }
}
```

Over HTTP each request is served by a fresh server, and a 2025-era client gets no session (GET and DELETE on `/mcp` answer `405`), so the server cannot send it requests or notifications between its own requests. That is why **over HTTP the allowed directories must be given on the command line**: the server cannot ask a client for its [Roots](#method-2-mcp-roots-deprecated-2025-era-clients-only), on either protocol era, and it refuses to start without a directory. `--read-only`, `--read-only-dir` and the other options work as they do over stdio; `--confine-roots` has nothing to confine. For the same reason `delete_file` and `delete_directory` refuse a 2025-era client over HTTP, unless the server was started with `--allow-unconfirmed-delete` (see [Confirming deletions](#confirming-deletions)).

## Usage with Claude Desktop

Add this to your `claude_desktop_config.json`:

Note: you can provide sandboxed directories to the server by mounting them to `/projects`. Adding the `ro` flag will make the directory readonly by the server.

### Docker

Note: all directories must be mounted to `/projects` by default.

Note: the image runs as the unprivileged `node` user (UID 1000), not root. On a Linux host, where a bind mount keeps the host's file ownership, the server can write only where UID 1000 may, and files it creates are owned by UID 1000. If your own UID differs, add `"--user", "<uid>:<gid>"` (your `id -u` and `id -g`) before `mcp/filesystem` so it reads and writes as you. Docker Desktop on macOS and Windows maps ownership to your user and needs neither.

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "docker",
      "args": [
        "run",
        "-i",
        "--rm",
        "--mount",
        "type=bind,src=/Users/username/Desktop,dst=/projects/Desktop",
        "--mount",
        "type=bind,src=/path/to/other/allowed/dir,dst=/projects/other/allowed/dir,ro",
        "--mount",
        "type=bind,src=/path/to/file.txt,dst=/projects/path/to/file.txt",
        "mcp/filesystem",
        "/projects"
      ]
    }
  }
}
```

### NPX

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": [
        "-y",
        "@modelcontextprotocol/server-filesystem",
        "/Users/username/Desktop",
        "/path/to/other/allowed/dir"
      ]
    }
  }
}
```

On Windows, use `cmd /c` to launch `npx`:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "cmd",
      "args": [
        "/c",
        "npx",
        "-y",
        "@modelcontextprotocol/server-filesystem",
        "/Users/username/Desktop",
        "/path/to/other/allowed/dir"
      ]
    }
  }
}
```

## Usage with VS Code

For quick installation, click the installation buttons below...

[![Install with NPX in VS Code](https://img.shields.io/badge/VS_Code-NPM-0098FF?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=filesystem&config=%7B%22command%22%3A%22npx%22%2C%22args%22%3A%5B%22-y%22%2C%22%40modelcontextprotocol%2Fserver-filesystem%22%2C%22%24%7BworkspaceFolder%7D%22%5D%7D) [![Install with NPX in VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-NPM-24bfa5?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=filesystem&config=%7B%22command%22%3A%22npx%22%2C%22args%22%3A%5B%22-y%22%2C%22%40modelcontextprotocol%2Fserver-filesystem%22%2C%22%24%7BworkspaceFolder%7D%22%5D%7D&quality=insiders)

[![Install with Docker in VS Code](https://img.shields.io/badge/VS_Code-Docker-0098FF?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=filesystem&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22-i%22%2C%22--rm%22%2C%22--mount%22%2C%22type%3Dbind%2Csrc%3D%24%7BworkspaceFolder%7D%2Cdst%3D%2Fprojects%2Fworkspace%22%2C%22mcp%2Ffilesystem%22%2C%22%2Fprojects%22%5D%7D) [![Install with Docker in VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Docker-24bfa5?style=flat-square&logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect/mcp/install?name=filesystem&config=%7B%22command%22%3A%22docker%22%2C%22args%22%3A%5B%22run%22%2C%22-i%22%2C%22--rm%22%2C%22--mount%22%2C%22type%3Dbind%2Csrc%3D%24%7BworkspaceFolder%7D%2Cdst%3D%2Fprojects%2Fworkspace%22%2C%22mcp%2Ffilesystem%22%2C%22%2Fprojects%22%5D%7D&quality=insiders)

For manual installation, you can configure the MCP server using one of these methods:

**Method 1: User Configuration (Recommended)**
Add the configuration to your user-level MCP configuration file. Open the Command Palette (`Ctrl + Shift + P`) and run `MCP: Open User Configuration`. This will open your user `mcp.json` file where you can add the server configuration.

**Method 2: Workspace Configuration**
Alternatively, you can add the configuration to a file called `.vscode/mcp.json` in your workspace. This will allow you to share the configuration with others.

> For more details about MCP configuration in VS Code, see the [official VS Code MCP documentation](https://code.visualstudio.com/docs/copilot/customization/mcp-servers).

You can provide sandboxed directories to the server by mounting them to `/projects`. Adding the `ro` flag will make the directory readonly by the server.

### Docker

Note: all directories must be mounted to `/projects` by default.

```json
{
  "servers": {
    "filesystem": {
      "command": "docker",
      "args": [
        "run",
        "-i",
        "--rm",
        "--mount",
        "type=bind,src=${workspaceFolder},dst=/projects/workspace",
        "mcp/filesystem",
        "/projects"
      ]
    }
  }
}
```

### NPX

```json
{
  "servers": {
    "filesystem": {
      "command": "npx",
      "args": [
        "-y",
        "@modelcontextprotocol/server-filesystem",
        "${workspaceFolder}"
      ]
    }
  }
}
```

On Windows, use:

```json
{
  "servers": {
    "filesystem": {
      "command": "cmd",
      "args": [
        "/c",
        "npx",
        "-y",
        "@modelcontextprotocol/server-filesystem",
        "${workspaceFolder}"
      ]
    }
  }
}
```

## Build

Docker build:

```bash
docker build -t mcp/filesystem -f src/filesystem/Dockerfile .
```

## License

This server is distributed under the terms of the [`LICENSE`](LICENSE) file, a copy of the repository's root `LICENSE` that ships in the npm package. The Model Context Protocol project is moving from the MIT License to the Apache License, Version 2.0 (Apache-2.0), so those terms depend on the contribution:

- New code and specification contributions are licensed under Apache-2.0, as are contributions whose authors have consented to relicensing.
- Contributions from authors who originally licensed their work under the MIT License and have not granted permission to relicense remain licensed under the MIT License.
- Documentation contributions (excluding specifications) are licensed under CC-BY-4.0.

The [`LICENSE`](LICENSE) file holds the full text of the Apache-2.0 and MIT licenses and the terms above; it, not this summary, is authoritative.
