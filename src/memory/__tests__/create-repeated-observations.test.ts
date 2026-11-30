// Regression tests for #5653, driven through an SDK Client over an in-memory
// transport: create_entities stores a string repeated within one entity's
// observations once, as add_observations does since #5201. A stored repeat
// would otherwise make delete_observations report deleting more than it was
// asked to. The fix dedupes in place, so these tests also check that the
// skip report, which tells created entities apart by identity, still holds.
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { call, connect, makeTempGraph, textOf } from "./helpers.js";
import type { Connection } from "./helpers.js";

describe("create_entities with repeated observations (#5653)", () => {
  let cleanup: () => Promise<void>;
  let conn: Connection;

  beforeEach(async () => {
    const graph = await makeTempGraph();
    cleanup = graph.cleanup;
    conn = await connect(graph.filePath);
  });

  afterEach(async () => {
    await conn.close();
    await cleanup();
  });

  async function observationsOf(name: string): Promise<unknown> {
    const result = await call(conn.client, "open_nodes", { names: [name] });
    const { entities } = result.structuredContent as {
      entities: { observations: string[] }[];
    };
    return entities[0].observations;
  }

  it("stores and returns an observation repeated in one entity once", async () => {
    const result = await call(conn.client, "create_entities", {
      entities: [
        { name: "A", entityType: "thing", observations: ["x", "y", "x"] },
      ],
    });
    expect(result.isError).toBeUndefined();
    expect(result.structuredContent).toEqual({
      entities: [{ name: "A", entityType: "thing", observations: ["x", "y"] }],
    });
    expect(await observationsOf("A")).toEqual(["x", "y"]);
  });

  it("lets delete_observations report the count it was asked for", async () => {
    await call(conn.client, "create_entities", {
      entities: [{ name: "A", entityType: "thing", observations: ["x", "x"] }],
    });
    const result = await call(conn.client, "delete_observations", {
      deletions: [{ entityName: "A", observations: ["x"] }],
    });
    expect(result.isError).toBeUndefined();
    expect(textOf(result)).toBe("Observations deleted successfully");
    expect(await observationsOf("A")).toEqual([]);
  });

  it("still reports a skipped entity alongside a deduped one", async () => {
    const result = await call(conn.client, "create_entities", {
      entities: [
        { name: "A", entityType: "thing", observations: ["x", "x"] },
        { name: "A", entityType: "thing", observations: ["z"] },
      ],
    });
    expect(result.isError).toBeUndefined();
    expect(result.structuredContent).toEqual({
      entities: [{ name: "A", entityType: "thing", observations: ["x"] }],
      skipped: ["A"],
    });
  });
});
