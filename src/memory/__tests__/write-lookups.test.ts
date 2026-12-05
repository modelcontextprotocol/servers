// Pins that the write methods' Set/Map lookups (#5693) behave exactly as the
// linear scans they replaced: same results, same order, same messages, same
// graph afterwards. A seeded run of random writes is checked step by step
// against a reference model that keeps the old scanning code, and targeted
// protocol-level cases cover what the indexes could plausibly get wrong:
// relation keys whose fields contain a separator, a hand-edited file holding
// two entities with one name (only the first was ever matched), and
// create_entities telling skipped from created by object identity.
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { promises as fs } from "fs";
import {
  KnowledgeGraphManager,
  type Entity,
  type KnowledgeGraph,
  type Relation,
} from "../index.js";
import { call, connect, makeTempGraph, type Connection } from "./helpers.js";

// The write methods as they were before #5693, over an in-memory graph.
class ScanningModel {
  constructor(public graph: KnowledgeGraph) {}

  createEntities(entities: Entity[]): Entity[] {
    const newEntities = entities.filter(
      (e, index) =>
        !this.graph.entities.some((x) => x.name === e.name) &&
        !entities.slice(0, index).some((earlier) => earlier.name === e.name),
    );
    this.graph.entities.push(...newEntities);
    return newEntities;
  }

  createRelations(relations: Relation[]): Relation[] {
    const names = new Set(this.graph.entities.map((e) => e.name));
    relations.forEach((r) => {
      if (!names.has(r.from)) {
        throw new Error(`Entity with name ${r.from} not found`);
      }
      if (!names.has(r.to)) {
        throw new Error(`Entity with name ${r.to} not found`);
      }
    });
    const same = (a: Relation, b: Relation) =>
      a.from === b.from && a.to === b.to && a.relationType === b.relationType;
    const newRelations = relations.filter(
      (r, index) =>
        !this.graph.relations.some((x) => same(x, r)) &&
        !relations.slice(0, index).some((earlier) => same(earlier, r)),
    );
    this.graph.relations.push(...newRelations);
    return newRelations;
  }

  addObservations(
    observations: { entityName: string; contents: string[] }[],
  ): { entityName: string; addedObservations: string[] }[] {
    return observations.map((o) => {
      const entity = this.graph.entities.find((e) => e.name === o.entityName);
      if (!entity) {
        throw new Error(`Entity with name ${o.entityName} not found`);
      }
      const newObservations = [...new Set(o.contents)].filter(
        (content) => !entity.observations.includes(content),
      );
      entity.observations.push(...newObservations);
      return { entityName: o.entityName, addedObservations: newObservations };
    });
  }

  deleteEntities(entityNames: string[]): {
    deleted: string[];
    notFound: string[];
  } {
    const present = new Set(this.graph.entities.map((e) => e.name));
    const deleted = entityNames.filter((name) => present.has(name));
    const notFound = entityNames.filter((name) => !present.has(name));
    this.graph.entities = this.graph.entities.filter(
      (e) => !entityNames.includes(e.name),
    );
    this.graph.relations = this.graph.relations.filter(
      (r) => !entityNames.includes(r.from) && !entityNames.includes(r.to),
    );
    return { deleted, notFound };
  }

  deleteObservations(
    deletions: { entityName: string; observations: string[] }[],
  ): { deletedCount: number; missingEntities: string[] } {
    let deletedCount = 0;
    const missingEntities: string[] = [];
    deletions.forEach((d) => {
      const entity = this.graph.entities.find((e) => e.name === d.entityName);
      if (entity) {
        const before = entity.observations.length;
        entity.observations = entity.observations.filter(
          (o) => !d.observations.includes(o),
        );
        deletedCount += before - entity.observations.length;
      } else {
        missingEntities.push(d.entityName);
      }
    });
    return { deletedCount, missingEntities };
  }

  deleteRelations(relations: Relation[]): { deletedCount: number } {
    const before = this.graph.relations.length;
    this.graph.relations = this.graph.relations.filter(
      (r) =>
        !relations.some(
          (d) =>
            r.from === d.from &&
            r.to === d.to &&
            r.relationType === d.relationType,
        ),
    );
    return { deletedCount: before - this.graph.relations.length };
  }
}

