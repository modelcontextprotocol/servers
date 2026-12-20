// Per-directory read-only access (#5348): `--read-only-dir <path>` marks one
// allowed directory read-only while the others stay writable, the per-directory
// counterpart of the whole-server `--read-only` (#632, #1160).
//
// The marking is enforced inside validatePath (lib.ts), which takes an access
// mode that every caller must state: a "write" validation must be handed the
// read-only directories, so a new write tool cannot reach the filesystem
// without the check. The check runs on the path validatePath resolved, its
// real location, so a symlink cannot route a write into a read-only directory,
// and a path is refused when it is inside ANY read-only directory: a writable
// directory nested inside a read-only one is read-only too. That keeps the rule
// fail-closed and needs no notion of which allowed directory is "closest".
//
// The read-only list is the operator's and is fixed at startup. A 2025-era
// client's Roots can replace the allowed directories, but Roots carry no
// access mode, so they never lift the marking: whatever directories are in
// force, a write into a read-only directory is refused. Each directory must
// exist when the server starts, and is resolved with the same realpath that
// write validation uses (each spelling of a symlinked directory is kept). A
// marking that cannot be resolved (missing, a dangling symlink, a name the
// disk spells differently) refuses startup rather than guessing where it
// will be, since a guess that differs from what write validation resolves
// would leave the directory writable.
//
// Both ends of a move_file are checked in "move" mode, which also refuses a path that
// contains a read-only directory: moving an ancestor would carry the protected
// subtree to a path the marking no longer names.
//
// One directory can answer to more than one spelling, so each read-only
// directory's identity (device and inode) is recorded at startup too, with
// the identity of every directory above it, and the checks below compare
// identities as well as spellings: a write is refused when any existing
// directory on its path is a read-only directory, and a move when either end
// is a read-only directory or one of the directories above it. The spelling
// checks stay, since a path that does not exist yet has no identity.
//
// Each symlink the given path passes through is recorded as a spelling too
// (the link's own path, and its target with the rest of the path appended),
// and the identity of the directory holding each link, with the directories
// above it, so a directory that holds one of those links counts as containing
// the read-only directory, as the directories above it do.
//
// An identity holds only while the inode keeps its number, and some volumes
// (vfat, exFAT) number an inode afresh each time it is read back into memory.
// So each directory whose identity is recorded is held open for the life of
// the record (close() releases it), which keeps its inode, and through its
// directory entry those of the directories above it, in memory. It is opened
// with O_DIRECTORY and O_NONBLOCK, so anything but a directory (a FIFO, a
// device) fails at once rather than blocking or being opened. A directory the
// server may enter but not read cannot be opened, and is stat'd by path
// instead, holding nothing, so on a volume that renumbers inodes its identity
// can go stale and stop matching. Windows has no such renumbering, and
// opening a directory there is not portable, so its identities come from a
// stat of the path and nothing is opened.

import fsSync, { type BigIntStats } from "fs";
import fs from "fs/promises";
import path from "path";
import {
  assertRepresentableDirectoryPath,
  expandHome,
  normalizePathFormat,
  realpathWithRetry,
} from "./path-utils.js";
import { isPathWithinAllowedDirectories } from "./path-validation.js";

/** The read-only directories, resolved once at startup. */
export interface ReadOnlyDirectories {
  /**
   * Each directory as given (absolute and normalized) and as resolved, when
   * the two differ: the list shown to the client and logged at startup.
   */
  readonly directories: readonly string[];
  /**
   * Every spelling the containment checks compare against: the directories
   * above, plus each symlink on the way to them, and each link's target with
   * the rest of the path appended.
   */
  readonly spellings: readonly string[];
  /** Each read-only directory's identity, mapped to its resolved path. */
  readonly identities: ReadonlyMap<string, string>;
  /**
   * The identity of every directory that contains a read-only directory (each
   * one above its resolved path, and each one holding a symlink on the path it
   * was given through, with the directories above that), mapped to the
   * read-only directory it contains.
   */
  readonly ancestors: ReadonlyMap<string, string>;
  /** Release the directories held open for the identities above. */
  close(): Promise<void>;
}

