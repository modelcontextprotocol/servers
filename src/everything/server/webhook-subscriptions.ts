// The webhook subscriptions of the Events extension (#5687): who subscribed
// to what, for how long, at which endpoint, and what has reached it.
//
// A subscription is keyed by (principal, callback URL, event name,
// arguments), so subscribing again with the same four refreshes it in place,
// and one principal can neither see, end nor re-key another's. It is soft
// state: it is held in memory, expires unless it is refreshed, and is lost on
// a restart, which the extension allows because the client refreshes it with
// its last cursor. That is also why a request for no expiry is answered with a
// finite grant. Every collection here is bounded (subscriptions per principal
// and in all, messages per subscription, verifications per minute).
//
// What this module owns, and `events-webhook.ts` (the methods) does not:
// - endpoint verification: before a subscription to a (principal, URL) pair
//   with no live subscription starts, the endpoint must echo a signed
//   challenge. The proof lasts as long as the pair has a live subscription;
// - the cursor watermark: a delivery's `cursor`, and a refresh's, is never
//   past an event the endpoint has not acknowledged and the server has not
//   given up on, so a client can persist whichever it saw last;
// - the `gap` and `terminated` envelopes.
// Sending, retrying and throttling are `webhook-outbox.ts`; what may be
// connected to is `webhook-sender.ts`. Where events come from is the
// subscription's feed, which the methods supply.
//
// One instance belongs to one Streamable HTTP app, which closes it on
// shutdown. Nothing here logs, and no error carries a secret.

import {
  createHash,
  randomBytes,
  randomUUID,
  timingSafeEqual,
} from "node:crypto";
import { ProtocolError, ProtocolErrorCode } from "@modelcontextprotocol/server";
import { EventsErrorCode } from "./events.js";
import {
  deliveryErrorOf,
  SUBSCRIPTION_ID_HEADER,
  WebhookOutbox,
} from "./webhook-outbox.js";
import {
  createWebhookSender,
  parseAllowedOrigins,
  type WebhookSender,
} from "./webhook-sender.js";
import { signatureHeaders } from "./webhook-signature.js";

type Json = Record<string, unknown>;

/** The most subscriptions one principal holds, and the process in all. */
export const MAX_SUBSCRIPTIONS_PER_PRINCIPAL = 10;
export const MAX_SUBSCRIPTIONS = 100;

/** The bounds and default of a granted lifetime. */
export const MIN_TTL_MS = 60_000;
export const MAX_TTL_MS = 60 * 60_000;
export const DEFAULT_TTL_MS = 10 * 60_000;

/** The most messages a subscription holds undelivered; past it, events are skipped as a gap. */
export const MAX_HELD_MESSAGES = 200;

/** How long deliveries are also signed with a secret that has been replaced. */
export const ROTATION_GRACE_MS = 5 * 60_000;

/** The most endpoint verifications sent in a minute, to one host and for one principal. */
export const MAX_VERIFICATIONS_PER_HOST = 10;
export const MAX_VERIFICATIONS_PER_PRINCIPAL = 20;
const VERIFICATION_WINDOW_MS = 60_000;

/** An event's place in its feed: the cursor before it and the one after it. */
export type Span = { before: string | null; after: string | null };

/** Where a feed puts what happens. */
export type FeedSink = {
  /** An event matched: its occurrence, without a cursor, and its place. */
  event: (occurrence: Json, span: Span) => void;
  /** Events were skipped and cannot be delivered. */
  gap: () => void;
  /** The subscription is over, for this reason. */
  terminate: (error: Json) => void;
};

/** The events of one subscription, from where it starts. */
export type WebhookFeed = {
  /** The cursor up to which every event has been put in the sink; null for a type without replay. */
  position: () => string | null;
  /** Start filling `sink`, with any replayed backlog first; returns what stops it. */
  start: (sink: FeedSink) => () => void;
};

/** What identifies a subscription. */
export type SubscriptionIdentity = {
  principal: string;
  url: URL;
  name: string;
  arguments: Json;
};

/** A validated `events/subscribe`. */
export type SubscribeRequest = SubscriptionIdentity & {
  secret: Buffer;
  /** The suggested lifetime; null asks for no expiry. */
  ttlMs: number | null | undefined;
  /** Build the feed of a new subscription, starting now. */
  feed: () => { feed: WebhookFeed; truncated: boolean };
  /** Aborted when the client gives up on the request. */
  signal: AbortSignal;
};

type Subscription = {
  id: string;
  principal: string;
  url: URL;
  secret: Buffer;
  /** The secret before the last rotation, and until when it still signs. */
  previous?: { secret: Buffer; until: number };
  feed: WebhookFeed;
  stopFeed: () => void;
  outbox: WebhookOutbox;
  /** The events not yet acknowledged or given up on, in feed order. */
  pending: Span[];
  /** How many gaps there have been, and how many of them the client knows of. */
  gaps: number;
  gapsTold: number;
  /** A gap envelope is on its way. */
  tellingGap: boolean;
  expiry: NodeJS.Timeout;
};

