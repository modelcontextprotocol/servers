/**
 * Characterizes the Streamable HTTP transport manager (#4854). `createApp()`
 * is served on a free loopback port and driven by the SDK's Streamable HTTP
 * client, and by raw HTTP where the test pins the wire itself: the 400 for a
 * missing session and the 404 for an unknown one (#4982), the priming event on
 * each SSE stream (#3267), and the event store's replay of the resumed stream
 * only (#4087). The shutdown handler is called directly (#4983), and
 * `startStreamableHttpServer()` is
 * checked with `listenOrExit` stubbed, so no fixed port is ever bound.
 *
 * The same endpoint serves 2026-07-28 clients (#4852): a session-less POST
 * carrying the per-request envelope goes to the SDK's `createMcpHandler`, and
 * the "2026-07-28 clients" block below drives it with a client that
 * negotiates that era, including the `Mcp-Param-Region` header the client
 * mirrors from `get-header-params`'s `x-mcp-header` argument and the change
 * notifications published on the handler's subscription bus.
 *
 * A browser request is served only from a localhost origin: the tests pin
 * that a foreign `Origin` is refused with a 403 and no CORS grant at every
 * route, preflights included, and that a localhost one is served.
 *
 * A 2025-era session left idle is evicted (#5558): the "idle sessions" block
 * serves an app with a five-second idle timeout and moves a fake clock past
 * it (only `setInterval` and `Date` are faked, so the HTTP round trips stay
 * real), pinning that the abandoned session is closed, cleaned up and then
 * answered 404 while one with an open stream is left alone, and so is one
 * whose call is still running after its connection dropped (#5913), which the
 * client can then resume. The timing rules
 * themselves are in `idle-sessions.test.ts`.
 */
import type { Server } from "node:http";
import { once } from "node:events";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { NodeStreamableHTTPServerTransport } from "@modelcontextprotocol/node";
import {
  Client,
  StreamableHTTPClientTransport,
} from "@modelcontextprotocol/client";
import {
  createApp,
  type StreamableHttpApp,
} from "../transports/streamableHttp.js";

let app: StreamableHttpApp;
let http: Server;
let mcp: string;
let log: ReturnType<typeof vi.spyOn>;

beforeEach(async () => {
  log = vi.spyOn(console, "log").mockImplementation(() => {});
  vi.spyOn(console, "error").mockImplementation(() => {});
  app = createApp();
  http = app.app.listen(0, "127.0.0.1");
  await once(http, "listening");
  const address = http.address();
  if (address === null || typeof address === "string")
    throw new Error("no port");
  mcp = `http://127.0.0.1:${address.port}/mcp`;
});

afterEach(async () => {
  http.closeAllConnections();
  await new Promise((resolve) => http.close(resolve));
  vi.restoreAllMocks();
});

async function connectHttp() {
  const transport = new StreamableHTTPClientTransport(new URL(mcp));
  const client = new Client({ name: "http-test", version: "0.0.0" });
  await client.connect(transport);
  return { client, transport, sessionId: transport.sessionId! };
}

const JSON_HEADERS = {
  "content-type": "application/json",
  accept: "application/json, text/event-stream",
};

const BAD_SESSION = {
  jsonrpc: "2.0",
  error: { code: -32000, message: "Bad Request: No valid session ID provided" },
};

const SESSION_NOT_FOUND = {
  jsonrpc: "2.0",
  error: { code: -32001, message: "Session not found" },
  id: null,
};

type SseEvent = { id?: string; data: string };

/** Parse a complete SSE body into its events. */
function parseSse(body: string): SseEvent[] {
  return body
    .split("\n\n")
    .filter((block) => block.trim() !== "")
    .map((block) => {
      const event: SseEvent = { data: "" };
      for (const line of block.split("\n")) {
        if (line.startsWith("id: ")) event.id = line.slice(4);
        if (line.startsWith("data: ")) event.data += line.slice(6);
      }
      return event;
    });
}

/** POST one JSON-RPC message, raw. */
async function post(message: object, sessionId?: string) {
  return fetch(mcp, {
    method: "POST",
    headers: {
      ...JSON_HEADERS,
      ...(sessionId
        ? { "mcp-session-id": sessionId, "mcp-protocol-version": "2025-11-25" }
        : {}),
    },
    body: JSON.stringify(message),
  });
}

/** Initialize a session over raw HTTP; returns its id and the init events. */
async function rawInitialize(capabilities: object = {}) {
  const response = await post({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: {
      protocolVersion: "2025-11-25",
      capabilities,
      clientInfo: { name: "raw", version: "0" },
    },
  });
  const sessionId = response.headers.get("mcp-session-id")!;
  const events = parseSse(await response.text());
  const initialized = await post(
    { jsonrpc: "2.0", method: "notifications/initialized" },
    sessionId,
  );
  expect(initialized.status).toBe(202);
  return { sessionId, events };
}

