// Filesystem operations anchored to their directory, so a directory swapped
// out from under them cannot redirect them: every write, every read that
// returns a file's content or metadata, and every directory listing.
//
// validatePath() checks a path and returns its canonical form, but the write
// or read that follows resolves that path again. A directory on it swapped
// for a symlink in between would redirect it outside the allowed directories,
// because the kernel follows the symlink at use. Checking again afterwards
// cannot close that (the racer swaps back in time), and openat() is not in
// Node. The substitute here: chdir() into the directory, read back where the
// process really is (getcwd() reports the directory the kernel entered, not
// the string it was given), refuse unless that is the validated directory,
// and only then act on the final component relative to it. The working
// directory holds the directory's inode, so swapping the path afterwards
// cannot move the operation. A read opens the file that way and then reads
// only through the descriptor, which stays bound to the file it opened, so
// the read is anchored however long it takes. Every check happens before a
// byte is written or read, so a refusal never needs rolling back. Three
// operations undo what they did when a later step fails. An overwrite puts the
// original bytes back when its write fails, on a full disk say
// (replaceContent, #5905). The cross-device move copies, and so removes its
// copy if a later step fails. The same-device move can anchor only one side of
// each rename (rename takes two paths), so it first moves its source to a
// fresh random name inside the anchored source directory, renames only that
// name across, checks it arrived by identity, and puts the source back if
// anything fails.
//
// A listing enters the listed directory itself and reads ".". Two
// consequences follow. Entering needs search (x) permission on the directory,
// so one the server can read but not enter (r without x) is refused with
// EACCES where a plain readdir listed its names. Falling back to that readdir
// by path would reopen the swap for any directory whose owner clears its x
// bit, and Node has no portable way to list through a descriptor (Linux's
// /proc/self/fd has no macOS equivalent), so it is refused. And the listing
// is synchronous (the cwd invariant at inDirectory), so a directory on a
// provider that stalls (#4162) would block the whole process; callers
// therefore read it once asynchronously first (listValidatedDirectory in
// lib.ts), which a stall times out or holds only that request, and use only
// the anchored listing.
//
// On Windows the working directory is a string and relative paths resolve
// against it, so reading it back proves nothing; there the leaf is lstat'd
// relative to the anchor and must be the file the descriptor opened, which
// narrows the race without closing it. A listing there has no leaf to check,
// so the listed directory is checked on both sides of the read instead
// (listedDirectoryIdentity, #5600): before and after, its path must resolve to
// itself, so no link or junction is on it, and must name one and the same
// directory by identity. A swap still in place at either check is refused; one
// made and undone between the two is not seen, so that too narrows the race
// without closing it.
// That gap is a decided limit of the implementation, not pending work:
// closing it needs handle-relative opens, so native code (#5260, closed as
// not planned). The README states it for users, under "Access Control".
//
// Anchoring proves the process entered the directory validated, by its path;
// it does not prove that directory is not read-only (#5867). A read-only
// directory (--read-only-dir) renamed into the place of a validated one,
// between validation and the write, is entered under the validated path. So
// every write, once anchored, also compares the directory it entered, and
// each directory above it (stepping up through "..", so from the directory
// entered rather than by path), with the read-only directories' identities,
// and refuses a match before it writes anything.

import { randomBytes } from "crypto";
import fs from "fs";
import path from "path";
import { getSystemErrorMessage } from "util";
import { readUpTo } from "./bounded-read.js";
import { isWindowsUncRoot } from "./path-validation.js";
import { readOnlyRefusal } from "./read-only-directories.js";

// Descriptor I/O, looked up on fs at call time so tests can stand in for it.
function ftruncate(fd: number, length: number): Promise<void> {
  return new Promise((resolve, reject) =>
    fs.ftruncate(fd, length, (error) => (error ? reject(error) : resolve())),
  );
}

function writeAll(fd: number, content: string): Promise<void> {
  return new Promise((resolve, reject) =>
    fs.writeFile(fd, content, "utf-8", (error) =>
      error ? reject(error) : resolve(),
    ),
  );
}

function close(fd: number): Promise<void> {
  return new Promise((resolve, reject) =>
    fs.close(fd, (error) => (error ? reject(error) : resolve())),
  );
}

// Read at call time, so tests can stand in for another platform.
function onWindows(): boolean {
  return process.platform === "win32";
}

// O_NOFOLLOW is undefined on Windows; the lstat checks below stand in there.
function noFollow(): number {
  return fs.constants.O_NOFOLLOW ?? 0;
}

function directoryChangedError(directory: string): Error {
  return new Error(
    `Access denied - a directory on the path changed during the operation: ${directory}`,
  );
}

/** What the identity check reads from a stat (always a BigInt stat). */
type EntryIdentity = Pick<fs.BigIntStats, "dev" | "ino" | "size" | "mtimeNs">;

/**
 * Whether `pathStat` (an lstat of the path) and `handleStat` (an fstat of the
 * opened descriptor) describe the same file (#5154).
 *
 * Both are BigInt stats, so `ino` compares exactly: a number stat's `ino` is
 * a double, and NTFS file ids above 2^53 round in it, so two different files
 * could compare equal.
 *
 * Normally the file is the same when device and inode both match. On Windows
 * with libuv < 1.51.0 (the Node 23 line), a path-based stat reports `dev` 0
 * while the handle reports the volume serial, so comparing devices would
 * refuse every overwrite. There a 0n device on the path stat is treated as
 * unknown rather than as a match: the file must then agree on inode, size and
 * modification time (in nanoseconds), and any difference refuses. It never
 * skips the check; a stale or changed size or time fails closed.
 */
function isSameEntry(
  pathStat: EntryIdentity,
  handleStat: EntryIdentity,
): boolean {
  if (pathStat.ino !== handleStat.ino) {
    return false;
  }
  if (onWindows() && pathStat.dev === 0n) {
    return (
      pathStat.size === handleStat.size &&
      pathStat.mtimeNs === handleStat.mtimeNs
    );
  }
  return pathStat.dev === handleStat.dev;
}

// The macOS Data volume, which firmlinks /Users, /private and the rest into
// the root: realpath keeps a /System/Volumes/Data/... spelling it is given,
// while getcwd reports the firmlinked one.
const DATA_VOLUME = "/System/Volumes/Data";

function withoutDataVolume(directory: string): string {
  return directory.startsWith(`${DATA_VOLUME}/`)
    ? directory.slice(DATA_VOLUME.length)
    : directory;
}

/**
 * Whether `cwd`, as getcwd() reports it, is `directory`, the validated
 * directory in its on-disk spelling (validatePath builds it from realpath and
 * readdir results).
 *
 * Exact, byte for byte, on every platform: a filesystem that compares names
 * byte for byte can hold an NFC and an NFD twin side by side (Linux, and an
 * NFS mount of one on macOS, where mount_nfs folds only when asked to), so
 * any normalization fold would accept the twin. The one fold is macOS's Data
 * volume: /System/Volumes/Data/<x> and the firmlinked /<x> name the same
 * directory, and the root of the sealed, read-only system volume cannot hold
 * a directory of the attacker's making, so folding that prefix away cannot
 * admit one.
 */
