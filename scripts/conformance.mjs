#!/usr/bin/env node
/**
 * The MCP conformance suite, run against the servers built from this checkout
 * (#5657).
 *
 *   node scripts/conformance.mjs              # every server it covers
 *   node scripts/conformance.mjs everything   # just the named ones
 *   npm run conformance                       # the root entry point (all)
 *
 * Why it exists when every server has a test suite: those suites are written
 * by the people who wrote the servers, so they share their reading of the
 * spec. These are reference servers, and a misreading in one is copied by
 * everyone who builds from it. The conformance suite
 * (modelcontextprotocol/conformance) is an outside reading that can disagree.
 *
 * What it runs, per server and per protocol era:
 *
 *   - **Each era is a requirement set**, `--requirements <revision>`: the
 *     scenarios that revision requires, frozen at its release, run at that
 *     revision's wire. `2025-11-25` is the 2025 era (the stateful initialize
 *     handshake) and `2026-07-28` the stateless era (per-request `_meta`). A
 *     scenario both require runs twice, once on each wire, because passing on
 *     one says nothing about the other. Only required scenarios decide the
 *     exit code; the rest of what runs (an extension such as Tasks, a scenario
 *     the suite marks pending) is printed under "Not scored".
 *   - **Over Streamable HTTP only.** The suite's server mode is a client of a
 *     URL; it cannot launch a stdio server, and it does not speak the
 *     deprecated HTTP+SSE transport. The stdio transport stays covered by the
 *     boot smoke (`smoke-servers.mjs`). Each era gets a freshly started server,
 *     so no state one run leaves behind can decide the other.
 *   - **A pinned suite.** `@modelcontextprotocol/conformance` is an
 *     exact-pinned root devDependency, held by `package-lock.json`'s integrity
 *     hash like every other npm dependency here, so the gate needs no network
 *     and runs the version CI runs. Its 2026-07-28 scenarios ship only under
 *     the `alpha` dist-tag; the SDK watch follows that tag, and a newer
 *     release arrives as an issue to bump the pin and re-baseline.
 *
 * Expected failures are a baseline per server and era,
 * `src/<server>/conformance/<revision>.yml`, in the suite's own format: a
 * listed check may fail; a listed check that passes fails the run as stale,
 * so a fixed failure cannot stay listed; an unlisted failure fails the run.
 * The suite applies that only to the scenarios the requirement set scores;
 * an unscored scenario's failures are printed and never judged, and a listed
 * one that passes is never reported stale. So this script judges every
 * scenario the run reports, scored or not, from the results the suite writes
 * (`auditResults`): an unlisted failure, or a listed check that now passes
 * or whose scenario no longer runs, fails the run here too. Nothing a run
 * prints as failing goes without a record, and no record outlives its
 * failure. On top of the format, it enforces what keeps a baseline honest
 * (`checkBaseline`):
 *
 *   - **Per check, never per scenario** (`<scenario>:<check-id>`). A whole
 *     scenario listed would also excuse its other checks, the wire-schema
 *     validation of every message included.
 *   - **Every entry carries a trailing comment that names an issue** (`#N`),
 *     saying why it fails and where that is tracked. Nothing is skipped
 *     silently, and nothing is excused without a record.
 *
 * A check counts as failing when the suite reports it as a FAILURE or a
 * WARNING (a SHOULD the server does not meet), as the suite's own baseline
 * judgment does. Like the suite, the audit tolerates a listed check that a
 * run did not reach (absent or SKIPPED), because a scenario whose
 * prerequisite failed stops before its later checks.
 *
 * Which servers it runs is `CONFORMANCE` below, by hand: a server joins it
 * with its baselines. In the gate it runs for those of them the change
 * touches (`gate-servers.mjs`); in CI, for all of them (`typescript.yml`).
 *
 * A TypeScript server must already be built, as for the boot smoke (the gate
 * builds before it gets here; on its own, run `npm run build` first).
 */

