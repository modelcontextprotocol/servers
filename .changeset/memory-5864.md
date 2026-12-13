---
"@modelcontextprotocol/server-memory": patch
---

The `add_observations` description now says that the call is all-or-nothing: if any entity it names does not exist, the whole call fails and nothing in it is saved. The behavior is unchanged.
