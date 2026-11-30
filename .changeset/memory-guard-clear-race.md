---
"@modelcontextprotocol/server-memory": patch
---

Clearing a lock guard (`<memory file>.lock.break`) left by a crash no longer deletes it by path. It is renamed aside and checked to be the file judged stale, so when two servers clear the same crash-left guard at once, the second no longer removes a live guard a third server took in between (#5624).
