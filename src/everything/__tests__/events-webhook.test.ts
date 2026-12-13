/**
 * Protocol-level tests for the Events extension's webhook delivery (#5687):
 * `events/subscribe`, `events/unsubscribe` and what is POSTed as a result.
 *
 * Each session is a raw 2026-07-28 peer (`connectRaw`) of a server built for
 * an authenticated principal, as the Streamable HTTP transport builds one.
 * The sessions of a test share one `WebhookSubscriptions`, as the requests to
 * one HTTP app do, and it posts to an endpoint that answers from memory. The
 * clock is faked, so retries, throttling and expiry are stepped to exactly.
 * The real transport, authentication and network are covered end to end in
 * `events-webhook-http.test.ts`.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { connectRaw, type RawSession } from "./harness.js";
import {
  EVENTS_EXTENSION,
  RETAINED_TICKS,
  resetEvents,
  TICK_PERIOD_MS,
} from "../server/events.js";
import {
  MAX_ATTEMPTS_PER_WINDOW,
  RATE_WINDOW_MS,
  RETRY_DELAYS_MS,
} from "../server/webhook-outbox.js";
import type { SendOutcome } from "../server/webhook-sender.js";
import {
  canonicalJson,
  DEFAULT_TTL_MS,
  MAX_HELD_MESSAGES,
  MAX_SUBSCRIPTIONS,
  MAX_SUBSCRIPTIONS_PER_PRINCIPAL,
  MAX_TTL_MS,
  MAX_VERIFICATIONS_PER_HOST,
  MAX_VERIFICATIONS_PER_PRINCIPAL,
  MIN_TTL_MS,
  ROTATION_GRACE_MS,
  WebhookSubscriptions,
} from "../server/webhook-subscriptions.js";
import { FakeEndpoint, newSecret } from "./webhook-endpoint.js";

type Json = Record<string, unknown>;

const CAPABILITIES = { extensions: { [EVENTS_EXTENSION]: {} } };
const HOOK = "https://receiver.example/hook";
const OK: SendOutcome = { status: 204, body: "" };

/** The tick that has just happened when each test starts. */
const HEAD = 360_000_003;
const OFFSET_MS = 2_000;
const START = HEAD * TICK_PERIOD_MS + OFFSET_MS;
/** From the start of a test to just after the next tick. */
const TO_NEXT_TICK = TICK_PERIOD_MS - OFFSET_MS;
const cursor = (tick: number) => `clock-tick:${tick}`;
const iso = (ms: number) => new Date(ms).toISOString();

const secret = newSecret();
let endpoint: FakeEndpoint;
let webhooks: WebhookSubscriptions;
const open: RawSession[] = [];

/** A session of `principal`, or of nobody. */
async function as(principal?: string): Promise<RawSession> {
  const session = await connectRaw(CAPABILITIES, { principal, webhooks });
  open.push(session);
  return session;
}

/** The params of an `events/subscribe`, with the given members replaced. */
function subscription(over: Json = {}): Json {
  const { url, secret: own, ...rest } = over;
  return {
    name: "clock-tick",
    delivery: { mode: "webhook", url: url ?? HOOK, secret: own ?? secret },
    ...rest,
  };
}

/** The params of the matching `events/unsubscribe`. */
const unsubscription = (over: Json = {}): Json => ({
  name: "clock-tick",
  delivery: { url: HOOK },
  ...over,
});

/** The error of a request that must fail. */
async function errorOf(
  session: RawSession,
  method: string,
  params: Json,
): Promise<Json> {
  const response = await session.request(method, params);
  expect(response.result).toBeUndefined();
  return response.error as Json;
}

/** Let deliveries that are due run, and their answers arrive. */
const settle = (ms = 0) => vi.advanceTimersByTimeAsync(ms);

const textOf = (result: Json) =>
  (result.content as Array<{ text: string }>)[0].text;

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  vi.setSystemTime(START);
  endpoint = new FakeEndpoint();
  webhooks = new WebhookSubscriptions({
    allowedOrigins: new Set(),
    send: endpoint.send,
  });
});

afterEach(async () => {
  for (const session of open.splice(0)) await session.close();
  webhooks.close();
  // Every timer belongs to a subscription, and close() ended them all.
  expect(vi.getTimerCount()).toBe(0);
  resetEvents();
  vi.useRealTimers();
});