/**
 * `value` as canonical JSON: object keys sorted, so two requests that spell
 * the same arguments in a different order are the same subscription.
 */
export function canonicalJson(value: unknown): string {
  return JSON.stringify(value, (_key, held: unknown) =>
    typeof held === "object" && held !== null && !Array.isArray(held)
      ? Object.fromEntries(
          Object.entries(held).sort(([a], [b]) => (a < b ? -1 : 1)),
        )
      : held,
  );
}

function keyOf(identity: SubscriptionIdentity): string {
  return canonicalJson([
    identity.principal,
    identity.url.href,
    identity.name,
    identity.arguments,
  ]);
}

/** A subscription's `id`: a routing handle, the same for the same key. */
function idOf(key: string): string {
  return `sub_${createHash("sha256").update(key).digest("hex").slice(0, 32)}`;
}

/** The lifetime granted for a suggestion. */
function grantedTtl(suggested: number | null | undefined): number {
  if (suggested === undefined) return DEFAULT_TTL_MS;
  // No expiry would oblige the server to keep the subscription across
  // restarts, which this one does not, so it grants its longest instead.
  if (suggested === null) return MAX_TTL_MS;
  return Math.min(MAX_TTL_MS, Math.max(MIN_TTL_MS, suggested));
}

function resourceExhausted(limit: string, max: number, message: string) {
  return new ProtocolError(EventsErrorCode.ResourceExhausted, message, {
    limit,
    max,
  });
}

function callbackEndpointError(reason: string) {
  return new ProtocolError(
    EventsErrorCode.CallbackEndpointError,
    `The callback endpoint could not be verified: ${reason}`,
    { reason },
  );
}

/** Whether `body` is `{"challenge": "<challenge>"}`, compared in constant time. */
function echoes(body: string, challenge: string): boolean {
  let echoed: unknown;
  try {
    echoed = (JSON.parse(body) as { challenge?: unknown } | null)?.challenge;
  } catch {
    return false;
  }
  if (typeof echoed !== "string") return false;
  const [a, b] = [Buffer.from(echoed), Buffer.from(challenge)];
  return a.length === b.length && timingSafeEqual(a, b);
}

/** What a `WebhookSubscriptions` is built with; a test replaces either. */
export type WebhookSubscriptionsOptions = {
  /** Defaults to what `EVENTS_WEBHOOK_ALLOWED_ORIGINS` lists. */
  allowedOrigins?: ReadonlySet<string>;
  send?: WebhookSender;
};

export class WebhookSubscriptions {
  private readonly allowedOrigins: ReadonlySet<string>;
  private readonly send: WebhookSender;
  private readonly subscriptions = new Map<string, Subscription>();
  /** The outboxes of ended subscriptions still delivering `terminated`, by subscription id. */
  private readonly farewells = new Map<string, WebhookOutbox>();
  /** When verifications were sent, by host and by principal. */
  private readonly verifications = new Map<string, number[]>();
  private readonly ending = new AbortController();

  constructor(options: WebhookSubscriptionsOptions = {}) {
    this.allowedOrigins = options.allowedOrigins ?? parseAllowedOrigins();
    this.send = options.send ?? createWebhookSender(this.allowedOrigins);
  }

  /** How many subscriptions are live. */
  get size(): number {
    return this.subscriptions.size;
  }

  /**
   * Parse a `delivery.url`: an absolute `https` URL with no credentials in it
   * (or an `http` one of an allowed origin). Anything else is InvalidParams.
   * The address behind it is checked on every attempt to send, not here.
   */
  callbackUrl(value: string): URL {
    const url = URL.canParse(value) ? new URL(value) : undefined;
    const problem =
      url === undefined
        ? "is not an absolute URL"
        : url.protocol !== "https:" && !this.allowedOrigins.has(url.origin)
          ? "must use https"
          : url.username !== "" || url.password !== ""
            ? "must not carry credentials"
            : undefined;
    if (url === undefined || problem !== undefined) {
      throw new ProtocolError(
        ProtocolErrorCode.InvalidParams,
        `Invalid params: delivery.url ${problem}`,
      );
    }
    // Never sent, so it does not make a different subscription.
    url.hash = "";
    return url;
  }

