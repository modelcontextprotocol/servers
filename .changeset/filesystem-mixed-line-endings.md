---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` no longer rewrites the line endings of lines it did not change in a file with mixed endings: each line break is tracked through the edits, so only the breaks inside the replaced text change, new breaks take the file's predominant ending, and every other line keeps its own (#5829).