export function isSameDirectory(
  cwd: string,
  directory: string,
  platform: string = process.platform,
): boolean {
  if (platform !== "darwin") {
    return cwd === directory;
  }
  return withoutDataVolume(cwd) === withoutDataVolume(directory);
}

/**
 * Whether `cwd` is a directory directly inside `parent`, the anchor already
 * verified, as a relative chdir(name) from `parent` lands. The parent
 * compares exactly (isSameDirectory). The last component is not compared by
 * name, since a volume may store the name mkdir was given in another form
 * (HFS+ decomposes it); the caller proves which entry it entered by identity
 * instead (createDirectoryInPlace).
 */
export function isChildDirectory(
  cwd: string,
  parent: string,
  platform: string = process.platform,
): boolean {
  return isSameDirectory(path.dirname(cwd), parent, platform);
}

/**
 * Check that the process is in `directory`. getcwd() is computed from the
 * directory actually entered, so this holds only if no directory on the path
 * was swapped before the chdir.
 */
function verifyWorkingDirectory(directory: string): void {
  if (!onWindows() && !isSameDirectory(process.cwd(), directory)) {
    throw directoryChangedError(directory);
  }
}

/**
 * The error for a directory the process could not enter (#5432). Node's chdir
 * error names the working directory it left, which is wherever the server was
 * launched from and none of the client's business, and names chdir, an
 * implementation detail of the anchor. A missing directory (ENOENT, or
 * ENOTDIR for a file in its place) is the parent of the entry being written,
 * so it gets validatePath's message for a missing parent; anything else keeps
 * its code and names only the directory. The code stays on the error, so a
 * caller that branches on it (createDirectoryInPlace) still can.
 */
function cannotEnterError(directory: string, error: unknown): Error {
  const code = (error as NodeJS.ErrnoException).code;
  const message =
    code === "ENOENT" || code === "ENOTDIR"
      ? `Parent directory does not exist: ${directory}`
      : `${code ?? "Error"}: cannot enter directory: ${directory}`;
  return Object.assign(new Error(message), { code });
}

function enterDirectory(
  directory: string,
  cannotEnter: (directory: string, error: unknown) => Error = cannotEnterError,
): void {
  try {
    process.chdir(directory);
  } catch (error) {
    throw cannotEnter(directory, error);
  }
  verifyWorkingDirectory(directory);
}

/**
 * The read-only directories' identities (device and inode, as
 * read-only-directories.ts records them), each mapped to the directory's
 * resolved path: what a write's anchor is checked against (#5867).
 */
export type ReadOnlyIdentities = ReadonlyMap<string, string>;

const NO_READ_ONLY_IDENTITIES: ReadOnlyIdentities = new Map();

/**
 * Refuse a write to `target` when the working directory, the anchor just
 * entered, is a read-only directory or inside one (#5867). The walk steps up
 * through ".." one directory at a time, so what is compared is the directory
 * the process is in and its real parents, not whatever the validated path
 * names now, and no path it stats grows with the depth (a "../../.." path
 * would pass the OS's path-length limit in a deep tree). It then returns to
 * the anchor by the path getcwd() reported, and must find the same directory
 * there, or the call is refused as a directory that changed. Called inside
 * inDirectory, so synchronous.
 */
function refuseReadOnlyAnchor(
  target: string,
  readOnly: ReadOnlyIdentities,
): void {
  if (readOnly.size === 0) return;
  const anchor = process.cwd();
  const anchored = fs.statSync(".", { bigint: true });
  let stats = anchored;
  let below: string | undefined;
  try {
    for (;;) {
      const identity = `${stats.dev}:${stats.ino}`;
      // The root is its own parent, so the walk stops there.
      if (identity === below) break;
      // A volume that reports no inode has no identity to compare; none is
      // recorded for it either (identityOf in read-only-directories.ts).
      const directory = stats.ino === 0n ? undefined : readOnly.get(identity);
      if (directory !== undefined) {
        throw readOnlyRefusal(target, "is in", directory);
      }
      below = identity;
      process.chdir("..");
      stats = fs.statSync(".", { bigint: true });
    }
  } finally {
    process.chdir(anchor);
  }
  const back = fs.statSync(".", { bigint: true });
  if (back.dev !== anchored.dev || back.ino !== anchored.ino) {
    throw directoryChangedError(anchor);
  }
}

/**
 * Refuse a move whose source, staged at `held` in the anchored source
 * directory, is a read-only directory (`readOnly`) or contains one
 * (`readOnlyAncestors`), as a directory renamed onto the validated source
 * path would be (#5867). The source goes back under `name` first, unless
 * something took that name meanwhile; then the error says where it was left.
 */
function refuseReadOnlySource(
  sourcePath: string,
  staged: fs.BigIntStats,
  held: string,
  name: string,
  readOnly: ReadOnlyIdentities,
  readOnlyAncestors: ReadOnlyIdentities,
): void {
  if (staged.ino === 0n) return;
  const identity = `${staged.dev}:${staged.ino}`;
  const inside = readOnly.get(identity);
  const above = readOnlyAncestors.get(identity);
  if (inside === undefined && above === undefined) return;
  const refusal =
    inside !== undefined
      ? readOnlyRefusal(sourcePath, "is in", inside)
      : readOnlyRefusal(sourcePath, "contains", above as string);
  // Never over something that took the name meanwhile (returnStaged).
  if (!returnStaged(held, name)) {
    throw new Error(
      `${refusal.message}; the source could not be put back and was left at ${held} in ${path.dirname(sourcePath)}`,
    );
  }
  throw refusal;
}

/** The directory the process was in, once it could not be returned to. */
let unreachableStart: string | undefined;

/**
 * The directory the server was started in, for what must not depend on where
 * an earlier call was anchored: process.cwd(), unless the process had to leave
 * that directory for good (restoreWorkingDirectory).
 */
export function startingDirectory(): string {
  return unreachableStart ?? process.cwd();
}

/**
 * Return to `previous`, or to `root` when it is gone or may not be entered.
 *
 * Under Node's permission model (`--permission`) chdir needs read access, and
 * a server granted only its allowed directories may enter neither (#5990). The
 * process then stays where it is. The action is over by now, so throwing here
 * would report a write that happened as a failure, lose the descriptor an
 * anchored open returned, or replace the action's own error. Any other failure
 * to enter the root is thrown.
 */
function restoreWorkingDirectory(
  previous: string | undefined,
  root: string,
): void {
  if (previous !== undefined) {
    try {
      process.chdir(previous);
      return;
    } catch {
      unreachableStart ??= previous;
    }
  }
  try {
    process.chdir(root);
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ERR_ACCESS_DENIED") {
      throw error;
    }
  }
}

