// The one path by which this server POSTs to a webhook callback URL (#5687).
//
// A callback URL is chosen by a client, so this is the server's exposure to
// server-side request forgery, and the Events extension says how to close it.
// The check is made on every attempt, not once at subscribe time: the host is
// resolved, the attempt is refused if any address it resolves to is not
// public, and the connection goes to the addresses that were checked, so a
// DNS answer that changes in between (DNS rebinding) changes nothing. The
// original host name still goes out in `Host` and in the TLS SNI. A redirect
// is never followed; it is just an answer that is not a 2xx.
//
// `EVENTS_WEBHOOK_ALLOWED_ORIGINS` is the opt-in for a receiver on this
// machine or a private network, off by default. It lists exact origins. An
// `https` one may resolve to any address. An `http` one must name a loopback
// host and is held to loopback addresses when it is resolved, so plain text
// never leaves the machine; that is the one exception to the extension's
// https-only rule, and it exists so a local run needs no certificate.
//
// What went wrong is reported only as one of the extension's fixed
// categories, never the endpoint's own words, so that a callback URL cannot be
// used to read answers out of a network the client cannot see.

import { lookup } from "node:dns/promises";
import { request as httpRequest, type IncomingMessage } from "node:http";
import { request as httpsRequest } from "node:https";
import { BlockList } from "node:net";
import { isNonPublic, raceAbort } from "./outbound.js";

/** How long one attempt may take, DNS lookup included. */
export const SEND_TIMEOUT_MS = 5_000;

/** The most of an endpoint's answer that is read. */
export const MAX_RESPONSE_BYTES = 64 * 1024;

/** The variable naming the origins exempt from the public-address rule. */
export const ALLOWED_ORIGINS_VAR = "EVENTS_WEBHOOK_ALLOWED_ORIGINS";

/** Why an endpoint gave no answer, in the extension's categories. */
export type ConnectionFailure = "connection_refused" | "timeout" | "tls_error";

/** What came of one POST: the endpoint's answer, or why there was none. */
export type SendOutcome =
  | { status: number; body: string }
  | { error: ConnectionFailure };

/** One POST to a callback URL. */
export type SendRequest = {
  url: URL;
  headers: Record<string, string>;
  body: string;
  /** Abandons the attempt: its subscription, or the server, has ended. */
  signal: AbortSignal;
  /** Whether the answer's body matters; otherwise only its status is read. */
  readBody?: boolean;
};

/** Sends one POST. It never rejects. */
export type WebhookSender = (request: SendRequest) => Promise<SendOutcome>;

type Address = { address: string; family: number };

/** How a host name is resolved to every address it has. */
export type Resolve = (host: string) => Promise<Address[]>;

const LOOPBACK = new BlockList();
LOOPBACK.addSubnet("127.0.0.0", 8, "ipv4");
LOOPBACK.addAddress("::1", "ipv6");

function isLoopback({ address, family }: Address): boolean {
  return LOOPBACK.check(address, family === 6 ? "ipv6" : "ipv4");
}

/** A URL's host as a resolver takes it: an IPv6 literal without brackets. */
function hostOf(url: URL): string {
  return url.hostname.replace(/^\[(.*)\]$/, "$1");
}

/**
 * The origins `EVENTS_WEBHOOK_ALLOWED_ORIGINS` lists, comma-separated. An
 * entry that is not an origin, or is an `http` one for a host other than
 * loopback, stops the server from starting: a wider allowlist than the
 * operator meant must not be guessed at, and nor should a narrower one.
 */
