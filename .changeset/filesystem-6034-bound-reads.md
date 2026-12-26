---
"@modelcontextprotocol/server-filesystem": patch
---

Every read of a file is now bounded, so one call on a very large file can no longer exhaust the server's memory. `read_media_file` refuses a file over 3.5 MiB, a `file://` resource over 7 MiB and `edit_file` one over 16 MiB or 500,000 lines, each with an error that gives the size and the limit. `head` and `tail` refuse lines that hold more than 4 MiB together ([#6034](https://github.com/modelcontextprotocol/servers/issues/6034)).
