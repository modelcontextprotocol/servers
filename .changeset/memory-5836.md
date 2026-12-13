---
"@modelcontextprotocol/server-memory": patch
---

`delete_entities` counts a name listed more than once in a request as one. Asking for `["A", "A", "Z"]` with only `A` stored now reports `Deleted 1 of 2 entities. Not found: Z`, where it used to report `Deleted 2 of 3 entities`, and a repeated missing name is listed once.
