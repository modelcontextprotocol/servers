---
"@modelcontextprotocol/server-filesystem": patch
---

Require `minimatch` 11.0.8 or later, clearing two advisories against the version previously locked (11.0.5): quadratic compile time for long wildcard patterns (GHSA-cf2h-pxjq-68xw) and a global pattern cache that retains large expansions (GHSA-hqmv-qgp3-jx75).
