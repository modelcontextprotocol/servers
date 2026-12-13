// A delete call that matches nothing leaves the graph file alone (#5865). The
// delete tools used to save the graph whatever they matched, so a zero-match
// call created an empty graph file where there was none, and replaced an
// existing one with a rewritten copy.
//
// The other half is pinned too: a delete that removes anything is saved. For
// delete_entities that includes relations left naming an entity the graph
// does not hold (in a hand-edited file, or one whose entity line cannot be
// read): the entity is reported as not found, yet its relations go.
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { promises as fs } from "fs";
import { call, connect, makeTempGraph, readFileText } from "./helpers.js";
import type { Connection } from "./helpers.js";

const aliceLine =
  '{"type":"entity","name":"Alice","entityType":"person","observations":["Works at Acme"]}';
const bobLine =
  '{"type":"entity","name":"Bob","entityType":"person","observations":[]}';
const aliceKnowsBobLine =
  '{"type":"relation","from":"Alice","to":"Bob","relationType":"knows"}';
// No entityType, so the server cannot read it as an entity.
const unreadableCarolLine =
  '{"type":"entity","name":"Carol","observations":[]}';
const aliceKnowsCarolLine =
  '{"type":"relation","from":"Alice","to":"Carol","relationType":"knows"}';

// Not the form a save writes (a relation and an unreadable line before the
// entities, a blank line, no final newline), so any save changes the bytes.
const seed = [
  aliceKnowsBobLine,
  unreadableCarolLine,
  "",
  aliceLine,
  bobLine,
].join("\n");

// Each matches nothing in the seed, nor in an empty graph.
const noopDeletes: [string, Record<string, unknown>, string][] = [
  [
    "delete_entities",
    { entityNames: ["Nobody"] },
    "Deleted 0 of 1 entities. Not found: Nobody",
  ],
  [
    "delete_observations",
    { deletions: [{ entityName: "Nobody", observations: ["x"] }] },
    "Deleted 0 of 1 observations. Entities not found: Nobody",
  ],
  [
    "delete_relations",
    { relations: [{ from: "Bob", to: "Alice", relationType: "knows" }] },
    "Deleted 0 of 1 relations. The rest matched nothing.",
  ],
];

describe("a delete saves only when it removed something (#5865)", () => {
  let dir: string;
  let filePath: string;
  let cleanup: () => Promise<void>;
  let conn: Connection;

  beforeEach(async () => {
    ({ dir, filePath, cleanup } = await makeTempGraph());
    // Every load logs the unreadable line it skips.
    vi.spyOn(console, "error").mockImplementation(() => {});
    conn = await connect(filePath);
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await conn.close();
    await cleanup();
  });

  // A save renames a new file over the old one while both exist, so the
  // inode number always tells a replaced file from an untouched one.
  async function inode(): Promise<bigint> {
    return (await fs.stat(filePath, { bigint: true })).ino;
  }

  it.each(noopDeletes)(
    "%s matching nothing creates no graph file",
    async (name, args, message) => {
      const result = await call(conn.client, name, args);

      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({ success: true, message });
      expect(await fs.readdir(dir)).toEqual([]);
    },
  );

  it.each(noopDeletes)(
    "%s matching nothing leaves an existing graph file untouched",
    async (name, args, message) => {
      await fs.writeFile(filePath, seed);
      const before = await inode();

      const result = await call(conn.client, name, args);

      expect(result.structuredContent).toEqual({ success: true, message });
      expect(await readFileText(filePath)).toBe(seed);
      expect(await inode()).toBe(before);
    },
  );

  it("delete_observations matching no observation of a stored entity leaves the file untouched", async () => {
    await fs.writeFile(filePath, seed);
    const before = await inode();

    await call(conn.client, "delete_observations", {
      deletions: [{ entityName: "Alice", observations: ["Works at Initech"] }],
    });

    expect(await readFileText(filePath)).toBe(seed);
    expect(await inode()).toBe(before);
  });

  // Saving a read-only graph file is refused (persistence.test.ts); a call
  // with nothing to save has nothing to refuse. root may write it anyway, and
  // Windows has no mode bits.
  it
    .skipIf(process.platform === "win32" || process.getuid?.() === 0)
    .each(noopDeletes)(
    "%s matching nothing is answered on a read-only graph file",
    async (name, args, message) => {
      await fs.writeFile(filePath, seed, { mode: 0o444 });

      const result = await call(conn.client, name, args);

      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({ success: true, message });
      expect(await readFileText(filePath)).toBe(seed);
    },
  );

  it("delete_entities saves the removal of relations naming an entity it did not find", async () => {
    await fs.writeFile(
      filePath,
      [aliceLine, unreadableCarolLine, aliceKnowsCarolLine].join("\n") + "\n",
    );

    const result = await call(conn.client, "delete_entities", {
      entityNames: ["Carol"],
    });

    expect(result.structuredContent).toEqual({
      success: true,
      message: "Deleted 0 of 1 entities. Not found: Carol",
    });
    expect(await readFileText(filePath)).toBe(
      [aliceLine, unreadableCarolLine].join("\n") + "\n",
    );
  });

  it("delete_entities saves the removal of an entity that has no relations", async () => {
    await fs.writeFile(filePath, [aliceLine, bobLine].join("\n") + "\n");

    await call(conn.client, "delete_entities", { entityNames: ["Bob"] });

    expect(await readFileText(filePath)).toBe(`${aliceLine}\n`);
  });

  it("a delete that matches only part of the request is saved", async () => {
    await fs.writeFile(filePath, seed);

    await call(conn.client, "delete_observations", {
      deletions: [
        { entityName: "Alice", observations: ["Works at Acme", "x"] },
        { entityName: "Nobody", observations: ["x"] },
      ],
    });
    await call(conn.client, "delete_relations", {
      relations: [
        { from: "Alice", to: "Bob", relationType: "knows" },
        { from: "Bob", to: "Alice", relationType: "knows" },
      ],
    });

    expect(await readFileText(filePath)).toBe(
      [
        aliceLine.replace('"Works at Acme"', ""),
        bobLine,
        unreadableCarolLine,
      ].join("\n") + "\n",
    );
  });
});