describe("authorization", () => {
  it("advertises webhook delivery only to a principal", async () => {
    const deliveries = async (session: RawSession) =>
      ((await session.result("events/list")).events as Json[]).map((e) => [
        e.name,
        e.delivery,
      ]);
    expect(await deliveries(await as("alice"))).toEqual([
      ["clock-tick", ["poll", "push", "webhook"]],
      ["custom-event", ["push", "webhook"]],
    ]);
    expect(await deliveries(await as())).toEqual([
      ["clock-tick", ["poll", "push"]],
      ["custom-event", ["push"]],
    ]);
  });

  it("answers Forbidden without a principal, whatever else is wrong, and contacts nobody", async () => {
    const nobody = await as();
    for (const [method, params] of [
      ["events/subscribe", subscription()],
      ["events/subscribe", {}],
      ["events/unsubscribe", unsubscription()],
    ] as const) {
      expect(await errorOf(nobody, method, params)).toMatchObject({
        code: -32024,
        message: "Forbidden",
      });
    }
    expect(endpoint.verifications).toEqual([]);
  });
});

describe("events/subscribe validation", () => {
  it.each([
    ["an unknown event type", { name: "nope" }, -32023],
    ["another delivery mode", { delivery: { mode: "push" } }, -32602],
    ["no delivery at all", { delivery: undefined }, -32602],
    ["arguments the type refuses", { arguments: { everyNth: 0 } }, -32602],
    ["a cursor the server never minted", { cursor: "bogus" }, -32602],
    ["a lifetime that is not an integer", { ttlMs: "1h" }, -32602],
    ["a lifetime of nothing", { ttlMs: 0 }, -32602],
    ["a negative lifetime", { ttlMs: -1 }, -32602],
    ["plain http", { url: "http://receiver.example/hook" }, -32602],
    ["a relative URL", { url: "/hook" }, -32602],
    ["credentials in the URL", { url: "https://a:b@receiver.example" }, -32602],
    ["a secret without its prefix", { secret: "c2VjcmV0" }, -32602],
    ["a secret that is too short", { secret: "whsec_c2VjcmV0" }, -32602],
  ])("refuses %s before contacting the endpoint", async (_case, over, code) => {
    const alice = await as("alice");
    const error = await errorOf(alice, "events/subscribe", subscription(over));
    expect(error.code).toBe(code);
    // Neither the secret nor the URL's credentials come back in the message.
    expect(error.message).not.toMatch(/whsec_c2Vj|c2VjcmV0|a:b/);
    expect(endpoint.verifications).toEqual([]);
    expect(webhooks.size).toBe(0);
  });

  it("accepts http for an allowed origin only", () => {
    const local = new WebhookSubscriptions({
      allowedOrigins: new Set(["http://127.0.0.1:4000"]),
      send: endpoint.send,
    });
    expect(local.callbackUrl("http://127.0.0.1:4000/a#b").href).toBe(
      "http://127.0.0.1:4000/a",
    );
    expect(() => local.callbackUrl("http://127.0.0.1:4001/a")).toThrow(
      /must use https/,
    );
  });
});

