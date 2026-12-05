// Tests for the local:gate lease (#4871; ported with it from the Inspector,
// inspector#2339). The pure helpers are table-driven;
// the lease itself is exercised against a REAL `proper-lockfile` lock, a real
// child process and — for the signal path — a real signal to a real wrapper
// process, each against a throwaway lease directory so no test can queue
// behind (or block) a developer's actual gate. Run via `npm run test:scripts`
// (node:test; the root has no vitest harness).

import { after, test } from "node:test";
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import nodeFs from "node:fs";
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
  utimesSync,
  writeFileSync,
} from "node:fs";
import { hostname, tmpdir } from "node:os";
import { basename, join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import {
  DIR_ENV,
  SKIP_ENV,
  SLOTS_ENV,
  STALE_MS,
  VITEST_WORKERS_ENV,
  countAhead,
  describeHolder,
  describeQueue,
  describeWait,
  exitCodeFor,
  formatDuration,
  gateEnv,
  isSkipped,
  isSlotHeld,
  isTicketLive,
  joinQueue,
  leaseDir,
  leaveQueue,
  leaseTarget,
  lockPathOf,
  main,
  parseSlots,
  queueDirOf,
  readHolder,
  refreshTicket,
  runUnderLease,
  spawnSpec,
  ticketName,
  workerShare,
} from "./gate-lease.mjs";

const SCRIPT = fileURLToPath(new URL("./gate-lease.mjs", import.meta.url));

/**
 * A fresh lease directory per test, so tests never contend with each other.
 * Each one is recorded so the suite can remove it once every test is done
 * (inspector#2346): one hook, rather than a try/finally in each of the fourteen tests,
 * and it runs whether a test passed, failed, or threw before its own cleanup.
 */
const createdDirs = [];
function freshDir() {
  const dir = mkdtempSync(join(tmpdir(), "gate-lease-test-"));
  createdDirs.push(dir);
  return dir;
}

// Runs once all tests in the file have finished. Every test that starts a
// child (or the wrapper) awaits its exit before asserting, so by now nothing
// is holding a lock inside any of these directories, and a stray lock or
// holder record a test left on purpose is just a directory to remove.
after(() => {
  for (const dir of createdDirs) rmSync(dir, { recursive: true, force: true });
});

function collectLog() {
  const lines = [];
  return { lines, log: (line) => lines.push(line) };
}

/**
 * Run `node -e <source>` under the lease with quiet stdio and fast knobs. One
 * slot unless a test says otherwise: the gate runs these tests, so a slot
 * count or worker cap exported for the gate itself must not reach them.
 */
function runNode(source, opts = {}) {
  return runUnderLease({
    command: process.execPath,
    args: ["-e", source],
    stdio: "ignore",
    pollMs: 25,
    progressMs: 60_000,
    env: slotEnv(1),
    ...opts,
  });
}

/** Poll until `predicate()` holds or `timeoutMs` passes. */
async function waitFor(predicate, timeoutMs = 5_000) {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    assert.ok(Date.now() < deadline, "condition not met in time");
    await delay(25);
  }
}

function isAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
}

test("leaseDir: explicit override, then XDG_RUNTIME_DIR, then tmpdir", () => {
  assert.equal(leaseDir({ [DIR_ENV]: "/x/y" }), "/x/y");
  assert.equal(
    leaseDir({ XDG_RUNTIME_DIR: "/run/user/1" }),
    join("/run/user/1", "mcp-servers-gate-lease"),
  );
  assert.equal(leaseDir({}), join(tmpdir(), "mcp-servers-gate-lease"));
  // The lock is a sibling of the target, never inside it — a file inside the
  // lock directory would make its removal (and so stale takeover) fail.
  assert.equal(lockPathOf("/d"), `${leaseTarget("/d")}.lock`);
});

test("isSkipped: unset, empty and `0` mean the lease is on", () => {
  for (const [env, expected] of [
    [{}, false],
    [{ [SKIP_ENV]: "" }, false],
    [{ [SKIP_ENV]: "0" }, false],
    [{ [SKIP_ENV]: "1" }, true],
    [{ [SKIP_ENV]: "true" }, true],
  ]) {
    assert.equal(isSkipped(env), expected, JSON.stringify(env));
  }
});

test("formatDuration: seconds under a minute, m/ss above", () => {
  for (const [ms, expected] of [
    [0, "0s"],
    [-500, "0s"],
    [4_400, "4s"],
    [59_499, "59s"],
    [60_000, "1m00s"],
    [95_000, "1m35s"],
    [3_605_000, "60m05s"],
  ]) {
    assert.equal(formatDuration(ms), expected, String(ms));
  }
});

test("exitCodeFor: the child's code, else 128 + signal", () => {
  assert.equal(exitCodeFor({ code: 0, signal: null }), 0);
  assert.equal(exitCodeFor({ code: 7, signal: null }), 7);
  assert.equal(exitCodeFor({ code: null, signal: "SIGTERM" }), 143);
  assert.equal(exitCodeFor({ code: null, signal: "SIGINT" }), 130);
  assert.equal(exitCodeFor({ code: null, signal: "SIGNOPE" }), 128);
});

