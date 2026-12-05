---
"@modelcontextprotocol/server-memory": patch
---

Hardens how the memory server preserves the memory file's permission bits when it saves. The bits are now read from the same file handle the graph is loaded through, rather than from a separate lookup of the path at save time, so a saved file reliably keeps the mode of the file it replaces.
