// edit_file on a file with mixed line endings (#5829). Edits match on text
// normalized to LF, and the result used to be written back with the file's
// predominant ending on every line, so lines no edit touched silently changed
// their endings while the returned diff (computed on normalized text) showed
// nothing. Untouched lines now keep their own endings; new and changed lines
// take the predominant one. The protocol tests write mixed files and assert
// the exact bytes on disk; the unit tests cover restoreLineEndings' edges.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { restoreLineEndings } from "../lib.js";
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
});

describe("restoreLineEndings", () => {
  it("gives a last line without an ending the predominant one when lines follow it", () => {
    expect(restoreLineEndings("a\r\nb\nc\r\nd", "a\nb\nc\nd\ne")).toBe(
      "a\r\nb\nc\r\nd\r\ne",
    );
  });

  it("keeps a missing final ending missing", () => {
    expect(restoreLineEndings("a\nb\r\nc", "a\nb\nC")).toBe("a\nb\r\nC");
  });

  it("treats a lone CR inside a line as part of the line", () => {
    expect(restoreLineEndings("a\rx\nb\r\nc\n", "a\rx\nB\nc\n")).toBe(
      "a\rx\nB\nc\n",
    );
  });

  it("drops the endings of removed lines", () => {
    expect(restoreLineEndings("a\r\nb\nc\r\n", "a\nc\n")).toBe("a\r\nc\r\n");
  });
});
