#!/usr/bin/env node
// The entry point of the filesystem server (the package's bin). It
// parses the command line (its options, such as --read-only or --read-only-dir,
// and the allowed directories), resolves the allowed directories and serves
// createServer() on stdio through the SDK's serveStdio entry, which answers
// 2026-07-28 clients (server/discover, no handshake) and 2025-era clients
// (initialize, then Roots) from the same factory (#4852), or, with
// --transport streamable-http, over Streamable HTTP (http.ts, #576), where
// Roots cannot reach the server and the directories must be given here. Everything runs inside
// main(), and main() runs only when this file is the process entry point, so
// importing the module (as the tests do) starts nothing (#4854). main() takes
// the argv and the stdio streams as parameters so the tests can drive the real
// startup path in-process.

import type { Readable, Writable } from "node:stream";
import { realpathSync } from "fs";
import fs from "fs/promises";
import path from "path";
import { fileURLToPath } from "url";
import {
  serveStdio,
  StdioServerTransport,
  type StdioServerHandle,
} from "@modelcontextprotocol/server/stdio";
import {
  assertRepresentableDirectoryArgument,
  assertRepresentableDirectoryPath,
  normalizePathFormat,
  expandHome,
  realpathWithRetry,
} from "./path-utils.js";
import { createServer } from "./server.js";
import {
  httpEndpoint,
  startHttpServer,
  type RunningHttpServer,
} from "./http.js";
import { describeAllowedDirectories } from "./allowed-directories.js";
import {
  describeReadOnlyDirectories,
  resolveReadOnlyDirectories,
  type ReadOnlyDirectories,
} from "./read-only-directories.js";
import { ALLOW_UNCONFIRMED_DELETE } from "./confirm-delete.js";

/**
 * Resolve the allowed directories given on the command line, warning about and
 * dropping any that are missing or not directories. Exits the process when
 * directories were given and none of them is usable. Rejects, so the server
 * does not start, when a directory's absolute or resolved path is not valid
 * UTF-8 text (assertRepresentableDirectoryPath).
 */
export async function resolveAllowedDirectories(
  args: string[],
): Promise<string[]> {
  // Store allowed directories in normalized and resolved form
  // We store BOTH the original path AND the resolved path to handle symlinks correctly
  // This fixes the macOS /tmp -> /private/tmp symlink issue where users specify /tmp
  // but the resolved path is /private/tmp
  const allowedDirectories = (
    await Promise.all(
      args.map(async (dir) => {
        const expanded = expandHome(dir);
        const absolute = path.resolve(expanded);
        // normalizePathFormat, not normalizePath, for both forms: a trailing
        // space or quote is part of a POSIX filename, so trimming it would
        // allow the sibling that lacks it (#5320). Trimming after
        // path.resolve could only ever remove a trailing character, never
        // shell-quoting leftovers at the start, so the argument is taken
        // exactly as the shell passed it.
        const normalizedOriginal = normalizePathFormat(absolute);
        // The working directory and HOME are decoded as lossily as the
        // argument, so the path is checked again once they are spliced in.
        assertRepresentableDirectoryPath(absolute, dir);
        let resolved: string;
        try {
          // Security: Resolve symlinks in allowed directories during startup
          // This ensures we know the real paths and can validate against them later
          resolved = await realpathWithRetry(absolute);
        } catch {
          // If we can't resolve (doesn't exist), use the normalized absolute path
          // This allows configuring allowed dirs that will be created later
          return [normalizedOriginal];
        }
        // realpath's result is decoded lossily too: a symlink to a directory
        // whose name is not valid UTF-8 resolves to a name that may be
        // another entry. Refuse rather than allow that entry.
        assertRepresentableDirectoryPath(resolved, dir);
        const normalizedResolved = normalizePathFormat(resolved);
        // Return both original and resolved paths if they differ
        // This allows matching against either /tmp or /private/tmp on macOS
        if (normalizedOriginal !== normalizedResolved) {
          return [normalizedOriginal, normalizedResolved];
        }
        return [normalizedResolved];
      }),
    )
  ).flat();

  // Filter to only accessible directories, warn about inaccessible ones
  const accessibleDirectories: string[] = [];
  for (const dir of allowedDirectories) {
    try {
      const stats = await fs.stat(dir);
      if (stats.isDirectory()) {
        accessibleDirectories.push(dir);
      } else {
        console.error(`Warning: ${dir} is not a directory, skipping`);
      }
    } catch {
      console.error(`Warning: Cannot access directory ${dir}, skipping`);
    }
  }

  // Exit only if ALL paths are inaccessible (and some were specified)
  if (accessibleDirectories.length === 0 && allowedDirectories.length > 0) {
    console.error("Error: None of the specified directories are accessible");
    process.exit(1);
  }

  return accessibleDirectories;
}

