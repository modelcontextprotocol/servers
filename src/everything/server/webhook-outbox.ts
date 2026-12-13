// Delivers one webhook subscription's messages to its callback URL (#5687):
// the Events extension's delivery model, apart from what the messages say.
//
// Each message is sent on its own, so one the endpoint refuses does not hold
// up the rest. A failed attempt is retried after a growing delay, a bounded
// number of times, under the same `webhook-id` and with a fresh timestamp and
// signature; `410 Gone` and `413 Content Too Large` end a message at once, as
// the extension requires. Two things slow an outbox down, and both show in
// the `deliveryStatus` a refresh returns:
// - a rate limit, which delays attempts past so many a minute (`throttled`);
// - suspension, when nearly every recent attempt failed (`active: false`).
//   Nothing is sent, and no retry is used up, until a refresh resumes it.
//
// Every timer and request belongs to the outbox, and `close()` ends them all.

import type { SendOutcome, WebhookSender } from "./webhook-sender.js";
import { signatureHeaders } from "./webhook-signature.js";

/** The header naming the subscription a delivery is for. */
export const SUBSCRIPTION_ID_HEADER = "X-MCP-Subscription-Id";

/** The waits between the attempts to send one message: five attempts over about eight minutes. */
export const RETRY_DELAYS_MS = [5_000, 30_000, 120_000, 300_000];

/** The most attempts one subscription has in flight at once. */
export const MAX_IN_FLIGHT = 5;

/** The most attempts one subscription makes in RATE_WINDOW_MS. */
export const MAX_ATTEMPTS_PER_WINDOW = 60;
export const RATE_WINDOW_MS = 60_000;

/**
 * Delivery is suspended once more than SUSPENSION_FAILURE_RATE of at least
 * SUSPENSION_MIN_ATTEMPTS attempts failed in the last SUSPENSION_WINDOW_MS.
 */
export const SUSPENSION_MIN_ATTEMPTS = 20;
export const SUSPENSION_WINDOW_MS = 10 * 60_000;
const SUSPENSION_FAILURE_RATE = 0.95;

/** Answers that end a message without a retry. */
const GONE = 410;
const CONTENT_TOO_LARGE = 413;

/** The extension's `lastError` categories a delivery can end in. */
type DeliveryError =
  | "connection_refused"
  | "timeout"
  | "tls_error"
  | "http_4xx"
  | "http_5xx";

/** The `deliveryStatus` of a subscribe response. */
export type DeliveryStatus = {
  active: boolean;
  lastDeliveryAt: string | null;
  lastError: DeliveryError | null;
  failedSince?: string;
  throttled?: true;
  retryAfterMs?: number;
};

/** One message to deliver. */
export type OutboxMessage = {
  /** Its `webhook-id`, kept across retries. */
  id: string;
  /** Its body, built afresh for each attempt since the cursor in it moves. */
  body: () => Record<string, unknown>;
  /** Called once, when the endpoint took it (`true`) or it was given up on. */
  done: (acknowledged: boolean) => void;
};

/** A message on its way, and how far it has got. */
type Held = OutboxMessage & { attempts: number; retry?: NodeJS.Timeout };

/** Where an outbox delivers to, and with what. */
export type OutboxOptions = {
  subscriptionId: string;
  url: URL;
  /** The keys to sign with now: two while a rotated secret is in its grace window. */
  keys: () => Buffer[];
  send: WebhookSender;
};

function isSuccess(outcome: SendOutcome): boolean {
  return "status" in outcome && outcome.status >= 200 && outcome.status < 300;
}

/** The category of an outcome that is not a success. */
export function deliveryErrorOf(outcome: SendOutcome): DeliveryError {
  if ("error" in outcome) return outcome.error;
  // A redirect is not followed, and counts as the endpoint's own mistake.
  return outcome.status >= 500 ? "http_5xx" : "http_4xx";
}

export class WebhookOutbox {
  /** Every message not yet settled, whether due, in flight or waiting to retry. */
  private readonly held = new Set<Held>();
  /** The messages due to be sent, in the order they came due. */
  private due: Held[] = [];
  private inFlight = 0;
  /** When each attempt of the last RATE_WINDOW_MS was made, oldest first. */
  private attempts: number[] = [];
  private throttle?: NodeJS.Timeout;
  /** How each attempt of the last SUSPENSION_WINDOW_MS ended, oldest first. */
  private outcomes: Array<{ at: number; ok: boolean }> = [];
  private active = true;
  private lastDeliveryAt: string | null = null;
  private lastError: DeliveryError | null = null;
  private failedSince?: string;
  /** Aborts the attempts in flight. */
  private ending = new AbortController();