import { spawn } from "node:child_process";
import {
  existsSync,
  mkdtempSync,
  readFileSync,
  readdirSync,
  rmSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath, pathToFileURL } from "node:url";
import { parse as parseYaml } from "yaml";
import { resolveNodeBin } from "./lib/resolve-node-bin.mjs";
import {
  PORT_ATTEMPTS,
  SERVERS,
  freePort,
  isPortTaken,
  launchSpec,
  stop,
  waitForListen,
} from "./smoke-servers.mjs";

const repoRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);

/** The suite's npm package and the bin it runs. */
export const SUITE_PACKAGE = "@modelcontextprotocol/conformance";
const SUITE_BIN = "conformance";

/** The protocol eras, as the requirement sets that define them. */
export const REVISIONS = ["2025-11-25", "2026-07-28"];

/**
 * The servers the suite runs against, and the transport it reaches each one
 * over. Extending it to the other servers is tracked by the follow-ups to
 * #5657; a server joins with a baseline for each revision.
 */
export const CONFORMANCE = [
  { name: "everything", transport: "streamableHttp" },
];

/** The endpoint every server serves Streamable HTTP on. */
const MCP_PATH = "/mcp";

/** The baseline file of one server and revision, repository-relative. */
export function baselinePath(server, revision) {
  return `src/${server}/conformance/${revision}.yml`;
}

/** One entry: `<scenario>:<check-id>`, both kebab-case ids. */
const ENTRY = /^[a-z0-9][a-z0-9-]*:[a-z0-9][a-z0-9-]*$/;
/** A list item line: the entry, then optionally a comment. */
const ITEM_LINE = /^\s*-\s+(?<entry>[^\s#]+)(?:\s+#\s*(?<comment>.*))?$/;
/** An issue reference in an entry's comment. */
const ISSUE_REF = /#\d+\b/;

/**
 * What is wrong with a baseline file's text, as a list of messages (empty
 * when it is sound). It must parse to `{ server: [<entry>, …] }`, every entry
 * per check, each listed once, each on its own line with a comment naming an
 * issue.
 *
 * @param {string} text
 * @returns {string[]}
 */
export function checkBaseline(text) {
  let doc;
  try {
    doc = parseYaml(text);
  } catch (err) {
    return [`not valid YAML: ${err.message}`];
  }
  if (doc === null || typeof doc !== "object" || Array.isArray(doc))
    return ["must be a mapping with a `server` list"];
  const problems = [];
  const extra = Object.keys(doc).filter((k) => k !== "server");
  if (extra.length > 0)
    problems.push(
      `only \`server\` belongs here, not ${extra.map((k) => `\`${k}\``).join(", ")}`,
    );
  const entries = doc.server ?? [];
  if (!Array.isArray(entries)) return [...problems, "`server` must be a list"];

  // Comments are not in the parsed value, so they are read off the lines; the
  // parsed list is the authority on what the suite will see, and each of its
  // entries must be found on a line of its own.
  const lines = new Map();
  for (const line of text.split("\n")) {
    const match = ITEM_LINE.exec(line);
    if (match) lines.set(match.groups.entry, match.groups.comment ?? "");
  }
  const seen = new Set();
  for (const entry of entries) {
    if (typeof entry !== "string") {
      problems.push(
        `${JSON.stringify(entry)}: not a string (a space after the colon makes a mapping)`,
      );
      continue;
    }
    if (seen.has(entry)) problems.push(`${entry}: listed twice`);
    seen.add(entry);
    if (!ENTRY.test(entry)) {
      problems.push(
        `${entry}: name one check, as \`<scenario>:<check-id>\`; a whole scenario would excuse its other checks too`,
      );
      continue;
    }
    if (!lines.has(entry)) {
      problems.push(`${entry}: put it on a line of its own, as \`- ${entry}\``);
      continue;
    }
    if (!ISSUE_REF.test(lines.get(entry)))
      problems.push(
        `${entry}: give the reason in a trailing comment that names its issue (\`# <reason> (#N)\`)`,
      );
  }
  return problems;
}