describe("endpoint verification", () => {
  it("sends a signed challenge and starts only once it is echoed", async () => {
    const alice = await as("alice");
    const result = await alice.result("events/subscribe", subscription());
    expect(endpoint.verifications).toHaveLength(1);
    const [challenge] = endpoint.verifications;
    expect(challenge.url).toBe(HOOK);
    expect(challenge.body).toEqual({
      type: "verification",
      challenge: expect.stringMatching(/^[\w-]{43}$/),
    });
    expect(challenge.headers["webhook-id"]).toMatch(/^msg_verification_/);
    expect(challenge.headers["x-mcp-subscription-id"]).toBe(result.id);
    expect(challenge.signedWith(secret)).toBe(true);
  });

  it.each<[string, SendOutcome, string]>([
    ["does not echo it", { status: 200, body: "{}" }, "challenge_failed"],
    [
      "echoes another",
      { status: 200, body: '{"challenge":"x"}' },
      "challenge_failed",
    ],
    ["answers no JSON", { status: 200, body: "ok" }, "challenge_failed"],
    ["answers null", { status: 200, body: "null" }, "challenge_failed"],
    ["redirects", { status: 302, body: "" }, "challenge_failed"],
    ["answers 404", { status: 404, body: "internal detail" }, "http_4xx"],
    ["answers 500", { status: 500, body: "internal detail" }, "http_5xx"],
    ["is unreachable", { error: "connection_refused" }, "connection_refused"],
    ["does not answer in time", { error: "timeout" }, "timeout"],
    ["fails TLS", { error: "tls_error" }, "tls_error"],
  ])("refuses an endpoint that %s", async (_case, outcome, reason) => {
    endpoint.verify = () => outcome;
    const alice = await as("alice");
    const error = await errorOf(alice, "events/subscribe", subscription());
    expect(error).toMatchObject({ code: -32027, data: { reason } });
    expect(JSON.stringify(error)).not.toContain("internal detail");
    expect(webhooks.size).toBe(0);
    await settle(TICK_PERIOD_MS);
    expect(endpoint.deliveries).toEqual([]);
  });

  it("is not repeated for the same principal and URL, and is for another principal", async () => {
    const alice = await as("alice");
    await alice.result("events/subscribe", subscription());
    await alice.result("events/subscribe", subscription());
    await alice.result(
      "events/subscribe",
      subscription({ arguments: { everyNth: 2 } }),
    );
    expect(endpoint.verifications).toHaveLength(1);
    const bob = await as("bob");
    await bob.result("events/subscribe", subscription());
    expect(endpoint.verifications).toHaveLength(2);
  });

  it("creates nothing when the client cancels while the endpoint is being verified", async () => {
    const alice = await as("alice");
    let echo: () => void = () => {};
    endpoint.verify = ({ body }) =>
      new Promise((resolve) => {
        echo = () =>
          resolve({
            status: 200,
            body: JSON.stringify({ challenge: body.challenge }),
          });
      });
    void alice.request("events/subscribe", subscription());
    await settle();
    await alice.notify("notifications/cancelled", {
      requestId: alice.lastRequestId(),
    });
    await settle();
    echo();
    await settle();
    expect(webhooks.size).toBe(0);
  });

  it("limits verifications per destination host and per principal", async () => {
    endpoint.verify = () => ({ status: 404, body: "" });
    const alice = await as("alice");
    const tryHost = (host: string, i: number) =>
      errorOf(
        alice,
        "events/subscribe",
        subscription({ url: `https://${host}/${i}` }),
      );
    for (let i = 0; i < MAX_VERIFICATIONS_PER_HOST; i++) {
      expect((await tryHost("victim.example", i)).code).toBe(-32027);
    }
    expect(await tryHost("victim.example", 99)).toMatchObject({
      code: -32025,
      data: { limit: "verifications", max: MAX_VERIFICATIONS_PER_HOST },
    });
    for (
      let i = MAX_VERIFICATIONS_PER_HOST;
      i < MAX_VERIFICATIONS_PER_PRINCIPAL;
      i++
    ) {
      expect((await tryHost(`host-${i}.example`, i)).code).toBe(-32027);
    }
    expect(await tryHost("one-more.example", 0)).toMatchObject({
      code: -32025,
      data: { limit: "verifications", max: MAX_VERIFICATIONS_PER_PRINCIPAL },
    });
    expect(endpoint.verifications).toHaveLength(
      MAX_VERIFICATIONS_PER_PRINCIPAL,
    );
    await settle(60_000);
    expect((await tryHost("victim.example", 100)).code).toBe(-32027);
  });
});

describe("subscription identity", () => {
  it("gives a stable id, whatever the order of the arguments", async () => {
    const alice = await as("alice");
    const subscribe = async (args: Json, over: Json = {}) =>
      (
        await alice.result(
          "events/subscribe",
          subscription({ arguments: args, ...over }),
        )
      ).id;
    const id = await subscribe({ everyNth: 2, label: "a" });
    expect(id).toMatch(/^sub_[0-9a-f]{32}$/);
    expect(await subscribe({ label: "a", everyNth: 2 })).toBe(id);
    // A fragment is never sent, so it is the same endpoint.
    expect(
      await subscribe({ everyNth: 2, label: "a" }, { url: `${HOOK}#x` }),
    ).toBe(id);
    expect(webhooks.size).toBe(1);
    expect(await subscribe({ everyNth: 2, label: "b" })).not.toBe(id);
    expect(
      await subscribe({ everyNth: 2, label: "a" }, { url: `${HOOK}2` }),
    ).not.toBe(id);
    expect(webhooks.size).toBe(3);
  });

  it("orders keys at every depth in canonical JSON, and leaves arrays alone", () => {
    expect(canonicalJson({ b: [{ d: 1, c: null }, 2], a: "x" })).toBe(
      '{"a":"x","b":[{"c":null,"d":1},2]}',
    );
  });

  it("keeps principals apart: neither can end or re-key the other's subscription", async () => {
    const alice = await as("alice");
    const bob = await as("bob");
    const mine = await alice.result("events/subscribe", subscription());
    expect(
      await errorOf(bob, "events/unsubscribe", unsubscription()),
    ).toMatchObject({ code: -32023, data: { kind: "subscription" } });
    const bobs = newSecret();
    const his = await bob.result(
      "events/subscribe",
      subscription({ secret: bobs }),
    );
    expect(his.id).not.toBe(mine.id);
    await settle(TO_NEXT_TICK);
    const byId = new Map(
      endpoint.deliveries.map((d) => [d.headers["x-mcp-subscription-id"], d]),
    );
    expect(byId.get(String(mine.id))!.signedWith(secret)).toBe(true);
    expect(byId.get(String(mine.id))!.signedWith(bobs)).toBe(false);
    expect(byId.get(String(his.id))!.signedWith(bobs)).toBe(true);
  });
});