/**
 * Run `action`, which moves the working directory, and restore the previous
 * one afterwards. `root` is the root of the paths `action` works on.
 *
 * ⚠️ The cwd invariant, load-bearing: `action` must be synchronous, and so is
 * everything here between the chdir and the chdir back. The working directory
 * is process-wide; because no await happens while it is borrowed, no other
 * JavaScript in the process (another request, a path.resolve() of a relative
 * path) ever runs while it is, so no lock is needed and nothing else can see
 * it. Only what is done to an anchor-relative path inside `action` uses it;
 * every other path the server hands to fs is absolute.
 *
 * Where the process cannot go back (restoreWorkingDirectory), it stays in the
 * last anchored directory, and later requests do run there. That is safe only
 * because no request's meaning or access rests on the working directory:
 *
 * - every action here enters an absolute path and checks it, wherever the
 *   process was;
 * - directory arguments are made absolute at startup, before any action;
 * - a client's root is a file:// URI, which is absolute;
 * - a relative path in a tool call resolves against the allowed directories.
 *   With none, it is refused, and the refusal names startingDirectory().
 *
 * What remains is Windows' half-relative paths: `\x` takes its drive from the
 * working directory, and `D:x` can take that drive's current directory. Which
 * path they mean can so depend on an earlier call (as it does after a fallback
 * to the root), but they are absolute before they are checked against the
 * allowed directories, so they reach nothing a full path would not. Code that
 * resolves any other path against the working directory breaks this.
 */
function borrowWorkingDirectory<T>(root: string, action: () => T): T {
  let previous: string | undefined;
  try {
    previous = process.cwd();
  } catch {
    // The working directory was removed; there is nothing to return to.
  }
  try {
    return action();
  } finally {
    restoreWorkingDirectory(previous, root);
  }
}

/**
 * Run `action` with the working directory anchored at `directory`, and
 * restore the previous working directory afterwards. `action` must be
 * synchronous: see the cwd invariant at borrowWorkingDirectory.
 */
function inDirectory<T>(
  directory: string,
  action: () => T,
  cannotEnter?: (directory: string, error: unknown) => Error,
): T {
  return borrowWorkingDirectory(path.parse(directory).root, () => {
    enterDirectory(directory, cannotEnter);
    return action();
  });
}

/**
 * Open the final component of `filePath` relative to its anchored directory.
 * Afterwards the anchor must still hold, at that name, the file the descriptor
 * opened (the check that matters on Windows, where `refuseLink` also refuses a
 * symlink or reparse point there before the open).
 */
function openInDirectory(
  filePath: string,
  flags: number,
  refuseLink: boolean,
  readOnly: ReadOnlyIdentities,
  mode: number = 0o666,
): { fd: number; opened: fs.BigIntStats } {
  const name = path.basename(filePath);
  return inDirectory(path.dirname(filePath), () => {
    refuseReadOnlyAnchor(filePath, readOnly);
    if (refuseLink && fs.lstatSync(name).isSymbolicLink()) {
      throw new Error(`Refusing to write: not a regular file: ${filePath}`);
    }
    const fd = fs.openSync(name, flags, mode);
    try {
      const opened = fs.fstatSync(fd, { bigint: true });
      if (!isSameEntry(fs.lstatSync(name, { bigint: true }), opened)) {
        throw directoryChangedError(path.dirname(filePath));
      }
      return { fd, opened };
    } catch (error) {
      fs.closeSync(fd);
      throw error;
    }
  });
}

/**
 * Create `filePath`, which must not exist, and write `content` to it. With
 * `append`, the descriptor is opened O_APPEND, so an append that lands on the
 * new file before this write does is kept rather than overwritten (#1208).
 */
export async function createFileInDirectory(
  filePath: string,
  content: string,
  append: boolean = false,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): Promise<void> {
  // O_EXCL: an existing file or symlink fails with EEXIST, never followed.
  const { fd } = openInDirectory(
    filePath,
    fs.constants.O_WRONLY |
      fs.constants.O_CREAT |
      fs.constants.O_EXCL |
      (append ? fs.constants.O_APPEND : 0) |
      noFollow(),
    false,
    readOnly,
  );
  try {
    await writeAll(fd, content);
  } finally {
    await close(fd);
  }
}

/**
 * Replace the content of the regular file at `filePath`, which must be the
 * file `expected` (its BigInt lstat) describes, through a single descriptor.
 *
 * With `unchangedFrom`, the file must still hold exactly those bytes, read
 * through the same descriptor just before it is written (#5856): edit_file
 * passes what it read, so an edit made by another process in between is
 * refused rather than overwritten. Within one process edit_file calls on a
 * path are queued instead (applyFileEdits in lib.ts), so this check is what
 * catches a writer in another process. It narrows that race to the moment
 * between the check and the write; without a lock that every writer honours
 * it cannot close it.
 *
 * A write that fails partway is undone where it can be, and its error says
 * whether the file still holds its original content (replaceContent, #5905).
 */
export async function overwriteFileInDirectory(
  filePath: string,
  content: string,
  expected: EntryIdentity,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
  unchangedFrom?: Buffer,
): Promise<void> {
  // O_RDWR rather than O_WRONLY: opening a FIFO swapped in for writing only
  // would block until a reader arrives. O_NOFOLLOW fails the open with ELOOP
  // on a symlink; no O_TRUNC, so nothing changes before the checks pass.
  const { fd, opened } = openInDirectory(
    filePath,
    fs.constants.O_RDWR | noFollow(),
    onWindows(),
    readOnly,
  );
  let writing = false;
  try {
    if (!opened.isFile() || !isSameEntry(expected, opened)) {
      throw new Error(
        `Refusing to write: ${filePath} was replaced while it was being opened`,
      );
    }
    if (unchangedFrom && !(await holdsExactly(fd, unchangedFrom))) {
      throw new Error(
        `Refusing to write: ${filePath} changed after it was read, so the edit was not applied. Read the file again and retry the edit`,
      );
    }
    const next = Buffer.from(content, "utf-8");
    const size = unchangedFrom?.length ?? Number(opened.size);
    const original =
      unchangedFrom?.subarray(0, next.length) ??
      (await readStart(fd, Math.min(size, next.length)));
    writing = true;
    await replaceContent(fd, filePath, next, size, original);
  } finally {
    await close(fd).catch((error: unknown) => {
      // A network filesystem can hold a write back and report its failure
      // only here, where the descriptor is gone and nothing can be undone.
      throw writing ? failedWriteError(filePath, error, false) : error;
    });
  }
}

/**
 * Replace the content of the file open at `fd`, `size` bytes long, with
 * `next`. `original` is the bytes at its start that `next` overwrites.
 *
 * The file is never emptied first (#5905): a write that then fails, for lack
 * of space say, would lose content the caller never meant to touch. Instead
 * the part of `next` past the old end is written first, because that is what
 * needs new space, and a failure there has changed no original byte. Then the
 * existing range is overwritten, and only then is the file cut to its new
 * length. Offsets count bytes, so a character that straddles the old end is
 * written in two halves and is whole once both are.
 *
 * Overwriting can itself need space: a hole in a sparse file has no blocks,
 * and a copy-on-write filesystem (btrfs, ZFS, APFS after a clone) allocates
 * new ones for every write. So a failure at any step is undone: see
 * restoreContent. The price on a completely full btrfs volume is that even
 * shorter content is refused, where emptying the file first made room. What this cannot cover is a server killed partway, and a
 * reader in the meantime, which can see old and new content mixed.
 */
