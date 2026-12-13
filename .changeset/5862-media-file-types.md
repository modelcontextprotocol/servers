---
"@modelcontextprotocol/server-filesystem": minor
---

`read_media_file` recognizes more file extensions. Common image formats (`.apng`, `.avif`, `.heic`, `.heif`, `.ico`, `.jxl`, `.tif`, `.tiff`) and audio formats (`.aac`, `.aif`, `.aiff`, `.m4a`, `.mid`, `.midi`, `.oga`, `.opus`) are now returned as `image` and `audio` content, and common video, document, archive and text files (such as `.mp4`, `.pdf`, `.zip` and `.md`) as an embedded resource with their own MIME type. All of these were `application/octet-stream` embedded resources before. A file with any other extension, or none, still is, and the tool description now says so.
