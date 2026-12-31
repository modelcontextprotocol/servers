// Tests that search_nodes matches the Greek letter sigma whatever its form
// (#6042), driven through an SDK Client over an in-memory transport.
// Lowercasing turns a capital sigma into "ς" at the end of a word and "σ"
// elsewhere, so the query and the stored text can disagree on the form of the
// same letter. What must not change is pinned too: stored spelling, stored
// order, limit, plain ASCII, and that accents still count.
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import type { Client } from "@modelcontextprotocol/client";
import { call, connect, makeTempGraph } from "./helpers.js";
import type { Connection } from "./helpers.js";

const oslo = { name: "ΟΣΛΟ", entityType: "city", observations: [] };
const volos = { name: "ΒΟΛΟΣ", entityType: "city", observations: [] };
const byType = { name: "typed", entityType: "ΚΟΣΜΟΣ", observations: [] };
const byObservation = {
  name: "observed",
  entityType: "note",
  observations: ["unrelated", "ο κόσμος, ΦΩΣΤΗΡΑΣ"],
};

describe("search_nodes and the forms of sigma (#6042)", () => {
  let conn: Connection;
  let client: Client;
  let cleanup: () => Promise<void>;

  beforeEach(async () => {
    const graph = await makeTempGraph();
    cleanup = graph.cleanup;
    conn = await connect(graph.filePath);
    client = conn.client;
    await call(client, "create_entities", {
      entities: [oslo, volos, byType, byObservation],
    });
  });

  afterEach(async () => {
    await conn.close();
    await cleanup();
  });

  async function found(args: { query: string; limit?: number }) {
    const result = await call(client, "search_nodes", args);
    expect(result.isError).toBeFalsy();
    return result.structuredContent;
  }

  it.each([
    ["no limit", undefined, [oslo, volos]],
    ["limit 1", 1, [oslo]],
    ["limit 2", 2, [oslo, volos]],
  ])(
    "finds ΟΣ in ΟΣΛΟ and ΒΟΛΟΣ, in stored order: %s",
    async (_label, limit, entities) => {
      // Only the two cities, as in the report.
      await call(client, "delete_entities", {
        entityNames: [byType.name, byObservation.name],
      });
      expect(await found({ query: "ΟΣ", limit })).toEqual({
        entities,
        relations: [],
      });
    },
  );

  it.each(["ΛΟΣ", "λοσ", "λος"])(
    "matches a stored final sigma with the query %s",
    async (query) => {
      expect(await found({ query })).toEqual({
        entities: [volos],
        relations: [],
      });
    },
  );

  it.each(["ΟΣΛ", "οσλ", "οςλ"])(
    "matches a stored medial sigma with the query %s",
    async (query) => {
      expect(await found({ query })).toEqual({
        entities: [oslo],
        relations: [],
      });
    },
  );

  it.each(["ΚΟΣ", "κοσ", "κος"])(
    "matches an entity type with the query %s",
    async (query) => {
      expect(await found({ query })).toEqual({
        entities: [byType],
        relations: [],
      });
    },
  );

  it.each(["ΦΩΣ", "φωσ", "φως"])(
    "matches an observation with the query %s",
    async (query) => {
      expect(await found({ query })).toEqual({
        entities: [byObservation],
        relations: [],
      });
    },
  );

  it("still ignores case in ASCII, and still finds nothing for an absent query", async () => {
    expect(await found({ query: "CITY" })).toEqual({
      entities: [oslo, volos],
      relations: [],
    });
    // Latin letters, which only look like the stored ones.
    expect(await found({ query: "OSLO" })).toEqual({
      entities: [],
      relations: [],
    });
  });

  it("does not fold accents", async () => {
    expect(await found({ query: "κόσμος" })).toEqual({
      entities: [byObservation],
      relations: [],
    });
  });
});