/**
 * The entries of a baseline that `checkBaseline` passed.
 *
 * @param {string} text
 * @returns {string[]}
 */
export function baselineEntries(text) {
  return parseYaml(text)?.server ?? [];
}

/** The statuses that make a check a failure a baseline must list. */
const FAILING = new Set(["FAILURE", "WARNING"]);

/**
 * Read the checks the suite wrote, one `server-<scenario>-<timestamp>`
 * directory per scenario, each holding `checks.json`. A scenario directory
 * with no readable `checks.json` (a scenario that threw) is recorded as
 * `null`, which the audit fails: the suite never judges an unscored
 * scenario's exception, so skipping it here would let one pass silently.
 *
 * @param {string} dir the run's `--output-dir`
 * @returns {Map<string, { id: string, status: string }[] | null>} by scenario
 */
export function readResults(dir) {
  const results = new Map();
  if (!existsSync(dir)) return results;
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const match = /^server-(.+)-\d{4}-\d{2}-\d{2}T[\d-]+Z$/.exec(entry.name);
    if (!entry.isDirectory() || !match) continue;
    let checks = null;
    try {
      const parsed = JSON.parse(
        readFileSync(path.join(dir, entry.name, "checks.json"), "utf8"),
      );
      if (Array.isArray(parsed)) checks = parsed;
    } catch {
      // Missing or unreadable: recorded as null, and failed by the audit.
    }
    results.set(match[1], checks);
  }
  return results;
}

/**
 * Judge every scenario a run reported against the baseline, scored or not.
 * A scenario that wrote no checks is a failure no baseline can excuse.
 *
 * @param {Map<string, { id: string, status: string }[] | null>} results by scenario
 * @param {string[]} entries `<scenario>:<check-id>`
 * @returns {{ unexpected: string[], stale: string[] }}
 */
export function auditResults(results, entries) {
  const listed = new Set(entries);
  const unexpected = [];
  for (const [scenario, checks] of results) {
    if (checks === null) {
      unexpected.push(
        `${scenario} (it wrote no checks.json; the scenario threw)`,
      );
      continue;
    }
    for (const check of checks) {
      const key = `${scenario}:${check.id}`;
      if (FAILING.has(check.status) && !listed.has(key))
        unexpected.push(`${key} (${check.status})`);
    }
  }
  const stale = [];
  for (const entry of entries) {
    const [scenario, id] = entry.split(":");
    if (!results.has(scenario)) {
      stale.push(`${entry} (the scenario did not run)`);
      continue;
    }
    const checks = results.get(scenario);
    // Already failed above as a scenario that wrote no checks.
    if (checks === null) continue;
    const statuses = checks.filter((c) => c.id === id).map((c) => c.status);
    // Absent or skipped: not reached, which the suite tolerates too.
    const reached = statuses.filter((st) => st !== "SKIPPED");
    if (reached.length > 0 && !reached.some((st) => FAILING.has(st)))
      stale.push(`${entry} (now ${reached[0]})`);
  }
  return { unexpected: unexpected.sort(), stale };
}

/**
 * The suite's arguments for one run.
 *
 * @param {{ url: string, revision: string, baseline: string, outputDir: string }} run
 * @returns {string[]}
 */
export function suiteArgs({ url, revision, baseline, outputDir }) {
  return [
    "server",
    "--url",
    url,
    "--requirements",
    revision,
    "--expected-failures",
    baseline,
    "--output-dir",
    outputDir,
  ];
}

/**
 * The servers to run, from the names on the command line (all when none).
 *
 * @param {string[]} names
 * @returns {{ targets: typeof CONFORMANCE } | { error: string }}
 */
export function selectTargets(names) {
  if (names.length === 0) return { targets: [...CONFORMANCE] };
  const unknown = names.filter((n) => !CONFORMANCE.some((c) => c.name === n));
  if (unknown.length > 0)
    return {
      error: `no conformance run for ${unknown.join(", ")} (covered: ${CONFORMANCE.map((c) => c.name).join(", ")})`,
    };
  return { targets: CONFORMANCE.filter((c) => names.includes(c.name)) };
}

