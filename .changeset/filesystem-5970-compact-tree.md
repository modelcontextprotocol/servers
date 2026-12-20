---
"@modelcontextprotocol/server-filesystem": minor
---

Add the `--compact-tree` flag, which makes `directory_tree` return its JSON without indentation or line breaks, costing a model about half as many tokens on a large tree. It is off by default, and the default output is unchanged.