/**
 * Read an open SSE response for `ms`, then abort it. A replay is written
 * before the response's headers are, so it has all arrived by then.
 */
async function readFor(
  response: Response,
  ms: number,
  controller: AbortController,
): Promise<string> {
  const reader = response.body!.getReader();
  const decoder = new TextDecoder();
  let text = "";
  const timer = setTimeout(() => controller.abort(), ms);
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      text += decoder.decode(value);
    }
  } catch {
    // aborted: the read window is over
  } finally {
    clearTimeout(timer);
  }
  return text;
}

describe("Streamable HTTP transport", () => {
  it("serves the protocol to the SDK client over one session", async () => {
    const { client, sessionId } = await connectHttp();
    expect(sessionId).toMatch(/^[0-9a-f-]{36}$/);
    const result = await client.callTool({
      name: "echo",
      arguments: { message: "over http" },
    });
    expect(result.content).toEqual([{ type: "text", text: "Echo: over http" }]);
    expect(log).toHaveBeenCalledWith(
      `Session initialized with ID: ${sessionId}`,
    );
    await client.close();
  });

  it("starts each SSE response with an empty priming event (#3267)", async () => {
    // SDK behavior required by SEP-1699 for a 2025-11-25 client when an event
    // store is configured: an event with an id and no data comes first.
    const { events } = await rawInitialize();
    expect(events).toHaveLength(2);
    expect(events[0]).toEqual({ id: expect.any(String), data: "" });
    expect(JSON.parse(events[1].data)).toMatchObject({
      jsonrpc: "2.0",
      id: 1,
      result: { serverInfo: { name: "mcp-servers/everything" } },
    });
  });

  it("replays only the resumed stream's events after a Last-Event-ID (#4087)", async () => {
    // The initialize stream is resumed from its priming event: its own
    // response is replayed, and the tool result stored afterwards on another
    // stream is not.
    const { sessionId, events } = await rawInitialize();
    const echo = await post(
      {
        jsonrpc: "2.0",
        id: 2,
        method: "tools/call",
        params: { name: "echo", arguments: { message: "from another stream" } },
      },
      sessionId,
    );
    expect(await echo.text()).toContain("Echo: from another stream");

    const controller = new AbortController();
    const resumed = await fetch(mcp, {
      headers: {
        accept: "text/event-stream",
        "mcp-session-id": sessionId,
        "mcp-protocol-version": "2025-11-25",
        "last-event-id": events[0].id!,
      },
      signal: controller.signal,
    });
    expect(resumed.status).toBe(200);
    const replayed = parseSse(await readFor(resumed, 250, controller));
    expect(replayed).toEqual([{ id: events[1].id, data: events[1].data }]);
    expect(log).toHaveBeenCalledWith(
      `Client reconnecting with Last-Event-ID: ${events[0].id}`,
    );
  });

  it("refuses a GET resuming from an unknown Last-Event-ID with a 400 (#4087)", async () => {
    // The event store reports no stream for the id, so the SDK refuses the
    // resume rather than mapping it to a stream that does not exist.
    const { sessionId } = await rawInitialize();
    const response = await fetch(mcp, {
      headers: {
        accept: "text/event-stream",
        "mcp-session-id": sessionId,
        "mcp-protocol-version": "2025-11-25",
        "last-event-id": "no-such-event",
      },
    });
    expect(response.status).toBe(400);
    expect(await response.json()).toMatchObject({
      jsonrpc: "2.0",
      error: { code: -32000, message: "Invalid event ID format" },
    });
  });

  it("opens a standalone SSE stream without a Last-Event-ID", async () => {
    const { sessionId } = await rawInitialize();
    const controller = new AbortController();
    const response = await fetch(mcp, {
      headers: {
        accept: "text/event-stream",
        "mcp-session-id": sessionId,
        "mcp-protocol-version": "2025-11-25",
      },
      signal: controller.signal,
    });
    expect(response.status).toBe(200);
    expect(log).toHaveBeenCalledWith(
      `Establishing new SSE stream for session ${sessionId}`,
    );
    controller.abort();
  });

  it.each(["GET", "DELETE"])(
    "answers %s with no session id with a 400",
    async (method) => {
      const response = await fetch(mcp, { method });
      expect(response.status).toBe(400);
      expect(await response.json()).toEqual(BAD_SESSION);
    },
  );

  it.each(["GET", "DELETE"])(
    "answers %s for an unknown session with a 404 (#4982)",
    async (method) => {
      const response = await fetch(mcp, {
        method,
        headers: { "mcp-session-id": "unknown" },
      });
      expect(response.status).toBe(404);
      expect(await response.json()).toEqual(SESSION_NOT_FOUND);
    },
  );

  it("answers a POST for an unknown session with a 404 that carries the request id (#4982)", async () => {
    const response = await post(
      { jsonrpc: "2.0", id: 7, method: "ping" },
      "unknown",
    );
    expect(response.status).toBe(404);
    expect(await response.json()).toEqual({ ...SESSION_NOT_FOUND, id: 7 });
  });

  it.each([
    ["a notification", JSON.stringify({ jsonrpc: "2.0", method: "ping" })],
    ["a batch", JSON.stringify([{ jsonrpc: "2.0", id: 8, method: "ping" }])],
    ["a response", JSON.stringify({ jsonrpc: "2.0", id: 8, result: {} })],
    ["an object that is not JSON-RPC", JSON.stringify({ id: 8 })],
    ["malformed JSON", "{not json"],
    [
      "a body too large to read for its id",
      JSON.stringify({ jsonrpc: "2.0", id: 8, pad: "x".repeat(70 * 1024) }),
    ],
  ])(
    "answers a POST of %s for an unknown session with a 404 and a null id",
    async (_label, body) => {
      const response = await fetch(mcp, {
        method: "POST",
        headers: { ...JSON_HEADERS, "mcp-session-id": "unknown" },
        body,
      });
      expect(response.status).toBe(404);
      expect(await response.json()).toEqual(SESSION_NOT_FOUND);
    },
  );

  it("creates a server for a session-less POST that is not initialize, which the SDK then rejects", async () => {
    const response = await post({ jsonrpc: "2.0", id: 1, method: "ping" });
    expect(response.status).toBe(400);
    expect(await response.json()).toMatchObject({
      jsonrpc: "2.0",
      error: { code: -32000, message: "Bad Request: Server not initialized" },
    });
  });

  it("ends a session on DELETE, cleaning it up and refusing it afterwards with a 404 (#4982)", async () => {
    const { client, transport, sessionId } = await connectHttp();
    await transport.terminateSession();
    expect(log).toHaveBeenCalledWith(
      `Received session termination request for session ${sessionId}`,
    );
    await vi.waitFor(() =>
      expect(log).toHaveBeenCalledWith(
        `Transport closed for session ${sessionId}, removing from transports map`,
      ),
    );
    const after = await post(
      { jsonrpc: "2.0", id: 9, method: "ping" },
      sessionId,
    );
    expect(after.status).toBe(404);
    expect(await after.json()).toEqual({ ...SESSION_NOT_FOUND, id: 9 });
    await client.close();
  });

  it("maps a POST that throws before answering to a JSON-RPC internal error", async () => {
    vi.spyOn(
      NodeStreamableHTTPServerTransport.prototype,
      "handleRequest",
    ).mockRejectedValueOnce(new Error("boom"));
    const response = await post({ jsonrpc: "2.0", id: 1, method: "ping" });
    expect(response.status).toBe(500);
    // A session-less POST's body is parsed before it is routed (#4852), so
    // the error carries the request's id.
    expect(await response.json()).toEqual({
      jsonrpc: "2.0",
      error: { code: -32603, message: "Internal server error" },
      id: 1,
    });
    expect(log).toHaveBeenCalledWith(
      "Error handling MCP request:",
      expect.any(Error),
    );
  });

  it("leaves a POST alone when it throws after answering", async () => {
    const { sessionId } = await rawInitialize();
    vi.spyOn(
      NodeStreamableHTTPServerTransport.prototype,
      "handleRequest",
    ).mockImplementationOnce(async (_req, res) => {
      res.writeHead(200).end("partial");
      throw new Error("late");
    });
    const response = await post(
      { jsonrpc: "2.0", id: 3, method: "ping" },
      sessionId,
    );
    expect(response.status).toBe(200);
    expect(await response.text()).toBe("partial");
  });

  it("maps a DELETE that throws to a JSON-RPC internal error, unless it already answered", async () => {
    const { sessionId } = await rawInitialize();
    const handle = vi.spyOn(
      NodeStreamableHTTPServerTransport.prototype,
      "handleRequest",
    );
    handle.mockRejectedValueOnce(new Error("boom"));
    const failed = await fetch(mcp, {
      method: "DELETE",
      headers: { "mcp-session-id": sessionId },
    });
    expect(failed.status).toBe(500);
    expect(await failed.json()).toEqual({
      jsonrpc: "2.0",
      error: { code: -32603, message: "Error handling session termination" },
    });

    handle.mockImplementationOnce(async (_req, res) => {
      res.writeHead(200).end("partial");
      throw new Error("late");
    });
    const partial = await fetch(mcp, {
      method: "DELETE",
      headers: { "mcp-session-id": sessionId },
    });
    expect(await partial.text()).toBe("partial");
    expect(log).toHaveBeenCalledWith(
      "Error handling session termination:",
      expect.any(Error),
    );
  });

  it("answers a CORS preflight from a localhost origin, echoing that origin, and exposes the MCP headers", async () => {
    const response = await fetch(mcp, {
      method: "OPTIONS",
      headers: {
        origin: "http://localhost:6274",
        "access-control-request-method": "DELETE",
      },
    });
    expect(response.status).toBe(204);
    expect(response.headers.get("access-control-allow-origin")).toBe(
      "http://localhost:6274",
    );
    expect(response.headers.get("access-control-allow-methods")).toBe(
      "GET,POST,DELETE",
    );
  });

  it.each(["legacy", "modern"] as const)(
    "serves a %s-era client whose requests carry a localhost Origin",
    async (era) => {
      // Every request the transport makes carries the Origin a browser page
      // served from localhost would send.
      const withOrigin = (url: string | URL, init?: RequestInit) => {
        const headers = new Headers(init?.headers);
        headers.set("origin", "http://[::1]:6274");
        return fetch(url, { ...init, headers });
      };
      const client = new Client(
        { name: "http-origin-test", version: "0.0.0" },
        era === "modern"
          ? { versionNegotiation: { mode: { pin: "2026-07-28" } } }
          : {},
      );
      await client.connect(
        new StreamableHTTPClientTransport(new URL(mcp), { fetch: withOrigin }),
      );
      expect(client.getProtocolEra()).toBe(era);
      const result = await client.callTool({
        name: "echo",
        arguments: { message: "from localhost" },
      });
      expect(result.content).toEqual([
        { type: "text", text: "Echo: from localhost" },
      ]);
      await client.close();
    },
  );

  describe("a request from a foreign origin", () => {
    const FOREIGN = "http://elsewhere.example";
    const CALL_GET_ENV = {
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name: "get-env", arguments: {} },
    };

    /** POST `message` with a foreign Origin, and expect it refused. */
    async function expectRefused(message: object, headers = {}) {
      const response = await fetch(mcp, {
        method: "POST",
        headers: { ...JSON_HEADERS, ...headers, origin: FOREIGN },
        body: JSON.stringify(message),
      });
      expect(response.status).toBe(403);
      expect(response.headers.get("access-control-allow-origin")).toBeNull();
      expect(await response.json()).toMatchObject({
        jsonrpc: "2.0",
        error: { code: -32000 },
        id: null,
      });
    }

    it("is refused at preflight, with no CORS grant", async () => {
      const response = await fetch(mcp, {
        method: "OPTIONS",
        headers: {
          origin: FOREIGN,
          "access-control-request-method": "POST",
        },
      });
      expect(response.status).toBe(403);
      expect(response.headers.get("access-control-allow-origin")).toBeNull();
    });

    it("cannot start a 2025-era session", async () => {
      await expectRefused({
        jsonrpc: "2.0",
        id: 1,
        method: "initialize",
        params: {
          protocolVersion: "2025-11-25",
          capabilities: {},
          clientInfo: { name: "raw", version: "0" },
        },
      });
      expect(log).not.toHaveBeenCalledWith(
        expect.stringMatching(/^Session initialized/),
      );
    });

    it("cannot call a tool on an open 2025-era session", async () => {
      const { sessionId } = await rawInitialize();
      await expectRefused(CALL_GET_ENV, {
        "mcp-session-id": sessionId,
        "mcp-protocol-version": "2025-11-25",
      });
    });

    it("cannot call a tool as a 2026-07-28 client", async () => {
      const foreign = (url: string | URL, init?: RequestInit) => {
        const headers = new Headers(init?.headers);
        headers.set("origin", FOREIGN);
        return fetch(url, { ...init, headers });
      };
      const client = new Client(
        { name: "http-foreign-test", version: "0.0.0" },
        { versionNegotiation: { mode: { pin: "2026-07-28" } } },
      );
      const attempt = async () => {
        await client.connect(
          new StreamableHTTPClientTransport(new URL(mcp), { fetch: foreign }),
        );
        return client.callTool({ name: "get-env", arguments: {} });
      };
      await expect(attempt()).rejects.toThrow(/403|Invalid Origin/);
      await client.close();
    });

    it.each(["GET", "DELETE"])("cannot %s a session", async (method) => {
      const { sessionId } = await rawInitialize();
      const response = await fetch(mcp, {
        method,
        headers: {
          accept: "text/event-stream",
          "mcp-session-id": sessionId,
          "mcp-protocol-version": "2025-11-25",
          origin: FOREIGN,
        },
        signal: AbortSignal.timeout(2000),
      });
      expect(response.status).toBe(403);
    });
  });
});

