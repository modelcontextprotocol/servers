---
"@modelcontextprotocol/server-everything": patch
---

`gzip-file-as-resource`: a `GZIP_MAX_FETCH_SIZE` or `GZIP_MAX_FETCH_TIME_MILLIS` value that is not a whole number (such as `10MB`, an empty string or a negative) now falls back to the documented default, with a one-line warning on stderr, instead of silently removing the size cap and aborting every fetch at once.
