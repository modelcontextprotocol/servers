---
"@modelcontextprotocol/server-filesystem": major
---

Every tool refuses a call with an argument it does not declare, before it reads or writes anything, with an error that names the argument and lists the accepted names. Until now such an argument was ignored, so `edit_file` called with `dry_run: true` instead of `dryRun: true` really edited the file. **Breaking:** a call that carries an extra argument, which used to work, now fails. `edit_file`'s result also starts with a line that says whether the edits were applied or only previewed ([#6045](https://github.com/modelcontextprotocol/servers/issues/6045)).
