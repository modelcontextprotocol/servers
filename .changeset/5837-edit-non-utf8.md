---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` refuses a file that is not valid UTF-8 text and leaves it unchanged, in a dry run too, instead of replacing every byte it could not decode with U+FFFD.
