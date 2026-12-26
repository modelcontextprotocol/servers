---
"@modelcontextprotocol/server-filesystem": patch
---

`read_media_file` refuses a file over 3.5 MiB, and a `file://` resource read refuses one over 7 MiB, with an error that gives the size and the limit, instead of building a message larger than the 10 MiB many clients accept ([#6034](https://github.com/modelcontextprotocol/servers/issues/6034)).
