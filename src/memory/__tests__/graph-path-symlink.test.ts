// Characterization tests for a graph file path that is itself a symlink
// (#5644), a routine setup when an operator points MEMORY_FILE_PATH at another
// volume or a backup location. The README promises atomic saves by rename and
// is silent on symlinks, so these pin what the server does today, driven
// through an SDK Client over an in-memory transport: reads follow the link to
// its target, and a save's rename lands on the path itself, replacing the link
// with a regular file that holds the whole graph and leaving the link's former
// target byte-for-byte unchanged. They pin current behavior and do not endorse
// it; whether a save should write through the link is a separate decision.
// POSIX only: creating a symlink on Windows needs privileges, as in
// persistence.test.ts.
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { promises as fs } from "fs";
import path from "path";
import { call, connect, makeTempGraph, readFileText } from "./helpers.js";
import type { Connection } from "./helpers.js";

const old = { name: "Old", entityType: "t", observations: [] };
const added = { name: "New", entityType: "t", observations: [] };

describe.skipIf(process.platform === "win32")(
  "memory server when the graph file path is a symlink",
  () => {
    let linkPath: string;
    let targetPath: string;
    let cleanup: () => Promise<void>;
    let conn: Connection | undefined;

    beforeEach(async () => {
      let dir: string;
      ({ dir, filePath: linkPath, cleanup } = await makeTempGraph());
      conn = undefined;
      targetPath = path.join(dir, "real.jsonl");
      await fs.writeFile(
        targetPath,
        JSON.stringify({ type: "entity", ...old }) + "\n",
      );
      await fs.symlink(targetPath, linkPath);
    });

    afterEach(async () => {
      await conn?.close();
      await cleanup();
    });

    async function entityNames(connection: Connection): Promise<string[]> {
      const { structuredContent } = await call(connection.client, "read_graph");
      const { entities } = structuredContent as {
        entities: { name: string }[];
      };
      return entities.map((e) => e.name);
    }

    it("reads the graph through the symlink and leaves the link in place", async () => {
      conn = await connect(linkPath);

      expect(await entityNames(conn)).toEqual(["Old"]);
      expect((await fs.lstat(linkPath)).isSymbolicLink()).toBe(true);
      expect(await fs.readlink(linkPath)).toBe(targetPath);
    });

    it("replaces the symlink with a regular file on write and leaves the target untouched", async () => {
      const targetBefore = await readFileText(targetPath);
      conn = await connect(linkPath);

      const result = await call(conn.client, "create_entities", {
        entities: [added],
      });
      expect(result.isError).toBeFalsy();

      // The rename lands on the path itself: the link is gone, and the path
      // is a regular file holding the whole graph, old and new.
      const stat = await fs.lstat(linkPath);
      expect(stat.isSymbolicLink()).toBe(false);
      expect(stat.isFile()).toBe(true);
      expect(await entityNames(conn)).toEqual(["Old", "New"]);

      // A fresh server over the same path reads the same graph back.
      await conn.close();
      conn = await connect(linkPath);
      expect(await entityNames(conn)).toEqual(["Old", "New"]);

      // The link's former target was never written through it.
      expect(await readFileText(targetPath)).toBe(targetBefore);
    });
  },
);
