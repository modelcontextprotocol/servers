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

  it("refuses the write when the way back to its directory leads elsewhere", async () => {
    // The walk up returns to the anchor by path; a directory swapped onto
    // that path while it was away must not be the one written into.
    const target = path.join(work, "new.txt");
    const realChdir = process.chdir.bind(process);
    let climbed = false;
    let swapped = false;
    vi.spyOn(process, "chdir").mockImplementation((directory) => {
      if (directory === "..") climbed = true;
      if (climbed && !swapped && directory === work) {
        swapped = true;
        fsSync.renameSync(work, `${work}.away`);
        fsSync.mkdirSync(work);
      }
      realChdir(directory);
    });
    const result = await call(client, "write_file", {
      path: target,
      content: "x",
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(
      `Access denied - a directory on the path changed during the operation: ${work}`,
    );
    expect(fsSync.existsSync(target)).toBe(false);
    expect(fsSync.existsSync(path.join(`${work}.away`, "new.txt"))).toBe(false);
  });

  // Deep enough that a "../../.." path to the top would pass the OS's path
  // limit (1024 on macOS, 4096 on Linux) while the directory's own path does
  // not, with one-character components (2 characters each, 3 for "../").
  const depth = { darwin: 400, linux: 1400 }[process.platform as string];
  it.runIf(depth !== undefined)(
    "writes in a directory too deep for a relative path to the top",
    async () => {
      const deep = path.join(work, ...new Array<string>(depth!).fill("d"));
      await fs.mkdir(deep, { recursive: true });
      const target = path.join(deep, "new.txt");
      const result = await call(client, "write_file", {
        path: target,
        content: "x",
      });
      expect(result.isError).toBeFalsy();
      expect(await fs.readFile(target, "utf-8")).toBe("x");
    },
  );
});