export function parseAllowedOrigins(
  value: string | undefined = process.env[ALLOWED_ORIGINS_VAR],
): Set<string> {
  const origins = new Set<string>();
  for (const [index, raw] of (value ?? "").split(",").entries()) {
    const entry = raw.trim();
    if (entry === "") continue;
    // Named by its place: a URL pasted whole could hold a credential.
    const where = `${ALLOWED_ORIGINS_VAR}: entry ${index + 1}`;
    const url = URL.canParse(entry) ? new URL(entry) : undefined;
    // An origin is a URL with nothing after the host but a "/".
    if (
      url === undefined ||
      !["http:", "https:"].includes(url.protocol) ||
      url.href !== `${url.origin}/`
    ) {
      throw new Error(
        `${where} is not an origin such as https://receiver.internal or http://127.0.0.1:4000`,
      );
    }
    if (
      url.protocol === "http:" &&
      !/^(localhost|127\.\d+\.\d+\.\d+|\[::1\])$/.test(url.hostname)
    ) {
      throw new Error(
        `${where} must use https; http is allowed for a loopback host only`,
      );
    }
    origins.add(url.origin);
  }
  return origins;
}

/** The category of a failed request: a TLS failure, or no connection. */
function failureOf(error: unknown): ConnectionFailure {
  const code =
    error instanceof Error && "code" in error ? String(error.code) : "";
  return /CERT|UNABLE_TO_VERIFY|INVALID_CA|^ERR_SSL_|^ERR_TLS_|^EPROTO$/.test(
    code,
  )
    ? "tls_error"
    : "connection_refused";
}

/** Make the POST, connecting only to `addresses`. */
function post(
  request: SendRequest,
  addresses: Address[],
  signal: AbortSignal,
): Promise<SendOutcome> {
  return new Promise((resolve, reject) => {
    const onResponse = (response: IncomingMessage) => {
      const status = response.statusCode ?? 0;
      const chunks: Buffer[] = [];
      let size = 0;
      const answer = () => {
        resolve({ status, body: Buffer.concat(chunks).toString("utf8") });
        outgoing.destroy();
      };
      if (!request.readBody) return answer();
      response.on("data", (chunk: Buffer) => {
        chunks.push(chunk);
        size += chunk.length;
        if (size > MAX_RESPONSE_BYTES) answer();
      });
      response.on("end", answer);
      response.on("error", reject);
    };
    const send = request.url.protocol === "https:" ? httpsRequest : httpRequest;
    const outgoing = send(
      request.url,
      {
        method: "POST",
        headers: {
          ...request.headers,
          "content-type": "application/json",
          "content-length": Buffer.byteLength(request.body),
        },
        // No shared agent: a pooled socket would skip the checked addresses.
        agent: false,
        // Node asks for every address and tries each in turn, or for one when
        // its automatic address family selection has been turned off.
        lookup: (_host, options, callback) => {
          const [first] = addresses;
          if (options.all) callback(null, addresses);
          else callback(null, first.address, first.family);
        },
        signal,
      },
      onResponse,
    );
    outgoing.on("error", reject);
    outgoing.end(request.body);
  });
}

/**
 * Build the sender.
 *
 * @param allowedOrigins The origins exempt from the public-address rule.
 * @param resolve How hosts are resolved; a test stands in for DNS with it.
 */
export function createWebhookSender(
  allowedOrigins: ReadonlySet<string>,
  resolve: Resolve = (host) => lookup(host, { all: true }),
): WebhookSender {
  return async (request) => {
    const { url } = request;
    const allowed = allowedOrigins.has(url.origin);
    const permits = (address: Address): boolean => {
      if (!allowed) {
        return (
          url.protocol === "https:" &&
          !isNonPublic(address.address, address.family)
        );
      }
      return url.protocol === "https:" || isLoopback(address);
    };

    const deadline = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      deadline.abort();
    }, SEND_TIMEOUT_MS);
    const signal = AbortSignal.any([deadline.signal, request.signal]);
    try {
      const addresses = await raceAbort(resolve(hostOf(url)), signal);
      if (addresses.length === 0 || !addresses.every(permits)) {
        return { error: "connection_refused" };
      }
      return await post(request, addresses, signal);
    } catch (error) {
      return { error: timedOut ? "timeout" : failureOf(error) };
    } finally {
      clearTimeout(timer);
    }
  };
}
