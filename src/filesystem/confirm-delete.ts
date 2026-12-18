// Asks the user before delete_file or delete_directory removes anything
// (#5723). The tools first call takeAnswer(), which reads the user's answer if
// the call carries one, and then confirmDelete() with the entry they have just
// validated; it returns the question to put to the user, returns nothing when
// the delete may go ahead, or throws the reason it may not.
//
// The question is a form elicitation returned with inputRequired(), so one
// code path serves both protocol eras: a 2026-07-28 client answers by retrying
// the call, and the SDK's legacy shim sends a 2025-era client a real
// elicitation/create request and runs the handler again with the answer.
//
// Either way the handler starts over when the answer arrives, possibly on
// another server instance (HTTP builds one per request) and after any amount of
// time. So the question carries a requestState naming what was asked about: a
// digest of the kind, the resolved path and the entry's identity. The tool
// validates the path again on the retry, and the answer counts only if the
// entry it finds now has the same digest. An answer given for one path cannot
// be spent on another, nor on a file put there since. The state comes back
// through the client, so it is signed and expires (the SDK rejects a tampered
// or expired one with -32602 before the handler runs). It also counts once:
// the same file can come back to the same path (from another hard link, say),
// so an answered question is remembered until its state expires. It is spent
// before the path is validated, so one whose delete is then refused (the
// directory was filled meanwhile) cannot be used later without asking again.
//
// A client that cannot be asked gets a refusal, unless the operator started
// the server with --allow-unconfirmed-delete. The flag covers only those
// clients: one that can be asked is asked whatever the flag says.

import { createHash, randomUUID } from "crypto";
import {
  acceptedContent,
  CLIENT_CAPABILITIES_META_KEY,
  createRequestStateCodec,
  inputRequired,
  inputResponse,
  type InputRequiredResult,
  type McpServer,
  type ServerContext,
} from "@modelcontextprotocol/server";
import { z } from "zod";
import type { DeletableEntry } from "./lib.js";

/** The command-line option that lets a client that cannot be asked delete. */
export const ALLOW_UNCONFIRMED_DELETE = "--allow-unconfirmed-delete";

/**
 * What the signed requestState holds: the question's own id, and which entry
 * it was about.
 */
interface DeleteState {
  id: string;
  target: string;
}

/** How long an answer is accepted after its question was asked. */
const STATE_TTL_SECONDS = 600;

/**
 * Signs and verifies that state. The key is this process's own: every server
 * instance in it must accept a state another one minted, and no other process
 * needs to.
 */
export const deleteStateCodec = createRequestStateCodec<DeleteState>({
  key: crypto.getRandomValues(new Uint8Array(32)),
  ttlSeconds: STATE_TTL_SECONDS,
});

// The questions already answered, each with the time its state has expired by,
// oldest first. Process-wide, like the key, since HTTP builds a server per
// request. Only a state this process signed gets in, and it leaves on expiry.
const answered = new Map<string, number>();

/** Record that the question `id` was answered; false if it already was. */
function markAnswered(id: string): boolean {
  const now = Date.now();
  for (const [old, expiry] of answered) {
    if (expiry > now) break;
    answered.delete(old);
  }
  if (answered.has(id)) return false;
  // A second more than the state lives, which is counted in whole seconds.
  answered.set(id, now + (STATE_TTL_SECONDS + 1) * 1000);
  return true;
}

const QUESTION = "confirm";

const ConfirmationSchema = z.object({
  confirm: z
    .boolean()
    .describe("Select to delete it. Anything else deletes nothing."),
});

/** The part of a client's declared capabilities that decides the question. */
const ElicitationCapabilitySchema = z.object({
  elicitation: z
    .object({ form: z.unknown().optional(), url: z.unknown().optional() })
    .optional(),
});

/** Where a 2026-07-28 request declares its client's capabilities. */
const EnvelopeSchema = z.object({
  [CLIENT_CAPABILITIES_META_KEY]: ElicitationCapabilitySchema,
});

/**
 * Whether the client takes form elicitation, which a bare `{}` declares too.
 * It says so on the request itself on 2026-07-28, and at initialize on a
 * 2025-era connection. A 2025-era request over stateless HTTP says nothing,
 * and no question could reach that client.
 */
