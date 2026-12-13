---
"@modelcontextprotocol/server-filesystem": patch
---

`list_directory` and `list_directory_with_sizes` mark a symlink that leads to a directory within the allowed directories `[DIR]`, and the latter counts it as a directory, instead of marking it `[FILE]` ([#5743](https://github.com/modelcontextprotocol/servers/issues/5743)). A dangling symlink, or one leaving the allowed directories, is still `[FILE]`, whatever its target is.
