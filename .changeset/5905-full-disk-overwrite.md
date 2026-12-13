---
"@modelcontextprotocol/server-filesystem": patch
---

`write_file` and `edit_file` no longer lose an existing file's content when the write fails, on a full disk or over a quota, for example. The file used to be emptied before the new content was written; now a failed overwrite is undone, and the error says either that no changes were made or that the file may be damaged ([#5905](https://github.com/modelcontextprotocol/servers/issues/5905)).
