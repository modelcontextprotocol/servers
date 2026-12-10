// A read-only directory renamed into the place of a directory the server has
// already validated, between validation and the write (#5867, the follow-up
// to GHSA-xchx-7969-4mm4). Validation passes, because the path it checked was
// writable; anchoring passes too, because the process does enter a directory
// at the validated path. Each write therefore also compares the directory it
// entered, and the directories above it, with the read-only directories'
// identities. These tests make the swap happen at the moment a write enters
// its directory (process.chdir is where pinned-directory.ts anchors) and
// show every write tool refusing, with nothing written into the read-only
// directory.

import fs from "fs/promises";
import fsSync from "fs";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Client, InMemoryTransport } from "@modelcontextprotocol/client";
import {
  resolveReadOnlyDirectories,
  type ReadOnlyDirectories,
} from "../read-only-directories.js";
import { createServer } from "../server.js";
import { call, makeTempDir, quietStderr, textOf } from "./helpers.js";

let root: string;
let allowed: string;
// The read-only directory, and the writable directory whose place it takes.
let readOnlyDir: string;
let work: string;
let readOnly: ReadOnlyDirectories;
let client: Client;
let closeClient: () => Promise<void>;

beforeEach(async () => {
  quietStderr();
  root = await makeTempDir("mcp-fs-ro-renamed-in-");
  allowed = path.join(root, "allowed");
  readOnlyDir = path.join(allowed, "reference");
  work = path.join(allowed, "work");
  for (const dir of [readOnlyDir, work]) {
    await fs.mkdir(path.join(dir, "sub"), { recursive: true });
    await fs.writeFile(path.join(dir, "notes.txt"), "old\n");
    await fs.writeFile(path.join(dir, "sub", "notes.txt"), "old\n");
  }
  await fs.writeFile(path.join(allowed, "source.txt"), "source\n");
  readOnly = await resolveReadOnlyDirectories([readOnlyDir]);
  const server = createServer([allowed], { readOnlyDirectories: readOnly });
  client = new Client({ name: "fs-ro-renamed-in", version: "0.0.0" });
  const [clientTransport, serverTransport] =
    InMemoryTransport.createLinkedPair();
  await Promise.all([
    server.connect(serverTransport),
    client.connect(clientTransport),
  ]);
  closeClient = async () => {
    await client.close();
    await server.close();
  };
});

afterEach(async () => {
  vi.restoreAllMocks();
  await closeClient();
  await readOnly.close();
  await fs.rm(root, { recursive: true, force: true });
});

/**
 * The first time the server enters `trigger`, first move `work` aside and
 * rename the read-only directory into its place, as another local user with
 * write access to their parent could between validation and the write.
 */
function swapInReadOnlyWhenEntering(trigger: string): void {
  const realChdir = process.chdir.bind(process);
  let swapped = false;
  vi.spyOn(process, "chdir").mockImplementation((directory) => {
    if (!swapped && directory === trigger) {
      swapped = true;
      fsSync.renameSync(work, `${work}.away`);
      fsSync.renameSync(readOnlyDir, work);
    }
    realChdir(directory);
  });
}

/** The read-only directory's entries, wherever it is now, and their content. */
async function readOnlyContents(): Promise<Record<string, string>> {
  const contents: Record<string, string> = {};
  for (const entry of await fs.readdir(work, { recursive: true })) {
    const full = path.join(work, entry);
    contents[entry] = (await fs.stat(full)).isDirectory()
      ? "<dir>"
      : await fs.readFile(full, "utf-8");
  }
  return contents;
}

const untouched = {
  sub: "<dir>",
  "notes.txt": "old\n",
  [path.join("sub", "notes.txt")]: "old\n",
};

async function expectRefused(
  tool: string,
  args: Record<string, unknown>,
  target: string,
): Promise<void> {
  const result = await call(client, tool, args);
  expect(result.isError).toBe(true);
  expect(textOf(result)).toContain(
    `Access denied - read-only directory: ${target} is in ${readOnlyDir}`,
  );
  // The swap happened, and nothing was written into the read-only directory.
  expect(fsSync.existsSync(readOnlyDir)).toBe(false);
  expect(await readOnlyContents()).toEqual(untouched);
}

describe("a read-only directory renamed into a validated path", () => {
  it("refuses write_file creating a file", async () => {
    const target = path.join(work, "new.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused("write_file", { path: target, content: "x" }, target);
  });

  it("refuses write_file overwriting a file", async () => {
    const target = path.join(work, "notes.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused("write_file", { path: target, content: "x" }, target);
  });

  it("refuses a write below the directory renamed in", async () => {
    const target = path.join(work, "sub", "notes.txt");
    swapInReadOnlyWhenEntering(path.join(work, "sub"));
    await expectRefused("write_file", { path: target, content: "x" }, target);
  });

  it("refuses append_file", async () => {
    const target = path.join(work, "notes.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused("append_file", { path: target, content: "x" }, target);
  });

  it("refuses append_file creating a file", async () => {
    const target = path.join(work, "new.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused("append_file", { path: target, content: "x" }, target);
  });

  it("refuses edit_file", async () => {
    const target = path.join(work, "notes.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused(
      "edit_file",
      { path: target, edits: [{ oldText: "old", newText: "new" }] },
      target,
    );
  });

  it("refuses create_directory", async () => {
    const target = path.join(work, "made", "deeper");
    swapInReadOnlyWhenEntering(work);
    await expectRefused("create_directory", { path: target }, target);
  });

  it("refuses create_directory stepping into the directory renamed in", async () => {
    // The anchor is the allowed directory; the swap happens at the step down.
    const target = path.join(work, "made");
    await fs.rm(work, { recursive: true });
    const realMkdir = fsSync.mkdirSync;
    let swapped = false;
    vi.spyOn(fsSync, "mkdirSync").mockImplementation(((
      p: fsSync.PathLike,
      options?: fsSync.MakeDirectoryOptions,
    ) => {
      const made = realMkdir(p, options);
      if (!swapped && p === "work") {
        swapped = true;
        fsSync.rmdirSync(work);
        fsSync.renameSync(readOnlyDir, work);
      }
      return made;
    }) as typeof fsSync.mkdirSync);
    const result = await call(client, "create_directory", { path: target });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(
      `Access denied - read-only directory: ${target} is in ${readOnlyDir}`,
    );
    expect(await readOnlyContents()).toEqual(untouched);
  });

  it("refuses move_file into it", async () => {
    const target = path.join(work, "moved.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused(
      "move_file",
      { source: path.join(allowed, "source.txt"), destination: target },
      target,
    );
    expect(await fs.readFile(path.join(allowed, "source.txt"), "utf-8")).toBe(
      "source\n",
    );
  });

  it("refuses move_file out of it", async () => {
    const source = path.join(work, "notes.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused(
      "move_file",
      { source, destination: path.join(allowed, "taken.txt") },
      source,
    );
    expect(fsSync.existsSync(path.join(allowed, "taken.txt"))).toBe(false);
  });

  it("refuses copy_file into it", async () => {
    const target = path.join(work, "copied.txt");
    swapInReadOnlyWhenEntering(work);
    await expectRefused(
      "copy_file",
      { source: path.join(allowed, "source.txt"), destination: target },
      target,
    );
  });

  it("still writes into the validated directory when nothing is swapped", async () => {
    const target = path.join(work, "sub", "new.txt");
    const result = await call(client, "write_file", {
      path: target,
      content: "x",
    });
    expect(result.isError).toBeFalsy();
    expect(await fs.readFile(target, "utf-8")).toBe("x");
  });
});
