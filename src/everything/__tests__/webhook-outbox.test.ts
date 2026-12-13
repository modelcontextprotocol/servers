/**
 * Pins how one webhook subscription's messages are delivered (#5687): the
 * retry schedule, the answers that end a message, the concurrency and rate
 * limits, suspension, and that nothing is left running after `close()`. The
 * endpoint answers from memory and the clock is faked, so every attempt
 * happens exactly when a test steps to it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  MAX_ATTEMPTS_PER_WINDOW,
  MAX_IN_FLIGHT,
  RATE_WINDOW_MS,
  RETRY_DELAYS_MS,
  SUSPENSION_MIN_ATTEMPTS,
  WebhookOutbox,
} from "../server/webhook-outbox.js";
import type { SendOutcome } from "../server/webhook-sender.js";
import { parseWebhookSecret } from "../server/webhook-signature.js";
import { FakeEndpoint, newSecret } from "./webhook-endpoint.js";

const START = new Date("2026-12-01T00:00:00.000Z").getTime();
const secret = newSecret();

let endpoint: FakeEndpoint;
let outbox: WebhookOutbox;
/** What each settled message was told, by id. */
let settled: Record<string, boolean>;

/** Let attempts that are due run, and their answers arrive. */
const settle = (ms = 0) => vi.advanceTimersByTimeAsync(ms);

function add(id: string): void {
  outbox.add({
    id,
    body: () => ({ id }),
    done: (acknowledged) => (settled[id] = acknowledged),
  });
}

/** The ids of the messages attempted, in order. */
const attempted = () => endpoint.deliveries.map((d) => d.headers["webhook-id"]);

const failWith = (outcome: SendOutcome) => (endpoint.answer = () => outcome);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  vi.setSystemTime(START);
  endpoint = new FakeEndpoint();
  settled = {};
  outbox = new WebhookOutbox({
    subscriptionId: "sub_1",
    url: new URL("https://receiver.example/hook"),
    keys: () => [parseWebhookSecret(secret)!],
    send: endpoint.send,
  });
});

afterEach(() => {
  outbox.close();
  expect(vi.getTimerCount()).toBe(0);
  vi.useRealTimers();
});

describe("delivery", () => {
  it("sends a message at once, signed and addressed", async () => {
    add("msg_a");
    await settle();
    const [delivery] = endpoint.deliveries;
    expect(delivery.url).toBe("https://receiver.example/hook");
    expect(delivery.body).toEqual({ id: "msg_a" });
    expect(delivery.headers).toMatchObject({
      "webhook-id": "msg_a",
      "webhook-timestamp": String(START / 1000),
      "x-mcp-subscription-id": "sub_1",
    });
    expect(delivery.signedWith(secret)).toBe(true);
    expect(settled).toEqual({ msg_a: true });
    expect(outbox.size).toBe(0);
    expect(outbox.status()).toEqual({
      active: true,
      lastDeliveryAt: "2026-12-01T00:00:00.000Z",
      lastError: null,
    });
  });

  it("keeps a bounded number of attempts in flight", async () => {
    const answers: Array<() => void> = [];
    endpoint.answer = () =>
      new Promise((resolve) =>
        answers.push(() => resolve({ status: 200, body: "" })),
      );
    for (let i = 0; i < MAX_IN_FLIGHT + 2; i++) add(`msg_${i}`);
    await settle();
    expect(endpoint.deliveries).toHaveLength(MAX_IN_FLIGHT);
    answers[0]();
    await settle();
    expect(endpoint.deliveries).toHaveLength(MAX_IN_FLIGHT + 1);
  });
});

describe("retries", () => {
  it("retries with growing delays, the same webhook-id and a fresh timestamp and signature, then gives up", async () => {
    failWith({ status: 503, body: "secret internals" });
    add("msg_a");
    await settle();
    let elapsed = 0;
    for (const [i, delay] of RETRY_DELAYS_MS.entries()) {
      await settle(delay - 1);
      expect(endpoint.deliveries).toHaveLength(i + 1);
      await settle(1);
      expect(endpoint.deliveries).toHaveLength(i + 2);
      elapsed += delay;
      const retry = endpoint.deliveries[i + 1];
      expect(retry.headers["webhook-id"]).toBe("msg_a");
      expect(retry.headers["webhook-timestamp"]).toBe(
        String((START + elapsed) / 1000),
      );
      expect(retry.signedWith(secret)).toBe(true);
    }
    expect(settled).toEqual({ msg_a: false });
    expect(vi.getTimerCount()).toBe(0);
    expect(outbox.status()).toEqual({
      active: true,
      lastDeliveryAt: null,
      lastError: "http_5xx",
      failedSince: "2026-12-01T00:00:00.000Z",
    });
  });

  it("delivers the rest while one message waits to be retried, and clears the error on success", async () => {
    endpoint.answer = ({ headers }) =>
      headers["webhook-id"] === "msg_bad" && endpoint.deliveries.length < 3
        ? { error: "timeout" }
        : { status: 200, body: "" };
    add("msg_bad");
    add("msg_good");
    await settle();
    expect(settled).toEqual({ msg_good: true });
    await settle(RETRY_DELAYS_MS[0]);
    expect(attempted()).toEqual(["msg_bad", "msg_good", "msg_bad"]);
    expect(settled).toEqual({ msg_good: true, msg_bad: true });
    expect(outbox.status()).toMatchObject({ lastError: null });
    expect(outbox.status()).not.toHaveProperty("failedSince");
  });

  it.each([
    [410, null],
    [413, "http_4xx"],
  ])("does not retry a %i", async (status, lastError) => {
    failWith({ status, body: "" });
    add("msg_a");
    await settle(RETRY_DELAYS_MS[0]);
    expect(endpoint.deliveries).toHaveLength(1);
    expect(settled).toEqual({ msg_a: false });
    // 410 is the receiver declining the message, not an unhealthy endpoint.
    expect(outbox.status()).toMatchObject({ active: true, lastError });
  });

  it.each<[SendOutcome, string]>([
    [{ status: 307, body: "" }, "http_4xx"],
    [{ status: 404, body: "" }, "http_4xx"],
    [{ status: 500, body: "" }, "http_5xx"],
    [{ error: "connection_refused" }, "connection_refused"],
    [{ error: "tls_error" }, "tls_error"],
  ])("retries %o, reported as %s", async (outcome, lastError) => {
    failWith(outcome);
    add("msg_a");
    await settle(RETRY_DELAYS_MS[0]);
    expect(endpoint.deliveries).toHaveLength(2);
    expect(outbox.status().lastError).toBe(lastError);
  });
});

