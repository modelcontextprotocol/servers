---
"@modelcontextprotocol/server-filesystem": patch
---

Fix `create_directory`, and the first call that touches a file, under Node's permission model (`--permission`). A server granted only its allowed directories failed every `create_directory`, because it went through the filesystem root, and reported its first read or write as failed, because it could not return to the directory it was started in. It now enters only the directories a call works in, and stays in the last of them when it may not go back.
