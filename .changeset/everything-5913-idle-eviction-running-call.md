---
"@modelcontextprotocol/server-everything": patch
---

A 2025-era Streamable HTTP session is no longer ended as idle while a request it accepted is still running and the client's connection has dropped. The idle clock now starts when the request is answered or cancelled, so the client can resume the stream with `Last-Event-ID` and collect the result.