test("spawnSpec: shell-free and grouped on POSIX; cmd.exe-quoted on Windows", () => {
  // `npm` is `npm.cmd` on Windows and cannot be started without a shell, and
  // a shell re-parses any argument holding a space — the same pair of rules
  // `scripts/lib/win-shell-args.mjs` encodes.
  const args = ["run", "local:gate:stages", "a b"];
  assert.deepEqual(spawnSpec("npm", args, "darwin"), {
    command: "npm",
    args,
    shell: false,
    detached: true,
  });
  assert.deepEqual(spawnSpec("npm", args, "linux").detached, true);
  const win = spawnSpec("npm", args, "win32");
  assert.equal(win.shell, true);
  assert.equal(win.detached, false);
  assert.deepEqual(win.args, ["run", "local:gate:stages", '"a b"']);
});

test("readHolder/describeHolder: a missing or malformed record is not an error", () => {
  const dir = freshDir();
  assert.equal(readHolder(dir), null);
  assert.equal(describeHolder(null), "another local:gate");
  writeFileSync(leaseTarget(dir), "not json");
  assert.equal(readHolder(dir), null);
  writeFileSync(leaseTarget(dir), JSON.stringify({ pid: "12", cwd: "/w" }));
  assert.equal(readHolder(dir), null);
  const record = { pid: 12, cwd: "/w", startedAt: 1_000 };
  writeFileSync(leaseTarget(dir), JSON.stringify(record));
  assert.deepEqual(readHolder(dir), record);
  assert.equal(
    describeHolder(record, 96_000),
    "pid 12 in /w, running for 1m35s",
  );
});

test("two concurrent runs serialize: the second starts after the first ends", async () => {
  const dir = freshDir();
  const marks = join(dir, "marks.log");
  const { lines, log } = collectLog();
  const body = (label) =>
    `const fs=require("fs");const f=${JSON.stringify(marks)};` +
    `fs.appendFileSync(f,"${label} start "+Date.now()+"\\n");` +
    `setTimeout(()=>fs.appendFileSync(f,"${label} end "+Date.now()+"\\n"),300)`;
  const first = runNode(body("a"), { dir, log });
  // Give the first run the lock — and its holder record, which is written
  // just after — before the second asks, so which one waits, and what it is
  // told, are not themselves races the assertions have to allow for.
  await waitFor(() => existsSync(leaseTarget(dir)));
  const second = runNode(body("b"), { dir, log });
  assert.deepEqual(await Promise.all([first, second]), [0, 0]);

  const marksByLabel = Object.fromEntries(
    readFileSync(marks, "utf8")
      .trim()
      .split("\n")
      .map((line) => line.split(" "))
      .map(([label, phase, at]) => [`${label} ${phase}`, Number(at)]),
  );
  assert.ok(
    marksByLabel["b start"] >= marksByLabel["a end"],
    `b started (${marksByLabel["b start"]}) before a ended (${marksByLabel["a end"]})`,
  );
  // The waiter said who it was waiting on, named the bypass, and reported the
  // wait when it finally acquired; the uncontended run said nothing on entry.
  assert.equal(
    lines.filter((l) => l.includes("holds the gate lease")).length,
    1,
  );
  assert.match(
    lines.find((l) => l.includes("holds the gate lease")),
    /pid \d+ in .+, running for/,
  );
  assert.match(
    lines.find((l) => l.includes("holds the gate lease")),
    new RegExp(`${SKIP_ENV}=1`),
  );
  assert.equal(
    lines.filter((l) => l.startsWith("gate-lease: acquired after")).length,
    1,
  );
  assert.equal(
    lines.filter((l) => l.startsWith("gate-lease: released after")).length,
    2,
  );
  assert.ok(!existsSync(lockPathOf(dir)), "the lock is released at the end");
  assert.ok(!existsSync(leaseTarget(dir)), "the holder record goes with it");
});

test("an uncontended run whose lock call is slow does not report a wait (inspector#2369)", async () => {
  const dir = freshDir();
  const { lines, log } = collectLog();
  const pollMs = 25;
  // A loaded machine, made deterministic: the lock directory's creation
  // alone outlasts several polls, though nobody else holds the lease.
  const slowFs = {
    ...nodeFs,
    mkdir: (p, cb) => setTimeout(() => nodeFs.mkdir(p, cb), pollMs * 4),
  };
  assert.equal(await runNode("", { dir, log, pollMs, fs: slowFs }), 0);
  assert.deepEqual(
    lines.filter((l) => l.startsWith("gate-lease: acquired after")),
    [],
  );
  const released = lines.filter((l) =>
    l.startsWith("gate-lease: released after"),
  );
  assert.equal(released.length, 1);
  assert.doesNotMatch(released[0], /waited/);
});

