---
"@modelcontextprotocol/server-filesystem": patch
---

`search_files` no longer returns a symlink whose target is outside the allowed directories, or missing, on a Linux SMB/CIFS mount with the `mfsymlinks` option, where the directory listing reports a symlink as a regular file.
