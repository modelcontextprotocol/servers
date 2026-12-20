---
"@modelcontextprotocol/server-filesystem": patch
---

`move_file` refuses a source that is itself a symbolic link (on Windows, a junction too), with an error saying neither the link nor its target was moved. It used to follow the link: it moved the target, left the link broken, and reported that the link had been moved ([#5976](https://github.com/modelcontextprotocol/servers/issues/5976)). To move what a link points to, give its real path.