/** No read-only directories: every check passes. */
export const NO_READ_ONLY_DIRECTORIES: ReadOnlyDirectories = {
  directories: [],
  spellings: [],
  identities: new Map(),
  ancestors: new Map(),
  close: async () => {},
};

// More links than this on one path is a loop (Linux stops at 40 too).
const MAX_SYMLINK_HOPS = 40;

/**
 * The key two stats of one directory share: device and inode, from a BigInt
 * stat so a 64-bit inode compares exactly. Undefined when the volume reports
 * no inode (0), where an identity would match every entry on it.
 */
function identityOf(stats: BigIntStats): string | undefined {
  return stats.ino === 0n ? undefined : `${stats.dev}:${stats.ino}`;
}

/** The stat of `p` (following links), or undefined when nothing is there. */
async function statIfPresent(p: string): Promise<BigIntStats | undefined> {
  try {
    return await fs.stat(p, { bigint: true });
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code === "ENOENT" || code === "ENOTDIR") return undefined;
    throw error;
  }
}

/** `p` and every directory above it, nearest first. */
function selfAndAncestors(p: string): string[] {
  const paths = [p];
  for (let parent = path.dirname(p); parent !== paths.at(-1); ) {
    paths.push(parent);
    parent = path.dirname(parent);
  }
  return paths;
}

/** The components of `p` below its root, split on the platform's separators. */
function componentsOf(p: string): string[] {
  const separators = process.platform === "win32" ? /[\\/]/ : /\//;
  return p
    .slice(path.parse(p).root.length)
    .split(separators)
    .filter((part) => part !== "" && part !== ".");
}

/**
 * The spellings the symlinks on `absolute` give it: for each link the path
 * passes through, the link's own path and its target with the rest of the
 * path appended. Walked one component at a time as the kernel does, with
 * ".." taken physically, from a directory with no link left on it. Also
 * returns the directory holding each link, in its resolved form.
 */
async function symlinkSpellings(
  absolute: string,
): Promise<{ spellings: string[]; holders: string[] }> {
  const spellings: string[] = [];
  const holders: string[] = [];
  let root = path.parse(absolute).root;
  let resolved: string[] = [];
  let pending = componentsOf(absolute);
  let hops = 0;
  while (pending.length > 0) {
    const [part, ...rest] = pending;
    pending = rest;
    if (part === "..") {
      resolved.pop();
      continue;
    }
    const candidate = path.join(root, ...resolved, part);
    if (!(await fs.lstat(candidate)).isSymbolicLink()) {
      resolved.push(part);
      continue;
    }
    if (++hops > MAX_SYMLINK_HOPS) {
      throw new Error(`too many symbolic links at ${candidate}`);
    }
    const target = await fs.readlink(candidate);
    holders.push(path.join(root, ...resolved));
    spellings.push(candidate);
    if (path.isAbsolute(target)) {
      root = path.parse(target).root;
      resolved = [];
    }
    pending = [...componentsOf(target), ...pending];
    // A ".." still ahead is taken where the walk reaches it, after any link
    // before it, so a spelling that joins it away by text would name another
    // directory; the walk records the right one when it gets there.
    if (!pending.includes("..")) {
      spellings.push(path.join(root, ...resolved, ...pending));
    }
  }
  return { spellings, holders };
}

/**
 * Open the directory at `p`, returning the descriptor. O_DIRECTORY refuses
 * anything else with ENOTDIR, and O_NONBLOCK keeps a FIFO from blocking the
 * open should that ever be reached. POSIX only (see holdDirectory).
 */
function openDirectory(p: string): Promise<number> {
  const { O_RDONLY, O_DIRECTORY, O_NONBLOCK } = fsSync.constants;
  return new Promise((resolve, reject) =>
    fsSync.open(p, O_RDONLY | O_DIRECTORY | O_NONBLOCK, (error, fd) =>
      error ? reject(error) : resolve(fd),
    ),
  );
}

function fstat(fd: number): Promise<BigIntStats> {
  return new Promise((resolve, reject) =>
    fsSync.fstat(fd, { bigint: true }, (error, stats) =>
      error ? reject(error) : resolve(stats),
    ),
  );
}

function closeDescriptor(fd: number): Promise<void> {
  return new Promise((resolve, reject) =>
    fsSync.close(fd, (error) => (error ? reject(error) : resolve())),
  );
}

