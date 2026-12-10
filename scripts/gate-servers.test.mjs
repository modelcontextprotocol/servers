// Tests for the gate's per-server stages (#5759): which commands a scope
// runs, that each suite runs once (under coverage) in the full gate, that the
// draft gate runs no coverage, smoke or conformance suite, and that the scope and its reason are
// printed before anything runs. Commands are faked; nothing is spawned.
// Run via `npm run test:scripts`.

import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { gatePlan, main, parseArgs } from "./gate-servers.mjs";
import { SERVERS } from "./lib/interface-diff-servers.mjs";

const only = (...names) => ({
  servers: SERVERS.filter((s) => names.includes(s.name)),
});
const every = { servers: SERVERS };
const commands = (plan) => plan.map((s) => s.argv.join(" "));

describe("gatePlan", () => {
  it("runs a TypeScript server's checks, then its suite once under coverage, then the smoke", () => {
    assert.deepEqual(commands(gatePlan(only("memory"))), [
      "npm run check -w src/memory",
      "npm run coverage -w src/memory",
      "npm run smoke -- memory",
    ]);
  });

  it("runs a Python server's chain without pytest, then pytest under coverage", () => {
    assert.deepEqual(commands(gatePlan(only("time"))), [
      "npm run validate:py -- --no-pytest time",
      "npm run coverage:py -- time",
      "npm run smoke -- time",
    ]);
  });

  it("covers every server in the full scope, and runs no plain test pass", () => {
    const plan = commands(gatePlan(every));
    assert.deepEqual(plan, [
      "npm run check -w src/everything -w src/filesystem -w src/memory -w src/sequentialthinking",
      "npm run coverage -w src/everything -w src/filesystem -w src/memory -w src/sequentialthinking",
      "npm run validate:py -- --no-pytest fetch git time",
      "npm run coverage:py -- fetch git time",
      "npm run smoke -- everything filesystem memory sequentialthinking fetch git time",
      "npm run conformance -- everything",
    ]);
    // `validate` (TS) ends in `npm run test`, and plain `validate:py` runs
    // pytest: neither may sit beside a coverage run of the same suite.
    assert.ok(!plan.some((c) => /npm run validate(?: |$)/.test(c)));
    assert.ok(!plan.some((c) => /validate:py -- (?!--no-pytest)/.test(c)));
  });

  it("runs the conformance suite after the smoke, for a server it covers (#5657)", () => {
    assert.deepEqual(commands(gatePlan(only("everything", "memory"))), [
      "npm run check -w src/everything -w src/memory",
      "npm run coverage -w src/everything -w src/memory",
      "npm run smoke -- everything memory",
      "npm run conformance -- everything",
    ]);
    assert.ok(
      !commands(gatePlan(only("everything"), { draft: true })).some((c) =>
        c.includes("conformance"),
      ),
    );
  });

  it("runs only each touched server's validate in the draft gate", () => {
    assert.deepEqual(
      commands(gatePlan(only("memory", "git"), { draft: true })),
      ["npm run validate -w src/memory", "npm run validate:py -- git"],
    );
  });

  it("leaves out a language with no server in scope", () => {
    assert.deepEqual(
      gatePlan(only("fetch"), { draft: true }).map((s) => s.name),
      ["validate:py"],
    );
    assert.deepEqual(
      gatePlan(only("memory"), { draft: true }).map((s) => s.name),
      ["validate"],
    );
  });
});

describe("parseArgs", () => {
  it("takes --draft and refuses anything else", () => {
    assert.deepEqual(parseArgs([]), { draft: false });
    assert.deepEqual(parseArgs(["--draft"]), { draft: true });
    assert.match(parseArgs(["--all"]).error, /--all/);
    assert.match(parseArgs(["memory"]).error, /memory/);
  });
});

describe("main", () => {
  const fake = (changedFiles, statuses = {}) => {
    const lines = [];
    const ran = [];
    const deps = {
      env: {},
      base: () => "0123456789abcdef0123",
      changes: () => ({ changedFiles }),
      run: (argv) => {
        ran.push(argv.join(" "));
        return statuses[argv[2]] ?? 0;
      },
      log: (line) => lines.push(line),
      now: () => 0,
    };
    return { deps, lines, ran };
  };

  it("prints the servers it chose and why, then runs their plan", () => {
    const { deps, lines, ran } = fake(["src/memory/index.ts"]);
    assert.equal(main([], deps), 0);
    assert.ok(
      lines.includes(
        "[gate] servers: memory — every changed file is under `src/memory/`",
      ),
      lines.join("\n"),
    );
    assert.deepEqual(ran, commands(gatePlan(only("memory"))));
  });

  it("says when it gates every server", () => {
    const { deps, lines } = fake(["package.json"]);
    assert.equal(main([], deps), 0);
    assert.ok(
      lines.some((l) =>
        l.startsWith(
          "[gate] servers: every server — `package.json` is outside",
        ),
      ),
    );
  });

  it("stops at the first failing step and returns its status", () => {
    const { deps, ran, lines } = fake(["src/memory/index.ts"], { coverage: 3 });
    assert.equal(main([], deps), 3);
    assert.deepEqual(ran, [
      "npm run check -w src/memory",
      "npm run coverage -w src/memory",
    ]);
    assert.ok(lines.some((l) => /coverage FAILED \(exit 3/.test(l)));
  });

  it("scopes against GATE_BASE when it is set", () => {
    const { deps, lines } = fake(["src/memory/index.ts"]);
    let asked;
    deps.env = { GATE_BASE: "my-parent" };
    deps.base = (ref, env) => {
      asked = ref ?? env.GATE_BASE;
      return "fedcba9876543210";
    };
    assert.equal(main([], deps), 0);
    assert.equal(asked, "my-parent");
    assert.ok(lines.some((l) => l.includes("(GATE_BASE=my-parent)")));
  });

  it("runs the draft plan with --draft", () => {
    const { deps, ran } = fake(["src/memory/index.ts"]);
    assert.equal(main(["--draft"], deps), 0);
    assert.deepEqual(ran, ["npm run validate -w src/memory"]);
  });

  it("exits 2 when the base cannot be resolved, running nothing", (t) => {
    t.mock.method(console, "error", () => {});
    const { deps, ran } = fake([]);
    deps.base = () => {
      throw new Error("origin/v2/main is not available");
    };
    assert.equal(main([], deps), 2);
    assert.deepEqual(ran, []);
  });

  it("exits 2 on an unknown argument, running nothing", (t) => {
    t.mock.method(console, "error", () => {});
    const { deps, ran } = fake([]);
    assert.equal(main(["--al"], deps), 2);
    assert.deepEqual(ran, []);
  });
});
