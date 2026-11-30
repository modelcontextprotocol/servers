---
"@modelcontextprotocol/server-memory": patch
---

When the directory holding `MEMORY_FILE_PATH` does not exist, every tool now fails with an error naming the memory file and its directory, instead of reads returning an empty graph while writes failed with a raw `ENOENT` on the internal `.lock` file.