/** What the command line asks for: the directories, and the options. */
export interface ParsedArgs {
  /** The allowed directories, as given (resolveAllowedDirectories resolves them). */
  directories: string[];
  /** `--read-only`: serve only the tools that cannot change anything (#632). */
  readOnly: boolean;
  /** `--confine-roots`: keep a client's Roots inside the directories (#3133). */
  confineRoots: boolean;
  /**
   * `--read-only-dir <path>`, repeatable: directories every write tool
   * refuses (#5348). Each is also an allowed directory, so it need not be
   * listed twice.
   */
  readOnlyDirectories: string[];
  /**
   * `--allow-unconfirmed-delete`: the delete tools may delete when the client
   * cannot ask the user to confirm (#5723).
   */
  allowUnconfirmedDelete: boolean;
  /** `--compact-tree`: directory_tree returns JSON without indentation (#5970). */
  compactTree: boolean;
  /** `--transport <name>`: how the server is reached (#576). */
  transport: TransportName;
}

/** The transports `--transport` can name. */
export const TRANSPORTS = ["stdio", "streamable-http"] as const;
export type TransportName = (typeof TRANSPORTS)[number];

/** `value` as a transport name; throws on any other value. */
function transportName(value: string): TransportName {
  if (!(TRANSPORTS as readonly string[]).includes(value)) {
    throw new Error(
      `Unknown transport ${JSON.stringify(value)}: expected stdio or streamable-http`,
    );
  }
  return value as TransportName;
}

/**
 * What an argument meant as an option starts with: a hyphen, or one of the
 * dashes (U+2010 to U+2015, U+2212) that a word processor or a web page puts in
 * place of `--`.
 */
const LEADING_DASH = /^[-\u2010-\u2015\u2212]/;

const READ_ONLY_DIR_NEEDS_DIRECTORY =
  "--read-only-dir needs a directory after it";

/**
 * Split the command line into options and allowed directories. An option may
 * appear anywhere; `--` ends the options, so a directory whose name is an
 * option's can still be given after it. Any other argument that starts with a
 * dash throws (LEADING_DASH): taken for a directory that does not exist, a
 * mistyped `--read-only` was skipped and the server started writable (#6068).
 * What is left is a directory. `--read-only-dir` takes the next argument as
 * its directory, whatever it looks like (or `--read-only-dir=<path>`), and
 * throws when there is none. `--transport` takes the next argument (or
 * `--transport=<name>`) and throws when it is missing or names no transport. A directory, either kind,
 * that is not valid UTF-8 text throws too (assertRepresentableDirectoryArgument):
 * Node has already replaced what it could not decode, so the string may name
 * a different directory from the one given.
 */
export function parseArgs(args: string[]): ParsedArgs {
  const parsed: ParsedArgs = {
    directories: [],
    readOnly: false,
    confineRoots: false,
    readOnlyDirectories: [],
    allowUnconfirmedDelete: false,
    compactTree: false,
    transport: "stdio",
  };
  let options = true;
  for (let index = 0; index < args.length; index++) {
    const arg = args[index];
    if (options && arg === "--") {
      options = false;
    } else if (options && arg === "--read-only") {
      parsed.readOnly = true;
    } else if (options && arg === "--confine-roots") {
      parsed.confineRoots = true;
    } else if (options && arg === ALLOW_UNCONFIRMED_DELETE) {
      parsed.allowUnconfirmedDelete = true;
    } else if (options && arg === "--compact-tree") {
      parsed.compactTree = true;
    } else if (options && arg === "--read-only-dir") {
      index++;
      if (index >= args.length) {
        throw new Error(READ_ONLY_DIR_NEEDS_DIRECTORY);
      }
      assertRepresentableDirectoryArgument(args[index], index + 1);
      parsed.readOnlyDirectories.push(args[index]);
    } else if (options && arg.startsWith("--read-only-dir=")) {
      const directory = arg.slice("--read-only-dir=".length);
      if (directory === "") {
        throw new Error(READ_ONLY_DIR_NEEDS_DIRECTORY);
      }
      assertRepresentableDirectoryArgument(directory, index + 1);
      parsed.readOnlyDirectories.push(directory);
    } else if (options && arg === "--transport") {
      index++;
      if (index >= args.length) {
        throw new Error("--transport needs a value: stdio or streamable-http");
      }
      parsed.transport = transportName(args[index]);
    } else if (options && arg.startsWith("--transport=")) {
      parsed.transport = transportName(arg.slice("--transport=".length));
    } else if (options && LEADING_DASH.test(arg)) {
      throw new Error(
        `Unknown option ${JSON.stringify(arg)}. For a directory whose name starts with a dash, put -- before it or write it as a path, such as ${JSON.stringify(`./${arg}`)}`,
      );
    } else {
      assertRepresentableDirectoryArgument(arg, index + 1);
      parsed.directories.push(arg);
    }
  }
  return parsed;
}

