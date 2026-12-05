// Regression tests: refreshing the lock never follows a symlink, never blocks
// on a FIFO, and never touches anything that is not the regular lock file it
// opened. The directory that holds the lock may be writable by other local
// users, so the lock path can be a symlink (pointing at a file this user
// owns), a FIFO (whose open would otherwise block the heartbeat), or some
// other object by the time a heartbeat fires. refreshLock opens the path once
// with O_NOFOLLOW | O_NONBLOCK, rejects anything that is not a regular file,
// and reads the token and sets the timestamp through that one handle — so
// there is also no window to swap the path between the check and the touch.
//
// POSIX only: O_NOFOLLOW / O_NONBLOCK and mkfifo are POSIX, and creating a
// symlink on Windows needs privileges, as in the suite's other symlink tests.
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { promises as fs } from "fs";
import { execFileSync } from "child_process";
import path from "path";
import os from "os";
import { refreshLock, refreshLockByName } from "../index.js";

describe.skipIf(process.platform === "win32")("refreshLock hardening", () => {
  let dir: string;
  let lockPath: string;
  const token = "lock-owner-token";

  beforeEach(async () => {
    dir = await fs.mkdtemp(path.join(os.tmpdir(), "mcp-memory-lock-"));
    lockPath = path.join(dir, "memory.jsonl.lock");
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await fs.rm(dir, { recursive: true, force: true });
  });

  it("refreshes a normal regular-file lock and reports success", async () => {
    await fs.writeFile(lockPath, token);
    const old = new Date(Date.now() - 86_400_000);
    await fs.utimes(lockPath, old, old);

    const refreshed = await refreshLock(lockPath, token);

    expect(refreshed).toBe(true);
    // The mtime was bumped to roughly now, so the lock is not judged stale.
    const { mtimeMs } = await fs.lstat(lockPath);
    expect(mtimeMs).toBeGreaterThan(Date.now() - 60_000);
  });

  it("reports failure, without refreshing, when the lock holds another token", async () => {
    await fs.writeFile(lockPath, "someone else");
    const old = new Date(Date.now() - 86_400_000);
    await fs.utimes(lockPath, old, old);

    const refreshed = await refreshLock(lockPath, token);

    expect(refreshed).toBe(false);
    // Left untouched: not ours to keep fresh.
    const { mtimeMs } = await fs.lstat(lockPath);
    expect(mtimeMs).toBeLessThan(Date.now() - 60_000);
  });

  it("refuses a symlink at the lock path and never touches its target", async () => {
    // A file this user owns. If the lock path were a symlink to it and the
    // refresh followed the link, the refresh would stamp its times. Its mtime
    // is set well in the past so any touch to "now" would be unmistakable. It
    // holds the very token refreshLock is looking for, so the token check would
    // pass if the open followed the link: only O_NOFOLLOW refusing the open
    // keeps the target untouched, which is exactly what this test pins (without
    // it the touch would land and the assertions below would fail).
    const victimPath = path.join(dir, "victim");
    await fs.writeFile(victimPath, token);
    const long = new Date(Date.now() - 86_400_000);
    await fs.utimes(victimPath, long, long);
    const victimBefore = (await fs.lstat(victimPath)).mtimeMs;
    await fs.symlink(victimPath, lockPath);

    const refreshed = await refreshLock(lockPath, token);

    expect(refreshed).toBe(false);
    // The symlink is still there (O_NOFOLLOW refused the open, so nothing was
    // read or written through it), and the victim's mtime is unchanged.
    expect((await fs.lstat(lockPath)).isSymbolicLink()).toBe(true);
    expect((await fs.lstat(victimPath)).mtimeMs).toBe(victimBefore);
  });

  it("refuses a FIFO at the lock path without blocking", async () => {
    // A reader-less FIFO: opening it O_RDONLY without O_NONBLOCK would block
    // until a writer arrived, hanging the heartbeat. mkfifo is POSIX; the test
    // is already skipped on Windows.
    execFileSync("mkfifo", [lockPath]);

    // If the open blocked, this would never resolve and the test would time
    // out; the short race proves it returned promptly.
    const refreshed = await Promise.race([
      refreshLock(lockPath, token),
      new Promise<"timed-out">((resolve) =>
        setTimeout(() => resolve("timed-out"), 2_000),
      ),
    ]);

    expect(refreshed).toBe(false);
    // Still a FIFO: nothing was written through it.
    expect((await fs.lstat(lockPath)).isFIFO()).toBe(true);
  }, 10_000);
});