describe("throttling", () => {
  it("delays attempts past the rate limit, and says for how long", async () => {
    for (let i = 0; i < MAX_ATTEMPTS_PER_WINDOW + 2; i++) {
      add(`msg_${i}`);
      await settle();
    }
    await settle(20_000);
    expect(endpoint.deliveries).toHaveLength(MAX_ATTEMPTS_PER_WINDOW);
    expect(outbox.status()).toMatchObject({
      active: true,
      lastError: null,
      throttled: true,
      retryAfterMs: RATE_WINDOW_MS - 20_000,
    });
    await settle(RATE_WINDOW_MS - 20_000);
    expect(endpoint.deliveries).toHaveLength(MAX_ATTEMPTS_PER_WINDOW + 2);
    expect(outbox.status()).not.toHaveProperty("throttled");
  });
});

describe("suspension", () => {
  /** Fail single-attempt messages until delivery is suspended. */
  async function suspend(): Promise<void> {
    failWith({ status: 413, body: "" });
    while (endpoint.deliveries.length < SUSPENSION_MIN_ATTEMPTS) {
      expect(outbox.status().active).toBe(true);
      add(`msg_${endpoint.deliveries.length}`);
      await settle();
    }
    expect(outbox.status().active).toBe(false);
  }

  it("stops delivering when nearly every attempt fails, and starts again when resumed", async () => {
    await suspend();
    const before = endpoint.deliveries.length;
    failWith({ status: 200, body: "" });
    add("msg_later");
    await settle(RATE_WINDOW_MS);
    expect(endpoint.deliveries).toHaveLength(before);

    outbox.resume();
    await settle();
    expect(settled.msg_later).toBe(true);
    expect(outbox.status()).toMatchObject({ active: true, lastError: null });
  });

  it("holds a retry that comes due while suspended, without using it up", async () => {
    failWith({ status: 500, body: "" });
    add("msg_retried");
    await settle();
    await suspend();
    const before = endpoint.deliveries.length;
    await settle(RETRY_DELAYS_MS[0]);
    expect(endpoint.deliveries).toHaveLength(before);
    failWith({ status: 200, body: "" });
    outbox.resume();
    await settle();
    expect(settled.msg_retried).toBe(true);
  });

  it("does not suspend an endpoint that takes some deliveries", async () => {
    endpoint.answer = () => ({
      status: endpoint.deliveries.length % 10 === 0 ? 200 : 413,
      body: "",
    });
    for (let i = 0; i < SUSPENSION_MIN_ATTEMPTS * 2; i++) {
      add(`msg_${i}`);
      await settle();
    }
    expect(outbox.status().active).toBe(true);
  });
});

describe("ending", () => {
  it("close() drops what is queued, waiting and in flight", async () => {
    failWith({ status: 500, body: "" });
    add("msg_waiting");
    await settle();
    let answer: (outcome: SendOutcome) => void = () => {};
    endpoint.answer = () => new Promise((resolve) => (answer = resolve));
    add("msg_in_flight");
    await settle();
    outbox.close();
    expect(outbox.size).toBe(0);
    answer({ status: 200, body: "" });
    await settle(RETRY_DELAYS_MS[0]);
    expect(attempted()).toEqual(["msg_waiting", "msg_in_flight"]);
    // Neither was settled: both were dropped with their subscription.
    expect(settled).toEqual({});
  });

  it("finish() drops the rest and still retries its one message", async () => {
    failWith({ status: 500, body: "" });
    add("msg_waiting");
    await settle();
    outbox.finish({
      id: "msg_last",
      body: () => ({}),
      done: (ok) => (settled.msg_last = ok),
    });
    await settle();
    failWith({ status: 200, body: "" });
    await settle(RETRY_DELAYS_MS[0]);
    expect(attempted()).toEqual(["msg_waiting", "msg_last", "msg_last"]);
    expect(settled).toEqual({ msg_last: true });
  });
});
