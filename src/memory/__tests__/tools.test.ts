// Characterization tests for the memory server's nine tools, driven through
// an SDK Client over an in-memory transport (#4854). They pin what a client
// sees today: the advertised tool list, each tool's text and
// structured results, and the error results. A test that pins a known bug
// cites its issue, so the PR that fixes it has a test to change.
import { promises as fs } from "fs";
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import type { Client } from "@modelcontextprotocol/client";
import { call, connect, makeTempGraph, textOf } from "./helpers.js";
import type { Connection } from "./helpers.js";

const JSON_SCHEMA_2020_12 = "https://json-schema.org/draft/2020-12/schema";

// JSON Schema fragments as the SDK emits them. Output schemas close every
// object with additionalProperties: false; input schemas leave them open.
function entityItem(closed: boolean) {
  return {
    type: "object",
    properties: {
      name: { type: "string", description: "The name of the entity" },
      entityType: { type: "string", description: "The type of the entity" },
      observations: {
        type: "array",
        items: { type: "string" },
        description:
          "An array of observation contents associated with the entity",
      },
    },
    required: ["name", "entityType", "observations"],
    ...(closed ? { additionalProperties: false } : {}),
  };
}

function relationItem(closed: boolean) {
  return {
    type: "object",
    properties: {
      from: {
        type: "string",
        description: "The name of the entity where the relation starts",
      },
      to: {
        type: "string",
        description: "The name of the entity where the relation ends",
      },
      relationType: { type: "string", description: "The type of the relation" },
    },
    required: ["from", "to", "relationType"],
    ...(closed ? { additionalProperties: false } : {}),
  };
}

const graphOutputSchema = {
  type: "object",
  properties: {
    entities: { type: "array", items: entityItem(true) },
    relations: { type: "array", items: relationItem(true) },
  },
  required: ["entities", "relations"],
  $schema: JSON_SCHEMA_2020_12,
  additionalProperties: false,
};

// The read tools' output (#3953): an entity may also carry observationCount.
const readGraphOutputSchema = {
  ...graphOutputSchema,
  properties: {
    ...graphOutputSchema.properties,
    entities: {
      type: "array",
      items: {
        ...entityItem(true),
        properties: {
          ...entityItem(true).properties,
          observationCount: {
            type: "integer",
            minimum: 0,
            maximum: Number.MAX_SAFE_INTEGER,
            description:
              "How many observations the entity holds in total; present only when observationLimit was given",
          },
        },
      },
    },
  },
};

// The observationLimit input every read tool takes (#3953).
const observationLimitInput = {
  type: "integer",
  minimum: 0,
  maximum: Number.MAX_SAFE_INTEGER,
  description:
    "Return at most this many observations per entity (the first ones, in the order they were added) and add each entity's total as observationCount. Use 0 for names, types and counts only: a cheap overview of a large graph, after which open_nodes reads the entities you need in full. Omit to return every observation.",
};

const statusOutputSchema = {
  type: "object",
  properties: { success: { type: "boolean" }, message: { type: "string" } },
  required: ["success", "message"],
  $schema: JSON_SCHEMA_2020_12,
  additionalProperties: false,
};

// create_entities, create_relations and add_observations skip what is already
// stored, so repeating a call with the same arguments changes nothing (#5153).
const writeAnnotations = {
  readOnlyHint: false,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: false,
};
const deleteAnnotations = {
  readOnlyHint: false,
  destructiveHint: true,
  idempotentHint: true,
  openWorldHint: false,
};
const readAnnotations = {
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: false,
};
// SDK 1.x advertised `execution: { taskSupport: "forbidden" }` on every tool;
// SDK v2 removed the experimental tasks layer and no longer sends it. Part 5
// (#4852) decides what a tool advertises under the tasks extension.
const execution = undefined;