async function replaceContent(
  fd: number,
  filePath: string,
  next: Buffer,
  size: number,
  original: Buffer,
): Promise<void> {
  let overwritten = 0;
  try {
    await writeAt(fd, next.subarray(size), size);
    await writeAt(fd, next.subarray(0, size), 0, (written) => {
      overwritten = written;
    });
    await ftruncate(fd, next.length);
  } catch (error) {
    throw failedWriteError(
      filePath,
      error,
      await restoreContent(fd, size, original, overwritten),
    );
  }
}

/**
 * Undo a failed replaceContent, and return whether the file holds its
 * original content again. The answer comes from reading the file back, not
 * from the steps having succeeded, since it is what the caller is told. Only
 * the `overwritten` bytes are written back, so a hole that could not be filled
 * is not tried again; and the file is cut to its old size first, which frees
 * the space a copy-on-write filesystem needs to write them.
 */
async function restoreContent(
  fd: number,
  size: number,
  original: Buffer,
  overwritten: number,
): Promise<boolean> {
  try {
    if (fs.fstatSync(fd).size < size) {
      // Cut short, by the failed step or another process: the end is gone.
      return false;
    }
    // A step that fails here does not decide the answer, the read below does:
    // the bytes it would have put back can be the ones already there.
    await ftruncate(fd, size).catch(() => undefined);
    await writeAt(fd, original.subarray(0, overwritten), 0).catch(
      () => undefined,
    );
    return (
      fs.fstatSync(fd).size === size &&
      (await readStart(fd, original.length)).equals(original)
    );
  } catch {
    // The file cannot be read back, so nothing can be claimed about it. The
    // error that made the write fail is the one to report.
    return false;
  }
}

/** The error for a write that failed, saying what it did to the file. */
function failedWriteError(
  filePath: string,
  error: unknown,
  restored: boolean,
): Error {
  const { message, code } = error as NodeJS.ErrnoException;
  const outcome = restored
    ? "No changes were made. The file still holds its original content"
    : "The file may be damaged: it could not be restored, and may hold parts of both its old and new content. Check it before using it";
  return Object.assign(
    new Error(`Could not write ${filePath}: ${message}. ${outcome}`, {
      cause: error,
    }),
    { code },
  );
}

/**
 * Write all of `bytes` at `position`. `onProgress` is given the number of
 * bytes written so far after each write, which can be short: a disk that
 * fills up takes what fits, and only the next write fails.
 */
async function writeAt(
  fd: number,
  bytes: Buffer,
  position: number,
  onProgress?: (written: number) => void,
): Promise<void> {
  let total = 0;
  while (total < bytes.length) {
    const offset = total;
    total += await new Promise<number>((resolve, reject) =>
      fs.write(
        fd,
        bytes,
        offset,
        bytes.length - offset,
        position + offset,
        (error, written) => (error ? reject(error) : resolve(written)),
      ),
    );
    onProgress?.(total);
  }
}

/**
 * Whether the file open at `fd` holds exactly `expected`. At most one byte
 * past `expected`'s length is read, which is enough to tell a longer file.
 */
async function holdsExactly(fd: number, expected: Buffer): Promise<boolean> {
  return (await readStart(fd, expected.length + 1)).equals(expected);
}

/** The first `length` bytes of the file open at `fd`, or all if it has fewer. */
async function readStart(fd: number, length: number): Promise<Buffer> {
  const buffer = Buffer.alloc(length);
  let total = 0;
  while (total < buffer.length) {
    const { bytesRead } = await readAt(
      fd,
      buffer,
      total,
      buffer.length - total,
      total,
    );
    if (bytesRead === 0) break;
    total += bytesRead;
  }
  return buffer.subarray(0, total);
}

/**
 * Append `content` to the end of the regular file at `filePath`, which must be
 * the file `expected` (its BigInt lstat) describes, through a single
 * descriptor (#1208). The same checks as overwriteFileInDirectory guard the
 * open; O_APPEND makes every write land at the file's end as it is at that
 * moment, so a concurrent append is never overwritten.
 */
export async function appendFileInDirectory(
  filePath: string,
  content: string,
  expected: EntryIdentity,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): Promise<void> {
  // O_WRONLY, so a write-only file (a 0222 log) can be appended to: append
  // never reads. O_NONBLOCK keeps a FIFO swapped in from blocking the open
  // (it fails with ENXIO without a reader; a regular file ignores the flag;
  // it is undefined on Windows, where the lstat identity checks stand in).
  const { fd, opened } = openInDirectory(
    filePath,
    fs.constants.O_WRONLY |
      fs.constants.O_APPEND |
      (fs.constants.O_NONBLOCK ?? 0) |
      noFollow(),
    onWindows(),
    readOnly,
  );
  try {
    if (!opened.isFile() || !isSameEntry(expected, opened)) {
      throw new Error(
        `Refusing to append: ${filePath} was replaced while it was being opened`,
      );
    }
    await writeAll(fd, content);
  } finally {
    await close(fd);
  }
}

/**
 * A fresh name to stage a rename under. It is random, so nothing at it can
 * have been prepared in advance, and its length is fixed (30 bytes), so it
 * fits a filesystem's name limit whatever the entry's own name is.
 */
function stagingName(): string {
  return `.mcp-${randomBytes(8).toString("hex")}.moving`;
}

/**
 * Rename `staged` to `name` without replacing anything at `name`, and say
 * whether it did. A hard link refuses an existing name; a directory, which
 * cannot be linked, is renamed only while nothing is at `name`.
 */
function returnStaged(staged: string, name: string): boolean {
  try {
    fs.linkSync(staged, name);
    fs.unlinkSync(staged);
    return true;
  } catch {
    // Not linkable (a directory), or something is at `name` now.
  }
  try {
    fs.lstatSync(name);
    return false;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      return false;
    }
  }
  try {
    fs.renameSync(staged, name);
    return true;
  } catch {
    return false;
  }
}

/**
 * Whether `destinationDirectory` is the directory at `sourcePath` or lies
 * inside it (#5555), so the move would put a directory into itself. Decided
 * by identity, not by comparing path strings: each directory from
 * `destinationDirectory` up to the root is stat'd and compared with the
 * source, so another spelling of the same directory (a different case on a
 * case-insensitive volume, another normalization) cannot slip past. The
 * paths are as validatePath resolved them, so going up one name at a time
 * does not have to see through a symlink. A source that is not a directory
 * itself, a symlink to one included, has no subtree to be moved into.
 *
 * This is a refusal, not an anchor: it reads by path, and when it is wrong
 * (a directory swapped in between) the anchored steps of the move still hold.
 */
function isInsideSource(
  sourcePath: string,
  destinationDirectory: string,
): boolean {
  let source: fs.BigIntStats;
  try {
    source = fs.lstatSync(sourcePath, { bigint: true });
  } catch {
    // A missing source is the rename's error to report.
    return false;
  }
  if (!source.isDirectory()) {
    return false;
  }
  for (let directory = destinationDirectory; ; ) {
    try {
      if (isSameEntry(fs.statSync(directory, { bigint: true }), source)) {
        return true;
      }
    } catch {
      // Missing or unreadable, so not the source; one above it still can be.
    }
    const parent = path.dirname(directory);
    if (parent === directory) {
      return false;
    }
    directory = parent;
  }
}