// mulberry32: a small seeded generator, so a failure replays exactly.
function seeded(seed: number): () => number {
  let a = seed;
  return () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

// A small pool, so repeats within a batch and against the graph are common.
// The separator-bearing names would collide under a joined-string key.
const NAMES = ["a", "b", "a|b", "b|c", "c", "a\u0000b", ""];
const TYPES = ["knows", "knows|a", "b"];
const OBSERVATIONS = ["o1", "o2", "o3", "o1|o2"];

type Outcome = { value: unknown } | { error: string };

async function outcome(run: () => unknown): Promise<Outcome> {
  try {
    return { value: await run() };
  } catch (error) {
    return { error: (error as Error).message };
  }
}

function jsonl(graph: KnowledgeGraph): string {
  return (
    [
      ...graph.entities.map((e) => JSON.stringify({ type: "entity", ...e })),
      ...graph.relations.map((r) => JSON.stringify({ type: "relation", ...r })),
    ].join("\n") + "\n"
  );
}

// A hand-edited starting graph: "a" appears twice, and one relation is stored
// twice, neither of which the tools themselves would ever write.
function startingGraph(): KnowledgeGraph {
  return {
    entities: [
      { name: "a", entityType: "first", observations: ["o1", "o1"] },
      { name: "b", entityType: "t", observations: [] },
      { name: "a", entityType: "second", observations: ["o2"] },
      { name: "a|b", entityType: "t", observations: ["o3"] },
    ],
    relations: [
      { from: "a", to: "b", relationType: "knows" },
      { from: "a", to: "b", relationType: "knows" },
      { from: "a|b", to: "b", relationType: "knows" },
    ],
  };
}

describe("write lookups (#5693)", () => {
  let tmp: Awaited<ReturnType<typeof makeTempGraph>>;

  beforeEach(async () => {
    tmp = await makeTempGraph();
  });

  afterEach(async () => {
    await tmp.cleanup();
  });

  it("matches the scanning implementation over a seeded run of writes", async () => {
    await fs.writeFile(tmp.filePath, jsonl(startingGraph()));
    const manager = new KnowledgeGraphManager(tmp.filePath);
    const model = new ScanningModel(startingGraph());
    const random = seeded(5693);
    const pick = <T>(items: T[]): T =>
      items[Math.floor(random() * items.length)];
    const some = <T>(make: () => T): T[] =>
      Array.from({ length: Math.floor(random() * 5) }, make);
    // Distinct items only, where a repeat within one request is what #5653
    // and #5655 change: this test pins the lookups, not those behaviors.
    const distinct = <T>(make: () => T): T[] => {
      const items = some(make);
      return items.filter(
        (item, i) =>
          items.findIndex(
            (other) => JSON.stringify(other) === JSON.stringify(item),
          ) === i,
      );
    };
    const relation = (): Relation => ({
      from: pick(NAMES),
      to: pick(NAMES),
      relationType: pick(TYPES),
    });

    // What the run reached, so a change to the generator cannot quietly turn
    // it into 300 no-ops.
    const reached = new Set<string>();
    for (let step = 0; step < 300; step++) {
      const op = Math.floor(random() * 6);
      // A call that throws saves nothing, so the model rolls back with it.
      const snapshot = structuredClone(model.graph);
      let ours: Outcome;
      let theirs: Outcome;
      if (op === 0) {
        const batch = some(() => ({
          name: pick(NAMES),
          entityType: pick(TYPES),
          observations: distinct(() => pick(OBSERVATIONS)),
        }));
        const created = await manager.createEntities(batch);
        // The result holds the requested objects themselves, in order.
        for (const e of created) {
          expect(batch).toContain(e);
        }
        ours = { value: created };
        theirs = await outcome(() =>
          model.createEntities(structuredClone(batch)),
        );
      } else if (op === 1) {
        // Repeats are kept here: skipping them is the dedup under test.
        const batch = some(relation);
        ours = await outcome(() => manager.createRelations(batch));
        theirs = await outcome(() =>
          model.createRelations(structuredClone(batch)),
        );
      } else if (op === 2) {
        const batch = some(() => ({
          entityName: pick(NAMES),
          contents: some(() => pick(OBSERVATIONS)),
        }));
        ours = await outcome(() => manager.addObservations(batch));
        theirs = await outcome(() =>
          model.addObservations(structuredClone(batch)),
        );
      } else if (op === 3) {
        // Rarely, so the graph does not empty out early.
        const batch = random() < 0.3 ? distinct(() => pick(NAMES)) : [];
        ours = await outcome(() => manager.deleteEntities(batch));
        theirs = await outcome(() =>
          model.deleteEntities(structuredClone(batch)),
        );
      } else if (op === 4) {
        const batch = some(() => ({
          entityName: pick(NAMES),
          observations: distinct(() => pick(OBSERVATIONS)),
        }));
        ours = await outcome(() => manager.deleteObservations(batch));
        theirs = await outcome(() =>
          model.deleteObservations(structuredClone(batch)),
        );
      } else {
        const batch = distinct(relation);
        ours = await outcome(() => manager.deleteRelations(batch));
        theirs = await outcome(() =>
          model.deleteRelations(structuredClone(batch)),
        );
      }
      if ("error" in theirs) {
        model.graph = snapshot;
        reached.add(`${op}:error`);
      } else if (JSON.stringify(model.graph) !== JSON.stringify(snapshot)) {
        reached.add(`${op}:changed`);
      }
      expect(ours, `step ${step}, op ${op}`).toEqual(theirs);
      expect(await manager.readGraph(), `step ${step}, op ${op}`).toEqual(
        model.graph,
      );
    }
    expect([...reached].sort()).toEqual([
      "0:changed",
      "1:changed",
      "1:error",
      "2:changed",
      "2:error",
      "3:changed",
      "4:changed",
      "5:changed",
    ]);
  });

  describe("over the protocol", () => {
    let conn: Connection;

    beforeEach(async () => {
      await fs.writeFile(tmp.filePath, jsonl(startingGraph()));
      conn = await connect(tmp.filePath);
    });

    afterEach(async () => {
      await conn.close();
    });

    async function graph(): Promise<unknown> {
      return (await call(conn.client, "read_graph")).structuredContent;
    }

    it("keeps relations whose fields contain a separator apart", async () => {
      await call(conn.client, "create_entities", {
        entities: [
          { name: "b|c", entityType: "t", observations: [] },
          { name: "c", entityType: "t", observations: [] },
        ],
      });
      // Joined with "|", the second would read as a repeat of the first.
      const created = await call(conn.client, "create_relations", {
        relations: [
          { from: "a|b", to: "c", relationType: "knows" },
          { from: "a", to: "b|c", relationType: "knows" },
          { from: "a|b", to: "c", relationType: "knows" },
        ],
      });
      // toMatchObject, not toEqual: whether the repeat is also reported as
      // skipped is create_relations' reporting (#5654), not this lookup.
      expect(created.structuredContent).toMatchObject({
        relations: [
          { from: "a|b", to: "c", relationType: "knows" },
          { from: "a", to: "b|c", relationType: "knows" },
        ],
      });

      const deleted = await call(conn.client, "delete_relations", {
        relations: [{ from: "a", to: "b|c", relationType: "knows" }],
      });
      expect(deleted.isError).toBeFalsy();
      expect(await graph()).toMatchObject({
        relations: [
          { from: "a", to: "b", relationType: "knows" },
          { from: "a", to: "b", relationType: "knows" },
          { from: "a|b", to: "b", relationType: "knows" },
          { from: "a|b", to: "c", relationType: "knows" },
        ],
      });
    });

    it("deletes every stored copy of a relation, in stored order", async () => {
      await call(conn.client, "delete_relations", {
        relations: [{ from: "a", to: "b", relationType: "knows" }],
      });
      expect(await graph()).toMatchObject({
        relations: [{ from: "a|b", to: "b", relationType: "knows" }],
      });
    });

    it("adds and deletes observations on the first of two same-named entities", async () => {
      await call(conn.client, "add_observations", {
        observations: [
          { entityName: "a", contents: ["o2", "o1"] },
          // A second entry for the same entity sees what the first added.
          { entityName: "a", contents: ["o2", "o3"] },
        ],
      });
      expect(await graph()).toMatchObject({
        entities: [
          {
            name: "a",
            entityType: "first",
            observations: ["o1", "o1", "o2", "o3"],
          },
          { name: "b" },
          { name: "a", entityType: "second", observations: ["o2"] },
          { name: "a|b" },
        ],
      });

      await call(conn.client, "delete_observations", {
        deletions: [{ entityName: "a", observations: ["o1", "o3"] }],
      });
      expect(await graph()).toMatchObject({
        entities: [
          { name: "a", entityType: "first", observations: ["o2"] },
          { name: "b" },
          { name: "a", entityType: "second", observations: ["o2"] },
          { name: "a|b" },
        ],
      });
    });

    it("deletes every same-named entity and every relation touching one", async () => {
      await call(conn.client, "delete_entities", { entityNames: ["a"] });
      expect(await graph()).toEqual({
        entities: [
          { name: "b", entityType: "t", observations: [] },
          { name: "a|b", entityType: "t", observations: ["o3"] },
        ],
        relations: [{ from: "a|b", to: "b", relationType: "knows" }],
      });
    });

    it("reports stored names and in-batch repeats as skipped, in request order", async () => {
      const result = await call(conn.client, "create_entities", {
        entities: [
          { name: "c", entityType: "t", observations: ["kept"] },
          { name: "a", entityType: "t", observations: ["dropped"] },
          { name: "c", entityType: "t", observations: ["dropped"] },
          { name: "d", entityType: "t", observations: [] },
        ],
      });
      expect(result.structuredContent).toEqual({
        entities: [
          { name: "c", entityType: "t", observations: ["kept"] },
          { name: "d", entityType: "t", observations: [] },
        ],
        skipped: ["a", "c"],
      });
    });
  });
});
