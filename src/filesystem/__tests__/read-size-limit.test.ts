// Protocol-level tests that a whole-file text read is bounded (#5968): a file
// over the limit, or a binary one, is refused with an error the model can act
// on, and never truncated. Large files are sparse (truncate), so they cost no
// disk; where the content must be text, it is written. A file that yields more
// than its size says (one that grows, or one under /proc) is staged by making
// the descriptor's fstat report 0.

import fs from "fs/promises";
import fsSync from "fs";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Client } from "@modelcontextprotocol/client";
import { MAX_TEXT_READ_BYTES } from "../lib.js";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

const LIMIT = MAX_TEXT_READ_BYTES;
const TOO_LARGE = "File too large to read whole";
const BINARY = "Not a text file";

let dir: string;
let conn: Connected;
let client: Client;

beforeEach(async () => {
  quietStderr();
  dir = await makeTempDir("mcp-fs-read-limit-");
  conn = await connect([dir]);
  client = conn.client;
});

afterEach(async () => {
  vi.restoreAllMocks();
  await conn.close();
  await fs.rm(dir, { recursive: true, force: true });
});

async function write(name: string, content: string | Buffer): Promise<string> {
  const file = path.join(dir, name);
  await fs.writeFile(file, content);
  return file;
}

/** `bytes` of text in 100-byte lines. */
function lines(bytes: number): string {
  return `${"a".repeat(99)}\n`.repeat(Math.ceil(bytes / 100)).slice(0, bytes);
}

/** Make every descriptor report a size of 0, as a file under /proc does. */
function reportNoSize(): void {
  const fstatSync = fsSync.fstatSync;
  vi.spyOn(fsSync, "fstatSync").mockImplementation(((
    fd: number,
    options: fsSync.StatSyncOptions & { bigint: true },
  ) => {
    const stats = fstatSync(fd, options);
    stats.size = 0n;
    return stats;
  }) as typeof fsSync.fstatSync);
}

