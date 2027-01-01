// Every tool refuses an argument it does not declare (#6045), on both protocol
// eras, before anything is read or written. zod's default is to drop such a
// name, so a misspelled option fell back to its default in silence:
// `dry_run: true` made edit_file edit the file. The sweeps take their tools
// from tools/list and each tool's accepted names from the schema it advertises,
// so a tool added later is held to the rule without a change here. The error
// text matters as much as the refusal: a model told only that `dry_run` is
// wrong retries without it, so the accepted names must reach the client.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  Client,
  InMemoryTransport,
  type CallToolResult,
  type JsonSchemaType,
} from "@modelcontextprotocol/client";
import { AjvJsonSchemaValidator } from "@modelcontextprotocol/client/validators/ajv";
import { serveStdio } from "@modelcontextprotocol/server/stdio";
import { createServer, type ServerOptions } from "../server.js";
import { call, makeTempDir, quietStderr, textOf } from "./helpers.js";

/** A name no tool declares. */
const UNDECLARED = "not_an_argument";

let dir: string;
let file: string;
let closers: Array<() => Promise<void>>;

beforeEach(async () => {
  quietStderr();
  dir = await makeTempDir("mcp-fs-undeclared-");
  file = path.join(dir, "note.txt");
  await fs.writeFile(file, "hello\n");
  await fs.mkdir(path.join(dir, "empty"));
  closers = [];
});

afterEach(async () => {
  for (const close of closers.reverse()) await close();
  vi.restoreAllMocks();
  await fs.rm(dir, { recursive: true, force: true });
});

/** Everything under `dir`, with file contents, to compare before and after. */
async function snapshot(): Promise<Record<string, string>> {
  const found: Record<string, string> = {};
  for (const entry of await fs.readdir(dir, {
    recursive: true,
    withFileTypes: true,
  })) {
    const at = path.join(entry.parentPath, entry.name);
    found[at] = entry.isFile() ? await fs.readFile(at, "utf-8") : "(directory)";
  }
  return found;
}

/**
 * For each tool, arguments that make it succeed. A tool with no entry here
 * fails the sweep, so a new tool gets a call that would have done something.
 */
function validArguments(): Record<string, Record<string, unknown>> {
  const copy = path.join(dir, "copy.txt");
  return {
    read_file: { path: file },
    read_text_file: { path: file },
    read_media_file: { path: file },
    read_multiple_files: { paths: [file] },
    write_file: { path: file, content: "bye\n" },
    append_file: { path: file, content: "bye\n" },
    edit_file: { path: file, edits: [{ oldText: "hello", newText: "bye" }] },
    create_directory: { path: path.join(dir, "new") },
    list_directory: { path: dir },
    list_directory_with_sizes: { path: dir },
    directory_tree: { path: dir },
    move_file: { source: file, destination: copy },
    copy_file: { source: file, destination: copy },
    delete_file: { path: file },
    delete_directory: { path: path.join(dir, "empty") },
    search_files: { path: dir, pattern: "*.txt" },
    get_file_info: { path: file },
    list_allowed_directories: {},
  };
}

