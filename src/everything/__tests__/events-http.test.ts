/**
 * The Events extension's poll and push delivery over real Streamable HTTP
 * (#5984): raw 2026-07-28 requests to `createApp()` on a loopback port.
 *
 * `events.test.ts` covers the delivery rules over an in-memory transport,
 * which has no headers and no response to hold open. These cover what only
 * HTTP has: an `events/stream` response that stays open and carries an event
 * another request raises, and the `Mcp-Name` header, which the SDK requires on
 * every `events/*` method that names an event type since 2.6.0. Requests are
 * raw so a test can leave the header out or get it wrong. No test waits for
 * time to pass: the pushed event is raised by a call, and the polled ticks are
 * replayed from the past.
 */
import { once } from "node:events";
import type { Server } from "node:http";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetEvents } from "../server/events.js";
import { createApp } from "../transports/streamableHttp.js";

type Json = Record<string, unknown>;

let http: Server;
let mcp: string;

beforeEach(async () => {
  vi.spyOn(console, "log").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
  // Not the developer's tokens, which would answer every request 401, and no
  // timer for the 2025-era sessions these tests never open.
  vi.stubEnv("MCP_AUTH_TOKENS", undefined);
  const { app } = createApp({ sessionIdleTimeoutMillis: 0 });
  http = app.listen(0, "127.0.0.1");
  await once(http, "listening");
  const address = http.address();
  if (address === null || typeof address === "string")
    throw new Error("no port");
  mcp = `http://127.0.0.1:${address.port}/mcp`;
});

afterEach(async () => {
  http.closeAllConnections();
  await new Promise((resolve) => http.close(resolve));
  resetEvents();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

/** POST one 2026-07-28 request, with `mcpName` as its `Mcp-Name` header. */
function send(
  method: string,
  params: Json,
  mcpName?: string,
  signal?: AbortSignal,
): Promise<Response> {
  return fetch(mcp, {
    method: "POST",
    signal,
    headers: {
      "content-type": "application/json",
      accept: "application/json, text/event-stream",
      "mcp-protocol-version": "2026-07-28",
      "mcp-method": method,
      ...(mcpName !== undefined && { "mcp-name": mcpName }),
    },
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method,
      params: {
        ...params,
        _meta: {
          "io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientCapabilities": {},
        },
      },
    }),
  });
}

/** The JSON-RPC messages of an SSE response, as they arrive. */
async function* messages(response: Response): AsyncGenerator<Json> {
  const decoder = new TextDecoder();
  let buffered = "";
  for await (const chunk of response.body!) {
    buffered += decoder.decode(chunk, { stream: true });
    const blocks = buffered.split("\n\n");
    buffered = blocks.pop()!;
    for (const block of blocks) {
      const data = block.split("\n").find((line) => line.startsWith("data: "));
      if (data) yield JSON.parse(data.slice("data: ".length)) as Json;
    }
  }
}

describe("Events over Streamable HTTP", () => {
  it("polls, and replays the ticks after a cursor", async () => {
    const poll = async (cursor: string | null) => {
      const response = await send(
        "events/poll",
        { name: "clock-tick", cursor },
        "clock-tick",
      );
      expect(response.status).toBe(200);
      return ((await response.json()) as { result: Json }).result;
    };
    const start = await poll(null);
    expect(start.events).toEqual([]);
    const head = Number(String(start.cursor).split(":")[1]);

    // A tick may fall between the two polls, so only the first two are pinned.
    const { events } = await poll(`clock-tick:${head - 2}`);
    expect((events as Json[]).slice(0, 2)).toMatchObject([
      { eventId: `tick-${head - 1}`, name: "clock-tick" },
      { eventId: `tick-${head}`, name: "clock-tick" },
    ]);
  });

  it("streams an event that another request raises", async () => {
    const controller = new AbortController();
    const response = await send(
      "events/stream",
      { name: "custom-event" },
      "custom-event",
      controller.signal,
    );
    expect(response.status).toBe(200);
    expect(response.headers.get("content-type")).toContain("text/event-stream");
    const stream = messages(response);
    expect((await stream.next()).value).toMatchObject({
      method: "notifications/events/active",
      params: { cursor: null, truncated: false },
    });

    const raised = await send(
      "tools/call",
      { name: "trigger-event", arguments: { message: "over http" } },
      "trigger-event",
    );
    expect(raised.status).toBe(200);
    await raised.text();
    expect((await stream.next()).value).toMatchObject({
      method: "notifications/events/event",
      params: {
        name: "custom-event",
        data: { message: "over http", severity: "info" },
      },
    });
    controller.abort();
  });

  it.each([
    "events/poll",
    "events/stream",
    "events/subscribe",
    "events/unsubscribe",
  ])(
    "refuses %s whose Mcp-Name is missing or names another event type (-32020)",
    async (method) => {
      for (const mcpName of [undefined, "custom-event"]) {
        const response = await send(method, { name: "clock-tick" }, mcpName);
        expect(response.status).toBe(400);
        expect(await response.json()).toMatchObject({
          id: 1,
          error: { code: -32020 },
        });
      }
    },
  );

  it("serves events/list, which names no event type, without Mcp-Name", async () => {
    const response = await send("events/list", {});
    expect(response.status).toBe(200);
    const { result } = (await response.json()) as { result: Json };
    expect((result.events as Json[]).map(({ name }) => name)).toEqual([
      "clock-tick",
      "custom-event",
    ]);
  });
});
