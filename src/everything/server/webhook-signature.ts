// Standard Webhooks signing for Events webhook deliveries (#5687).
//
// The Events extension signs every POST to a callback URL with the symmetric
// `v1` scheme of Standard Webhooks
// (https://github.com/standard-webhooks/standard-webhooks), so an
// off-the-shelf verifier accepts it: HMAC-SHA256 over
// `<webhook-id>.<webhook-timestamp>.<body>`, keyed with the bytes behind the
// subscription's `whsec_` secret. The subscriber supplies that secret; this
// server never generates one, and nothing here puts one in an error or a log.

import { createHmac } from "node:crypto";

const SECRET_PREFIX = "whsec_";
const MIN_SECRET_BYTES = 24;
const MAX_SECRET_BYTES = 64;

/**
 * The key bytes of a Standard Webhooks secret (`whsec_` and the base64 of 24
 * to 64 bytes), or undefined when `secret` is not one.
 */
export function parseWebhookSecret(secret: string): Buffer | undefined {
  if (!secret.startsWith(SECRET_PREFIX)) return undefined;
  const encoded = secret.slice(SECRET_PREFIX.length);
  const key = Buffer.from(encoded, "base64");
  // Node's decoder skips what is not base64 and accepts missing padding, so
  // only a value that encodes back to itself was base64 in the first place.
  if (key.toString("base64") !== encoded) return undefined;
  return key.length >= MIN_SECRET_BYTES && key.length <= MAX_SECRET_BYTES
    ? key
    : undefined;
}

/**
 * The Standard Webhooks headers of one attempt to send `body`. With several
 * `keys` (a rotated secret's grace window) the signature header carries one
 * signature each, and a receiver accepts the delivery if any verifies.
 *
 * @param id The message's `webhook-id`, the same on each retry.
 * @param now The time of this attempt, in milliseconds.
 */
export function signatureHeaders(
  keys: Buffer[],
  id: string,
  now: number,
  body: string,
): Record<string, string> {
  const timestamp = String(Math.floor(now / 1000));
  return {
    "webhook-id": id,
    "webhook-timestamp": timestamp,
    "webhook-signature": keys
      .map(
        (key) =>
          `v1,${createHmac("sha256", key)
            .update(`${id}.${timestamp}.${body}`)
            .digest("base64")}`,
      )
      .join(" "),
  };
}