test("the child's exit code is the run's exit code", async () => {
  const dir = freshDir();
  assert.equal(await runNode("process.exit(7)", { dir, log: () => {} }), 7);
});

test("a stale lock (its holder died) is taken over, not waited on", async () => {
  const dir = freshDir();
  mkdirSync(lockPathOf(dir), { recursive: true });
  const dead = new Date(Date.now() - STALE_MS - 1_000);
  utimesSync(lockPathOf(dir), dead, dead);
  const { lines, log } = collectLog();
  assert.equal(await runNode("", { dir, log }), 0);
  assert.equal(
    lines.filter((l) => l.includes("holds the gate lease")).length,
    0,
  );
  assert.ok(!existsSync(lockPathOf(dir)));
});

test("a stale lock that cannot be removed is waited on, not bypassed", async () => {
  const dir = freshDir();
  // Stale by mtime, but with a file inside — the library's takeover `rmdir`
  // fails ENOTEMPTY, which is not ELOCKED. Something still holds the path,
  // so degrading to an unleased run here would be the overlap this prevents.
  mkdirSync(lockPathOf(dir), { recursive: true });
  writeFileSync(join(lockPathOf(dir), "stray"), "");
  const dead = new Date(Date.now() - STALE_MS - 1_000);
  utimesSync(lockPathOf(dir), dead, dead);
  const { lines, log } = collectLog();
  await assert.rejects(runNode("", { dir, log, maxWaitMs: 0 }), /gave up/);
  assert.equal(
    lines.filter((l) => l.includes("running without")).length,
    0,
    lines.join("\n"),
  );
  assert.ok(existsSync(lockPathOf(dir)));
});

test("a command that cannot be spawned still releases the lease", async () => {
  const dir = freshDir();
  const { log } = collectLog();
  await assert.rejects(
    runUnderLease({
      command: join(dir, "no-such-binary"),
      args: [],
      dir,
      log,
      stdio: "ignore",
      pollMs: 25,
    }),
    { code: "ENOENT" },
  );
  assert.ok(
    !existsSync(lockPathOf(dir)),
    "the lease must not outlive the failed spawn",
  );
  assert.ok(!existsSync(leaseTarget(dir)));
});

test("a command that fails synchronously before it starts still releases the lease", async () => {
  const dir = freshDir();
  const { log } = collectLog();
  // `spawn` validates its arguments synchronously: a non-array `args` throws
  // before any child exists, the same class as `winShellArgs` refusing a `%`
  // on Windows. That throw must not strand the lock until stale takeover.
  await assert.rejects(
    runUnderLease({
      command: process.execPath,
      args: "-e",
      dir,
      log,
      stdio: "ignore",
      pollMs: 25,
    }),
    { code: "ERR_INVALID_ARG_TYPE" },
  );
  assert.ok(!existsSync(lockPathOf(dir)));
  assert.ok(!existsSync(leaseTarget(dir)));
});

test("a lock replaced mid-run (stale takeover) is the winner's, and is left alone", async () => {
  const dir = freshDir();
  const { lines, log } = collectLog();
  const run = runNode("setTimeout(() => {}, 400)", { dir, log });
  await waitFor(() => existsSync(leaseTarget(dir)));
  // What a waiter does after our refresh timer was starved past STALE_MS:
  // remove our directory and create its own. A new inode, so the guard can
  // tell it is not ours — and must not `rmdir` it on our way out, or a third
  // gate would run beside the winner.
  rmSync(lockPathOf(dir), { recursive: true });
  mkdirSync(lockPathOf(dir));
  writeFileSync(
    leaseTarget(dir),
    JSON.stringify({ pid: 1, cwd: "/winner", startedAt: Date.now() }),
  );
  assert.equal(await run, 0);
  assert.ok(
    existsSync(lockPathOf(dir)),
    "the winner's lock survived our release",
  );
  assert.equal(readHolder(dir)?.cwd, "/winner", "and so did its record");
  assert.ok(
    lines.some((l) => l.includes("taken over by another gate")),
    lines.join("\n"),
  );
});

test("a live lock that never releases fails the wait loudly, naming the holder", async () => {
  const dir = freshDir();
  // A fresh lock directory nobody refreshes is indistinguishable from a live
  // holder for STALE_MS, which is longer than this test is prepared to wait.
  mkdirSync(lockPathOf(dir), { recursive: true });
  writeFileSync(
    leaseTarget(dir),
    JSON.stringify({
      pid: 424242,
      cwd: "/some/worktree",
      startedAt: Date.now(),
    }),
  );
  const { lines, log } = collectLog();
  await assert.rejects(runNode("", { dir, log, maxWaitMs: 0 }), (err) => {
    assert.match(err.message, /gave up after/);
    assert.match(err.message, /pid 424242 in \/some\/worktree/);
    assert.match(err.message, new RegExp(`${SKIP_ENV}=1`));
    return true;
  });
  assert.equal(
    lines.filter((l) => l.includes("holds the gate lease")).length,
    1,
  );
  // The lock was somebody else's; giving up must not remove it.
  assert.ok(existsSync(lockPathOf(dir)));
});

