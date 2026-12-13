---
"@modelcontextprotocol/server-memory": patch
---

`read_graph`'s description no longer says to use the tool only when you need everything, which contradicted its own options (#5731). It still warns that a call without options returns the whole graph, and now says that `entityTypes` filters by type and `observationLimit: 0` gives a cheap overview to follow with `open_nodes`.
