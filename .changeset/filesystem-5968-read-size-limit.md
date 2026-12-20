---
"@modelcontextprotocol/server-filesystem": patch
---

`read_text_file` (and the deprecated `read_file`) without `head` or `tail` refuses a file over 10 MiB, with an error that gives its size and points at `head` and `tail`, instead of loading it whole and returning it twice over in one message. `read_multiple_files` returns at most 10 MiB of files per call and reports each file that does not fit as an error in its place. Both also refuse a binary file, one with a NUL byte near its start, and point at `read_media_file` ([#5968](https://github.com/modelcontextprotocol/servers/issues/5968)).