describe("shutdown", () => {
  it("closes every open session, then logs and exits 0 (#4983)", async () => {
    const exit = vi
      .spyOn(process, "exit")
      .mockImplementation(() => undefined as never);
    const first = await connectHttp();
    const second = await connectHttp();
    await app.shutdown();
    expect(log).toHaveBeenCalledWith("Shutting down server...");
    for (const { sessionId } of [first, second]) {
      expect(log).toHaveBeenCalledWith(
        `Closing transport for session ${sessionId}`,
      );
      expect(log).toHaveBeenCalledWith(
        `Transport closed for session ${sessionId}, removing from transports map`,
      );
      // The session is gone: the server answers it as unknown.
      const after = await post(
        { jsonrpc: "2.0", id: 1, method: "ping" },
        sessionId,
      );
      expect(after.status).toBe(404);
    }
    expect(log).toHaveBeenCalledWith("Server shutdown complete");
    expect(exit).toHaveBeenCalledWith(0);
    await first.client.close();
    await second.client.close();
  });

  it("logs a session that fails to close and still exits 0", async () => {
    const exit = vi
      .spyOn(process, "exit")
      .mockImplementation(() => undefined as never);
    const { client, sessionId } = await connectHttp();
    const failure = new Error("close failed");
    vi.spyOn(
      NodeStreamableHTTPServerTransport.prototype,
      "close",
    ).mockRejectedValueOnce(failure);
    await app.shutdown();
    expect(log).toHaveBeenCalledWith(
      `Error closing transport for session ${sessionId}:`,
      failure,
    );
    expect(log).toHaveBeenCalledWith("Server shutdown complete");
    expect(exit).toHaveBeenCalledWith(0);
    await client.close();
  });
});