/** The part of the suite's output worth keeping in a passing run's log. */
export function summaryOf(output) {
  const at = output.indexOf("=== SUMMARY ===");
  return (at === -1 ? output : output.slice(at)).trim();
}

/** Run a command to completion, collecting what it prints. */
function collect(command, args, options) {
  return new Promise((resolve) => {
    let output = "";
    const child = spawn(command, args, {
      ...options,
      stdio: ["ignore", "pipe", "pipe"],
    });
    child.stdout.on("data", (chunk) => (output += chunk));
    child.stderr.on("data", (chunk) => (output += chunk));
    child.once("error", (err) =>
      resolve({ status: null, output: `${output}\n${err.message}` }),
    );
    child.once("close", (status) => resolve({ status, output }));
  });
}

/**
 * Start a server over Streamable HTTP on a free loopback port and resolve
 * with it once it listens; a launch that loses its port is retried on another.
 */
async function startServer(server, transport, dir) {
  const spec = launchSpec(server, transport, { dir, pageUrl: "" });
  if (server.language === "ts" && !existsSync(spec.bin))
    throw new Error(
      `${path.relative(repoRoot, spec.bin)} does not exist — build first (\`npm run build -w src/${server.name}\`).`,
    );
  for (let attempt = 1; ; attempt += 1) {
    const port = await freePort();
    let output = "";
    const child = spawn(spec.command, spec.args, {
      cwd: spec.cwd,
      // HOST is pinned to the loopback address the suite connects to, so a
      // HOST in the developer's environment cannot move the bind.
      env: { ...process.env, PORT: String(port), HOST: "127.0.0.1" },
      stdio: ["ignore", "pipe", "pipe"],
    });
    child.stdout.on("data", (chunk) => (output += chunk));
    child.stderr.on("data", (chunk) => (output += chunk));
    const tail = () => output.trim().split("\n").slice(-15).join("\n");
    try {
      await new Promise((resolve, reject) => {
        child.once("error", reject);
        child.once("spawn", resolve);
      });
      await waitForListen(port, child, tail);
      return {
        child,
        url: `http://127.0.0.1:${port}${MCP_PATH}`,
        tail,
        output: () => output,
      };
    } catch (err) {
      // Give a child that is on its way down a moment to say why.
      if (child.exitCode === null && child.signalCode === null)
        await delay(200);
      await stop(child);
      if (attempt < PORT_ATTEMPTS && isPortTaken(output)) continue;
      throw err;
    }
  }
}

/**
 * Run the suite against one server at one revision. Resolves with the
 * verdict; never rejects. Always stops the server it started.
 *
 * @param {(typeof CONFORMANCE)[number]} target
 * @param {string} revision
 * @param {string} suiteBin
 * @returns {Promise<{ ok: boolean, report: string }>}
 */
export async function runOne(target, revision, suiteBin) {
  const baseline = path.join(repoRoot, baselinePath(target.name, revision));
  if (!existsSync(baseline))
    return {
      ok: false,
      report: `${baselinePath(target.name, revision)} does not exist; every server the suite runs against has a baseline per revision, empty (\`server: []\`) when nothing is expected to fail.`,
    };
  const problems = checkBaseline(readFileSync(baseline, "utf8"));
  if (problems.length > 0)
    return {
      ok: false,
      report: `${baselinePath(target.name, revision)}:\n  ${problems.join("\n  ")}`,
    };

  const server = SERVERS.find((s) => s.name === target.name);
  for (let attempt = 1; ; attempt += 1) {
    const verdict = await runAttempt(server, target, revision, suiteBin);
    if (!verdict.portLost) return verdict;
    if (attempt >= PORT_ATTEMPTS)
      return {
        ok: false,
        report: `the server lost its port to another process ${PORT_ATTEMPTS} times:\n${verdict.report}`,
      };
  }
}

