// search_files over a subdirectory replaced by a link after its parent was
// listed (#5908). A plain subdirectory is validated from its parent's listing,
// with no filesystem call (#5825), and the walk of its earlier siblings runs
// before it is listed in turn. A subdirectory replaced by a link to a path
// outside the allowed directories in that time used to be returned as a
// match and named in the "incomplete" note with the error of its listing,
// which differed by what the link's target was (missing: ENOENT, a file:
// ENOTDIR, a directory: no code). It is now validated in full when its
// listing fails, and skipped silently when that refuses it, as it was before
// #5825. The replacement is staged deterministically, right after the
// anchored listing of the parent, as list-anchored.test.ts stages it.

import fs from "fs/promises";
import fsSync from "fs";
import type { PathLike } from "fs";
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

const realReaddir = fs.readdir.bind(fs);
const realRealpath = fs.realpath.bind(fs);
const realReaddirSync = fsSync.readdirSync.bind(fsSync) as (
  target: PathLike,
  ...rest: unknown[]
) => unknown;

let base: string;
let dir: string;
let outside: string;
let conn: Connected;

beforeEach(async () => {
  quietStderr();
  base = await makeTempDir("mcp-fs-search-swapped-");
  dir = path.join(base, "root");
  outside = path.join(base, "outside");
  await fs.mkdir(path.join(dir, "a"), { recursive: true });
  await fs.mkdir(path.join(dir, "b"));
  await fs.writeFile(path.join(dir, "a", "a.txt"), "");
  await fs.writeFile(path.join(dir, "b", "b.txt"), "");
  conn = await connect([dir]);
});

afterEach(async () => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  await conn.close();
  await fs.rm(base, { recursive: true, force: true });
});

/**
 * Replace `dir/b` with a link to `target`, once, right after the anchored
 * listing of `dir` (pinned-directory.ts lists "." from inside it), so the
 * walk holds a listing that types `b` as a directory. "junction" picks the
 * link type on Windows and is ignored elsewhere.
 */
function replaceBAfterListingRoot(target: string): void {
  let replaced = false;
  vi.spyOn(fsSync, "readdirSync").mockImplementation(((
    listed: PathLike,
    ...rest: unknown[]
  ) => {
    const entries = realReaddirSync(listed, ...rest);
    if (
      !replaced &&
      String(listed) === "." &&
      process.cwd().toLowerCase() === dir.toLowerCase()
    ) {
      replaced = true;
      fsSync.rmSync(path.join(dir, "b"), { recursive: true });
      fsSync.symlinkSync(target, path.join(dir, "b"), "junction");
    }
    return entries;
  }) as typeof fsSync.readdirSync);
}

async function search(pattern: string) {
  const result = await call(conn.client, "search_files", {
    path: dir,
    pattern,
  });
  expect(result.isError).toBeFalsy();
  return textOf(result);
}

describe("search_files with a subdirectory replaced by a link after its parent was listed (#5908)", () => {
  async function expectSkipped() {
    replaceBAfterListingRoot(outside);
    // Neither a match nor an "incomplete" note: nothing about the target.
    expect(await search("**")).toBe(
      [path.join(dir, "a"), path.join(dir, "a", "a.txt")].join("\n"),
    );
  }

  // A link to a file or to nothing needs a symlink, which Windows grants
  // only with a privilege; a junction can only point at a directory.
  it.skipIf(process.platform === "win32")(
    "skips it silently when its outside target is missing",
    async () => {
      await expectSkipped();
    },
  );

  it.skipIf(process.platform === "win32")(
    "skips it silently when its outside target is a file",
    async () => {
      await fs.writeFile(outside, "outside");
      await expectSkipped();
    },
  );

  it("skips it silently when its outside target is a directory", async () => {
    await fs.mkdir(outside);
    await expectSkipped();
  });

  it("skips it silently when it does not match the pattern either", async () => {
    await fs.mkdir(outside);
    replaceBAfterListingRoot(outside);
    expect(await search("**/*.txt")).toBe(path.join(dir, "a", "a.txt"));
  });

  it("still reports it as unreadable when the link stays inside the allowed directory", async () => {
    replaceBAfterListingRoot(path.join(dir, "a"));
    const text = await search("**");
    // The listing is anchored, so it refuses the link rather than following
    // it; validation admits the link, so the result says it is incomplete.
    expect(text).toContain(
      "The search is incomplete: 1 directory could not be read",
    );
    expect(text.split("\n").at(-1)).toBe(path.join(dir, "b"));
  });

  it("fails with a timeout error when validating it never settles", async () => {
    const b = path.join(dir, "b");
    let reached!: () => void;
    const called = new Promise<void>((resolve) => {
      reached = resolve;
    });
    // b's listing fails, and the validation that follows stalls on b's
    // realpath, the way a lazy provider path blocks (bounded-walk.test.ts).
    vi.spyOn(fs, "readdir").mockImplementation(((
      target: PathLike,
      ...rest: unknown[]
    ) =>
      target.toString() === b
        ? Promise.reject(
            Object.assign(new Error("EACCES: permission denied"), {
              code: "EACCES",
            }),
          )
        : (
            realReaddir as (
              target: PathLike,
              ...rest: unknown[]
            ) => Promise<unknown>
          )(target, ...rest)) as typeof fs.readdir);
    vi.spyOn(fs, "realpath").mockImplementation(((
      target: PathLike,
      ...rest: unknown[]
    ) => {
      if (target.toString() === b) {
        reached();
        return new Promise(() => {});
      }
      return (
        realRealpath as (
          target: PathLike,
          ...rest: unknown[]
        ) => Promise<unknown>
      )(target, ...rest);
    }) as typeof fs.realpath);
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const pending = call(conn.client, "search_files", {
      path: dir,
      pattern: "**",
    });
    await called;
    await vi.advanceTimersByTimeAsync(FS_CALL_TIMEOUT_MS);
    const result = await pending;
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain(
      `Filesystem call timed out after ${FS_CALL_TIMEOUT_MS} ms: realpath ${b}`,
    );
  });
});
