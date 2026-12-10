---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` no longer rewrites the line endings of lines no edit touched in a file with mixed endings (#5829). Line breaks are carried through the same line diff the tool returns, whichever way an edit matched: every line the diff shows as unchanged keeps its own ending, including context lines repeated in `oldText` and `newText`; lines the diff replaces one for one keep theirs; and any other line an edit adds takes the file's predominant ending. So the diff, and a dry run, shows every line whose ending changes (#5909).