describe("lifetime", () => {
  it.each([
    ["the default when none is suggested", undefined, DEFAULT_TTL_MS],
    ["the suggestion within its bounds", 120_000, 120_000],
    ["its minimum for less", 1, MIN_TTL_MS],
    ["its maximum for more", 10 * MAX_TTL_MS, MAX_TTL_MS],
    ["a finite lifetime when asked for no expiry", null, MAX_TTL_MS],
  ])("grants %s", async (_case, ttlMs, granted) => {
    const alice = await as("alice");
    const result = await alice.result(
      "events/subscribe",
      subscription({ ttlMs }),
    );
    expect(result.refreshBefore).toBe(iso(START + granted));
  });

  it("expires a subscription that is not refreshed, and keeps one that is", async () => {
    const alice = await as("alice");
    const params = subscription({
      ttlMs: MIN_TTL_MS,
      arguments: { label: "a" },
    });
    await alice.result("events/subscribe", params);
    await alice.result("events/subscribe", subscription({ ttlMs: MIN_TTL_MS }));
    await settle(MIN_TTL_MS - 1_000);
    const refreshed = await alice.result("events/subscribe", params);
    expect(refreshed.refreshBefore).toBe(iso(START + 2 * MIN_TTL_MS - 1_000));
    await settle(1_000);
    expect(webhooks.size).toBe(1);
    await settle(MIN_TTL_MS);
    expect(webhooks.size).toBe(0);
    const before = endpoint.deliveries.length;
    await settle(2 * TICK_PERIOD_MS);
    expect(endpoint.deliveries).toHaveLength(before);
  });

  it("ends at once on events/unsubscribe", async () => {
    const alice = await as("alice");
    await alice.result("events/subscribe", subscription());
    const result = await alice.result("events/unsubscribe", unsubscription());
    expect(Object.keys(result).filter((k) => k !== "_meta")).toEqual([
      "resultType",
    ]);
    await settle(2 * TICK_PERIOD_MS);
    expect(endpoint.deliveries).toEqual([]);
    expect(
      await errorOf(alice, "events/unsubscribe", unsubscription()),
    ).toMatchObject({ code: -32023, data: { kind: "subscription" } });
    expect(
      await errorOf(
        alice,
        "events/unsubscribe",
        unsubscription({ name: "nope" }),
      ),
    ).toMatchObject({ code: -32023, data: { kind: "event" } });
  });
});

describe("limits", () => {
  it("holds so many subscriptions per principal, and a place is freed when one ends", async () => {
    const alice = await as("alice");
    const nth = (everyNth: number) => ({ arguments: { everyNth } });
    for (let i = 1; i <= MAX_SUBSCRIPTIONS_PER_PRINCIPAL; i++) {
      await alice.result("events/subscribe", subscription(nth(i)));
    }
    expect(
      await errorOf(alice, "events/subscribe", subscription(nth(99))),
    ).toMatchObject({
      code: -32025,
      data: { limit: "subscriptions", max: MAX_SUBSCRIPTIONS_PER_PRINCIPAL },
    });
    // A refresh needs no new place.
    await alice.result("events/subscribe", subscription(nth(1)));
    await alice.result("events/unsubscribe", unsubscription(nth(1)));
    await alice.result("events/subscribe", subscription(nth(99)));
  });

  it("holds so many subscriptions in all, counting ones created during a handshake", async () => {
    const principals = MAX_SUBSCRIPTIONS / MAX_SUBSCRIPTIONS_PER_PRINCIPAL;
    const late = await as("late");
    // Its handshake is held back until the server has filled up.
    let echo: () => void = () => {};
    const echoing = endpoint.verify;
    endpoint.verify = (received) =>
      new Promise((resolve) => (echo = () => resolve(echoing(received))));
    const waiting = errorOf(
      late,
      "events/subscribe",
      subscription({ url: "https://late.example/" }),
    );
    await settle();
    endpoint.verify = echoing;
    for (let p = 0; p < principals; p++) {
      const session = await as(`user-${p}`);
      for (let i = 1; i <= MAX_SUBSCRIPTIONS_PER_PRINCIPAL; i++) {
        await session.result(
          "events/subscribe",
          subscription({
            url: `https://host-${p}.example/`,
            arguments: { everyNth: i },
          }),
        );
      }
    }
    echo();
    expect(await waiting).toMatchObject({
      code: -32025,
      data: { limit: "subscriptions", max: MAX_SUBSCRIPTIONS },
    });
    expect(webhooks.size).toBe(MAX_SUBSCRIPTIONS);
  });
});

