---
"@modelcontextprotocol/server-filesystem": patch
---

`edit_file` no longer multiplies an indent when an edit mixes tabs and spaces. When only whitespace differs from the file, each line's own indentation is now measured, a tab counting as one indent level and a space as one column, so replacing a tab-indented line with one indented by 8 spaces in a 4-space file writes 8 spaces rather than 32.
