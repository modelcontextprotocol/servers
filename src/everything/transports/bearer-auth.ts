// Optional bearer authentication for the Streamable HTTP transport (#5687).
//
// Off unless `MCP_AUTH_TOKENS` is set, and then the server behaves as if this
// file were not here. It exists because webhook delivery needs an
// authenticated principal: the Events extension makes the principal part of a
// subscription's identity, so a server that cannot say who is calling may
// offer poll and push only.
//
// The variable maps static tokens to principal names,
// `alice:<token>,bob:<token>`. That is the smallest thing that yields a
// principal, not an authorization server: there are no scopes, no expiry and
// no OAuth metadata, and a token is revoked by restarting without it. Once it
// is set, every request to `/mcp` in either protocol era needs a valid token
// and gets a 401 without one, rather than falling back to anonymous access,
// because someone who sets tokens means to keep others out.
//
// Tokens are kept as SHA-256 digests only. None is logged, put in an error
// (a malformed entry is named by its position), or handed on to a request
// handler. The variable's `AUTH` segment makes the `get-env` tool mask it.

import { createHash } from "node:crypto";
import {
  bearerAuthChallengeResponse,
  OAuthError,
  OAuthErrorCode,
  verifyBearerToken,
  type AuthInfo,
  type OAuthTokenVerifier,
} from "@modelcontextprotocol/server";
import type { NextFunction, Request, Response } from "express";

/** The variable that turns authentication on. */
export const AUTH_TOKENS_VAR = "MCP_AUTH_TOKENS";

/** The shortest token accepted, so that one cannot be guessed. */
const MIN_TOKEN_LENGTH = 16;

const PRINCIPAL = /^[A-Za-z0-9._@-]{1,64}$/;
/** RFC 6750's `b64token`, what an Authorization header can carry. */
const TOKEN = /^[A-Za-z0-9\-._~+/]+=*$/;

/** The principal of each token, by the token's digest. */
export type TokenPrincipals = ReadonlyMap<string, string>;

function digest(token: string): string {
  return createHash("sha256").update(token).digest("hex");
}

/**
 * Parse `MCP_AUTH_TOKENS`: comma-separated `principal:token` pairs, where one
 * principal may have several tokens. Unset or empty is undefined,
 * authentication off. A malformed entry throws, which stops the server from
 * starting: skipping it, or serving without authentication, would not be what
 * was asked for.
 */
export function parseAuthTokens(
  value: string | undefined = process.env[AUTH_TOKENS_VAR],
): TokenPrincipals | undefined {
  if (value === undefined || value.trim() === "") return undefined;
  const principals = new Map<string, string>();
  for (const [index, raw] of value.split(",").entries()) {
    const entry = raw.trim();
    const colon = entry.indexOf(":");
    const principal = entry.slice(0, Math.max(colon, 0));
    const token = entry.slice(colon + 1);
    const problem = !PRINCIPAL.test(principal)
      ? "must be <principal>:<token>, with a principal of 1 to 64 letters, digits, '.', '_', '@' or '-'"
      : token.length < MIN_TOKEN_LENGTH || !TOKEN.test(token)
        ? `needs a token of at least ${MIN_TOKEN_LENGTH} characters that an Authorization header can carry`
        : principals.has(digest(token))
          ? "repeats a token"
          : undefined;
    if (problem !== undefined) {
      throw new Error(`${AUTH_TOKENS_VAR}: entry ${index + 1} ${problem}`);
    }
    principals.set(digest(token), principal);
  }
  return principals;
}

/** The principal a request was authenticated as, if it was. */
export function principalOf(
  authInfo: AuthInfo | undefined,
): string | undefined {
  return authInfo?.clientId;
}

/**
 * Express middleware that requires a token from `tokens`, and puts who it
 * belongs to on the request, where the SDK's handlers find it.
 */
export function requireBearerToken(tokens: TokenPrincipals) {
  const verifier: OAuthTokenVerifier = {
    verifyAccessToken: async (token) => {
      const principal = tokens.get(digest(token));
      if (principal === undefined) {
        throw new OAuthError(OAuthErrorCode.InvalidToken, "Unknown token");
      }
      return {
        // Left out on purpose: no handler needs the credential itself.
        token: "",
        clientId: principal,
        scopes: [],
        // The SDK requires an expiry. These tokens have none, so each request
        // gets one of its own.
        expiresAt: Math.floor(Date.now() / 1000) + 60,
      };
    },
  };
  return async (
    req: Request & { auth?: AuthInfo },
    res: Response,
    next: NextFunction,
  ): Promise<void> => {
    try {
      req.auth = await verifyBearerToken(req.headers.authorization, {
        verifier,
      });
    } catch (error) {
      const challenge = bearerAuthChallengeResponse(error);
      res
        .status(challenge.status)
        .set(Object.fromEntries(challenge.headers))
        .send(await challenge.text());
      return;
    }
    next();
  };
}
