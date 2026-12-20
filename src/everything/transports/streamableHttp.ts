// The Streamable HTTP transport manager: one `/mcp` endpoint serving both
// protocol eras (#4852).
//
// - 2026-07-28 traffic (a request carrying the per-request `_meta` envelope)
//   goes to the SDK's `createMcpHandler`, which builds a fresh server per
//   request: no sessions, `server/discover` instead of `initialize`, change
//   notifications on `subscriptions/listen` streams published through the
//   handler's bus, and input requests in-band (`input_required`).
// - 2025-era traffic keeps the sessionful wiring it had: one server per
//   session, created on the initialize POST, with GET for the standalone SSE
//   stream, DELETE to end the session, and an event store for resumability.
//   The SDK's default 2025-era serving is stateless, which would leave no
//   channel for server-to-client requests, so elicitation, sampling and roots
//   would stop working for 2025-era HTTP clients; routing them here keeps them
//   working, the pattern the SDK documents for an existing sessionful
//   deployment.
//
// A request with an `Mcp-Session-Id`, a GET and a DELETE are 2025-era by
// definition, since 2026-07-28 has none of them. A session-less POST is
// classified by the SDK's own `isLegacyRequest`, from a body parsed once and
// handed to whichever side serves it.
//
// A 2025-era session whose client never ends it is evicted once it has been
// idle for `SESSION_IDLE_TIMEOUT_MILLIS` (#5558); `idle-sessions.ts` holds the
// reasoning and decides when, and this file closes the transport.
//
// With authentication on, a 2025-era session belongs to the principal that
// initialized it (#5988). A session id is not a credential, so another
// principal's request for it gets the answer an unknown id gets, on every
// method, which keeps the session usable by its owner only and does not say
// that it exists. `ownTransport` is the one place a request finds a session.
//
// `createApp()` builds the Express app without binding a port or installing a
// signal handler (#4854), so a test can serve it on a free port, drive it with
// a real client, and call its shutdown handler directly; each app has its own
// session map and its own 2026-07-28 handler. `startStreamableHttpServer()` is
// what the launcher runs.

import {
  createMcpHandler,
  isJSONRPCRequest,
  isLegacyRequest,
  type AuthInfo,
} from "@modelcontextprotocol/server";
import {
  localhostOriginValidation,
  NodeStreamableHTTPServerTransport,
  toNodeHandler,
  toWebRequest,
} from "@modelcontextprotocol/node";
import express, { Express, NextFunction, Request, Response } from "express";
import type { Server } from "node:http";
import { createServer } from "../server/index.js";
import { randomUUID } from "node:crypto";
import cors from "cors";
import { bindHost, hostAndPort, listenOrExit } from "./listen.js";
import { InMemoryEventStore } from "./in-memory-event-store.js";
import {
  sessionIdleTimeoutMillis,
  watchIdleSessions,
} from "./idle-sessions.js";
import {
  parseAuthTokens,
  principalOf,
  requireBearerToken,
  type TokenPrincipals,
} from "./bearer-auth.js";
import { WebhookSubscriptions } from "../server/webhook-subscriptions.js";

/** The most bytes of a refused POST's body read to find its request id. */
const MAX_ID_BODY_BYTES = 64 * 1024;

/**
 * The JSON-RPC `id` of a POST's body, or `null` when the body is not a single
 * JSON-RPC request (a notification, a response, a batch, any other JSON,
 * malformed JSON, or larger than `MAX_ID_BODY_BYTES`). Used only for a POST that is refused before the SDK
 * reads its body, so the error can still carry the request's id (#4982).
 */
async function readRequestId(req: Request): Promise<string | number | null> {
  try {
    const chunks: Buffer[] = [];
    let size = 0;
    for await (const chunk of req) {
      size += (chunk as Buffer).length;
      if (size > MAX_ID_BODY_BYTES) return null;
      chunks.push(chunk as Buffer);
    }
    const message: unknown = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    return isJSONRPCRequest(message) ? message.id : null;
  } catch {
    return null;
  }
}

/**
 * Answer a request whose `Mcp-Session-Id` this app does not know, has ended,
 * or holds for another principal (#5988): `404 Not Found`, which the spec
 * makes the client's signal to start a new session (#4982). Same shape as the
 * SDK's own "Session not found".
 */
function sessionNotFound(res: Response, id: string | number | null = null) {
  res.status(404).json({
    jsonrpc: "2.0",
    error: { code: -32001, message: "Session not found" },
    id,
  });
}

