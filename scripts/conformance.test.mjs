// Tests for the conformance run (#5657): the baseline rules (one check per
// entry, a comment naming an issue on each), the audit that judges every
// scenario a run reports, scored or not, the suite's arguments, the server
// selection, and that the repository's own baselines and pin are sound.
// Nothing is spawned; the run itself is the gate's and CI's.
// Run via `npm run test:scripts`.

import assert from "node:assert/strict";
import {
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import {
  CONFORMANCE,
  REVISIONS,
  SUITE_PACKAGE,
  auditResults,
  baselineEntries,
  baselinePath,
  checkBaseline,
  main,
  readResults,
  selectTargets,
  suiteArgs,
  summaryOf,
} from "./conformance.mjs";
import { SERVERS } from "./smoke-servers.mjs";

const repoRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);

describe("checkBaseline", () => {
  it("accepts per-check entries that each name an issue", () => {
    assert.deepEqual(
      checkBaseline(
        "# header\nserver:\n  - tools-list:tools-list # why (#12)\n  - ping:ping # SHOULD, see #34\n",
      ),
      [],
    );
    assert.deepEqual(checkBaseline("server: []\n"), []);
  });

  it("refuses a whole scenario, which would excuse its other checks", () => {
    const [problem] = checkBaseline("server:\n  - tools-list # why (#12)\n");
    assert.match(problem, /tools-list: name one check/);
  });

  it("refuses an entry with no reason, or a reason that names no issue", () => {
    assert.match(
      checkBaseline("server:\n  - a:b\n")[0],
      /a:b: give the reason/,
    );
    assert.match(
      checkBaseline("server:\n  - a:b # not served\n")[0],
      /a:b: give the reason/,
    );
  });

  it("refuses the mapping a space after the colon makes", () => {
    assert.match(
      checkBaseline("server:\n  - a: b # x (#1)\n")[0],
      /not a string/,
    );
  });

  it("refuses duplicates, other keys, and entries hidden in flow syntax", () => {
    assert.match(
      checkBaseline("server:\n  - a:b # x (#1)\n  - a:b # x (#1)\n").join(),
      /listed twice/,
    );
    assert.match(checkBaseline("server: []\nclient: []\n")[0], /only `server`/);
    assert.match(checkBaseline("server: [a:b]\n")[0], /a line of its own/);
  });

  it("refuses what is not a baseline at all", () => {
    assert.match(checkBaseline("server: [\n")[0], /not valid YAML/);
    assert.match(checkBaseline("- a:b\n")[0], /mapping/);
    assert.match(checkBaseline("server: a:b\n")[0], /must be a list/);
  });
});

describe("auditResults", () => {
  const results = new Map([
    [
      "tools-list",
      [
        { id: "tools-list", status: "SUCCESS" },
        { id: "wire-schema-valid", status: "SUCCESS" },
      ],
    ],
    [
      "tasks-lifecycle",
      [
        { id: "tasks-sync-tool-call", status: "FAILURE" },
        { id: "tasks-get-status", status: "SKIPPED" },
      ],
    ],
    ["server-stateless", [{ id: "list-changed", status: "WARNING" }]],
  ]);

  it("is clean when every failure is listed and every entry still fails", () => {
    assert.deepEqual(
      auditResults(results, [
        "tasks-lifecycle:tasks-sync-tool-call",
        "server-stateless:list-changed",
        // Not reached: the scenario stopped before it, as the suite tolerates.
        "tasks-lifecycle:tasks-get-status",
        "tasks-lifecycle:never-reported",
      ]),
      { unexpected: [], stale: [] },
    );
  });

  it("fails an unlisted failure or warning, scored or not", () => {
    assert.deepEqual(auditResults(results, []).unexpected, [
      "server-stateless:list-changed (WARNING)",
      "tasks-lifecycle:tasks-sync-tool-call (FAILURE)",
    ]);
  });

  it("fails a scenario that wrote no checks, listed or not (#5899 review)", () => {
    const threw = new Map([["tasks-lifecycle", null]]);
    assert.deepEqual(auditResults(threw, ["tasks-lifecycle:x"]), {
      unexpected: [
        "tasks-lifecycle (it wrote no checks.json; the scenario threw)",
      ],
      stale: [],
    });
  });

  it("fails an entry that passes, or whose scenario did not run", () => {
    assert.deepEqual(
      auditResults(results, [
        "tasks-lifecycle:tasks-sync-tool-call",
        "server-stateless:list-changed",
        "tools-list:tools-list",
        "gone:check",
      ]).stale,
      [
        "tools-list:tools-list (now SUCCESS)",
        "gone:check (the scenario did not run)",
      ],
    );
  });
});

