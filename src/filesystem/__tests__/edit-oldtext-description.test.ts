// edit_file's edits[].oldText parameter description, as a client reads it from
// tools/list (#5688). It once said "must match exactly" while the tool's own
// description, and the matching it does, allow line endings to differ and fall
// back to whole lines compared without leading and trailing whitespace. A
// model reads both, so this pins the parameter description to the same rule
// and proves the fallback it describes actually applies.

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

type SchemaNode = {
  description?: string;
  properties?: Record<string, SchemaNode>;
  items?: SchemaNode;
};

let dir: string;
let conn: Connected;

beforeEach(async () => {
  // The server logs its roots decision to stderr on every connect.
  quietStderr();
  dir = await makeTempDir("mcp-fs-oldtext-");
  conn = await connect([dir]);
});

afterEach(async () => {
  vi.restoreAllMocks();
  await conn.close();
  await fs.rm(dir, { recursive: true, force: true });
});

async function oldTextDescription(): Promise<string> {
  const { tools } = await conn.client.listTools();
  const editFile = tools.find((tool) => tool.name === "edit_file");
  const schema = editFile?.inputSchema as SchemaNode | undefined;
  const oldText = schema?.properties?.edits?.items?.properties?.oldText;
  expect(typeof oldText?.description).toBe("string");
  return oldText?.description ?? "";
}

describe("edit_file edits[].oldText description (#5688)", () => {
  it("no longer claims oldText must match exactly", async () => {
    expect(await oldTextDescription()).not.toMatch(/must match exactly/i);
  });

  it("states the line-ending and whole-line whitespace rule", async () => {
    const description = await oldTextDescription();
    expect(description).toContain("line endings (LF or CRLF) never matter");
    expect(description).toContain(
      "a run of whole lines matches if each line is equal once leading and " +
        "trailing whitespace is ignored",
    );
    expect(description).toContain("newText then takes the file's indentation");
  });

  it("matches the behavior it describes: unindented lines edit indented ones", async () => {
    // "x = 1\ny = 2" is not a substring of the file, so only the whole-line
    // fallback can match it, and the replacement takes the file's indentation.
    const file = path.join(dir, "sample.py");
    await fs.writeFile(file, "def f():\n    x = 1\n    y = 2\n");
    const result = await call(conn.client, "edit_file", {
      path: file,
      edits: [{ oldText: "x = 1\ny = 2", newText: "x = 3\ny = 4" }],
    });
    expect(result.isError).toBeFalsy();
    expect(await fs.readFile(file, "utf8")).toBe(
      "def f():\n    x = 3\n    y = 4\n",
    );
  });
});