/** The most bytes of a session-less POST body parsed to classify it (4 MiB, the SDK's own bound). */
const MAX_BODY_BYTES = 4 * 1024 * 1024;

/** Parses a session-less POST's JSON body, to classify it and to serve it. */
const parseJson = express.json({
  limit: MAX_BODY_BYTES,
  type: () => true,
  // Any JSON value parses, so a primitive body reaches the SDK, which answers
  // it as an invalid request (-32600); -32700 is only for text that is not JSON.
  strict: false,
});

/**
 * Answer a session-less POST whose body could not be parsed the way the SDK
 * answers one: a JSON-RPC error with a null id, as 400 (not JSON) or 413 (too
 * large). Anything else goes on to Express's error handling.
 */
function bodyError(
  error: { type?: string },
  _req: Request,
  res: Response,
  next: NextFunction,
): void {
  if (error.type === "entity.parse.failed") {
    res.status(400).json({
      jsonrpc: "2.0",
      error: {
        code: -32700,
        message: "Parse error: the request body is not valid JSON",
      },
      id: null,
    });
  } else if (error.type === "entity.too.large") {
    res.status(413).json({
      jsonrpc: "2.0",
      error: { code: -32600, message: "Request body too large" },
      id: null,
    });
  } else {
    next(error);
  }
}

/** What `createApp()` can be told; the launcher passes nothing. */
export type StreamableHttpAppOptions = {
  /**
   * How long a 2025-era session may sit idle before it is evicted, in
   * milliseconds; `0` disables eviction. Defaults to what
   * `SESSION_IDLE_TIMEOUT_MILLIS` asks for.
   */
  sessionIdleTimeoutMillis?: number;
  /**
   * The tokens `/mcp` requires. Defaults to what `MCP_AUTH_TOKENS` lists;
   * undefined there means no authentication.
   */
  authTokens?: TokenPrincipals;
  /** Where webhook subscriptions are kept; a test supplies its own. */
  webhooks?: WebhookSubscriptions;
};

/** A request, with who it was authenticated as when `/mcp` requires a token. */
type McpRequest = Request & { auth?: AuthInfo };

/** A 2025-era session: its transport, and the principal that initialized it. */
type Session = {
  transport: NodeStreamableHTTPServerTransport;
  /** Undefined when the server authenticates nobody. */
  principal: string | undefined;
};

/** The Streamable HTTP app, and the handler the launcher installs for SIGINT. */
export type StreamableHttpApp = {
  app: Express;
  shutdown: () => Promise<void>;
};

/**
 * Build the Streamable HTTP transport's Express app: Origin validation, CORS,
 * the `/mcp` POST, GET and DELETE routes, the map from session id to
 * session that they share, the eviction of idle sessions from it, the
 * 2026-07-28 handler, and the shutdown handler that closes them.
 */