test("a waiter reports progress while it waits", async () => {
  const dir = freshDir();
  mkdirSync(lockPathOf(dir), { recursive: true });
  const { lines, log } = collectLog();
  await assert.rejects(
    runNode("", { dir, log, maxWaitMs: 120, pollMs: 30, progressMs: 0 }),
    /gave up/,
  );
  assert.ok(
    lines.some((l) => l.startsWith("gate-lease: still waiting")),
    lines.join("\n"),
  );
});

test(`${SKIP_ENV}=1 runs without touching the lease`, async () => {
  const dir = freshDir();
  const { lines, log } = collectLog();
  const env = slotEnv(1, { [SKIP_ENV]: "1" });
  assert.equal(await runNode("", { dir, log, env }), 0);
  assert.match(lines.join("\n"), new RegExp(`${SKIP_ENV} is set`));
  assert.ok(!existsSync(lockPathOf(dir)));
});

test("a lease directory that cannot exist degrades to an unleased run", async () => {
  const parent = freshDir();
  const file = join(parent, "a-file");
  writeFileSync(file, "");
  const { lines, log } = collectLog();
  assert.equal(await runNode("", { dir: join(file, "nested"), log }), 0);
  assert.match(
    lines.join("\n"),
    /could not create .*; running without the lease/,
  );
});

/** The pid of a process that has already exited, for a provably dead ticket. */
function deadPid() {
  const { pid } = spawnSync(process.execPath, ["-e", ""]);
  assert.ok(!isAlive(pid));
  return pid;
}

/** Plant a ticket by hand, as a waiter that arrived at `queuedAt` would. */
function plantTicket(dir, { queuedAt, pid, host = hostname(), mtime }) {
  mkdirSync(queueDirOf(dir), { recursive: true });
  const file = join(queueDirOf(dir), ticketName(queuedAt, pid, "planted"));
  writeFileSync(file, JSON.stringify({ pid, host, cwd: "/w", queuedAt }));
  if (mtime !== undefined) utimesSync(file, mtime, mtime);
  return file;
}

test("ticketName: sorts by arrival time, then pid, and names only tickets", () => {
  const names = [
    ticketName(1_000, 99, "aa"),
    ticketName(999, 1, "zz"),
    ticketName(10_000, 5, "aa"),
  ];
  assert.deepEqual([...names].sort(), [names[1], names[0], names[2]]);
  assert.match(names[0], /^0{12}1000-99-aa\.ticket$/);
});

test("describeQueue: nothing at the head, a count behind it", () => {
  assert.equal(describeQueue(0), "");
  assert.equal(describeQueue(1), ", with 1 more gate queued ahead of this one");
  assert.equal(
    describeQueue(3),
    ", with 3 more gates queued ahead of this one",
  );
});

test("isTicketLive: fresh and owned by a live process; stale or dead is not", () => {
  const dir = freshDir();
  const now = Date.now();
  const old = new Date(now - STALE_MS - 1_000);
  assert.equal(isTicketLive(join(dir, "missing.ticket")), false);
  assert.equal(
    isTicketLive(plantTicket(dir, { queuedAt: 1, pid: process.pid })),
    true,
  );
  assert.equal(
    isTicketLive(plantTicket(dir, { queuedAt: 2, pid: deadPid() })),
    false,
    "a same-host ticket whose process is gone is dead at once",
  );
  assert.equal(
    isTicketLive(
      plantTicket(dir, { queuedAt: 3, pid: process.pid, mtime: old }),
    ),
    false,
    "an unrefreshed ticket is dead even if its pid was reused",
  );
  // Another host's pid means nothing here, so only staleness can retire it.
  assert.equal(
    isTicketLive(plantTicket(dir, { queuedAt: 4, pid: deadPid(), host: "x" })),
    true,
  );
  const garbled = join(queueDirOf(dir), ticketName(5, 1, "garbled"));
  writeFileSync(garbled, "not json");
  assert.equal(isTicketLive(garbled), true);
});

test("countAhead: counts only live, earlier tickets and prunes the dead", () => {
  const dir = freshDir();
  const live = plantTicket(dir, { queuedAt: 1_000, pid: process.pid });
  const dead = plantTicket(dir, { queuedAt: 2_000, pid: deadPid() });
  const later = plantTicket(dir, { queuedAt: 9_000, pid: process.pid });
  writeFileSync(join(queueDirOf(dir), "stray.tmp"), "");
  const mine = joinQueue(dir, { now: 5_000 });
  assert.equal(countAhead(dir, mine), 1);
  assert.ok(existsSync(live));
  assert.ok(!existsSync(dead), "the dead ticket ahead was pruned");
  assert.ok(existsSync(later), "a ticket behind is not this waiter's business");
  leaveQueue(mine);
  assert.ok(!existsSync(mine.path));
  assert.equal(countAhead(freshDir(), mine), 0, "no queue directory at all");
});

