---
"@modelcontextprotocol/server-filesystem": patch
---

`search_files` and `list_directory_with_sizes` no longer re-resolve each plain file or directory they list on disk: an entry that is not a link is validated from the directory listing itself, so a search over a 50,000-file tree is about as fast as in 2.4.1 again (#5825). Links are still resolved and checked as before.
