/**
 * Characterizes that a credential value does not surface through the error
 * paths of tools other than `get-env` (#5646). The `get-env` masking contract
 * is pinned on its own success path in `tools.test.ts`; this file plants a
 * value under a name every reading of the masking rule treats as
 * credential-like (`OPENAI_API_KEY`) and checks the whole serialized result
 * of a validation error and of `gzip-file-as-resource`'s private-address
 * refusal for it, with `GET_ENV_INCLUDE_SECRETS` off and on. The opt-in is
 * documented as opening `get-env`'s own output, not other tools' errors.
 *
 * An absence assertion passes vacuously when the surface it reads is empty
 * or is not the one intended, so each case also pins what the error does
 * say (the problem with the argument, or that the address is not public),
 * and the opt-in case first shows `get-env` really returns the value
 * unmasked, so the flag is known to be in effect.
 *
 * The gzip tool reads `GZIP_ALLOW_PRIVATE_IPS` and `GZIP_ALLOWED_DOMAINS`
 * when its module loads, and a domain allowlist refuses a host before the
 * address check runs, so both are cleared before the server is imported:
 * the refusal must not depend on the developer's shell. The cases were first prototyped by GitHub user
 * Shanmukh-l33t on the issue.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { connect, contentOf, textOf, type Session } from "./harness.js";
import { INCLUDE_SECRETS_VAR } from "../tools/get-env.js";

vi.hoisted(() => {
  vi.stubEnv("GZIP_ALLOW_PRIVATE_IPS", "");
  vi.stubEnv("GZIP_ALLOWED_DOMAINS", "");
});

/** The planted credential value, unique enough not to occur by accident. */
const SECRET = "planted-secret-5646-7f3a";

/** A loopback URL the gzip tool refuses before requesting anything. */
const LOOPBACK_URL = "http://127.0.0.1:9/secret";

let session: Session | undefined;

afterEach(async () => {
  await session?.close();
  session = undefined;
  vi.unstubAllEnvs();
});

/**
 * Plants the secret, sets the opt-in, and opens a session on a fresh server.
 *
 * @param {string | undefined} includeSecrets - The value for GET_ENV_INCLUDE_SECRETS.
 * @returns {Promise<Session>} The connected session.
 */
async function open(includeSecrets: string | undefined): Promise<Session> {
  vi.stubEnv("OPENAI_API_KEY", SECRET);
  vi.stubEnv(INCLUDE_SECRETS_VAR, includeSecrets);
  session = await connect();
  return session;
}

/**
 * Calls a tool and returns the result with the text of its content joined.
 *
 * @param {Session} s - The session to call through.
 * @param {string} name - The tool name.
 * @param {Record<string, unknown>} args - The tool arguments.
 * @returns {Promise<{ serialized: string; text: string; isError: unknown }>}
 *   The whole result as JSON, its text, and its error flag.
 */
async function callTool(
  s: Session,
  name: string,
  args: Record<string, unknown>,
): Promise<{ serialized: string; text: string; isError: unknown }> {
  const result = await s.client.callTool({ name, arguments: args });
  return {
    serialized: JSON.stringify(result),
    text: contentOf(result).map(textOf).join("\n"),
    isError: result.isError,
  };
}

describe("error paths carry no credential value", () => {
  it("not in a validation error, with masking on", async () => {
    const s = await open(undefined);

    const structured = await callTool(s, "get-structured-content", {
      location: "Paris",
    });
    expect(structured.isError).toBe(true);
    expect(structured.text).toContain(
      "Invalid arguments for tool get-structured-content",
    );
    expect(structured.text).toContain("location: Invalid option");
    expect(structured.serialized).not.toContain(SECRET);

    const annotated = await callTool(s, "get-annotated-message", {
      messageType: "info",
    });
    expect(annotated.isError).toBe(true);
    expect(annotated.text).toContain(
      "Invalid arguments for tool get-annotated-message",
    );
    expect(annotated.text).toContain("messageType: Invalid option");
    expect(annotated.serialized).not.toContain(SECRET);
  });

  it("not in the gzip tool's private-address refusal, with masking on", async () => {
    const s = await open(undefined);
    const refusal = await callTool(s, "gzip-file-as-resource", {
      name: "x.gz",
      data: LOOPBACK_URL,
    });
    expect(refusal.isError).toBe(true);
    expect(refusal.text).toContain("not a public address");
    expect(refusal.serialized).not.toContain(SECRET);
  });

  it("not in the gzip tool's refusal even with GET_ENV_INCLUDE_SECRETS=1", async () => {
    const s = await open("1");

    // Control: the opt-in is in effect, so get-env returns the value as is.
    const env = await s.client.callTool({ name: "get-env", arguments: {} });
    expect(JSON.parse(textOf(contentOf(env)[0])).OPENAI_API_KEY).toBe(SECRET);

    const refusal = await callTool(s, "gzip-file-as-resource", {
      name: "x.gz",
      data: LOOPBACK_URL,
    });
    expect(refusal.isError).toBe(true);
    expect(refusal.text).toContain("not a public address");
    expect(refusal.serialized).not.toContain(SECRET);
  });
});
