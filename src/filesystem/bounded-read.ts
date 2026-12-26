// The one loop that reads a file's whole contents, and it takes a limit (#6034).
//
// A file inside an allowed directory can be any size, and the model chooses
// which one to read, so a read with no limit lets one call take the server's
// memory to the size of the file and beyond. Every whole-file read goes
// through readUpTo, which has no default limit: a new caller has to choose
// one. Nothing is truncated, so a partial file is never taken for a whole one.

import type { ReadableFile } from "./pinned-directory.js";

const READ_CHUNK_SIZE = 64 * 1024;

/** A file holds more than the `limit` bytes its reader accepts. */
export class FileTooLargeError extends Error {
  constructor(
    /** The file's size; undefined when it holds more than its size said. */
    readonly size: number | undefined,
    readonly limit: number,
  ) {
    super(
      `File too large: it is ${size === undefined ? `more than ${limit}` : size} bytes, ` +
        `and the limit is ${limit} bytes`,
    );
    this.name = "FileTooLargeError";
  }
}

/**
 * The whole of `file`, or a FileTooLargeError when it holds over `limit` bytes.
 *
 * The read stops one byte past the limit whatever size the file reported: it
 * can grow while it is read, and one under /proc reports a size of 0.
 */
export async function readUpTo(
  file: ReadableFile,
  limit: number,
): Promise<Buffer> {
  if (file.size > limit) throw new FileTooLargeError(file.size, limit);
  const chunks: Buffer[] = [];
  let bytes = 0;
  for (;;) {
    const chunk = Buffer.allocUnsafe(
      Math.min(READ_CHUNK_SIZE, limit + 1 - bytes),
    );
    const { bytesRead } = await file.read(chunk, 0, chunk.length, bytes);
    if (bytesRead === 0) return Buffer.concat(chunks, bytes);
    chunks.push(chunk.subarray(0, bytesRead));
    bytes += bytesRead;
    if (bytes > limit) throw new FileTooLargeError(undefined, limit);
  }
}
