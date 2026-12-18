/**
 * Pins the Streamable HTTP transport's optional bearer authentication (#5687):
 * how `MCP_AUTH_TOKENS` is read, that a malformed value stops the server
 * without repeating any of it, and that with tokens configured every request
 * to `/mcp`, in either protocol era, needs a valid one. What an authenticated
 * principal may then do is in `events-webhook-http.test.ts`.
 */
import { once } from "node:events";
import type { Server } from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  Client,
  StreamableHTTPClientTransport,
} from "@modelcontextprotocol/client";
import { AUTH_TOKENS_VAR, parseAuthTokens } from "../transports/bearer-auth.js";
import { createApp } from "../transports/streamableHttp.js";
import { isCredentialName } from "../tools/get-env.js";

const ALICE = "alice-token-0123456789";
const BOB = "bob-token-0123456789==";

describe("parseAuthTokens", () => {
  it("leaves authentication off when the variable is unset or empty", () => {
    expect(parseAuthTokens(undefined)).toBeUndefined();
    expect(parseAuthTokens(" ")).toBeUndefined();
  });

  it("maps each token to its principal, keeping only digests", () => {
    const tokens = parseAuthTokens(
      `alice:${ALICE}, alice:${ALICE}2 ,bob@example.com:${BOB}`,
    )!;
    expect([...tokens.values()]).toEqual(["alice", "alice", "bob@example.com"]);
    expect(JSON.stringify([...tokens])).not.toContain("token");
  });

  it.each([
    ["no colon", ALICE],
    ["no principal", `:${ALICE}`],
    ["a principal with a space", `al ice:${ALICE}`],
    ["no token", "alice:"],
    ["a token too short to resist guessing", "alice:short-token"],
    ["a token no header can carry", "alice:token with spaces in it"],
    ["an empty entry", `alice:${ALICE},`],
    ["the same token twice", `bob:${BOB},alice:${BOB}`],
  ])("refuses %s, without repeating the value", (_case, value) => {
    let message = "";
    try {
      parseAuthTokens(value);
    } catch (error) {
      message = (error as Error).message;
    }
    expect(message).toMatch(/^MCP_AUTH_TOKENS: entry \d /);
    expect(message).not.toMatch(/token-0|short-token|with spaces/);
  });

  it("is read from a variable the get-env tool masks", () => {
    expect(isCredentialName(AUTH_TOKENS_VAR)).toBe(true);
  });
});

describe("/mcp with tokens configured", () => {
  let http: Server;
  let mcp: string;
  let logged: string;

  beforeEach(async () => {
    logged = "";
    const record = (...args: unknown[]) => void (logged += args.join(" "));
    vi.spyOn(console, "log").mockImplementation(record);
    vi.spyOn(console, "error").mockImplementation(record);
    const { app } = createApp({
      authTokens: parseAuthTokens(`alice:${ALICE},bob:${BOB}`),
    });
    http = app.listen(0, "127.0.0.1");
    await once(http, "listening");
    mcp = `http://127.0.0.1:${(http.address() as AddressInfo).port}/mcp`;
  });

  afterEach(async () => {
    http.closeAllConnections();
    await new Promise((resolve) => http.close(resolve));
    vi.restoreAllMocks();
  });

  it.each([
    ["no Authorization header", undefined],
    ["an unknown token", "Bearer nobody-token-0123456789"],
    ["another scheme", `Basic ${ALICE}`],
  ])(
    "answers %s with a 401 challenge, whatever the method",
    async (_c, auth) => {
      for (const method of ["POST", "GET", "DELETE"]) {
        const response = await fetch(mcp, {
          method,
          headers: auth ? { authorization: auth } : {},
        });
        expect(response.status).toBe(401);
        expect(response.headers.get("www-authenticate")).toMatch(/^Bearer /);
        expect(await response.text()).not.toContain("token-0");
      }
      expect(logged).not.toContain("token-0");
    },
  );

  it("still answers a CORS preflight, which carries no credentials", async () => {
    const response = await fetch(mcp, {
      method: "OPTIONS",
      headers: {
        origin: "http://localhost:6274",
        "access-control-request-method": "POST",
        "access-control-request-headers": "authorization",
      },
    });
    expect(response.status).toBe(204);
    expect(response.headers.get("access-control-allow-headers")).toBe(
      "authorization",
    );
  });

  it.each(["2025-11-25", "2026-07-28"])(
    "serves a %s client that sends a valid token",
    async (version) => {
      const client = new Client(
        { name: "auth-test", version: "0.0.0" },
        version === "2026-07-28"
          ? { versionNegotiation: { mode: { pin: version } } }
          : {},
      );
      await client.connect(
        new StreamableHTTPClientTransport(new URL(mcp), {
          requestInit: { headers: { authorization: `Bearer ${BOB}` } },
        }),
      );
      const result = await client.callTool({
        name: "echo",
        arguments: { message: "in" },
      });
      expect(result.content).toEqual([{ type: "text", text: "Echo: in" }]);
      await client.close();
      expect(logged).not.toContain(BOB);
    },
  );
});
