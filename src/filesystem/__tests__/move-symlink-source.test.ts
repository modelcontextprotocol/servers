// move_file and a source that is itself a symbolic link (#5976). The server
// used to resolve the link, rename its target, a path the caller never named,
// and report that the link had moved, leaving it broken. It refuses the move
// instead, as the delete tools do (#5723): a relative link moved to another
// directory would point somewhere else. These tests pin, through an MCP client
// in both protocol eras, that nothing moves and nothing about the target is
// disclosed, and that what is not such a source (a path below a linked
// directory, the destination) behaves as before.
//
// Directory links are made as junctions, which Windows allows without a
// privilege; file links need one there, so those cases skip on Windows.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { Client, InMemoryTransport } from "@modelcontextprotocol/client";
import { serveStdio } from "@modelcontextprotocol/server/stdio";
import { createServer } from "../server.js";
import { call, makeTempDir, quietStderr, textOf } from "./helpers.js";

const ERAS = [
  ["2026-07-28", { pin: "2026-07-28" }],
  ["2025-11-25", "legacy"],
] as const;
type Mode = (typeof ERAS)[number][1];

const onWindows = process.platform === "win32";

let dir: string;
let outside: string;
let stderr: ReturnType<typeof quietStderr>;
let closers: Array<() => Promise<void>>;

beforeEach(async () => {
  stderr = quietStderr();
  dir = await makeTempDir("mcp-fs-move-link-");
  outside = await makeTempDir("mcp-fs-move-link-outside-");
  closers = [];
});

afterEach(async () => {
  for (const close of closers.reverse()) await close();
  stderr.mockRestore();
  await fs.rm(dir, { recursive: true, force: true });
  await fs.rm(outside, { recursive: true, force: true });
});

/** A client in `mode` of a server for `directories`, served as main() does. */
async function connectIn(
  mode: Mode,
  directories: string[] = [dir],
): Promise<Client> {
  const client = new Client(
    { name: "fs-move-link-test", version: "0.0.0" },
    { versionNegotiation: { mode } },
  );
  const [clientTransport, serverTransport] =
    InMemoryTransport.createLinkedPair();
  const handle = serveStdio(({ era }) => createServer(directories, { era }), {
    transport: serverTransport,
  });
  await client.connect(clientTransport);
  closers.push(
    () => handle.close(),
    () => client.close(),
  );
  return client;
}

/**
 * Move `link`, expect the refusal, and expect the link to be as it was, with
 * nothing at the destination.
 */
async function expectRefused(client: Client, link: string): Promise<void> {
  const target = await fs.readlink(link);
  const destination = path.join(dir, "moved");
  const result = await call(client, "move_file", { source: link, destination });
  expect(result.isError).toBe(true);
  // The whole message, so it cannot say where the link leads.
  expect(textOf(result)).toBe(
    `Cannot move: ${link} is a symbolic link. Neither the link nor its target was moved`,
  );
  expect(await fs.readlink(link)).toBe(target);
  await expect(fs.lstat(destination)).rejects.toThrow(/ENOENT/);
}

describe.each(ERAS)("move_file from a symlink, %s", (_version, mode) => {
  it.skipIf(onWindows)("refuses a link to a file", async () => {
    const target = path.join(dir, "target.txt");
    await fs.writeFile(target, "TARGET");
    await fs.symlink(target, path.join(dir, "absolute"));
    await fs.symlink("target.txt", path.join(dir, "relative"));
    await fs.symlink("relative", path.join(dir, "chained"));
    const client = await connectIn(mode);
    for (const link of ["absolute", "relative", "chained"]) {
      await expectRefused(client, path.join(dir, link));
    }
    expect(await fs.readFile(target, "utf-8")).toBe("TARGET");
  });

  it("refuses a link to a directory", async () => {
    const real = path.join(dir, "real");
    await fs.mkdir(real);
    await fs.writeFile(path.join(real, "a.txt"), "a");
    const link = path.join(dir, "link");
    await fs.symlink(real, link, "junction");
    await expectRefused(await connectIn(mode), link);
    expect(await fs.readFile(path.join(real, "a.txt"), "utf-8")).toBe("a");
  });

  it("refuses a dangling link", async () => {
    const link = path.join(dir, "dangling");
    await fs.symlink(path.join(dir, "gone"), link, "junction");
    await expectRefused(await connectIn(mode), link);
  });

  it("refuses a link that leaves the allowed directories, whether or not its target exists", async () => {
    const existing = path.join(dir, "out");
    const missing = path.join(dir, "out-missing");
    await fs.symlink(outside, existing, "junction");
    await fs.symlink(path.join(outside, "gone"), missing, "junction");
    const client = await connectIn(mode);
    await expectRefused(client, existing);
    await expectRefused(client, missing);
    expect((await fs.lstat(outside)).isDirectory()).toBe(true);
  });

  it("refuses an allowed directory given as a link", async () => {
    const real = path.join(outside, "real");
    await fs.mkdir(real);
    const link = path.join(outside, "link");
    await fs.symlink(real, link, "junction");
    // As main() passes them: the directory as given and as resolved.
    const client = await connectIn(mode, [link, real, dir]);
    await expectRefused(client, link);
    expect((await fs.lstat(real)).isDirectory()).toBe(true);

    // Retargeted outside, then left dangling, while the server runs.
    const elsewhere = path.join(outside, "elsewhere");
    await fs.mkdir(elsewhere);
    for (const target of [elsewhere, path.join(outside, "gone")]) {
      await fs.rm(link);
      await fs.symlink(target, link, "junction");
      await expectRefused(client, link);
    }
  });

  it("moves a source reached through a linked parent directory", async () => {
    const real = path.join(dir, "real");
    await fs.mkdir(real);
    await fs.writeFile(path.join(real, "a.txt"), "a");
    await fs.symlink(real, path.join(dir, "link"), "junction");
    const client = await connectIn(mode);
    const result = await call(client, "move_file", {
      source: path.join(dir, "link", "a.txt"),
      destination: path.join(dir, "b.txt"),
    });
    expect(result.isError).toBeFalsy();
    expect(await fs.readFile(path.join(dir, "b.txt"), "utf-8")).toBe("a");
    expect(await fs.readdir(real)).toEqual([]);
  });

  it("still resolves a destination that is a link", async () => {
    const source = path.join(dir, "a.txt");
    await fs.writeFile(source, "a");
    const real = path.join(dir, "real");
    await fs.mkdir(real);
    await fs.symlink(real, path.join(dir, "link"), "junction");
    const client = await connectIn(mode);
    const result = await call(client, "move_file", {
      source,
      destination: path.join(dir, "link"),
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toBe(`Destination already exists: ${real}`);
    expect(await fs.readFile(source, "utf-8")).toBe("a");
  });
});
