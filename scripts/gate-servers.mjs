#!/usr/bin/env node
/**
 * The pre-push gate's per-server stages, run once for the servers a change
 * touches (#5759).
 *
 *   node scripts/gate-servers.mjs            # a stage of `npm run local:gate`
 *   node scripts/gate-servers.mjs --draft    # a stage of `npm run local:gate:draft`
 *   GATE_BASE=<ref> npm run local:gate       # scope against <ref>, not origin/v2/main
 *
 * Two things the gate used to do that this replaces:
 *
 *   - It ran every test suite twice: each TypeScript workspace's `validate`
 *     ends in `vitest run`, and the gate then ran `vitest run --coverage` over
 *     the same suites; likewise `pytest` in `validate:py` and `pytest --cov`
 *     in `coverage:py`. A coverage run executes the same tests and fails on any
 *     test failure, so the plain pass caught nothing more. Here each suite runs
 *     once, under coverage: the workspace `check` (its `validate` without the
 *     tests) and then `coverage`; `validate:py --no-pytest` and then
 *     `coverage:py`.
 *   - It ran all seven servers whatever changed. The scope is decided by
 *     `lib/gate-scope.mjs` from the files changed since the merge base with
 *     `origin/v2/main` (or `GATE_BASE`: a stacked branch's base, say), and the
 *     decision and its reason are printed before anything runs.
 *
 * After the smoke, the MCP conformance suite runs against each server in
 * scope that it covers (`conformance.mjs`, #5657), in both protocol eras.
 *
 * `--draft` is the lighter gate a push to a draft pull request needs: the
 * touched servers' full `validate` (format, lint, typecheck, build, tests)
 * and `validate:py`, with no coverage and no smoke. Marking the PR ready for
 * review needs a full `npm run local:gate` first (AGENTS.md, **Before
 * pushing**).
 *
 * Each step is an `npm run` of a root or workspace script, never the script's
 * body copied here, so a step and its CI job cannot drift. The steps run in
 * order and stop at the first failure, as the `&&` chain they replace did.
 */
import { spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { CONFORMANCE } from "./conformance.mjs";
import { changesSince, resolveBase } from "./interface-diff.mjs";
import { chooseScope } from "./lib/gate-scope.mjs";
import { winShellArgs } from "./lib/win-shell-args.mjs";

const repoRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);

/**
 * The commands a scope needs, in the order they run.
 *
 * @param {{ servers: { name: string, language: string }[] }} scope
 * @param {{ draft?: boolean }} [options]
 * @returns {{ name: string, argv: string[] }[]}
 */
export function gatePlan(scope, { draft = false } = {}) {
  const names = (language) =>
    scope.servers.filter((s) => s.language === language).map((s) => s.name);
  const ts = names("ts");
  const py = names("py");
  const workspaces = ts.flatMap((name) => ["-w", `src/${name}`]);
  const npm = (...args) => ["npm", "run", ...args];
  const steps = [];

  if (draft) {
    if (ts.length > 0)
      steps.push({ name: "validate", argv: npm("validate", ...workspaces) });
    if (py.length > 0)
      steps.push({
        name: "validate:py",
        argv: npm("validate:py", "--", ...py),
      });
    return steps;
  }

  if (ts.length > 0) {
    steps.push({ name: "check", argv: npm("check", ...workspaces) });
    steps.push({ name: "coverage", argv: npm("coverage", ...workspaces) });
  }
  if (py.length > 0) {
    steps.push({
      name: "validate:py",
      argv: npm("validate:py", "--", "--no-pytest", ...py),
    });
    steps.push({ name: "coverage:py", argv: npm("coverage:py", "--", ...py) });
  }
  if (scope.servers.length > 0)
    steps.push({
      name: "smoke",
      argv: npm("smoke", "--", ...scope.servers.map((s) => s.name)),
    });
  const conformance = scope.servers
    .map((s) => s.name)
    .filter((name) => CONFORMANCE.some((c) => c.name === name));
  if (conformance.length > 0)
    steps.push({
      name: "conformance",
      argv: npm("conformance", "--", ...conformance),
    });
  return steps;
}

/** Spawn one step with the terminal attached; its exit status, or 1. */
function runStep(argv) {
  const [command, ...args] = argv;
  // npm is a `.cmd` shim on Windows, which only a shell can start.
  const shell = process.platform === "win32";
  const res = spawnSync(command, shell ? winShellArgs(args) : args, {
    cwd: repoRoot,
    stdio: "inherit",
    shell,
  });
  if (res.error) {
    console.error(`[gate] ${command}: ${res.error.message}`);
    return 1;
  }
  return res.status ?? 1;
}

/** Parse the command line: `--draft`, and nothing else. */
export function parseArgs(argv) {
  const unknown = argv.filter((a) => a !== "--draft");
  if (unknown.length > 0)
    return { error: `unknown argument(s): ${unknown.join(" ")}` };
  return { draft: argv.includes("--draft") };
}

/**
 * @param {string[]} [argv]
 * @param {{
 *   env?: Record<string, string | undefined>,
 *   changes?: (base: string) => { changedFiles: string[] },
 *   base?: (ref: string | null, env: Record<string, string | undefined>) => string,
 *   run?: (argv: string[]) => number,
 *   log?: (line: string) => void,
 *   now?: () => number,
 * }} [deps]
 * @returns {number} the exit code
 */
export function main(argv = process.argv.slice(2), deps = {}) {
  const {
    env = process.env,
    changes = changesSince,
    base = resolveBase,
    run = runStep,
    log = console.log,
    now = Date.now,
  } = deps;

  const opts = parseArgs(argv);
  if ("error" in opts) {
    console.error(`[gate] ${opts.error}`);
    return 2;
  }

  let scope;
  let sha;
  try {
    sha = base(null, env);
    scope = chooseScope(changes(sha).changedFiles);
  } catch (err) {
    console.error(
      `[gate] could not decide which servers to gate: ${err.message}`,
    );
    return 2;
  }

  const label = scope.all
    ? "every server"
    : scope.servers.map((s) => s.name).join(", ");
  log(
    `[gate] base ${sha.slice(0, 12)}${env.GATE_BASE ? ` (GATE_BASE=${env.GATE_BASE})` : ""}`,
  );
  log(`[gate] servers: ${label} — ${scope.reason}`);

  for (const step of gatePlan(scope, opts)) {
    log(`\n[gate] ${step.name}: ${step.argv.join(" ")}`);
    const started = now();
    const status = run(step.argv);
    const seconds = Math.round((now() - started) / 1000);
    if (status !== 0) {
      log(`[gate] ${step.name} FAILED (exit ${status}, ${seconds}s)`);
      return status;
    }
    log(`[gate] ${step.name} passed (${seconds}s)`);
  }
  return 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href)
  process.exitCode = main();