export function canAskUser(
  server: McpServer,
  ctx: ServerContext,
  era: "legacy" | "modern",
): boolean {
  const declared =
    era === "modern"
      ? EnvelopeSchema.safeParse(ctx.mcpReq.envelope).data?.[
          CLIENT_CAPABILITIES_META_KEY
        ]
      : server.server.getClientCapabilities();
  const elicitation = declared?.elicitation;
  return (
    elicitation !== undefined &&
    (elicitation.form !== undefined || elicitation.url === undefined)
  );
}

/** One value for the entry, different for any other path or any other entry. */
function digestOf({ kind, path, identity }: DeletableEntry): string {
  const { dev, ino, birthtimeNs } = identity;
  return createHash("sha256")
    .update(JSON.stringify([kind, path, `${dev}:${ino}:${birthtimeNs}`]))
    .digest("base64url");
}

/**
 * `path` quoted for the question, with the characters that would let a file's
 * name rewrite it (line breaks, control and direction-changing characters)
 * shown as escapes. A backslash and a quote are escaped too, so that no two
 * paths read the same.
 */
function quoted(path: string): string {
  const visible = path
    .replace(/[\\"]/g, "\\$&")
    .replace(
      /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu,
      (character) => `\\u{${character.codePointAt(0)?.toString(16)}}`,
    );
  return `"${visible}"`;
}

/** The question about `entry`, with the state that ties the answer to it. */
async function ask(entry: DeletableEntry): Promise<InputRequiredResult> {
  const what = entry.kind === "file" ? "file" : "empty directory";
  return inputRequired({
    inputRequests: {
      [QUESTION]: inputRequired.elicit({
        message: `Delete the ${what} ${quoted(entry.path)}? This cannot be undone.`,
        requestedSchema: ConfirmationSchema,
      }),
    },
    requestState: await deleteStateCodec.mint({
      id: randomUUID(),
      target: digestOf(entry),
    }),
  });
}

/** The user's answer to a question this server asked. */
export interface Answer {
  /** The digest of the entry the question was about. */
  readonly target: string;
  readonly action: "accept" | "decline" | "cancel";
  /** Whether they also selected `confirm`. */
  readonly confirmed: boolean;
}

/**
 * The answer this call carries, which is spent by reading it, or undefined
 * when it carries none (one with no state answers no question this server
 * asked). Throws when the question was already answered. Called before
 * anything else can fail.
 */
export function takeAnswer(ctx: ServerContext): Answer | undefined {
  const state = ctx.mcpReq.requestState<DeleteState>();
  const answer = inputResponse(ctx.mcpReq.inputResponses, QUESTION);
  if (state === undefined || answer.kind !== "elicit") return undefined;
  if (!markAnswered(state.id)) {
    throw new Error(
      "Nothing was deleted: the question this answers was already answered once. Call the tool again to ask again.",
    );
  }
  const content = acceptedContent(
    ctx.mcpReq.inputResponses,
    QUESTION,
    ConfirmationSchema,
  );
  return {
    target: state.target,
    action: answer.action,
    confirmed: content?.confirm === true,
  };
}

/**
 * Decide whether `entry`, validated for this very call, may be deleted.
 * Returns the question to send when the user has not answered yet and
 * undefined when they confirmed this entry (or, with `canAsk` false, when
 * `allowUnconfirmed` is set); throws in every other case.
 */
export async function confirmDelete(
  entry: DeletableEntry,
  answer: Answer | undefined,
  canAsk: boolean,
  allowUnconfirmed: boolean,
): Promise<InputRequiredResult | undefined> {
  if (!canAsk) {
    if (allowUnconfirmed) return undefined;
    throw new Error(
      `Nothing was deleted: deleting ${entry.path} needs the user's confirmation, and the server cannot ask for it on this connection (the client does not support form elicitation, or is a 2025-era client over HTTP). The server's operator can allow deleting without confirmation by starting it with ${ALLOW_UNCONFIRMED_DELETE}.`,
    );
  }
  if (answer === undefined) return ask(entry);
  if (answer.action !== "accept") {
    throw new Error(
      `Nothing was deleted: the user ${answer.action === "decline" ? "declined" : "cancelled"} the request to delete ${entry.path}.`,
    );
  }
  if (answer.target !== digestOf(entry)) {
    throw new Error(
      `Nothing was deleted: ${entry.path} is not the entry the user was asked about. It was replaced, or the path changed, after the question; call the tool again to ask again.`,
    );
  }
  if (!answer.confirmed) {
    throw new Error(
      `Nothing was deleted: the user did not confirm deleting ${entry.path}.`,
    );
  }
  return undefined;
}
