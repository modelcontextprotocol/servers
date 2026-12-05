// Request paths and Roots that are not valid UTF-8 text are refused. Node
// decodes the names realpath returns as UTF-8 and replaces each byte sequence
// that is not valid UTF-8 with U+FFFD, so a symlink to an entry whose name is
// not valid UTF-8 resolves to a path that spells a different entry, one that
// someone else may have created. validatePath therefore refuses a requested
// path or a resolved real path holding U+FFFD (or an unpaired surrogate), and
// a client's Root whose path does so is skipped. These tests drive a real
// Client: a requested name holding U+FFFD, a symlink resolving to one, a Root
// resolving to one, a normal path still served, and, on Linux, where a name
// may hold any bytes, the real lossy decoding of a non-UTF-8 name.

import fs from "fs/promises";
import path from "path";
import { pathToFileURL } from "url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { validatePath } from "../lib.js";
import { getValidRootDirectories } from "../roots-utils.js";
import {
  allowedDirectoriesOf,
  call,
  connect,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

const REPLACEMENT = String.fromCharCode(0xfffd);
const REFUSAL =
  /^Access denied - path .* cannot be used: it is not valid UTF-8 text/;

let root: string;
let outside: string;
let stderr: ReturnType<typeof quietStderr>;
const open: Connected[] = [];

async function connected(
  ...args: Parameters<typeof connect>
): Promise<Connected> {
  const conn = await connect(...args);
  open.push(conn);
  return conn;
}

beforeEach(async () => {
  stderr = quietStderr();
  root = await makeTempDir("mcp-fs-utf8-root-");
  outside = await makeTempDir("mcp-fs-utf8-out-");
  await fs.writeFile(path.join(root, "plain.txt"), "plain");
  await fs.writeFile(path.join(outside, "f.txt"), "outside");
});

afterEach(async () => {
  for (const conn of open.splice(0)) await conn.close();
  vi.restoreAllMocks();
  await fs.rm(root, { recursive: true, force: true });
  await fs.rm(outside, { recursive: true, force: true });
});

describe("a request path that is not valid UTF-8 text", () => {
  it("serves a normal path as before", async () => {
    const { client } = await connected([root]);
    const result = await call(client, "read_text_file", {
      path: path.join(root, "plain.txt"),
    });
    expect(result.isError).toBeFalsy();
    expect(textOf(result)).toBe("plain");
  });

  it("refuses a requested name holding U+FFFD, for reading and writing", async () => {
    const lossy = path.join(root, `a${REPLACEMENT}`);
    await fs.mkdir(lossy);
    await fs.writeFile(path.join(lossy, "f.txt"), "lookalike");
    const { client } = await connected([root]);
    const read = await call(client, "read_text_file", {
      path: path.join(lossy, "f.txt"),
    });
    expect(read.isError).toBe(true);
    expect(textOf(read)).toMatch(REFUSAL);
    const write = await call(client, "write_file", {
      path: path.join(root, `new${REPLACEMENT}.txt`),
      content: "x",
    });
    expect(write.isError).toBe(true);
    expect(textOf(write)).toMatch(REFUSAL);
    await expect(
      fs.access(path.join(root, `new${REPLACEMENT}.txt`)),
    ).rejects.toThrow();
  });

  it("refuses a symlink whose real path holds U+FFFD", async () => {
    // The real path is what realpath returns for a non-UTF-8 target name.
    await fs.mkdir(path.join(root, `a${REPLACEMENT}`));
    await fs.writeFile(path.join(root, `a${REPLACEMENT}`, "f.txt"), "x");
    await fs.symlink(
      path.join(root, `a${REPLACEMENT}`),
      path.join(root, "good"),
    );
    const { client } = await connected([root]);
    const result = await call(client, "read_text_file", {
      path: path.join(root, "good", "f.txt"),
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toMatch(REFUSAL);
  });

  it("refuses an unpaired surrogate in validatePath", async () => {
    await expect(
      validatePath(path.join(root, "a\uD800"), [root], "read"),
    ).rejects.toThrow(REFUSAL);
  });

  // Only Linux lets a name hold bytes that are not valid UTF-8 (APFS and
  // NTFS refuse them), so only there does realpath really decode one lossily.
  it.runIf(process.platform === "linux")(
    "refuses a symlink to a directory whose name is not valid UTF-8 (Linux)",
    async () => {
      const rawName = Buffer.concat([
        Buffer.from(path.join(root, "a")),
        Buffer.from([0xff]),
      ]);
      await fs.mkdir(rawName);
      await fs.writeFile(
        Buffer.concat([rawName, Buffer.from("/f.txt")]),
        "operator",
      );
      // The lossy spelling of that name, made by someone else, leading out.
      await fs.symlink(outside, path.join(root, `a${REPLACEMENT}`));
      await fs.symlink(rawName, Buffer.from(path.join(root, "good")));
      const { client } = await connected([root]);
      const result = await call(client, "read_text_file", {
        path: path.join(root, "good", "f.txt"),
      });
      expect(result.isError).toBe(true);
      // The resolution check can refuse first, as outside the allowed
      // directories; either refusal will do, so long as it names only the
      // requested path and never where the lossy spelling leads.
      const text = textOf(result);
      expect(text).toMatch(
        new RegExp(
          `${REFUSAL.source}|^Access denied - path outside allowed directories: `,
        ),
      );
      expect(text).not.toContain(outside);
      expect(text).not.toContain(REPLACEMENT);
    },
  );
});

describe("a Root whose path is not valid UTF-8 text", () => {
  it("is skipped, while a valid Root is kept", async () => {
    const lossy = path.join(root, `a${REPLACEMENT}`);
    await fs.mkdir(lossy);
    const link = path.join(root, "good");
    await fs.symlink(lossy, link);
    const { client } = await connected([], {
      capabilities: { roots: { listChanged: true } },
      listRoots: () => [
        { uri: pathToFileURL(link).href },
        { uri: pathToFileURL(outside).href },
      ],
    });
    await vi.waitFor(async () =>
      expect(await allowedDirectoriesOf(client)).toEqual([outside]),
    );
    expect(stderr).toHaveBeenCalledWith(
      `Skipping root whose path is not valid UTF-8 text: ${pathToFileURL(link).href}`,
    );
  });

  it("is skipped when its own path holds U+FFFD", async () => {
    const lossy = path.join(root, `a${REPLACEMENT}`);
    await fs.mkdir(lossy);
    expect(await getValidRootDirectories([{ uri: lossy }])).toEqual([]);
  });
});
