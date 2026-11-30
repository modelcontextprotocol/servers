// Tests for clearing a lock guard (`<lock>.break`) left by a crash (#5624).
// Two processes can find the same crash-left guard stale at once; the one
// that clears it second must not remove a live guard a third process took in
// between. Each interleaving is staged deterministically: the clearers run in
// turn, and the other processes' steps are made from inside fs spies, at the
// exact call where they would have to land: the second clearer's removal of
// the guard path (whether it renames or unlinks it), or its put-back. Kept apart
// from file-lock.test.ts so the guard-clearing cases change independently of
// the lock's own.
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { promises as fs } from "fs";
import path from "path";
import { isGuardHeld } from "../index.js";
import { makeTempGraph } from "./helpers.js";

const staleMs = 60_000;

describe("clearing a guard left by a crash (#5624)", () => {
  let dir: string;
  let guardPath: string;
  let cleanup: () => Promise<void>;

  beforeEach(async () => {
    ({ dir, cleanup } = await makeTempGraph());
    guardPath = path.join(dir, "memory.jsonl.lock.break");
    // The guard a crashed holder left behind: empty, as every guard is, and
    // older than staleMs.
    await fs.writeFile(guardPath, "");
    const longAgo = new Date(Date.now() - 2 * staleMs);
    await fs.utimes(guardPath, longAgo, longAgo);
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await cleanup();
  });

  // Run stage once, just before the first call that removes the file at the
  // guard path, by renaming it or by unlinking it: the moment a clearer that
  // has judged the guard stale acts on that judgement. Returns whether it ran.
  function beforeFirstRemoval(stage: () => Promise<void>): () => boolean {
    let staged = false;
    const once = async (file: unknown): Promise<void> => {
      if (file === guardPath && !staged) {
        staged = true;
        await stage();
      }
    };
    const realRename = fs.rename;
    vi.spyOn(fs, "rename").mockImplementation(async (from, to) => {
      await once(from);
      return realRename(from, to);
    });
    const realUnlink = fs.unlink;
    vi.spyOn(fs, "unlink").mockImplementation(async (file) => {
      await once(file);
      return realUnlink(file);
    });
    return () => staged;
  }

  // Another process takes the guard, as tryTakeGuard does: an exclusive
  // create. Its contents mark it, so the test can tell it from the stale one.
  function takeGuard(owner: string): Promise<void> {
    return fs.writeFile(guardPath, owner, { flag: "wx" });
  }

  it("leaves a guard taken between two clearers' removals in place", async () => {
    const staged = beforeFirstRemoval(async () => {
      // Clearer B has judged the guard stale and is about to remove it.
      // Before it does, clearer A, which judged the same guard, clears it,
      // and process C takes a fresh guard at the same path.
      expect(await isGuardHeld(guardPath, staleMs)).toBe(true);
      await expect(fs.access(guardPath)).rejects.toThrow();
      await takeGuard("C");
    });

    // Clearer B.
    expect(await isGuardHeld(guardPath, staleMs)).toBe(true);

    expect(staged()).toBe(true);
    expect(await fs.readFile(guardPath, "utf-8")).toBe("C");
    // C's guard is back under its own name, with no aside file left behind.
    expect(await fs.readdir(dir)).toEqual(["memory.jsonl.lock.break"]);
    // And it is still judged live, so nobody clears it in its turn.
    expect(await isGuardHeld(guardPath, staleMs)).toBe(true);
    expect(await fs.readFile(guardPath, "utf-8")).toBe("C");
  });

  it("removes the stale guard once when two clearers find it at once", async () => {
    const staged = beforeFirstRemoval(async () => {
      // Clearer A gets there first; nobody takes the guard after it.
      expect(await isGuardHeld(guardPath, staleMs)).toBe(true);
    });

    // Clearer B finds the path empty and leaves it so.
    expect(await isGuardHeld(guardPath, staleMs)).toBe(true);

    expect(staged()).toBe(true);
    expect(await fs.readdir(dir)).toEqual([]);
    expect(await isGuardHeld(guardPath, staleMs)).toBe(false);
  });

  it("never puts a live guard back over one created while it was aside", async () => {
    beforeFirstRemoval(async () => {
      expect(await isGuardHeld(guardPath, staleMs)).toBe(true);
      await takeGuard("C");
    });
    const realLink = fs.link;
    vi.spyOn(fs, "link").mockImplementation(async (existing, target) => {
      // Clearer B has taken C's guard aside by mistake. Process D takes the
      // free path before B can put C's guard back. This is the gap the
      // comment above guardPathOf() leaves: C's guard cannot go back without
      // replacing D's, so D's is the one kept.
      await takeGuard("D");
      return realLink(existing, target);
    });

    expect(await isGuardHeld(guardPath, staleMs)).toBe(true);

    expect(await fs.readFile(guardPath, "utf-8")).toBe("D");
    expect(await fs.readdir(dir)).toEqual(["memory.jsonl.lock.break"]);
  });
});