test("refreshTicket: a ticket a peer pruned comes back under the same name", () => {
  const dir = freshDir();
  const ticket = joinQueue(dir, { now: 1_000 });
  rmSync(ticket.path);
  refreshTicket(ticket);
  assert.ok(existsSync(ticket.path), "the waiter kept its place in line");
  const old = new Date(Date.now() - STALE_MS - 1_000);
  utimesSync(ticket.path, old, old);
  refreshTicket(ticket);
  assert.equal(isTicketLive(ticket.path), true, "and a refresh keeps it fresh");
});

test("waiters take the lease in arrival order, not by who polls first (inspector#2473)", async () => {
  const dir = freshDir();
  const marks = join(dir, "marks.log");
  const body = (label, ms) =>
    `const fs=require("fs");const f=${JSON.stringify(marks)};` +
    `fs.appendFileSync(f,"${label} "+Date.now()+"\\n");` +
    `setTimeout(()=>{},${ms})`;
  const first = runNode(body("a", 400), { dir, log: () => {} });
  await waitFor(() => existsSync(leaseTarget(dir)));
  // `b` arrives first but polls slowly; `c` arrives second and polls fast.
  // Without the queue `c` wins the release nearly every time.
  const second = runNode(body("b", 0), { dir, log: () => {}, pollMs: 300 });
  await waitFor(() => readdirSync(queueDirOf(dir)).length === 1);
  // Both runs share this process's pid, so a `c` ticket stamped in the same
  // millisecond as `b`'s would be ordered by its random suffix alone. Let the
  // clock pass `b`'s arrival first, so the order asserted is the one made.
  const bQueuedAt = Number(readdirSync(queueDirOf(dir))[0].split("-")[0]);
  await waitFor(() => Date.now() > bQueuedAt);
  const late = collectLog();
  const third = runNode(body("c", 0), { dir, log: late.log, pollMs: 5 });
  assert.deepEqual(await Promise.all([first, second, third]), [0, 0, 0]);

  const order = readFileSync(marks, "utf8")
    .trim()
    .split("\n")
    .map((line) => line.split(" ")[0]);
  assert.deepEqual(order, ["a", "b", "c"]);
  assert.match(
    late.lines.find((l) => l.includes("waiting for its turn")),
    /1 (more )?gate queued ahead of this one/,
  );
  assert.deepEqual(
    readdirSync(queueDirOf(dir)),
    [],
    "every ticket was taken back",
  );
});

test("a live waiter ahead holds the line even while the lock is free", async () => {
  const dir = freshDir();
  const ahead = plantTicket(dir, { queuedAt: 1, pid: process.pid });
  const { lines, log } = collectLog();
  await assert.rejects(runNode("", { dir, log, maxWaitMs: 0 }), (err) => {
    assert.match(err.message, /gave up after/);
    // The lock is free, so no holder may be named — only the queue.
    assert.match(
      err.message,
      /the lease is free, but 1 gate queued ahead of this one goes first/,
    );
    assert.doesNotMatch(err.message, /holds the gate lease/);
    return true;
  });
  assert.ok(!existsSync(lockPathOf(dir)), "it never asked for the lock");
  assert.deepEqual(
    readdirSync(queueDirOf(dir)),
    [basename(ahead)],
    "giving up took its own ticket back and left the other alone",
  );
  assert.equal(
    lines.filter((l) => l.includes("waiting for its turn")).length,
    1,
  );
  assert.doesNotMatch(lines.join("\n"), /holds the gate lease/);
});

test("describeWait: names the holder while the lock is held, the queue while it is free", () => {
  const dir = freshDir();
  assert.equal(
    describeWait(dir, 2),
    "the lease is free, but 2 gates queued ahead of this one go first",
  );
  mkdirSync(lockPathOf(dir), { recursive: true });
  writeFileSync(
    leaseTarget(dir),
    JSON.stringify({ pid: 12, cwd: "/w", startedAt: 1_000 }),
  );
  assert.equal(
    describeWait(dir, 0, { now: 96_000 }),
    "pid 12 in /w, running for 1m35s holds the gate lease",
  );
  assert.equal(
    describeWait(dir, 1, { withLockPath: true, now: 96_000 }),
    `pid 12 in /w, running for 1m35s holds the gate lease (${lockPathOf(dir)}), with 1 more gate queued ahead of this one`,
  );
});

test("a dead waiter's ticket does not block the line", async () => {
  const dir = freshDir();
  const crashed = plantTicket(dir, { queuedAt: 1, pid: deadPid() });
  const { lines, log } = collectLog();
  assert.equal(await runNode("", { dir, log, maxWaitMs: 0 }), 0);
  assert.equal(
    lines.filter((l) => l.includes("holds the gate lease")).length,
    0,
    lines.join("\n"),
  );
  assert.ok(!existsSync(crashed));
});

