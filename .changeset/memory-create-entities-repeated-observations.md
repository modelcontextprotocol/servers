---
"@modelcontextprotocol/server-memory": patch
---

`create_entities` now stores a string repeated within one entity's observations once, as `add_observations` does, so a later `delete_observations` reports the count it was asked for.
