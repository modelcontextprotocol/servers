---
"@modelcontextprotocol/server-filesystem": patch
---

Every write tool now refuses to write when a `--read-only-dir` directory was renamed into the place of the directory it validated, between validation and the write: the directory a write enters, and each directory above it, are compared with the read-only directories by identity (#5867).