test("a queue that cannot be joined still takes the lease, out of turn", async () => {
  const dir = freshDir();
  writeFileSync(queueDirOf(dir), "a file where the queue should be");
  const { lines, log } = collectLog();
  assert.equal(await runNode("", { dir, log }), 0);
  assert.match(
    lines.join("\n"),
    /could not join the queue at .*; waiting for the lease out of turn/,
  );
  assert.ok(
    lines.some((l) => l.startsWith("gate-lease: released after")),
    "the run was still leased",
  );
});

// --- Lease slots and the Vitest worker share (#5757) ---

/**
 * `process.env` with the slot count set and every lease variable the gate
 * itself may have been run with removed (a skip, a lease directory, a worker
 * cap), unless `extra` sets it: the gate runs these tests, and an inherited
 * `SERVERS_SKIP_GATE_LEASE=1` or slot count would change what they test.
 */
function slotEnv(slots, extra = {}) {
  const env = { ...process.env };
  for (const name of [SKIP_ENV, DIR_ENV, SLOTS_ENV, VITEST_WORKERS_ENV]) {
    delete env[name];
  }
  return { ...env, [SLOTS_ENV]: String(slots), ...extra };
}

/** Plant a live holder's lock (fresh, so not stale) and its record in `slot`. */
function plantHolder(dir, slot, { pid, cwd }) {
  mkdirSync(lockPathOf(dir, slot), { recursive: true });
  writeFileSync(
    leaseTarget(dir, slot),
    JSON.stringify({ pid, cwd, startedAt: 1_000 }),
  );
}

test("parseSlots: unset means one; only a whole number of at least 1 counts", () => {
  for (const [value, expected] of [
    [undefined, 1],
    ["", 1],
    ["1", 1],
    ["3", 3],
    ["12", 12],
    ["0", null],
    ["-2", null],
    ["2.5", null],
    ["two", null],
    [" 2", null],
  ]) {
    assert.equal(parseSlots(value), expected, String(value));
  }
});

test("workerShare/gateEnv: N slots share the cores; one slot or a set cap changes nothing", () => {
  assert.equal(workerShare(3, 18), 6);
  assert.equal(workerShare(4, 18), 4);
  assert.equal(workerShare(3, 2), 1, "never fewer than one worker");
  const base = { PATH: "/bin" };
  assert.deepEqual(gateEnv(base, 1, 18), { env: base, workers: null });
  assert.deepEqual(gateEnv(base, 3, 18), {
    env: { PATH: "/bin", [VITEST_WORKERS_ENV]: "6" },
    workers: 6,
  });
  assert.equal(base[VITEST_WORKERS_ENV], undefined, "the input is not mutated");
  const preset = { [VITEST_WORKERS_ENV]: "2" };
  assert.deepEqual(gateEnv(preset, 3, 18), { env: preset, workers: null });
  assert.equal(
    gateEnv({ [VITEST_WORKERS_ENV]: "" }, 3, 18).workers,
    6,
    "an empty cap is no cap",
  );
});

test("leaseTarget/lockPathOf: slot 0 keeps the single lease's name; others are distinct", () => {
  assert.equal(leaseTarget("/d", 0), leaseTarget("/d"));
  assert.equal(leaseTarget("/d"), join("/d", "local-gate"));
  assert.equal(leaseTarget("/d", 2), join("/d", "local-gate-2"));
  assert.equal(lockPathOf("/d", 2), `${leaseTarget("/d", 2)}.lock`);
});

test("isSlotHeld: a fresh lock is held; a missing or stale one is free", () => {
  const dir = freshDir();
  assert.equal(isSlotHeld(dir, 0), false);
  mkdirSync(lockPathOf(dir, 0));
  mkdirSync(lockPathOf(dir, 2));
  const dead = new Date(Date.now() - STALE_MS - 1_000);
  utimesSync(lockPathOf(dir, 2), dead, dead);
  assert.equal(isSlotHeld(dir, 0), true);
  assert.equal(isSlotHeld(dir, 1), false);
  assert.equal(
    isSlotHeld(dir, 2),
    false,
    "a stale lock is taken over, so free",
  );
});