describe.each([
  ["2026-07-28", "modern", { pin: "2026-07-28" }],
  ["2025-11-25", "legacy", "legacy"],
] as const)("on %s", (_, era, mode) => {
  /** A client of this era on a server built as main() builds it. */
  async function connect(options: ServerOptions = {}): Promise<Client> {
    const [clientTransport, serverTransport] =
      InMemoryTransport.createLinkedPair();
    // Deletes are allowed unconfirmed, so that a delete the validation let
    // through would delete, and the disk comparison would show it.
    const handle = serveStdio(
      ({ era }) =>
        createServer([dir], { allowUnconfirmedDelete: true, ...options, era }),
      { transport: serverTransport },
    );
    const client = new Client(
      { name: "fs-undeclared-test", version: "0.0.0" },
      { versionNegotiation: { mode } },
    );
    await client.connect(clientTransport);
    closers.push(
      () => handle.close(),
      () => client.close(),
    );
    expect(client.getProtocolEra()).toBe(era);
    return client;
  }

  it.each([
    ["every tool", {}],
    ["every tool of a read-only server", { readOnly: true }],
  ])(
    "%s refuses an undeclared argument, and changes nothing",
    async (_, options) => {
      const client = await connect(options);
      const { tools } = await client.listTools();
      expect(tools.length).toBeGreaterThan(0);
      const before = await snapshot();
      for (const { name, inputSchema } of tools) {
        const args = validArguments()[name];
        expect(args, `validArguments() has no entry for ${name}`).toBeDefined();
        const result = await call(client, name, { ...args, [UNDECLARED]: 1 });
        const accepted =
          Object.keys(inputSchema.properties ?? {}).join(", ") || "none";
        expect(result, name).toEqual(
          expect.objectContaining({
            isError: true,
            content: [
              {
                type: "text",
                text:
                  `Input validation error: Invalid arguments for tool ${name}: ` +
                  `Unrecognized argument "${UNDECLARED}" (accepted: ${accepted})`,
              },
            ],
          }),
        );
        expect(await snapshot(), name).toEqual(before);
      }
    },
  );

  it("the sweep's calls succeed without the undeclared argument", async () => {
    // Otherwise the sweep could pass on calls that would have failed anyway.
    const client = await connect();
    const { tools } = await client.listTools();
    for (const { name } of tools) {
      await fs.rm(dir, { recursive: true, force: true });
      await fs.mkdir(path.join(dir, "empty"), { recursive: true });
      await fs.writeFile(file, "hello\n");
      const result = await call(client, name, validArguments()[name]);
      expect(result.isError, `${name}: ${JSON.stringify(result)}`).toBeFalsy();
    }
  });

  it("every advertised input schema is closed at every depth, and refuses the argument itself", async () => {
    const client = await connect();
    const { tools } = await client.listTools();
    const open: string[] = [];
    const walk = (node: unknown, at: string): void => {
      if (node === null || typeof node !== "object") return;
      if (
        "type" in node &&
        node.type === "object" &&
        !("additionalProperties" in node && node.additionalProperties === false)
      ) {
        open.push(at);
      }
      for (const [key, value] of Object.entries(node)) {
        walk(value, `${at}.${key}`);
      }
    };
    for (const { name, inputSchema } of tools) {
      walk(inputSchema, name);
      // The validator reads the schema in the dialect it declares, 2020-12. A
      // client that checks its arguments this way catches the name itself.
      const validate = new AjvJsonSchemaValidator().getValidator(
        // The wire type is plain JSON; the validator wants the schema type.
        inputSchema as JsonSchemaType,
      );
      const args = validArguments()[name];
      expect(validate(args).valid, name).toBe(true);
      expect(validate({ ...args, [UNDECLARED]: 1 }).valid, name).toBe(false);
    }
    expect(open).toEqual([]);
  });

  it("edit_file refuses dry_run and leaves the file alone; dryRun previews", async () => {
    const client = await connect();
    const edits = [{ oldText: "hello", newText: "bye" }];
    const refused = await call(client, "edit_file", {
      path: file,
      edits,
      dry_run: true,
    });
    expect(refused.isError).toBe(true);
    expect(textOf(refused)).toContain(
      'Unrecognized argument "dry_run" (accepted: path, edits, dryRun)',
    );
    expect(await fs.readFile(file, "utf-8")).toBe("hello\n");

    const preview = await call(client, "edit_file", {
      path: file,
      edits,
      dryRun: true,
    });
    expect(preview.isError).toBeFalsy();
    expect(textOf(preview)).toMatch(/^Dry run: the file was not changed\./);
    expect(await fs.readFile(file, "utf-8")).toBe("hello\n");
  });

  it("names the edit, and an edit's own arguments, for an undeclared one inside edits", async () => {
    const client = await connect();
    const result = await call(client, "edit_file", {
      path: file,
      edits: [
        { oldText: "hello", newText: "bye" },
        { oldText: "bye", newText: "ciao", replaceAll: true },
      ],
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toMatch(
      /: edits\.1: Unrecognized argument "replaceAll" \(accepted: oldText, newText\)$/,
    );
    expect(await fs.readFile(file, "utf-8")).toBe("hello\n");
  });

  it("names every undeclared argument, and a missing one beside them", async () => {
    const client = await connect();
    const result = await call(client, "write_file", {
      path: file,
      contents: "bye\n",
      dryRun: true,
    });
    expect(result.isError).toBe(true);
    expect(textOf(result)).toMatch(/: content: Invalid input: expected string/);
    expect(textOf(result)).toContain(
      'Unrecognized arguments "contents", "dryRun" (accepted: path, content)',
    );
    expect(await fs.readFile(file, "utf-8")).toBe("hello\n");
  });

  it("does not take protocol fields beside the arguments for arguments", async () => {
    const client = await connect();
    const progress = vi.fn();
    // onprogress makes the client send _meta.progressToken; the custom key
    // joins it, and on 2026-07-28 so does the per-request envelope.
    const result = (await client.callTool(
      {
        name: "read_text_file",
        arguments: { path: file },
        _meta: { "example.com/trace": "abc" },
      },
      { onprogress: progress },
    )) as CallToolResult;
    expect(result.isError).toBeFalsy();
    expect(textOf(result)).toBe("hello\n");
    // A tool that takes no arguments may still be called with none at all.
    const none = (await client.callTool({
      name: "list_allowed_directories",
      _meta: { "example.com/trace": "abc" },
    })) as CallToolResult;
    expect(none.isError).toBeFalsy();
  });
});
