---
"@modelcontextprotocol/server-filesystem": patch
---

`search_files` skips a subdirectory that was replaced by a link to a path outside the allowed directories while the search ran, as it skips any other outside path, rather than listing it as a match and naming it as unreadable with the error its target produced (#5908).
