// The one loop that reads a file's whole contents, and it takes a limit (#6034).
//
// A file inside an allowed directory can be any size, and a client can only
// receive a message so large, so a read whose bytes go back to the client is
// refused with a clear error rather than sent as a message that fails. The
// limit has no default: each caller says what its own is, or that it has none
// (Infinity). Nothing is truncated, so a partial file is never taken for a
// whole one.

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
 * Fill `buffer` from `position` on, and return how many bytes that took: fewer
 * than it holds only at the end of the file. The kernel may return less than
 * was asked for, and keeping a mostly empty buffer for each such read would
 * hold far more memory than the bytes read.
 */
async function fillFrom(
  file: ReadableFile,
  buffer: Buffer,
  position: number,
): Promise<number> {
  let filled = 0;
  while (filled < buffer.length) {
    const { bytesRead } = await file.read(
      buffer,
      filled,
      buffer.length - filled,
      position + filled,
    );
    if (bytesRead === 0) break;
    filled += bytesRead;
  }
  return filled;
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
    const filled = await fillFrom(file, chunk, bytes);
    chunks.push(chunk.subarray(0, filled));
    bytes += filled;
    if (bytes > limit) throw new FileTooLargeError(undefined, limit);
    if (filled < chunk.length) return Buffer.concat(chunks, bytes);
  }
}
