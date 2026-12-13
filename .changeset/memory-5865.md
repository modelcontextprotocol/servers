---
"@modelcontextprotocol/server-memory": patch
---

`delete_entities`, `delete_observations` and `delete_relations` no longer write the memory file when they match nothing: a no-op delete creates no empty file, and leaves an existing one untouched instead of rewriting it
