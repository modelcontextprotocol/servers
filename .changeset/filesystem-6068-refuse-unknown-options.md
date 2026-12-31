---
"@modelcontextprotocol/server-filesystem": major
---

An argument that starts with a dash and is not a known option now stops the server from starting, with an error naming it ([#6068](https://github.com/modelcontextprotocol/servers/issues/6068)). It was taken for a directory and skipped with a warning, so a mistyped `--readonly` or `--read-only=true` started the server writable. `--read-only-dir=<path>` is now accepted as well as `--read-only-dir <path>`. **Breaking:** a command line with an extra or mistyped option, which used to start with a warning, now fails. If you allow a directory whose name starts with a dash, give it after `--` or as a path, such as `./--name`.