describe("readResults", () => {
  it("reads each scenario's checks from the directories the suite writes", () => {
    const dir = mkdtempSync(path.join(tmpdir(), "conformance-test-"));
    try {
      const write = (name, checks) => {
        mkdirSync(path.join(dir, name));
        writeFileSync(
          path.join(dir, name, "checks.json"),
          JSON.stringify(checks),
        );
      };
      write("server-tools-list-2026-12-10T05-23-06-081Z", [
        { id: "tools-list", status: "SUCCESS" },
      ]);
      write(
        "server-input-required-result-multi-round-2026-12-10T05-23-12-095Z",
        [{ id: "r1", status: "FAILURE" }],
      );
      // Not a scenario's result directory.
      write("unrelated", [{ id: "x", status: "FAILURE" }]);
      // A scenario that threw before writing its checks, and one whose
      // checks are unreadable: both recorded, as null.
      mkdirSync(path.join(dir, "server-ping-2026-12-10T05-23-06-081Z"));
      mkdirSync(path.join(dir, "server-caching-2026-12-10T05-23-06-081Z"));
      writeFileSync(
        path.join(
          dir,
          "server-caching-2026-12-10T05-23-06-081Z",
          "checks.json",
        ),
        "{",
      );
      const results = readResults(dir);
      assert.deepEqual([...results.keys()].sort(), [
        "caching",
        "input-required-result-multi-round",
        "ping",
        "tools-list",
      ]);
      assert.equal(results.get("ping"), null);
      assert.equal(results.get("caching"), null);
      assert.equal(readResults(path.join(dir, "missing")).size, 0);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});

describe("the run", () => {
  it("runs each revision's requirement set with the baseline and a results directory", () => {
    assert.deepEqual(
      suiteArgs({
        url: "http://127.0.0.1:1/mcp",
        revision: "2026-07-28",
        baseline: "/b.yml",
        outputDir: "/out",
      }),
      [
        "server",
        "--url",
        "http://127.0.0.1:1/mcp",
        "--requirements",
        "2026-07-28",
        "--expected-failures",
        "/b.yml",
        "--output-dir",
        "/out",
      ],
    );
    assert.deepEqual(REVISIONS, ["2025-11-25", "2026-07-28"]);
  });

  it("selects every covered server by default, and refuses one it does not cover", () => {
    assert.deepEqual(selectTargets([]), { targets: CONFORMANCE });
    assert.deepEqual(selectTargets(["everything"]).targets, [
      { name: "everything", transport: "streamableHttp" },
    ]);
    assert.match(
      selectTargets(["memory"]).error,
      /no conformance run for memory/,
    );
  });

  it("keeps the summary of a passing run's output", () => {
    assert.equal(
      summaryOf("Running a\nRunning b\n\n=== SUMMARY ===\n✓ ping\n"),
      "=== SUMMARY ===\n✓ ping",
    );
    assert.equal(summaryOf("no summary\n"), "no summary");
  });

  it("refuses an option or a server it does not cover before running anything", async (t) => {
    t.mock.method(console, "error", () => {});
    assert.equal(await main(["--all"]), 2);
    assert.equal(await main(["memory"]), 2);
  });
});

describe("the repository", () => {
  it("covers only servers the boot smoke launches, over a transport they serve", () => {
    for (const target of CONFORMANCE) {
      const server = SERVERS.find((s) => s.name === target.name);
      assert.ok(server, target.name);
      assert.ok(server.transports.includes(target.transport), target.name);
    }
  });

  for (const target of CONFORMANCE)
    for (const revision of REVISIONS)
      it(`has a sound baseline at ${baselinePath(target.name, revision)}`, () => {
        const text = readFileSync(
          path.join(repoRoot, baselinePath(target.name, revision)),
          "utf8",
        );
        assert.deepEqual(checkBaseline(text), []);
        assert.ok(Array.isArray(baselineEntries(text)));
      });

  it("pins the suite to one exact version at the root", () => {
    const { devDependencies } = JSON.parse(
      readFileSync(path.join(repoRoot, "package.json"), "utf8"),
    );
    assert.match(devDependencies[SUITE_PACKAGE], /^\d+\.\d+\.\d+(-[\w.]+)?$/);
  });
});
