// Regression test: a save keeps the permission bits of the file it loaded,
// not those of whatever the path resolves to at save time. If MEMORY_FILE_PATH
// is a symlink whose target changes between the load and the save, taking the
// mode from a fresh lookup of the path would let a 0600 graph be rewritten
// with a world-readable file's 0644 bits. The save now binds the mode to the
// file the graph was read from, so a later change to the path cannot widen it.
//
// The change of target is injected deterministically at fs.access(path, W_OK)
// — the one seam the save crosses between reading the file and settling the
// mode, in both the old and the new code — so there is no timing race. POSIX
// only: creating a symlink on Windows needs privileges, as in the other
// symlink tests in this suite.
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { promises as fs, constants as fsConstants } from "fs";
import path from "path";
import { call, connect, makeTempGraph, readFileText } from "./helpers.js";
import type { Connection } from "./helpers.js";

const alice = { name: "Alice", entityType: "person", observations: ["a"] };
const bob = { name: "Bob", entityType: "person", observations: ["b"] };

describe.skipIf(process.platform === "win32")(
  "memory server when MEMORY_FILE_PATH is a symlink swapped during a save",
  () => {
    let dir: string;
    let linkPath: string;
    let realPath: string;
    let decoyPath: string;
    let cleanup: () => Promise<void>;
    let conn: Connection | undefined;

    async function modeOf(file: string): Promise<number> {
      return (await fs.lstat(file)).mode & 0o777;
    }

    beforeEach(async () => {
      ({ dir, filePath: linkPath, cleanup } = await makeTempGraph());
      conn = undefined;
      // The operator's real graph, hardened to 0600, reached through the link.
      realPath = path.join(dir, "real.jsonl");
      await fs.writeFile(
        realPath,
        JSON.stringify({ type: "entity", ...alice }) + "\n",
      );
      await fs.chmod(realPath, 0o600);
      // A world-readable file whose bits the saved graph must not adopt. Its
      // contents are irrelevant; only its 0644 mode matters.
      decoyPath = path.join(dir, "decoy");
      await fs.writeFile(decoyPath, "");
      await fs.chmod(decoyPath, 0o644);
      await fs.symlink(realPath, linkPath);
    });

    afterEach(async () => {
      vi.restoreAllMocks();
      await conn?.close();
      await cleanup();
    });

    it("keeps the loaded file's 0600 bits when the link is swapped to a 0644 decoy mid-save", async () => {
      conn = await connect(linkPath);

      // Swap the link to the decoy exactly when the save checks the path for
      // write permission, the point the old code then re-statted for the mode.
      // The real file is writable by us, so a plain resolve stands in for the
      // check that would pass anyway; the swap is the whole point.
      let swapped = false;
      vi.spyOn(fs, "access").mockImplementation(async (p, mode) => {
        if (!swapped && p === linkPath && mode === fsConstants.W_OK) {
          swapped = true;
          await fs.unlink(linkPath);
          await fs.symlink(decoyPath, linkPath);
        }
      });

      const result = await call(conn.client, "create_entities", {
        entities: [bob],
      });
      expect(result.isError).toBeFalsy();
      expect(swapped).toBe(true);

      // The written graph took the loaded file's bits, not the decoy's.
      expect(await modeOf(linkPath)).toBe(0o600);
      // It holds the whole graph, old and new, and the decoy was never touched.
      const written = await readFileText(linkPath);
      expect(written).toContain('"name":"Alice"');
      expect(written).toContain('"name":"Bob"');
      expect(await readFileText(decoyPath)).toBe("");
    });

    it("keeps the loaded file's 0600 bits when the link is swapped to a dangling symlink mid-save", async () => {
      conn = await connect(linkPath);

      // A dangling symlink makes the save's write-permission check fail with
      // ENOENT. The save must still preserve the loaded file's bits: the graph
      // it read has bits to keep even though the path now resolves to nothing,
      // so the file the rename recreates must not fall back to the umask
      // default (0644 here), which would widen the 0600 graph.
      const danglingTarget = path.join(dir, "does-not-exist");
      const realAccess = fs.access.bind(fs);
      let swapped = false;
      vi.spyOn(fs, "access").mockImplementation((async (
        p: Parameters<typeof fs.access>[0],
        mode?: number,
      ) => {
        if (!swapped && p === linkPath && mode === fsConstants.W_OK) {
          swapped = true;
          await fs.unlink(linkPath);
          await fs.symlink(danglingTarget, linkPath);
        }
        // Call through: on the swapped dangling link this raises ENOENT, the
        // branch under test.
        return realAccess(p, mode);
      }) as typeof fs.access);

      const result = await call(conn.client, "create_entities", {
        entities: [bob],
      });
      expect(result.isError).toBeFalsy();
      expect(swapped).toBe(true);

      // The rename recreated the file at the path with the loaded graph's bits,
      // not the umask default, and holds the whole graph.
      expect(await modeOf(linkPath)).toBe(0o600);
      const written = await readFileText(linkPath);
      expect(written).toContain('"name":"Alice"');
      expect(written).toContain('"name":"Bob"');
    });
  },
);