/**
 * Rename `sourcePath` to `destinationPath`, keeping both inside their
 * validated directories. rename() takes two paths and Node has no
 * renameat(), so each rename can resolve only one side relative to an
 * anchor. The other side always names a fresh random name (`stagingName`),
 * so a directory swapped on that side's path leads to a name nothing holds,
 * and the rename fails, rather than to an entry that was waiting there:
 *
 * 1. Anchored at the source's directory, the source moves to a fresh name,
 *    and its identity is read.
 * 2. Anchored at the destination's directory, that name moves to another
 *    fresh name there, which must be the entry read in step 1.
 * 3. Still anchored, it takes the destination's name.
 *
 * If a step fails, the source goes back under its own name, and the error is
 * the step's own (EXDEV still sends moveFile to the cross-device copy). If it
 * cannot go back (something took its name in the meantime, or its directory
 * no longer resolves to the one validated, which is never entered), the error
 * says where it was left.
 *
 * A directory cannot be moved into itself, and that is refused (EINVAL)
 * before step 1 (#5555): step 1 moves the source away, and with it the
 * destination's directory, so step 2 would report that directory, which
 * exists, as missing.
 *
 * Both anchors are refused when they are, or are inside, a read-only
 * directory (#5867), before anything is renamed there, and so is a source
 * that turns out, once staged, to be a read-only directory or to contain one
 * (`readOnlyAncestors`): it is put back under its name first.
 */
export function renameIntoDirectory(
  sourcePath: string,
  destinationPath: string,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
  readOnlyAncestors: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): void {
  const sourceDirectory = path.dirname(sourcePath);
  const name = path.basename(sourcePath);
  const destinationDirectory = path.dirname(destinationPath);
  if (isInsideSource(sourcePath, destinationDirectory)) {
    throw Object.assign(
      new Error(
        `Cannot move a directory into itself: ${destinationPath} is inside ${sourcePath}`,
      ),
      { code: "EINVAL" },
    );
  }
  const held = stagingName();
  const expected = inDirectory(sourceDirectory, () => {
    refuseReadOnlyAnchor(sourcePath, readOnly);
    try {
      fs.renameSync(name, held);
    } catch (error) {
      throw namingPath(error, name, sourcePath);
    }
    const staged = fs.lstatSync(held, { bigint: true });
    refuseReadOnlySource(
      sourcePath,
      staged,
      held,
      name,
      readOnly,
      readOnlyAncestors,
    );
    return staged;
  });
  const landing = stagingName();
  let landed = false;
  try {
    inDirectory(destinationDirectory, () => {
      refuseReadOnlyAnchor(destinationPath, readOnly);
      try {
        fs.renameSync(path.join(sourceDirectory, held), landing);
      } catch (error) {
        // The name was made in step 1, so a path that no longer reaches it
        // leads somewhere else: the source's directory was swapped.
        if ((error as NodeJS.ErrnoException).code === "ENOENT") {
          throw directoryChangedError(sourceDirectory);
        }
        throw error;
      }
      if (!isSameEntry(fs.lstatSync(landing, { bigint: true }), expected)) {
        // An entry another process put under the fresh name, after seeing
        // it, at the end of a swapped path: send it back the way it came.
        // The source is still where step 1 put it.
        returnStaged(landing, path.join(sourceDirectory, held));
        throw directoryChangedError(sourceDirectory);
      }
      landed = true;
      // rename() replaces an empty directory at the destination, so one put
      // there since moveFile checked it was free (a read-only directory, say,
      // #5867) would be removed: refuse instead, and the source goes back.
      if (lstatIfPresent(path.basename(destinationPath)) !== undefined) {
        throw Object.assign(
          new Error(`Destination already exists: ${destinationPath}`),
          { code: "EEXIST" },
        );
      }
      fs.renameSync(landing, path.basename(destinationPath));
    });
  } catch (error) {
    // Named by its directory as validated: if that directory was swapped,
    // the entry is in the directory that was moved away, under this name.
    let left = landed
      ? `${landing} in ${destinationDirectory}`
      : `${held} in ${sourceDirectory}`;
    let restored = false;
    try {
      restored = inDirectory(sourceDirectory, () => {
        // The source's directory is reached by path again here: a read-only
        // directory swapped into its place must not receive the source
        // (#5867). Refusing leaves it staged, and the error says where.
        refuseReadOnlyAnchor(sourcePath, readOnly);
        let staged = held;
        if (landed) {
          // The destination's directory is reached by path here, and could
          // have been swapped since step 3 failed, with an entry planted
          // under the landing name it showed. So the entry comes back under
          // a fresh name and must be the source before it takes the source's
          // name; anything else goes back the way it came.
          staged = stagingName();
          try {
            fs.renameSync(path.join(destinationDirectory, landing), staged);
          } catch {
            return false;
          }
          if (!isSameEntry(fs.lstatSync(staged, { bigint: true }), expected)) {
            returnStaged(staged, path.join(destinationDirectory, landing));
            return false;
          }
          left = `${staged} in ${sourceDirectory}`;
        }
        return returnStaged(staged, name);
      });
    } catch {
      // The source's directory cannot be entered as validated.
    }
    if (restored) {
      throw error;
    }
    // EXDEV is dropped: it sends moveFile to copy whatever is at sourcePath
    // now, which is not the source. The step's error stays as the cause.
    const code = (error as NodeJS.ErrnoException).code;
    throw Object.assign(
      new Error(
        `${(error as Error).message}. The entry being moved could not be ` +
          `put back at ${sourcePath} and was left as ${left}`,
        { cause: error },
      ),
      { code: code === "EXDEV" ? undefined : code },
    );
  }
}

// The cross-device move below (#5188). rename() cannot cross a device
// boundary, so a move between allowed directories on different mounts copies
// the file and then removes the source. Every name it touches is opened,
// created or removed relative to its anchored directory, like the writes
// above, and checked to be the entry it expects.

// Read without following a symlink, and without blocking on a FIFO swapped
// in after the lstat (a regular file ignores O_NONBLOCK). Both are undefined
// on Windows, where the lstat identity checks stand in.
function readFlags(): number {
  return fs.constants.O_RDONLY | noFollow() | (fs.constants.O_NONBLOCK ?? 0);
}

function readChunk(fd: number, buffer: Buffer): Promise<number> {
  return new Promise((resolve, reject) =>
    fs.read(fd, buffer, 0, buffer.length, null, (error, bytesRead) =>
      error ? reject(error) : resolve(bytesRead),
    ),
  );
}

function writeChunk(fd: number, chunk: Buffer): Promise<void> {
  return new Promise((resolve, reject) =>
    fs.writeFile(fd, chunk, (error) => (error ? reject(error) : resolve())),
  );
}

