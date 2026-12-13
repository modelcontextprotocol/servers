// Idle-session eviction for the Streamable HTTP transport's 2025-era sessions
// (#5558).
//
// A 2025-era session holds a server instance, a transport and an event store
// until its client ends it with a DELETE. A client that initializes and then
// goes away never does, so without this every abandoned session stayed in
// memory for the life of the process. The spec lets a server end a session at
// any time, after which it answers that session id with 404 and the client
// starts a new one, so an idle session is closed after a timeout.
//
// "Idle" means no stream open and no request still running, and the two are
// counted apart (#5913). An HTTP request is activity until its response
// closes, which covers an open SSE stream. A JSON-RPC request is activity from
// when it arrives until its response is sent, which covers a call whose
// client's connection dropped: the disconnect closes the HTTP response but is
// not a cancellation, so the call runs on, and the client may resume its
// stream with `Last-Event-ID` to collect the result. The clock starts when the
// last of either ends.
//
// Running requests are observed as messages at the transport, so every method
// is covered without naming any. A cancelled request is the one kind that is
// never answered, so its cancellation ends it. Nothing here limits how long a
// request may run; a request waiting on its departed client (an elicitation,
// say) ends when that server-to-client request times out, ten minutes at most
// in this server, so it delays eviction but cannot prevent it.
//
// This module only decides when; the transport manager supplies what evicting
// means (closing the session's transport). It is kept apart from
// `streamableHttp.ts` so the timing can be tested with fake timers and no
// HTTP. The HTTP+SSE transport needs none of this: its session is its
// `GET /sse` stream, and it is cleaned up when that stream's socket closes.

import {
  isJSONRPCErrorResponse,
  isJSONRPCRequest,
  isJSONRPCResultResponse,
  isSpecType,
  type JSONRPCMessage,
  type RequestId,
} from "@modelcontextprotocol/server";

/** How long a session may sit idle before it is evicted, by default: 30 minutes. */
export const DEFAULT_SESSION_IDLE_TIMEOUT_MILLIS = 30 * 60 * 1000;

/**
 * Idle sessions are looked for every tenth of the timeout, so one is evicted
 * at most a tenth late, but no less often than this ...
 */
const MAX_SWEEP_INTERVAL_MILLIS = 60 * 1000;

/** ... and no more often than this, however short the timeout. */
const MIN_SWEEP_INTERVAL_MILLIS = 1000;

/**
 * The idle timeout `SESSION_IDLE_TIMEOUT_MILLIS` asks for, in milliseconds:
 * `0` disables eviction, and anything that is not a non-negative number
 * (unset, empty, negative, not a number) means the default.
 */
export function sessionIdleTimeoutMillis(
  value: string | undefined = process.env.SESSION_IDLE_TIMEOUT_MILLIS,
): number {
  const millis = Number(value?.trim() || NaN);
  return Number.isFinite(millis) && millis >= 0
    ? millis
    : DEFAULT_SESSION_IDLE_TIMEOUT_MILLIS;
}

/** The part of a response this module needs: to learn when it has closed. */
export type ClosableResponse = {
  once(event: "close", listener: () => void): unknown;
};

/** The sessions being watched for idleness. */
export type IdleSessions = {
  /** Start watching a session; it is idle from now. */
  add(sessionId: string): void;
  /** Count an HTTP request as the session's activity until its response closes. */
  hold(sessionId: string, res: ClosableResponse): void;
  /**
   * Note a message the session's client sent. A JSON-RPC request counts as
   * activity from here until `sent` is given its response, or until this is
   * given its cancellation; any other message changes nothing.
   */
  received(sessionId: string, message: JSONRPCMessage): void;
  /** Note a message sent to the client: a response ends the request it answers. */
  sent(sessionId: string, message: JSONRPCMessage): void;
  /** Stop watching a session that has ended. */
  remove(sessionId: string): void;
  /** Stop looking for idle sessions, for shutdown. */
  stop(): void;
};

type Activity = {
  /** HTTP requests whose responses are still open. */
  open: number;
  /** The ids of the JSON-RPC requests neither answered nor cancelled yet. */
  running: Set<RequestId>;
  /** When the last of either ended. */
  idleSince: number;
};

/**
 * Watch sessions for idleness, calling `evict` once for each session that has
 * had no open response and no running request for `timeoutMillis`. A session is
 * checked on a timer (unref'd, so it never keeps the process alive) that fires
 * every tenth of the timeout, kept between a second and a minute, so it is
 * evicted within one such interval after its timeout. A `timeoutMillis` of `0`
 * disables eviction: no timer runs and nothing is ever evicted.
 */
export function watchIdleSessions(
  timeoutMillis: number,
  evict: (sessionId: string) => void,
): IdleSessions {
  const sessions = new Map<string, Activity>();

  /** End a running request, once: an id that is not running changes nothing. */
  const settle = (sessionId: string, id: RequestId | undefined) => {
    const activity = sessions.get(sessionId);
    if (id !== undefined && activity?.running.delete(id)) {
      activity.idleSince = Date.now();
    }
  };

  const sweep = () => {
    const now = Date.now();
    for (const [sessionId, activity] of [...sessions]) {
      if (
        activity.open === 0 &&
        activity.running.size === 0 &&
        now - activity.idleSince >= timeoutMillis
      ) {
        sessions.delete(sessionId);
        evict(sessionId);
      }
    }
  };

  const timer =
    timeoutMillis > 0
      ? setInterval(
          sweep,
          Math.max(
            MIN_SWEEP_INTERVAL_MILLIS,
            Math.min(timeoutMillis / 10, MAX_SWEEP_INTERVAL_MILLIS),
          ),
        ).unref()
      : undefined;

  return {
    add(sessionId) {
      sessions.set(sessionId, {
        open: 0,
        running: new Set(),
        idleSince: Date.now(),
      });
    },
    hold(sessionId, res) {
      const activity = sessions.get(sessionId);
      if (!activity) return;
      activity.open++;
      res.once("close", () => {
        activity.open--;
        activity.idleSince = Date.now();
      });
    },
    received(sessionId, message) {
      if (isJSONRPCRequest(message)) {
        sessions.get(sessionId)?.running.add(message.id);
      } else if (isSpecType.CancelledNotification(message)) {
        settle(sessionId, message.params.requestId);
      }
    },
    sent(sessionId, message) {
      if (isJSONRPCResultResponse(message) || isJSONRPCErrorResponse(message)) {
        settle(sessionId, message.id);
      }
    },
    remove(sessionId) {
      sessions.delete(sessionId);
    },
    stop() {
      clearInterval(timer);
    },
  };
}
