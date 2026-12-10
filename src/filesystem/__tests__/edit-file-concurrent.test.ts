// Concurrent edit_file calls on one file (#5856). Each call reads the whole
// file, edits it in memory and writes it back, and nothing used to order two
// calls between that read and that write: both read the original, the write
// that landed last discarded the other's edit, and both reported success.
// Calls on one path in one process now run one after the other, and a write
// by another process between a call's read and its write makes that call fail
// instead of overwriting it. These tests drive edit_file over the protocol.

import fs from "fs/promises";
import fsSync from "fs";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

describe("concurrent edit_file calls on one file", () => {
  let dir: string;
  let conn: Connected;
  let file: string;
  const before = "line 1: alpha\nline 2: beta\nline 3: gamma\n";

  beforeEach(async () => {
    quietStderr();
    dir = await makeTempDir("mcp-fs-edit-concurrent-");
    conn = await connect([dir]);
    file = path.join(dir, "file.txt");
    await fs.writeFile(file, before);
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await conn.close();
    await fs.rm(dir, { recursive: true, force: true });
  });

  function edit(oldText: string, newText: string) {
    return call(conn.client, "edit_file", {
      path: file,
      edits: [{ oldText, newText }],
    });
  }

  it("keeps both edits when two calls are sent at once", async () => {
    const results = await Promise.all([
      edit("line 1: alpha", "line 1: ALPHA"),
      edit("line 3: gamma", "line 3: GAMMA"),
    ]);
    expect(results.map((r) => r.isError ?? false)).toEqual([false, false]);
    expect(await fs.readFile(file, "utf-8")).toBe(
      "line 1: ALPHA\nline 2: beta\nline 3: GAMMA\n",
    );
  });

  it("keeps both edits when they leave files of different lengths", async () => {
    const long = "line 1: " + "A".repeat(4000);
    const results = await Promise.all([
      edit("line 1: alpha", long),
      edit("line 3: gamma", "line 3: GAMMA"),
    ]);
    expect(results.map((r) => r.isError ?? false)).toEqual([false, false]);
    expect(await fs.readFile(file, "utf-8")).toBe(
      `${long}\nline 2: beta\nline 3: GAMMA\n`,
    );
  });

  it("applies each call to the file the one before it left", async () => {
    // Both replace the same line, so whichever runs second no longer finds
    // it: one succeeds and one reports the mismatch, never both succeeding.
    // Order-independent, since the calls are validated before they queue.
    const results = await Promise.all([
      edit("line 2: beta", "line 2: BETA"),
      edit("line 2: beta", "line 2: Beta"),
    ]);
    expect(results.map((r) => r.isError ?? false).sort()).toEqual([
      false,
      true,
    ]);
    const winner = results[0].isError ? "line 2: Beta" : "line 2: BETA";
    expect(await fs.readFile(file, "utf-8")).toBe(
      `line 1: alpha\n${winner}\nline 3: gamma\n`,
    );
  });

  it("runs the next call after one that fails", async () => {
    const [failed, applied] = await Promise.all([
      edit("not in the file", "x"),
      edit("line 3: gamma", "line 3: GAMMA"),
    ]);
    expect(failed.isError).toBe(true);
    expect(applied.isError).toBeFalsy();
    expect(await fs.readFile(file, "utf-8")).toBe(
      "line 1: alpha\nline 2: beta\nline 3: GAMMA\n",
    );
  });

  /**
   * Have another process write `content` to the file at the moment edit_file
   * opens it to write: after this call read the file, before it writes.
   */
  function writeFromElsewhereBeforeTheWrite(content: string): void {
    const realOpen = fsSync.openSync;
    let done = false;
    vi.spyOn(fsSync, "openSync").mockImplementation(((
      p: fsSync.PathLike,
      flags?: fsSync.OpenMode,
      mode?: fsSync.Mode | null,
    ) => {
      if (
        !done &&
        typeof flags === "number" &&
        (flags & fsSync.constants.O_RDWR) !== 0
      ) {
        done = true;
        fsSync.writeFileSync(file, content);
      }
      return realOpen(p, flags ?? "r", mode);
    }) as typeof fsSync.openSync);
  }

  it.each([
    ["the same length", "line 1: alpha\nline 2: BETA\nline 3: gamma\n"],
    ["a shorter file", "line 1: alpha\n"],
    ["a longer file", `${before}line 4: delta\n`],
  ])(
    "refuses to overwrite a write from another process (%s)",
    async (_, written) => {
      writeFromElsewhereBeforeTheWrite(written);
      const result = await edit("line 3: gamma", "line 3: GAMMA");
      expect(result.isError).toBe(true);
      expect(textOf(result)).toContain(
        `Refusing to write: ${file} changed after it was read, so the edit was not applied`,
      );
      expect(await fs.readFile(file, "utf-8")).toBe(written);
    },
  );
});
