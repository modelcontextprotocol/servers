---
"@modelcontextprotocol/server-filesystem": patch
---

Concurrent `edit_file` calls on one file no longer lose an edit: calls in one server run one after the other, and a call whose file another process wrote between its read and its write now fails instead of overwriting that write (#5856).
