/**
 * A webhook receiver for the Events webhook tests (#5687) that stands in for
 * the network: a `WebhookSender` that records each POST, checks its signature
 * with code of its own, and answers as the test says. Nothing here waits on a
 * socket, so with a faked clock a test steps through retries and expiries
 * exactly. `webhook-sender.test.ts` and `events-webhook-http.test.ts` cover the
 * real network path.
 */
import { createHmac, randomBytes } from "node:crypto";
import type {
  SendOutcome,
  SendRequest,
  WebhookSender,
} from "../server/webhook-sender.js";

type Json = Record<string, unknown>;

/** One POST the endpoint received. */
export type Received = {
  url: string;
  /** Its headers, by lower-case name. */
  headers: Record<string, string>;
  body: Json;
  /** Whether `secret` made one of its signatures. */
  signedWith: (secret: string) => boolean;
};

/** A fresh, valid `whsec_` secret. */
export function newSecret(): string {
  return `whsec_${randomBytes(32).toString("base64")}`;
}

/** Whether one of a delivery's `v1` signatures was made with `secret`. */
export function verifySignature(
  secret: string,
  headers: Record<string, unknown>,
  body: string,
): boolean {
  const expected = createHmac(
    "sha256",
    Buffer.from(secret.slice("whsec_".length), "base64"),
  )
    .update(`${headers["webhook-id"]}.${headers["webhook-timestamp"]}.${body}`)
    .digest("base64");
  return String(headers["webhook-signature"])
    .split(" ")
    .includes(`v1,${expected}`);
}

/** The endpoint: how it answers, and what it has been sent. */
export class FakeEndpoint {
  /** Every POST except the verifications, in order. */
  readonly deliveries: Received[] = [];
  /** Every `verification` challenge, in order. */
  readonly verifications: Received[] = [];
  /** How a delivery is answered; it may hold the answer back. */
  answer: (received: Received) => SendOutcome | Promise<SendOutcome> = () => ({
    status: 204,
    body: "",
  });
  /** How a verification is answered: by echoing its challenge. */
  verify: (received: Received) => SendOutcome | Promise<SendOutcome> = ({
    body,
  }) => ({ status: 200, body: JSON.stringify({ challenge: body.challenge }) });

  readonly send: WebhookSender = async (request: SendRequest) => {
    const headers = Object.fromEntries(
      Object.entries(request.headers).map(([k, v]) => [k.toLowerCase(), v]),
    );
    const received: Received = {
      url: request.url.href,
      headers,
      body: JSON.parse(request.body) as Json,
      signedWith: (secret) => verifySignature(secret, headers, request.body),
    };
    if (received.body.type === "verification") {
      this.verifications.push(received);
      return this.verify(received);
    }
    this.deliveries.push(received);
    return this.answer(received);
  };

  /** The bodies delivered so far. */
  get bodies(): Json[] {
    return this.deliveries.map(({ body }) => body);
  }
}
