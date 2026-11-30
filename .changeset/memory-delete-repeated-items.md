---
"@modelcontextprotocol/server-memory": patch
---

`delete_relations` and `delete_observations` count a request item listed more than once as one item, so a repeated relation or observation no longer reports "Deleted 1 of 2" as if part of the deletion missed. A requested observation or relation stored more than once also counts once.