describe.each(["read_text_file", "read_file"])("%s", (tool) => {
  it("reads a file of exactly the limit whole", async () => {
    const content = lines(LIMIT);
    const result = await call(client, tool, {
      path: await write("at.txt", content),
    });
    expect(result.isError).toBeFalsy();
    expect(textOf(result) === content).toBe(true);
    // The message an SDK stdio client accepts by default, which the limit is
    // chosen to stay under.
    expect(Buffer.byteLength(JSON.stringify(result))).toBeLessThan(
      10 * 1024 * 1024,
    );
  });

  it("refuses one byte more, giving the size, the limit and head/tail", async () => {
    const result = await call(client, tool, {
      path: await write("over.txt", lines(LIMIT + 1)),
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(TOO_LARGE);
    expect(textOf(result)).toContain(`${LIMIT + 1} bytes`);
    expect(textOf(result)).toContain(`the limit is ${LIMIT} bytes (4.00 MB)`);
    expect(textOf(result)).toContain("head or tail");
  });
});

describe("read_text_file", () => {
  it("still reads the head and the tail of a file over the limit", async () => {
    const file = await write("log.txt", `first\n${lines(LIMIT)}\nlast\n`);
    expect(
      textOf(await call(client, "read_text_file", { path: file, head: 1 })),
    ).toBe("first");
    expect(
      textOf(await call(client, "read_text_file", { path: file, tail: 1 })),
    ).toBe("last");
  });

  it("reads a file that reports no size", async () => {
    const file = await write("proc.txt", "content\n");
    reportNoSize();
    expect(textOf(await call(client, "read_text_file", { path: file }))).toBe(
      "content\n",
    );
  });

  it("stops past the limit in a file whose size does not show it", async () => {
    const file = await write("grows.txt", lines(LIMIT + 200_000));
    reportNoSize();
    const read = vi.spyOn(fsSync, "read");
    const result = await call(client, "read_text_file", { path: file });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(TOO_LARGE);
    expect(textOf(result)).toContain(`more than ${LIMIT} bytes`);
    // fs.read(fd, buffer, offset, length, position, callback)
    let requested = 0;
    for (const args of read.mock.calls as unknown[][]) {
      requested += Number(args[3]);
    }
    expect(requested).toBe(LIMIT + 1);
  });

  it("refuses a file with a NUL byte near its start", async () => {
    const result = await call(client, "read_text_file", {
      path: await write("data.bin", Buffer.from([0x41, 0x00, 0x42])),
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(BINARY);
    expect(textOf(result)).toContain("read_media_file");
  });

  it("reads a file whose only NUL byte is further in", async () => {
    const content = `${lines(8000)}\0`;
    expect(
      textOf(
        await call(client, "read_text_file", {
          path: await write("late.txt", content),
        }),
      ),
    ).toBe(content);
  });

  it("reads an empty file", async () => {
    const result = await call(client, "read_text_file", {
      path: await write("empty.txt", ""),
    });
    expect(result.isError).toBeFalsy();
    expect(textOf(result)).toBe("");
  });
});

describe("read_multiple_files", () => {
  it("reports an oversized and a binary file in place, and reads the rest", async () => {
    const big = path.join(dir, "big.txt");
    await fs.writeFile(big, "");
    await fs.truncate(big, LIMIT + 1);
    const binary = await write("data.bin", Buffer.alloc(16));
    const small = await write("small.txt", "small");
    const result = await call(client, "read_multiple_files", {
      paths: [big, binary, path.join(dir, "missing.txt"), small],
    });
    expect(result.isError).toBeFalsy();
    const parts = textOf(result).split("\n---\n");
    expect(parts).toHaveLength(4);
    expect(parts[0]).toContain(`${big}: Error - ${TOO_LARGE}`);
    expect(parts[1]).toContain(`${binary}: Error - ${BINARY}`);
    expect(parts[2]).toContain("missing.txt: Error - ");
    expect(parts[3]).toBe(`${small}:\nsmall\n`);
  });

  it("bounds the files of one call together, in the order given", async () => {
    const half = lines(LIMIT / 2);
    const first = await write("first.txt", half);
    const second = await write("second.txt", `${half}b`);
    const third = await write("third.txt", half);
    const fourth = await write("fourth.txt", "");
    const fifth = await write("fifth.txt", "x");
    const parts = textOf(
      await call(client, "read_multiple_files", {
        paths: [first, second, third, fourth, fifth],
      }),
    ).split("\n---\n");
    expect(parts[0] === `${first}:\n${half}\n`).toBe(true);
    expect(parts[1]).toContain(`${second}: Error - Not read: `);
    expect(parts[1]).toContain(`${LIMIT / 2 + 1} bytes`);
    expect(parts[1]).toContain(`leave ${LIMIT / 2} bytes`);
    expect(parts[1]).toContain("Read it in another call");
    expect(parts[2] === `${third}:\n${half}\n`).toBe(true);
    expect(parts[3]).toBe(`${fourth}:\n\n`);
    expect(parts[4]).toContain("leave 0 bytes");
  });

  it("points at head and tail, not another call, for a file no call can read", async () => {
    const small = await write("small.txt", "small");
    const big = await write("big.txt", lines(LIMIT + 1));
    const text = textOf(
      await call(client, "read_multiple_files", { paths: [small, big] }),
    );
    expect(text).toContain(`${big}: Error - ${TOO_LARGE}`);
    expect(text).not.toContain("another call");
  });

  it("holds the shared limit for files that report no size", async () => {
    const small = await write("small.txt", "small");
    const big = await write("big.txt", lines(LIMIT));
    reportNoSize();
    const text = textOf(
      await call(client, "read_multiple_files", { paths: [small, big] }),
    );
    expect(text).toContain(`${small}:\nsmall\n`);
    expect(text).toContain(`more than ${LIMIT - 5} bytes`);
  });
});

it("leaves read_media_file and edit_file able to read a file over the limit", async () => {
  const file = await write("big.txt", `first\n${lines(LIMIT)}`);
  const media = await call(client, "read_media_file", { path: file });
  expect(media.isError).toBeFalsy();
  const edited = await call(client, "edit_file", {
    path: file,
    edits: [{ oldText: "first\n", newText: "changed\n" }],
  });
  expect(edited.isError).toBeFalsy();
  expect(
    textOf(await call(client, "read_text_file", { path: file, head: 1 })),
  ).toBe("changed");
});
