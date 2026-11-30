---
"@modelcontextprotocol/server-memory": patch
---

`create_relations` now reports the relations it skipped because they already exist (or repeat an earlier relation in the same call): the structured result lists them in a new optional `skipped` array, a second text item names them, and the tool description says so. Skipped relations are still not added again ([#5654](https://github.com/modelcontextprotocol/servers/issues/5654)).
