// The server under Node's permission model (`node --permission`, #5990),
// granted nothing outside its package and its allowed directory, and started
// from a directory it may not enter. Every anchored operation borrows the
// working directory (pinned-directory.ts) and gives it back, so it must work
// where neither the previous directory nor the filesystem root can be entered.
//
// The flags apply to a whole process, so the first half drives the built bin as
// a child; it needs `dist/`, as bin-smoke.test.ts does. A child's lines do not
// count toward the coverage gate, so the second half covers the same paths in
// process, with a chdir that refuses as the permission model does.

import { existsSync } from "node:fs";
import fs from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  Client,
  type ClientOptions,
  type CallToolResult,
} from "@modelcontextprotocol/client";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";
import { validatePath } from "../lib.js";
import {
  createDirectoryInPlace,
  createFileInDirectory,
  readFileInDirectory,
  startingDirectory,
} from "../pinned-directory.js";
import { makeTempDir } from "./helpers.js";

const packageRoot = path.join(import.meta.dirname, "..");
const distIndexPath = path.join(packageRoot, "dist", "index.js");
const repositoryRoot = path.join(packageRoot, "..", "..");

let allowed: string;
let launch: string;
let outside: string;

beforeEach(async () => {
  allowed = await makeTempDir("mcp-fs-permission-");
  launch = await makeTempDir("mcp-fs-permission-launch-");
  outside = await makeTempDir("mcp-fs-permission-outside-");
  fs.writeFileSync(path.join(allowed, "a.txt"), "hello");
  fs.writeFileSync(path.join(outside, "secret.txt"), "secret");
});

