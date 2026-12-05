// The one spawn-based test: boots the built binary (dist/index.js) over stdio
// and checks it answers, directly and through a symlink as npx runs it. Every
// behavior is tested in-process elsewhere; this only proves the published
// entry point starts and serves the same server. It needs a build, so it is
// skipped when dist/ is absent (`npm run validate` builds before testing).
// It also checks the bin exits on SIGTERM, which only a real process can
// show (#5611).

import { describe, it, expect, beforeAll, afterAll } from "vitest";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { existsSync, mkdtempSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";
import { Client } from "@modelcontextprotocol/client";

const packageJson = createRequire(import.meta.url)("../package.json") as {
  version: string;
};
const packageRoot = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);
const distIndexPath = path.join(packageRoot, "dist", "index.js");

/** How long the SIGTERM probe may take, from spawn to exit. */
const SIGTERM_DEADLINE_MS = 4_000;

/**
 * Spawn the bin over stdio, wait for its answer to `initialize`, send it
 * SIGTERM, and resolve with how it exited. Waiting on an answer rather than
 * a startup line on stderr makes sure the signal handlers, installed once
 * startup returns, are in place. Outside a container SIGTERM's default
 * action would kill it (`signal: "SIGTERM"`, no code), so exit code 0 shows
 * its own handler ran: the one that ends it as PID 1 in its Docker image,
 * where that default action does not apply (#5611).
 */
function exitOnSigterm(
  args: string[],
  env?: NodeJS.ProcessEnv,
): Promise<{ code: number | null; signal: NodeJS.Signals | null }> {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, args, {
      env: { ...process.env, ...env },
      stdio: ["pipe", "pipe", "pipe"],
    });
    child.stderr.resume();
    child.stdout.once("data", () => child.kill("SIGTERM"));
    child.stdin.write(
      JSON.stringify({
        jsonrpc: "2.0",
        id: 1,
        method: "initialize",
        params: {
          protocolVersion: "2025-11-25",
          capabilities: {},
          clientInfo: { name: "sigterm-smoke", version: "0.0.0" },
        },
      }) + "\n",
    );
    // Under Vitest's 5 s test timeout, so a server that hangs is killed and
    // reaped here rather than left running with its pipes open.
    let timedOut = false;
    const deadline = setTimeout(() => {
      timedOut = true;
      child.kill("SIGKILL");
    }, SIGTERM_DEADLINE_MS);
    child.on("error", (error) => {
      clearTimeout(deadline);
      child.kill("SIGKILL");
      reject(error);
    });
    child.on("close", (code, signal) => {
      clearTimeout(deadline);
      if (timedOut) {
        reject(
          new Error(
            `no exit within ${SIGTERM_DEADLINE_MS} ms of starting; killed`,
          ),
        );
      } else {
        resolve({ code, signal });
      }
    });
  });
}

describe.skipIf(!existsSync(distIndexPath))("stdio binary smoke", () => {
  let dir: string;

  beforeAll(() => {
    dir = mkdtempSync(path.join(tmpdir(), "seqthink-bin-"));
  });

  afterAll(() => {
    rmSync(dir, { recursive: true, force: true });
  });

  async function smoke(script: string): Promise<void> {
    const transport = new StdioClientTransport({
      command: process.execPath,
      args: [script],
      cwd: packageRoot,
      env: { DISABLE_THOUGHT_LOGGING: "true" },
      stderr: "pipe",
    });
    const client = new Client({ name: "stdio-smoke", version: "0.0.0" });
    try {
      await client.connect(transport);
      expect(client.getServerVersion()).toEqual({
        name: "sequential-thinking-server",
        version: packageJson.version,
      });
      const { tools } = await client.listTools();
      expect(tools.map((t) => t.name)).toEqual(["sequentialthinking"]);
      const result = await client.callTool({
        name: "sequentialthinking",
        arguments: {
          thought: "t",
          nextThoughtNeeded: false,
          thoughtNumber: 1,
          totalThoughts: 1,
        },
      });
      expect(result.structuredContent).toEqual({
        thoughtNumber: 1,
        totalThoughts: 1,
        nextThoughtNeeded: false,
        branches: [],
        thoughtHistoryLength: 1,
      });
    } finally {
      await client.close();
    }
  }

  it("serves the tool when run directly", async () => {
    await smoke(distIndexPath);
  });

  it("serves the tool when run through a symlink, as npx does", async () => {
    const link = path.join(dir, "mcp-server-sequential-thinking");
    symlinkSync(distIndexPath, link);
    await smoke(link);
  });

  // Windows has no SIGTERM to deliver: process.kill() there ends the process
  // outright, so no handler can run.
  it.skipIf(process.platform === "win32")(
    "exits 0 on SIGTERM over stdio",
    async () => {
      await expect(
        exitOnSigterm([distIndexPath], { DISABLE_THOUGHT_LOGGING: "true" }),
      ).resolves.toEqual({ code: 0, signal: null });
    },
  );
});