/**
 * One launch and suite run. `portLost` means the server exited during the
 * run because another process held its port: `waitForListen` can reach that
 * other listener before our child fails to bind, and then the suite judged
 * the wrong server, so the attempt is discarded and retried on a fresh port.
 */
async function runAttempt(server, target, revision, suiteBin) {
  const baseline = path.join(repoRoot, baselinePath(target.name, revision));
  const scratch = mkdtempSync(path.join(tmpdir(), "mcp-conformance-"));
  let started;
  try {
    started = await startServer(server, target.transport, scratch);
    const { status, output } = await collect(
      process.execPath,
      [
        suiteBin,
        ...suiteArgs({
          url: started.url,
          revision,
          baseline,
          outputDir: path.join(scratch, "results"),
        }),
      ],
      { cwd: scratch },
    );
    // A server that is gone was not what the suite talked to, or not all of
    // the time: its verdict is no verdict.
    if (started.child.exitCode !== null || started.child.signalCode !== null)
      return {
        ok: false,
        portLost: isPortTaken(started.output()),
        report: `the server exited during the run (${started.child.exitCode ?? started.child.signalCode})\n--- server output ---\n${started.tail()}`,
      };
    const { unexpected, stale } = auditResults(
      readResults(path.join(scratch, "results")),
      baselineEntries(readFileSync(baseline, "utf8")),
    );
    const audit = [
      ...(unexpected.length > 0
        ? [
            `Failing, and not in ${baselinePath(target.name, revision)}:`,
            ...unexpected.map((e) => `  ✗ ${e}`),
          ]
        : []),
      ...(stale.length > 0
        ? [
            `In ${baselinePath(target.name, revision)}, but not failing (remove the entry):`,
            ...stale.map((e) => `  ✗ ${e}`),
          ]
        : []),
    ].join("\n");
    if (status === 0 && audit === "")
      return { ok: true, report: summaryOf(output) };
    const tail = started.tail();
    return {
      ok: false,
      report: [
        status === 0 ? summaryOf(output) : output.trim(),
        audit && `\n[conformance] every scenario, scored or not:\n${audit}`,
        tail && `--- server output ---\n${tail}`,
      ]
        .filter(Boolean)
        .join("\n"),
    };
  } catch (err) {
    return { ok: false, report: `${err?.message ?? err}` };
  } finally {
    if (started) await stop(started.child);
    rmSync(scratch, { recursive: true, force: true });
  }
}

/**
 * @param {string[]} [argv]
 * @returns {Promise<number>} the exit code
 */
export async function main(argv = process.argv.slice(2)) {
  const flags = argv.filter((a) => a.startsWith("-"));
  if (flags.length > 0) {
    console.error(`[conformance] unknown option(s): ${flags.join(" ")}`);
    return 2;
  }
  const selected = selectTargets(argv);
  if ("error" in selected) {
    console.error(`[conformance] ${selected.error}`);
    return 2;
  }
  let suiteBin;
  try {
    suiteBin = resolveNodeBin(SUITE_PACKAGE, SUITE_BIN, repoRoot);
  } catch (err) {
    console.error(
      `[conformance] ${SUITE_PACKAGE} is not installed (run \`npm install\`): ${err.message}`,
    );
    return 2;
  }

  const failed = [];
  for (const target of selected.targets) {
    for (const revision of REVISIONS) {
      const label = `${target.name} ${target.transport} ${revision}`;
      console.log(`\n[conformance] ${label}`);
      const { ok, report } = await runOne(target, revision, suiteBin);
      console.log(report);
      console.log(`[conformance] ${label}: ${ok ? "passed" : "FAILED"}`);
      if (!ok) failed.push(label);
    }
  }
  if (failed.length > 0) {
    console.error(`\n[conformance] failed: ${failed.join("; ")}`);
    return 1;
  }
  console.log("\n[conformance] every run passed");
  return 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href)
  process.exitCode = await main();
