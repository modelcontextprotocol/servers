import { promises as fs } from "fs";
import path from "path";
import os from "os";
import { setTimeout as delay } from "timers/promises";

/**
 * Converts WSL or Unix-style Windows paths to Windows format
 * @param p The path to convert
 * @returns Converted Windows path
 */
export function convertToWindowsPath(p: string): string {
  // Handle WSL paths (/mnt/c/...)
  // NEVER convert WSL paths - they are valid Linux paths that work with Node.js fs operations in WSL
  // Converting them to Windows format (C:\...) breaks fs operations inside WSL
  if (p.startsWith("/mnt/")) {
    return p; // Leave WSL paths unchanged
  }

  // Handle Unix-style Windows paths (/c/...)
  // Only convert when running on Windows
  if (p.match(/^\/[a-zA-Z]\//) && process.platform === "win32") {
    const driveLetter = p.charAt(1).toUpperCase();
    const pathPart = p.slice(2).replace(/\//g, "\\");
    return `${driveLetter}:${pathPart}`;
  }

  // Handle standard Windows paths, ensuring backslashes
  if (p.match(/^[a-zA-Z]:/)) {
    return p.replace(/\//g, "\\");
  }

  // Leave non-Windows paths unchanged
  return p;
}

/**
 * Normalizes path by standardizing format while preserving OS-specific behavior
 * @param p The path to normalize
 * @returns Normalized path
 */
export function normalizePath(p: string): string {
  // Remove any surrounding quotes and whitespace
  return normalizePathFormat(p.trim().replace(/^["']|["']$/g, ""));
}

/**
 * Normalizes a path's format exactly as normalizePath does, but without
 * stripping surrounding quotes or whitespace. Those are legal filename
 * characters, so stripping them names a different file: a path that a file
 * operation will use must be checked against the allow-list in this form.
 * @param p The path to normalize
 * @returns Normalized path
 */
export function normalizePathFormat(p: string): string {
  // Check if this is a Unix path that should not be converted
  // WSL paths (/mnt/) should ALWAYS be preserved as they work correctly in WSL with Node.js fs
  // Regular Unix paths should also be preserved
  const isUnixPath =
    p.startsWith("/") &&
    // Always preserve WSL paths (/mnt/c/, /mnt/d/, etc.)
    (p.match(/^\/mnt\/[a-z]\//i) ||
      // On non-Windows platforms, treat all absolute paths as Unix paths
      process.platform !== "win32" ||
      // On Windows, preserve Unix paths that aren't Unix-style Windows paths (/c/, /d/, etc.)
      (process.platform === "win32" && !p.match(/^\/[a-zA-Z]\//)));

  if (isUnixPath) {
    // For Unix paths, just normalize without converting to Windows format
    // Replace double slashes with single slashes and remove trailing slashes
    return p.replace(/\/+/g, "/").replace(/(?<!^)\/$/, "");
  }

  // Convert Unix-style Windows paths (/c/, /d/) to Windows format if on Windows
  // This function will now leave /mnt/ paths unchanged
  p = convertToWindowsPath(p);

  // Handle double backslashes, preserving leading UNC \\
  if (p.startsWith("\\\\")) {
    // For UNC paths, first normalize any excessive leading backslashes to exactly \\
    // Then normalize double backslashes in the rest of the path
    let uncPath = p;
    // Replace multiple leading backslashes with exactly two
    uncPath = uncPath.replace(/^\\{2,}/, "\\\\");
    // Now normalize any remaining double backslashes in the rest of the path
    const restOfPath = uncPath.substring(2).replace(/\\\\/g, "\\");
    p = "\\\\" + restOfPath;
  } else {
    // For non-UNC paths, normalize all double backslashes
    p = p.replace(/\\\\/g, "\\");
  }

  // On Windows, if we have a bare drive letter (e.g. "C:"), append a separator
  // so path.normalize doesn't return "C:." which can break path validation.
  if (process.platform === "win32" && /^[a-zA-Z]:$/.test(p)) {
    p = p + path.sep;
  }

  // Use Node's path normalization, which handles . and .. segments
  let normalized = path.normalize(p);

  // Fix UNC paths after normalization (path.normalize can remove a leading backslash)
  if (p.startsWith("\\\\") && !normalized.startsWith("\\\\")) {
    normalized = "\\" + normalized;
  }

  // Handle Windows paths: convert slashes and ensure drive letter is capitalized
  if (normalized.match(/^[a-zA-Z]:/)) {
    let result = normalized.replace(/\//g, "\\");
    // Capitalize drive letter if present
    if (/^[a-z]:/.test(result)) {
      result = result.charAt(0).toUpperCase() + result.slice(1);
    }
    return result;
  }

  // On Windows, convert forward slashes to backslashes for relative paths
  // On Linux/Unix, preserve forward slashes
  if (process.platform === "win32") {
    return normalized.replace(/\//g, "\\");
  }

  // On non-Windows platforms, keep the normalized path as-is
  return normalized;
}

/**
 * Expands home directory tildes in paths: a bare `~`, `~/…` and, on Windows
 * only, `~\…` (#5180). On POSIX a backslash is an ordinary filename
 * character, so `~\notes` there names a file and is left as it is.
 * @param filepath The path to expand
 * @returns Expanded path
 */
export function expandHome(filepath: string): string {
  if (
    filepath === "~" ||
    filepath.startsWith("~/") ||
    (process.platform === "win32" && filepath.startsWith("~\\"))
  ) {
    return path.join(os.homedir(), filepath.slice(1));
  }
  return filepath;
}

/** How long realpathWithRetry waits before its one retry. */
export const REALPATH_RETRY_DELAY_MS = 100;

/**
 * Resolves a path with fs.promises.realpath, retrying once after a short
 * delay if the first call fails.
 *
 * For the directories resolved once and kept (the command-line directories
 * at startup, and each client Root on a roots update), where a failure lasts
 * for the life of the process or the roots list. On Windows the first native
 * realpath right after `subst` maps a drive can throw before the mapping is
 * visible, and succeed a moment later (#5185). The retry goes through the
 * same fs.promises.realpath (the native implementation) that validatePath
 * resolves requests with, so both sides still agree on the spelling.
 * @param p The path to resolve
 * @param retryDelayMs How long to wait before the retry
 * @returns The resolved path; rejects with the second call's error
 */
export async function realpathWithRetry(
  p: string,
  retryDelayMs: number = REALPATH_RETRY_DELAY_MS,
): Promise<string> {
  try {
    return await fs.realpath(p);
  } catch {
    await delay(retryDelayMs);
    return await fs.realpath(p);
  }
}

/** U+FFFD, what Node decodes an invalid UTF-8 sequence to. */
const REPLACEMENT_CHARACTER = String.fromCharCode(0xfffd);

/**
 * True when `p` is exactly the name it came from. Node decodes the command
 * line, the environment (HOME, so `~`), the working directory and every name
 * realpath returns as UTF-8, and replaces each byte sequence that is not
 * valid UTF-8 with U+FFFD. A string holding U+FFFD may therefore stand for
 * different bytes on disk, and the name it spells instead can be a different
 * entry altogether. A string holding an unpaired surrogate (possible on
 * Windows, whose command line is UTF-16) cannot be encoded back for the
 * filesystem either; it does not survive the round trip through UTF-8. A
 * directory whose real name contains U+FFFD is refused as well: the server
 * cannot tell it apart from a lossily decoded one.
 */
export function isRepresentablePath(p: string): boolean {
  return (
    !p.includes(REPLACEMENT_CHARACTER) &&
    Buffer.from(p, "utf8").toString("utf8") === p
  );
}

/** Why an unrepresentable directory is refused, and what to do about it. */
const UNREPRESENTABLE_REMEDY =
  "it is not valid UTF-8 text, so the server cannot name that directory exactly. Rename the directory, and any directory above it, so that its whole path is valid UTF-8.";

/**
 * Throws, naming the argument's 1-based position on the command line, when a
 * directory argument is not representable (see isRepresentablePath).
 * Startup stops rather than skipping it, so the operator sees the problem.
 */
export function assertRepresentableDirectoryArgument(
  arg: string,
  position: number,
): void {
  if (!isRepresentablePath(arg)) {
    throw new Error(
      `Command-line argument ${position} (${JSON.stringify(arg)}) cannot be used as a directory: ${UNREPRESENTABLE_REMEDY}`,
    );
  }
}

/**
 * Throws when `p`, a path derived from the directory argument `arg` (made
 * absolute against the working directory or HOME, or resolved by realpath),
 * is not representable (see isRepresentablePath). Checking the argument
 * alone is not enough: each of those steps splices in a string Node decoded
 * the same lossy way.
 */
export function assertRepresentableDirectoryPath(p: string, arg: string): void {
  if (!isRepresentablePath(p)) {
    throw new Error(
      `Directory ${JSON.stringify(arg)} resolves to ${JSON.stringify(p)}, which cannot be used as a directory: ${UNREPRESENTABLE_REMEDY}`,
    );
  }
}

/**
 * Throws when `p`, a path a client asked for or the real path it resolved to,
 * is not representable (see isRepresentablePath). The names realpath returns
 * are decoded as lossily as the command line, so a symlink to an entry whose
 * name is not valid UTF-8 would otherwise resolve to a different entry; and a
 * requested name holding U+FFFD cannot be told apart from such a decoding.
 * The message starts "Access denied", as validatePath's other refusals do.
 */
export function assertRepresentableRequestPath(p: string): void {
  if (!isRepresentablePath(p)) {
    throw new Error(
      `Access denied - path ${JSON.stringify(p)} cannot be used: it is not valid UTF-8 text, so the server cannot name that file exactly. Rename it, and any directory above it, so that its whole path is valid UTF-8.`,
    );
  }
}