/** Why Streamable HTTP will not start without command-line directories. */
export const HTTP_NEEDS_DIRECTORIES_ERROR =
  "Streamable HTTP needs the allowed directories on the command line: over HTTP the server cannot ask a client for its Roots";

/**
 * Serve the server with the allowed directories in `args`: over stdio by
 * default, where the first message the client sends picks the connection's
 * protocol era and the factory builds the server for it, or over Streamable
 * HTTP on `HOST`:`PORT` with `--transport streamable-http`, which needs at
 * least one usable directory. A transport error, including one that stops the
 * transport from starting, is reported on stderr.
 */
export async function main(
  args: string[] = process.argv.slice(2),
  stdin: Readable = process.stdin,
  stdout: Writable = process.stdout,
): Promise<StdioServerHandle | RunningHttpServer> {
  const {
    directories,
    readOnly,
    confineRoots,
    readOnlyDirectories,
    allowUnconfirmedDelete,
    compactTree,
    transport,
  } = parseArgs(args);
  if (transport === "streamable-http") {
    // Rejects, so the server does not start, on a read-only directory that
    // cannot be resolved, as on stdio.
    const allowedDirectories = await resolveAllowedDirectories([
      ...directories,
      ...readOnlyDirectories,
    ]);
    if (allowedDirectories.length === 0) {
      throw new Error(HTTP_NEEDS_DIRECTORIES_ERROR);
    }
    const resolvedReadOnlyDirectories =
      await resolveReadOnlyDirectories(readOnlyDirectories);
    const running = await startHttpServer(
      ({ era }) =>
        createServer(allowedDirectories, {
          era,
          readOnly,
          confineRoots,
          readOnlyDirectories: resolvedReadOnlyDirectories,
          allowUnconfirmedDelete,
          compactTree,
        }),
      httpEndpoint(),
    );
    console.error(
      `Secure MCP Filesystem Server running on Streamable HTTP at ${running.url}`,
    );
    announceOptions(
      readOnly,
      resolvedReadOnlyDirectories.directories,
      allowUnconfirmedDelete,
      compactTree,
    );
    console.error(
      describeAllowedDirectories(allowedDirectories, { from: "command-line" }),
    );
    return releasingOnClose(running, resolvedReadOnlyDirectories);
  }
  if (directories.length === 0 && readOnlyDirectories.length === 0) {
    console.error(
      "Usage: mcp-server-filesystem [--transport stdio|streamable-http] [--read-only] [--confine-roots] [--read-only-dir <dir>]... [--allow-unconfirmed-delete] [--compact-tree] [allowed-directory] [additional-directories...]",
    );
    console.error("Note: Allowed directories can be provided via:");
    console.error("  1. Command-line arguments (shown above)");
    console.error(
      "  2. MCP roots protocol (deprecated; 2025-era clients that support it)",
    );
    console.error(
      "At least one directory must be provided by EITHER method for the server to operate.",
    );
  }

  // A read-only directory is an allowed directory too (#5348).
  const allowedDirectories = await resolveAllowedDirectories([
    ...directories,
    ...readOnlyDirectories,
  ]);
  // Rejects, so the server does not start, when a read-only directory
  // cannot be resolved: it could not be protected reliably.
  const resolvedReadOnlyDirectories =
    await resolveReadOnlyDirectories(readOnlyDirectories);
  // With no directories and a 2025-era client without Roots, the server
  // closes the connection after initialize (#4992); exit non-zero so the
  // failure shows.
  const handle = serveStdio(
    ({ era }) =>
      createServer(allowedDirectories, {
        era,
        readOnly,
        confineRoots,
        readOnlyDirectories: resolvedReadOnlyDirectories,
        allowUnconfirmedDelete,
        compactTree,
        onCannotOperate: () => process.exit(1),
      }),
    {
      transport: new StdioServerTransport(stdin, stdout),
      // serveStdio reports a transport that fails, including one that cannot
      // start, here rather than by rejecting, so record the failure in the
      // exit status for whatever supervises the process.
      onerror: (error) => {
        console.error("Transport error:", error);
        process.exitCode = 1;
      },
    },
  );
  console.error("Secure MCP Filesystem Server running on stdio");
  announceOptions(
    readOnly,
    resolvedReadOnlyDirectories.directories,
    allowUnconfirmedDelete,
    compactTree,
  );
  if (confineRoots && allowedDirectories.length === 0) {
    console.error(
      "Warning: --confine-roots has no effect without command-line directories; a client's Roots will set the allowed directories",
    );
  }
  if (allowedDirectories.length === 0) {
    console.error(
      "Started without allowed directories - waiting for a 2025-era client to provide roots via MCP protocol",
    );
  } else {
    // The directories in force until a 2025-era client's Roots replace them;
    // on 2026-07-28 they are final (#4912).
    console.error(
      describeAllowedDirectories(allowedDirectories, { from: "command-line" }),
    );
  }
  return releasingOnClose(handle, resolvedReadOnlyDirectories);
}