describe("a read-only directory renamed onto move_file's source", () => {
  it("does not put a refused move's source back into a read-only directory", async () => {
    const sourceDir = path.join(allowed, "src");
    const outDir = path.join(allowed, "out");
    await fs.mkdir(sourceDir);
    await fs.mkdir(outDir);
    const source = path.join(sourceDir, "file.txt");
    const destination = path.join(outDir, "file.txt");
    await fs.writeFile(source, "moving\n");
    // Once the source has landed in the destination's directory, the
    // destination name is taken and the read-only directory takes the
    // source directory's place, so the move fails and rolls back.
    const realLstat = fsSync.lstatSync;
    let swapped = false;
    vi.spyOn(fsSync, "lstatSync").mockImplementation(((
      p: fsSync.PathLike,
      options?: fsSync.StatSyncOptions,
    ) => {
      if (!swapped && p === "file.txt" && process.cwd() === outDir) {
        swapped = true;
        fsSync.writeFileSync(destination, "taken\n");
        fsSync.renameSync(sourceDir, `${sourceDir}.away`);
        fsSync.renameSync(readOnlyDir, sourceDir);
      }
      return realLstat(p, options);
    }) as typeof fsSync.lstatSync);
    const result = await call(client, "move_file", { source, destination });
    expect(swapped).toBe(true);
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(
      `Destination already exists: ${destination}. The entry being moved could not be put back at ${source}`,
    );
    // The read-only directory received nothing; the source is still staged
    // in the destination's directory, and what took the name is untouched.
    expect(fsSync.readdirSync(sourceDir).sort()).toEqual(["notes.txt", "sub"]);
    expect(fsSync.readFileSync(destination, "utf-8")).toBe("taken\n");
    const staged = fsSync
      .readdirSync(outDir)
      .filter((entry) => entry.startsWith(".mcp-"));
    expect(staged).toHaveLength(1);
    expect(fsSync.readFileSync(path.join(outDir, staged[0]), "utf-8")).toBe(
      "moving\n",
    );
  });

  it("refuses the cross-device fallback's source removal, and discards its copy", async () => {
    const source = path.join(work, "notes.txt");
    const destination = path.join(allowed, "moved.txt");
    // The rename crosses a device, so moveFile copies and then removes.
    const realRename = fsSync.renameSync;
    let crossed = false;
    vi.spyOn(fsSync, "renameSync").mockImplementation((from, to) => {
      if (from === "notes.txt") {
        crossed = true;
        throw Object.assign(new Error("EXDEV: cross-device link"), {
          code: "EXDEV",
        });
      }
      realRename(from, to);
    });
    // The read-only directory takes work's place once the rename has been
    // tried, as the fallback enters the source's directory to copy it.
    const realChdir = process.chdir.bind(process);
    let swapped = false;
    vi.spyOn(process, "chdir").mockImplementation((directory) => {
      if (crossed && !swapped && directory === work) {
        swapped = true;
        fsSync.renameSync(work, `${work}.away`);
        fsSync.renameSync(readOnlyDir, work);
      }
      realChdir(directory);
    });
    const result = await call(client, "move_file", { source, destination });
    expect(swapped).toBe(true);
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(
      `Access denied - read-only directory: ${source} is in ${readOnlyDir}`,
    );
    // The protected file stays, and the fallback's copy is gone.
    expect(await readOnlyContents()).toEqual(untouched);
    expect(fsSync.existsSync(destination)).toBe(false);
  });

  it("refuses to move the read-only directory itself", async () => {
    swapInReadOnlyWhenEntering(allowed);
    const result = await call(client, "move_file", {
      source: work,
      destination: path.join(allowed, "moved"),
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(
      `Access denied - read-only directory: ${work} is in ${readOnlyDir}`,
    );
    // Put back under the name it was found at, with nothing moved.
    expect(fsSync.existsSync(path.join(allowed, "moved"))).toBe(false);
    expect(await readOnlyContents()).toEqual(untouched);
  });

  it("refuses to move a directory that contains a read-only directory", async () => {
    // A second server whose read-only directory is one level down, in box.
    const box = path.join(allowed, "box");
    const nested = path.join(box, "reference");
    await fs.mkdir(nested, { recursive: true });
    const record = await resolveReadOnlyDirectories([nested]);
    const server = createServer([allowed], { readOnlyDirectories: record });
    const other = new Client({ name: "fs-ro-box", version: "0.0.0" });
    const [clientTransport, serverTransport] =
      InMemoryTransport.createLinkedPair();
    await Promise.all([
      server.connect(serverTransport),
      other.connect(clientTransport),
    ]);
    try {
      const realChdir = process.chdir.bind(process);
      let swapped = false;
      vi.spyOn(process, "chdir").mockImplementation((directory) => {
        if (!swapped && directory === allowed) {
          swapped = true;
          fsSync.renameSync(work, `${work}.away`);
          fsSync.renameSync(box, work);
        }
        realChdir(directory);
      });
      const result = await call(other, "move_file", {
        source: work,
        destination: path.join(allowed, "moved"),
      });
      expect(result.isError).toBe(true);
      expect(textOf(result)).toContain(
        `Access denied - read-only directory: ${work} contains ${nested}`,
      );
      expect(fsSync.existsSync(path.join(work, "reference"))).toBe(true);
    } finally {
      await other.close();
      await server.close();
      await record.close();
    }
  });

  it("leaves the source staged, never over what took its name", async () => {
    // Another (empty) directory takes the source's name once it is staged.
    const other = path.join(allowed, "other");
    await fs.mkdir(other);
    swapInReadOnlyWhenEntering(allowed);
    const realRename = fsSync.renameSync;
    let taken = false;
    vi.spyOn(fsSync, "renameSync").mockImplementation((from, to) => {
      realRename(from, to);
      if (!taken && from === "work" && String(to).startsWith(".mcp-")) {
        taken = true;
        realRename(other, work);
      }
    });
    const result = await call(client, "move_file", {
      source: work,
      destination: path.join(allowed, "moved"),
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toMatch(
      /is in .*; the source could not be put back and was left at \.mcp-[0-9a-f]+\.moving in /,
    );
    // What took the name is still there, untouched.
    expect(fsSync.readdirSync(work)).toEqual([]);
  });

  it("refuses to move onto an empty read-only directory put at the destination", async () => {
    const emptyReadOnly = path.join(allowed, "empty-reference");
    await fs.mkdir(emptyReadOnly);
    const record = await resolveReadOnlyDirectories([emptyReadOnly]);
    const server = createServer([allowed], { readOnlyDirectories: record });
    const other = new Client({ name: "fs-ro-dest", version: "0.0.0" });
    const [clientTransport, serverTransport] =
      InMemoryTransport.createLinkedPair();
    await Promise.all([
      server.connect(serverTransport),
      other.connect(clientTransport),
    ]);
    const destination = path.join(work, "landed");
    try {
      const realChdir = process.chdir.bind(process);
      let swapped = false;
      vi.spyOn(process, "chdir").mockImplementation((directory) => {
        if (!swapped && directory === work) {
          swapped = true;
          fsSync.renameSync(emptyReadOnly, destination);
        }
        realChdir(directory);
      });
      const result = await call(other, "move_file", {
        source: path.join(readOnlyDir, "sub"),
        destination,
      });
      expect(result.isError).toBe(true);
      expect(textOf(result)).toContain(
        `Destination already exists: ${destination}`,
      );
      // The read-only directory is still there, and the source is back.
      expect(fsSync.statSync(destination).isDirectory()).toBe(true);
      expect(fsSync.readdirSync(destination)).toEqual([]);
      expect(
        fsSync.readFileSync(
          path.join(readOnlyDir, "sub", "notes.txt"),
          "utf-8",
        ),
      ).toBe("old\n");
    } finally {
      await other.close();
      await server.close();
      await record.close();
    }
  });
});
