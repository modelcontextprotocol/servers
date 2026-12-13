/**
 * End-to-end tests for the Events extension's webhook delivery (#5687): the
 * Streamable HTTP app with bearer authentication, raw 2026-07-28 requests to
 * it, and a real HTTP receiver on loopback that it verifies and delivers to.
 *
 * `events-webhook.test.ts` steps the delivery rules with a faked clock and an
 * endpoint in memory. These cover what that leaves out: the principal coming
 * from the token, subscriptions outliving the request that made them, the raw
 * bytes a receiver has to verify, the loopback allowlist, and shutdown. Every
 * wait is for a request to arrive; none is for time to pass.
 */
import { once } from "node:events";
import { createServer, type IncomingHttpHeaders, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { resetEvents } from "../server/events.js";
import { WebhookSubscriptions } from "../server/webhook-subscriptions.js";
import { parseAuthTokens } from "../transports/bearer-auth.js";
import {
  createApp,
  type StreamableHttpApp,
} from "../transports/streamableHttp.js";
import { newSecret, verifySignature } from "./webhook-endpoint.js";

type Json = Record<string, unknown>;
type Post = { headers: IncomingHttpHeaders; raw: string; body: Json };

const TOKENS = {
  alice: "alice-token-0123456789",
  bob: "bob-token-0123456789",
};

let app: StreamableHttpApp;
let webhooks: WebhookSubscriptions;
let http: Server;
let receiver: Server;
let mcp: string;
let hook: string;
let logged: string;
const secret = newSecret();

/** POSTs the receiver has taken and no test has read, and who waits for one. */
let arrived: Post[];
let waiting: Array<(post: Post) => void>;

/** The receiver's next delivery; verifications are answered, not returned. */
const nextDelivery = () =>
  new Promise<Post>((resolve) => {
    const post = arrived.shift();
    if (post) resolve(post);
    else waiting.push(resolve);
  });

async function listen(server: Server): Promise<string> {
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
}

async function shut(server: Server): Promise<void> {
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
}

/** Send one 2026-07-28 request, and return its JSON-RPC response. */
async function rpc(token: string, method: string, params: Json): Promise<Json> {
  const response = await fetch(mcp, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      accept: "application/json, text/event-stream",
      "mcp-protocol-version": "2026-07-28",
      "mcp-method": method,
      ...(params.name !== undefined && { "mcp-name": String(params.name) }),
      authorization: `Bearer ${token}`,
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
  const text = await response.text();
  // The response is JSON, or the last event of an SSE stream.
  const data = text.startsWith("{")
    ? text
    : text.slice(text.lastIndexOf("data: ") + "data: ".length);
  return JSON.parse(data) as Json;
}

const subscribe = (over: Json = {}) => ({
  name: "custom-event",
  delivery: { mode: "webhook", url: hook, secret },
  ...over,
});

beforeEach(async () => {
  logged = "";
  const record = (...args: unknown[]) => void (logged += args.join(" "));
  vi.spyOn(console, "log").mockImplementation(record);
  vi.spyOn(console, "error").mockImplementation(record);
  arrived = [];
  waiting = [];
  receiver = createServer((req, res) => {
    const chunks: Buffer[] = [];
    req.on("data", (chunk: Buffer) => chunks.push(chunk));
    req.on("end", () => {
      const raw = Buffer.concat(chunks).toString("utf8");
      const body = JSON.parse(raw) as Json;
      if (!verifySignature(secret, req.headers, raw)) {
        res.writeHead(401).end();
      } else if (body.type === "verification") {
        res.end(JSON.stringify({ challenge: body.challenge }));
      } else {
        res.writeHead(204).end();
        const post = { headers: req.headers, raw, body };
        const next = waiting.shift();
        if (next) next(post);
        else arrived.push(post);
      }
    });
  });
  const origin = await listen(receiver);
  hook = `${origin}/hooks/a`;
  webhooks = new WebhookSubscriptions({ allowedOrigins: new Set([origin]) });
  app = createApp({
    authTokens: parseAuthTokens(`alice:${TOKENS.alice},bob:${TOKENS.bob}`),
    webhooks,
  });
  http = createServer(app.app);
  mcp = `${await listen(http)}/mcp`;
});

afterEach(async () => {
  webhooks.close();
  await shut(http);
  await shut(receiver);
  resetEvents();
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
});

describe("webhook delivery over Streamable HTTP", () => {
  it("delivers what another request raises, signed over the raw body, and stops when unsubscribed", async () => {
    const subscribed = await rpc(TOKENS.alice, "events/subscribe", subscribe());
    const { id } = subscribed.result as Json;
    await rpc(TOKENS.bob, "tools/call", {
      name: "trigger-event",
      arguments: { message: "naïve ✓" },
    });
    const { headers, raw, body } = await nextDelivery();
    expect(body.data).toEqual({ message: "naïve ✓", severity: "info" });
    expect(headers["content-type"]).toBe("application/json");
    expect(headers["x-mcp-subscription-id"]).toBe(id);
    expect(verifySignature(secret, headers, raw)).toBe(true);

    // The key includes the principal, so bob's unsubscribe matches nothing.
    const { mode: _mode, secret: _secret, ...delivery } = subscribe().delivery;
    const target = { name: "custom-event", delivery };
    expect(await rpc(TOKENS.bob, "events/unsubscribe", target)).toMatchObject({
      error: { code: -32023 },
    });
    expect(webhooks.size).toBe(1);
    expect(
      await rpc(TOKENS.alice, "events/unsubscribe", target),
    ).not.toHaveProperty("error");
    expect(webhooks.size).toBe(0);
    // Neither credential reached the log.
    expect(logged).not.toContain("token-0");
    expect(logged).not.toContain("whsec_");
  });

  it("refuses a receiver that cannot verify the signature, and one on an origin not allowed", async () => {
    const unverifiable = await rpc(
      TOKENS.alice,
      "events/subscribe",
      subscribe({
        delivery: { mode: "webhook", url: hook, secret: newSecret() },
      }),
    );
    expect(unverifiable).toMatchObject({
      error: { code: -32027, data: { reason: "http_4xx" } },
    });

    // An https URL is accepted, but loopback is not a public address.
    const url = hook.replace("http:", "https:");
    const notPublic = await rpc(
      TOKENS.alice,
      "events/subscribe",
      subscribe({ delivery: { mode: "webhook", url, secret } }),
    );
    expect(notPublic).toMatchObject({
      error: { code: -32027, data: { reason: "connection_refused" } },
    });
  });

  it("ends every subscription on shutdown", async () => {
    const exit = vi
      .spyOn(process, "exit")
      .mockImplementation(() => undefined as never);
    await rpc(TOKENS.alice, "events/subscribe", subscribe());
    expect(webhooks.size).toBe(1);
    await app.shutdown();
    expect(webhooks.size).toBe(0);
    expect(exit).toHaveBeenCalledWith(0);
  });
});

describe("configuration from the environment", () => {
  it("reads the tokens and the allowed origins", async () => {
    vi.stubEnv("MCP_AUTH_TOKENS", `carol:carol-${TOKENS.alice}`);
    vi.stubEnv("EVENTS_WEBHOOK_ALLOWED_ORIGINS", new URL(hook).origin);
    await shut(http);
    app = createApp();
    http = createServer(app.app);
    mcp = `${await listen(http)}/mcp`;
    const exit = vi
      .spyOn(process, "exit")
      .mockImplementation(() => undefined as never);
    expect(
      await rpc(`carol-${TOKENS.alice}`, "events/subscribe", subscribe()),
    ).toMatchObject({ result: { cursor: null } });
    await app.shutdown();
    expect(exit).toHaveBeenCalled();
  });

  it("refuses to start on an allowlist entry that is not an origin", () => {
    vi.stubEnv("EVENTS_WEBHOOK_ALLOWED_ORIGINS", "http://receiver.internal");
    expect(() => createApp()).toThrow(/EVENTS_WEBHOOK_ALLOWED_ORIGINS/);
  });

  it("answers Forbidden, and serves everyone, when no tokens are configured", async () => {
    await shut(http);
    app = createApp();
    http = createServer(app.app);
    mcp = `${await listen(http)}/mcp`;
    expect(
      await rpc("anything", "events/subscribe", subscribe()),
    ).toMatchObject({ error: { code: -32024 } });
  });
});
