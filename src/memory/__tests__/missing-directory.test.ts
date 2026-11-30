// Tests for a memory file whose directory does not exist (#5689). The server
// creates the memory file but never the directories above it, as its README
// says, so every tool, read or write, fails with the same actionable error
// naming MEMORY_FILE_PATH. Before, reads reported an empty graph while every
// write failed with a raw ENOENT naming the internal .lock file. Driven
// through an MCP client over an in-memory transport, so each test asserts on
// what a client sees.
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { promises as fs } from "fs";
import path from "path";
import { call, connect, makeTempGraph, textOf } from "./helpers.js";
import type { Connection } from "./helpers.js";

const alice = { name: "Alice", entityType: "person", observations: ["hi"] };

// Every tool, with arguments it accepts. A read and a write both have to fail
// the same way, so the whole list is checked rather than one of each.
const TOOLS: ReadonlyArray<readonly [string, Record<string, unknown>]> = [
  ["read_graph", {}],
  ["search_nodes", { query: "Alice" }],
  ["open_nodes", { names: ["Alice"] }],
  ["create_entities", { entities: [alice] }],
  [
    "create_relations",
    { relations: [{ from: "Alice", to: "Bob", relationType: "knows" }] },
  ],
  [
    "add_observations",
    { observations: [{ entityName: "Alice", contents: ["x"] }] },
  ],
  ["delete_entities", { entityNames: ["Alice"] }],
  [
    "delete_observations",
    { deletions: [{ entityName: "Alice", observations: ["hi"] }] },
  ],
  [
    "delete_relations",
    { relations: [{ from: "Alice", to: "Bob", relationType: "knows" }] },
  ],
];

describe("a memory file whose directory does not exist", () => {
  let dir: string;
  let cleanup: () => Promise<void>;
  let connection: Connection | undefined;

  beforeEach(async () => {
    ({ dir, cleanup } = await makeTempGraph());
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await connection?.close();
    connection = undefined;
    await cleanup();
  });

  function expectedError(filePath: string): string {
    return (
      `The directory for the memory file ${filePath} does not exist: ${path.dirname(filePath)}. ` +
      "The server creates the memory file but not the directories above it. " +
      "Create that directory, or set MEMORY_FILE_PATH to a file in a directory that exists."
    );
  }

  it("fails every read and write tool with an error naming MEMORY_FILE_PATH", async () => {
    const filePath = path.join(dir, "missing", "memory.jsonl");
    connection = await connect(filePath);

    for (const [name, args] of TOOLS) {
      const result = await call(connection.client, name, args);
      expect({ name, result }).toEqual({
        name,
        result: {
          content: [{ type: "text", text: expectedError(filePath) }],
          isError: true,
        },
      });
      expect(textOf(result)).not.toContain(".lock");
    }
    // Nothing was created: not the directory, and not a lock file in it.
    expect(await fs.readdir(dir)).toEqual([]);
  });

  it("fails the knowledge-graph resource the same way", async () => {
    const filePath = path.join(dir, "missing", "memory.jsonl");
    connection = await connect(filePath);

    await expect(
      connection.client.readResource({ uri: "memory://knowledge-graph" }),
    ).rejects.toThrow(expectedError(filePath));
  });

  it("treats a file where the directory should be as a missing directory", async () => {
    await fs.writeFile(path.join(dir, "not-a-dir"), "");
    const filePath = path.join(dir, "not-a-dir", "memory.jsonl");
    connection = await connect(filePath);

    for (const [name, args] of TOOLS) {
      const result = await call(connection.client, name, args);
      expect({ name, result }).toEqual({
        name,
        result: {
          content: [{ type: "text", text: expectedError(filePath) }],
          isError: true,
        },
      });
    }
  });

  // ENOTDIR from a read whose directory checks out is not an empty graph:
  // the read's own error reaches the client. A real filesystem cannot produce
  // that combination, so the read is made to fail.
  it("passes through an ENOTDIR read in a directory that exists", async () => {
    connection = await connect(path.join(dir, "memory.jsonl"));
    const notDir = Object.assign(new Error("ENOTDIR: simulated"), {
      code: "ENOTDIR",
    });
    vi.spyOn(fs, "readFile").mockRejectedValueOnce(notDir);

    const result = await call(connection.client, "read_graph");
    expect(result).toEqual({
      content: [{ type: "text", text: "ENOTDIR: simulated" }],
      isError: true,
    });
  });

  it("serves the graph once the directory is created, with no restart", async () => {
    const filePath = path.join(dir, "later", "memory.jsonl");
    connection = await connect(filePath);
    expect(
      (await call(connection.client, "create_entities", { entities: [alice] }))
        .isError,
    ).toBe(true);

    await fs.mkdir(path.dirname(filePath));

    expect(
      (await call(connection.client, "create_entities", { entities: [alice] }))
        .isError,
    ).toBeUndefined();
    const graph = await call(connection.client, "read_graph");
    expect(graph.isError).toBeUndefined();
    expect(JSON.parse(textOf(graph))).toEqual({
      entities: [alice],
      relations: [],
    });
  });

  it("still reads a missing file in an existing directory as an empty graph", async () => {
    connection = await connect(path.join(dir, "memory.jsonl"));

    const result = await call(connection.client, "read_graph");
    expect(result.isError).toBeUndefined();
    expect(JSON.parse(textOf(result))).toEqual({ entities: [], relations: [] });
  });

  // A directory that cannot be examined is not reported as missing: the
  // stat error (EACCES here) reaches the client unchanged. Root reads through
  // a mode-000 directory, so the case cannot be produced there.
  it.skipIf(process.getuid?.() === 0)(
    "passes through an error other than a missing directory",
    async () => {
      const locked = path.join(dir, "locked");
      await fs.mkdir(path.join(locked, "inner"), { recursive: true });
      await fs.chmod(locked, 0o000);
      try {
        connection = await connect(path.join(locked, "inner", "memory.jsonl"));
        const result = await call(connection.client, "create_entities", {
          entities: [alice],
        });
        expect(result.isError).toBe(true);
        expect(textOf(result)).toMatch(/^EACCES/);
      } finally {
        await fs.chmod(locked, 0o700);
      }
    },
  );
});