test("with 2 slots, two runs overlap and a third waits for one of them", async () => {
  const dir = freshDir();
  const marks = join(dir, "marks.log");
  const env = slotEnv(2);
  const body = (label, ms) =>
    `const fs=require("fs");const f=${JSON.stringify(marks)};` +
    `fs.appendFileSync(f,"${label} start "+Date.now()+"\\n");` +
    `setTimeout(()=>fs.appendFileSync(f,"${label} end "+Date.now()+"\\n"),${ms})`;
  const { lines, log } = collectLog();
  const a = runNode(body("a", 600), { dir, log, env });
  await waitFor(() => existsSync(leaseTarget(dir, 0)));
  const b = runNode(body("b", 600), { dir, log, env });
  await waitFor(() => existsSync(leaseTarget(dir, 1)));
  const c = runNode(body("c", 0), { dir, log, env });
  assert.deepEqual(await Promise.all([a, b, c]), [0, 0, 0]);

  const at = Object.fromEntries(
    readFileSync(marks, "utf8")
      .trim()
      .split("\n")
      .map((line) => line.split(" "))
      .map(([label, phase, t]) => [`${label} ${phase}`, Number(t)]),
  );
  assert.ok(at["b start"] < at["a end"], "b ran beside a, not after it");
  assert.ok(
    at["c start"] >= Math.min(at["a end"], at["b end"]),
    "c waited for a slot to free",
  );
  const waiting = lines.find((l) => l.includes("waiting for its turn"));
  assert.match(waiting, /all 2 gate lease slots are held \(pid \d+ in .+; pid/);
  for (const slot of [0, 1]) {
    assert.ok(!existsSync(lockPathOf(dir, slot)), `slot ${slot} released`);
    assert.ok(!existsSync(leaseTarget(dir, slot)), `slot ${slot} record gone`);
  }
});

test("a stale slot is taken over while another slot is held", async () => {
  const dir = freshDir();
  plantHolder(dir, 0, { pid: 424242, cwd: "/live" });
  mkdirSync(lockPathOf(dir, 1));
  const dead = new Date(Date.now() - STALE_MS - 1_000);
  utimesSync(lockPathOf(dir, 1), dead, dead);
  const { lines, log } = collectLog();
  assert.equal(await runNode("", { dir, log, env: slotEnv(2) }), 0);
  assert.doesNotMatch(lines.join("\n"), /waiting for its turn/);
  assert.ok(
    existsSync(lockPathOf(dir, 0)),
    "the live holder's lock is untouched",
  );
  assert.ok(
    !existsSync(lockPathOf(dir, 1)),
    "the taken-over slot was released",
  );
});

test("two waiters never take over the same stale slot together; they end up in different slots", async () => {
  // `proper-lockfile`'s stale takeover is stat, then remove, then mkdir. Two
  // waiters asking at once can both find slot 0 stale, and the second's
  // remove then deletes the lock the first just made, so both run in slot 0
  // and slot 1 stays free for a third. Only the head of the queue may ask.
  for (let round = 0; round < 5; round += 1) {
    const dir = freshDir();
    mkdirSync(lockPathOf(dir, 0));
    const dead = new Date(Date.now() - STALE_MS - 1_000);
    utimesSync(lockPathOf(dir, 0), dead, dead);
    const env = slotEnv(2);
    const hold = "setTimeout(() => {}, 800)";
    // The window made certain: each stale check's `stat` is taken at once,
    // but its answer is held until a second waiter has asked too (or 300 ms
    // have passed, for a waiter that asks alone). Then the first answer goes
    // out, and the second 50 ms later, after the first waiter has removed
    // the stale lock and made its own: the order in which the second
    // waiter's remove deletes a live lock.
    const pending = [];
    const flush = () =>
      pending.splice(0).forEach((answer, i) => setTimeout(answer, i * 50));
    const lateStat = {
      ...nodeFs,
      stat: (p, cb) =>
        nodeFs.stat(p, (err, st) => {
          pending.push(() => cb(err, st));
          if (pending.length >= 2) flush();
          else setTimeout(flush, 300);
        }),
    };
    const opts = { dir, log: () => {}, env, fs: lateStat };
    const runs = [runNode(hold, opts), runNode(hold, opts)];
    await waitFor(
      () => existsSync(leaseTarget(dir, 0)) && existsSync(leaseTarget(dir, 1)),
      3_000,
    );
    assert.deepEqual(await Promise.all(runs), [0, 0]);
  }
});

test("with a slot free, a waiter behind a live ticket still waits its turn", async () => {
  const dir = freshDir();
  plantHolder(dir, 0, { pid: 424242, cwd: "/live" });
  plantTicket(dir, { queuedAt: 1, pid: process.pid });
  await assert.rejects(
    runNode("", { dir, log: () => {}, env: slotEnv(2), maxWaitMs: 0 }),
    /a lease slot is free, but 1 gate queued ahead of this one goes first/,
  );
  assert.ok(
    !existsSync(lockPathOf(dir, 1)),
    "it never asked for the free slot",
  );
});

test("describeWait: with every slot held, it names each holder", () => {
  const dir = freshDir();
  plantHolder(dir, 0, { pid: 1, cwd: "/a" });
  plantHolder(dir, 1, { pid: 2, cwd: "/b" });
  assert.equal(
    describeWait(dir, 1, { slots: 2, now: 96_000, withLockPath: true }),
    `all 2 gate lease slots are held (pid 1 in /a, running for 1m35s (${lockPathOf(dir, 0)}); pid 2 in /b, running for 1m35s (${lockPathOf(dir, 1)})), with 1 more gate queued ahead of this one`,
  );
});

test("the gate's Vitest share reaches the child, and is said once", async () => {
  const dir = freshDir();
  const out = join(dir, "workers");
  const probe = `require("fs").writeFileSync(${JSON.stringify(out)}, String(process.env.${VITEST_WORKERS_ENV}))`;
  const { lines, log } = collectLog();
  assert.equal(
    await runNode(probe, { dir, log, env: slotEnv(3), cpus: 18 }),
    0,
  );
  assert.equal(readFileSync(out, "utf8"), "6");
  assert.equal(
    lines.filter((l) => l.includes(`${VITEST_WORKERS_ENV}`)).length,
    1,
  );
  // A cap the developer set wins, and one slot sets none at all.
  await runNode(probe, {
    dir,
    log: () => {},
    env: slotEnv(3, { [VITEST_WORKERS_ENV]: "2" }),
    cpus: 18,
  });
  assert.equal(readFileSync(out, "utf8"), "2");
  await runNode(probe, { dir, log: () => {}, env: slotEnv(1), cpus: 18 });
  assert.equal(readFileSync(out, "utf8"), "undefined");
});

test(`an invalid ${SLOTS_ENV} is reported and treated as one slot`, async () => {
  const dir = freshDir();
  const { lines, log } = collectLog();
  assert.equal(await runNode("", { dir, log, env: slotEnv("two") }), 0);
  assert.match(
    lines.join("\n"),
    new RegExp(`${SLOTS_ENV}=two is not a whole number of at least 1; using 1`),
  );
  assert.doesNotMatch(lines.join("\n"), new RegExp(VITEST_WORKERS_ENV));
});

test("main: no command is a usage error", async () => {
  const { error } = console;
  const lines = [];
  console.error = (line) => lines.push(line);
  try {
    assert.equal(await main([]), 2);
  } finally {
    console.error = error;
  }
  assert.match(lines.join("\n"), /usage:/);
});

// Ctrl-C and a plain kill are the obvious ones; Ctrl-\ (SIGQUIT) is the one
// that was missed (Copilot), and it matters for the same reason: the child
// is in its own process group, so a signal the wrapper does not handle ends
// the wrapper alone and orphans the gate.
for (const [signal, code] of [
  ["SIGTERM", 143],
  ["SIGQUIT", 131],
]) {
  // POSIX only: Windows has no such signals to send (`kill("SIGQUIT")` throws
  // there) and no process groups; its tree is ended with `taskkill` instead,
  // which nothing here can exercise without a Windows runner.
  const posixOnly = { skip: process.platform === "win32" };
  test(
    `${signal} to the wrapper stops the whole tree, releases the lease and exits ${code}`,
    posixOnly,
    async () => {
      const dir = freshDir();
      const pidFile = join(dir, "grandchild.pid");
      // The gate stand-in: starts a descendant of its own (as `npm run` does,
      // four levels deep), records both pids, then idles forever unless
      // signalled. The descendant is what proves the whole *tree* is stopped —
      // a regression to `child.kill()` or a non-detached spawn would leave it
      // running and fail below.
      const idle =
        `const d = require("child_process").spawn(process.execPath, ["-e", "setInterval(() => {}, 1000)"], { stdio: "ignore" });` +
        `require("fs").writeFileSync(${JSON.stringify(pidFile)}, process.pid + " " + d.pid);` +
        `setInterval(() => {}, 1000)`;
      const wrapper = spawn(
        process.execPath,
        [SCRIPT, process.execPath, "-e", idle],
        {
          env: slotEnv(1, { [DIR_ENV]: dir }),
          stdio: ["ignore", "ignore", "pipe"],
        },
      );
      let stderr = "";
      wrapper.stderr.on("data", (chunk) => (stderr += chunk));
      const exited = new Promise((resolve) =>
        wrapper.once("exit", (code, signal) => resolve({ code, signal })),
      );

      let tree;
      try {
        await waitFor(() => existsSync(pidFile));
        tree = readFileSync(pidFile, "utf8").split(" ").map(Number);
        assert.equal(tree.length, 2);
        for (const pid of tree) assert.ok(isAlive(pid), `pid ${pid} started`);
        assert.ok(existsSync(lockPathOf(dir)), "the wrapper held the lease");
      } finally {
        // On every path — a failed setup assertion included — the wrapper is
        // told to stop, so an idle grandchild can never outlive the suite.
        wrapper.kill(signal);
      }
      const outcome = await exited;
      assert.deepEqual(outcome, { code, signal: null }, stderr);
      for (const pid of tree)
        await waitFor(() => !isAlive(pid)).catch(() => {
          process.kill(pid, "SIGKILL");
          assert.fail(
            `pid ${pid} outlived the wrapper — the tree was not stopped`,
          );
        });
      assert.ok(
        !existsSync(lockPathOf(dir)),
        "the lease was released on the way out",
      );
      assert.match(stderr, new RegExp(`received ${signal}; stopping the gate`));
    },
  );
}