describe("clock-tick deliveries", () => {
  it("starts from now with a null cursor, and posts each tick as an occurrence", async () => {
    const alice = await as("alice");
    const result = await alice.result(
      "events/subscribe",
      subscription({ arguments: { label: "lab" }, cursor: null }),
    );
    expect(result).toMatchObject({
      resultType: "complete",
      cursor: cursor(HEAD),
      truncated: false,
    });
    // Delivery status is for a refresh: nothing has been delivered yet.
    expect(result).not.toHaveProperty("deliveryStatus");
    expect(endpoint.deliveries).toEqual([]);

    await settle(TO_NEXT_TICK + TICK_PERIOD_MS);
    expect(endpoint.bodies).toEqual(
      [HEAD + 1, HEAD + 2].map((tick) => ({
        eventId: `tick-${tick}`,
        name: "clock-tick",
        timestamp: iso(tick * TICK_PERIOD_MS),
        data: { tick, label: "lab" },
        cursor: cursor(tick),
      })),
    );
    const ids = endpoint.deliveries.map((d) => d.headers["webhook-id"]);
    expect(new Set(ids).size).toBe(2);
    for (const id of ids) expect(id).toMatch(/^msg_[\w-]+$/);
    expect(endpoint.deliveries[0].headers["x-mcp-subscription-id"]).toBe(
      result.id,
    );

    const refresh = await alice.result(
      "events/subscribe",
      subscription({ arguments: { label: "lab" }, cursor: cursor(HEAD) }),
    );
    // The stale cursor is a no-op on a live subscription.
    expect(refresh).toMatchObject({
      id: result.id,
      cursor: cursor(HEAD + 2),
      truncated: false,
      deliveryStatus: {
        active: true,
        lastDeliveryAt: iso((HEAD + 2) * TICK_PERIOD_MS),
        lastError: null,
      },
    });
    await settle();
    expect(endpoint.deliveries).toHaveLength(2);
  });

  it("replays from a cursor, and reports one it can no longer honor in full", async () => {
    const alice = await as("alice");
    const replay = await alice.result(
      "events/subscribe",
      subscription({ cursor: cursor(HEAD - 2) }),
    );
    expect(replay.truncated).toBe(false);
    await settle();
    expect(endpoint.bodies.map((b) => b.eventId)).toEqual([
      `tick-${HEAD - 1}`,
      `tick-${HEAD}`,
    ]);

    const everyNth = 1000;
    const stale = await alice.result(
      "events/subscribe",
      subscription({
        arguments: { everyNth },
        cursor: cursor(HEAD - 10 * RETAINED_TICKS),
      }),
    );
    // Safe to persist: before the one retained tick that matches, HEAD - 3,
    // which is replayed.
    expect(stale).toMatchObject({ truncated: true, cursor: cursor(HEAD - 4) });

    const bounded = await alice.result(
      "events/subscribe",
      subscription({
        arguments: { everyNth: 999 },
        cursor: cursor(HEAD - 50),
        maxAgeMs: TICK_PERIOD_MS,
      }),
    );
    expect(bounded.truncated).toBe(true);
  });

  it("never gives out a cursor past an event that is still pending", async () => {
    const alice = await as("alice");
    const bad = HEAD + 2;
    endpoint.answer = ({ body }) =>
      body.eventId === `tick-${bad}` ? { status: 503, body: "" } : OK;
    await alice.result("events/subscribe", subscription());
    await settle(TO_NEXT_TICK + 2 * TICK_PERIOD_MS);
    const at = (tick: number) =>
      endpoint.bodies.find((b) => b.eventId === `tick-${tick}`)!.cursor;
    expect(at(HEAD + 1)).toBe(cursor(HEAD + 1));
    expect(at(bad)).toBe(cursor(bad));
    // Delivered, but the tick before it is not settled.
    expect(at(bad + 1)).toBe(cursor(bad - 1));
    const held = await alice.result("events/subscribe", subscription());
    expect(held.cursor).toBe(cursor(bad - 1));
    expect(held.deliveryStatus).toMatchObject({ active: true });

    // Given up on after the last retry, it no longer holds the cursor back.
    for (const delay of RETRY_DELAYS_MS) {
      await settle(delay);
      await alice.result("events/subscribe", subscription());
    }
    const tries = endpoint.deliveries.filter(
      (d) => d.body.eventId === `tick-${bad}`,
    );
    expect(tries).toHaveLength(RETRY_DELAYS_MS.length + 1);
    expect(new Set(tries.map((d) => d.headers["webhook-id"])).size).toBe(1);
    const after = await alice.result("events/subscribe", subscription());
    expect(Number(String(after.cursor).split(":")[1])).toBeGreaterThan(bad);
  });

  it("signs with the old secret too for a while after it is rotated", async () => {
    const alice = await as("alice");
    await alice.result("events/subscribe", subscription());
    const next = newSecret();
    await alice.result("events/subscribe", subscription({ secret: next }));
    expect(endpoint.verifications).toHaveLength(1);
    await settle(TO_NEXT_TICK);
    expect(endpoint.deliveries[0].signedWith(next)).toBe(true);
    expect(endpoint.deliveries[0].signedWith(secret)).toBe(true);
    await settle(ROTATION_GRACE_MS);
    const last = endpoint.deliveries.at(-1)!;
    expect(last.signedWith(next)).toBe(true);
    expect(last.signedWith(secret)).toBe(false);
  });

  it("throttles a long replay, and says so on refresh", async () => {
    const alice = await as("alice");
    const params = subscription({ cursor: cursor(HEAD - RETAINED_TICKS) });
    await alice.result("events/subscribe", params);
    await settle();
    expect(endpoint.deliveries).toHaveLength(MAX_ATTEMPTS_PER_WINDOW);
    const refresh = await alice.result("events/subscribe", params);
    expect(refresh).toMatchObject({
      cursor: cursor(HEAD - RETAINED_TICKS + MAX_ATTEMPTS_PER_WINDOW),
      deliveryStatus: {
        active: true,
        throttled: true,
        retryAfterMs: RATE_WINDOW_MS,
      },
    });
    await settle(RATE_WINDOW_MS);
    expect(endpoint.bodies.map((b) => b.eventId)).toContain(`tick-${HEAD}`);
  });

  it("reports suspended delivery, and resumes it, on refresh", async () => {
    const alice = await as("alice");
    endpoint.answer = () => ({ error: "connection_refused" });
    const params = subscription({ cursor: cursor(HEAD - 30) });
    await alice.result("events/subscribe", params);
    await settle();
    const held = endpoint.deliveries.length;
    await settle(RETRY_DELAYS_MS[0] + 1_000);
    expect(endpoint.deliveries).toHaveLength(held);

    endpoint.answer = () => OK;
    const refresh = await alice.result("events/subscribe", params);
    expect(refresh.deliveryStatus).toEqual({
      active: false,
      lastDeliveryAt: null,
      lastError: "connection_refused",
      failedSince: iso(START),
    });
    await settle();
    const healthy = await alice.result("events/subscribe", params);
    expect(healthy.deliveryStatus).toMatchObject({
      active: true,
      lastError: null,
    });
    const delivered = new Set(endpoint.bodies.map((b) => b.eventId));
    for (let tick = HEAD - 29; tick <= HEAD; tick++) {
      expect(delivered).toContain(`tick-${tick}`);
    }
  });

  it("sends a gap envelope when the clock jumps past what can be replayed", async () => {
    const alice = await as("alice");
    await alice.result("events/subscribe", subscription({ ttlMs: null }));
    // The process was suspended: time passed, and no timer fired.
    vi.setSystemTime(START + 2 * RETAINED_TICKS * TICK_PERIOD_MS);
    await settle(TO_NEXT_TICK);
    const gaps = endpoint.deliveries.filter((d) => d.body.type === "gap");
    expect(gaps).toHaveLength(1);
    expect(gaps[0].headers["webhook-id"]).toMatch(/^msg_gap_/);
    expect(gaps[0].signedWith(secret)).toBe(true);
    const first = HEAD + RETAINED_TICKS + 2;
    expect(gaps[0].body).toEqual({ type: "gap", cursor: cursor(first - 1) });
    expect(endpoint.bodies.find((b) => b.type === undefined)!.eventId).toBe(
      `tick-${first}`,
    );
    // The envelope was acknowledged, so a refresh has nothing to add.
    const refresh = await alice.result("events/subscribe", subscription());
    expect(refresh.truncated).toBe(false);
  });

  it("sends another envelope for a gap that happens while one is in flight", async () => {
    const alice = await as("alice");
    const jump = 2 * RETAINED_TICKS * TICK_PERIOD_MS;
    let answer: (outcome: SendOutcome) => void = () => {};
    endpoint.answer = ({ body }) =>
      body.type === "gap" ? new Promise((r) => (answer = r)) : OK;
    await alice.result("events/subscribe", subscription({ ttlMs: null }));
    const gaps = () => endpoint.deliveries.filter((d) => d.body.type === "gap");
    vi.setSystemTime(START + jump);
    await settle(TO_NEXT_TICK);
    vi.setSystemTime(START + 2 * jump);
    await settle(TICK_PERIOD_MS);
    expect(gaps()).toHaveLength(1);
    answer(OK);
    // The second one waits its turn behind the replayed ticks.
    await settle(4 * RATE_WINDOW_MS);
    expect(gaps()).toHaveLength(2);
    expect(gaps()[0].headers["webhook-id"]).not.toBe(
      gaps()[1].headers["webhook-id"],
    );
  });

  it("sends another envelope for a gap that happens before one is retried", async () => {
    const alice = await as("alice");
    const jump = 2 * RETAINED_TICKS * TICK_PERIOD_MS;
    // The endpoint may have taken the first attempt and lost only its answer,
    // in which case it ignores the retry, which has the same webhook-id.
    let refusals = 1;
    endpoint.answer = ({ body }) =>
      body.type === "gap" && refusals-- > 0 ? { status: 503, body: "" } : OK;
    await alice.result("events/subscribe", subscription({ ttlMs: null }));
    vi.setSystemTime(START + jump);
    await settle(TO_NEXT_TICK);
    vi.setSystemTime(START + 2 * jump);
    await settle(4 * RATE_WINDOW_MS);
    const ids = endpoint.deliveries
      .filter((d) => d.body.type === "gap")
      .map((d) => d.headers["webhook-id"]);
    expect(ids).toHaveLength(3);
    expect(ids[1]).toBe(ids[0]);
    expect(ids[2]).not.toBe(ids[0]);
  });

  it("answers truncated on refresh for a gap the endpoint never heard of", async () => {
    const alice = await as("alice");
    endpoint.answer = ({ body }) =>
      body.type === "gap" ? { status: 413, body: "" } : OK;
    await alice.result("events/subscribe", subscription({ ttlMs: null }));
    vi.setSystemTime(START + 2 * RETAINED_TICKS * TICK_PERIOD_MS);
    await settle(TO_NEXT_TICK);
    const first = await alice.result("events/subscribe", subscription());
    expect(first.truncated).toBe(true);
    const second = await alice.result("events/subscribe", subscription());
    expect(second.truncated).toBe(false);
  });
});

