// What the search_files description tells a model, checked against what the
// tool does (#896, #3419). Models read "search for files matching a pattern"
// as a content search (grep) and got "No matches found" for text that was in
// the files, so the description now says the tool matches names, never
// contents. These tests pin that wording and each matching rule it states, so
// the description cannot drift from the behavior again.
//
// They also pin what an empty result says (#5553): a bare "No matches found"
// gave a model nothing to correct a pattern with, so it repeated
// '*.ext' patterns that cannot reach a subdirectory. The empty result now
// names the pattern and the directory, restates how the pattern is read, and
// suggests the '**/' form when the pattern has no '**'.
//
// A pattern starting with "#" or "!" is a name like any other (#6013). minimatch
// read the first as a comment, which found nothing, and the second as a
// negation, which found every entry not called what followed it.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Client } from "@modelcontextprotocol/client";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

let dir: string;
let conn: Connected;
let client: Client;

beforeEach(async () => {
  quietStderr();
  dir = await makeTempDir("mcp-fs-search-desc-");
  await fs.mkdir(path.join(dir, "src", "config"), { recursive: true });
  await fs.writeFile(path.join(dir, "notes.md"), "needle");
  await fs.writeFile(path.join(dir, "src", "app.md"), "");
  await fs.writeFile(path.join(dir, "config"), "");
  await fs.writeFile(path.join(dir, "README.MD"), "");
  conn = await connect([dir]);
  client = conn.client;
});

afterEach(async () => {
  vi.restoreAllMocks();
  await conn.close();
  await fs.rm(dir, { recursive: true, force: true });
});

async function search(pattern: string): Promise<string[]> {
  const text = textOf(
    await call(client, "search_files", { path: dir, pattern }),
  );
  return text.split("\n").sort();
}

describe("search_files description (#896, #3419)", () => {
  it("says it matches names, not file contents", async () => {
    const { tools } = await client.listTools();
    const description = tools.find(
      (t) => t.name === "search_files",
    )?.description;
    expect(description).toMatch(
      /^Find files and directories by NAME, not by content/,
    );
    expect(description).toContain("never reads or searches inside files");
    expect(description).toContain("relative to 'path'");
    expect(description).not.toContain("working directory");
  });

  it("does not match a file's contents", async () => {
    expect(await search("**/needle")).toEqual([
      `No matches found for pattern '**/needle' under ${dir}. ` +
        "The pattern is a glob matched case-sensitively against each entry's path " +
        "relative to that directory: it matches names, never file contents.",
    ]);
  });

  it("suggests the '**/' form when an empty search's pattern has no '**'", async () => {
    const result = await call(client, "search_files", {
      path: dir,
      pattern: "app*.md",
    });
    expect(result.isError).toBeFalsy();
    const text = textOf(result);
    expect(text).toBe(
      `No matches found for pattern 'app*.md' under ${dir}. ` +
        "The pattern is a glob matched case-sensitively against each entry's path " +
        "relative to that directory: it matches names, never file contents. " +
        "It has no '**', so it only matches at one depth ('*.ext' only directly " +
        "under the directory); try '**/app*.md' to match at any depth.",
    );
    expect(result.structuredContent).toEqual({ content: text });
    // The suggested pattern is one that works.
    expect(await search("**/app*.md")).toEqual([
      path.join(dir, "src", "app.md"),
    ]);
  });

  it("matches '*.ext' only directly under path", async () => {
    expect(await search("*.md")).toEqual([path.join(dir, "notes.md")]);
  });

  it("matches '**/name' at any depth, the top level included", async () => {
    expect(await search("**/config")).toEqual([
      path.join(dir, "config"),
      path.join(dir, "src", "config"),
    ]);
  });

  it("reads a leading '#' or '!' as part of the name (#6013)", async () => {
    const names = ["#notes.md", "!important.txt", "!!twice.txt"];
    for (const name of names) {
      await fs.writeFile(path.join(dir, name), "");
      await fs.writeFile(path.join(dir, "src", name), "");
    }
    const at = (...relative: string[]) =>
      relative.map((p) => path.join(dir, p)).sort();
    for (const name of names) {
      expect(await search(name)).toEqual(at(name));
      expect(await search(`**/${name}`)).toEqual(
        at(name, path.join("src", name)),
      );
    }
    expect(await search("#*")).toEqual(at("#notes.md"));
    expect(await search("!*")).toEqual(at("!important.txt", "!!twice.txt"));
    // One that matches nothing finds nothing, not everything.
    expect((await search("!absent.txt"))[0]).toMatch(/^No matches found/);
  });

  it("reads a leading '!(' as an extglob (#6013)", async () => {
    await fs.writeFile(path.join(dir, "todo.md"), "");
    expect(await search("!(notes).md")).toEqual([path.join(dir, "todo.md")]);
  });

  it("matches case-sensitively", async () => {
    expect(await search("*.MD")).toEqual([path.join(dir, "README.MD")]);
  });
});