const expectedTools = [
  {
    name: "create_entities",
    title: "Create Entities",
    description:
      "Create multiple new entities in the knowledge graph. An entity whose name already exists, or repeats an earlier entity in the same call, is skipped and its observations are not added; the result lists the skipped names in `skipped`. Use add_observations to add observations to an existing entity.",
    inputSchema: {
      type: "object",
      properties: {
        entities: {
          type: "array",
          items: entityItem(false),
          description:
            "The entities to create, each with a name unique in the graph",
        },
      },
      required: ["entities"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: {
      type: "object",
      properties: {
        entities: { type: "array", items: entityItem(true) },
        skipped: { type: "array", items: { type: "string" } },
      },
      required: ["entities"],
      $schema: JSON_SCHEMA_2020_12,
      additionalProperties: false,
    },
    annotations: writeAnnotations,
    execution,
  },
  {
    name: "create_relations",
    title: "Create Relations",
    description:
      "Create multiple new relations between entities in the knowledge graph. Relations should be in active voice. A relation already in the graph, or that repeats an earlier relation in the same call, is skipped; the result lists the skipped relations in `skipped`.",
    inputSchema: {
      type: "object",
      properties: {
        relations: {
          type: "array",
          items: relationItem(false),
          description:
            "The relations to create. Both ends must name existing entities; a relation already in the graph is not added again",
        },
      },
      required: ["relations"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: {
      type: "object",
      properties: {
        relations: { type: "array", items: relationItem(true) },
        skipped: { type: "array", items: relationItem(true) },
      },
      required: ["relations"],
      $schema: JSON_SCHEMA_2020_12,
      additionalProperties: false,
    },
    annotations: writeAnnotations,
    execution,
  },
  {
    name: "add_observations",
    title: "Add Observations",
    description:
      "Add new observations to existing entities in the knowledge graph. If any entity named in the call does not exist, the whole call fails and nothing in it is saved, not even the observations for entities that do exist.",
    inputSchema: {
      type: "object",
      properties: {
        observations: {
          type: "array",
          description:
            "The observations to add, grouped by entity. Each entity must already exist; an observation it already has is not added again",
          items: {
            type: "object",
            properties: {
              entityName: {
                type: "string",
                description:
                  "The name of the entity to add the observations to",
              },
              contents: {
                type: "array",
                items: { type: "string" },
                description: "An array of observation contents to add",
              },
            },
            required: ["entityName", "contents"],
          },
        },
      },
      required: ["observations"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: {
      type: "object",
      properties: {
        results: {
          type: "array",
          items: {
            type: "object",
            properties: {
              entityName: { type: "string" },
              addedObservations: { type: "array", items: { type: "string" } },
            },
            required: ["entityName", "addedObservations"],
            additionalProperties: false,
          },
        },
      },
      required: ["results"],
      $schema: JSON_SCHEMA_2020_12,
      additionalProperties: false,
    },
    annotations: writeAnnotations,
    execution,
  },
  {
    name: "delete_entities",
    title: "Delete Entities",
    description:
      "Delete whole entities from the knowledge graph, together with every relation that points to or from them and all their observations. Use it only to remove an entity entirely; to remove a link between two entities and keep both, use delete_relations, and to remove facts from an entity, use delete_observations. Cannot be undone.",
    inputSchema: {
      type: "object",
      properties: {
        entityNames: {
          type: "array",
          items: { type: "string" },
          description: "An array of entity names to delete",
        },
      },
      required: ["entityNames"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: statusOutputSchema,
    annotations: deleteAnnotations,
    execution,
  },
  {
    name: "delete_observations",
    title: "Delete Observations",
    description:
      "Delete specific observations from entities in the knowledge graph",
    inputSchema: {
      type: "object",
      properties: {
        deletions: {
          type: "array",
          description:
            "The observations to delete, grouped by entity, each matched by its exact text",
          items: {
            type: "object",
            properties: {
              entityName: {
                type: "string",
                description:
                  "The name of the entity containing the observations",
              },
              observations: {
                type: "array",
                items: { type: "string" },
                description: "An array of observations to delete",
              },
            },
            required: ["entityName", "observations"],
          },
        },
      },
      required: ["deletions"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: statusOutputSchema,
    annotations: deleteAnnotations,
    execution,
  },
  {
    name: "delete_relations",
    title: "Delete Relations",
    description:
      "Delete specific relations (from, to, relationType) from the knowledge graph and keep the entities they connect. Each relation must match an existing one exactly on all three fields; if unsure, call open_nodes (or search_nodes) first to read the stored relationType. Use it to remove a link between two entities; to remove an entity itself, use delete_entities. Cannot be undone.",
    inputSchema: {
      type: "object",
      properties: {
        relations: {
          type: "array",
          items: relationItem(false),
          description: "An array of relations to delete",
        },
      },
      required: ["relations"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: statusOutputSchema,
    annotations: deleteAnnotations,
    execution,
  },
  {
    name: "read_graph",
    title: "Read Graph",
    description:
      "Read the knowledge graph. Without options it returns every entity, observation and relation, so the result grows with the graph. Pass entityTypes to filter by type, or observationLimit: 0 for a cheap overview (counts instead of observations) to follow with open_nodes. Prefer search_nodes to find entities by keyword and open_nodes to read entities whose names you know.",
    inputSchema: {
      type: "object",
      properties: {
        entityTypes: {
          type: "array",
          items: { type: "string" },
          minItems: 1,
          description:
            "Return only entities whose entityType is one of these (exact match), and only the relations that touch one of them. Omit to return every entity.",
        },
        observationLimit: observationLimitInput,
      },
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: readGraphOutputSchema,
    annotations: readAnnotations,
    execution,
  },
  {
    name: "search_nodes",
    title: "Search Nodes",
    description:
      "Search the knowledge graph for entities whose name, type or observations contain the query (case-insensitive). Use this when you have a keyword, a topic or part of a name but not the exact entity names. Prefer open_nodes when you already know the exact names, and use read_graph only when you need the whole graph. Returns the matching entities and every relation that touches one of them.",
    inputSchema: {
      type: "object",
      properties: {
        query: {
          type: "string",
          maxLength: 2048,
          description:
            "The search query to match against entity names, types, and observation content",
        },
        limit: {
          type: "integer",
          minimum: 1,
          maximum: Number.MAX_SAFE_INTEGER,
          description:
            "Return at most this many matching entities (the first matches, in stored order), with the relations that touch them. Omit to return every match.",
        },
        observationLimit: observationLimitInput,
      },
      required: ["query"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: readGraphOutputSchema,
    annotations: readAnnotations,
    execution,
  },
  {
    name: "open_nodes",
    title: "Open Nodes",
    description:
      "Retrieve specific entities by their exact names, with every relation that touches one of them. Use this when you already know the names (from the conversation, or from an earlier search_nodes or read_graph result); it is the cheapest way to read entities you can name. Prefer search_nodes when you only have a keyword or part of a name. Names that do not exist are skipped.",
    inputSchema: {
      type: "object",
      properties: {
        names: {
          type: "array",
          items: { type: "string" },
          description: "An array of entity names to retrieve",
        },
        observationLimit: observationLimitInput,
      },
      required: ["names"],
      $schema: JSON_SCHEMA_2020_12,
    },
    outputSchema: readGraphOutputSchema,
    annotations: readAnnotations,
    execution,
  },
];

const alice = {
  name: "Alice",
  entityType: "person",
  observations: ["works at Acme Corp", "likes tea"],
};
const bob = {
  name: "Bob",
  entityType: "person",
  observations: ["likes programming"],
};
const acme = {
  name: "Acme Corp",
  entityType: "organization",
  observations: ["makes anvils"],
};
const aliceKnowsBob = { from: "Alice", to: "Bob", relationType: "knows" };
const aliceWorksAtAcme = {
  from: "Alice",
  to: "Acme Corp",
  relationType: "works_at",
};

describe("memory tools over the protocol", () => {
  let conn: Connection;
  let client: Client;
  let cleanup: () => Promise<void>;
  let filePath: string;

  beforeEach(async () => {
    const graph = await makeTempGraph();
    cleanup = graph.cleanup;
    filePath = graph.filePath;
    conn = await connect(graph.filePath);
    client = conn.client;
  });

  afterEach(async () => {
    await conn.close();
    await cleanup();
  });

  // Seed the graph with Alice, Bob and Acme Corp and two relations.
  async function seed() {
    await call(client, "create_entities", { entities: [alice, bob, acme] });
    await call(client, "create_relations", {
      relations: [aliceKnowsBob, aliceWorksAtAcme],
    });
  }

  async function readGraph() {
    return (await call(client, "read_graph")).structuredContent;
  }

  // Write the graph file directly, one JSON record per line, for stored
  // states the tools themselves do not produce (duplicate records, say).
  async function writeGraphFile(records: object[]) {
    await fs.writeFile(
      filePath,
      records.map((r) => JSON.stringify(r)).join("\n") + "\n",
    );
  }

  // The result every delete tool returns: the message as text and as
  // structured content.
  function deleteResult(message: string) {
    return {
      content: [{ type: "text", text: message }],
      structuredContent: { success: true, message },
    };
  }

  describe("server identity and tool list", () => {
    it("reports its name, the package version and its capabilities", async () => {
      expect(client.getServerVersion()).toEqual({
        name: "memory-server",
        version: expect.stringMatching(/^\d+\.\d+\.\d+/),
      });
      expect(client.getServerCapabilities()).toEqual({
        resources: { subscribe: true, listChanged: true },
        tools: { listChanged: true },
      });
      expect(client.getInstructions()).toBeUndefined();
    });

    it("lists the nine tools with their schemas and annotations", async () => {
      const { tools } = await client.listTools();
      expect(tools).toEqual(expectedTools);
    });

    // The idempotentHint the three write tools declare: a repeat of the same
    // call leaves the graph as the first call left it (#5153).
    it("changes nothing when a write tool is repeated with the same arguments (#5153)", async () => {
      const calls: [string, Record<string, unknown>][] = [
        ["create_entities", { entities: [alice, bob] }],
        ["create_relations", { relations: [aliceKnowsBob] }],
        [
          "add_observations",
          { observations: [{ entityName: "Bob", contents: ["plays chess"] }] },
        ],
      ];
      for (const [name, args] of calls) {
        expect((await call(client, name, args)).isError).toBeUndefined();
      }
      // Compare around each repeat on its own, so a later repeat cannot mask
      // a change an earlier one made.
      for (const [name, args] of calls) {
        const before = await readGraph();
        const repeat = await call(client, name, args);
        expect(repeat.isError).toBeUndefined();
        expect(await readGraph()).toEqual(before);
      }
    });

    it("offers no prompts", async () => {
      // A raw request: SDK v2's listPrompts() answers an empty list without
      // asking a server that does not advertise prompts.
      await expect(
        client.request({ method: "prompts/list", params: {} }),
      ).rejects.toThrow(/Method not found/);
    });

    it("rejects an unknown tool with -32602", async () => {
      await expect(call(client, "no_such_tool")).rejects.toMatchObject({
        code: -32602,
        message: "Tool no_such_tool not found",
      });
    });
  });

  describe("create_entities", () => {
    it("returns the created entities as text and structured content", async () => {
      const result = await call(client, "create_entities", {
        entities: [alice, bob],
      });
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({ entities: [alice, bob] });
      expect(textOf(result)).toBe(JSON.stringify([alice, bob], null, 2));
      expect(await readGraph()).toEqual({
        entities: [alice, bob],
        relations: [],
      });
    });

    it("accepts an empty batch", async () => {
      const result = await call(client, "create_entities", { entities: [] });
      expect(result.structuredContent).toEqual({ entities: [] });
      expect(textOf(result)).toBe("[]");
    });

    it("keeps the first of two same-named entities in one batch and reports the second as skipped (#4887)", async () => {
      const second = { ...alice, entityType: "robot", observations: ["beeps"] };
      const result = await call(client, "create_entities", {
        entities: [alice, second],
      });
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({
        entities: [alice],
        skipped: ["Alice"],
      });
      expect(result.content).toEqual([
        { type: "text", text: JSON.stringify([alice], null, 2) },
        {
          type: "text",
          text: "Skipped 1 entity that already exists: Alice. Its observations were not added; use add_observations for existing entities.",
        },
      ]);
      expect(await readGraph()).toEqual({ entities: [alice], relations: [] });
    });

    // #4887: create_entities still ignores an entity whose name already
    // exists, as documented, but now reports it as skipped so the caller
    // knows its observations were not stored.
    it("reports an entity that already exists as skipped (#4887)", async () => {
      await call(client, "create_entities", {
        entities: [
          {
            name: "Alice",
            entityType: "person",
            observations: ["Works at Acme"],
          },
        ],
      });

      const result = await call(client, "create_entities", {
        entities: [
          {
            name: "Alice",
            entityType: "person",
            observations: ["Allergic to penicillin"],
          },
          bob,
        ],
      });

      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({
        entities: [bob],
        skipped: ["Alice"],
      });
      expect(result.content).toEqual([
        { type: "text", text: JSON.stringify([bob], null, 2) },
        {
          type: "text",
          text: "Skipped 1 entity that already exists: Alice. Its observations were not added; use add_observations for existing entities.",
        },
      ]);
      const opened = await call(client, "open_nodes", { names: ["Alice"] });
      expect(opened.structuredContent).toEqual({
        entities: [
          {
            name: "Alice",
            entityType: "person",
            observations: ["Works at Acme"],
          },
        ],
        relations: [],
      });
    });

    it("rejects a call with no entities argument", async () => {
      const result = await call(client, "create_entities", {});
      expect(result).toEqual({
        content: [
          {
            type: "text",
            text: "Input validation error: Invalid arguments for tool create_entities: entities: Invalid input: expected array, received undefined",
          },
        ],
        isError: true,
      });
    });

    it("rejects an entity missing its observations", async () => {
      const result = await call(client, "create_entities", {
        entities: [{ name: "Alice", entityType: "person" }],
      });
      expect(result.isError).toBe(true);
      expect(textOf(result)).toMatch(/Input validation error/);
      expect(await readGraph()).toEqual({ entities: [], relations: [] });
    });

    it("keeps every entity when many calls run concurrently", async () => {
      const names = Array.from({ length: 20 }, (_, i) => `entity-${i}`);
      await Promise.all(
        names.map((name) =>
          call(client, "create_entities", {
            entities: [{ name, entityType: "thing", observations: [] }],
          }),
        ),
      );
      const graph = (await readGraph()) as { entities: { name: string }[] };
      expect(graph.entities.map((e) => e.name).sort()).toEqual(
        [...names].sort(),
      );
    });
  });

  describe("create_relations", () => {
    beforeEach(async () => {
      await call(client, "create_entities", { entities: [alice, bob, acme] });
    });

    it("returns the created relations as text and structured content", async () => {
      const result = await call(client, "create_relations", {
        relations: [aliceKnowsBob, aliceWorksAtAcme],
      });
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({
        relations: [aliceKnowsBob, aliceWorksAtAcme],
      });
      expect(textOf(result)).toBe(
        JSON.stringify([aliceKnowsBob, aliceWorksAtAcme], null, 2),
      );
    });

    it("skips relations that already exist or repeat within the batch, and reports them (#5654)", async () => {
      await call(client, "create_relations", { relations: [aliceKnowsBob] });
      const result = await call(client, "create_relations", {
        relations: [aliceKnowsBob, aliceWorksAtAcme, aliceWorksAtAcme],
      });
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({
        relations: [aliceWorksAtAcme],
        skipped: [aliceKnowsBob, aliceWorksAtAcme],
      });
      expect(result.content).toEqual([
        { type: "text", text: JSON.stringify([aliceWorksAtAcme], null, 2) },
        {
          type: "text",
          text: `Skipped 2 relations that already exist: Alice -[${aliceKnowsBob.relationType}]-> Bob, Alice -[${aliceWorksAtAcme.relationType}]-> ${aliceWorksAtAcme.to}. They are already in the graph, so nothing was added for them.`,
        },
      ]);
      expect(await readGraph()).toEqual({
        entities: [alice, bob, acme],
        relations: [aliceKnowsBob, aliceWorksAtAcme],
      });
    });

    it("reports a repeated call's relation as skipped rather than returning a bare empty list (#5654)", async () => {
      await call(client, "create_relations", { relations: [aliceKnowsBob] });
      const result = await call(client, "create_relations", {
        relations: [aliceKnowsBob],
      });
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({
        relations: [],
        skipped: [aliceKnowsBob],
      });
      expect(result.content).toEqual([
        { type: "text", text: "[]" },
        {
          type: "text",
          text: `Skipped 1 relation that already exists: Alice -[${aliceKnowsBob.relationType}]-> Bob. It is already in the graph, so nothing was added for it.`,
        },
      ]);
      expect(await readGraph()).toEqual({
        entities: [alice, bob, acme],
        relations: [aliceKnowsBob],
      });
    });

    it("treats a different relation type between the same pair as new", async () => {
      const aliceManagesBob = { ...aliceKnowsBob, relationType: "manages" };
      await call(client, "create_relations", { relations: [aliceKnowsBob] });
      const result = await call(client, "create_relations", {
        relations: [aliceManagesBob],
      });
      expect(result.structuredContent).toEqual({
        relations: [aliceManagesBob],
      });
    });

    it("fails the whole batch when a source entity is missing", async () => {
      const result = await call(client, "create_relations", {
        relations: [
          aliceKnowsBob,
          { from: "Zed", to: "Bob", relationType: "x" },
        ],
      });
      expect(result).toEqual({
        content: [{ type: "text", text: "Entity with name Zed not found" }],
        isError: true,
      });
      expect(await readGraph()).toEqual({
        entities: [alice, bob, acme],
        relations: [],
      });
    });

    it("fails the whole batch when a target entity is missing", async () => {
      const result = await call(client, "create_relations", {
        relations: [{ from: "Alice", to: "Zed", relationType: "x" }],
      });
      expect(result).toEqual({
        content: [{ type: "text", text: "Entity with name Zed not found" }],
        isError: true,
      });
    });
  });

  describe("add_observations", () => {
    beforeEach(async () => {
      await call(client, "create_entities", { entities: [alice, bob] });
    });

    it("adds only observations the entity does not already have", async () => {
      const result = await call(client, "add_observations", {
        observations: [
          { entityName: "Alice", contents: ["likes tea", "plays chess"] },
          { entityName: "Bob", contents: ["likes programming"] },
        ],
      });
      const expected = [
        { entityName: "Alice", addedObservations: ["plays chess"] },
        { entityName: "Bob", addedObservations: [] },
      ];
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({ results: expected });
      expect(textOf(result)).toBe(JSON.stringify(expected, null, 2));
      expect(await readGraph()).toEqual({
        entities: [
          { ...alice, observations: [...alice.observations, "plays chess"] },
          bob,
        ],
        relations: [],
      });
    });

    it("fails the whole batch, saving nothing, when an entity is missing", async () => {
      const result = await call(client, "add_observations", {
        observations: [
          { entityName: "Alice", contents: ["plays chess"] },
          { entityName: "Zed", contents: ["unknown"] },
        ],
      });
      expect(result).toEqual({
        content: [{ type: "text", text: "Entity with name Zed not found" }],
        isError: true,
      });
      expect(await readGraph()).toEqual({
        entities: [alice, bob],
        relations: [],
      });
    });

    // Otherwise a model reads the refusal as covering only the missing entity,
    // and never resends the observations for the others (#5864).
    it("says in its description that a missing entity fails the whole call", async () => {
      const { tools } = await client.listTools();
      const tool = tools.find((t) => t.name === "add_observations");
      expect(tool?.description).toContain(
        "If any entity named in the call does not exist, the whole call fails and nothing in it is saved",
      );
    });

    it("stores and reports an observation repeated in one call once", async () => {
      const result = await call(client, "add_observations", {
        observations: [
          { entityName: "Alice", contents: ["plays chess", "plays chess"] },
        ],
      });
      const expected = [
        { entityName: "Alice", addedObservations: ["plays chess"] },
      ];
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({ results: expected });
      expect(await readGraph()).toEqual({
        entities: [
          { ...alice, observations: [...alice.observations, "plays chess"] },
          bob,
        ],
        relations: [],
      });
    });
  });

  describe("delete_entities", () => {
    beforeEach(seed);

    it("deletes the entities and every relation that touches them", async () => {
      const result = await call(client, "delete_entities", {
        entityNames: ["Alice"],
      });
      const message = "Entities deleted successfully";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
      expect(await readGraph()).toEqual({
        entities: [bob, acme],
        relations: [],
      });
    });

    it("names the entities it did not find, still reporting success", async () => {
      const result = await call(client, "delete_entities", {
        entityNames: ["Bob", "Zed", "Yan"],
      });
      const message = "Deleted 1 of 3 entities. Not found: Zed, Yan";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
      expect(await readGraph()).toEqual({
        entities: [alice, acme],
        relations: [aliceWorksAtAcme],
      });
    });

    // #5836: a repeated name asks for the same entity, so it is one item.
    it.each([
      [["Bob", "Bob"], "Entities deleted successfully"],
      [["Bob", "Bob", "Zed"], "Deleted 1 of 2 entities. Not found: Zed"],
      [["Zed", "Zed"], "Deleted 0 of 1 entities. Not found: Zed"],
      [
        ["Zed", "Bob", "Yan", "Zed", "Bob"],
        "Deleted 1 of 3 entities. Not found: Zed, Yan",
      ],
    ])("counts each distinct name in %j once", async (entityNames, message) => {
      const result = await call(client, "delete_entities", { entityNames });
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
    });
  });

  describe("delete_entities when nothing matches", () => {
    beforeEach(seed);

    it("reports nothing deleted and leaves the graph unchanged", async () => {
      const result = await call(client, "delete_entities", {
        entityNames: ["Nobody"],
      });
      const message = "Deleted 0 of 1 entities. Not found: Nobody";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
      expect(await readGraph()).toEqual({
        entities: [alice, bob, acme],
        relations: [aliceKnowsBob, aliceWorksAtAcme],
      });
    });
  });

  describe("delete_observations", () => {
    beforeEach(seed);

    it("reports success when every requested observation was removed", async () => {
      const result = await call(client, "delete_observations", {
        deletions: [{ entityName: "Alice", observations: ["likes tea"] }],
      });
      const message = "Observations deleted successfully";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
      expect(await call(client, "open_nodes", { names: ["Alice"] })).toEqual(
        expect.objectContaining({
          structuredContent: {
            entities: [{ ...alice, observations: ["works at Acme Corp"] }],
            relations: [aliceKnowsBob, aliceWorksAtAcme],
          },
        }),
      );
    });

    it("counts observations that were not there", async () => {
      const result = await call(client, "delete_observations", {
        deletions: [
          { entityName: "Alice", observations: ["likes tea", "never said"] },
        ],
      });
      const message = "Deleted 1 of 2 observations.";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
    });

    it("names entities that do not exist", async () => {
      const result = await call(client, "delete_observations", {
        deletions: [
          { entityName: "Bob", observations: ["likes programming"] },
          { entityName: "Zed", observations: ["a", "b"] },
        ],
      });
      const message = "Deleted 1 of 3 observations. Entities not found: Zed";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
    });

    // #5655: a repeated request item matches the same stored observation, so
    // it is one item, not a miss.
    it("counts an observation repeated in one entry once", async () => {
      const result = await call(client, "delete_observations", {
        deletions: [
          { entityName: "Alice", observations: ["likes tea", "likes tea"] },
        ],
      });
      expect(result).toEqual(deleteResult("Observations deleted successfully"));
      expect(await call(client, "open_nodes", { names: ["Alice"] })).toEqual(
        expect.objectContaining({
          structuredContent: {
            entities: [{ ...alice, observations: ["works at Acme Corp"] }],
            relations: [aliceKnowsBob, aliceWorksAtAcme],
          },
        }),
      );
    });

    it("counts an observation repeated across entries for one entity once", async () => {
      const result = await call(client, "delete_observations", {
        deletions: [
          { entityName: "Alice", observations: ["likes tea"] },
          { entityName: "Alice", observations: ["likes tea"] },
        ],
      });
      expect(result).toEqual(deleteResult("Observations deleted successfully"));
    });

    it("counts a repeated observation once next to one that is not there", async () => {
      const result = await call(client, "delete_observations", {
        deletions: [
          {
            entityName: "Alice",
            observations: ["likes tea", "likes tea", "never said"],
          },
        ],
      });
      expect(result).toEqual(deleteResult("Deleted 1 of 2 observations."));
    });

    it("counts a requested observation stored twice once", async () => {
      await writeGraphFile([
        {
          type: "entity",
          name: "Alice",
          entityType: "person",
          observations: ["likes tea", "likes tea", "works at Acme Corp"],
        },
      ]);
      expect(
        await call(client, "delete_observations", {
          deletions: [
            { entityName: "Alice", observations: ["likes tea", "never said"] },
          ],
        }),
      ).toEqual(deleteResult("Deleted 1 of 2 observations."));
      expect(await readGraph()).toEqual({
        entities: [{ ...alice, observations: ["works at Acme Corp"] }],
        relations: [],
      });
    });
  });

  describe("delete_relations", () => {
    beforeEach(seed);

    it("reports success when every requested relation was removed", async () => {
      const result = await call(client, "delete_relations", {
        relations: [aliceKnowsBob],
      });
      const message = "Relations deleted successfully";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
      expect(await readGraph()).toEqual({
        entities: [alice, bob, acme],
        relations: [aliceWorksAtAcme],
      });
    });

    it("deletes nothing when only the relation type differs", async () => {
      const result = await call(client, "delete_relations", {
        relations: [{ ...aliceKnowsBob, relationType: "manages" }],
      });
      const message = "Deleted 0 of 1 relations. The rest matched nothing.";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
      expect(await readGraph()).toEqual({
        entities: [alice, bob, acme],
        relations: [aliceKnowsBob, aliceWorksAtAcme],
      });
    });

    it("counts relations that matched nothing", async () => {
      const result = await call(client, "delete_relations", {
        relations: [aliceKnowsBob, { ...aliceKnowsBob, relationType: "likes" }],
      });
      const message = "Deleted 1 of 2 relations. The rest matched nothing.";
      expect(result).toEqual({
        content: [{ type: "text", text: message }],
        structuredContent: { success: true, message },
      });
    });

    // #5655: a repeated request item matches the same stored relation, so it
    // is one item, not a miss.
    it("counts a relation repeated in the request once", async () => {
      const result = await call(client, "delete_relations", {
        relations: [aliceKnowsBob, { ...aliceKnowsBob }],
      });
      expect(result).toEqual(deleteResult("Relations deleted successfully"));
      expect(await readGraph()).toEqual({
        entities: [alice, bob, acme],
        relations: [aliceWorksAtAcme],
      });
    });

    it("counts a repeated relation once next to one that matched nothing", async () => {
      const result = await call(client, "delete_relations", {
        relations: [
          aliceKnowsBob,
          aliceKnowsBob,
          { ...aliceKnowsBob, relationType: "likes" },
        ],
      });
      expect(result).toEqual(
        deleteResult("Deleted 1 of 2 relations. The rest matched nothing."),
      );
    });

    it("counts a requested relation stored twice once", async () => {
      await writeGraphFile([
        { type: "entity", ...alice },
        { type: "entity", ...bob },
        { type: "relation", ...aliceKnowsBob },
        { type: "relation", ...aliceKnowsBob },
      ]);
      expect(
        await call(client, "delete_relations", { relations: [aliceKnowsBob] }),
      ).toEqual(deleteResult("Relations deleted successfully"));
      expect(await readGraph()).toEqual({
        entities: [alice, bob],
        relations: [],
      });
    });

    it("tells relations apart whose fields would join to the same string", async () => {
      const stored = { from: "x|y", to: "z", relationType: "t" };
      await writeGraphFile([
        { type: "entity", name: "x|y", entityType: "e", observations: [] },
        { type: "entity", name: "z", entityType: "e", observations: [] },
        { type: "relation", ...stored },
      ]);
      expect(
        await call(client, "delete_relations", {
          relations: [stored, { from: "x", to: "y|z", relationType: "t" }],
        }),
      ).toEqual(
        deleteResult("Deleted 1 of 2 relations. The rest matched nothing."),
      );
    });
  });

  describe("read_graph", () => {
    it("returns an empty graph when the file does not exist yet", async () => {
      const result = await call(client, "read_graph");
      const empty = { entities: [], relations: [] };
      expect(result).toEqual({
        content: [{ type: "text", text: JSON.stringify(empty, null, 2) }],
        structuredContent: empty,
      });
    });

    it("returns every entity and relation", async () => {
      await seed();
      const result = await call(client, "read_graph");
      const graph = {
        entities: [alice, bob, acme],
        relations: [aliceKnowsBob, aliceWorksAtAcme],
      };
      expect(result.structuredContent).toEqual(graph);
      expect(textOf(result)).toBe(JSON.stringify(graph, null, 2));
    });
  });

  describe("search_nodes", () => {
    beforeEach(seed);

    async function search(query: string) {
      return (await call(client, "search_nodes", { query })).structuredContent;
    }

    it("matches entity names, and returns relations touching any match", async () => {
      const result = await call(client, "search_nodes", { query: "bob" });
      const graph = { entities: [bob], relations: [aliceKnowsBob] };
      expect(result).toEqual({
        content: [{ type: "text", text: JSON.stringify(graph, null, 2) }],
        structuredContent: graph,
      });
    });

    it("matches entity types", async () => {
      expect(await search("ORGANIZATION")).toEqual({
        entities: [acme],
        relations: [aliceWorksAtAcme],
      });
    });

    it("matches observation content, case-insensitively", async () => {
      expect(await search("ANVIL")).toEqual({
        entities: [acme],
        relations: [aliceWorksAtAcme],
      });
    });

    it("matches the whole query as one substring", async () => {
      expect(await search("person")).toEqual({
        entities: [alice, bob],
        relations: [aliceKnowsBob, aliceWorksAtAcme],
      });
      expect(await search("Alice tea")).toEqual({
        entities: [],
        relations: [],
      });
    });

    it("accepts a query of exactly 2048 characters", async () => {
      const result = await call(client, "search_nodes", {
        query: "a".repeat(2048),
      });
      expect(result.isError).toBeUndefined();
      expect(result.structuredContent).toEqual({ entities: [], relations: [] });
    });

    it("rejects a query that is not a string", async () => {
      const result = await call(client, "search_nodes", { query: 42 });
      expect(result).toEqual({
        content: [
          {
            type: "text",
            text: "Input validation error: Invalid arguments for tool search_nodes: query: Invalid input: expected string, received number",
          },
        ],
        isError: true,
      });
    });

    it("rejects a query longer than 2048 characters", async () => {
      const result = await call(client, "search_nodes", {
        query: "a".repeat(2049),
      });
      expect(result).toEqual({
        content: [
          {
            type: "text",
            text: "Input validation error: Invalid arguments for tool search_nodes: query: Too big: expected string to have <=2048 characters",
          },
        ],
        isError: true,
      });
    });
  });

  describe("open_nodes", () => {
    beforeEach(seed);

    it("returns the named entities and every relation touching them", async () => {
      const result = await call(client, "open_nodes", { names: ["Bob"] });
      const graph = { entities: [bob], relations: [aliceKnowsBob] };
      expect(result).toEqual({
        content: [{ type: "text", text: JSON.stringify(graph, null, 2) }],
        structuredContent: graph,
      });
    });

    it("matches names exactly and ignores names that do not exist", async () => {
      const result = await call(client, "open_nodes", {
        names: ["alice", "Acme Corp", "Zed"],
      });
      expect(result.structuredContent).toEqual({
        entities: [acme],
        relations: [aliceWorksAtAcme],
      });
    });

    it("returns an empty graph for an empty list", async () => {
      const result = await call(client, "open_nodes", { names: [] });
      expect(result.structuredContent).toEqual({ entities: [], relations: [] });
    });
  });
});