// The by-name refresh is what runs on Windows. It works on any platform, so
// these run everywhere (not skipped on Windows).
describe("refreshLockByName", () => {
  let dir: string;
  let lockPath: string;
  const token = "lock-owner-token";

  beforeEach(async () => {
    dir = await fs.mkdtemp(path.join(os.tmpdir(), "mcp-memory-lock-byname-"));
    lockPath = path.join(dir, "memory.jsonl.lock");
  });

  afterEach(async () => {
    await fs.rm(dir, { recursive: true, force: true });
  });

  it("refreshes a lock it still holds and reports success", async () => {
    await fs.writeFile(lockPath, token);
    const old = new Date(Date.now() - 86_400_000);
    await fs.utimes(lockPath, old, old);

    const refreshed = await refreshLockByName(lockPath, token);

    expect(refreshed).toBe(true);
    const { mtimeMs } = await fs.lstat(lockPath);
    expect(mtimeMs).toBeGreaterThan(Date.now() - 60_000);
  });

  it("reports failure, without refreshing, when the lock holds another token", async () => {
    await fs.writeFile(lockPath, "someone else");
    const old = new Date(Date.now() - 86_400_000);
    await fs.utimes(lockPath, old, old);

    const refreshed = await refreshLockByName(lockPath, token);

    expect(refreshed).toBe(false);
    const { mtimeMs } = await fs.lstat(lockPath);
    expect(mtimeMs).toBeLessThan(Date.now() - 60_000);
  });
});

// refreshLock must dispatch to the by-name refresh on Windows. O_NOFOLLOW can
// be defined there (Node 24/26 expose it) but is not honored, so the dispatch
// keys on process.platform, not on the flag being absent. This stubs the
// platform and checks that no handle is opened — the handle path calls
// fs.open, the by-name path never does.
describe("refreshLock platform dispatch", () => {
  let dir: string;
  let lockPath: string;
  const token = "lock-owner-token";
  let platformDescriptor: PropertyDescriptor;

  beforeEach(async () => {
    dir = await fs.mkdtemp(path.join(os.tmpdir(), "mcp-memory-lock-win-"));
    lockPath = path.join(dir, "memory.jsonl.lock");
    platformDescriptor = Object.getOwnPropertyDescriptor(
      process,
      "platform",
    ) as PropertyDescriptor;
  });

  afterEach(async () => {
    Object.defineProperty(process, "platform", platformDescriptor);
    vi.restoreAllMocks();
    await fs.rm(dir, { recursive: true, force: true });
  });

  it("refreshes by name on win32, without opening a handle", async () => {
    await fs.writeFile(lockPath, token);
    const old = new Date(Date.now() - 86_400_000);
    await fs.utimes(lockPath, old, old);
    const openSpy = vi.spyOn(fs, "open");
    Object.defineProperty(process, "platform", {
      value: "win32",
      configurable: true,
    });

    const refreshed = await refreshLock(lockPath, token);

    expect(refreshed).toBe(true);
    // The by-name path never opens a handle; the no-follow path would.
    expect(openSpy).not.toHaveBeenCalled();
    const { mtimeMs } = await fs.lstat(lockPath);
    expect(mtimeMs).toBeGreaterThan(Date.now() - 60_000);
  });
});