  /** Create the subscription, or refresh it if it is live. */
  async subscribe(request: SubscribeRequest): Promise<Json> {
    const key = keyOf(request);
    const id = idOf(key);
    if (!this.subscriptions.has(key)) this.requireRoom(request.principal);
    await this.verifyEndpoint(request, id);
    // Looked up again: the handshake took a while, and another request may
    // have created this subscription, or taken the last free place.
    const live = this.subscriptions.get(key);
    const ttl = grantedTtl(request.ttlMs);
    const refreshBefore = new Date(Date.now() + ttl).toISOString();

    if (live === undefined) {
      this.requireRoom(request.principal);
      const { feed, truncated } = request.feed();
      const created = this.open(key, id, ttl, request, feed);
      return {
        id,
        refreshBefore,
        cursor: this.watermark(created),
        truncated,
      };
    }

    if (!live.secret.equals(request.secret)) {
      live.previous = {
        secret: live.secret,
        until: Date.now() + ROTATION_GRACE_MS,
      };
      live.secret = request.secret;
    }
    clearTimeout(live.expiry);
    live.expiry = setTimeout(() => this.drop(key), ttl);
    const cursor = this.watermark(live);
    // This response is how the client learns of a gap no envelope has told it
    // of. A type without replay has no position to have skipped past.
    const truncated = cursor !== null && live.gaps > live.gapsTold;
    if (truncated) live.gapsTold = live.gaps;
    // Read before resuming: `active: false` says delivery had been suspended,
    // and that this refresh is what resumes it.
    const deliveryStatus = live.outbox.status();
    live.outbox.resume();
    return { id, refreshBefore, cursor, truncated, deliveryStatus };
  }

  /** End a subscription; false when there is none with this identity. */
  unsubscribe(identity: SubscriptionIdentity): boolean {
    return this.drop(keyOf(identity)) !== undefined;
  }

  /** End every subscription and request, and release every timer. */
  close(): void {
    this.ending.abort();
    for (const key of [...this.subscriptions.keys()]) this.drop(key);
    for (const outbox of this.farewells.values()) outbox.close();
    this.farewells.clear();
    this.verifications.clear();
  }

  private requireRoom(principal: string): void {
    const own = [...this.subscriptions.values()].filter(
      (s) => s.principal === principal,
    ).length;
    const limits: Array<[string, number, number]> = [
      ["This principal", own, MAX_SUBSCRIPTIONS_PER_PRINCIPAL],
      ["The server", this.subscriptions.size, MAX_SUBSCRIPTIONS],
    ];
    for (const [holder, held, max] of limits) {
      if (held >= max) {
        throw resourceExhausted(
          "subscriptions",
          max,
          `${holder} already has ${max} webhook subscriptions, its limit`,
        );
      }
    }
  }

  // -------------------------------------------------------------------------
  // Endpoint verification
  // -------------------------------------------------------------------------

  /**
   * Make the endpoint prove it wants these deliveries, unless the principal
   * already has a live subscription to the URL, which it proved it for.
   */
  private async verifyEndpoint(
    request: SubscribeRequest,
    id: string,
  ): Promise<void> {
    const { principal, url, secret } = request;
    for (const live of this.subscriptions.values()) {
      if (live.principal === principal && live.url.href === url.href) return;
    }
    this.countVerification(principal, url.hostname);

    const challenge = randomBytes(32).toString("base64url");
    const body = JSON.stringify({ type: "verification", challenge });
    const messageId = `msg_verification_${randomUUID()}`;
    const signal = AbortSignal.any([request.signal, this.ending.signal]);
    const outcome = await this.send({
      url,
      headers: {
        ...signatureHeaders([secret], messageId, Date.now(), body),
        [SUBSCRIPTION_ID_HEADER]: id,
      },
      body,
      signal,
      readBody: true,
    });
    if (signal.aborted) {
      throw new ProtocolError(
        ProtocolErrorCode.InternalError,
        "The subscription was cancelled before its endpoint was verified",
      );
    }
    if ("error" in outcome || outcome.status >= 400) {
      throw callbackEndpointError(deliveryErrorOf(outcome));
    }
    if (
      outcome.status < 200 ||
      outcome.status >= 300 ||
      !echoes(outcome.body, challenge)
    ) {
      throw callbackEndpointError("challenge_failed");
    }
  }

  /**
   * Count a verification against both its limits, or refuse it. They keep
   * this server from being used to flood a host that never asked for it.
   */
  private countVerification(principal: string, host: string): void {
    const now = Date.now();
    for (const [key, times] of this.verifications) {
      const recent = times.filter((at) => at > now - VERIFICATION_WINDOW_MS);
      if (recent.length > 0) this.verifications.set(key, recent);
      else this.verifications.delete(key);
    }
    const limits: Array<[string, number]> = [
      [`principal ${principal}`, MAX_VERIFICATIONS_PER_PRINCIPAL],
      [`host ${host}`, MAX_VERIFICATIONS_PER_HOST],
    ];
    for (const [key, max] of limits) {
      if ((this.verifications.get(key)?.length ?? 0) >= max) {
        throw resourceExhausted(
          "verifications",
          max,
          "Too many callback endpoint verifications in the last minute; try again later",
        );
      }
    }
    for (const [key] of limits) {
      this.verifications.set(key, [
        ...(this.verifications.get(key) ?? []),
        now,
      ]);
    }
  }

