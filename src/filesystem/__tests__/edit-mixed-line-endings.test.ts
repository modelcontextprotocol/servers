// edit_file on a file with mixed line endings (#5829). Edits match on text
// normalized to LF, and the result used to be written back with the file's
// predominant ending on every line, so lines no edit touched silently changed
// their endings while the returned diff (computed on normalized text) showed
// nothing. Each line break is now carried through the line diff the edit
// returns (#5909): a line the diff keeps keeps its own ending, including a
// context line oldText and newText both repeat; lines the diff replaces one
// for one keep theirs; any other added line takes the predominant ending. So
// no ending changes on a line the diff shows as unchanged, whichever match
// path applied the edit. These tests write mixed files and assert the exact
// bytes on disk.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  call,
  connect,
  diffOf,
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

  it("keeps the ending of the equal line the diff keeps, whichever of two is deleted", async () => {
    // The two deletions leave the same text and return the same diff, which
    // keeps the first x, so both write the first x's ending (#5909).
    await fs.writeFile(file, "a\nx\r\nx\nz\n");
    const first = textOf(await edit("a\nx\n", "a\n"));
    expect(first).toContain(" a\n x\n-x\n z\n");
    expect(await bytes()).toBe("a\nx\r\nz\n");
    await fs.writeFile(file, "a\nx\r\nx\nz\n");
    const second = textOf(await edit("x\nz", "z"));
    expect(second).toBe(first);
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

  it("carries breaks through a whitespace-tolerant match that joins the next line", async () => {
    await fs.writeFile(file, "head\r\n  one\n  two\ntail\r\nend\n");
    // oldText ends a line and newText does not, so newText's last line runs
    // into the line after the match, as an exact replacement would leave it.
    // The diff replaces three lines with one, so that line is new and takes
    // the predominant ending (LF), and the lines around it keep theirs.
    const result = await edit("one\ntwo\n", "ONE");
    expect(textOf(result)).toContain("-  one\n-  two\n-tail\n+  ONEtail\n");
    expect(await bytes()).toBe("head\r\n  ONEtail\nend\n");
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
  // #5909: an edit that adds or removes lines used to reset every break inside
  // the replaced text to the predominant ending, including those of context
  // lines that oldText and newText both repeat, which the diff showed as
  // unchanged; and the two match paths counted the breaks differently.
  describe("context lines repeated in oldText and newText (#5909)", () => {
    it("keeps a context line's ending when a line is inserted after it", async () => {
      await fs.writeFile(file, "a\nb\r\nc\nd\n");
      const result = await edit("b\nc", "b\nX\nc");
      expect(textOf(result)).toContain(" b\n+X\n c\n");
      expect(await bytes()).toBe("a\nb\r\nX\nc\nd\n");
    });

    it("keeps a context line's ending when an inserted line pushes it down", async () => {
      await fs.writeFile(file, "a\r\nb\nc\nd\n");
      await edit("a\nb\nc", "X\na\nb\nc");
      expect(await bytes()).toBe("X\na\r\nb\nc\nd\n");
    });

    it("keeps a context line's ending when the line after it is removed", async () => {
      await fs.writeFile(file, "a\nb\r\nc\nd\n");
      const result = await edit("b\nc\n", "b\n");
      expect(textOf(result)).toContain(" b\n-c\n");
      expect(await bytes()).toBe("a\nb\r\nd\n");
    });

    it("keeps a context line's ending when the match starts inside its line", async () => {
      await fs.writeFile(file, "xa\r\nb\nc\n");
      await edit("a\nb", "a\nY\nb");
      expect(await bytes()).toBe("xa\r\nY\nb\nc\n");
    });

    it("writes the same bytes whichever match path applies the edit", async () => {
      await fs.writeFile(file, "a\nb\r\nc\n");
      await edit("b\n", "b\nX\n"); // exact
      const exact = await bytes();
      await fs.writeFile(file, "a\nb\r\nc\n");
      await edit("  b\n", "  b\nX\n"); // whitespace-tolerant
      expect(await bytes()).toBe(exact);
      expect(exact).toBe("a\nb\r\nX\nc\n");
    });

    it("writes the same bytes whichever path applies a multi-line edit", async () => {
      await fs.writeFile(file, "a\nb\r\nc\nd\n");
      await edit("b\nc", "b\nX\nc"); // exact
      const exact = await bytes();
      await fs.writeFile(file, "a\nb\r\nc\nd\n");
      await edit("  b\nc", "  b\nX\nc"); // whitespace-tolerant
      expect(await bytes()).toBe(exact);
      expect(exact).toBe("a\nb\r\nX\nc\nd\n");
    });

    it("previews in a dry run the bytes it then writes", async () => {
      await fs.writeFile(file, "a\nb\r\nc\nd\n");
      const preview = diffOf(await edit("b\nc", "b\nX\nc", true));
      expect(await bytes()).toBe("a\nb\r\nc\nd\n");
      expect(diffOf(await edit("b\nc", "b\nX\nc"))).toBe(preview);
      expect(await bytes()).toBe("a\nb\r\nX\nc\nd\n");
    });

    it("carries endings through several edits in one call", async () => {
      await fs.writeFile(file, "a\r\nb\nc\r\nd\n");
      const result = await call(conn.client, "edit_file", {
        path: file,
        edits: [
          { oldText: "a\nb", newText: "a\nA2\nb" },
          { oldText: "c\nd", newText: "c\nd\nD2" },
        ],
      });
      expect(result.isError).toBeFalsy();
      // Predominant ending: CRLF and LF tie, so LF.
      expect(await bytes()).toBe("a\r\nA2\nb\nc\r\nd\nD2\n");
    });
  });
});
