// Protocol-level tests of how list_directory and list_directory_with_sizes
// label a symlink (#5743): [DIR] when it leads to a directory inside the
// allowed directories, which the tools then list when asked to, and [FILE]
// otherwise. A link leaving the allowed directories must read the same
// whatever its target is (a directory, a file, nothing), so the label never
// describes anything outside them. Last, plain entries must stay labelled from
// the listing alone, without a filesystem call each (#5825).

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

let dir: string;
let outside: string;
let conn: Connected;

beforeEach(async () => {
  quietStderr();
  dir = await makeTempDir("mcp-fs-list-links-");
  outside = await makeTempDir("mcp-fs-list-links-outside-");
  conn = await connect([dir]);
});

afterEach(async () => {
  vi.restoreAllMocks();
  await conn.close();
  await fs.rm(dir, { recursive: true, force: true });
  await fs.rm(outside, { recursive: true, force: true });
});

/** Link to a directory: a junction on Windows, which needs no privilege. */
const linkDirectory = (target: string, name: string) =>
  fs.symlink(target, path.join(dir, name), "junction");

async function list(tool: string): Promise<string> {
  const result = await call(conn.client, tool, { path: dir });
  expect(result.isError).toBeFalsy();
  return textOf(result);
}

/** The listing's entries, as name → label. */
async function labels(tool: string): Promise<Record<string, string>> {
  return Object.fromEntries(
    [...(await list(tool)).matchAll(/^\[(DIR|FILE)\] (\S+)/gm)].map(
      ([, label, name]) => [name, label],
    ),
  );
}

describe.each(["list_directory", "list_directory_with_sizes"])(
  "%s labels a symlink",
  (tool) => {
    it("[DIR] when it leads to a directory inside, directly or through another link", async () => {
      await fs.mkdir(path.join(dir, "real"));
      await fs.writeFile(path.join(dir, "real", "inner.txt"), "hello");
      await linkDirectory(path.join(dir, "real"), "link");
      await linkDirectory(path.join(dir, "link"), "chained");
      expect(await labels(tool)).toEqual({
        real: "DIR",
        link: "DIR",
        chained: "DIR",
      });
      // The label is true of what the tool accepts: the link can be listed.
      const followed = await call(conn.client, tool, {
        path: path.join(dir, "link"),
      });
      expect(textOf(followed)).toContain("[FILE] inner.txt");
    });

    it("[FILE] when it leads to a file inside", async () => {
      await fs.writeFile(path.join(dir, "real.txt"), "hello");
      await fs.symlink(path.join(dir, "real.txt"), path.join(dir, "link"));
      expect(await labels(tool)).toEqual({ "real.txt": "FILE", link: "FILE" });
    });

    it("the same, [FILE], when it leaves the allowed directories or dangles, whatever its target is", async () => {
      await fs.mkdir(path.join(outside, "d"));
      await fs.writeFile(path.join(outside, "f"), "x".repeat(1536));
      const targets = {
        toOutDir: path.join(outside, "d"),
        toOutFile: path.join(outside, "f"),
        toOutGone: path.join(outside, "gone"),
        toInsGone: path.join(dir, "gone"),
      };
      const lines: string[] = [];
      for (const [name, target] of Object.entries(targets)) {
        await linkDirectory(target, name);
        const text = await list(tool);
        expect(text).toContain(`[FILE] ${name}`);
        lines.push(text.replace(name, "link"));
        await fs.unlink(path.join(dir, name));
      }
      const unpadded = lines.map((line) => line.replace(/ +/g, " "));
      expect(new Set(unpadded).size).toBe(1);
    });

    it("[FILE] when the way to its directory leaves the allowed directories", async () => {
      await fs.mkdir(path.join(outside, "d"));
      await linkDirectory(outside, "out");
      await linkDirectory(path.join(dir, "out", "d"), "through");
      expect(await labels(tool)).toEqual({ out: "FILE", through: "FILE" });
    });
  },
);

describe("list_directory_with_sizes", () => {
  it("counts a symlink to a directory inside as a directory, with no size", async () => {
    await fs.mkdir(path.join(dir, "real"));
    await linkDirectory(path.join(dir, "real"), "link");
    expect(await list("list_directory_with_sizes")).toBe(
      [
        `[DIR] ${"link".padEnd(30)} `,
        `[DIR] ${"real".padEnd(30)} `,
        "",
        "Total: 0 files, 2 directories",
        "Combined size: 0 B",
      ].join("\n"),
    );
  });
});

describe("list_directory", () => {
  it("looks up only the links it lists, not the plain entries", async () => {
    await fs.mkdir(path.join(dir, "plain-dir"));
    await fs.writeFile(path.join(dir, "plain-file"), "");
    await linkDirectory(path.join(dir, "plain-dir", ".."), "link");
    const looked = [
      vi.spyOn(fs, "lstat"),
      vi.spyOn(fs, "stat"),
      vi.spyOn(fs, "realpath"),
      vi.spyOn(fsSync, "lstatSync"),
      vi.spyOn(fsSync, "statSync"),
    ];
    expect(await labels("list_directory")).toEqual({
      "plain-dir": "DIR",
      "plain-file": "FILE",
      link: "DIR",
    });
    const names = looked.flatMap((spy) =>
      spy.mock.calls.map(([target]) => path.basename(String(target))),
    );
    expect(names).toContain("link");
    expect(names).not.toContain("plain-dir");
    expect(names).not.toContain("plain-file");
  });
});
