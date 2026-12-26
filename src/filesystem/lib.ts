import { isUtf8 } from "buffer";
import fs from "fs/promises";
import type { Dirent, Stats } from "fs";
import path from "path";
import { createTwoFilesPatch, diffLines } from "diff";
import { minimatch } from "minimatch";
import {
  assertRepresentableRequestPath,
  normalizePathFormat,
  expandHome,
} from "./path-utils.js";
import { isPathWithinAllowedDirectories } from "./path-validation.js";
import {
  assertWritable,
  NO_READ_ONLY_DIRECTORIES,
  type ReadOnlyDirectories,
} from "./read-only-directories.js";
import { FileTooLargeError, fillFrom, readUpTo } from "./bounded-read.js";
import {
  appendFileInDirectory,
  createDirectoryInPlace,
  createFileInDirectory,
  moveFileAcrossDevices,
  copyFileInDirectory,
  openFileForReading,
  overwriteFileInDirectory,
  readDirectoryInPlace,
  readFileInDirectory,
  removeEntryInDirectory,
  renameIntoDirectory,
  startingDirectory,
  statInDirectory,
  type DeletionIdentity,
} from "./pinned-directory.js";

// Type definitions
interface FileInfo {
  size: number;
  created: Date;
  modified: Date;
  accessed: Date;
  isDirectory: boolean;
  isFile: boolean;
  permissions: string;
  hardLinks: number;
}

export interface SearchOptions {
  excludePatterns?: string[];
  /**
   * Called for each subdirectory below the starting path that could not be
   * read (EACCES, say). The walk skips it and goes on, so the matches it
   * returns are partial; this is how the caller finds out (#5189).
   */
  onUnreadable?: (directory: string, error: unknown) => void;
}

export interface SearchResult {
  path: string;
  isDirectory: boolean;
}

// Bounds on the filesystem calls a request can wait on, and on the recursive
// walks (#4162). A path on a lazily materialized provider (a macOS
// CloudStorage or iCloud Drive folder, a slow network mount) can make
// realpath or readdir block for minutes while the provider fetches metadata,
// and a recursive walk over a large tree had no upper bound, so one request
// could stall the server past the client's own timeout.
//
// They are constants, not options: 15 s is far beyond a local call (which
// takes milliseconds), is the bound the issue's reporter ran for months against
// Google Drive and iCloud Drive trees without a misfire, and still answers
// before the 60 s default request timeout of the MCP SDK clients. 100,000 entries is far more than a
// result a model can use, and a walk that reaches it is told to narrow the path
// or add excludePatterns.
//
// A timeout only stops waiting. Node cannot cancel an fs call already in
// flight, so the stalled call keeps one of libuv's threadpool threads (4 by
// default) until the provider answers, and four stalled calls at once delay
// every other fs call in the process until one returns. The timeout still
// answers the request that hit it with an error instead of hanging.
export const FS_CALL_TIMEOUT_MS = 15_000;
export const MAX_WALK_ENTRIES = 100_000;

/** A filesystem call that did not settle within FS_CALL_TIMEOUT_MS. */
export class FsTimeoutError extends Error {
  constructor(operation: string, target: string) {
    super(
      `Filesystem call timed out after ${FS_CALL_TIMEOUT_MS} ms: ${operation} ${target}. ` +
        "The path may be on a cloud-storage or network provider that fetches it on demand; " +
        "try a narrower path, or exclude it with excludePatterns.",
    );
    this.name = "FsTimeoutError";
  }
}

/** A recursive walk that reached MAX_WALK_ENTRIES before it finished. */
export class WalkLimitError extends Error {
  constructor(operation: string, root: string, limit: number) {
    super(
      `${operation} stopped after visiting ${limit} entries under ${root}, without finishing. ` +
        "Narrow the path, or add excludePatterns for large subtrees.",
    );
    this.name = "WalkLimitError";
  }
}

