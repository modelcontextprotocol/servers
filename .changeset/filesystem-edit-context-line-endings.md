---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` keeps the line ending of every line its returned diff shows as unchanged in a file with mixed endings, including context lines that `oldText` and `newText` both repeat when an edit adds or removes lines, and writes the same bytes whether an edit matched exactly or by whitespace-tolerant lines (#5909).