/**
 * `running`, whose close() also releases the directories the read-only
 * record holds open, after the transport has closed.
 */
function releasingOnClose<T extends { close(): Promise<void> }>(
  running: T,
  readOnlyDirectories: ReadOnlyDirectories,
): T {
  const closeTransport = running.close.bind(running);
  running.close = async () => {
    try {
      await closeTransport();
    } finally {
      await readOnlyDirectories.close();
    }
  };
  return running;
}

/**
 * Announce on stderr the options that change what the server may do or how it
 * answers.
 */
function announceOptions(
  readOnly: boolean,
  readOnlyDirectories: readonly string[],
  allowUnconfirmedDelete: boolean,
  compactTree: boolean,
): void {
  if (readOnly) {
    console.error(
      "Read-only mode: only tools that cannot change the filesystem are served",
    );
  }
  if (readOnlyDirectories.length > 0) {
    console.error(describeReadOnlyDirectories(readOnlyDirectories));
  }
  // Read-only mode withholds the delete tools, so there the flag does nothing.
  if (allowUnconfirmedDelete && !readOnly) {
    console.error(
      "Unconfirmed deletion allowed: a client that cannot ask the user to confirm can delete files and empty directories",
    );
  }
  if (compactTree) {
    console.error(
      "Compact trees: directory_tree returns JSON without indentation",
    );
  }
}

/**
 * True when `entryPath` (process.argv[1]) is this module. Both sides are
 * realpath'd, because npm installs the bin as a symlink to dist/index.js.
 */
export function isEntryPoint(
  entryPath: string | undefined,
  moduleUrl: string,
): boolean {
  if (!entryPath) return false;
  try {
    return realpathSync(entryPath) === realpathSync(fileURLToPath(moduleUrl));
  } catch {
    return false;
  }
}

/* v8 ignore start -- runs only when node executes this file as the bin, never under vitest; the spawn smoke in __tests__/bin-smoke.test.ts covers it */
if (isEntryPoint(process.argv[1], import.meta.url)) {
  main().then(
    (running) => {
      // Stop cleanly on either transport. As PID 1 in its Docker image the
      // process gets no default signal disposition, so without these a
      // `docker stop` is dropped and the container is killed (#5611).
      const stop = () => {
        running.close().then(
          () => process.exit(0),
          () => process.exit(1),
        );
      };
      process.once("SIGINT", stop);
      process.once("SIGTERM", stop);
    },
    (error) => {
      console.error("Fatal error running server:", error);
      process.exit(1);
    },
  );
}
/* v8 ignore stop */
