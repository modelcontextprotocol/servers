---
"@modelcontextprotocol/server-everything": patch
---

Document that the Events methods need an `Mcp-Name` header over Streamable HTTP. With MCP TypeScript SDK 2.6.0, which a new install of this server already resolves to, an `events/poll`, `events/stream`, `events/subscribe` or `events/unsubscribe` request whose `Mcp-Name` is missing or differs from `params.name` is refused with HTTP 400 and `-32020`. Clients built on SDK 2.5.0 or earlier do not send the header for these methods and need to upgrade or set it. stdio is unaffected.
