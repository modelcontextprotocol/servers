---
"@modelcontextprotocol/server-filesystem": patch
---

Require `minimatch` 11.0.25 or later, clearing two advisories against the version previously locked (11.0.12): superlinear compile time for some patterns (GHSA-p9q2-3w37-w9wr) and a pattern cache that retains large expansions (GHSA-x3pc-7mcg-p4r2). It brings in `@isaacs/nonrecursive-glob-match` 1.1.13 or later, which clears a third: excessive memory retention after cache eviction (GHSA-69rp-mmxg-f33g).
