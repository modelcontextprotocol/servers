---
"@modelcontextprotocol/server-filesystem": minor
---

Add `delete_file`, which deletes one file, and `delete_directory`, which deletes one empty directory. Both ask the user to confirm through elicitation before deleting, and refuse when the client cannot be asked unless the server was started with the new `--allow-unconfirmed-delete` flag. A symbolic link and an allowed directory itself are never deleted.
