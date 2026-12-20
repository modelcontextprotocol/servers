/**
 * Pins the Streamable HTTP transport's optional bearer authentication (#5687):
 * how `MCP_AUTH_TOKENS` is read, that a malformed value stops the server
 * without repeating any of it, and that with tokens configured every request
 * to `/mcp`, in either protocol era, needs a valid one. It also pins that a
 * 2025-era session answers only the principal that initialized it (#5988):
 * another's POST, GET or DELETE gets the response an unknown session gets, and
 * leaves the session working. What a principal may do with webhooks is in
 * `events-webhook-http.test.ts`.
 */
import { randomUUID } from "node:crypto";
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
const ALICE_TOO = "alice-second-token-0123456789";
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
      authTokens: parseAuthTokens(
        `alice:${ALICE},alice:${ALICE_TOO},bob:${BOB}`,
      ),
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

  describe("a 2025-era session (#5988)", () => {
    const METHODS = ["POST", "GET", "DELETE"] as const;
    const PING_ID = 7;

    /** A request for `sessionId` as whoever holds `token`. */
    function request(
      method: (typeof METHODS)[number],
      sessionId: string | undefined,
      token: string,
      message: object = { jsonrpc: "2.0", id: PING_ID, method: "ping" },
    ): Promise<Response> {
      return fetch(mcp, {
        method,
        headers: {
          authorization: `Bearer ${token}`,
          accept:
            method === "GET"
              ? "text/event-stream"
              : "application/json, text/event-stream",
          "content-type": "application/json",
          ...(sessionId && {
            "mcp-session-id": sessionId,
            "mcp-protocol-version": "2025-11-25",
          }),
        },
        ...(method === "POST" && { body: JSON.stringify(message) }),
      });
    }

    /** Open a session as whoever holds `token`. */
    async function initialize(token: string): Promise<string> {
      const response = await request("POST", undefined, token, {
        jsonrpc: "2.0",
        id: 1,
        method: "initialize",
        params: {
          protocolVersion: "2025-11-25",
          capabilities: {},
          clientInfo: { name: "session-owner", version: "0.0.0" },
        },
      });
      expect(response.status).toBe(200);
      await response.text();
      return response.headers.get("mcp-session-id")!;
    }

    /** Everything a caller can see of a response, but for when it was sent. */
    async function seen(response: Response) {
      const headers = Object.fromEntries(response.headers);
      delete headers.date;
      return { status: response.status, headers, body: await response.text() };
    }

    async function expectServed(sessionId: string, token: string) {
      const pong = await request("POST", sessionId, token);
      expect(pong.status).toBe(200);
      const answer = /^data: (\{.*\})$/m.exec(await pong.text())?.[1] ?? "null";
      expect(JSON.parse(answer)).toEqual({
        jsonrpc: "2.0",
        id: PING_ID,
        result: {},
      });
      const stream = await request("GET", sessionId, token);
      expect(stream.status).toBe(200);
      await stream.body!.cancel();
    }

    it.each(METHODS)(
      "answers another principal's %s as it answers an unknown session, and still serves its owner",
      async (method) => {
        const sessionId = await initialize(ALICE);

        const foreign = await seen(await request(method, sessionId, BOB));
        expect(foreign.status).toBe(404);
        expect(JSON.parse(foreign.body)).toEqual({
          jsonrpc: "2.0",
          error: { code: -32001, message: "Session not found" },
          id: method === "POST" ? PING_ID : null,
        });
        expect(foreign).toEqual(
          await seen(await request(method, randomUUID(), BOB)),
        );

        await expectServed(sessionId, ALICE);
        const ended = await request("DELETE", sessionId, ALICE);
        expect(ended.status).toBe(200);
      },
    );

    it("is the principal's, not the token's", async () => {
      const sessionId = await initialize(ALICE);
      await expectServed(sessionId, ALICE_TOO);
      const ended = await request("DELETE", sessionId, ALICE_TOO);
      expect(ended.status).toBe(200);
      expect((await request("POST", sessionId, ALICE)).status).toBe(404);
    });

    it("is served whoever asks when the server authenticates nobody", async () => {
      vi.stubEnv(AUTH_TOKENS_VAR, undefined);
      const open = createApp().app.listen(0, "127.0.0.1");
      try {
        await once(open, "listening");
        mcp = `http://127.0.0.1:${(open.address() as AddressInfo).port}/mcp`;
        const sessionId = await initialize(ALICE);
        await expectServed(sessionId, BOB);
        const ended = await request("DELETE", sessionId, BOB);
        expect(ended.status).toBe(200);
      } finally {
        vi.unstubAllEnvs();
        open.closeAllConnections();
        await new Promise((resolve) => open.close(resolve));
      }
    });
  });
});
