---
"@modelcontextprotocol/server-memory": patch
---

`search_nodes` finds a query ending in the Greek letter sigma inside a longer word: `ΟΣ` now matches `ΟΣΛΟ` as well as `ΒΟΛΟΣ`. Lowercasing gave the letter a different form in each, so the first was missed ([#6042](https://github.com/modelcontextprotocol/servers/issues/6042)).
