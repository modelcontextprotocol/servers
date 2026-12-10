// edit_file on a file with mixed line endings (#5829). Edits match on text
// normalized to LF, and the result used to be written back with the file's
// predominant ending on every line, so lines no edit touched silently changed
// their endings while the returned diff (computed on normalized text) showed
// nothing. Each line break is now tracked through the edits: a break inside
// the text an edit replaced goes with it, a break the edit adds takes the
// predominant ending, and every other break keeps its own. These tests write
// mixed files and assert the exact bytes on disk.

import fs from "fs/promises";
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

describe("edit_file on a file with mixed line endings", () => {
  let dir: string;
  let conn: Connected;
  let file: string;

  beforeEach(async () => {
    quietStderr();
    dir = await makeTempDir("mcp-fs-edit-mixed-eol-");
    conn = await connect([dir]);
    file = path.join(dir, "mixed.txt");
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await conn.close();
    await fs.rm(dir, { recursive: true, force: true });
  });

  async function edit(oldText: string, newText: string, dryRun = false) {
    const result = await call(conn.client, "edit_file", {
      path: file,
      edits: [{ oldText, newText }],
      dryRun,
    });
    expect(result.isError).toBeFalsy();
    return result;
  }

  async function bytes(): Promise<string> {
    return fs.readFile(file, "utf-8");
  }

  it("keeps a lone CRLF line in a mostly LF file", async () => {
    await fs.writeFile(file, "a\nb\r\nc\nd\n");
    await edit("d", "D");
    expect(await bytes()).toBe("a\nb\r\nc\nD\n");
  });

  it("keeps a lone LF line in a mostly CRLF file", async () => {
    await fs.writeFile(file, "a\r\nb\nc\r\nd\r\n");
    await edit("d", "D");
    expect(await bytes()).toBe("a\r\nb\nc\r\nD\r\n");
  });

  it("leaves the file byte for byte unchanged on a no-op edit", async () => {
    await fs.writeFile(file, "x\r\ny\nz\n");
    await edit("z", "z");
    expect(await bytes()).toBe("x\r\ny\nz\n");
  });

  it("gives inserted lines the predominant ending", async () => {
    await fs.writeFile(file, "a\r\nb\nc\r\nd\r\n");
    await edit("c\nd", "c\nnew1\nnew2\nd");
    expect(await bytes()).toBe("a\r\nb\nc\r\nnew1\r\nnew2\r\nd\r\n");
  });

  it("keeps untouched endings around a whitespace-tolerant multi-line match", async () => {
    await fs.writeFile(file, "head\r\n  one\n  two\n  three\ntail\r\n");
    await edit("one\ntwo", "one\nTWO");
    expect(await bytes()).toBe("head\r\n  one\n  TWO\n  three\ntail\r\n");
  });

  it("previews the edit in a dry run without touching the file", async () => {
    await fs.writeFile(file, "a\nb\r\nc\nd\n");
    const result = await edit("d", "D", true);
    expect(textOf(result)).toContain("-d\n+D\n");
    expect(await bytes()).toBe("a\nb\r\nc\nd\n");
  });

  it("still writes a CRLF-only file with CRLF on every line", async () => {
    await fs.writeFile(file, "a\r\nb\r\nc\r\n");
    await edit("b", "B\nB2");
    expect(await bytes()).toBe("a\r\nB\r\nB2\r\nc\r\n");
  });

  it("still writes an LF-only file with LF on every line", async () => {
    await fs.writeFile(file, "a\nb\nc\n");
    await edit("b", "B\nB2");
    expect(await bytes()).toBe("a\nB\nB2\nc\n");
  });

  it("keeps the surviving line's ending when one of two equal lines is deleted", async () => {
    // The two deletions leave the same text, but different lines survive.
    await fs.writeFile(file, "a\nx\r\nx\nz\n");
    await edit("a\nx\n", "a\n");
    expect(await bytes()).toBe("a\nx\nz\n");
    await fs.writeFile(file, "a\nx\r\nx\nz\n");
    await edit("x\nz", "z");
    expect(await bytes()).toBe("a\nx\r\nz\n");
  });

  it("keeps a changed line's own ending when the edit leaves its break alone", async () => {
    await fs.writeFile(file, "a\nb\r\nc\n");
    await edit("b", "B");
    expect(await bytes()).toBe("a\nB\r\nc\n");
  });

  it("gives a break added after a last line without one the predominant ending", async () => {
    await fs.writeFile(file, "a\r\nb\nc\r\nd");
    await edit("d", "d\ne");
    expect(await bytes()).toBe("a\r\nb\nc\r\nd\r\ne");
  });

  it("keeps a missing final ending missing", async () => {
    await fs.writeFile(file, "a\nb\r\nc");
    await edit("c", "C");
    expect(await bytes()).toBe("a\nb\r\nC");
  });

  it("treats a lone CR inside a line as part of the line", async () => {
    await fs.writeFile(file, "a\rx\nb\r\nc\n");
    await edit("c", "C");
    expect(await bytes()).toBe("a\rx\nb\r\nC\n");
  });

  it("drops the breaks of removed lines and keeps the rest", async () => {
    await fs.writeFile(file, "a\r\nb\nc\r\n");
    await edit("b\n", "");
    expect(await bytes()).toBe("a\r\nc\r\n");
  });

  it("tracks breaks through a whitespace-tolerant match that joins the next line", async () => {
    await fs.writeFile(file, "head\r\n  one\n  two\ntail\r\nend\n");
    // oldText ends a line and newText does not, so newText's last line runs
    // into the line after the match, as an exact replacement would leave it.
    await edit("one\ntwo\n", "ONE");
    expect(await bytes()).toBe("head\r\n  ONEtail\r\nend\n");
  });

  it("leaves the file byte for byte unchanged on a multi-line no-op edit", async () => {
    await fs.writeFile(file, "x\r\ny\nz\n");
    await edit("x\ny", "x\ny");
    expect(await bytes()).toBe("x\r\ny\nz\n");
  });

  it("leaves a whitespace-tolerant multi-line no-op byte for byte unchanged", async () => {
    await fs.writeFile(file, "  x\r\n  y\nz\n");
    await edit("x\ny", "x\ny");
    expect(await bytes()).toBe("  x\r\n  y\nz\n");
  });

  it("keeps the breaks of a line-for-line replacement", async () => {
    await fs.writeFile(file, "a\nb\r\nc\nd\n");
    await edit("b\nc", "B\nC");
    expect(await bytes()).toBe("a\nB\r\nC\nd\n");
  });

  it("applies an edit that adds a very large number of lines", async () => {
    await fs.writeFile(file, "a\r\nmarker\nb\r\n");
    const added = "x\n".repeat(200000);
    await edit("marker\n", added);
    expect(await bytes()).toBe(`a\r\n${"x\r\n".repeat(200000)}b\r\n`);
  });
});
