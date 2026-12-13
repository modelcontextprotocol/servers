/**
 * Pins the Standard Webhooks signing of Events webhook deliveries (#5687)
 * against the specification's own published example, so that an off-the-shelf
 * verifier accepts them, and which `delivery.secret` values are secrets.
 */
import { randomBytes } from "node:crypto";
import { describe, expect, it } from "vitest";
import {
  parseWebhookSecret,
  signatureHeaders,
} from "../server/webhook-signature.js";

// The example in the Standard Webhooks specification and its test suites.
const SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw";
const ID = "msg_p5jXN8AQM9LWM0D4loKWxJek";
const SENT_AT = 1614265330_000;
const BODY = '{"test": 2432232314}';
const SIGNATURE = "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=";

describe("signatureHeaders", () => {
  it("signs the specification's example as it publishes it", () => {
    const key = parseWebhookSecret(SECRET)!;
    expect(signatureHeaders([key], ID, SENT_AT, BODY)).toEqual({
      "webhook-id": ID,
      "webhook-timestamp": "1614265330",
      "webhook-signature": SIGNATURE,
    });
  });

  it("gives one signature per key, separated by a space", () => {
    const other = randomBytes(32);
    const both = signatureHeaders(
      [other, parseWebhookSecret(SECRET)!],
      ID,
      SENT_AT,
      BODY,
    )["webhook-signature"].split(" ");
    expect(both).toHaveLength(2);
    expect(both[0]).not.toBe(SIGNATURE);
    expect(both[1]).toBe(SIGNATURE);
  });
});

describe("parseWebhookSecret", () => {
  const secretOf = (bytes: number) =>
    `whsec_${Buffer.alloc(bytes, 7).toString("base64")}`;

  it.each([24, 25, 32, 64])("accepts the base64 of %i bytes", (bytes) => {
    expect(parseWebhookSecret(secretOf(bytes))).toEqual(Buffer.alloc(bytes, 7));
  });

  it.each([
    ["too short", secretOf(23)],
    ["too long", secretOf(65)],
    ["without the prefix", secretOf(32).slice("whsec_".length)],
    ["not base64", `whsec_${"*".repeat(40)}`],
    ["base64url", `whsec_${Buffer.alloc(33, 255).toString("base64url")}`],
    ["without its padding", secretOf(32).replace(/=+$/, "")],
    ["empty", ""],
  ])("refuses a secret that is %s", (_case, secret) => {
    expect(parseWebhookSecret(secret)).toBeUndefined();
  });
});
