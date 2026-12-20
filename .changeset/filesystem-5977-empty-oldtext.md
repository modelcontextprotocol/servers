---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` refuses an empty `oldText` unless the file is empty, instead of putting `newText` in front of the file and reporting success. The error names the edit, and no edits are applied (#5977).
