---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` no longer rewrites the line endings of lines it did not change in a file with mixed endings: untouched lines keep their own ending, and only new or changed lines take the file's predominant one (#5829).
