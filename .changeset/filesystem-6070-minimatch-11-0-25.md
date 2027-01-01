---
"@modelcontextprotocol/server-filesystem": patch
---

Require `minimatch` 11.0.25 or later, clearing three advisories against the version previously locked (11.0.12): superlinear compile time for some patterns (GHSA-p9q2-3w37-w9wr), a pattern cache that retains large expansions (GHSA-x3pc-7mcg-p4r2), and a matcher cache whose eviction can be bypassed, so it retains excessive memory (GHSA-69rp-mmxg-f33g). The last also affects `@isaacs/nonrecursive-glob-match`, which `minimatch` now brings in at 1.1.13 or later, past the affected versions.