describe("custom-event deliveries", () => {
  const custom = (over: Json = {}) =>
    subscription({ name: "custom-event", ...over });

  it("posts what trigger-event raises, filtered, with a null cursor", async () => {
    const alice = await as("alice");
    const result = await alice.result(
      "events/subscribe",
      custom({ arguments: { minSeverity: "warning" } }),
    );
    expect(result).toMatchObject({ cursor: null, truncated: false });
    await alice.call("trigger-event", { message: "quiet" });
    const raised = await alice.call("trigger-event", {
      message: "loud",
      severity: "error",
    });
    expect(textOf(raised)).toBe(
      "Sent custom-event (error) to 0 open custom-event streams and 1 webhook subscription",
    );
    await settle();
    expect(endpoint.bodies).toEqual([
      {
        eventId: expect.stringMatching(/^custom-/),
        name: "custom-event",
        timestamp: iso(START),
        data: { message: "loud", severity: "error" },
        cursor: null,
      },
    ]);
  });

  it("marks trigger-event as open-world only where it can reach a webhook", async () => {
    for (const principal of ["alice", undefined]) {
      const { tools } = await (await as(principal)).result("tools/list", {});
      const tool = (tools as Json[]).find((t) => t.name === "trigger-event");
      expect(tool!.annotations).toEqual({
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: false,
        openWorldHint: principal !== undefined,
      });
    }
  });

  it("delivers one occurrence to every principal under one eventId and different webhook-ids", async () => {
    const alice = await as("alice");
    const bob = await as("bob");
    await alice.result("events/subscribe", custom());
    await bob.result("events/subscribe", custom());
    const raised = await alice.call("trigger-event", {});
    expect(textOf(raised)).toContain("and 2 webhook subscriptions");
    await settle();
    const [a, b] = endpoint.deliveries;
    expect(a.body.eventId).toBe(b.body.eventId);
    expect(a.headers["webhook-id"]).not.toBe(b.headers["webhook-id"]);
  });

  it("ends only the caller's subscriptions on terminate, with a retried envelope", async () => {
    const alice = await as("alice");
    const bob = await as("bob");
    await alice.result("events/subscribe", custom());
    const his = await bob.result("events/subscribe", custom());
    let refusals = 1;
    endpoint.answer = () => (refusals-- > 0 ? { status: 503, body: "" } : OK);
    const call = await bob.call("trigger-event", {
      kind: "terminate",
      message: "Access revoked",
    });
    expect(textOf(call)).toContain("and 1 webhook subscription");
    expect(webhooks.size).toBe(1);
    await settle(RETRY_DELAYS_MS[0]);
    expect(endpoint.deliveries).toHaveLength(2);
    for (const delivery of endpoint.deliveries) {
      expect(delivery.headers["x-mcp-subscription-id"]).toBe(his.id);
      expect(delivery.headers["webhook-id"]).toMatch(/^msg_terminated_/);
      expect(delivery.body).toEqual({
        type: "terminated",
        error: {
          code: -32024,
          message: "Forbidden",
          data: { reason: "Access revoked" },
        },
      });
    }
    // It is gone: the next subscribe is a new one, and verifies again.
    const before = endpoint.verifications.length;
    const again = await bob.result("events/subscribe", custom());
    expect(again).not.toHaveProperty("deliveryStatus");
    expect(endpoint.verifications).toHaveLength(before + 1);
  });

  it("stops retrying a terminated envelope once the subscription is opened again", async () => {
    const alice = await as("alice");
    const first = await alice.result("events/subscribe", custom());
    endpoint.answer = () => ({ status: 503, body: "" });
    await alice.call("trigger-event", { kind: "terminate" });
    await settle();
    expect(endpoint.bodies.map((b) => b.type)).toEqual(["terminated"]);
    // The same key has the same id, so a retry would end the new one.
    endpoint.answer = () => OK;
    const second = await alice.result("events/subscribe", custom());
    expect(second.id).toBe(first.id);
    await settle(RETRY_DELAYS_MS[0]);
    expect(endpoint.deliveries).toHaveLength(1);
    await alice.call("trigger-event", { message: "still here" });
    await settle();
    expect(endpoint.bodies.at(-1)!.data).toMatchObject({
      message: "still here",
    });
  });

  it("keeps a bounded number of terminated envelopes on their way", async () => {
    endpoint.answer = () => ({ status: 503, body: "" });
    // Each principal fills its share and ends it; one more principal's single
    // subscription then finds no room for its envelope.
    const principals = MAX_SUBSCRIPTIONS / MAX_SUBSCRIPTIONS_PER_PRINCIPAL;
    for (let p = 0; p <= principals; p++) {
      const session = await as(`user-${p}`);
      const share = p < principals ? MAX_SUBSCRIPTIONS_PER_PRINCIPAL : 1;
      for (let i = 0; i < share; i++) {
        const url = `https://host-${p}.example/${i}`;
        await session.result("events/subscribe", custom({ url }));
      }
      await session.call("trigger-event", { kind: "terminate" });
    }
    await settle();
    expect(webhooks.size).toBe(0);
    expect(endpoint.deliveries).toHaveLength(MAX_SUBSCRIPTIONS);
  });

  it("says nothing to a webhook about a recoverable error", async () => {
    const alice = await as("alice");
    await alice.result("events/subscribe", custom());
    const call = await alice.call("trigger-event", { kind: "error" });
    expect(textOf(call)).toBe(
      "Sent notifications/events/error to 0 open custom-event streams",
    );
    await settle();
    expect(endpoint.deliveries).toEqual([]);
  });

  it("holds a bounded number of undelivered events, and reports the rest as a gap", async () => {
    const alice = await as("alice");
    endpoint.answer = () => ({ error: "connection_refused" });
    await alice.result("events/subscribe", custom({ ttlMs: null }));
    for (let i = 0; i < MAX_HELD_MESSAGES + 5; i++) {
      await alice.call("trigger-event", { message: `event ${i}` });
    }
    endpoint.answer = () => OK;
    // Suspended by now; the refresh resumes it, and the backlog drains.
    const refresh = await alice.result(
      "events/subscribe",
      custom({ ttlMs: null }),
    );
    expect(refresh).toMatchObject({
      cursor: null,
      truncated: false,
      deliveryStatus: { active: false },
    });
    await settle(10 * RATE_WINDOW_MS);
    const delivered = endpoint.bodies
      .filter((b) => b.data !== undefined)
      .map((b) => (b.data as Json).message);
    expect(delivered).toContain(`event ${MAX_HELD_MESSAGES - 1}`);
    expect(delivered).not.toContain(`event ${MAX_HELD_MESSAGES}`);
    expect(endpoint.bodies.filter((b) => b.type === "gap")).toEqual([
      { type: "gap", cursor: null },
    ]);
  });
});

describe("close", () => {
  it("ends subscriptions, farewells and handshakes in flight", async () => {
    const alice = await as("alice");
    const custom = { name: "custom-event" };
    await alice.result("events/subscribe", subscription());
    await alice.result("events/subscribe", subscription(custom));
    endpoint.answer = () => ({ status: 503, body: "" });
    await alice.call("trigger-event", { kind: "terminate" });
    await settle();
    let answer: (outcome: SendOutcome) => void = () => {};
    endpoint.verify = () => new Promise((resolve) => (answer = resolve));
    const bob = await as("bob");
    const waiting = errorOf(bob, "events/subscribe", subscription());
    await settle();

    webhooks.close();
    expect(webhooks.size).toBe(0);
    answer({ error: "connection_refused" });
    expect((await waiting).code).toBe(-32603);
    const before = endpoint.deliveries.length;
    await settle(MAX_TTL_MS);
    expect(endpoint.deliveries).toHaveLength(before);
  });
});