afterEach(() => {
  vi.restoreAllMocks();
  for (const dir of [allowed, launch, outside]) {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe.skipIf(!existsSync(distIndexPath))(
  "the server under --permission",
  () => {
    let client: Client;

    async function connect(
      versionNegotiation?: ClientOptions["versionNegotiation"],
    ): Promise<void> {
      client = new Client(
        { name: "permission-test", version: "0.0.0" },
        { versionNegotiation },
      );
      await client.connect(
        new StdioClientTransport({
          command: process.execPath,
          args: [
            "--permission",
            `--allow-fs-read=${path.join(repositoryRoot, "*")}`,
            `--allow-fs-read=${allowed}`,
            `--allow-fs-read=${path.join(allowed, "*")}`,
            `--allow-fs-write=${path.join(allowed, "*")}`,
            distIndexPath,
            allowed,
          ],
          cwd: launch,
          stderr: "ignore",
        }),
      );
    }

    afterEach(async () => {
      await client.close();
    });

    async function call(
      name: string,
      args: Record<string, unknown>,
    ): Promise<{ failed: boolean; text: string }> {
      const result = (await client.callTool({
        name,
        arguments: args,
      })) as CallToolResult;
      const [block] = result.content;
      return {
        failed: result.isError === true,
        text: block?.type === "text" ? block.text : "",
      };
    }

    it.each([
      ["a 2025-era client", undefined],
      ["a 2026-07-28 client", { mode: { pin: "2026-07-28" } } as const],
    ])("answers the first read, for %s", async (_name, negotiation) => {
      await connect(negotiation);
      expect(
        await call("read_text_file", { path: path.join(allowed, "a.txt") }),
      ).toEqual({ failed: false, text: "hello" });
    });

    it("answers the first write", async () => {
      await connect();
      const file = path.join(allowed, "new.txt");
      expect(
        await call("write_file", { path: file, content: "x" }),
      ).toMatchObject({ failed: false });
      expect(fs.readFileSync(file, "utf-8")).toBe("x");
    });

    it("creates a directory, nested ones included", async () => {
      await connect();
      for (const target of [
        path.join(allowed, "one"),
        path.join(allowed, "two", "three", "four"),
      ]) {
        expect(await call("create_directory", { path: target })).toMatchObject({
          failed: false,
        });
        expect(fs.statSync(target).isDirectory()).toBe(true);
      }
    });

    it("resolves a relative path against the allowed directory after other calls", async () => {
      await connect();
      await call("create_directory", { path: path.join(allowed, "sub") });
      expect(await call("read_text_file", { path: "a.txt" })).toEqual({
        failed: false,
        text: "hello",
      });
    });

    it("still refuses paths outside the allowed directory", async () => {
      await connect();
      await call("read_text_file", { path: path.join(allowed, "a.txt") });
      for (const [name, args] of [
        ["read_text_file", { path: path.join(outside, "secret.txt") }],
        ["create_directory", { path: path.join(outside, "x") }],
      ] as const) {
        const result = await call(name, args);
        expect(result.failed).toBe(true);
        expect(result.text).toContain("Access denied");
      }
      expect(fs.readdirSync(outside)).toEqual(["secret.txt"]);
    });
  },
);

describe("restoring the working directory when it may not be entered", () => {
  let cwd: string;

  /** Refuse, with `code`, to enter anything outside the allowed directory. */
  function refuseOutsideAllowed(code: string): void {
    const realChdir = process.chdir.bind(process);
    vi.spyOn(process, "chdir").mockImplementation((directory) => {
      const target = path.resolve(directory);
      if (target !== allowed && !target.startsWith(allowed + path.sep)) {
        throw Object.assign(new Error(`${code}: refused`), { code });
      }
      realChdir(directory);
    });
  }

  beforeEach(() => {
    cwd = process.cwd();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    process.chdir(cwd);
  });

  it("returns what the action returned, and stays where it was anchored", async () => {
    refuseOutsideAllowed("ERR_ACCESS_DENIED");
    const file = path.join(allowed, "a.txt");
    expect((await readFileInDirectory(file, 1024)).toString()).toBe("hello");
    expect(fs.realpathSync(".")).toBe(allowed);
  });

  it("creates directories without entering the root", () => {
    refuseOutsideAllowed("ERR_ACCESS_DENIED");
    const target = path.join(allowed, "a", "b", "c");
    createDirectoryInPlace(target);
    expect(fs.statSync(target).isDirectory()).toBe(true);
  });

  it("keeps the action's own error", async () => {
    refuseOutsideAllowed("ERR_ACCESS_DENIED");
    await expect(
      createFileInDirectory(path.join(allowed, "a.txt"), "x"),
    ).rejects.toThrow(expect.objectContaining({ code: "EEXIST" }));
  });

  it("refuses to create a directory where it may not enter", () => {
    refuseOutsideAllowed("ERR_ACCESS_DENIED");
    expect(() => createDirectoryInPlace(path.join(outside, "x"))).toThrow(
      expect.objectContaining({ code: "ERR_ACCESS_DENIED" }),
    );
    expect(fs.existsSync(path.join(outside, "x"))).toBe(false);
  });

  it("fails when even the root is missing, as a disconnected drive's is", () => {
    const realChdir = process.chdir.bind(process);
    vi.spyOn(process, "chdir").mockImplementation((directory) => {
      if (directory !== cwd) {
        throw Object.assign(new Error("ENOENT"), { code: "ENOENT" });
      }
      realChdir(directory);
    });
    expect(() => createDirectoryInPlace(path.join(allowed, "x"))).toThrow(
      `Parent directory does not exist: ${path.parse(allowed).root}`,
    );
  });

  it("reports any other failure to enter the root", async () => {
    refuseOutsideAllowed("EIO");
    await expect(
      readFileInDirectory(path.join(allowed, "a.txt"), 1024),
    ).rejects.toThrow("EIO");
  });

  it("names the starting directory, not the one it stayed in, when nothing is allowed", async () => {
    refuseOutsideAllowed("ERR_ACCESS_DENIED");
    await readFileInDirectory(path.join(allowed, "a.txt"), 1024);
    expect(process.cwd()).not.toBe(cwd);
    expect(startingDirectory()).toBe(cwd);
    await expect(validatePath("a.txt", [], "read")).rejects.toThrow(
      `(${path.join(cwd, "a.txt")})`,
    );
  });
});