export function createApp(
  options: StreamableHttpAppOptions = {},
): StreamableHttpApp {
  const app = express();
  // A browser page may reach this server only from a localhost origin. The
  // SDK's guard answers any other Origin with a 403 before a route or the
  // CORS middleware sees it, preflights included; a request with no Origin
  // (a non-browser client) passes. CORS then grants the origin that passed,
  // so the Inspector's direct connect mode keeps working from localhost.
  const allowOrigin = localhostOriginValidation();
  app.use((req: Request, res: Response, next: NextFunction) => {
    if (allowOrigin(req, res)) next();
  });
  app.use(
    cors({
      origin: true,
      methods: "GET,POST,DELETE",
      preflightContinue: false,
      optionsSuccessStatus: 204,
      exposedHeaders: [
        "mcp-session-id",
        "last-event-id",
        "mcp-protocol-version",
      ],
    }),
  );

  // With tokens configured, every `/mcp` request must carry one (#5687). The
  // principal it yields is what a 2025-era session is bound to, and what the
  // 2026-07-28 side keys webhook subscriptions by. Those outlive a request, so
  // the app holds them.
  const tokens = options.authTokens ?? parseAuthTokens();
  if (tokens) app.use("/mcp", requireBearerToken(tokens));
  const webhooks = options.webhooks ?? new WebhookSubscriptions();

  // The 2026-07-28 side: a fresh server per request, built for the modern
  // era. Its change notifications go out on the handler's subscription bus,
  // which reaches every open subscriptions/listen stream that asked for them.
  // It refuses 2025-era traffic, which the routes below never send it.
  const modern = createMcpHandler(
    ({ authInfo }) =>
      createServer({
        era: "modern",
        principal: principalOf(authInfo),
        webhooks,
        publish: {
          toolsChanged: () => modern.notify.toolsChanged(),
          promptsChanged: () => modern.notify.promptsChanged(),
          resourcesChanged: () => modern.notify.resourcesChanged(),
          resourceUpdated: (uri) => modern.notify.resourceUpdated(uri),
        },
      }).server,
    {
      legacy: "reject",
      onerror: (error) => console.log("Error serving MCP request:", error),
    },
  );
  const serveModern = toNodeHandler(modern);

  // Map sessionId to the session of each client
  const sessions = new Map<string, Session>();

  // The transport of the session a request names, if the request's principal
  // is the one that initialized it. Without authentication both are undefined.
  const ownTransport = (
    sessionId: string,
    req: McpRequest,
  ): NodeStreamableHTTPServerTransport | undefined => {
    const session = sessions.get(sessionId);
    return session && session.principal === principalOf(req.auth)
      ? session.transport
      : undefined;
  };

  // A session nobody has used for the idle timeout is closed, which runs its
  // onclose below, so it is removed and cleaned up as a DELETE would have.
  // Its next request is answered 404, the client's signal to initialize again.
  const idleTimeoutMillis =
    options.sessionIdleTimeoutMillis ?? sessionIdleTimeoutMillis();
  const idle = watchIdleSessions(idleTimeoutMillis, (sessionId) => {
    console.log(
      `Session ${sessionId} idle for ${idleTimeoutMillis} ms, closing it`,
    );
    sessions
      .get(sessionId)
      ?.transport.close()
      .catch((error: unknown) => {
        console.log(`Error closing idle session ${sessionId}:`, error);
        // The session is still held, so watch it again: it is tried again
        // after another timeout rather than kept for good. (If it did end,
        // that later look finds no transport and just forgets it.)
        idle.add(sessionId);
      });
  });

  // A session-less POST's body is parsed once, to classify it and serve it.
  // A POST with a session id is a 2025-era session's, and its transport reads
  // the body itself.
  app.post(
    "/mcp",
    (req: Request, res: Response, next: NextFunction) =>
      req.headers["mcp-session-id"] ? next() : parseJson(req, res, next),
    bodyError,
  );

  // Handle POST requests for client messages
  app.post("/mcp", async (req: McpRequest, res: Response) => {
    console.log("Received MCP POST request");
    try {
      // Check for existing session ID
      const sessionId = req.headers["mcp-session-id"] as string | undefined;

      // A session-less POST that carries the 2026-07-28 envelope is served
      // by the modern handler; everything else stays on the 2025-era path.
      if (
        !sessionId &&
        !(await isLegacyRequest(await toWebRequest(req, req.body)))
      ) {
        await serveModern(req, res, req.body);
        return;
      }

      let transport: NodeStreamableHTTPServerTransport;

      const own = sessionId ? ownTransport(sessionId, req) : undefined;
      if (sessionId && own) {
        // Reuse existing transport
        transport = own;
      } else if (!sessionId) {
        const { server, cleanup } = createServer();

        // New initialization request
        const eventStore = new InMemoryEventStore();
        transport = new NodeStreamableHTTPServerTransport({
          sessionIdGenerator: () => randomUUID(),
          eventStore, // Enable resumability
          onsessioninitialized: (sessionId: string) => {
            // Store the session by its ID when a session is initialized
            // This avoids race conditions where requests might come in before the session is stored
            console.log(`Session initialized with ID: ${sessionId}`);
            sessions.set(sessionId, {
              transport,
              principal: principalOf(req.auth),
            });
            idle.add(sessionId);
          },
        });

        // Set up onclose handler to clean up transport when closed
        server.server.onclose = async () => {
          const sid = transport.sessionId;
          if (sid && sessions.has(sid)) {
            console.log(
              `Transport closed for session ${sid}, removing from transports map`,
            );
            sessions.delete(sid);
            idle.remove(sid);
            cleanup();
          }
        };

        // A request keeps its session from being evicted until it is answered
        // or cancelled, even once its HTTP response has closed (#5913). The
        // server chains to this onmessage when it connects; a response that
        // fails to send ends its request too, since it is not sent again.
        // (Only an initialized session's messages get this far, so the id is set.)
        transport.onmessage = (message) => {
          idle.received(transport.sessionId!, message);
        };
        const send = transport.send.bind(transport);
        transport.send = async (message, options) => {
          try {
            await send(message, options);
          } finally {
            idle.sent(transport.sessionId!, message);
          }
        };

        // Connect the transport to the MCP server BEFORE handling the request
        // so responses can flow back through the same transport
        await server.connect(transport);
        await transport.handleRequest(req, res, req.body);
        return;
      } else {
        // A session ID this app does not know, has already ended, or holds
        // for another principal
        sessionNotFound(res, await readRequestId(req));
        return;
      }

      // Handle the request with existing transport - no need to reconnect
      // The existing transport is already connected to the server
      // (the session is in use for as long as this response stays open)
      idle.hold(sessionId, res);
      await transport.handleRequest(req, res);
    } catch (error) {
      console.log("Error handling MCP request:", error);
      if (!res.headersSent) {
        res.status(500).json({
          jsonrpc: "2.0",
          error: {
            code: -32603,
            message: "Internal server error",
          },
          id: req?.body?.id,
        });
        return;
      }
    }
  });

  // Handle GET requests for SSE streams
  app.get("/mcp", async (req: McpRequest, res: Response) => {
    console.log("Received MCP GET request");
    const sessionId = req.headers["mcp-session-id"] as string | undefined;
    if (!sessionId) {
      res.status(400).json({
        jsonrpc: "2.0",
        error: {
          code: -32000,
          message: "Bad Request: No valid session ID provided",
        },
        id: req?.body?.id,
      });
      return;
    }
    const transport = ownTransport(sessionId, req);
    if (!transport) {
      sessionNotFound(res);
      return;
    }

    // Check for Last-Event-ID header for resumability
    const lastEventId = req.headers["last-event-id"] as string | undefined;
    if (lastEventId) {
      console.log(`Client reconnecting with Last-Event-ID: ${lastEventId}`);
    } else {
      console.log(`Establishing new SSE stream for session ${sessionId}`);
    }

    // The session is in use for as long as this stream stays open
    idle.hold(sessionId, res);
    await transport.handleRequest(req, res);
  });

  // Handle DELETE requests for session termination
  app.delete("/mcp", async (req: McpRequest, res: Response) => {
    const sessionId = req.headers["mcp-session-id"] as string | undefined;
    if (!sessionId) {
      res.status(400).json({
        jsonrpc: "2.0",
        error: {
          code: -32000,
          message: "Bad Request: No valid session ID provided",
        },
        id: req?.body?.id,
      });
      return;
    }
    const transport = ownTransport(sessionId, req);
    if (!transport) {
      sessionNotFound(res);
      return;
    }

    console.log(
      `Received session termination request for session ${sessionId}`,
    );

    try {
      await transport.handleRequest(req, res);
    } catch (error) {
      console.log("Error handling session termination:", error);
      if (!res.headersSent) {
        res.status(500).json({
          jsonrpc: "2.0",
          error: {
            code: -32603,
            message: "Error handling session termination",
          },
          id: req?.body?.id,
        });
        return;
      }
    }
  });

  // Handle server shutdown
  const shutdown = async () => {
    console.log("Shutting down server...");

    // Stop looking for idle sessions: every session is closed below
    idle.stop();

    // End the 2026-07-28 requests and subscription streams in flight
    await modern.close();

    // End webhook deliveries and their timers, now that no request can add one
    webhooks.close();

    // Close all active transports to properly clean up resources
    // (a snapshot, since closing a transport removes it from the map)
    for (const [sessionId, { transport }] of [...sessions]) {
      try {
        console.log(`Closing transport for session ${sessionId}`);
        await transport.close();
        sessions.delete(sessionId);
      } catch (error) {
        console.log(`Error closing transport for session ${sessionId}:`, error);
      }
    }

    console.log("Server shutdown complete");
    process.exit(0);
  };

  return { app, shutdown };
}

/**
 * Start the Streamable HTTP server as the launcher does: build the app, bind
 * it to `PORT` (default 3001) on `HOST` (default loopback), and install its
 * shutdown handler for SIGINT.
 */
export function startStreamableHttpServer(): Server {
  console.log("Starting Streamable HTTP server...");
  const { app, shutdown } = createApp();

  // Start the server
  const PORT = process.env.PORT || 3001;
  const HOST = bindHost();
  const httpServer = listenOrExit(
    app,
    PORT,
    HOST,
    `MCP Streamable HTTP Server listening on ${hostAndPort(HOST, PORT)}`,
  );

  // Handle server shutdown
  process.on("SIGINT", shutdown);

  return httpServer;
}