// Races an fs call against FS_CALL_TIMEOUT_MS. The losing call is not
// cancelled (see above); Promise.race keeps a handler on it, so a late
// rejection is still handled.
async function withFsTimeout<T>(
  call: Promise<T>,
  operation: string,
  target: string,
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(
      () => reject(new FsTimeoutError(operation, target)),
      FS_CALL_TIMEOUT_MS,
    );
  });
  try {
    return await Promise.race([call, timeout]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * fs.realpath, bounded by FS_CALL_TIMEOUT_MS. A timeout rejects with
 * FsTimeoutError, which path validation treats as a refusal: a path whose real
 * location could not be read in time is never admitted.
 */
export function realpathWithTimeout(target: string): Promise<string> {
  return withFsTimeout(fs.realpath(target), "realpath", target);
}

/** fs.readdir with file types, bounded by FS_CALL_TIMEOUT_MS. */
export function readdirWithTimeout(target: string): Promise<Dirent[]> {
  return withFsTimeout(
    fs.readdir(target, { withFileTypes: true }),
    "readdir",
    target,
  );
}

/**
 * The entries of the directory at `validPath`, a path validatePath returned,
 * listed from inside that directory (readDirectoryInPlace in
 * pinned-directory.ts), so a directory swapped onto the path after validation
 * is refused rather than listed.
 *
 * The anchored listing is synchronous and cannot time out, so the directory is
 * first read asynchronously by path, and that result is discarded: a stalled
 * provider (#4162) then times out here (`bounded`, as the recursive walks
 * are) or holds only this request (as a single listing always has), rather
 * than blocking the process, and a directory that read completes on is
 * materialized for the anchored read. Each directory is so read twice.
 */
export async function listValidatedDirectory(
  validPath: string,
  bounded: boolean,
): Promise<Dirent[]> {
  await (bounded
    ? readdirWithTimeout(validPath)
    : fs.readdir(validPath, { withFileTypes: true }));
  return readDirectoryInPlace(validPath);
}

/**
 * What validatePath(path.join(validDirectory, entry.name), …, "read") returns,
 * for an `entry` listed by listValidatedDirectory(validDirectory), computed
 * without a filesystem call when the entry is not a link (#5825).
 *
 * validatePath resolves a path by walking it from its allowed directory with
 * one lstat per component and a realpath at the end, which is what a link
 * needs. A directory listing already holds the rest of the answer: the listed
 * directory is a real path validatePath returned, the listing was anchored to
 * it (readDirectoryInPlace), and the entry's own type is in the listing. An
 * entry of a known type that is not a link is therefore the directory's real
 * path plus its name as stored on disk, the string the walk would end at, so
 * only the string checks validatePath makes on it run here (the path is valid
 * UTF-8 and inside the allowed directories; on Windows, no component is a
 * reserved device name or ends in a dot or a space). A link, or an entry the
 * file system did not type (every is*() false), still goes through
 * validatePath. An entry swapped for a link after the listing is no different
 * from one swapped after validatePath: a directory is then listed anchored,
 * which refuses it, and a file is only named.
 */
export async function validateListedEntry(
  validDirectory: string,
  entry: Dirent,
  allowedDirectories: readonly string[],
): Promise<string> {
  const entryPath = path.join(validDirectory, entry.name);
  const typedNonLink =
    !entry.isSymbolicLink() &&
    (entry.isFile() ||
      entry.isDirectory() ||
      entry.isFIFO() ||
      entry.isSocket() ||
      entry.isBlockDevice() ||
      entry.isCharacterDevice());
  if (!typedNonLink) {
    return validatePath(entryPath, allowedDirectories, "read");
  }
  assertRepresentableRequestPath(entryPath);
  if (
    !isPathWithinAllowedDirectories(
      normalizePathFormat(entryPath),
      allowedDirectories,
    )
  ) {
    throw new OutsideAllowedDirectoriesError(entryPath, allowedDirectories);
  }
  return entryPath;
}

// statfs `type` of a Linux SMB mount, in the kernel's linux/magic.h: SMB1, and
// SMB2 and later.
const CIFS_SUPER_MAGIC = 0xff534d42;
const SMB2_SUPER_MAGIC = 0xfe534d42;

/**
 * Whether a listing of `directory` can type a symlink as a regular file, so
 * that an entry typed as one still needs validatePath (#5910).
 *
 * A Linux SMB mount with the `mfsymlinks` option stores a link as a file of a
 * special form. readdir takes its type from the server's attributes and
 * reports a regular file; only lstat reads the file and reports a link. The
 * mount option is not in the statfs result, so this is true on every SMB
 * mount; without the option, full validation only costs time.
 *
 * Asked of the directory itself rather than once per walk, because a mount can
 * sit anywhere below the walked directory. A directory whose type cannot be
 * read is treated as one that hides links, except on a timeout, which rejects
 * as every other timed-out call does.
 */
async function listsLinksAsFiles(directory: string): Promise<boolean> {
  if (process.platform !== "linux") {
    return false;
  }
  try {
    const { type } = await withFsTimeout(
      fs.statfs(directory),
      "statfs",
      directory,
    );
    return type === CIFS_SUPER_MAGIC || type === SMB2_SUPER_MAGIC;
  } catch (error) {
    if (error instanceof FsTimeoutError) {
      throw error;
    }
    return true;
  }
}

/**
 * A counter for a recursive walk: each call records one visited entry and
 * throws WalkLimitError once the walk has visited more than MAX_WALK_ENTRIES.
 */
export function createEntryBudget(operation: string, root: string): () => void {
  let visited = 0;
  return () => {
    visited++;
    if (visited > MAX_WALK_ENTRIES) {
      throw new WalkLimitError(operation, root, MAX_WALK_ENTRIES);
    }
  };
}

// Pure Utility Functions
export function formatSize(bytes: number): string {
  const units = ["B", "KB", "MB", "GB", "TB"];
  if (bytes <= 0) return "0 B";

  const i = Math.floor(Math.log(bytes) / Math.log(1024));

  if (i < 0 || i === 0) return `${bytes} ${units[0]}`;

  const unitIndex = Math.min(i, units.length - 1);
  return `${(bytes / Math.pow(1024, unitIndex)).toFixed(2)} ${units[unitIndex]}`;
}

export function normalizeLineEndings(text: string): string {
  return text.replace(/\r\n/g, "\n");
}

export function createUnifiedDiff(
  originalContent: string,
  newContent: string,
  filepath: string = "file",
): string {
  // Ensure consistent line endings for diff
  const normalizedOriginal = normalizeLineEndings(originalContent);
  const normalizedNew = normalizeLineEndings(newContent);

  return createTwoFilesPatch(
    filepath,
    filepath,
    normalizedOriginal,
    normalizedNew,
    "original",
    "modified",
  );
}

// Helper function to resolve relative paths against allowed directories
function resolveRelativePathAgainstAllowedDirectories(
  relativePath: string,
  allowedDirectories: readonly string[],
): string {
  if (allowedDirectories.length === 0) {
    // Refused in any case, so this only gives the refusal a path to name. Not
    // process.cwd(), which can be where an earlier call left the process.
    return path.resolve(startingDirectory(), relativePath);
  }

  // Try to resolve relative path against each allowed directory
  for (const allowedDir of allowedDirectories) {
    const candidate = path.resolve(allowedDir, relativePath);
    const normalizedCandidate = normalizePathFormat(candidate);

    // Check if the resulting path lies within any allowed directory
    if (
      isPathWithinAllowedDirectories(normalizedCandidate, allowedDirectories)
    ) {
      return candidate;
    }
  }

  // If no valid resolution found, use the first allowed directory as base
  // This provides a consistent fallback behavior
  return path.resolve(allowedDirectories[0], relativePath);
}

// Security & Validation Functions

// The form two path components are compared in when the exact spelling is not
// on disk (#1970): canonically equivalent spellings (NFC/NFD, as macOS stores
// "é" or Japanese dakuten) match, and so do the Unicode space separators
// (U+00A0, the U+202F macOS puts before "PM" in a screenshot's name, ...),
// which a client typing the name back almost always sends as U+0020.
function unicodeMatchKey(component: string): string {
  return component.normalize("NFC").replace(/\p{Zs}/gu, " ");
}

// An allowed directory whose own name is spelled differently on disk (NFD)
// from the request (NFC) fails the allow-list check, which compares strings
// (#1970). Map such a request onto the allowed directory's own spelling, so
// the result is inside that directory by construction and every later check
// still runs against the real allow-list. A request that does not spell an
// allowed directory is returned unchanged and is refused as before.
function respellAllowedDirectoryPrefix(
  absolutePath: string,
  allowedDirectories: readonly string[],
): string {
  const requestedParts = absolutePath.split(path.sep).filter(Boolean);
  const candidates = allowedDirectories
    .map((directory) => path.resolve(directory))
    .sort((left, right) => right.length - left.length);
  for (const directory of candidates) {
    const directoryParts = directory.split(path.sep).filter(Boolean);
    if (
      directoryParts.length <= requestedParts.length &&
      directoryParts.every(
        (part, index) =>
          unicodeMatchKey(part) === unicodeMatchKey(requestedParts[index]),
      )
    ) {
      return path.join(
        directory,
        ...requestedParts.slice(directoryParts.length),
      );
    }
  }
  return absolutePath;
}

// The form two components are compared in when only their letter case may
// differ (#470). Folding alone proves nothing: whether two spellings name one
// entry is the file system's call, and namesOneEntry asks it.
function caseMatchKey(component: string): string {
  return unicodeMatchKey(component).toLowerCase();
}

// Whether `requested` names the same entry of `parent` as `configured`, an
// allowed directory's own component. Asked of the file system rather than
// folded, because NTFS and APFS directories can be case-sensitive, and there a
// name differing only in case is another entry, or none (#470). Both
// conditions must hold: `parent` holds exactly one entry matching the request
// case-insensitively, and the two spellings lstat to the same device and
// inode. Any error, a missing name included, answers no, so the request is
// refused as before.
async function namesOneEntry(
  parent: string,
  requested: string,
  configured: string,
): Promise<boolean> {
  try {
    const key = caseMatchKey(requested);
    const entries =
      (await withFsTimeout(fs.readdir(parent), "readdir", parent)) ?? [];
    if (entries.filter((entry) => caseMatchKey(entry) === key).length !== 1) {
      return false;
    }
    // Bounded like every request-path fs call (#4162); a timeout lands in the
    // catch below and answers no, so the request is refused.
    const requestedPath = path.join(parent, requested);
    const configuredPath = path.join(parent, configured);
    const requestedStats = await withFsTimeout(
      fs.lstat(requestedPath, { bigint: true }),
      "lstat",
      requestedPath,
    );
    const configuredStats = await withFsTimeout(
      fs.lstat(configuredPath, { bigint: true }),
      "lstat",
      configuredPath,
    );
    return (
      requestedStats.dev === configuredStats.dev &&
      requestedStats.ino === configuredStats.ino
    );
  } catch {
    return false;
  }
}

// An allowed directory whose own name the request spells in another letter
// case, matching neither the configured nor the on-disk spelling, fails the
// allow-list check, which compares strings (#470). Like the Unicode respelling
// above, map such a request onto the allowed directory's own spelling, but
// only where every component that differs in case is confirmed, segment by
// segment, by namesOneEntry. The result is inside that directory by
// construction, and every later check still runs against the real allow-list.
async function respellAllowedDirectoryCase(
  absolutePath: string,
  allowedDirectories: readonly string[],
): Promise<string> {
  const requestedRoot = path.parse(absolutePath).root;
  const requestedParts = absolutePath
    .slice(requestedRoot.length)
    .split(path.sep)
    .filter(Boolean);
  const candidates = allowedDirectories
    .map((directory) => path.resolve(directory))
    .sort((left, right) => right.length - left.length);
  for (const directory of candidates) {
    const root = path.parse(directory).root;
    const directoryParts = directory
      .slice(root.length)
      .split(path.sep)
      .filter(Boolean);
    // A root is "/" off Windows; on Windows its drive letter or UNC server
    // and share are case-insensitive by definition, so folding it is safe.
    if (
      caseMatchKey(root) !== caseMatchKey(requestedRoot) ||
      directoryParts.length > requestedParts.length ||
      !directoryParts.every(
        (part, index) =>
          caseMatchKey(part) === caseMatchKey(requestedParts[index]),
      )
    ) {
      continue;
    }
    let parent = root;
    let confirmed = true;
    for (let index = 0; index < directoryParts.length && confirmed; index++) {
      const part = directoryParts[index];
      const requestedPart = requestedParts[index];
      confirmed =
        unicodeMatchKey(part) === unicodeMatchKey(requestedPart) ||
        (await namesOneEntry(parent, requestedPart, part));
      parent = path.join(parent, part);
    }
    if (confirmed) {
      return path.join(
        directory,
        ...requestedParts.slice(directoryParts.length),
      );
    }
  }
  return absolutePath;
}

// Refusing a path whose resolution leaves the allowed directories.
//
// Every way resolution can end up outside the allowed directories is refused
// with this one error, which names only the path the client asked for (as
// resolved lexically) and the allowed directories. It never names a realpath,
// a symlink's target, or an error the file system raised past the boundary:
// whether something outside exists, is a file, or can be read is none of the
// client's business, so every outside case answers the same.
class OutsideAllowedDirectoriesError extends Error {
  constructor(requestedPath: string, allowedDirectories: readonly string[]) {
    super(
      `Access denied - path outside allowed directories: ${requestedPath} not in ${allowedDirectories.join(", ")}`,
    );
    this.name = "OutsideAllowedDirectoriesError";
  }
}

// How many symlinks one resolution follows before it reports a loop: more
// than any supported OS follows (Linux 40, macOS 32, Windows 63), so a chain
// the OS would resolve is never cut short.
const MAX_SYMLINK_HOPS = 64;

// The entry at a path, without following it; undefined when there is none.
async function lstatEntry(entryPath: string): Promise<Stats | undefined> {
  try {
    return await withFsTimeout(fs.lstat(entryPath), "lstat", entryPath);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return undefined;
    throw error;
  }
}

// The on-disk spelling of a name missing as requested, when the directory
// holds exactly one canonically equivalent one (#1970); undefined when it
// holds none. A directory that can be entered but not listed offers none.
async function respellMissingEntry(
  directory: string,
  requestedPart: string,
): Promise<string | undefined> {
  const entries =
    (await withFsTimeout(fs.readdir(directory), "readdir", directory).catch(
      (error: NodeJS.ErrnoException) => {
        if (error.code === "EACCES" || error.code === "EPERM") return [];
        throw error;
      },
    )) ?? [];
  const equivalentMatches = entries.filter(
    (entry) => unicodeMatchKey(entry) === unicodeMatchKey(requestedPart),
  );
  if (equivalentMatches.length > 1) {
    throw new Error(`Ambiguous Unicode path component: ${requestedPart}`);
  }
  return equivalentMatches[0];
}

// The real path of the allowed directory lexically holding `target`, and the
// components of `target` below it; undefined when no allowed directory holds
// it. An allowed directory can be a symlink (the advertised form of a Root or
// a command-line directory), retargeted since it was allowed, so its realpath
// is checked like every component below it (#5183).
async function anchorInAllowedDirectory(
  target: string,
  allowedDirectories: readonly string[],
  requestedPath: string,
): Promise<{ realDirectory: string; parts: string[] } | undefined> {
  const allowedDirectory = [...allowedDirectories]
    .sort((left, right) => right.length - left.length)
    .find((directory) =>
      isPathWithinAllowedDirectories(normalizePathFormat(target), [directory]),
    );
  if (!allowedDirectory) return undefined;
  const realDirectory = await realpathWithTimeout(allowedDirectory);
  if (
    !isPathWithinAllowedDirectories(
      normalizePathFormat(realDirectory),
      allowedDirectories,
    )
  ) {
    throw new OutsideAllowedDirectoriesError(requestedPath, allowedDirectories);
  }
  return {
    realDirectory,
    parts: path
      .relative(allowedDirectory, target)
      .split(path.sep)
      .filter(Boolean),
  };
}

/** The operations that refuse a path that is itself a symlink. */
type LinkRefusingOperation = "delete" | "move";

/** That refusal. It names the link as requested, never where it leads. */
function linkRefusal(
  operation: LinkRefusingOperation,
  linkPath: string,
): Error {
  return new Error(
    `Cannot ${operation}: ${linkPath} is a symbolic link. Neither the link nor its target was ${operation}d`,
  );
}

/**
 * Resolve a path lexically inside the allowed directories to its real
 * location, refusing it if that location is outside them.
 *
 * The path is walked one component at a time from the real path of its
 * allowed directory, with lstat, and each symlink met is resolved here, by
 * reading it, rather than by the OS. A target the walk can place inside the
 * allowed directories is walked in turn; one it cannot is refused at once,
 * before anything past it is looked at. So the answer, and the work done to
 * reach it, never depend on what lies outside: an existing and a missing
 * outside path are refused by the same calls. A directory is listed only to
 * respell a name missing as requested (#1970), never to cross a symlink. The
 * walk ends with one realpath of the deepest existing component, which gives
 * the on-disk spelling (letter case included) that later checks compare
 * against.
 *
 * Inside the allowed directories, a missing tail is appended to the real
 * path, so create_directory can mkdir -p it; a symlink whose target is
 * missing is named as broken (#5191); and a chain of symlinks too long to
 * follow is reported as a loop.
 *
 * With `refuseLinkTo`, naming the operation, a path whose own last component is
 * a symlink is refused instead of followed, wherever the link leads (#5723,
 * #5976); links above it are still resolved. The last realpath then only supplies the on-disk spelling of
 * that component, and only where it names the same entry of the same directory,
 * so a link put there after the walk saw a file or a directory is not followed
 * either. An allowed directory that is itself given as a symlink is the walk's
 * start, not a step of it, so a move checks it first, before the link is
 * resolved; a delete refuses every allowed directory (findDeletable).
 */
async function resolveUnicodeEquivalentPath(
  absolutePath: string,
  allowedDirectories: readonly string[],
  refuseLinkTo: LinkRefusingOperation | undefined,
): Promise<string> {
  if (
    refuseLinkTo === "move" &&
    allowedDirectories.some((dir) => path.relative(dir, absolutePath) === "") &&
    (await lstatEntry(absolutePath))?.isSymbolicLink()
  ) {
    throw linkRefusal(refuseLinkTo, absolutePath);
  }
  const anchor = await anchorInAllowedDirectory(
    absolutePath,
    allowedDirectories,
    absolutePath,
  );
  /* v8 ignore next 3 -- validatePath calls this only after the same allow-list check passed, so a containing directory always exists */
  if (!anchor) {
    return absolutePath;
  }

  // Each pending component remembers the symlink in the request that led to
  // it, if any (`via`), so a missing target is reported against that symlink,
  // and the expansion of a symlink's target it belongs to, if any (`origin`).
  type Origin = { readonly link: string };
  type Pending = { name: string; via?: string; origin?: Origin };
  let currentPath = anchor.realDirectory;
  let pending: Pending[] = anchor.parts.map((name) => ({ name }));
  let hops = 0;
  // What currentPath is known to be: a directory, the entry the walk last
  // stepped onto (a directory or not), or not known yet (a realpath's result).
  let current: "directory" | Stats | "unknown" = "directory";
  const notADirectory = (): never => {
    throw Object.assign(
      new Error(`ENOTDIR: not a directory, lstat '${absolutePath}'`),
      { code: "ENOTDIR" },
    );
  };

  const refuse = (): never => {
    throw new OutsideAllowedDirectoriesError(absolutePath, allowedDirectories);
  };
  const isInside = (candidate: string): boolean =>
    isPathWithinAllowedDirectories(
      normalizePathFormat(candidate),
      allowedDirectories,
    );
  // A target a symlink spells outside can still be an allowed directory
  // reached another way (through a symlink outside, or spelled in other
  // letter case). Only its realpath, a fixed path the request does not
  // choose, can tell, and anything but a real path inside is refused alike.
  const realInside = async (fixedTarget: string): Promise<string> => {
    let realTarget: string;
    try {
      realTarget = await realpathWithTimeout(fixedTarget);
    } catch {
      return refuse();
    }
    return isInside(realTarget) ? realTarget : refuse();
  };
  // The same for a fixed target spelled as components from `start`, where
  // each `.` or `..` must step from a directory, as the OS requires; a libc
  // realpath can be more lenient (macOS steps `..` out of a file). The
  // prefixes checked belong to the fixed target, never to the request, and
  // one outside is refused rather than named.
  // Components appended as spelled: `..` and `.` are left for the OS.
  const spell = (start: string, parts: string[]): string =>
    parts.length === 0
      ? start
      : start.replace(/[\\/]+$/, "") + path.sep + parts.join(path.sep);
  const realInsideAsTheOS = async (
    start: string,
    stretch: string[],
  ): Promise<string> => {
    for (let index = 0; index < stretch.length; index++) {
      if (stretch[index] !== "." && stretch[index] !== "..") continue;
      const prefix = spell(start, stretch.slice(0, index));
      let isDirectory: boolean;
      let realPrefix: string;
      try {
        realPrefix = await realpathWithTimeout(prefix);
        isDirectory = (
          await withFsTimeout(fs.stat(realPrefix), "stat", realPrefix)
        ).isDirectory();
      } catch {
        return refuse();
      }
      if (!isDirectory) {
        return isInside(realPrefix) ? notADirectory() : refuse();
      }
    }
    return realInside(spell(start, stretch));
  };

  // currentPath holds no symlink, so one realpath gives its on-disk spelling.
  const finish = async (tail: string[]): Promise<string> => {
    if (refuseLinkTo && tail.length === 0 && anchor.parts.length > 0) {
      const directory = await realpathWithTimeout(path.dirname(currentPath));
      const name = path.basename(currentPath);
      const asWalked = path.join(directory, name);
      if (!isInside(asWalked)) refuse();
      // Differs from asWalked for another spelling of the entry (its letter
      // case, or its normalization), or for a link that took its place.
      const real = await realpathWithTimeout(asWalked).catch(() => asWalked);
      const onDisk = path.basename(real);
      return real !== asWalked &&
        path.dirname(real) === directory &&
        caseMatchKey(onDisk) === caseMatchKey(name) &&
        (await namesOneEntry(directory, name, onDisk))
        ? real
        : asWalked;
    }
    const realPath = await realpathWithTimeout(currentPath);
    if (!isInside(realPath)) refuse();
    return path.join(realPath, ...tail);
  };

  while (pending.length > 0) {
    const [part, ...rest] = pending;
    pending = rest;

    // A component after one that is not a directory fails as the OS fails
    // it, `..` and `.` included. After a realpath the kind is asked only
    // where it matters, before `..` or `.`; a name below a file fails its own
    // lstat.
    if (current !== "directory") {
      let isDirectory = true;
      if (current !== "unknown") {
        isDirectory = current.isDirectory();
      } else if (part.name === "." || part.name === "..") {
        isDirectory = (
          await withFsTimeout(fs.stat(currentPath), "stat", currentPath)
        ).isDirectory();
      }
      if (!isDirectory) notADirectory();
      current = "directory";
    }

    // A symlink's target is walked component by component, as the OS does,
    // so `..` steps up from where the components before it actually led
    // (currentPath, which is real), never from where they are spelled.
    if (part.name === ".") continue;
    if (part.name === "..") {
      /* v8 ignore next -- a requested path is resolved lexically before the walk, so only a symlink's target holds `..` */
      if (!part.origin) refuse();
      currentPath = path.dirname(currentPath);
      if (!isInside(currentPath)) {
        // The target climbed out: the rest of this symlink's own target is
        // resolved by the OS, as the fixed string the symlink spells.
        const ownRest: string[] = [];
        while (pending.length > 0 && pending[0].origin === part.origin) {
          ownRest.push(pending[0].name);
          pending = pending.slice(1);
        }
        currentPath = await realInsideAsTheOS(currentPath, ownRest);
        current = "unknown";
      }
      continue;
    }

    // The name as requested goes to the OS first. On a case-insensitive file
    // system (macOS and Windows by default) it can name an existing entry
    // spelled with other letter case, which is then walked like any other.
    let name = part.name;
    let stats = await lstatEntry(path.join(currentPath, name));
    if (!stats) {
      const respelled = await respellMissingEntry(currentPath, name);
      if (respelled !== undefined) {
        name = respelled;
        stats = await lstatEntry(path.join(currentPath, name));
      }
    }
    if (!stats) {
      if (part.via !== undefined) {
        // Named as the symlink it is, with the ENOENT as its cause: a bare
        // ENOENT reaches validatePath's catch, which would report its parent,
        // a directory that plainly exists, as missing (#5191).
        throw new Error(
          `Broken symlink: ${part.via} points to a target that does not exist`,
          {
            cause: Object.assign(new Error(`ENOENT: ${part.via}`), {
              code: "ENOENT",
            }),
          },
        );
      }
      // Nothing below this point exists yet, so there are no symlinks left to
      // resolve.
      return finish([name, ...pending.map((next) => next.name)]);
    }

    const candidate = path.join(currentPath, name);
    if (!stats.isSymbolicLink()) {
      currentPath = candidate;
      current = stats;
      continue;
    }

    if (refuseLinkTo && part.via === undefined && pending.length === 0) {
      throw linkRefusal(refuseLinkTo, absolutePath);
    }
    hops += 1;
    if (hops > MAX_SYMLINK_HOPS) {
      throw Object.assign(
        new Error(
          `ELOOP: too many symbolic links encountered, realpath '${absolutePath}'`,
        ),
        { code: "ELOOP" },
      );
    }
    const via = part.via ?? candidate;
    const origin: Origin = { link: candidate };
    let rawTarget = await withFsTimeout(
      fs.readlink(candidate),
      "readlink",
      candidate,
    );
    if (path.sep === "\\") {
      if (/^[A-Za-z]:(?![\\/])/.test(rawTarget)) {
        // Drive-relative (`C:foo`): the OS places it by that drive's own
        // current directory, so only the OS can, as the fixed string it is.
        currentPath = await realInside(rawTarget);
        current = "unknown";
        continue;
      }
      if (/^[\\/](?![\\/])/.test(rawTarget)) {
        // Rooted on the current drive (`\foo`): the drive of the symlink's
        // own directory, as the OS resolves it.
        rawTarget =
          path.parse(currentPath).root.replace(/[\\/]+$/, "") + rawTarget;
      }
    }
    const root = path.parse(rawTarget).root;
    const separators = path.sep === "\\" ? /[\\/]+/ : /\/+/;
    const components = rawTarget
      .slice(root.length)
      .split(separators)
      .filter(Boolean);
    // A trailing separator (`f.txt/`) requires a directory there, as a
    // final `.` does.
    const trailing =
      components.length > 0 &&
      new RegExp(`(?:${separators.source})$`).test(rawTarget)
        ? ["."]
        : [];
    const expand = (names: string[]): Pending[] =>
      names.map((next) => ({ name: next, via, origin }));

    if (!path.isAbsolute(rawTarget)) {
      // Relative to the directory holding the symlink, which is currentPath.
      pending = [...expand([...components, ...trailing]), ...pending];
      continue;
    }

    // An absolute target is placed by the part of it before any `..`, which
    // names a location as spelled; the rest is walked from there.
    const firstUp = components.indexOf("..");
    const spelledPart =
      firstUp === -1 ? components : components.slice(0, firstUp);
    const targetAnchor = await anchorInAllowedDirectory(
      path.join(root, ...spelledPart),
      allowedDirectories,
      absolutePath,
    );
    if (targetAnchor) {
      currentPath = targetAnchor.realDirectory;
      current = "directory";
      pending = [
        ...expand([
          ...targetAnchor.parts,
          ...(firstUp === -1 ? [] : components.slice(firstUp)),
          ...trailing,
        ]),
        ...pending,
      ];
      continue;
    }
    currentPath = await realInsideAsTheOS(root, [...components, ...trailing]);
    current = "unknown";
  }

  return finish([]);
}

// The allow-list is passed in rather than read from module state, so each
// server instance (see server.ts) validates against its own directories and two
// instances can coexist in one process (#4854).
//
// Every caller states what it will do with the path (#5348). A "read" is
// checked against the allowed directories only. A "write" must also be handed
// the read-only directories, and is refused when the resolved path falls in
// one, so a write tool cannot skip the check: the mode is required, and the
// "write" overload does not compile without the list. A "move" (move_file's
// destination) is a write that is also refused when the path contains one. A
// "move-source" (#5976) and a "delete" (#5723) are checked as a move is, and
// are also refused when the path is itself a symlink: every other mode resolves
// one to its target, an entry the caller did not name, which would then be
// moved or deleted in place of the link.
export async function validatePath(
  requestedPath: string,
  allowedDirectories: readonly string[],
  access: "read",
): Promise<string>;
export async function validatePath(
  requestedPath: string,
  allowedDirectories: readonly string[],
  access: "write" | "move" | "move-source" | "delete",
  readOnlyDirectories: ReadOnlyDirectories,
): Promise<string>;
export async function validatePath(
  requestedPath: string,
  allowedDirectories: readonly string[],
  access: "read" | "write" | "move" | "move-source" | "delete",
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<string> {
  // A path that is not valid UTF-8 text may name a different entry from the
  // one meant, as requested or once realpath has decoded it: refuse both.
  assertRepresentableRequestPath(requestedPath);
  const resolved = await resolveAllowedPath(
    requestedPath,
    allowedDirectories,
    access === "move-source"
      ? "move"
      : access === "delete"
        ? "delete"
        : undefined,
  );
  assertRepresentableRequestPath(resolved);
  if (access !== "read") {
    await assertWritable(
      resolved,
      readOnlyDirectories,
      access === "write" ? "write" : "move",
    );
  }
  return resolved;
}

// The allow-list half of validatePath: the requested path resolved to its real
// location and checked to be inside the allowed directories.
async function resolveAllowedPath(
  requestedPath: string,
  allowedDirectories: readonly string[],
  refuseLinkTo: LinkRefusingOperation | undefined,
): Promise<string> {
  const expandedPath = expandHome(requestedPath);
  // Do not silently reinterpret a Windows drive path as a relative POSIX path.
  // This would create a literal filename such as `C:\\Users\\...` inside the
  // allowed root and report success for the wrong location.
  if (
    process.platform !== "win32" &&
    /^(?:[A-Za-z]:)(?:[\\/]|$)/.test(expandedPath)
  ) {
    throw new Error(
      `Access denied - Windows-style path received on a POSIX host: ${requestedPath}`,
    );
  }
  let absolute = path.isAbsolute(expandedPath)
    ? path.resolve(expandedPath)
    : resolveRelativePathAgainstAllowedDirectories(
        expandedPath,
        allowedDirectories,
      );
  if (
    !isPathWithinAllowedDirectories(
      normalizePathFormat(absolute),
      allowedDirectories,
    )
  ) {
    absolute = respellAllowedDirectoryPrefix(absolute, allowedDirectories);
    if (
      !isPathWithinAllowedDirectories(
        normalizePathFormat(absolute),
        allowedDirectories,
      )
    ) {
      absolute = await respellAllowedDirectoryCase(
        absolute,
        allowedDirectories,
      );
    }
  }

  const normalizedRequested = normalizePathFormat(absolute);

  // Security: Check if path is within allowed directories before any file operations
  const isAllowed = isPathWithinAllowedDirectories(
    normalizedRequested,
    allowedDirectories,
  );
  if (!isAllowed) {
    throw allowedDirectories.length === 0
      ? new Error(
          `Access denied - no allowed directories: the client exposes no valid roots (${absolute})`,
        )
      : new OutsideAllowedDirectoriesError(absolute, allowedDirectories);
  }

  // Security: the path is resolved by a walk that checks every symlink on it
  // and refuses one that leaves, so a symlink inside an allowed directory
  // cannot reach outside it (see resolveUnicodeEquivalentPath).
  try {
    return await resolveUnicodeEquivalentPath(
      absolute,
      allowedDirectories,
      refuseLinkTo,
    );
  } catch (error) {
    // The allowed directory itself is gone, so no parent of the path exists.
    if ((error as NodeJS.ErrnoException).code === "ENOENT") {
      throw new Error(
        `Parent directory does not exist: ${path.dirname(absolute)}`,
        { cause: error },
      );
    }
    throw error;
  }
}

// File Operations
//
// Every read below, of content or of metadata, goes through
// pinned-directory.ts, as every write does: the path was validated before it
// runs, and a directory on it swapped for a symlink since then must not
// redirect the read outside the allowed directories (TOCTOU).
export async function getFileStats(filePath: string): Promise<FileInfo> {
  const stats = statInDirectory(filePath);
  return {
    size: stats.size,
    created: stats.birthtime,
    modified: stats.mtime,
    accessed: stats.atime,
    isDirectory: stats.isDirectory(),
    isFile: stats.isFile(),
    permissions: stats.mode.toString(8).slice(-3),
    // The link count: more than 1 means a file has other names, possibly
    // outside the allowed directories, that a write here also changes.
    hardLinks: stats.nlink,
  };
}

/**
 * The metadata of an `entry` listed by listValidatedDirectory(validDirectory),
 * following it when it is a link; undefined when the entry cannot be resolved
 * or stat'd (a dangling link, one whose target is outside the allowed
 * directories, an unreadable entry, one removed since the listing). The
 * reasons are deliberately not told apart: which one it was would describe a
 * link's target outside the allowed directories (#5743).
 */
export async function statListedEntry(
  validDirectory: string,
  entry: Dirent,
  allowedDirectories: readonly string[],
): Promise<FileInfo | undefined> {
  try {
    return await getFileStats(
      await validateListedEntry(validDirectory, entry, allowedDirectories),
    );
  } catch {
    return undefined;
  }
}

/**
 * The largest file read_media_file returns (#6034). Base64 makes the bytes a
 * third longer and the result carries them twice (the content block and
 * structuredContent), so 3.5 MiB is a 9.4 MiB message: within the 10 MiB at
 * which the SDK's stdio transport closes the connection by default.
 */
export const MAX_MEDIA_READ_BYTES = 3.5 * 1024 * 1024;

/**
 * The largest file edit_file edits, and the most lines the file and the edits'
 * new text may hold together (#6034). Its result is a diff, not the file, so
 * what a client can receive does not bound it; the server's memory does. An
 * edit holds several copies of the text, and the diff an entry for every line,
 * which is most of the cost when lines are short: 4 MiB of blank lines took
 * nearly 1 GB, and 32 MiB of ordinary text 0.75 GB.
 */
export const MAX_EDIT_BYTES = 16 * 1024 * 1024;
export const MAX_EDIT_LINES = 500_000;

/** `bytes` as an error or a description states it: exactly, then readably. */
export function describeBytes(bytes: number): string {
  return `${bytes} bytes (${formatSize(bytes)})`;
}

/** The size of a refused file, as far as it is known. */
export function describeRefusedSize(error: FileTooLargeError): string {
  return error.size === undefined
    ? `more than ${error.limit} bytes`
    : describeBytes(error.size);
}

/** The bytes of the file at `filePath` as base64, for read_media_file. */
export async function readMediaFileContent(filePath: string): Promise<string> {
  try {
    const bytes = await readFileInDirectory(filePath, MAX_MEDIA_READ_BYTES);
    return bytes.toString("base64");
  } catch (error) {
    if (!(error instanceof FileTooLargeError)) throw error;
    throw new Error(
      `File too large to read: it is ${describeRefusedSize(error)}, and the ` +
        `limit is ${describeBytes(MAX_MEDIA_READ_BYTES)}. If it is a text file, ` +
        "use read_text_file, with head or tail to read part of it",
      { cause: error },
    );
  }
}

/**
 * The most file bytes one call returns as whole-file text, from one file or
 * from all the files of a read_multiple_files call together (#5968).
 *
 * A 210 MB log became a 424 MB message and cost the server 1.8 GB of memory.
 * The limit is what a client can receive: the SDK's stdio transport closes the
 * connection on a message over 10 MiB by default, a result carries its text
 * twice (the text block and structuredContent), and JSON escapes every quote,
 * backslash and line break on top. 4 MiB leaves ordinary text room for that;
 * text that is mostly such characters can still exceed it. It is a constant,
 * not an option: head and tail read part of a larger file.
 */
export const MAX_TEXT_READ_BYTES = 4 * 1024 * 1024;

// How much of a file is searched for a NUL byte, which text does not contain:
// the test, and the length, git uses to tell binary files from text.
const BINARY_CHECK_BYTES = 8000;

/**
 * The whole file at `filePath` as UTF-8 text, and how many bytes it holds.
 * Refuses a file over MAX_TEXT_READ_BYTES, or over `available`, what is left of
 * that for a call that has already read other files; nothing is truncated, so
 * a partial file is never taken for a whole one. Refuses a binary file too.
 *
 * The size comes from the descriptor that is read, so it is the opened file's,
 * and the read is bounded whatever that size was (readUpTo).
 */
export async function readTextFileContent(
  filePath: string,
  available: number = MAX_TEXT_READ_BYTES,
): Promise<{ text: string; bytes: number }> {
  const file = await openFileForReading(filePath);
  try {
    const content = await readUpTo(file, available);
    if (content.subarray(0, BINARY_CHECK_BYTES).includes(0)) {
      throw new Error(
        "Not a text file: it has a NUL byte near its start. " +
          "Use read_media_file, which returns the exact bytes of any file as base64",
      );
    }
    return { text: content.toString("utf-8"), bytes: content.length };
  } catch (error) {
    if (error instanceof FileTooLargeError) {
      throw textReadRefusal(error.size, available);
    }
    throw error;
  } finally {
    await file.close();
  }
}

/**
 * The refusal of a file of `size` bytes, or of one that turned out to hold more
 * than `available` bytes when its size (undefined here) did not say so.
 */
function textReadRefusal(size: number | undefined, available: number): Error {
  const actual =
    size === undefined ? `more than ${available} bytes` : describeBytes(size);
  const limit = describeBytes(MAX_TEXT_READ_BYTES);
  if (available < MAX_TEXT_READ_BYTES && (size ?? 0) <= MAX_TEXT_READ_BYTES) {
    return new Error(
      `Not read: the file is ${actual}, and the files before it leave ${available} bytes ` +
        `of the ${limit} one call returns. Read it in another call`,
    );
  }
  return new Error(
    `File too large to read whole: it is ${actual}, and the limit is ${limit}. ` +
      "Use read_text_file with the head or tail parameter to read its first or last lines",
  );
}

/** The refusal of head or tail lines holding over MAX_TEXT_READ_BYTES. */
function linesRefusal(which: "first" | "last", numLines: number): Error {
  return new Error(
    `Too much to return: the ${which} ${numLines} line(s) hold more than ` +
      `${describeBytes(MAX_TEXT_READ_BYTES)}, the limit. Ask for fewer lines; ` +
      "a single line longer than the limit cannot be read",
  );
}

export async function writeFileContent(
  filePath: string,
  content: string,
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<void> {
  try {
    // Security: exclusive creation fails if a file or symlink exists, so a
    // pre-existing symlink is never written through; the directory is pinned
    // (see pinned-directory.ts), so a swapped one is never written through.
    await createFileInDirectory(
      filePath,
      content,
      false,
      readOnlyDirectories.identities,
    );
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "EEXIST") {
      await overwriteInPlace(filePath, content, readOnlyDirectories);
    } else {
      throw error;
    }
  }
}

/**
 * Replace an existing file's content in place, through a single handle.
 *
 * Writing through the existing file, rather than renaming a temp file over it,
 * keeps its identity: the inode, creation time (birthtime), hard links,
 * permission bits and anything watching it by inode all survive (#4512). It
 * also never renames over the target, which on Windows fails with EPERM when
 * another process holds the file open without FILE_SHARE_DELETE (#3199).
 *
 * Security: the path was validated before this runs, so something swapped in
 * since then must not be written through (TOCTOU):
 * - lstat refuses anything at the path that is not a regular file, a symlink
 *   included;
 * - the open happens inside the pinned directory (pinned-directory.ts), so a
 *   directory on the path swapped for a symlink cannot redirect it;
 * - O_NOFOLLOW makes the open itself fail with ELOOP on a symlink (POSIX
 *   only), and the opened handle must be the very file lstat saw (same device
 *   and inode, compared as BigInts so a 64-bit file id cannot round; where
 *   Windows reports no device for the path, same inode, size and mtime: see
 *   isSameEntry in pinned-directory.ts, #5154), which catches a swap between
 *   the lstat and the open. Once the handle is verified, every write goes
 *   through it.
 *
 * The trade-off is atomicity: a crash mid-write leaves a file holding parts of
 * the old and the new content, where the rename left one or the other. A write
 * that fails without a crash, on a full disk say, is undone, and its error says
 * whether the file still holds its original content (#5905; replaceContent in
 * pinned-directory.ts).
 */
async function overwriteInPlace(
  filePath: string,
  content: string,
  readOnlyDirectories: ReadOnlyDirectories,
  unchangedFrom?: Buffer,
): Promise<void> {
  const expected = await fs.lstat(filePath, { bigint: true });
  if (!expected.isFile()) {
    throw new Error(`Refusing to write: not a regular file: ${filePath}`);
  }
  await overwriteFileInDirectory(
    filePath,
    content,
    expected,
    readOnlyDirectories.identities,
    unchangedFrom,
  );
}

/**
 * Append `content` to the file at `filePath`, exactly as given: no newline is
 * added before or after it (#1208). A file that does not exist yet is created
 * with `content`, the way write_file creates one.
 *
 * Security: the same path as writeFileContent. Exclusive creation never
 * follows a symlink; an existing entry must be a regular file, and is appended
 * to through a handle checked to be that very file (see appendFileInDirectory
 * in pinned-directory.ts), so nothing swapped in after validation is written
 * through.
 */
export async function appendFileContent(
  filePath: string,
  content: string,
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<void> {
  try {
    // O_APPEND here too: another append can reach the file between its
    // creation and this write, and must not be overwritten.
    await createFileInDirectory(
      filePath,
      content,
      true,
      readOnlyDirectories.identities,
    );
    return;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "EEXIST") {
      throw error;
    }
  }
  const expected = await fs.lstat(filePath, { bigint: true });
  if (!expected.isFile()) {
    throw new Error(`Refusing to append: not a regular file: ${filePath}`);
  }
  await appendFileInDirectory(
    filePath,
    content,
    expected,
    readOnlyDirectories.identities,
  );
}

/** Create a directory and any missing parents (see pinned-directory.ts). */
export async function createDirectory(
  directoryPath: string,
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<void> {
  createDirectoryInPlace(directoryPath, readOnlyDirectories.identities);
}

export async function moveFile(
  sourcePath: string,
  destinationPath: string,
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<void> {
  // The move_file tool contract (and README) state the operation fails if the
  // destination already exists. fs.rename would silently overwrite it, which is
  // a data-loss bug, so reject up front when anything - file, directory, or
  // symlink - occupies the target. lstat is used so an existing symlink at the
  // destination is detected rather than followed.
  try {
    await fs.lstat(destinationPath);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") {
      // The destination's directory is pinned (see pinned-directory.ts).
      try {
        renameIntoDirectory(
          sourcePath,
          destinationPath,
          readOnlyDirectories.identities,
          readOnlyDirectories.ancestors,
        );
      } catch (renameError) {
        // rename cannot cross a device boundary: copy, then remove (#5188).
        if ((renameError as NodeJS.ErrnoException).code !== "EXDEV") {
          throw renameError;
        }
        await moveFileAcrossDevices(
          sourcePath,
          destinationPath,
          readOnlyDirectories.identities,
        );
      }
      return;
    }
    throw error;
  }
  throw new Error(`Destination already exists: ${destinationPath}`);
}

/**
 * Copy the regular file at `sourcePath` to `destinationPath` (#519). Like
 * move_file, it never overwrites: anything at the destination (a file, a
 * directory or a symlink, which lstat sees rather than follows) fails it, and
 * the exclusive create in copyFileInDirectory refuses one that appears in
 * between. Directories are not copied.
 */
export async function copyFile(
  sourcePath: string,
  destinationPath: string,
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<void> {
  try {
    await fs.lstat(destinationPath);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") {
      await copyFileInDirectory(
        sourcePath,
        destinationPath,
        readOnlyDirectories.identities,
      );
      return;
    }
    throw error;
  }
  throw new Error(`Destination already exists: ${destinationPath}`);
}

/** An entry findDeletable has checked, as deleteEntry must still find it. */
export interface DeletableEntry {
  /** Where the entry really is, as validatePath resolved it. */
  readonly path: string;
  readonly kind: "file" | "directory";
  readonly identity: DeletionIdentity;
}

/**
 * Whether the directory at `directoryPath` is one of the allowed directories,
 * by spelling or by identity, so another spelling of one (a different case, a
 * symlink to it) counts too.
 */
async function isAllowedDirectory(
  directoryPath: string,
  identity: DeletionIdentity,
  allowedDirectories: readonly string[],
): Promise<boolean> {
  for (const allowed of allowedDirectories) {
    if (normalizePathFormat(allowed) === normalizePathFormat(directoryPath)) {
      return true;
    }
    try {
      const stats = await withFsTimeout(
        fs.stat(allowed, { bigint: true }),
        "stat",
        allowed,
      );
      if (
        stats.ino !== 0n &&
        stats.dev === identity.dev &&
        stats.ino === identity.ino
      ) {
        return true;
      }
    } catch (error) {
      // One that is gone is not this directory. Any other failure leaves the
      // question open, so the delete is refused.
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }
  }
  return false;
}

/**
 * Check everything about a delete that can be checked before the user is asked
 * (#5723): `requestedPath` is inside the allowed directories and writable, is
 * not itself a symlink, and is a regular file or, for `kind` "directory", an
 * empty directory that is not an allowed one. Nothing is changed. The entry
 * returned is what deleteEntry is to delete, or to refuse if it changed.
 */
export async function findDeletable(
  requestedPath: string,
  kind: DeletableEntry["kind"],
  allowedDirectories: readonly string[],
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<DeletableEntry> {
  const entryPath = await validatePath(
    requestedPath,
    allowedDirectories,
    "delete",
    readOnlyDirectories,
  );
  const stats = await withFsTimeout(
    fs.lstat(entryPath, { bigint: true }),
    "lstat",
    entryPath,
  );
  const { dev, ino, birthtimeNs } = stats;
  const entry = { path: entryPath, kind, identity: { dev, ino, birthtimeNs } };
  if (kind === "file") {
    if (stats.isDirectory()) {
      throw new Error(
        `Cannot delete: ${entryPath} is a directory. delete_file deletes one file; delete_directory deletes an empty directory`,
      );
    }
    if (!stats.isFile()) {
      throw new Error(`Cannot delete: not a regular file: ${entryPath}`);
    }
    return entry;
  }
  if (!stats.isDirectory()) {
    throw new Error(`Cannot delete: not a directory: ${entryPath}`);
  }
  if (await isAllowedDirectory(entryPath, entry.identity, allowedDirectories)) {
    throw new Error(
      `Cannot delete: ${entryPath} is an allowed directory of this server`,
    );
  }
  const entries = await listValidatedDirectory(entryPath, false);
  if (entries.length > 0) throw notEmptyError(entryPath);
  return entry;
}

function notEmptyError(directoryPath: string): Error {
  return new Error(
    `Cannot delete: directory is not empty: ${directoryPath}. delete_directory deletes only an empty directory; list_directory shows what it holds`,
  );
}

/** Delete the entry findDeletable returned (see pinned-directory.ts). */
export async function deleteEntry(
  entry: DeletableEntry,
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<void> {
  try {
    removeEntryInDirectory(
      entry.path,
      entry.kind,
      entry.identity,
      readOnlyDirectories.identities,
    );
  } catch (error) {
    // Filled since it was checked. POSIX allows either code.
    const code = (error as NodeJS.ErrnoException).code;
    if (code === "ENOTEMPTY" || code === "EEXIST") {
      throw notEmptyError(entry.path);
    }
    throw error;
  }
}

// File Editing Functions
interface FileEdit {
  oldText: string;
  newText: string;
}

/**
 * The line ending a file predominantly uses: CRLF when more of its line breaks
 * are CRLF than bare LF, otherwise LF. The line breaks an edit adds take it
 * (see LineBreaks).
 */
export function detectLineEnding(text: string): "\r\n" | "\n" {
  const crlf = text.match(/\r\n/g)?.length ?? 0;
  const lf = (text.match(/\n/g)?.length ?? 0) - crlf;
  return crlf > lf ? "\r\n" : "\n";
}

/**
 * The line breaks of a file, one per break of its LF-normalized text, in
 * order (#5829): the break as it is on disk ("\r\n" or "\n"), or undefined
 * for a break an edit put there, which takes the file's predominant ending
 * when the file is written.
 */
type LineBreaks = Array<"\r\n" | "\n" | undefined>;

function lineBreaksOf(rawText: string): LineBreaks {
  return (rawText.match(/\r\n|\n/g) ?? []) as LineBreaks;
}

/**
 * The line breaks of `edited`, carried over from `breaks`, the breaks of
 * `original` (both LF-normalized), through the same line diff that
 * createUnifiedDiff shows (#5909). So every change to a line ending is a
 * change the returned diff shows, whichever way the edits matched:
 *
 * - a line the diff keeps keeps its own ending, even when oldText and newText
 *   both repeat it as context;
 * - where the diff replaces lines one for one, each keeps the ending of the
 *   line it replaces (an edit within lines changes no ending);
 * - where it replaces some number of lines with a different number, every
 *   line it adds is new, and takes the predominant ending.
 *
 * No spread: an edit can add more lines than a call takes arguments.
 */
function carryLineBreaks(
  original: string,
  edited: string,
  breaks: LineBreaks,
): LineBreaks {
  const carried: LineBreaks = [];
  let from = 0;
  let removed = 0;
  let added = 0;
  // A run of removed and added lines between two kept ones.
  const endRun = () => {
    for (let k = 0; k < added; k++) {
      carried.push(removed === added ? breaks[from + k] : undefined);
    }
    from += removed;
    removed = 0;
    added = 0;
  };
  for (const change of diffLines(original, edited)) {
    if (change.removed) {
      removed += change.count;
    } else if (change.added) {
      added += change.count;
    } else {
      endRun();
      for (let k = 0; k < change.count; k++) carried.push(breaks[from++]);
    }
  }
  endRun();
  // The last line of `edited` has a break only when it ends with one.
  carried.length = countBreaks(edited);
  return carried;
}

function countBreaks(text: string): number {
  return text.split("\n").length - 1;
}

/** `text` (LF-normalized) with each break written as `breaks` records it. */
function withLineBreaks(
  text: string,
  breaks: LineBreaks,
  eol: "\r\n" | "\n",
): string {
  let index = 0;
  return text.replace(/\n/g, () => breaks[index++] ?? eol);
}

function leadingWhitespace(line: string): string {
  return line.slice(0, line.length - line.trimStart().length);
}

/**
 * The indentation unit of some lines: a tab when any indented line starts
 * with one, otherwise the narrowest run of leading spaces, or "" when no line
 * is indented.
 */
function indentUnit(lines: string[]): string {
  let narrowest = Infinity;
  for (const line of lines) {
    const indent = leadingWhitespace(line);
    if (indent === "" || line.trim() === "") continue;
    if (indent.includes("\t")) return "\t";
    narrowest = Math.min(narrowest, indent.length);
  }
  return narrowest === Infinity ? "" : " ".repeat(narrowest);
}

/**
 * How many leading spaces the lines of an edit use for one indent level: the
 * narrowest indent made of spaces alone or, when there is none, the narrowest
 * run of spaces beside a tab. 1 when no line is indented with spaces.
 */
function spaceWidth(lines: string[]): number {
  const withoutTabs = lines.filter(
    (line) => !leadingWhitespace(line).includes("\t"),
  );
  return (
    indentUnit(withoutTabs).length ||
    indentUnit(lines.map((line) => line.replaceAll("\t", ""))).length ||
    1
  );
}

/**
 * Reindents one replacement line for the whitespace-tolerant matcher: it gets
 * the indentation of `fileLine` (the file line it replaces), plus or minus the
 * difference between its own indentation and `oldLine`'s (the oldText line
 * that matched `fileLine`). A dedent never goes below no indentation. A blank
 * line is kept as given.
 *
 * Each line's own leading whitespace is measured, so an edit may mix tabs and
 * spaces (#5975): a space is one column and a tab is one indent level.
 *
 * - In a file indented with spaces, a level is `fileUnit` wide, and the
 *   difference is applied in columns: a tab becomes one `fileUnit`, and a
 *   space stays one space.
 * - In a file indented with tabs, a level is `editWidth` wide, and the
 *   difference is applied in whole levels, one tab each, ahead of any spaces
 *   that align the file line's text after its tabs. Where one of the two
 *   indents extends the other and starts with a tab, what it adds is applied
 *   as written instead, so alignment spaces survive there too.
 * - In a file with no indentation, the line keeps its own characters, less
 *   `oldLine`'s width from the front. A tab that width ends inside leaves the
 *   rest of its columns as spaces, after any tabs that remain.
 */
function reindentLine(
  line: string,
  fileLine: string,
  oldLine: string,
  editWidth: number,
  fileUnit: string,
): string {
  const body = line.trimStart();
  if (body === "") return line;
  const fileIndent = leadingWhitespace(fileLine);
  const newIndent = leadingWhitespace(line);
  const oldIndent = leadingWhitespace(oldLine);
  const tabFile = fileUnit === "\t";
  const levelWidth = tabFile ? editWidth : fileUnit.length || editWidth;
  // Counted, not expanded: the product can be far longer than the edit.
  const columns = (indent: string): number =>
    indent.length + countTabs(indent) * (levelWidth - 1);
  const delta = columns(newIndent) - columns(oldIndent);

  if (!tabFile) {
    if (delta < 0) {
      return fileIndent.slice(0, Math.max(0, fileIndent.length + delta)) + body;
    }
    if (fileUnit !== "" && newIndent.includes("\t")) {
      return fileIndent + " ".repeat(delta) + body;
    }
    let start = 0;
    let left = columns(oldIndent);
    for (; left > 0; start++) {
      left -= newIndent[start] === "\t" ? levelWidth : 1;
    }
    return fileIndent + newIndent.slice(start) + " ".repeat(-left) + body;
  }

  // Where the file line's tabs end; a line with none is extended at its end.
  const tabsEnd = fileIndent.lastIndexOf("\t") + 1 || fileIndent.length;
  const indentBy = (added: string): string =>
    fileIndent.slice(0, tabsEnd) + added + fileIndent.slice(tabsEnd) + body;
  if (newIndent.startsWith("\t") && newIndent.startsWith(oldIndent)) {
    return indentBy(newIndent.slice(oldIndent.length));
  }
  if (oldIndent.startsWith("\t") && oldIndent.startsWith(newIndent)) {
    const removed = oldIndent.slice(newIndent.length);
    if (fileIndent.endsWith(removed)) {
      return fileIndent.slice(0, fileIndent.length - removed.length) + body;
    }
  }
  const levels = Math.trunc(delta / levelWidth);
  if (levels >= 0) return indentBy("\t".repeat(levels));
  const tabs = countTabs(fileIndent);
  if (tabs === 0) {
    return fileIndent.slice(0, Math.max(0, fileIndent.length + levels)) + body;
  }
  let seen = 0;
  return (
    fileIndent.replaceAll("\t", () => (seen++ < tabs + levels ? "\t" : "")) +
    body
  );
}

function countTabs(text: string): number {
  return text.split("\t").length - 1;
}

// What the no-match error shows (#2034). A model that sent oldText which
// differs from the file in a way the matcher does not tolerate (whitespace
// inside a line, a typo, stale content) needs the file's real text to retry
// with, so the error quotes the closest run of lines with their line
// numbers. Finding it compares oldText against the lines at every position
// of the file, so it is skipped past a fixed budget of bigram lookups rather
// than stalling the error on a huge file or a huge oldText.
const MISMATCH_WORK_LIMIT = 10_000_000;
const MISMATCH_CONTEXT_LINES = 2;
const MISMATCH_MAX_REGION_LINES = 30;
// A quoted file line is cut at this many characters, so a long line (minified
// code, one-line JSON) cannot blow the error up to the size of the file.
const MISMATCH_MAX_LINE_CHARS = 500;

interface LineGrams {
  grams: Map<string, number>;
  size: number;
}

/** A line's character bigrams with all whitespace removed, for similarity. */
function lineGrams(line: string): LineGrams {
  const text = line.replace(/\s+/g, "");
  const grams = new Map<string, number>();
  if (text.length === 1) grams.set(text, 1);
  for (let i = 0; i < text.length - 1; i++) {
    const gram = text.slice(i, i + 2);
    grams.set(gram, (grams.get(gram) ?? 0) + 1);
  }
  let size = 0;
  for (const count of grams.values()) size += count;
  return { grams, size };
}

/** Dice similarity of two lines' bigrams: 1 for two blank lines, 0 for nothing shared. */
function lineSimilarity(a: LineGrams, b: LineGrams): number {
  if (a.size + b.size === 0) return 1;
  let shared = 0;
  for (const [gram, count] of a.grams) {
    shared += Math.min(count, b.grams.get(gram) ?? 0);
  }
  return (2 * shared) / (a.size + b.size);
}

/**
 * The error message for an edit that matched nowhere in `content` (the file
 * as the earlier edits in the same call left it). It names the edit, says
 * what the matcher tolerates, and quotes the run of file lines most similar
 * to oldText, numbered, with the first line that differs shown quoted so
 * whitespace is visible. It only reports: it never changes what matches.
 */
export function describeEditMismatch(
  content: string,
  oldText: string,
  editIndex: number,
  editCount: number,
): string {
  const oldLines = normalizeLineEndings(oldText).split("\n");
  // The lines as the matcher sees them, so a terminal newline in oldText
  // lines up with the file's. The empty element after a terminal newline is
  // not a line of the file, so it is left out of what is counted and shown.
  const fileLines = content.split("\n");
  const lineCount = content.endsWith("\n")
    ? fileLines.length - 1
    : content === ""
      ? 0
      : fileLines.length;

  const parts = [
    `Could not find exact match for edit ${editIndex + 1} of ${editCount}. ` +
      "oldText must match the file's text exactly; only line endings, and " +
      "leading and trailing whitespace on whole lines, may differ. " +
      "No edits were applied.",
    `oldText:\n${oldText}`,
  ];

  if (lineCount === 0) {
    parts.push("The file is empty.");
    return parts.join("\n\n");
  }

  const oldGrams = oldLines.map(lineGrams);
  let oldWork = 0;
  for (const line of oldGrams) oldWork += line.grams.size + 1;
  if (fileLines.length * oldWork > MISMATCH_WORK_LIMIT) {
    parts.push(
      `The file has ${lineCount} lines, too many to search for the closest ` +
        "text to this oldText. Read the file and copy oldText from it exactly.",
    );
    return parts.join("\n\n");
  }

  // Every starting line is scored, including those near the end where fewer
  // lines than oldText has remain, so a near match at the end of the file is
  // still found. The earliest start wins a tie. A start is always a real
  // line, never the empty element after a terminal newline.
  const fileGrams = fileLines.map(lineGrams);
  let best = 0;
  let bestScore = 0;
  for (let i = 0; i < lineCount; i++) {
    const width = Math.min(oldLines.length, fileLines.length - i);
    let score = 0;
    for (let j = 0; j < width; j++) {
      score += lineSimilarity(oldGrams[j], fileGrams[i + j]);
    }
    if (score > bestScore) {
      best = i;
      bestScore = score;
    }
  }

  if (bestScore === 0) {
    parts.push(
      "No line of the file resembles oldText. Read the file and copy " +
        "oldText from it exactly.",
    );
    return parts.join("\n\n");
  }

  const start = Math.min(
    Math.max(0, best - MISMATCH_CONTEXT_LINES),
    lineCount - 1,
  );
  const end = Math.min(
    lineCount,
    best + oldLines.length + MISMATCH_CONTEXT_LINES,
    start + MISMATCH_MAX_REGION_LINES,
  );
  let clipped = false;
  const clip = (line: string): string => {
    if (line.length <= MISMATCH_MAX_LINE_CHARS) return line;
    clipped = true;
    return (
      line.slice(0, MISMATCH_MAX_LINE_CHARS) +
      ` [... cut: the line has ${line.length} characters]`
    );
  };
  const numbered = fileLines
    .slice(start, end)
    .map((line, k) => `${start + k + 1}: ${clip(line)}`);
  const after = editIndex > 0 ? ", after the earlier edits in this call" : "";
  parts.push(
    `Closest text in the file (lines ${start + 1}-${end} of ` +
      `${lineCount}${after}):\n${numbered.join("\n")}`,
  );

  // Some line differs beyond leading and trailing whitespace, or oldText runs
  // past the file's end: otherwise the line-by-line matcher would have
  // matched here. Math.max only keeps the index a valid one.
  const differs = Math.max(
    0,
    oldLines.findIndex(
      (line, j) =>
        best + j >= lineCount || line.trim() !== fileLines[best + j].trim(),
    ),
  );
  parts.push(
    best + differs >= lineCount
      ? `oldText line ${differs + 1} (${JSON.stringify(clip(oldLines[differs]))}) ` +
          `runs past the end of the file, which ends at line ${lineCount}.`
      : `First difference, oldText line ${differs + 1} against file line ` +
          `${best + differs + 1}:\n` +
          `  oldText: ${JSON.stringify(clip(oldLines[differs]))}\n` +
          `  file:    ${JSON.stringify(clip(fileLines[best + differs]))}`,
  );
  parts.push(
    clipped
      ? "Some lines above were cut. Read the file to copy oldText from it " +
          "exactly."
      : "Retry with oldText copied exactly from the file, without the " +
          "line-number prefixes.",
  );
  return parts.join("\n\n");
}

// The edit_file call in progress on each path, which the next call on that
// path waits for (#5856). Without it two concurrent calls both read the
// original file, and the write that landed last discarded the other's edit
// while both reported success.
const editsInProgress = new Map<string, Promise<unknown>>();

/**
 * The text of a file about to be edited, refusing bytes that are not valid
 * UTF-8 (#5837). The whole file is written back from this text, and decoding
 * turns every invalid byte into U+FFFD, so an edit to one line would destroy
 * the others, with nothing in the diff to show it. The bytes are checked
 * rather than the text, so a file that really contains U+FFFD still edits.
 * A byte order mark stays in the text, so it is written back with the rest.
 */
function decodeForEdit(bytes: Buffer, filePath: string): string {
  if (!isUtf8(bytes)) {
    throw new Error(
      `Cannot edit ${filePath}: the file is not valid UTF-8 text. ` +
        "No changes were made. Do not rewrite the file from what " +
        "read_text_file returns: the bytes that are not valid UTF-8 are " +
        "already replaced with U+FFFD there. Convert the file to UTF-8 first, " +
        "or edit it with a program that supports its encoding.",
    );
  }
  return bytes.toString("utf-8");
}

/**
 * Apply `edits` to the file at `filePath` and return the diff. Calls on one
 * path in this process run one after the other, each on the file as the one
 * before left it; a write by another process between this call's read and
 * its write makes it fail rather than overwrite that write (see
 * overwriteFileInDirectory).
 */
export async function applyFileEdits(
  filePath: string,
  edits: FileEdit[],
  dryRun: boolean = false,
  readOnlyDirectories: ReadOnlyDirectories = NO_READ_ONLY_DIRECTORIES,
): Promise<string> {
  const previous = editsInProgress.get(filePath) ?? Promise.resolve();
  const run = () =>
    applyFileEditsInTurn(filePath, edits, dryRun, readOnlyDirectories);
  // Whether the previous call succeeded or failed, this one runs next.
  const result = previous.then(run, run);
  const settled = result.catch(() => undefined);
  editsInProgress.set(filePath, settled);
  try {
    return await result;
  } finally {
    if (editsInProgress.get(filePath) === settled) {
      editsInProgress.delete(filePath);
    }
  }
}

async function readForEdit(filePath: string): Promise<Buffer> {
  try {
    return await readFileInDirectory(filePath, MAX_EDIT_BYTES);
  } catch (error) {
    if (!(error instanceof FileTooLargeError)) throw error;
    throw new Error(
      `File too large to edit: it is ${describeRefusedSize(error)}, and the ` +
        `limit is ${describeBytes(MAX_EDIT_BYTES)}. No edits were applied`,
      { cause: error },
    );
  }
}

async function applyFileEditsInTurn(
  filePath: string,
  edits: FileEdit[],
  dryRun: boolean,
  readOnlyDirectories: ReadOnlyDirectories,
): Promise<string> {
  // Read file content and normalize line endings, remembering each line
  // break so the edited file is written back with the endings it was read
  // with (#4991): each line the returned diff keeps keeps its own, even in a
  // file with mixed endings (#5829, #5909), and new ones take the predominant
  // ending (see carryLineBreaks).
  const rawBytes = await readForEdit(filePath);
  // Counted before anything is allocated for each line.
  const lineCount = edits.reduce(
    (sum, edit) => sum + countLineFeeds(Buffer.from(edit.newText)),
    countLineFeeds(rawBytes),
  );
  if (lineCount > MAX_EDIT_LINES) {
    throw new Error(
      `Too many lines to edit: the file and the edits' newText hold ${lineCount} ` +
        `lines, and the limit is ${MAX_EDIT_LINES}. No edits were applied`,
    );
  }
  const rawContent = decodeForEdit(rawBytes, filePath);
  const eol = detectLineEnding(rawContent);
  const breaks = lineBreaksOf(rawContent);
  const content = normalizeLineEndings(rawContent);

  // Apply edits sequentially
  let modifiedContent = content;
  for (const [index, edit] of edits.entries()) {
    const normalizedOld = normalizeLineEndings(edit.oldText);
    const normalizedNew = normalizeLineEndings(edit.newText);

    // The exact match below finds "" at offset 0 of any content, which would
    // put newText in front of text the caller never named (#5977). In empty
    // content it is unambiguous: it matches all of it.
    if (normalizedOld === "" && modifiedContent !== "") {
      throw new Error(
        `Edit ${index + 1} of ${edits.length}: oldText is empty, so it does ` +
          "not say which text to replace. Copy the lines to change into " +
          "oldText, or use write_file to replace the whole file. " +
          "No edits were applied.",
      );
    }

    // If exact match exists, use it
    const at = modifiedContent.indexOf(normalizedOld);
    if (at !== -1) {
      modifiedContent = modifiedContent.replace(
        normalizedOld,
        () => normalizedNew,
      );
      continue;
    }

    // Otherwise, try line-by-line matching with flexibility for whitespace.
    // A trailing newline ends oldText's last line rather than adding an
    // empty line after it (#5431), so it is dropped from the lines compared,
    // and the match must instead be followed by a newline in the file, as
    // exact matching would require. newText's trailing newline is handled to
    // match: the newline after the matched lines stays when newText also
    // ends with one; otherwise newText's last line joins the line after the
    // match, as an exact replacement would leave it.
    const oldEndsLine = normalizedOld.endsWith("\n");
    const newEndsLine = normalizedNew.endsWith("\n");
    const oldLines = (
      oldEndsLine ? normalizedOld.slice(0, -1) : normalizedOld
    ).split("\n");
    const replacementLines = (
      oldEndsLine && newEndsLine ? normalizedNew.slice(0, -1) : normalizedNew
    ).split("\n");
    const contentLines = modifiedContent.split("\n");
    // With a trailing newline, the last matched line needs an element after
    // it in contentLines: that is what shows the file's newline is there.
    const lastStart =
      contentLines.length - oldLines.length - (oldEndsLine ? 1 : 0);
    let matchFound = false;

    for (let i = 0; i <= lastStart; i++) {
      const potentialMatch = contentLines.slice(i, i + oldLines.length);

      // Compare lines with normalized whitespace
      const isMatch = oldLines.every((oldLine, j) => {
        const contentLine = potentialMatch[j];
        return oldLine.trim() === contentLine.trim();
      });

      if (isMatch) {
        // Each replacement line takes the indentation of the file line it
        // replaces, shifted by however much the edit indents or dedents it
        // relative to the matching oldText line (#4990). Lines beyond
        // oldText's length are placed relative to its last line.
        const editWidth = spaceWidth([...oldLines, ...replacementLines]);
        const fileUnit = indentUnit(contentLines);
        const newLines = replacementLines.map((line, j) => {
          const k = Math.min(j, oldLines.length - 1);
          return reindentLine(
            line,
            potentialMatch[k],
            oldLines[k],
            editWidth,
            fileUnit,
          );
        });

        if (oldEndsLine && !newEndsLine) {
          // oldText took the newline after the matched lines and newText
          // does not put one back, so newText's last line runs into the line
          // that followed the match. An empty newText just removes the lines.
          newLines[newLines.length - 1] += contentLines[i + oldLines.length];
          contentLines.splice(i, oldLines.length + 1, ...newLines);
        } else {
          contentLines.splice(i, oldLines.length, ...newLines);
        }
        modifiedContent = contentLines.join("\n");
        matchFound = true;
        break;
      }
    }

    if (!matchFound) {
      throw new Error(
        describeEditMismatch(
          modifiedContent,
          edit.oldText,
          index,
          edits.length,
        ),
      );
    }
  }

  // Create unified diff
  const diff = createUnifiedDiff(content, modifiedContent, filePath);

  // Write the file back with the line endings it was read with (#4991,
  // #5829), carried through the diff above (#5909).
  modifiedContent = withLineBreaks(
    modifiedContent,
    carryLineBreaks(content, modifiedContent, breaks),
    eol,
  );

  // Format diff with appropriate number of backticks
  let numBackticks = 3;
  while (diff.includes("`".repeat(numBackticks))) {
    numBackticks++;
  }
  const formattedDiff = `${"`".repeat(numBackticks)}diff\n${diff}${"`".repeat(numBackticks)}\n\n`;

  if (!dryRun) {
    await overwriteInPlace(
      filePath,
      modifiedContent,
      readOnlyDirectories,
      rawBytes,
    );
  }

  return formattedDiff;
}

// How many bytes headFile and tailFile read per call. Both do work linear in
// the bytes they read: each pass looks only at the bytes that call returned,
// never back over what came before, so a file with long lines (or none at
// all) costs time proportional to its size rather than to its square.
const LINE_READ_CHUNK_SIZE = 64 * 1024;

// The most headFile and tailFile read (#6034). The lines they return may hold
// MAX_TEXT_READ_BYTES, as a whole file may, not counting the last one's line
// break, which is dropped. Three bytes more settle whether they do: a CRLF
// after the last line, and one byte of a line past it.
const LINE_READ_LIMIT = MAX_TEXT_READ_BYTES + 3;

const LF = 0x0a;
const CR = 0x0d;

function countLineFeeds(bytes: Buffer): number {
  let count = 0;
  for (let at = bytes.indexOf(LF); at !== -1; at = bytes.indexOf(LF, at + 1)) {
    count++;
  }
  return count;
}

/** `bytes` without the line break (LF or CRLF) they end in, if they do. */
function withoutFinalLineBreak(bytes: Buffer): Buffer {
  if (bytes.at(-1) !== LF) return bytes;
  return bytes.subarray(0, bytes.at(-2) === CR ? -2 : -1);
}

/** The text of the lines head or tail selected, refused when over the limit. */
function linesText(
  lines: Buffer,
  which: "first" | "last",
  numLines: number,
): string {
  if (lines.length > MAX_TEXT_READ_BYTES) throw linesRefusal(which, numLines);
  return normalizeLineEndings(lines.toString("utf-8"));
}

/** The last `numLines` lines of `bytes`, without a final line break. */
function lastLines(bytes: Buffer, numLines: number): Buffer {
  const lines = withoutFinalLineBreak(bytes);
  let start = lines.length;
  for (let n = 0; n < numLines; n++) {
    // lastIndexOf reads a negative offset as one from the end.
    const lineFeed = start === 0 ? -1 : lines.lastIndexOf(LF, start - 1);
    if (lineFeed === -1) return lines;
    if (n === numLines - 1) return lines.subarray(lineFeed + 1);
    start = lineFeed;
  }
  return lines.subarray(start);
}

// The last N lines of a file, read backwards from its end in chunks until the
// start of the first of those lines is in hand.
export async function tailFile(
  filePath: string,
  numLines: number,
): Promise<string> {
  // Open file for reading; its size is the opened file's.
  const fileHandle = await openFileForReading(filePath);
  try {
    // Zero lines is an empty result, but only of a file that can be opened.
    if (numLines === 0) return "";
    const fileSize = fileHandle.size;
    if (fileSize === 0) {
      // Empty, or a file that reports no size, as those under /proc do: there
      // is no end to read back from, so it is read whole, under the limit.
      const whole = await readUpTo(fileHandle, MAX_TEXT_READ_BYTES).catch(
        (error: unknown) => {
          if (!(error instanceof FileTooLargeError)) throw error;
          throw new Error(
            "Cannot find the last lines: the file does not report its size, and " +
              `it holds more than ${describeBytes(MAX_TEXT_READ_BYTES)}, the limit. ` +
              "Use head to read its first lines",
            { cause: error },
          );
        },
      );
      return linesText(lastLines(whole, numLines), "last", numLines);
    }

    // Collected last chunk first and reversed once at the end: inserting each
    // chunk at the front instead would move every chunk already held, which
    // is quadratic in the number of chunks.
    const chunks: Buffer[] = [];
    let position = fileSize;
    let held = 0;
    let newlinesFound = 0;
    // A final newline ends the last line rather than starting an empty one,
    // so it is not one of the N line breaks the loop needs to see. Set from
    // the file's last byte on the first read (CRLF ends in 0x0a too).
    let newlinesNeeded = numLines;

    // Read chunks from the end of the file until the start of the first of
    // the last N lines is in hand
    while (position > 0 && newlinesFound < newlinesNeeded) {
      if (held === LINE_READ_LIMIT) throw linesRefusal("last", numLines);
      const atEnd = position === fileSize;
      const chunk = Buffer.allocUnsafe(
        Math.min(LINE_READ_CHUNK_SIZE, position, LINE_READ_LIMIT - held),
      );
      position -= chunk.length;
      const readData = chunk.subarray(
        0,
        await fillFrom(fileHandle, chunk, position),
      );
      if (readData.length === 0) break;

      if (atEnd && readData.at(-1) === LF) newlinesNeeded++;
      chunks.push(readData);
      held += readData.length;
      // Count the line breaks in this chunk only.
      newlinesFound += countLineFeeds(readData);
    }
    const lines = lastLines(Buffer.concat(chunks.reverse(), held), numLines);
    return linesText(lines, "last", numLines);
  } finally {
    await fileHandle.close();
  }
}

// The first N lines of a file, read forwards in chunks until N lines are in
// hand or the file ends.
export async function headFile(
  filePath: string,
  numLines: number,
): Promise<string> {
  const fileHandle = await openFileForReading(filePath);
  try {
    if (numLines === 0) return "";
    const chunks: Buffer[] = [];
    let held = 0;
    let linesLeft = numLines;
    for (;;) {
      if (held === LINE_READ_LIMIT) throw linesRefusal("first", numLines);
      const chunk = Buffer.allocUnsafe(
        Math.min(LINE_READ_CHUNK_SIZE, LINE_READ_LIMIT - held),
      );
      const filled = await fillFrom(fileHandle, chunk, held);
      // Look for line breaks in this chunk only, up to the last line's.
      let end = 0;
      while (linesLeft > 0) {
        const lineFeed = chunk.subarray(0, filled).indexOf(LF, end);
        if (lineFeed === -1) break;
        end = lineFeed + 1;
        linesLeft--;
      }
      const wanted = chunk.subarray(0, linesLeft === 0 ? end : filled);
      chunks.push(wanted);
      held += wanted.length;
      if (linesLeft === 0 || filled < chunk.length) break;
    }
    const lines = withoutFinalLineBreak(Buffer.concat(chunks, held));
    return linesText(lines, "first", numLines);
  } finally {
    await fileHandle.close();
  }
}

// Whether an entry is excluded by an `excludePatterns` list, given its path
// relative to the root of the walk. `directory_tree` and `search_files` take the
// same argument, so they share this one predicate and read it the same way
// (#5216). A pattern containing `*` is a glob matched against the relative path
// as written. A bare name also matches an entry of that name at any depth
// (`**/<name>`) and everything below it (`**/<name>/**`), so `["node_modules"]`
// prunes every `node_modules` directory, not only one at the root. Names are
// matched whole: `node_modules` does not exclude `node_modules_old`.
//
// A wildcard pattern ending in `/**` also excludes the directory it names
// (#5445): minimatch matches `**/node_modules/**` only against paths below a
// `node_modules`, never the directory entry itself, so without this the walk
// would still resolve and read the directory and only drop its children. The
// pattern is matched a second time with that suffix removed (`**/node_modules`),
// for directory entries only: a file is not a directory a pattern can name, so a
// file called `build` stays under `**/build/**`, and `index.js` under `*/**`.
//
// Callers check it before validating an entry, so an excluded subtree is never
// realpath'd or read (#4162).
export function isExcludedPath(
  relativePath: string,
  excludePatterns: readonly string[],
  isDirectory = false,
): boolean {
  return excludePatterns.some((pattern) => {
    if (pattern.includes("*")) {
      return (
        minimatch(relativePath, pattern, { dot: true }) ||
        (isDirectory &&
          pattern.endsWith("/**") &&
          minimatch(relativePath, pattern.slice(0, -"/**".length), {
            dot: true,
          }))
      );
    }
    return (
      minimatch(relativePath, pattern, { dot: true }) ||
      minimatch(relativePath, `**/${pattern}`, { dot: true }) ||
      minimatch(relativePath, `**/${pattern}/**`, { dot: true })
    );
  });
}

export async function searchFilesWithValidation(
  rootPath: string,
  pattern: string,
  allowedDirectories: readonly string[],
  options: SearchOptions = {},
): Promise<string[]> {
  const { excludePatterns = [], onUnreadable } = options;
  const results: string[] = [];
  const visit = createEntryBudget("search_files", rootPath);

  // `currentPath` is the path reported, built from the requested root;
  // `validPath` is what validatePath resolved it to, which the listing is
  // anchored to. Returns false when a subdirectory is skipped as validation
  // would skip it (see below), so its caller drops it from the results too.
  async function search(currentPath: string, validPath: string) {
    let entries: Dirent[];
    try {
      entries = await listValidatedDirectory(validPath, true);
    } catch (error) {
      // The starting path failing is the request failing, and a timeout ends
      // the whole search (see FsTimeoutError).
      if (currentPath === rootPath || error instanceof FsTimeoutError) {
        throw error;
      }
      // A subdirectory was validated from its parent's listing
      // (validateListedEntry), with no filesystem call, and the walk of its
      // earlier siblings ran between that listing and this one. If it was
      // replaced by a link in that time, the error of this listing describes
      // the link's target (missing, a file, a directory), which may be
      // outside the allowed directories (#5908). So it is validated in full
      // now, only on this failure path: one validatePath refuses is skipped
      // silently, as it would have been before the listing fast path (#5825).
      try {
        await validatePath(validPath, allowedDirectories, "read");
      } catch (validationError) {
        if (validationError instanceof FsTimeoutError) {
          throw validationError;
        }
        return false;
      }
      // A subdirectory that cannot be read is skipped, but reported to the
      // caller, so the result never reads as complete when it is not (#5189).
      onUnreadable?.(currentPath, error);
      return true;
    }

    // Whether this directory's listing can hide links (listsLinksAsFiles),
    // asked once, and only if a file in it matches.
    let hidesLinks: boolean | undefined;

    for (const entry of entries) {
      const fullPath = path.join(currentPath, entry.name);

      // Excludes are matched on the name before the entry is validated, so an
      // excluded subtree is never realpath'd or read (#4162): excluding a slow
      // provider folder keeps the walk from touching it at all.
      const relativePath = path.relative(rootPath, fullPath);
      if (isExcludedPath(relativePath, excludePatterns, entry.isDirectory()))
        continue;

      visit();

      // Use glob matching for the search pattern. Outside the guarded block
      // below, so a pattern minimatch refuses (too long) fails the search.
      const matched = minimatch(relativePath, pattern, { dot: true });

      // Only validation is guarded: an entry refused by validatePath (outside
      // the allowed directories, a dangling link) is skipped silently. A
      // timeout still ends the whole search rather than returning partial
      // results as if they were complete.
      let validEntryPath: string;
      try {
        validEntryPath = await validateListedEntry(
          validPath,
          entry,
          allowedDirectories,
        );
        // A file about to be named may be a link the listing did not show as
        // one, whose target decides whether it is named (#5910).
        if (
          matched &&
          entry.isFile() &&
          (hidesLinks ??= await listsLinksAsFiles(validPath))
        ) {
          await validatePath(validEntryPath, allowedDirectories, "read");
        }
      } catch (error) {
        if (error instanceof FsTimeoutError) {
          throw error;
        }
        continue;
      }

      if (matched) {
        results.push(fullPath);
      }

      // A subdirectory refused when it is listed is skipped like any refused
      // entry. Its listing added nothing, so its own match is still the last
      // result.
      if (
        entry.isDirectory() &&
        !(await search(fullPath, validEntryPath)) &&
        matched
      ) {
        results.pop();
      }
    }
    return true;
  }

  await search(rootPath, rootPath);
  return results;
}
