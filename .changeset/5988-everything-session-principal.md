---
"@modelcontextprotocol/server-everything": patch
---

With `MCP_AUTH_TOKENS` set, bind each 2025-era Streamable HTTP session to the principal that initialized it: any other principal's request for that session is answered `404 Session not found`, as if it did not exist.