// A numeric string, since fs.futimes takes a negative number to mean "now",
// which would lose a time before 1970; a string it parses as given.
function seconds(nanoseconds: bigint): string {
  return String(Number(nanoseconds) / 1e9);
}

function keepModeAndTimes(fd: number, source: fs.BigIntStats): Promise<void> {
  return new Promise((resolve, reject) =>
    fs.fchmod(fd, Number(source.mode & 0o777n), (chmodError) =>
      chmodError
        ? reject(chmodError)
        : // In seconds from the nanosecond fields: a Date keeps only
          // milliseconds.
          fs.futimes(
            fd,
            seconds(source.atimeNs),
            seconds(source.mtimeNs),
            (timesError) => (timesError ? reject(timesError) : resolve()),
          ),
    ),
  );
}

/** What opening a regular file for reading is for, named in its refusals. */
type ReadOperation = "move" | "copy" | "read";

function directoryRefusal(sourcePath: string, operation: ReadOperation): Error {
  switch (operation) {
    case "move":
      return new Error(
        `Cannot move a directory across filesystems: ${sourcePath}. ` +
          "Create the directory at the destination and move its files one at a time.",
      );
    case "copy":
      return new Error(
        `Cannot copy a directory: ${sourcePath}. copy_file copies one regular file; ` +
          "create the directory at the destination and copy its files one at a time.",
      );
    case "read":
      // The code a read of a directory has always failed with, which callers
      // (resources/read) branch on.
      return Object.assign(
        new Error(
          `EISDIR: illegal operation on a directory, read '${sourcePath}'`,
        ),
        { code: "EISDIR" },
      );
  }
}

function notRegularRefusal(
  sourcePath: string,
  operation: ReadOperation,
): Error {
  switch (operation) {
    case "move":
      return new Error(
        `Cannot move across filesystems: not a regular file: ${sourcePath}`,
      );
    case "copy":
      return new Error(`Cannot copy: not a regular file: ${sourcePath}`);
    case "read":
      return new Error(`Cannot read: not a regular file: ${sourcePath}`);
  }
}

/**
 * An errno error from a call on the anchor-relative `name` names that bare
 * name; name `filePath` instead, as the call on the absolute path would have.
 */
function namingPath(error: unknown, name: string, filePath: string): unknown {
  const errno = error as NodeJS.ErrnoException;
  if (error instanceof Error && errno.path === name) {
    error.message = error.message.replace(`'${name}'`, `'${filePath}'`);
    errno.path = filePath;
  }
  return error;
}

/**
 * Open the regular file at `sourcePath` for reading, relative to its anchored
 * directory. A directory, a symlink or anything else that is not a regular
 * file is refused: a symlink is not followed or recreated, since its target
 * could name anything, a directory is not copied recursively, and a FIFO or
 * device is never read, so a read cannot block on one. `operation` names the
 * caller in those refusals: a cross-device move, copy_file, or a read.
 */
function openSourceInDirectory(
  sourcePath: string,
  operation: ReadOperation,
): {
  fd: number;
  opened: fs.BigIntStats;
} {
  const name = path.basename(sourcePath);
  return inDirectory(path.dirname(sourcePath), () => {
    let found: fs.BigIntStats;
    let fd: number;
    try {
      found = fs.lstatSync(name, { bigint: true });
      if (found.isDirectory()) {
        throw directoryRefusal(sourcePath, operation);
      }
      if (!found.isFile()) {
        throw notRegularRefusal(sourcePath, operation);
      }
      fd = fs.openSync(name, readFlags());
    } catch (error) {
      throw namingPath(error, name, sourcePath);
    }
    try {
      const opened = fs.fstatSync(fd, { bigint: true });
      if (!opened.isFile() || !isSameEntry(found, opened)) {
        throw new Error(
          `Refusing to ${operation}: ${sourcePath} was replaced while it was being opened`,
        );
      }
      return { fd, opened };
    } catch (error) {
      fs.closeSync(fd);
      throw error;
    }
  });
}

/**
 * Check that `filePath`, relative to its anchored directory, is still the
 * entry `expected` describes, and fail with `message` if it is not.
 */
function confirmInDirectory(
  filePath: string,
  expected: EntryIdentity,
  message: string,
): void {
  const name = path.basename(filePath);
  inDirectory(path.dirname(filePath), () => {
    let found: fs.BigIntStats | undefined;
    try {
      found = fs.lstatSync(name, { bigint: true });
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
        throw error;
      }
    }
    if (!found || !isSameEntry(found, expected)) {
      throw new Error(message);
    }
  });
}

/**
 * Remove `filePath`, relative to its anchored directory, only while it is
 * still the entry `expected` describes.
 */
function removeFromDirectory(
  filePath: string,
  expected: EntryIdentity,
  snapshot?: Pick<fs.BigIntStats, "size" | "mtimeNs" | "ctimeNs">,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): void {
  const name = path.basename(filePath);
  inDirectory(path.dirname(filePath), () => {
    refuseReadOnlyAnchor(filePath, readOnly);
    const found = fs.lstatSync(name, { bigint: true });
    if (!isSameEntry(found, expected)) {
      throw new Error(
        `Refusing to remove: ${filePath} was replaced during the move`,
      );
    }
    // The same file, written to in place after it was copied: removing it
    // would lose what was written, so the copy is the one that goes.
    if (
      snapshot &&
      (found.size !== snapshot.size ||
        found.mtimeNs !== snapshot.mtimeNs ||
        found.ctimeNs !== snapshot.ctimeNs)
    ) {
      throw new Error(
        `Refusing to remove: ${filePath} changed during the move`,
      );
    }
    fs.unlinkSync(name);
  });
}

/** Remove a copy this move created, keeping the error that made it necessary. */
function discardCopy(destinationPath: string, created: EntryIdentity): void {
  try {
    removeFromDirectory(destinationPath, created);
  } catch {
    // Left in place; the error that made the move fail is the one to report.
  }
}

/**
 * Create `destinationPath`, which must not exist, as a copy of the file open
 * at `sourceFd`, with its mode and times. A copy that fails is removed.
 */
async function copyIntoNewFile(
  sourceFd: number,
  source: fs.BigIntStats,
  destinationPath: string,
  readOnly: ReadOnlyIdentities,
): Promise<EntryIdentity> {
  // O_EXCL: an existing file or symlink fails with EEXIST, never followed.
  const { fd, opened } = openInDirectory(
    destinationPath,
    fs.constants.O_WRONLY |
      fs.constants.O_CREAT |
      fs.constants.O_EXCL |
      noFollow(),
    false,
    readOnly,
    // Owner-only until the copy is complete and takes the source's mode, so
    // a private file is never readable at the destination in between.
    0o600,
  );
  // Where isSameEntry falls back to size and modification time (see there),
  // the identity from the create goes stale as the copy is written, so it is
  // read again from the descriptor before that closes.
  let identity: EntryIdentity = opened;
  try {
    try {
      const buffer = Buffer.alloc(64 * 1024);
      for (;;) {
        const bytesRead = await readChunk(sourceFd, buffer);
        if (bytesRead === 0) {
          break;
        }
        await writeChunk(fd, buffer.subarray(0, bytesRead));
      }
      await keepModeAndTimes(fd, source);
    } finally {
      try {
        identity = fs.fstatSync(fd, { bigint: true });
      } catch {
        // Keep the identity from the create; the close reports the fault.
      }
      await close(fd);
    }
  } catch (error) {
    discardCopy(destinationPath, identity);
    throw error;
  }
  return identity;
}

