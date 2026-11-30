// Characterization tests for the neighbouring faces of invariants the memory
// server already pins on one face (#5645), driven through an SDK Client over
// an in-memory transport. Each case re-measures a pinned rule on its sibling:
// - delete_relations' exact-match rule is pinned for a different type
//   (tools.test.ts); here it is a type padded with a space, which is not the
//   same type, so nothing is deleted and the relation survives.
// - search_nodes' case-insensitivity is pinned on the read face
//   (knowledge-graph.test.ts); here the write face's identity is shown to be
//   case-sensitive, so "Test" and "test" coexist and one search finds both.
//   The docs are silent on this asymmetry: it is characterization.
// - observationCount is computed at read time; here it is read right after
//   delete_observations, so a stale total would show.
// Every request names each item once, so these hold whatever the server does
// with repeated items in one request.
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import type { Client } from "@modelcontextprotocol/client";
import { call, connect, makeTempGraph } from "./helpers.js";
import type { Connection } from "./helpers.js";

describe("neighbouring faces of pinned invariants (#5645)", () => {
  let conn: Connection;
  let client: Client;
  let cleanup: () => Promise<void>;

  beforeEach(async () => {
    const graph = await makeTempGraph();
    cleanup = graph.cleanup;
    conn = await connect(graph.filePath);
    client = conn.client;
  });

  afterEach(async () => {
    await conn.close();
    await cleanup();
  });

  // The structured result of a call that must succeed.
  async function structured(name: string, args: Record<string, unknown> = {}) {
    const result = await call(client, name, args);
    expect(result.isError).toBeFalsy();
    return result.structuredContent;
  }

  it("delete_relations deletes nothing for a relation type padded with a space", async () => {
    const a = { name: "A", entityType: "t", observations: [] };
    const b = { name: "B", entityType: "t", observations: [] };
    const knows = { from: "A", to: "B", relationType: "knows" };
    await structured("create_entities", { entities: [a, b] });
    await structured("create_relations", { relations: [knows] });

    for (const padded of ["knows ", " knows"]) {
      expect(
        await structured("delete_relations", {
          relations: [{ ...knows, relationType: padded }],
        }),
      ).toEqual({
        success: true,
        message: "Deleted 0 of 1 relations. The rest matched nothing.",
      });
      expect(await structured("read_graph")).toEqual({
        entities: [a, b],
        relations: [knows],
      });
    }

    expect(
      await structured("delete_relations", { relations: [knows] }),
    ).toEqual({ success: true, message: "Relations deleted successfully" });
    expect(await structured("read_graph")).toEqual({
      entities: [a, b],
      relations: [],
    });
  });

  it("keeps 'Test' and 'test' as distinct entities, and a search in either case finds both", async () => {
    const upper = { name: "Test", entityType: "T", observations: [] };
    const lower = { name: "test", entityType: "T", observations: [] };
    await structured("create_entities", { entities: [upper, lower] });

    expect(await structured("read_graph")).toEqual({
      entities: [upper, lower],
      relations: [],
    });
    for (const query of ["test", "TEST"]) {
      expect(await structured("search_nodes", { query })).toEqual({
        entities: [upper, lower],
        relations: [],
      });
    }
  });

  it("observationCount agrees with delete_observations on the next read", async () => {
    await structured("create_entities", {
      entities: [
        { name: "E", entityType: "t", observations: ["O1", "O2", "O3"] },
      ],
    });
    expect(
      await structured("delete_observations", {
        deletions: [{ entityName: "E", observations: ["O1"] }],
      }),
    ).toEqual({ success: true, message: "Observations deleted successfully" });

    expect(await structured("read_graph", { observationLimit: 0 })).toEqual({
      entities: [
        { name: "E", entityType: "t", observations: [], observationCount: 2 },
      ],
      relations: [],
    });
    expect(await structured("read_graph")).toEqual({
      entities: [{ name: "E", entityType: "t", observations: ["O2", "O3"] }],
      relations: [],
    });
  });
});