/**
 * The stat of the directory at `p`, which is held open (its descriptor added
 * to `held`) so the identity read from it stays valid; see the header. On
 * Windows, and for a directory that may be entered but not read, the path is
 * stat'd and nothing is held.
 */
async function holdDirectory(p: string, held: number[]): Promise<BigIntStats> {
  if (process.platform === "win32") {
    return fs.stat(p, { bigint: true });
  }
  let fd: number;
  try {
    fd = await openDirectory(p);
  } catch (error) {
    // Searchable but not readable: stat the path, holding nothing. On a
    // volume that renumbers inodes, this identity can go stale and stop
    // matching the directory, so only its spellings stay reliable.
    if ((error as NodeJS.ErrnoException).code === "EACCES") {
      return fs.stat(p, { bigint: true });
    }
    throw error;
  }
  held.push(fd);
  return fstat(fd);
}

/** The identities of `p`'s ancestors, nearest first, skipping any without one. */
async function identitiesAbove(p: string): Promise<string[]> {
  const identities: string[] = [];
  for (const parent of selfAndAncestors(p).slice(1)) {
    const identity = identityOf(await fs.stat(parent, { bigint: true }));
    if (identity !== undefined) identities.push(identity);
  }
  return identities;
}

/** One read-only directory, resolved; see ReadOnlyDirectories. */
interface ResolvedDirectory {
  given: string;
  resolved: string;
  links: string[];
  identity: string | undefined;
  /** Directories that contain it: above it, or holding a link on its path. */
  containers: string[];
}

async function resolveReadOnlyDirectory(
  dir: string,
  held: number[],
): Promise<ResolvedDirectory> {
  const absolute = path.resolve(expandHome(dir));
  assertRepresentableDirectoryPath(absolute, dir);
  const notExisting = (error: unknown): Error =>
    new Error(
      `--read-only-dir ${dir} is not an existing directory (${error instanceof Error ? error.message : String(error)}); a read-only directory must exist when the server starts`,
      { cause: error },
    );
  let resolved: string;
  try {
    resolved = await realpathWithRetry(absolute);
  } catch (error) {
    throw notExisting(error);
  }
  assertRepresentableDirectoryPath(resolved, dir);
  try {
    const stats = await holdDirectory(resolved, held);
    if (!stats.isDirectory()) {
      throw new Error("not a directory");
    }
    const containers = await identitiesAbove(resolved);
    const { spellings, holders } = await symlinkSpellings(absolute);
    for (const holder of holders) {
      const identity = identityOf(await holdDirectory(holder, held));
      if (identity !== undefined) containers.push(identity);
      containers.push(...(await identitiesAbove(holder)));
    }
    return {
      given: normalizePathFormat(absolute),
      resolved: normalizePathFormat(resolved),
      links: spellings.map(normalizePathFormat),
      identity: identityOf(stats),
      containers,
    };
  } catch (error) {
    throw notExisting(error);
  }
}

/**
 * Resolve the read-only directories given on the command line: each one's
 * spellings (absolute and normalized, resolved, and through each symlink on
 * the way), its identity, and the identities of the directories that contain
 * it, holding open each directory an identity is read from until close().
 * Rejects, holding nothing, when one of them is not an existing directory.
 */
export async function resolveReadOnlyDirectories(
  directories: readonly string[],
): Promise<ReadOnlyDirectories> {
  const held: number[] = [];
  const close = async (): Promise<void> => {
    for (const fd of held.splice(0)) await closeDescriptor(fd);
  };
  const resolved: ResolvedDirectory[] = [];
  try {
    for (const dir of directories) {
      resolved.push(await resolveReadOnlyDirectory(dir, held));
    }
  } catch (error) {
    await close();
    throw error;
  }
  const identities = new Map<string, string>();
  const ancestors = new Map<string, string>();
  for (const entry of resolved) {
    if (entry.identity !== undefined) {
      identities.set(entry.identity, entry.resolved);
    }
    for (const container of entry.containers) {
      if (!ancestors.has(container)) ancestors.set(container, entry.resolved);
    }
  }
  return {
    directories: [
      ...new Set(resolved.flatMap((entry) => [entry.given, entry.resolved])),
    ],
    spellings: [
      ...new Set(
        resolved.flatMap((entry) => [
          entry.given,
          ...entry.links,
          entry.resolved,
        ]),
      ),
    ],
    identities,
    ancestors,
    close,
  };
}