  constructor(private readonly options: OutboxOptions) {}

  /** How many messages are waiting to be settled. */
  get size(): number {
    return this.held.size;
  }

  /** Queue a message. */
  add(message: OutboxMessage): void {
    const held: Held = { ...message, attempts: 0 };
    this.held.add(held);
    this.due.push(held);
    this.pump();
  }

  /** How delivery is going, for the response to a refresh. */
  status(): DeliveryStatus {
    const wait = this.active && this.due.length > 0 ? this.throttledFor() : 0;
    return {
      active: this.active,
      lastDeliveryAt: this.lastDeliveryAt,
      lastError: this.lastError,
      ...(this.failedSince !== undefined && { failedSince: this.failedSince }),
      ...(wait > 0 && { throttled: true, retryAfterMs: wait }),
    };
  }

  /** Resume suspended delivery: the client has refreshed, so it is alive. */
  resume(): void {
    if (this.active) return;
    this.active = true;
    this.outcomes = [];
    this.pump();
  }

  /** Drop every message and end what is in flight, then send only `last`. */
  finish(last: OutboxMessage): void {
    this.close();
    this.ending = new AbortController();
    this.attempts = [];
    this.active = true;
    this.outcomes = [];
    this.add(last);
  }

  /** Drop every message, end what is in flight, and release every timer. */
  close(): void {
    this.ending.abort();
    clearTimeout(this.throttle);
    this.throttle = undefined;
    for (const message of this.held) clearTimeout(message.retry);
    this.held.clear();
    this.due = [];
    this.inFlight = 0;
  }

  /** How long until the rate limit allows another attempt. */
  private throttledFor(): number {
    const now = Date.now();
    this.attempts = this.attempts.filter((at) => at > now - RATE_WINDOW_MS);
    return this.attempts.length < MAX_ATTEMPTS_PER_WINDOW
      ? 0
      : this.attempts[0] + RATE_WINDOW_MS - now;
  }

  /** Send what is due, as far as the limits allow. */
  private pump(): void {
    clearTimeout(this.throttle);
    while (this.active && this.inFlight < MAX_IN_FLIGHT) {
      const message = this.due.at(0);
      if (message === undefined) return;
      const wait = this.throttledFor();
      if (wait > 0) {
        this.throttle = setTimeout(() => this.pump(), wait);
        return;
      }
      this.due.shift();
      // Never rejects: the sender reports a failure as an outcome.
      void this.attempt(message);
    }
  }

  private async attempt(message: Held): Promise<void> {
    const { signal } = this.ending;
    const { subscriptionId, url, keys, send } = this.options;
    const now = Date.now();
    this.attempts.push(now);
    this.inFlight++;
    message.attempts++;
    const body = JSON.stringify(message.body());
    const outcome = await send({
      url,
      headers: {
        ...signatureHeaders(keys(), message.id, now, body),
        [SUBSCRIPTION_ID_HEADER]: subscriptionId,
      },
      body,
      signal,
    });
    // Closed meanwhile: the message was dropped, and the counts start again.
    if (signal.aborted) return;
    this.inFlight--;
    const ok = isSuccess(outcome);
    const status = "status" in outcome ? outcome.status : undefined;
    // 410 is the endpoint declining one message, not a failure to deliver.
    if (status !== GONE) this.record(ok, outcome);
    const delay = RETRY_DELAYS_MS.at(message.attempts - 1);
    if (
      ok ||
      status === GONE ||
      status === CONTENT_TOO_LARGE ||
      delay === undefined
    ) {
      this.held.delete(message);
      message.done(ok);
    } else {
      message.retry = setTimeout(() => {
        this.due.push(message);
        this.pump();
      }, delay);
    }
    this.pump();
  }

  /** Note how an attempt ended, and suspend delivery if nearly all fail. */
  private record(ok: boolean, outcome: SendOutcome): void {
    const now = Date.now();
    if (ok) {
      this.lastDeliveryAt = new Date(now).toISOString();
      this.lastError = null;
      this.failedSince = undefined;
    } else {
      this.lastError = deliveryErrorOf(outcome);
      this.failedSince ??= new Date(now).toISOString();
    }
    this.outcomes = this.outcomes.filter(
      ({ at }) => at > now - SUSPENSION_WINDOW_MS,
    );
    this.outcomes.push({ at: now, ok });
    const failures = this.outcomes.filter((o) => !o.ok).length;
    if (
      this.outcomes.length >= SUSPENSION_MIN_ATTEMPTS &&
      failures > this.outcomes.length * SUSPENSION_FAILURE_RATE
    ) {
      this.active = false;
    }
  }
}
