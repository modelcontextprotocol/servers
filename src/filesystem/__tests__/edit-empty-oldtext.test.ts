// edit_file with an empty oldText (#5977). The exact match finds "" at offset
// 0 of any content, so an empty oldText sent by mistake (meaning "append" or
// "replace everything") used to put newText in front of the file and report
// success. It is refused now unless there is nothing to choose between: the
// content is empty, where it matches all of it. What counts is the content the
// edit applies to, after the earlier edits of the same call, so the input
// schema cannot decide it. These tests drive edit_file over the protocol and
// read back what was written.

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

describe("edit_file with an empty oldText (#5977)", () => {
  let dir: string;
  let conn: Connected;
  let file: string;
  const original = "line one\n\nline three\n";

  beforeEach(async () => {
    quietStderr();
    dir = await makeTempDir("mcp-fs-edit-empty-oldtext-");
    conn = await connect([dir]);
    file = path.join(dir, "notes.txt");
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await conn.close();
    await fs.rm(dir, { recursive: true, force: true });
  });

  async function edit(
    edits: { oldText: string; newText: string }[],
    dryRun = false,
  ) {
    return call(conn.client, "edit_file", { path: file, edits, dryRun });
  }

  function refusal(edit: string): string {
    return (
      `Edit ${edit}: oldText is empty, so it does not say which text to ` +
      "replace. Copy the lines to change into oldText, or use write_file to " +
      "replace the whole file. No edits were applied."
    );
  }

  it("is refused on a file with text, which is left unchanged", async () => {
    await fs.writeFile(file, original);
    const result = await edit([{ oldText: "", newText: "inserted\n" }]);
    expect(result.isError).toBe(true);
    expect(textOf(result)).toBe(refusal("1 of 1"));
    expect(await fs.readFile(file, "utf-8")).toBe(original);
  });

  it("is refused the same way in a dry run", async () => {
    await fs.writeFile(file, original);
    const result = await edit([{ oldText: "", newText: "inserted\n" }], true);
    expect(result.isError).toBe(true);
    expect(textOf(result)).toBe(refusal("1 of 1"));
    expect(await fs.readFile(file, "utf-8")).toBe(original);
  });

  it("writes none of the call's edits when a later one is refused", async () => {
    await fs.writeFile(file, original);
    const result = await edit([
      { oldText: "line one", newText: "line 1" },
      { oldText: "", newText: "inserted\n" },
    ]);
    expect(result.isError).toBe(true);
    expect(textOf(result)).toBe(refusal("2 of 2"));
    expect(await fs.readFile(file, "utf-8")).toBe(original);
  });

  it("fills an empty file", async () => {
    await fs.writeFile(file, "");
    const result = await edit([{ oldText: "", newText: "first line\n" }]);
    expect(result.isError).toBeFalsy();
    expect(textOf(result)).toContain("+first line\n");
    expect(await fs.readFile(file, "utf-8")).toBe("first line\n");
  });

  it("fills a file that an earlier edit of the same call emptied", async () => {
    await fs.writeFile(file, original);
    const result = await edit([
      { oldText: original, newText: "" },
      { oldText: "", newText: "rewritten\n" },
    ]);
    expect(result.isError).toBeFalsy();
    expect(await fs.readFile(file, "utf-8")).toBe("rewritten\n");
  });

  it("is refused on a file holding only a byte order mark", async () => {
    // The mark is kept as part of the text an edit applies to, so the file is
    // not empty, and newText in front of it would leave the mark mid-file.
    await fs.writeFile(file, "\uFEFF");
    const result = await edit([{ oldText: "", newText: "first line\n" }]);
    expect(result.isError).toBe(true);
    expect(textOf(result)).toBe(refusal("1 of 1"));
    expect(await fs.readFile(file, "utf-8")).toBe("\uFEFF");
  });

  it("is described in the oldText parameter a client reads", async () => {
    const { tools } = await conn.client.listTools();
    const tool = tools.find(({ name }) => name === "edit_file");
    expect(JSON.stringify(tool?.inputSchema)).toContain(
      "An empty oldText is refused unless the file is empty.",
    );
  });
});
