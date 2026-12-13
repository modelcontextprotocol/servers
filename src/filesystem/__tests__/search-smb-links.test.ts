// search_files on a Linux SMB mount whose listing types symlinks as regular
// files (#5910). With the `mfsymlinks` mount option a link is stored as a file
// of a special form: readdir reports a regular file and only lstat reports a
// link. An entry the listing types as a plain file is validated from the
// listing alone (#5825), so such a link used to be named even when its target
// was outside the allowed directories or missing.
//
// No SMB mount is available to the suite, so one is simulated over a local
// directory with real symlinks: the anchored listing of `share` types them as
// files, and statfs reports the SMB2 file system type for it. `share` is a
// subdirectory of the searched one, as a mount below it would be.

import fs from "fs/promises";
import fsSync from "fs";
import type { Dirent, PathLike } from "fs";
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
import { FS_CALL_TIMEOUT_MS } from "../lib.js";

const SMB1 = 0xff534d42;
const SMB2 = 0xfe534d42;
const EXT4 = 0xef53;

const realPlatform = process.platform;
const realReaddirSync = fsSync.readdirSync.bind(fsSync) as (
  target: PathLike,
  ...rest: unknown[]
) => Dirent[];

let base: string;
let dir: string;
let share: string;
let conn: Connected;

function setPlatform(value: string): void {
  Object.defineProperty(process, "platform", { value });
}

/** Make the anchored listing type every link as a regular file. */
function listLinksAsFiles(): void {
  vi.spyOn(fsSync, "readdirSync").mockImplementation(((
    listed: PathLike,
    ...rest: unknown[]
  ) => {
    const entries = realReaddirSync(listed, ...rest);
    for (const entry of entries) {
      if (entry.isSymbolicLink()) {
        entry.isSymbolicLink = () => false;
        entry.isFile = () => true;
      }
    }
    return entries;
  }) as typeof fsSync.readdirSync);
}

/** Make statfs answer `type` for `share`, and ext4 for any other directory. */
function mountShareAs(type: number) {
  return vi.spyOn(fs, "statfs").mockImplementation((async (
    target: PathLike,
  ) => ({
    type: target.toString() === share ? type : EXT4,
  })) as typeof fs.statfs);
}

async function search(pattern: string) {
  return call(conn.client, "search_files", { path: dir, pattern });
}

async function found(pattern: string): Promise<string[]> {
  const result = await search(pattern);
  expect(result.isError).toBeFalsy();
  return textOf(result)
    .split("\n")
    .map((found) => path.relative(dir, found))
    .sort();
}

// Creating a symlink needs a privilege on Windows, and the simulated mount is
// a Linux one.
describe.skipIf(realPlatform === "win32")(
  "search_files on an SMB mount that lists links as regular files (#5910)",
  () => {
    beforeEach(async () => {
      quietStderr();
      base = await makeTempDir("mcp-fs-search-smb-");
      dir = path.join(base, "root");
      share = path.join(dir, "share");
      const outside = path.join(base, "outside.txt");
      await fs.mkdir(share, { recursive: true });
      await fs.writeFile(outside, "outside");
      await fs.writeFile(path.join(dir, "local.txt"), "");
      await fs.writeFile(path.join(share, "real.txt"), "");
      await fs.symlink(outside, path.join(share, "to-outside.txt"));
      await fs.symlink(
        path.join(base, "none"),
        path.join(share, "to-none.txt"),
      );
      await fs.symlink("real.txt", path.join(share, "to-inside.txt"));
      conn = await connect([dir]);
      listLinksAsFiles();
      setPlatform("linux");
    });

    afterEach(async () => {
      setPlatform(realPlatform);
      vi.useRealTimers();
      vi.restoreAllMocks();
      await conn.close();
      await fs.rm(base, { recursive: true, force: true });
    });

    const confined = ["local.txt", "share/real.txt", "share/to-inside.txt"];

    it.each([
      ["SMB2 and later", SMB2],
      ["SMB1", SMB1],
    ])(
      "names only links whose target is allowed on an %s mount below the searched directory",
      async (_name, type) => {
        mountShareAs(type);
        expect(await found("**/*.txt")).toEqual(confined);
      },
    );

    it("asks for the file system type once per directory, and only of one holding a matching file", async () => {
      const statfs = mountShareAs(SMB2);
      expect(await found("share/*.txt")).toEqual(confined.slice(1));
      expect(statfs.mock.calls.map(([target]) => target)).toEqual([share]);
    });

    it("validates in full when the file system type cannot be read", async () => {
      vi.spyOn(fs, "statfs").mockRejectedValue(new Error("EIO"));
      expect(await found("**/*.txt")).toEqual(confined);
    });

    it("fails with a timeout error when reading the type never settles", async () => {
      let reached!: () => void;
      const called = new Promise<void>((resolve) => {
        reached = resolve;
      });
      vi.spyOn(fs, "statfs").mockImplementation((() => {
        reached();
        return new Promise(() => {});
      }) as typeof fs.statfs);
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      const pending = search("share/*.txt");
      await called;
      await vi.advanceTimersByTimeAsync(FS_CALL_TIMEOUT_MS);
      const result = await pending;
      expect(result.isError).toBe(true);
      expect(textOf(result)).toContain(
        `Filesystem call timed out after ${FS_CALL_TIMEOUT_MS} ms: statfs ${share}`,
      );
    });

    it("resolves no file of another file system beyond its listing", async () => {
      mountShareAs(EXT4);
      const lstat = vi.spyOn(fs, "lstat");
      await found("**/*.txt");
      const files = lstat.mock.calls
        .map(([target]) => target.toString())
        .filter((target) => target.endsWith(".txt"));
      expect(files).toEqual([]);
    });

    it("still fails on a pattern the glob matcher refuses", async () => {
      mountShareAs(SMB2);
      const result = await search("a".repeat(65_537));
      expect(result.isError).toBe(true);
      expect(textOf(result)).toContain("pattern is too long");
    });

    it("makes no statfs call on a platform other than Linux", async () => {
      setPlatform("darwin");
      const statfs = mountShareAs(SMB2);
      await found("**/*.txt");
      expect(statfs).not.toHaveBeenCalled();
    });
  },
);
