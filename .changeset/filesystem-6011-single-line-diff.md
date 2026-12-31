---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` compares the file with its edited text once instead of twice, so an edit to a large file, or one that changes many lines, takes less time. The diff it returns and the bytes it writes are unchanged ([#6011](https://github.com/modelcontextprotocol/servers/issues/6011)).
