---
"@modelcontextprotocol/server-everything": minor
---

Serve webhook delivery for the Events extension. With the new `MCP_AUTH_TOKENS` variable, the Streamable HTTP transport requires a bearer token and knows which principal is calling; `events/subscribe` and `events/unsubscribe` then work, and `clock-tick` and `custom-event` advertise `webhook`. Deliveries are signed (Standard Webhooks), retried, and sent to `https` URLs on public addresses only; `EVENTS_WEBHOOK_ALLOWED_ORIGINS` admits a local receiver. Without tokens the server serves everyone as before, and the two methods answer `Forbidden` (-32024) instead of -32601. (#5687)
