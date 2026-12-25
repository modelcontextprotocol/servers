// --compact-tree (#5970): directory_tree returns JSON without formatting
// whitespace, which costs a model far fewer tokens on a large tree. The flag
// is opt-in, so these tests pin both sides through a real Client: without it
// the output is exactly the two-space form, and with it only the whitespace
// goes, while the entries, the limits and the access checks stay as they are.
// main() is driven over stdio and Streamable HTTP, since each builds its own
// server and could drop the option.

import fs from "fs/promises";
import path from "path";
import { PassThrough } from "node:stream";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  Client,
  InMemoryTransport,
  StreamableHTTPClientTransport,
} from "@modelcontextprotocol/client";
import type { CallToolResult } from "@modelcontextprotocol/client";
import type { RunningHttpServer } from "../http.js";
import { main, parseArgs } from "../index.js";
import { createServer, type ServerOptions } from "../server.js";
import { call, makeTempDir, quietStderr, textOf } from "./helpers.js";

const ANNOUNCEMENT =
  "Compact trees: directory_tree returns JSON without indentation";

let dir: string;
let outside: string;
let closers: Array<() => Promise<void>>;

// dir/
//   a/
//     b/
//       deep.txt
//     two  spaces.txt
//   empty/
beforeEach(async () => {
  closers = [];
  dir = await makeTempDir("mcp-fs-compact-tree-");
  outside = await makeTempDir("mcp-fs-compact-tree-outside-");
  await fs.mkdir(path.join(dir, "a", "b"), { recursive: true });
  await fs.mkdir(path.join(dir, "empty"));
  await fs.writeFile(path.join(dir, "a", "two  spaces.txt"), "");
  await fs.writeFile(path.join(dir, "a", "b", "deep.txt"), "");
});

afterEach(async () => {
  for (const close of closers.reverse()) await close();
  vi.restoreAllMocks();
  await fs.rm(dir, { recursive: true, force: true });
  await fs.rm(outside, { recursive: true, force: true });
});

/** A Client connected in-process to a server built with `options`. */
async function connect(options?: ServerOptions): Promise<Client> {
  const server = createServer([dir], options);
  const client = new Client({ name: "compact-tree-test", version: "0.0.0" });
  const [clientTransport, serverTransport] =
    InMemoryTransport.createLinkedPair();
  await Promise.all([
    server.connect(serverTransport),
    client.connect(clientTransport),
  ]);
  closers.push(async () => {
    await client.close();
    await server.close();
  });
  return client;
}

/** directory_tree's text, checked to be the structured content as well. */
async function treeText(
  client: Client,
  args: Record<string, unknown> = {},
): Promise<string> {
  const result = await call(client, "directory_tree", { path: dir, ...args });
  expect(result.isError, textOf(result)).toBeFalsy();
  expect(result.structuredContent).toEqual({ content: textOf(result) });
  return textOf(result);
}

async function descriptionOf(client: Client): Promise<string | undefined> {
  const { tools } = await client.listTools();
  return tools.find((tool) => tool.name === "directory_tree")?.description;
}

describe("directory_tree without compactTree", () => {
  it("keeps the two-space indentation, byte for byte", async () => {
    const client = await connect();
    expect(await treeText(client, { path: path.join(dir, "a", "b") })).toBe(
      '[\n  {\n    "name": "deep.txt",\n    "type": "file"\n  }\n]',
    );
    const text = await treeText(client);
    expect(text).toBe(JSON.stringify(JSON.parse(text), null, 2));
    expect(await descriptionOf(client)).toContain(
      "The output is formatted with 2-space indentation for readability. Only works within allowed directories.",
    );
  });
});

