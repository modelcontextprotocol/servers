/**
 * Pins where a webhook POST may go and what is learned from it (#5687). The
 * sender is driven against real sockets on loopback, with the resolver stood
 * in for, so a test says what a name resolves to and no test needs DNS:
 *
 * - without an allowlist, a host that resolves to any non-public address is
 *   refused on every attempt, and no connection is made. That is what closes
 *   DNS rebinding;
 * - an allowed origin is reached at the address that was checked, under its
 *   own name. The TLS case reads that name out of the raw ClientHello, so it
 *   needs no certificate;
 * - a redirect is returned, never followed, and a failure is only ever one of
 *   the extension's categories.
 */
import { once } from "node:events";
import { createServer, type RequestListener, type Server } from "node:http";
import {
  createServer as createTcpServer,
  getDefaultAutoSelectFamily,
  setDefaultAutoSelectFamily,
  type AddressInfo,
  type Server as TcpServer,
} from "node:net";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  createWebhookSender,
  MAX_RESPONSE_BYTES,
  parseAllowedOrigins,
  SEND_TIMEOUT_MS,
  type SendRequest,
} from "../server/webhook-sender.js";

const servers: Array<Server | TcpServer> = [];

afterEach(async () => {
  for (const server of servers.splice(0)) {
    if ("closeAllConnections" in server) server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
  vi.useRealTimers();
});

async function listen<T extends Server | TcpServer>(
  server: T,
): Promise<number> {
  servers.push(server);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  return (server.address() as AddressInfo).port;
}

/** Serve `handler` on a free loopback port. */
const serve = (handler: RequestListener) => listen(createServer(handler));

function requestTo(url: string, over: Partial<SendRequest> = {}): SendRequest {
  return {
    url: new URL(url),
    headers: { "webhook-id": "msg_1" },
    body: '{"hello":"wörld"}',
    signal: new AbortController().signal,
    readBody: true,
    ...over,
  };
}

/** A resolver that answers every name with these addresses. */
const resolveTo =
  (...addresses: string[]) =>
  async () =>
    addresses.map((address) => ({
      address,
      family: address.includes(":") ? 6 : 4,
    }));

describe("without an allowlist", () => {
  const refused = { error: "connection_refused" };

  it.each([
    ["loopback", "127.0.0.1"],
    ["private", "10.1.2.3"],
    ["cloud metadata", "169.254.169.254"],
    ["IPv6 loopback", "::1"],
    ["IPv4-mapped loopback", "::ffff:127.0.0.1"],
  ])("refuses a host that resolves to a %s address", async (_kind, address) => {
    const send = createWebhookSender(new Set(), resolveTo(address));
    expect(await send(requestTo("https://rebind.example/hook"))).toEqual(
      refused,
    );
  });

  it("refuses a host when only one of its addresses is not public", async () => {
    const send = createWebhookSender(
      new Set(),
      resolveTo("93.184.216.34", "127.0.0.1"),
    );
    expect(await send(requestTo("https://mixed.example/hook"))).toEqual(
      refused,
    );
  });

  it("checks the address again on every attempt", async () => {
    let connections = 0;
    const port = await listen(
      createTcpServer((socket) => {
        connections++;
        socket.destroy();
      }),
    );
    const resolve = vi.fn(resolveTo("127.0.0.1"));
    const send = createWebhookSender(new Set(), resolve);
    const request = requestTo(`https://rebind.example:${port}/hook`);
    expect(await send(request)).toEqual(refused);
    expect(await send(request)).toEqual(refused);
    expect(resolve).toHaveBeenCalledTimes(2);
    expect(connections).toBe(0);
  });

  it("refuses an IP literal, resolving as the system does", async () => {
    const send = createWebhookSender(new Set());
    expect(await send(requestTo("https://[::1]:9/hook"))).toEqual(refused);
  });

  it("never sends plain http, even to a public address", async () => {
    const send = createWebhookSender(new Set(), resolveTo("93.184.216.34"));
    expect(await send(requestTo("http://plain.example/hook"))).toEqual(refused);
  });

  it("refuses a host that does not resolve", async () => {
    const none = createWebhookSender(new Set(), resolveTo());
    expect(await none(requestTo("https://none.example/"))).toEqual(refused);
    const failing = createWebhookSender(new Set(), async () => {
      throw Object.assign(new Error("no such host"), { code: "ENOTFOUND" });
    });
    expect(await failing(requestTo("https://none.example/"))).toEqual(refused);
  });
});

describe("to an allowed origin", () => {
  it("POSTs the body as JSON, and returns the answer", async () => {
    let seen: unknown;
    const port = await serve((req, res) => {
      const chunks: Buffer[] = [];
      req.on("data", (chunk: Buffer) => chunks.push(chunk));
      req.on("end", () => {
        seen = {
          method: req.method,
          path: req.url,
          host: req.headers.host,
          type: req.headers["content-type"],
          id: req.headers["webhook-id"],
          body: Buffer.concat(chunks).toString("utf8"),
        };
        res.writeHead(202).end("taken");
      });
    });
    const origin = `http://localhost:${port}`;
    const send = createWebhookSender(new Set([origin]), resolveTo("127.0.0.1"));
    expect(await send(requestTo(`${origin}/hook?a=1`))).toEqual({
      status: 202,
      body: "taken",
    });
    expect(seen).toEqual({
      method: "POST",
      path: "/hook?a=1",
      host: `localhost:${port}`,
      type: "application/json",
      id: "msg_1",
      body: '{"hello":"wörld"}',
    });
  });

  it("connects to the checked address under the original name, TLS included", async () => {
    let greet: (hello: Buffer) => void;
    const hello = new Promise<Buffer>((resolve) => (greet = resolve));
    const port = await listen(
      createTcpServer((socket) => {
        socket.on("error", () => {});
        socket.once("data", (data) => {
          greet(data);
          socket.destroy();
        });
      }),
    );
    const origin = `https://receiver.example:${port}`;
    const send = createWebhookSender(new Set([origin]), resolveTo("127.0.0.1"));
    expect(await send(requestTo(`${origin}/hook`))).toEqual({
      error: "connection_refused",
    });
    // The server name of a ClientHello is in the clear.
    expect((await hello).toString("latin1")).toContain("receiver.example");
  });

  it("connects to the checked address when Node asks for a single one", async () => {
    const port = await serve((_req, res) => res.end("ok"));
    const origin = `http://localhost:${port}`;
    const send = createWebhookSender(new Set([origin]), resolveTo("127.0.0.1"));
    const before = getDefaultAutoSelectFamily();
    setDefaultAutoSelectFamily(false);
    try {
      expect(await send(requestTo(origin))).toEqual({
        status: 200,
        body: "ok",
      });
    } finally {
      setDefaultAutoSelectFamily(before);
    }
  });

  it("holds an http origin to loopback when it resolves", async () => {
    const send = createWebhookSender(
      new Set(["http://localhost:4000"]),
      resolveTo("10.0.0.5"),
    );
    expect(await send(requestTo("http://localhost:4000/hook"))).toEqual({
      error: "connection_refused",
    });
  });

  it("returns a redirect without following it", async () => {
    const paths: string[] = [];
    const port = await serve((req, res) => {
      paths.push(req.url!);
      res.writeHead(307, { location: "/elsewhere" }).end();
    });
    const origin = `http://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    expect(await send(requestTo(`${origin}/hook`))).toMatchObject({
      status: 307,
    });
    expect(paths).toEqual(["/hook"]);
  });

  it("takes the status alone when the body does not matter, even one that never ends", async () => {
    const port = await serve((_req, res) => {
      res.writeHead(200);
      res.write("and so on");
    });
    const origin = `http://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    expect(await send(requestTo(origin, { readBody: false }))).toEqual({
      status: 200,
      body: "",
    });
  });

  it("stops reading a body past its limit", async () => {
    const port = await serve((_req, res) => {
      res.writeHead(200);
      res.write("x".repeat(MAX_RESPONSE_BYTES + 1));
      // Never ended: only the limit can finish the read.
    });
    const origin = `http://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    const outcome = await send(requestTo(origin));
    expect(outcome).toMatchObject({ status: 200 });
    expect("body" in outcome && outcome.body.length).toBeGreaterThan(
      MAX_RESPONSE_BYTES,
    );
  });
});

describe("failures", () => {
  it("reports a closed port as connection_refused", async () => {
    const port = await listen(createTcpServer());
    await new Promise((resolve) => servers.pop()!.close(resolve));
    const origin = `http://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    expect(await send(requestTo(origin))).toEqual({
      error: "connection_refused",
    });
  });

  it("reports an answer cut off midway as connection_refused", async () => {
    const port = await serve((_req, res) => {
      res.writeHead(200, { "content-length": "100" });
      res.write("partial", () => res.destroy());
    });
    const origin = `http://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    expect(await send(requestTo(origin))).toEqual({
      error: "connection_refused",
    });
  });

  it("reports an endpoint that does not speak TLS as tls_error", async () => {
    const port = await listen(
      createTcpServer((socket) => {
        socket.on("error", () => {});
        socket.once("data", () =>
          socket.end("HTTP/1.1 400 Bad Request\r\n\r\n"),
        );
      }),
    );
    const origin = `https://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    expect(await send(requestTo(origin))).toEqual({ error: "tls_error" });
  });

  it("reports an endpoint that does not answer in time as timeout", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    let arrived: () => void;
    const arrival = new Promise<void>((resolve) => (arrived = resolve));
    const port = await serve(() => arrived());
    const origin = `http://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    const outcome = send(requestTo(origin));
    await arrival;
    vi.advanceTimersByTime(SEND_TIMEOUT_MS);
    expect(await outcome).toEqual({ error: "timeout" });
  });

  it("bounds a name lookup that never settles by the same deadline", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const send = createWebhookSender(new Set(), () => new Promise(() => {}));
    const outcome = send(requestTo("https://slow.example/"));
    vi.advanceTimersByTime(SEND_TIMEOUT_MS);
    expect(await outcome).toEqual({ error: "timeout" });
    expect(vi.getTimerCount()).toBe(0);
  });

  it("abandons the attempt when its signal aborts", async () => {
    const ending = new AbortController();
    let arrived: () => void;
    const arrival = new Promise<void>((resolve) => (arrived = resolve));
    const port = await serve(() => arrived());
    const origin = `http://127.0.0.1:${port}`;
    const send = createWebhookSender(new Set([origin]));
    const outcome = send(requestTo(origin, { signal: ending.signal }));
    await arrival;
    ending.abort();
    expect(await outcome).toEqual({ error: "connection_refused" });
  });

  it("handles a lookup that fails after its signal had already aborted", async () => {
    const send = createWebhookSender(new Set(), async () => {
      throw new Error("no such host");
    });
    // An unhandled rejection would fail the run.
    expect(
      await send(
        requestTo("https://none.example/", { signal: AbortSignal.abort() }),
      ),
    ).toEqual({ error: "connection_refused" });
  });
});

describe("parseAllowedOrigins", () => {
  it("reads a comma-separated list, and nothing from an unset variable", () => {
    expect(parseAllowedOrigins(undefined)).toEqual(new Set());
    expect(parseAllowedOrigins("")).toEqual(new Set());
    expect(
      parseAllowedOrigins(
        "http://127.0.0.1:4000, http://localhost:4001/,http://[::1]:4002,https://receiver.internal,",
      ),
    ).toEqual(
      new Set([
        "http://127.0.0.1:4000",
        "http://localhost:4001",
        "http://[::1]:4002",
        "https://receiver.internal",
      ]),
    );
  });

  it.each([
    ["not a URL", "receiver.internal"],
    ["a URL with a path", "https://receiver.internal/hooks"],
    ["a URL with credentials", "https://a:b@receiver.internal"],
    ["another scheme", "ftp://receiver.internal"],
    ["http to a host that is not loopback", "http://receiver.internal"],
    ["http to a name that only starts like one", "http://127.0.0.1.example"],
  ])("refuses %s", (_case, value) => {
    expect(() => parseAllowedOrigins(value)).toThrow(
      /EVENTS_WEBHOOK_ALLOWED_ORIGINS/,
    );
  });
});
