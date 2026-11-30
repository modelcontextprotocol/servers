// The one spawn-based test (#4854): it launches the built bin the way a user
// does and checks that it boots, answers initialize with the package version
// and serves a tool. Everything else runs in-process, so this only guards the
// entry-point wiring that in-process tests cannot reach (the isEntryPoint
// guard and process stdio). It needs `dist/`, which `npm run validate` builds
// before testing; a bare `npm test` on a clean checkout skips it. It also
// checks the bin exits on SIGTERM, which only a real process can show (#5611).

import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { createRequire } from "node:module";
import fs from "node:fs/promises";
import path from "node:path";
import { describe, expect, it } from "vitest";
import { StdioClientTransport } from "@modelcontextprotocol/client/stdio";
import { Client } from "@modelcontextprotocol/client";
import { makeTempDir } from "./helpers.js";

const packageRoot = path.join(import.meta.dirname, "..");
const distIndexPath = path.join(packageRoot, "dist", "index.js");
const packageJson = createRequire(import.meta.url)("../package.json") as {
  version: string;
};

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

describe("the built bin", () => {
  it.skipIf(!existsSync(distIndexPath))(
    "boots over stdio and serves a tool",
    async () => {
      const dir = await makeTempDir("mcp-fs-smoke-");
      const client = new Client({ name: "bin-smoke", version: "0.0.0" });
      try {
        await client.connect(
          new StdioClientTransport({
            command: process.execPath,
            args: [distIndexPath, dir],
            stderr: "pipe",
          }),
        );
        expect(client.getServerVersion()).toEqual({
          name: "secure-filesystem-server",
          version: packageJson.version,
        });
        const result = await client.callTool({
          name: "list_allowed_directories",
          arguments: {},
        });
        expect(result.structuredContent).toEqual({
          content: `Allowed directories:\n${dir}`,
        });
      } finally {
        await client.close();
        await fs.rm(dir, { recursive: true, force: true });
      }
    },
  );

  // Windows has no SIGTERM to deliver: process.kill() there ends the process
  // outright, so no handler can run.
  it.skipIf(!existsSync(distIndexPath) || process.platform === "win32")(
    "exits 0 on SIGTERM over stdio",
    async () => {
      const dir = await makeTempDir("mcp-fs-sigterm-");
      try {
        await expect(exitOnSigterm([distIndexPath, dir])).resolves.toEqual({
          code: 0,
          signal: null,
        });
      } finally {
        await fs.rm(dir, { recursive: true, force: true });
      }
    },
  );
});
