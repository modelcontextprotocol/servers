// edit_file's whitespace-tolerant match when the edit mixes tabs and spaces
// (#5975). One tab anywhere in the edit used to make every leading character
// count as an indent level, so a line the edit indented with 8 spaces was
// written to a 4-space file with 32. Each line's own indentation is now
// measured: a tab is one level, a space is one column. These tests drive
// edit_file over the protocol and read back what was written; the uniform
// tabs and uniform spaces cases (#4990) are in server-tools.test.ts.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  type Connected,
} from "./helpers.js";

interface Case {
  name: string;
  file: string;
  oldText: string;
  newText: string;
  expected: string;
}

const spaceFile: Case[] = [
  {
    name: "keeps 8 spaces at 8 when oldText's line has a tab (the issue's repro)",
    file: "def f():\n    x\n    y\n    z\n",
    oldText: "x\n\ty\nz\n",
    newText: "x\n        y\nz\n",
    expected: "def f():\n    x\n        y\n    z\n",
  },
  {
    name: "leaves the indentation alone when a tab becomes one level of spaces",
    file: "if a:\n    b\n",
    oldText: "if a: \n\tb",
    newText: "if a:\n    c",
    expected: "if a:\n    c\n",
  },
  {
    name: "indents by one level when spaces become two tabs",
    file: "if a:\n    b\n",
    oldText: "if a: \n    b",
    newText: "if a:\n\t\tc",
    expected: "if a:\n        c\n",
  },
  {
    name: "dedents by one level when two tabs become four spaces",
    file: "if a:\n    if b:\n        c\n",
    oldText: "\t\tc ",
    newText: "    d",
    expected: "if a:\n    if b:\n    d\n",
  },
  {
    name: "clamps a dedent from tabs at no indentation",
    file: "if a:\n    b\n",
    oldText: "\t\tb",
    newText: " c",
    expected: "if a:\nc\n",
  },
  {
    name: "adds alignment spaces after a tab one for one",
    file: "if a:\n    b\n",
    oldText: "\tb",
    newText: "\t  c",
    expected: "if a:\n      c\n",
  },
  {
    name: "applies a space-only difference one for one beside a line with a tab",
    file: "if a:\n    b\n    c\n",
    oldText: "\tb\n  c",
    newText: "\tb\n    d",
    expected: "if a:\n    b\n      d\n",
  },
];

const tabFile: Case[] = [
  {
    name: "counts spaces in levels when oldText's line has a tab",
    file: "if a:\n\tif b:\n\t\tc\n\t\td\n",
    oldText: "    c\n\td",
    newText: "    c\n        e",
    expected: "if a:\n\tif b:\n\t\tc\n\t\t\te\n",
  },
  {
    name: "leaves the indentation alone when one level of spaces becomes a tab",
    file: "if a:\n\tif b:\n\t\tc\n",
    oldText: "    c",
    newText: "\td",
    expected: "if a:\n\tif b:\n\t\td\n",
  },
  {
    name: "dedents by one level when two tabs become one level of spaces",
    file: "if a:\n\tif b:\n\t\t\tc\n",
    oldText: "\t\tc ",
    newText: "    d",
    expected: "if a:\n\tif b:\n\t\td\n",
  },
  {
    name: "dedents by one level when spaces after a tab are dropped",
    file: "if a:\n\tif b:\n\t\tc\n",
    oldText: "\t    c",
    newText: "\td",
    expected: "if a:\n\tif b:\n\td\n",
  },
  {
    name: "keeps alignment spaces added after a tab",
    file: "if a:\n\t\tb\n",
    oldText: "\tb ",
    newText: "\t  c",
    expected: "if a:\n\t\t  c\n",
  },
  {
    name: "removes alignment spaces the file line also has",
    file: "if a:\n\t\t  b\n",
    oldText: "\t  b ",
    newText: "\tc",
    expected: "if a:\n\t\tc\n",
  },
];

const unindentedFile: Case[] = [
  {
    name: "takes one tab when one level of spaces becomes two tabs",
    file: "a\nb\n",
    oldText: "a\n    b",
    newText: "a\n\t\tc",
    expected: "a\n\tc\n",
  },
  {
    name: "takes one level of spaces when a tab becomes two levels of spaces",
    file: "a\nb\nc\n",
    oldText: "    a\n\tb",
    newText: "    a\n        d",
    expected: "a\n    d\nc\n",
  },
];

describe("edit_file with tabs and spaces mixed in the edit", () => {
  let dir: string;
  let conn: Connected;
  let target: string;

  beforeEach(async () => {
    quietStderr();
    dir = await makeTempDir("mcp-fs-edit-mixed-indent-");
    conn = await connect([dir]);
    target = path.join(dir, "code.py");
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await conn.close();
    await fs.rm(dir, { recursive: true, force: true });
  });

  describe.each([
    ["a space-indented file", spaceFile],
    ["a tab-indented file", tabFile],
    ["a file with no indentation", unindentedFile],
  ])("in %s", (_kind, cases) => {
    it.each(cases)("$name", async ({ file, oldText, newText, expected }) => {
      await fs.writeFile(target, file);
      const result = await call(conn.client, "edit_file", {
        path: target,
        edits: [{ oldText, newText }],
      });
      expect(result.isError).toBeFalsy();
      expect(await fs.readFile(target, "utf-8")).toBe(expected);
    });
  });
});