// The macOS Data volume firmlinks /Users, /private and the rest into the
// root, and realpath keeps a /System/Volumes/Data/... spelling it is given, so
// one directory has two resolved spellings there. Both sides of every
// containment check below drop that prefix on darwin, so neither spelling
// reaches a read-only directory the other one names. The volume root itself
// folds to "/", so a marking of /System/Volumes/Data still contains every
// path under it (and, folded, the root's: the rest of the root is the sealed
// system volume, which nothing can write to anyway). pinned-directory.ts
// folds the same prefix for the same reason.
const DATA_VOLUME = "/System/Volumes/Data";

/** `p` normalized, without the macOS Data-volume prefix on darwin. */
function comparable(p: string, platform: string): string {
  const normalized = normalizePathFormat(p);
  if (platform !== "darwin") return normalized;
  if (normalized === DATA_VOLUME) return "/";
  return normalized.startsWith(`${DATA_VOLUME}/`)
    ? normalized.slice(DATA_VOLUME.length)
    : normalized;
}

/**
 * The read-only directory that `resolvedPath` (a path validatePath resolved)
 * falls in, or undefined when it is in none.
 */
export function findReadOnlyDirectory(
  resolvedPath: string,
  readOnlyDirectories: readonly string[],
  platform: string = process.platform,
): string | undefined {
  const target = comparable(resolvedPath, platform);
  return readOnlyDirectories.find((dir) =>
    isPathWithinAllowedDirectories(target, [comparable(dir, platform)]),
  );
}

/** The error a write into, or a move of, a read-only directory is refused with. */
export function readOnlyRefusal(
  resolvedPath: string,
  relation: "is in" | "contains",
  directory: string,
): Error {
  return new Error(
    `Access denied - read-only directory: ${resolvedPath} ${relation} ${directory}, which the server was started with --read-only-dir`,
  );
}

/**
 * Reject when `resolvedPath` is inside a read-only directory, so a write tool
 * refuses it before touching the filesystem. For a `move`, also reject when a
 * read-only directory is inside `resolvedPath`, since moving it would carry
 * the protected subtree out from under its marking.
 *
 * Both are checked by spelling and then by identity: a directory on the path
 * that is a read-only directory, under whatever spelling the volume accepted,
 * refuses the write, and a move whose end is a read-only directory or one of
 * its ancestors is refused.
 */
export async function assertWritable(
  resolvedPath: string,
  readOnlyDirectories: ReadOnlyDirectories,
  access: "write" | "move" = "write",
  platform: string = process.platform,
): Promise<void> {
  const { spellings, identities, ancestors } = readOnlyDirectories;
  const directory = findReadOnlyDirectory(resolvedPath, spellings, platform);
  if (directory !== undefined) {
    throw readOnlyRefusal(resolvedPath, "is in", directory);
  }
  if (access === "move") {
    const target = comparable(resolvedPath, platform);
    const contained = spellings.find((dir) =>
      isPathWithinAllowedDirectories(comparable(dir, platform), [target]),
    );
    if (contained !== undefined) {
      throw readOnlyRefusal(resolvedPath, "contains", contained);
    }
  }
  if (identities.size === 0) return;
  const paths = selfAndAncestors(resolvedPath);
  for (const [index, p] of paths.entries()) {
    const stats = await statIfPresent(p);
    const identity = stats === undefined ? undefined : identityOf(stats);
    if (identity === undefined) continue;
    const inside = identities.get(identity);
    if (inside !== undefined) {
      throw readOnlyRefusal(resolvedPath, "is in", inside);
    }
    const above = ancestors.get(identity);
    if (access === "move" && index === 0 && above !== undefined) {
      throw readOnlyRefusal(resolvedPath, "contains", above);
    }
  }
}

/** The stderr line listing the read-only directories, logged at startup. */
export function describeReadOnlyDirectories(
  readOnlyDirectories: readonly string[],
): string {
  return [
    "Read-only directories (writes refused, whatever the allowed directories in force):",
    ...readOnlyDirectories.map((dir) => `  ${dir}`),
  ].join("\n");
}
