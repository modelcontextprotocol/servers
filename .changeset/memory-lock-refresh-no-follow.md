---
"@modelcontextprotocol/server-memory": patch
---

Hardens the memory server's lock-file heartbeat. It now refreshes the lock through a single open file handle — opening the lock path once, confirming the lock is a regular file, and reading the owner token and updating its timestamp through that handle — rather than operating on the path by name in separate steps.
