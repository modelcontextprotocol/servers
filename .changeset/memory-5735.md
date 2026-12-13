---
"@modelcontextprotocol/server-memory": patch
---

Expand a leading `~\` in `MEMORY_FILE_PATH` to the home directory on Windows, as `~/` already is, instead of resolving it under the server's own directory. On POSIX a backslash is a filename character, so `~\name` there still names a literal file.