describe("directory_tree with compactTree", () => {
  let client: Client;
  beforeEach(async () => {
    client = await connect({ compactTree: true });
  });

  it("returns the same tree without formatting whitespace", async () => {
    const compact = await treeText(client);
    const indented = await treeText(await connect());
    expect(compact).toBe(JSON.stringify(JSON.parse(indented)));
    // Whitespace inside a name is data, not formatting.
    expect(compact).toContain('{"name":"two  spaces.txt","type":"file"}');
    expect(compact).toContain(
      '{"name":"empty","type":"directory","children":[]}',
    );
  });

  it("applies depth and excludePatterns as before", async () => {
    expect(
      await treeText(client, { depth: 1, excludePatterns: ["empty"] }),
    ).toBe('[{"name":"a","type":"directory"}]');
  });

  it("still refuses a path outside the allowed directories", async () => {
    const result = await call(client, "directory_tree", { path: outside });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toMatch(/^Access denied/);
  });

  it("describes the output it returns, and adds no tool argument", async () => {
    const description = await descriptionOf(client);
    expect(description).toContain("The output is compact JSON");
    expect(description).not.toContain("2-space");
    const schemaOf = async (from: Client) =>
      (await from.listTools()).tools.find(
        (tool) => tool.name === "directory_tree",
      )?.inputSchema;
    expect(await schemaOf(client)).toEqual(await schemaOf(await connect()));
  });
});

describe("--compact-tree on the command line", () => {
  it("is off by default, and parsed anywhere before --", () => {
    expect(parseArgs(["/a"]).compactTree).toBe(false);
    for (const args of [
      ["--compact-tree", "/a"],
      ["/a", "--compact-tree"],
    ]) {
      expect(parseArgs(args)).toMatchObject({
        directories: ["/a"],
        compactTree: true,
      });
    }
    expect(parseArgs(["--", "--compact-tree"])).toMatchObject({
      directories: ["--compact-tree"],
      compactTree: false,
    });
  });

  it.each([
    ["with", ["--compact-tree"]],
    ["without", []],
  ])("main() serves stdio %s the flag", async (_, flags) => {
    const stderr = quietStderr();
    const stdin = new PassThrough();
    const stdout = new PassThrough();
    stdout.setEncoding("utf8");
    const handle = await main([...flags, dir], stdin, stdout);
    closers.push(() => handle.close());
    const line = new Promise<string>((resolve) => {
      let buffered = "";
      stdout.on("data", (chunk: string) => {
        buffered += chunk;
        const newline = buffered.indexOf("\n");
        if (newline !== -1) resolve(buffered.slice(0, newline));
      });
    });
    stdin.write(
      `${JSON.stringify({
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: {
          name: "directory_tree",
          arguments: { path: dir },
          _meta: {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
          },
        },
      })}\n`,
    );
    const { result } = JSON.parse(await line) as { result: CallToolResult };
    const text = textOf(result);
    const indent = flags.length > 0 ? undefined : 2;
    expect(text).toBe(JSON.stringify(JSON.parse(text), null, indent));
    const announced = stderr.mock.calls.some(([line]) => line === ANNOUNCEMENT);
    expect(announced).toBe(flags.length > 0);
  });

  it.each([
    ["2026-07-28", { mode: { pin: "2026-07-28" } }],
    ["2025-11-25", { mode: "legacy" }],
  ] as const)(
    "main() serves a %s client over Streamable HTTP with the flag",
    async (_, versionNegotiation) => {
      const stderr = quietStderr();
      vi.stubEnv("HOST", "127.0.0.1");
      vi.stubEnv("PORT", "0");
      closers.push(async () => {
        vi.unstubAllEnvs();
      });
      const running = (await main([
        "--transport",
        "streamable-http",
        "--compact-tree",
        dir,
      ])) as RunningHttpServer;
      closers.push(() => running.close());
      const client = new Client(
        { name: "compact-tree-test", version: "0.0.0" },
        { versionNegotiation },
      );
      await client.connect(
        new StreamableHTTPClientTransport(new URL(running.url)),
      );
      closers.push(() => client.close());
      const text = await treeText(client);
      expect(text).toBe(JSON.stringify(JSON.parse(text)));
      expect(stderr).toHaveBeenCalledWith(ANNOUNCEMENT);
    },
  );
});