/**
 * Move the regular file at `sourcePath` to `destinationPath`, which must not
 * exist, where the two are on different devices: copy it into a newly created
 * file, then remove the source. If any step fails, the copy is removed and the
 * source is left where it was.
 */
export async function moveFileAcrossDevices(
  sourcePath: string,
  destinationPath: string,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): Promise<void> {
  const { fd, opened: source } = openSourceInDirectory(sourcePath, "move");
  // Set once the copy is complete; until then copyIntoNewFile cleans up.
  let created: EntryIdentity | undefined;
  try {
    try {
      created = await copyIntoNewFile(fd, source, destinationPath, readOnly);
    } finally {
      await close(fd);
    }
    // The source goes only while the copy is still where the move put it.
    confirmInDirectory(
      destinationPath,
      created,
      `Refusing to remove the source: ${destinationPath} was removed or replaced during the move`,
    );
    removeFromDirectory(sourcePath, source, source, readOnly);
  } catch (error) {
    if (created) {
      discardCopy(destinationPath, created);
    }
    throw error;
  }
}

/**
 * Copy the regular file at `sourcePath` to `destinationPath`, which must not
 * exist (#519): the copy half of the cross-device move above, with the same
 * checks. The source is opened relative to its anchored directory and must be
 * a regular file; the destination is created exclusively relative to its own,
 * owner-only until it is complete, and then takes the source's permissions and
 * times. A copy that fails is removed. The source is never changed.
 */
export async function copyFileInDirectory(
  sourcePath: string,
  destinationPath: string,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): Promise<void> {
  const { fd, opened: source } = openSourceInDirectory(sourcePath, "copy");
  // Set once the copy is complete; until then copyIntoNewFile cleans up.
  let created: EntryIdentity | undefined;
  try {
    try {
      created = await copyIntoNewFile(fd, source, destinationPath, readOnly);
    } finally {
      await close(fd);
    }
  } catch (error) {
    // A failure after the copy completed (closing the source) still fails
    // the call, so the copy goes too, as the move's does.
    if (created) {
      discardCopy(destinationPath, created);
    }
    throw error;
  }
}

/**
 * What tells one entry from another across the time a user takes to answer
 * (#5723). The creation time is part of it because a volume can give a new
 * file the inode number of one just deleted.
 */
export type DeletionIdentity = Pick<
  fs.BigIntStats,
  "dev" | "ino" | "birthtimeNs"
>;

/**
 * Delete the file or the empty directory at `entryPath` (#5723), relative to
 * its anchored directory, only while it is still the entry `expected`
 * describes and of that `kind`. Neither call follows a symlink at the name,
 * and rmdir removes a directory only when it is empty, so whatever another
 * process does in between, no link's target and no directory's contents can
 * be deleted. The entry is refused when it is in a read-only directory, or is
 * one itself. Nothing in POSIX or Node deletes by identity, so an entry put at
 * the name between the check and the call right after it would be the one
 * deleted.
 */
export function removeEntryInDirectory(
  entryPath: string,
  kind: "file" | "directory",
  expected: DeletionIdentity,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): void {
  const name = path.basename(entryPath);
  inDirectory(path.dirname(entryPath), () => {
    refuseReadOnlyAnchor(entryPath, readOnly);
    const found = lstatIfPresent(name);
    if (
      found === undefined ||
      found.dev !== expected.dev ||
      found.ino !== expected.ino ||
      found.birthtimeNs !== expected.birthtimeNs ||
      !(kind === "file" ? found.isFile() : found.isDirectory())
    ) {
      throw new Error(
        `Refusing to delete: ${entryPath} was removed or replaced after it was checked`,
      );
    }
    const protectedDirectory =
      found.ino === 0n ? undefined : readOnly.get(`${found.dev}:${found.ino}`);
    if (protectedDirectory !== undefined) {
      throw readOnlyRefusal(entryPath, "is in", protectedDirectory);
    }
    try {
      if (kind === "file") {
        fs.unlinkSync(name);
      } else {
        fs.rmdirSync(name);
      }
    } catch (error) {
      throw namingPath(error, name, entryPath);
    }
  });
}

// Reads. The file is opened as the copy source above
// is, and everything read from it is read through that one descriptor.

function readWhole(fd: number): Promise<Buffer> {
  return new Promise((resolve, reject) =>
    fs.readFile(fd, (error, data) => (error ? reject(error) : resolve(data))),
  );
}

function readAt(
  fd: number,
  buffer: Buffer,
  offset: number,
  length: number,
  position: number,
): Promise<{ bytesRead: number }> {
  return new Promise((resolve, reject) =>
    fs.read(fd, buffer, offset, length, position, (error, bytesRead) =>
      error ? reject(error) : resolve({ bytesRead }),
    ),
  );
}

/** A regular file opened for reading by openFileForReading. */
export interface ReadableFile {
  /** The size of the file opened, from its descriptor. */
  readonly size: number;
  /** Read up to `length` bytes at `position` into `buffer` at `offset`. */
  read(
    buffer: Buffer,
    offset: number,
    length: number,
    position: number,
  ): Promise<{ bytesRead: number }>;
  close(): Promise<void>;
}

/**
 * Open the regular file at `filePath` for reading, relative to its anchored
 * directory, refusing anything else (see openSourceInDirectory). The caller
 * reads through the result and closes it.
 */
export async function openFileForReading(
  filePath: string,
): Promise<ReadableFile> {
  const { fd, opened } = openSourceInDirectory(filePath, "read");
  return {
    size: Number(opened.size),
    read: (buffer, offset, length, position) =>
      readAt(fd, buffer, offset, length, position),
    close: () => close(fd),
  };
}

/**
 * Read the whole of the regular file at `filePath`, opened relative to its
 * anchored directory.
 */
export async function readFileInDirectory(filePath: string): Promise<Buffer> {
  const { fd } = openSourceInDirectory(filePath, "read");
  try {
    return await readWhole(fd);
  } finally {
    await close(fd);
  }
}

/**
 * readFileInDirectory for a read whose result goes back to the client: a file
 * over `limit` bytes is refused with a FileTooLargeError (bounded-read.ts).
 */
export async function readFileInDirectoryUpTo(
  filePath: string,
  limit: number,
): Promise<Buffer> {
  const file = await openFileForReading(filePath);
  try {
    return await readUpTo(file, limit);
  } finally {
    await file.close();
  }
}

/**
 * The lstat of `filePath`, taken relative to its anchored directory, so it
 * describes the entry validation resolved rather than whatever a swapped
 * directory now leads to. validatePath returns a resolved path, so its last
 * component is not a symlink, and this reports what stat() would. A
 * filesystem root has no directory above it to swap, and is lstat'd as is.
 */
