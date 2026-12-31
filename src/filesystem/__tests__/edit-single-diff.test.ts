// edit_file runs one line diff per call (#6011). It used to run two on the
// same text: one for the diff it returns, one to carry the file's line
// endings over to the edited text (#5909). The carrying now walks the returned
// diff's hunks, so these tests count the line diffs, rather than time them,
// and pin the shapes where hunks say less than a full diff does: kept lines
// between and around hunks, an empty side, and the "\ No newline at end of
// file" lines. The endings themselves are covered by
// edit-mixed-line-endings.test.ts.

import fs from "fs/promises";
import path from "path";
import { lineDiff } from "diff";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { applyFileEdits } from "../lib.js";
import { makeTempDir } from "./helpers.js";

describe("edit_file computes one line diff", () => {
  let dir: string;
  let file: string;

  beforeEach(async () => {
    dir = await makeTempDir("mcp-fs-edit-single-diff-");
    file = path.join(dir, "file.txt");
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await fs.rm(dir, { recursive: true, force: true });
  });

  /**
   * Edit a file holding `before` (its [oldText, newText] pairs applied in
   * order) and return the hunks of the diff, the bytes left on disk, and how
   * many line diffs ran. Every line diff the library makes, whichever function
   * asks for it, goes through `lineDiff`.
   */
  async function edit(
    before: string,
    edits: Array<[string, string]>,
    dryRun = false,
  ) {
    await fs.writeFile(file, before);
    const diffs = vi.spyOn(lineDiff, "diff");
    const result = await applyFileEdits(
      file,
      edits.map(([oldText, newText]) => ({ oldText, newText })),
      dryRun,
    );
    const count = diffs.mock.calls.length;
    diffs.mockRestore();
    const at = result.indexOf("@@");
    return {
      hunks: at === -1 ? "" : result.slice(at, result.lastIndexOf("```")),
      bytes: await fs.readFile(file, "utf-8"),
      count,
    };
  }

  it.each([
    ["LF", "a\nb\nc\n", "a\nB\nc\n"],
    ["CRLF", "a\r\nb\r\nc\r\n", "a\r\nB\r\nc\r\n"],
    ["mixed", "a\r\nb\nc\r\n", "a\r\nB\nc\r\n"],
  ])("on a file with %s endings", async (_name, before, after) => {
    const { bytes, count } = await edit(before, [["b", "B"]]);
    expect(bytes).toBe(after);
    expect(count).toBe(1);
  });

  it("in a dry run, which writes nothing", async () => {
    const { hunks, bytes, count } = await edit("a\r\nb\n", [["b", "B"]], true);
    expect(hunks).toBe("@@ -1,2 +1,2 @@\n a\n-b\n+B\n");
    expect(bytes).toBe("a\r\nb\n");
    expect(count).toBe(1);
  });

  it("for several edits, keeping the endings between and around their hunks", async () => {
    // Lines 1 to 60, every third one CRLF, so an ending carried from the
    // wrong line shows.
    const line = (n: number) => `line ${n}${n % 3 === 0 ? "\r\n" : "\n"}`;
    const lines = Array.from({ length: 60 }, (_, i) => line(i + 1));
    const { hunks, bytes, count } = await edit(lines.join(""), [
      ["line 10\n", "line 10\nadded\n"],
      ["line 30\n", ""],
      ["line 50\nline 51\n", "LINE 50\nLINE 51\n"],
    ]);
    expect(hunks.match(/^@@.*@@$/gm)).toEqual([
      "@@ -7,8 +7,9 @@",
      "@@ -26,9 +27,8 @@",
      "@@ -46,10 +46,10 @@",
    ]);
    const expected = [...lines];
    expected[9] += "added\n";
    expected[29] = "";
    expected[49] = "LINE 50\n";
    expected[50] = "LINE 51\r\n";
    expect(bytes).toBe(expected.join(""));
    expect(count).toBe(1);
  });

  it("when an empty file is filled", async () => {
    const { hunks, bytes, count } = await edit("", [["", "a\nb\n"]]);
    expect(hunks).toBe("@@ -0,0 +1,2 @@\n+a\n+b\n");
    expect(bytes).toBe("a\nb\n");
    expect(count).toBe(1);
  });

  it("when a file is emptied", async () => {
    const { hunks, bytes, count } = await edit("a\r\nb\n", [["a\nb\n", ""]]);
    expect(hunks).toBe("@@ -1,2 +0,0 @@\n-a\n-b\n");
    expect(bytes).toBe("");
    expect(count).toBe(1);
  });

  it("when nothing changes", async () => {
    const { hunks, bytes, count } = await edit("a\r\nb\nc", [["b", "b"]]);
    expect(hunks).toBe("");
    expect(bytes).toBe("a\r\nb\nc");
    expect(count).toBe(1);
  });

  it("when the last line has no newline, so the diff notes it inside a run", async () => {
    // Two lines replace two, so each keeps the ending of the line it replaces.
    // The note after "-c" is not a line, and does not split that run.
    const { hunks, bytes, count } = await edit("a\nb\r\nc", [
      ["b\nc", "B\nC\n"],
    ]);
    expect(hunks).toBe(
      "@@ -1,3 +1,3 @@\n a\n-b\n-c\n\\ No newline at end of file\n+B\n+C\n",
    );
    expect(bytes).toBe("a\nB\r\nC\n");
    expect(count).toBe(1);
  });

  it("but diffs again for a file with \\r\\r\\n, whose returned diff ignores the extra \\r", async () => {
    // Normalizing "\r\r\n" once leaves "\r\n". The endings are carried by a
    // diff of that text, which keeps the second "a" (LF); the returned diff
    // normalizes again, sees two equal lines, and keeps the first.
    const { hunks, bytes, count } = await edit("a\r\r\na\nb\n", [
      ["a\r\r\n", ""],
    ]);
    expect(hunks).toBe("@@ -1,3 +1,2 @@\n a\n-a\n b\n");
    expect(bytes).toBe("a\nb\n");
    expect(count).toBe(2);
  });
});
