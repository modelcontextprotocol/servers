// Protocol-level tests that read_text_file's head and tail cost time linear in
// the bytes they read, and that reading in larger chunks changed none of what
// they return. headFile once searched everything it had accumulated for a line
// break after every 1 KiB read, so a file with no line break took time
// quadratic in its size (seconds at a few MiB); tailFile read 1 KiB at a time
// and inserted every chunk at the front of its list.
//
// The reads go through a wrapper around openFileForReading, so a test can
// count the read calls a request makes (a deterministic measure of the chunk
// size) and cap how many bytes each call returns (a short read, which the
// kernel is allowed to return). Capping head's reads at 1 KiB makes it handle
// as many chunks as the old code did; only the one test that needs it is
// timed, with a bound far above the linear cost and far below the quadratic.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Client } from "@modelcontextprotocol/client";
import { MAX_TEXT_READ_BYTES } from "../lib.js";
import * as pinned from "../pinned-directory.js";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

vi.mock(import("../pinned-directory.js"), async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, openFileForReading: vi.fn(actual.openFileForReading) };
});

const openFileForReading = vi.mocked(pinned.openFileForReading);
const { openFileForReading: realOpenFileForReading } = await vi.importActual<
  typeof import("../pinned-directory.js")
>("../pinned-directory.js");

const CHUNK = 64 * 1024;

/**
 * Route the next file opened for reading through a wrapper that counts its
 * read calls and, given `maxBytesPerRead`, returns at most that many bytes
 * from each.
 */
function instrumentReads(maxBytesPerRead?: number): { reads: number } {
  const stats = { reads: 0 };
  openFileForReading.mockImplementationOnce(async (filePath) => {
    const file = await realOpenFileForReading(filePath);
    return {
      ...file,
      read: (buffer, offset, length, position) => {
        stats.reads++;
        return file.read(
          buffer,
          offset,
          maxBytesPerRead === undefined
            ? length
            : Math.min(length, maxBytesPerRead),
          position,
        );
      },
    };
  });
  return stats;
}

// What head and tail return, computed from the whole file at once.
function expectedHead(content: string, n: number): string {
  const parts = content.split("\n");
  const lines = parts
    .slice(0, -1)
    .map((line) => (line.endsWith("\r") ? line.slice(0, -1) : line));
  const last = parts[parts.length - 1];
  if (last.length > 0) lines.push(last);
  return lines.slice(0, n).join("\n");
}

function expectedTail(content: string, n: number): string {
  if (n === 0) return "";
  const text = content.replace(/\r\n/g, "\n").replace(/\n$/, "");
  return text.split("\n").slice(-n).join("\n");
}

describe("read_text_file head and tail read in linear time", () => {
  let dir: string;
  let conn: Connected;
  let client: Client;
  let stderr: ReturnType<typeof quietStderr>;

  beforeEach(async () => {
    // The server logs its roots decision to stderr on every connect.
    stderr = quietStderr();
    dir = await makeTempDir("mcp-fs-head-tail-");
    conn = await connect([dir]);
    client = conn.client;
  });

  afterEach(async () => {
    await conn.close();
    stderr.mockRestore();
    // Reset, not clear: a test that fails before its file is opened would
    // otherwise leave its queued wrapper for the next test's open.
    openFileForReading.mockReset();
    await fs.rm(dir, { recursive: true, force: true });
  });

  async function read(
    content: string | Buffer,
    key: "head" | "tail",
    n: number,
  ): Promise<string> {
    const target = path.join(dir, "file.txt");
    await fs.writeFile(target, content);
    return textOf(
      await call(client, "read_text_file", { path: target, [key]: n }),
    );
  }

  describe("on a file with no line break", () => {
    // The most a call returns (#6034), so the longest line it can read.
    const size = MAX_TEXT_READ_BYTES;
    const content = Buffer.alloc(size, "A");

    it("head reads it in 64 KiB chunks and returns it whole", async () => {
      const stats = instrumentReads();
      const result = await read(content, "head", 3);
      expect(result.length).toBe(size);
      // One read per chunk, plus the read that finds the end of the file.
      expect(stats.reads).toBe(size / CHUNK + 1);
    });

    it("tail reads it in 64 KiB chunks and returns it whole", async () => {
      const stats = instrumentReads();
      const result = await read(content, "tail", 2);
      expect(result.length).toBe(size);
      expect(stats.reads).toBe(size / CHUNK);
    });

    it("head searches only the bytes each read returned", async () => {
      // Capped at 1 KiB a read, head handles 4096 chunks. Searching all it
      // has accumulated after each one, as it once did, takes many seconds
      // here; searching each chunk alone takes milliseconds.
      const stats = instrumentReads(1024);
      const started = performance.now();
      const result = await read(content, "head", 3);
      const elapsed = performance.now() - started;
      expect(result.length).toBe(size);
      expect(stats.reads).toBe(size / 1024 + 1);
      expect(elapsed).toBeLessThan(2000);
    });
  });

  describe("returns what it returned before", () => {
    // Line breaks of both kinds, blank lines, a lone "\r", and characters of
    // two, three and four UTF-8 bytes, so short reads split each of them.
    const mixed =
      "first\r\nsecond\n\nþ界😀 wide\r\n\r\nlone\rcr\nlast line, no break";

    it.each([1, 2, 3, 5, 7])(
      "head, with reads of at most %i bytes",
      async (maxBytesPerRead) => {
        for (const content of [mixed, `${mixed}\n`, `${mixed}\r\n`, "x\r"]) {
          const lineCount = content.split("\n").length;
          for (let n = 0; n <= lineCount + 1; n++) {
            instrumentReads(maxBytesPerRead);
            expect(await read(content, "head", n)).toBe(
              expectedHead(content, n),
            );
          }
        }
      },
    );

    // Each case puts something across the 64 KiB boundary: a CRLF pair, a
    // multi-byte character, or the start of the first line asked for.
    const pad = (length: number) => "P".repeat(length);
    const boundaryCases: [string, string][] = [
      ["a CRLF pair", `${pad(CHUNK - 1)}\r\nnext\r\nmore\r\n`],
      ["a multi-byte character", `${pad(CHUNK - 1)}界\nsecond\nthird`],
      ["a four-byte character", `${pad(CHUNK - 2)}😀\nsecond\n`],
    ];

    it.each(boundaryCases)("head, across %s at 64 KiB", async (_, content) => {
      for (const n of [1, 2, 3, 4]) {
        expect(await read(content, "head", n)).toBe(expectedHead(content, n));
      }
    });

    const tailCases: [string, string][] = [
      ["a long line", `x\r\n${pad(CHUNK - 3)}\r\nend\r\n`],
      [
        "a CRLF pair split at the boundary",
        `head\r\nx\r\n${pad(CHUNK - 3)}\r\n`,
      ],
      ["a multi-byte character", `discard\n界${pad(CHUNK - 7)}\nlast`],
      [
        "the first line asked for",
        `head\n${pad(2 * CHUNK)}\n${pad(CHUNK / 2)}\n`,
      ],
    ];

    it.each(tailCases)("tail, across %s at 64 KiB", async (_, content) => {
      for (const n of [0, 1, 2, 3, 5]) {
        expect(await read(content, "tail", n)).toBe(expectedTail(content, n));
      }
    });
  });
});