describe("idle sessions (#5558)", () => {
  const IDLE = 5000;
  const ping = { jsonrpc: "2.0", id: 7, method: "ping" };

  /** Replace the default app with one whose sessions idle out after `timeout`. */
  async function serveWithIdleTimeout(timeout: number) {
    await new Promise((resolve) => http.close(resolve));
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "Date"] });
    app = createApp({ sessionIdleTimeoutMillis: timeout });
    http = app.app.listen(0, "127.0.0.1");
    await once(http, "listening");
    const address = http.address();
    if (address === null || typeof address === "string")
      throw new Error("no port");
    mcp = `http://127.0.0.1:${address.port}/mcp`;
  }

  afterEach(() => {
    vi.useRealTimers();
  });

  it("evicts an abandoned session and releases what it held, leaving one with an open stream alone", async () => {
    await serveWithIdleTimeout(IDLE);
    const timers = vi.getTimerCount();

    // The abandoned session starts a timer of its own, then goes quiet.
    const abandoned = await rawInitialize();
    const toggled = await post(
      {
        jsonrpc: "2.0",
        id: 2,
        method: "tools/call",
        params: { name: "toggle-simulated-logging", arguments: {} },
      },
      abandoned.sessionId,
    );
    await toggled.text();
    expect(vi.getTimerCount()).toBe(timers + 1);

    // The active session keeps its standalone stream open and sends nothing.
    const active = await rawInitialize();
    const controller = new AbortController();
    const stream = await fetch(mcp, {
      headers: {
        accept: "text/event-stream",
        "mcp-session-id": active.sessionId,
        "mcp-protocol-version": "2025-11-25",
      },
      signal: controller.signal,
    });
    expect(stream.status).toBe(200);
    const timersBeforeEviction = vi.getTimerCount();

    vi.advanceTimersByTime(IDLE);
    await vi.waitFor(() =>
      expect(log).toHaveBeenCalledWith(
        `Transport closed for session ${abandoned.sessionId}, removing from transports map`,
      ),
    );
    expect(log).toHaveBeenCalledWith(
      `Session ${abandoned.sessionId} idle for ${IDLE} ms, closing it`,
    );
    // Its cleanup ran: the simulated-logging timer is gone.
    expect(vi.getTimerCount()).toBe(timersBeforeEviction - 1);
    const evicted = await post(ping, abandoned.sessionId);
    expect(evicted.status).toBe(404);
    expect(await evicted.json()).toEqual({ ...SESSION_NOT_FOUND, id: 7 });

    // The session with the open stream was idle just as long, and is served.
    const kept = await post(ping, active.sessionId);
    expect(kept.status).toBe(200);
    await kept.text();
    expect(log).not.toHaveBeenCalledWith(
      `Session ${active.sessionId} idle for ${IDLE} ms, closing it`,
    );

    // Once its stream closes it is idle too, and is evicted in its turn.
    controller.abort();
    await vi.waitFor(() => {
      vi.advanceTimersByTime(IDLE);
      expect(log).toHaveBeenCalledWith(
        `Transport closed for session ${active.sessionId}, removing from transports map`,
      );
    });
    expect((await post(ping, active.sessionId)).status).toBe(404);
  });

  it("keeps a session that is still being used", async () => {
    await serveWithIdleTimeout(IDLE);
    const { sessionId } = await rawInitialize();
    for (let i = 0; i < 3; i++) {
      vi.advanceTimersByTime(IDLE - 1000);
      const response = await post(ping, sessionId);
      expect(response.status).toBe(200);
      await response.text();
    }
    expect(log).not.toHaveBeenCalledWith(
      `Session ${sessionId} idle for ${IDLE} ms, closing it`,
    );
  });

  it("evicts nothing when the timeout is 0", async () => {
    await serveWithIdleTimeout(0);
    expect(vi.getTimerCount()).toBe(0);
    const { sessionId } = await rawInitialize();
    vi.advanceTimersByTime(24 * 60 * 60 * 1000);
    const response = await post(ping, sessionId);
    expect(response.status).toBe(200);
    await response.text();
  });

  it("logs an idle session that fails to close, and evicts it at a later look", async () => {
    await serveWithIdleTimeout(IDLE);
    const { sessionId } = await rawInitialize();
    const failure = new Error("close failed");
    vi.spyOn(
      NodeStreamableHTTPServerTransport.prototype,
      "close",
    ).mockRejectedValueOnce(failure);
    vi.advanceTimersByTime(IDLE);
    await vi.waitFor(() =>
      expect(log).toHaveBeenCalledWith(
        `Error closing idle session ${sessionId}:`,
        failure,
      ),
    );
    // The failed close left the session in place, and still served.
    const held = await post(ping, sessionId);
    expect(held.status).toBe(200);
    await held.text();

    // It is watched again, so the next timeout closes it for real.
    await vi.waitFor(() => {
      vi.advanceTimersByTime(IDLE);
      expect(log).toHaveBeenCalledWith(
        `Transport closed for session ${sessionId}, removing from transports map`,
      );
    });
    expect((await post(ping, sessionId)).status).toBe(404);
  });

  describe("a call still running after its connection drops (#5913)", () => {
    /** Read an SSE response until an event's message satisfies `wanted`. */
    async function readUntil(
      response: Response,
      wanted: (message: { id?: unknown; method?: string }) => boolean,
    ) {
      const reader = response.body!.getReader();
      const decoder = new TextDecoder();
      let text = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) throw new Error(`stream ended without it: ${text}`);
        text += decoder.decode(value, { stream: true });
        // Only whole events: the last piece may still be arriving.
        const events = parseSse(text.slice(0, text.lastIndexOf("\n\n") + 2));
        for (const { data } of events) {
          if (data === "") continue;
          const message = JSON.parse(data);
          if (wanted(message)) return { message, events };
        }
      }
    }

    /**
     * Start a call that runs until the test lets it finish (it waits for the
     * client's answer to an elicitation), then drop its connection. Returns
     * once the server has seen the response close, with the event to resume
     * the stream from and the id of the elicitation to answer.
     */
    async function dropMidCall() {
      const { sessionId } = await rawInitialize({ elicitation: { form: {} } });
      const closed = new Promise<void>((resolve) =>
        http.once("request", (_req, res) => res.once("close", resolve)),
      );
      const controller = new AbortController();
      const response = await fetch(mcp, {
        method: "POST",
        headers: {
          ...JSON_HEADERS,
          "mcp-session-id": sessionId,
          "mcp-protocol-version": "2025-11-25",
        },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 2,
          method: "tools/call",
          params: { name: "trigger-elicitation-request", arguments: {} },
        }),
        signal: controller.signal,
      });
      const { message, events } = await readUntil(
        response,
        ({ method }) => method === "elicitation/create",
      );
      controller.abort();
      await closed;
      return {
        sessionId,
        elicitationId: message.id,
        lastEventId: events[events.length - 1].id!,
      };
    }

    /** Let the idle timeout pass until `sessionId` is evicted. */
    async function expectEvicted(sessionId: string) {
      await vi.waitFor(() => {
        vi.advanceTimersByTime(IDLE);
        expect(log).toHaveBeenCalledWith(
          `Transport closed for session ${sessionId}, removing from transports map`,
        );
      });
      expect((await post(ping, sessionId)).status).toBe(404);
    }

    it("keeps the session, so the client can resume and get the result", async () => {
      await serveWithIdleTimeout(IDLE);
      const { sessionId, elicitationId, lastEventId } = await dropMidCall();
      vi.advanceTimersByTime(10 * IDLE);
      expect(log).not.toHaveBeenCalledWith(
        `Session ${sessionId} idle for ${IDLE} ms, closing it`,
      );

      const resumed = await fetch(mcp, {
        headers: {
          accept: "text/event-stream",
          "mcp-session-id": sessionId,
          "mcp-protocol-version": "2025-11-25",
          "last-event-id": lastEventId,
        },
      });
      expect(resumed.status).toBe(200);
      const answered = await post(
        { jsonrpc: "2.0", id: elicitationId, result: { action: "decline" } },
        sessionId,
      );
      expect(answered.status).toBe(202);
      const { message } = await readUntil(resumed, ({ id }) => id === 2);
      expect(message.result.content[0].text).toContain("declined");

      // The call has settled, so the session can be idle again.
      await expectEvicted(sessionId);
    });

    it("lets the session go once the client cancels the call", async () => {
      await serveWithIdleTimeout(IDLE);
      const { sessionId } = await dropMidCall();
      const cancelled = await post(
        {
          jsonrpc: "2.0",
          method: "notifications/cancelled",
          params: { requestId: 2, reason: "gone" },
        },
        sessionId,
      );
      expect(cancelled.status).toBe(202);
      await expectEvicted(sessionId);
    });

    it("lets the session end at once on a DELETE", async () => {
      await serveWithIdleTimeout(IDLE);
      const { sessionId } = await dropMidCall();
      const ended = await fetch(mcp, {
        method: "DELETE",
        headers: {
          "mcp-session-id": sessionId,
          "mcp-protocol-version": "2025-11-25",
        },
      });
      expect(ended.status).toBe(200);
      expect((await post(ping, sessionId)).status).toBe(404);
      vi.advanceTimersByTime(10 * IDLE);
      expect(log).not.toHaveBeenCalledWith(
        `Session ${sessionId} idle for ${IDLE} ms, closing it`,
      );
    });

    it("does not keep the session for good when the client never answers", async () => {
      await serveWithIdleTimeout(IDLE);
      // Also hold back the one timer that matters: the elicitation's timeout.
      const setTimer = globalThis.setTimeout;
      let expire: (() => void) | undefined;
      vi.spyOn(globalThis, "setTimeout").mockImplementation(((
        fn: () => void,
        ms?: number,
      ) => {
        if (ms !== 10 * 60 * 1000) return setTimer(fn, ms);
        expire = fn;
        return setTimer(() => {}, 0);
      }) as typeof setTimeout);
      const { sessionId } = await dropMidCall();
      vi.advanceTimersByTime(10 * IDLE);
      expect(log).not.toHaveBeenCalledWith(
        `Session ${sessionId} idle for ${IDLE} ms, closing it`,
      );

      // Ten minutes on, the request fails, the call with it, and nothing is
      // left running.
      expire!();
      await expectEvicted(sessionId);
    });
  });

  it("stops looking for idle sessions on shutdown", async () => {
    vi.spyOn(process, "exit").mockImplementation(() => undefined as never);
    await serveWithIdleTimeout(IDLE);
    expect(vi.getTimerCount()).toBe(1);
    await app.shutdown();
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("startStreamableHttpServer", () => {
  afterEach(() => {
    vi.doUnmock("../transports/listen.js");
    vi.resetModules();
    vi.unstubAllEnvs();
  });

  async function start() {
    vi.resetModules();
    const listenOrExit = vi.fn(() => "the http server");
    // Only the bind is stubbed; the host is resolved by the real module.
    vi.doMock("../transports/listen.js", async (importOriginal) => ({
      ...(await importOriginal<typeof import("../transports/listen.js")>()),
      listenOrExit,
    }));
    const { startStreamableHttpServer } =
      await import("../transports/streamableHttp.js");
    const before = process.listeners("SIGINT").length;
    const server = startStreamableHttpServer();
    const added = process.listeners("SIGINT").slice(before);
    for (const listener of added) process.off("SIGINT", listener);
    return { listenOrExit, server, added };
  }

  it("binds PORT when it is set and installs the shutdown handler for SIGINT", async () => {
    vi.stubEnv("PORT", "4568");
    vi.stubEnv("HOST", "");
    const { listenOrExit, server, added } = await start();
    expect(log).toHaveBeenCalledWith("Starting Streamable HTTP server...");
    expect(listenOrExit).toHaveBeenCalledWith(
      expect.any(Function),
      "4568",
      "127.0.0.1",
      "MCP Streamable HTTP Server listening on 127.0.0.1:4568",
    );
    expect(server).toBe("the http server");
    expect(added).toHaveLength(1);
  });

  it("binds 3001 on loopback by default", async () => {
    vi.stubEnv("PORT", "");
    vi.stubEnv("HOST", "");
    const { listenOrExit } = await start();
    expect(listenOrExit).toHaveBeenCalledWith(
      expect.any(Function),
      3001,
      "127.0.0.1",
      "MCP Streamable HTTP Server listening on 127.0.0.1:3001",
    );
  });

  it("binds HOST when it is set, and names it in the listening line", async () => {
    vi.stubEnv("PORT", "");
    vi.stubEnv("HOST", "0.0.0.0");
    const { listenOrExit } = await start();
    expect(listenOrExit).toHaveBeenCalledWith(
      expect.any(Function),
      3001,
      "0.0.0.0",
      "MCP Streamable HTTP Server listening on 0.0.0.0:3001",
    );
  });
});

describe("2026-07-28 clients", () => {
  async function connectModernHttp() {
    const client = new Client(
      { name: "http-modern-test", version: "0.0.0" },
      { versionNegotiation: { mode: { pin: "2026-07-28" } } },
    );
    await client.connect(new StreamableHTTPClientTransport(new URL(mcp)));
    return client;
  }

  it("serves a 2026-07-28 client with no session", async () => {
    const client = await connectModernHttp();
    expect(client.getProtocolEra()).toBe("modern");
    const result = await client.callTool({
      name: "echo",
      arguments: { message: "modern http" },
    });
    expect(result.content).toEqual([
      { type: "text", text: "Echo: modern http" },
    ]);
    await client.close();
  });

  it("serves 2025-era and 2026-07-28 clients from the one endpoint", async () => {
    const legacy = await connectHttp();
    const modern = await connectModernHttp();
    expect(legacy.client.getProtocolEra()).toBe("legacy");
    expect(legacy.sessionId).toMatch(/^[0-9a-f-]{36}$/);
    expect(modern.getProtocolEra()).toBe("modern");
    await Promise.all([legacy.client.close(), modern.close()]);
  });

  it("receives the argument get-header-params marks with x-mcp-header as an Mcp-Param-Region header", async () => {
    const client = await connectModernHttp();
    const result = await client.callTool({
      name: "get-header-params",
      arguments: { region: "eu-west" },
    });
    expect(result.structuredContent).toEqual({
      region: "eu-west",
      regionHeader: "eu-west",
      repeated: ["eu-west"],
    });
    await client.close();
  });

  it("refuses a call whose Mcp-Param-Region header disagrees with the body (-32020)", async () => {
    const response = await fetch(mcp, {
      method: "POST",
      headers: {
        ...JSON_HEADERS,
        "mcp-protocol-version": "2026-07-28",
        "mcp-method": "tools/call",
        "mcp-name": "get-header-params",
        "mcp-param-region": "us-east",
      },
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: 1,
        method: "tools/call",
        params: {
          name: "get-header-params",
          arguments: { region: "eu-west" },
          _meta: {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
          },
        },
      }),
    });
    expect(response.status).toBe(400);
    expect(await response.json()).toMatchObject({
      error: { code: -32020 },
    });
  });

  it.each([
    ["tools", "toolsListChanged", "notifications/tools/list_changed"],
    ["prompts", "promptsListChanged", "notifications/prompts/list_changed"],
    [
      "resources",
      "resourcesListChanged",
      "notifications/resources/list_changed",
    ],
  ] as const)(
    "publishes a %s list change to listen streams, across requests",
    async (list, filter, method) => {
      const listener = await connectModernHttp();
      const caller = await connectModernHttp();
      const arrived = new Promise<void>((resolve) =>
        listener.setNotificationHandler(method, () => resolve()),
      );
      const subscription = await listener.listen({ [filter]: true });
      await caller.callTool({
        name: "trigger-list-changed",
        arguments: { list },
      });
      await arrived;
      await subscription.close();
      await Promise.all([listener.close(), caller.close()]);
    },
  );

  it("publishes a resource update to the listen streams that named the URI", async () => {
    const uri = "demo://resource/dynamic/text/3";
    const listener = await connectModernHttp();
    const arrived = new Promise<string>((resolve) =>
      listener.setNotificationHandler("notifications/resources/updated", (n) =>
        resolve(n.params.uri),
      ),
    );
    const subscription = await listener.listen({
      resourceSubscriptions: [uri],
    });
    await listener.callTool({
      name: "trigger-resource-update",
      arguments: { uri },
    });
    expect(await arrived).toBe(uri);
    await subscription.close();
    await listener.close();
  });

  it("answers a session-less POST that is not JSON with a parse error", async () => {
    const response = await fetch(mcp, {
      method: "POST",
      headers: JSON_HEADERS,
      body: "{not json",
    });
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({
      jsonrpc: "2.0",
      error: {
        code: -32700,
        message: "Parse error: the request body is not valid JSON",
      },
      id: null,
    });
  });

  it.each(["null", '"x"', "42", "true"])(
    "answers a session-less POST of the JSON value %s as an invalid request, not a parse error",
    async (body) => {
      const response = await fetch(mcp, {
        method: "POST",
        headers: JSON_HEADERS,
        body,
      });
      expect(response.status).toBe(400);
      expect(await response.json()).toMatchObject({
        jsonrpc: "2.0",
        error: { code: -32600 },
        id: null,
      });
    },
  );

  it("answers a session-less POST over 4 MiB with 413", async () => {
    const response = await fetch(mcp, {
      method: "POST",
      headers: JSON_HEADERS,
      body: JSON.stringify({ pad: "x".repeat(4 * 1024 * 1024) }),
    });
    expect(response.status).toBe(413);
    expect(await response.json()).toEqual({
      jsonrpc: "2.0",
      error: { code: -32600, message: "Request body too large" },
      id: null,
    });
  });

  it("leaves any other body error to Express", async () => {
    const response = await fetch(mcp, {
      method: "POST",
      headers: { ...JSON_HEADERS, "content-encoding": "bogus" },
      body: "{}",
    });
    expect(response.status).toBe(415);
  });
});