  // -------------------------------------------------------------------------
  // A live subscription
  // -------------------------------------------------------------------------

  private open(
    key: string,
    id: string,
    ttl: number,
    { principal, url, secret }: SubscribeRequest,
    feed: WebhookFeed,
  ): Subscription {
    // The same key has the same id, so a `terminated` still being retried
    // for the last subscription would tell the endpoint this one is over.
    this.farewells.get(id)?.close();
    this.farewells.delete(id);
    const subscription: Subscription = {
      id,
      principal,
      url,
      secret,
      feed,
      stopFeed: () => {},
      outbox: new WebhookOutbox({
        subscriptionId: id,
        url,
        keys: () => signingKeys(subscription),
        send: this.send,
      }),
      pending: [],
      gaps: 0,
      gapsTold: 0,
      tellingGap: false,
      expiry: setTimeout(() => this.drop(key), ttl),
    };
    this.subscriptions.set(key, subscription);
    subscription.stopFeed = feed.start({
      event: (occurrence, span) => this.deliver(subscription, occurrence, span),
      gap: () => this.markGap(subscription),
      terminate: (error) => this.terminate(key, subscription, error),
    });
    return subscription;
  }

  /**
   * The cursor that is safe to persist: the one before the oldest event still
   * pending, or the feed's position when none is.
   */
  private watermark({ pending, feed }: Subscription): string | null {
    return pending.length > 0 ? pending[0].before : feed.position();
  }

  private deliver(
    subscription: Subscription,
    occurrence: Json,
    span: Span,
  ): void {
    const { outbox, pending } = subscription;
    if (outbox.size >= MAX_HELD_MESSAGES) {
      this.markGap(subscription);
      return;
    }
    pending.push(span);
    outbox.add({
      id: `msg_${randomUUID()}`,
      // An event's own cursor is safe once everything before it is settled:
      // whoever reads it is by then holding the event itself.
      body: () => ({
        ...occurrence,
        cursor: pending[0] === span ? span.after : pending[0].before,
      }),
      done: () => pending.splice(pending.indexOf(span), 1),
    });
  }

  /** Record that events were skipped, and tell the endpoint. */
  private markGap(subscription: Subscription): void {
    subscription.gaps++;
    this.tellGap(subscription);
  }

  /**
   * Send a `gap` envelope. One is on its way at a time, and it covers the
   * gaps there were when it was first sent: an endpoint that took it but
   * whose answer was lost ignores the retry, which has the same `webhook-id`,
   * so a later gap needs an envelope of its own. If the endpoint never takes
   * it, the next refresh answers `truncated: true` instead.
   */
  private tellGap(subscription: Subscription): void {
    if (subscription.tellingGap) return;
    subscription.tellingGap = true;
    let covered: number | undefined;
    subscription.outbox.add({
      id: `msg_gap_${randomUUID()}`,
      body: () => {
        covered ??= subscription.gaps;
        return { type: "gap", cursor: this.watermark(subscription) };
      },
      done: (acknowledged) => {
        subscription.tellingGap = false;
        if (!acknowledged) return;
        subscription.gapsTold = Math.max(subscription.gapsTold, covered ?? 0);
        if (subscription.gaps > subscription.gapsTold) {
          this.tellGap(subscription);
        }
      },
    });
  }

  /**
   * End a subscription from this side: it is gone at once, and its endpoint
   * is told with a `terminated` envelope, retried like any delivery.
   */
  private terminate(
    key: string,
    subscription: Subscription,
    error: Json,
  ): void {
    this.subscriptions.delete(key);
    clearTimeout(subscription.expiry);
    subscription.stopFeed();
    const { id, outbox } = subscription;
    if (this.farewells.size >= MAX_SUBSCRIPTIONS) {
      outbox.close();
      return;
    }
    this.farewells.set(id, outbox);
    outbox.finish({
      id: `msg_terminated_${randomUUID()}`,
      body: () => ({ type: "terminated", error }),
      done: () => this.farewells.delete(id),
    });
  }

  /** Forget a subscription and everything it holds; undefined if unknown. */
  private drop(key: string): Subscription | undefined {
    const subscription = this.subscriptions.get(key);
    if (subscription === undefined) return undefined;
    this.subscriptions.delete(key);
    clearTimeout(subscription.expiry);
    subscription.stopFeed();
    subscription.outbox.close();
    return subscription;
  }
}

/** The keys to sign a delivery with: both, in a rotation's grace window. */
function signingKeys({ secret, previous }: Subscription): Buffer[] {
  return previous !== undefined && Date.now() < previous.until
    ? [secret, previous.secret]
    : [secret];
}
