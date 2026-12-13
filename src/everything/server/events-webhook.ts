// The webhook half of the Events extension: `events/subscribe` and
// `events/unsubscribe` on the 2026-07-28 revision (#5687).
//
// Instead of holding a stream open, a client names a callback URL and the
// server POSTs each occurrence to it, for as long as the client keeps
// refreshing the subscription. The extension allows this only to an
// authenticated principal: the principal is part of what identifies a
// subscription, and without it anyone who could guess the rest could end
// another client's subscription or replace its signing secret. So both
// methods answer Forbidden (-32024) to a request without one, which is every
// request unless the Streamable HTTP transport is started with bearer tokens
// (transports/bearer-auth.ts). They are registered either way: Forbidden,
// which the extension requires, tells the caller what is missing, where
// -32601 would say this server does not implement them.
//
// This module validates a request and turns an event type into a feed. What
// is done with the feed is `webhook-subscriptions.ts`.

import {
  McpServer,
  ProtocolError,
  ProtocolErrorCode,
} from "@modelcontextprotocol/server";
import { z } from "zod";
import type { ServerContext } from "./context.js";
import {
  ClockTickArguments,
  CustomEventArguments,
  customOccurrence,
  EventsErrorCode,
  findType,
  followTicks,
  formatCursor,
  listenForCustomEvents,
  parseArguments,
  requireDelivery,
  startFor,
  SubscriptionParams,
  terminationError,
  tickOccurrence,
} from "./events.js";
import { parseWebhookSecret } from "./webhook-signature.js";
import type {
  SubscribeRequest,
  WebhookFeed,
  WebhookSubscriptions,
} from "./webhook-subscriptions.js";

const SubscribeParams = z.object({
  ...SubscriptionParams,
  delivery: z.object({
    mode: z.literal("webhook").describe("How to deliver"),
    url: z.string().describe("The https callback URL"),
    secret: z
      .string()
      .describe("The signing secret: whsec_ and the base64 of 24 to 64 bytes"),
  }),
  ttlMs: z
    .number()
    .int()
    .min(1)
    .nullable()
    .optional()
    .describe("The suggested lifetime; null asks for no expiry"),
});

const UnsubscribeParams = z.object({
  name: SubscriptionParams.name,
  arguments: SubscriptionParams.arguments,
  delivery: z.object({ url: z.string().describe("The callback URL") }),
});

// The params are validated in the handler, after the principal: a caller
// without one is told so whatever it sent.
const LooseParams = z.looseObject({});
const LooseResult = z.looseObject({});

function parseParams<T extends z.ZodType>(schema: T, params: unknown) {
  const parsed = schema.safeParse(params);
  if (!parsed.success) {
    // The message names the field and what was expected, never the value sent.
    throw new ProtocolError(
      ProtocolErrorCode.InvalidParams,
      `Invalid params: ${z.prettifyError(parsed.error)}`,
    );
  }
  return parsed.data;
}

/** The feed of a `clock-tick` subscription, from where `start` says. */
function clockTickFeed(
  args: z.infer<typeof ClockTickArguments>,
  start: { from: number },
): WebhookFeed {
  const position = { checked: start.from - 1 };
  return {
    position: () => formatCursor(position.checked),
    start: (sink) =>
      followTicks(
        args,
        position,
        (tick) =>
          sink.event(tickOccurrence(tick, args), {
            before: formatCursor(tick - 1),
            after: formatCursor(tick),
          }),
        sink.gap,
      ),
  };
}

/** The feed of a `custom-event` subscription, which has no cursors. */
function customEventFeed(
  args: z.infer<typeof CustomEventArguments>,
  principal: string,
): WebhookFeed {
  return {
    position: () => null,
    start: (sink) =>
      listenForCustomEvents({
        mode: "webhook",
        principal,
        hear: (signal) => {
          if (signal.kind === "event") {
            const occurrence = customOccurrence(signal, args);
            if (occurrence)
              sink.event(occurrence, { before: null, after: null });
          } else {
            sink.terminate(terminationError(signal.message));
          }
        },
      }),
  };
}

/**
 * Validate a subscription's arguments and cursor against its event type, and
 * return what builds its feed.
 */
function feedFor(
  name: string,
  principal: string,
  params: z.infer<typeof SubscribeParams>,
): SubscribeRequest["feed"] {
  if (name === "clock-tick") {
    const args = parseArguments(ClockTickArguments, name, params.arguments);
    const start = () => startFor(params.cursor, params.maxAgeMs, Date.now());
    // Called now as well, so that a bad cursor is refused before the endpoint
    // is contacted, or on a refresh, which needs no feed.
    start();
    return () => {
      const { from, truncated } = start();
      return { feed: clockTickFeed(args, { from }), truncated };
    };
  }
  const args = parseArguments(CustomEventArguments, name, params.arguments);
  return () => ({ feed: customEventFeed(args, principal), truncated: false });
}

/**
 * Serve `events/subscribe` and `events/unsubscribe` on a 2026-07-28 server.
 *
 * @param {McpServer} server - The 2026-07-28 server to serve them on.
 * @param {ServerContext} context - The instance's context, which holds the
 *   request's principal and the subscriptions, when there is one.
 */
export function registerWebhookMethods(
  server: McpServer,
  context: ServerContext,
): void {
  const authorized = (): {
    principal: string;
    webhooks: WebhookSubscriptions;
  } => {
    const { principal, webhooks } = context;
    if (principal === undefined || webhooks === undefined) {
      throw new ProtocolError(EventsErrorCode.Forbidden, "Forbidden", {
        reason:
          "Webhook delivery requires an authenticated principal, and this request has none",
      });
    }
    return { principal, webhooks };
  };

  server.server.setRequestHandler(
    "events/subscribe",
    { params: LooseParams, result: LooseResult },
    async (raw, ctx) => {
      const { principal, webhooks } = authorized();
      const params = parseParams(SubscribeParams, raw);
      const type = findType(params.name);
      requireDelivery(type, "webhook");
      const feed = feedFor(type.name, principal, params);
      const url = webhooks.callbackUrl(params.delivery.url);
      const secret = parseWebhookSecret(params.delivery.secret);
      if (secret === undefined) {
        throw new ProtocolError(
          ProtocolErrorCode.InvalidParams,
          "Invalid params: delivery.secret must be whsec_ followed by the base64 of 24 to 64 bytes",
        );
      }
      return webhooks.subscribe({
        principal,
        url,
        name: type.name,
        arguments: params.arguments ?? {},
        secret,
        ttlMs: params.ttlMs,
        feed,
        signal: ctx.mcpReq.signal,
      });
    },
  );

  server.server.setRequestHandler(
    "events/unsubscribe",
    { params: LooseParams, result: LooseResult },
    async (raw) => {
      const { principal, webhooks } = authorized();
      const params = parseParams(UnsubscribeParams, raw);
      const type = findType(params.name);
      const ended = webhooks.unsubscribe({
        principal,
        url: webhooks.callbackUrl(params.delivery.url),
        name: type.name,
        arguments: params.arguments ?? {},
      });
      if (!ended) {
        throw new ProtocolError(
          EventsErrorCode.NotFound,
          "No webhook subscription matches",
          { kind: "subscription" },
        );
      }
      return {};
    },
  );
}
