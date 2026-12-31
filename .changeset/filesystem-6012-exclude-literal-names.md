---
"@modelcontextprotocol/server-filesystem": patch
---

An `excludePatterns` entry with no `*` now matches that name literally in `search_files` and `directory_tree`, as its description says ([#6012](https://github.com/modelcontextprotocol/servers/issues/6012)). Names holding glob characters were read as globs, so `[id]` excluded directories called `i` or `d` and kept the one called `[id]`, and `!old` excluded every entry not called `old`. An entry with a `*` is still a glob, except that a leading `#` or `!` now stands for that character: `#*` excluded nothing, and `!*` excluded everything below the top level. If you relied on `?`, `[ ]` or `{ }` in an entry with no `*`, start it with `**/` to have it read as a glob. If you escaped such a name with `\`, drop the escapes.
