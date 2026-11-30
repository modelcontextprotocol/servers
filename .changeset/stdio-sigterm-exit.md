---
"@modelcontextprotocol/server-filesystem": patch
"@modelcontextprotocol/server-sequential-thinking": patch
---

Exit on `SIGINT` and `SIGTERM` over stdio as well as Streamable HTTP, so `docker stop` ends the container at once instead of killing it at the timeout (#5611).