export function statInDirectory(filePath: string): fs.Stats {
  const name = path.basename(filePath);
  // A root (`/`, `C:\`, a UNC share) has no directory above it to anchor at.
  if (name === "" || (onWindows() && isWindowsUncRoot(filePath))) {
    return fs.lstatSync(filePath);
  }
  return inDirectory(path.dirname(filePath), () => {
    try {
      return fs.lstatSync(name);
    } catch (error) {
      throw namingPath(error, name, filePath);
    }
  });
}

/**
 * Create `directory` and any missing parents, like mkdir -p: anchor at the
 * deepest ancestor that exists, then step down one component at a time,
 * creating it relative to the anchor, entering it relative to the anchor, and
 * checking where the process landed: in the anchor's child, and in the very
 * directory an lstat of the name found there, never through a link. Anything
 * other than a directory in the way fails with EEXIST, as mkdir -p reports it.
 * The anchor, and each directory stepped into, is refused when it is, or is
 * inside, a read-only directory (#5867), before anything is created in it.
 */
export function createDirectoryInPlace(
  directory: string,
  readOnly: ReadOnlyIdentities = NO_READ_ONLY_IDENTITIES,
): void {
  // Not inDirectory at the root: the root is not this call's business, and may
  // not be enterable (#5990). Each enterDirectory below checks what it enters.
  borrowWorkingDirectory(path.parse(directory).root, () => {
    const missing: string[] = [];
    let current = directory;
    for (;;) {
      try {
        enterDirectory(current);
        break;
      } catch (error) {
        const code = (error as NodeJS.ErrnoException).code;
        // The root is its own parent: a missing one (a Windows drive or share
        // that went away) has nothing above it to anchor at.
        if (
          (code !== "ENOENT" && code !== "ENOTDIR") ||
          path.dirname(current) === current
        ) {
          throw error;
        }
      }
      missing.unshift(path.basename(current));
      current = path.dirname(current);
    }
    refuseReadOnlyAnchor(directory, readOnly);
    for (const name of missing) {
      let inTheWay: unknown;
      try {
        fs.mkdirSync(name);
      } catch (error) {
        if ((error as NodeJS.ErrnoException).code !== "EEXIST") {
          throw error;
        }
        inTheWay = error;
      }
      // What the step down must enter: the entry now at `name` in the
      // anchor, which must be a real directory. A link there, or nothing,
      // means the path changed since validation; a file is in the way.
      const step = path.join(current, name);
      const expected = lstatIfPresent(name);
      if (expected === undefined || expected.isSymbolicLink()) {
        throw directoryChangedError(step);
      }
      if (!expected.isDirectory()) {
        throw inTheWay ?? directoryChangedError(step);
      }
      process.chdir(name);
      // The directory entered must be the one lstat found, so a swap between
      // the two (a link put in its place) cannot lead the step elsewhere.
      const entered = fs.statSync(".", { bigint: true });
      if (entered.dev !== expected.dev || entered.ino !== expected.ino) {
        throw directoryChangedError(step);
      }
      // Its parent's ancestry was checked at the anchor and at each step
      // before it, so only the directory entered needs checking here.
      const inside =
        entered.ino === 0n
          ? undefined
          : readOnly.get(`${entered.dev}:${entered.ino}`);
      if (inside !== undefined) {
        throw readOnlyRefusal(directory, "is in", inside);
      }
      if (!onWindows()) {
        const cwd = process.cwd();
        if (!isChildDirectory(cwd, current)) {
          throw directoryChangedError(step);
        }
        // The next step's parent, in the spelling the volume stored.
        current = cwd;
      } else {
        current = step;
      }
    }
  });
}

/** The lstat of `name`, or undefined when nothing is there. */
function lstatIfPresent(name: string): fs.BigIntStats | undefined {
  try {
    return fs.lstatSync(name, { bigint: true });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return undefined;
    throw error;
  }
}

/**
 * The error for a directory a listing could not enter, worded as readdir's own
 * (`ENOENT: no such file or directory, scandir '<directory>'`), since that is
 * the call it stands in for. Like cannotEnterError, it names neither the
 * working directory left nor chdir, and keeps the code.
 */
function cannotListError(directory: string, error: unknown): Error {
  const { code, errno } = error as NodeJS.ErrnoException;
  const description =
    errno === undefined
      ? "cannot enter directory"
      : getSystemErrorMessage(errno);
  return Object.assign(
    new Error(`${code ?? "Error"}: ${description}, scandir '${directory}'`),
    { code },
  );
}

/**
 * The entries of the directory at `directory`, a path validatePath returned,
 * read from inside it: the process enters it, checks it entered the validated
 * directory, and lists ".", so a directory swapped onto the path after
 * validation is refused rather than listed. Entries come back as
 * fs.readdir(directory, { withFileTypes: true }) returns them, and errors in
 * its wording. Synchronous; see the module header for what callers do first.
 *
 * On Windows entering proves nothing and "." is resolved from the path again
 * (see the module header), so the directory is checked before the read and
 * again after it (listedDirectoryIdentity), and the entries are returned only
 * if both checks found the same directory.
 */
export function readDirectoryInPlace(directory: string): fs.Dirent[] {
  return inDirectory(
    directory,
    () => {
      const before = onWindows()
        ? listedDirectoryIdentity(directory)
        : undefined;
      let entries: fs.Dirent[];
      try {
        entries = fs.readdirSync(".", { withFileTypes: true });
      } catch (error) {
        throw namingPath(error, ".", directory);
      }
      if (before) {
        const after = listedDirectoryIdentity(directory);
        if (after.dev !== before.dev || after.ino !== before.ino) {
          throw directoryChangedError(directory);
        }
      }
      // Read from ".", so each entry's parentPath is "."; name the directory,
      // as a readdir of its path would.
      for (const entry of entries) {
        entry.parentPath = directory;
      }
      return entries;
    },
    cannotListError,
  );
}

/**
 * The identity (volume serial and file id) of the directory `directory` names
 * right now, for the Windows listing check (#5600); it throws the
 * directory-changed refusal unless `directory`, a path validatePath returned,
 * still names a directory with no link on the way to it:
 *
 * - its last component is a directory, where lstat reports a junction or a
 *   directory symlink as a link;
 * - its real path is itself. validatePath returned it from the same native
 *   realpath, so anything else means a component of it is now a link.
 *
 * The two calls resolve the path separately, and the listing resolves it a
 * third time, so this detects a swap that is in place when it runs and
 * nothing more. The identities of two calls are compared by the caller as
 * they are (both are lstats of the path, so a `dev` an older libuv reports
 * as 0 is 0 in both; see isSameEntry for the path-against-handle case).
 */
function listedDirectoryIdentity(
  directory: string,
): Pick<fs.BigIntStats, "dev" | "ino"> {
  const found = fs.lstatSync(directory, { bigint: true });
  if (
    !found.isDirectory() ||
    !isSameDirectory(fs.realpathSync.native(directory), directory)
  ) {
    throw directoryChangedError(directory);
  }
  return found;
}
