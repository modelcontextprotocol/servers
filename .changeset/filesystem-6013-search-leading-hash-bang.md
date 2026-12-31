---
"@modelcontextprotocol/server-filesystem": patch
---

A `search_files` pattern starting with `#` or `!` now matches names starting with that character ([#6013](https://github.com/modelcontextprotocol/servers/issues/6013)). `#notes.md` was read as a comment and found nothing, and `!important.txt` as a negation that returned every entry not called `important.txt`. To leave entries out of a search, use `excludePatterns`. A leading `!(` is an extglob, as elsewhere in a glob: `!(notes).md` matches every `.md` name except `notes.md`.
