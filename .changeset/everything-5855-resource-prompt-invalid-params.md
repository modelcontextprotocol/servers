---
"@modelcontextprotocol/server-everything": patch
---

`resource-prompt` answers a `resourceType` or `resourceId` value it does not accept with `-32602` (Invalid params) rather than `-32603` (Internal error). The messages are unchanged (#5855).
