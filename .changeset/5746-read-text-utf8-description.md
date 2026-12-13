---
"@modelcontextprotocol/server-filesystem": patch
---

Correct the `read_text_file` description: it no longer claims to handle various text encodings. It says the file is always decoded as UTF-8, that bytes that are not valid UTF-8 come back as U+FFFD, and that `read_media_file` returns the exact bytes.
