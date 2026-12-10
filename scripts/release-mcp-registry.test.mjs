// Regression tests for `release.yml`'s `publish-mcp-registry` job (#3047).
//
// The job lists each server in the official MCP Registry after its package is
// published. It holds an OIDC credential and has no checkout, so, as with the
// dist-tag choice (release-dist-tag.test.mjs), what decides which entries are
// published is shell inside the workflow file, and it runs only when a Release
// is published. These tests read the steps out of the workflow and run THAT
// text, with `curl` and `mcp-publisher` replaced by stubs: nothing here
// reaches the registry or authenticates to it.
//
// They pin what must not regress silently:
//   - an entry the registry already lists is skipped, and no token is asked
//     for when nothing is missing;
//   - an answer that is neither 200 nor 404 fails that entry without
//     publishing it, and without stopping the others;
//   - one refused entry does not stop the rest, and fails the job;
//   - a package version npm or PyPI does not serve yet is waited for, and a
//     refusal saying the registry cannot see it is retried, within one
//     bounded budget; any other refusal is never retried (#5828);
//   - an empty or malformed job output registers nothing;
//   - the job's shape: the credential, the environment, its place after the
//     package publish legs, no action and no checkout, and a publisher binary
//     pinned by version and checksum, verified before it is unpacked.
//
// The steps' shell is bash, so those tests are skipped where there is none.
// Run via `npm run test:scripts`.

import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { parse } from "yaml";
import { registryEntries } from "./mcp-registry-entries.mjs";

const repoRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);

const WRITE_STEP = "Write the entries the released commit declares";
const PUBLISH_STEP = "Publish each entry the registry does not have";
const DOWNLOAD_STEP = "Download the pinned mcp-publisher";

function workflow() {
  return parse(
    readFileSync(
      path.join(repoRoot, ".github", "workflows", "release.yml"),
      "utf8",
    ),
  );
}

/** The `publish-mcp-registry` job, as the workflow file declares it. */
function registryJob() {
  const job = workflow().jobs["publish-mcp-registry"];
  assert.ok(job, "release.yml has no publish-mcp-registry job");
  return job;
}

function step(name) {
  const found = registryJob().steps.find((s) => s.name === name);
  assert.ok(found, `publish-mcp-registry has no \`${name}\` step`);
  return found;
}

const hasBash =
  process.platform !== "win32" &&
  spawnSync("bash", ["-c", "exit 0"]).status === 0;

const A = "io.github.modelcontextprotocol/server-a";
const B = "io.github.modelcontextprotocol/server-b";
const C = "io.github.modelcontextprotocol/server-c";

/** Three entries, in the shape `detect-packages` hands over. */
function threeEntries() {
  return {
    a: { name: A, version: "1.0.0", packages: [] },
    b: { name: B, version: "2026.1.2", packages: [] },
    c: { name: C, version: "3.0.0", packages: [] },
  };
}

const NPM_A = "https://registry.npmjs.org/@scope%2Fserver-a/1.0.0";
const PYPI_B = "https://pypi.org/pypi/server-b/2026.1.2/json";

/** The same three entries, `a` on npm and `b` on PyPI, as real ones are. */
function entriesWithPackages() {
  const entries = threeEntries();
  entries.a.packages = [
    { registryType: "npm", identifier: "@scope/server-a", version: "1.0.0" },
  ];
  entries.b.packages = [
    { registryType: "pypi", identifier: "server-b", version: "2026.1.2" },
  ];
  return entries;
}

/** The refusal the MCP Registry gives while npm or PyPI lags (#5828). */
const lagRefusal = (dir) =>
  dir === "b"
    ? "Error: publish failed: registry validation failed for package 0 (server-b): PyPI package 'server-b' exists, but version '2026.1.2' was not found (status: 404). A newly published release can take a moment to appear on PyPI. Wait and retry, or publish version '2026.1.2' before registering it"
    : "Error: publish failed: registry validation failed for package 0 (@scope/server-a): NPM package '@scope/server-a' exists, but version '1.0.0' was not found (status: 404). A newly published release can take a moment to appear on the registry. Wait and retry, or publish version '1.0.0' before registering it";

/**
 * Run the write step and then the publish step in a scratch directory, under
 * the shell GitHub Actions gives a `run` step (`bash -e -o pipefail`).
 *
 * `curl` is a stub that answers each registry lookup from `answers`, keyed by
 * the server's name: an HTTP status to print, or `"fail"` to exit non-zero the
 * way curl does when it cannot connect. A package URL on npm or PyPI answers
 * 404 for its first `unserved[url]` lookups and 200 after. `mcp-publisher` is
 * a stub that logs each call, fails a `publish` of any directory in `refuse`,
 * and refuses the first `lag[dir]` publishes of a directory with the
 * registry's "version not found" refusal. `sleep` is a stub that only logs, so
 * `sleeps` is the waiting the step would have done.
 *
 * @param {object} options
 * @param {string} [options.entries] the `mcp_registry` output, as text
 * @param {Record<string, string>} [options.answers]
 * @param {string[]} [options.refuse]
 * @param {Record<string, number>} [options.unserved]
 * @param {Record<string, number>} [options.lag]
 * @param {number} [options.budget] REGISTRY_WAIT_SECONDS, if set
 * @returns {{ write: number | null, publish: number | null, calls: string[], lookups: string[], sleeps: number[], stdout: string, stderr: string, dir: (file: string) => string | undefined }}
 */
function run({
  entries = JSON.stringify(threeEntries()),
  answers = {},
  refuse = [],
  unserved = {},
  lag = {},
  budget,
} = {}) {
  const dir = mkdtempSync(path.join(tmpdir(), "mcp-registry-job-"));
  try {
    const bin = path.join(dir, "bin");
    mkdirSync(bin);
    const lookups = path.join(dir, "lookups.log");
    const calls = path.join(dir, "calls.log");
    // The URL is curl's last argument. The name in it is `%2F`-encoded.
    const sleeps = path.join(dir, "sleeps.log");
    // A counter per key, so a stub can answer differently on later calls.
    const nth = (key) =>
      `n=$(cat "${dir}/count-${key}" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "${dir}/count-${key}"`;
    const cases = Object.entries(answers)
      .map(([name, answer]) => {
        const pattern = `*/v0/servers/${name.replace("/", "%2F")}/versions/*`;
        return answer === "fail"
          ? `  ${pattern}) printf '000'; exit 7 ;;`
          : `  ${pattern}) printf '${answer}' ;;`;
      })
      .concat(
        Object.entries(unserved).map(
          ([url, times], i) =>
            `  "${url}") ${nth(`url${i}`)}; if [ "$n" -le ${times} ]; then printf '404'; else printf '200'; fi ;;`,
        ),
        [`  https://registry.npmjs.org/*|https://pypi.org/*) printf '200' ;;`],
      )
      .join("\n");
    writeFileSync(
      path.join(bin, "curl"),
      `#!/bin/sh\nfor url; do :; done\necho "$url" >> "${lookups}"\ncase "$url" in\n${cases}\n  *) printf '404' ;;\nesac\n`,
    );
    chmodSync(path.join(bin, "curl"), 0o755);
    writeFileSync(
      path.join(bin, "sleep"),
      `#!/bin/sh\necho "$1" >> "${sleeps}"\n`,
    );
    chmodSync(path.join(bin, "sleep"), 0o755);
    const refused = refuse
      .map((d) => `  "publish entries/${d}/server.json") exit 1 ;;`)
      .concat(
        Object.entries(lag).map(
          ([d, times]) =>
            `  "publish entries/${d}/server.json") ${nth(`lag-${d}`)}; if [ "$n" -le ${times} ]; then echo "${lagRefusal(d)}" >&2; exit 1; fi ;;`,
        ),
      )
      .join("\n");
    writeFileSync(
      path.join(dir, "mcp-publisher"),
      `#!/bin/sh\necho "$*" >> "${calls}"\ncase "$*" in\n${refused}\n  *) exit 0 ;;\nesac\n`,
    );
    chmodSync(path.join(dir, "mcp-publisher"), 0o755);

    const env = {
      ...process.env,
      PATH: `${bin}${path.delimiter}${process.env.PATH}`,
      ENTRIES: entries,
    };
    if (budget === undefined) delete env.REGISTRY_WAIT_SECONDS;
    else env.REGISTRY_WAIT_SECONDS = String(budget);
    const options = { cwd: dir, encoding: "utf8", env };
    const shell = ["-e", "-o", "pipefail", "-c"];
    const write = spawnSync("bash", [...shell, step(WRITE_STEP).run], options);
    const publish =
      write.status === 0
        ? spawnSync("bash", [...shell, step(PUBLISH_STEP).run], options)
        : { status: null, stdout: "", stderr: "" };
    const lines = (file) =>
      existsSync(file)
        ? readFileSync(file, "utf8").split("\n").filter(Boolean)
        : [];
    const files = new Map(
      ["plan.tsv", "packages.tsv", "entries/a/server.json"].map((f) => [
        f,
        existsSync(path.join(dir, f))
          ? readFileSync(path.join(dir, f), "utf8")
          : undefined,
      ]),
    );
    return {
      write: write.status,
      publish: publish.status,
      calls: lines(calls),
      lookups: lines(lookups),
      sleeps: lines(sleeps).map(Number),
      stdout: write.stdout + publish.stdout,
      stderr: write.stderr + publish.stderr,
      dir: (file) => files.get(file),
    };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const bashTest = (name, fn) => test(name, { skip: !hasBash }, fn);

bashTest("write: one server.json per entry, and a plan naming each", () => {
  const result = run();
  assert.equal(result.write, 0, result.stderr);
  assert.equal(
    result.dir("plan.tsv"),
    `a\t${A}\t1.0.0\nb\t${B}\t2026.1.2\nc\t${C}\t3.0.0\n`,
  );
  assert.deepEqual(
    JSON.parse(result.dir("entries/a/server.json")),
    threeEntries().a,
  );
});

bashTest("write: each package's version URL on npm or PyPI, per server", () => {
  const result = run({ entries: JSON.stringify(entriesWithPackages()) });
  assert.equal(result.write, 0, result.stderr);
  assert.equal(result.dir("packages.tsv"), `a\t${NPM_A}\nb\t${PYPI_B}\n`);
  assert.equal(run().dir("packages.tsv"), "");
});

bashTest("write: the entries the repository records pass its checks", () => {
  const { entries, problems } = registryEntries();
  assert.deepEqual(problems, []);
  const result = run({ entries: JSON.stringify(entries) });
  assert.equal(result.write, 0, result.stderr);
  assert.equal(
    result.dir("plan.tsv").trim().split("\n").length,
    Object.keys(entries).length,
  );
});

for (const [name, entries] of [
  ["an empty output", ""],
  ["an output with no entries", "{}"],
  ["an output that is not JSON", "{ nope"],
  [
    "a directory that would leave entries/",
    JSON.stringify({ "../x": { name: A, version: "1.0.0" } }),
  ],
  [
    "a name outside this organization's namespace",
    JSON.stringify({ a: { name: "io.github.someone/else", version: "1.0.0" } }),
  ],
  ["an entry with no name", JSON.stringify({ a: { version: "1.0.0" } })],
  ["an entry with no version", JSON.stringify({ a: { name: A } })],
  [
    "a package on a registry the job cannot wait for",
    JSON.stringify({
      a: {
        name: A,
        version: "1.0.0",
        packages: [{ registryType: "oci", identifier: "x" }],
      },
    }),
  ],
  [
    "a package identifier that would change its URL",
    JSON.stringify({
      a: {
        name: A,
        version: "1.0.0",
        packages: [{ registryType: "npm", identifier: "a/../../b" }],
      },
    }),
  ],
  [
    "a version that would change the lookup URL",
    JSON.stringify({ a: { name: A, version: "1.0.0/../../x" } }),
  ],
])
  bashTest(`write: ${name} registers nothing`, () => {
    const result = run({ entries });
    assert.notEqual(result.write, 0);
    assert.equal(result.publish, null);
    assert.deepEqual(result.calls, []);
    assert.deepEqual(result.lookups, []);
  });

bashTest("publish: every missing entry is published, after one login", () => {
  const result = run();
  assert.equal(result.publish, 0, result.stderr);
  assert.deepEqual(result.calls, [
    "login github-oidc",
    "publish entries/a/server.json",
    "publish entries/b/server.json",
    "publish entries/c/server.json",
  ]);
  assert.deepEqual(result.lookups, [
    "https://registry.modelcontextprotocol.io/v0/servers/io.github.modelcontextprotocol%2Fserver-a/versions/1.0.0",
    "https://registry.modelcontextprotocol.io/v0/servers/io.github.modelcontextprotocol%2Fserver-b/versions/2026.1.2",
    "https://registry.modelcontextprotocol.io/v0/servers/io.github.modelcontextprotocol%2Fserver-c/versions/3.0.0",
  ]);
});

bashTest("publish: an entry the registry already lists is skipped", () => {
  const result = run({ answers: { [B]: "200" } });
  assert.equal(result.publish, 0, result.stderr);
  assert.deepEqual(result.calls, [
    "login github-oidc",
    "publish entries/a/server.json",
    "publish entries/c/server.json",
  ]);
  assert.match(
    result.stdout,
    /server-b@2026\.1\.2 is already in the MCP Registry/,
  );
});

bashTest("publish: with nothing missing, no token is asked for", () => {
  const result = run({ answers: { [A]: "200", [B]: "200", [C]: "200" } });
  assert.equal(result.publish, 0, result.stderr);
  assert.deepEqual(result.calls, []);
});

for (const [name, answer] of [
  ["a server error", "500"],
  ["a rate limit", "429"],
  ["a redirect", "302"],
  ["no answer at all", "fail"],
])
  bashTest(`publish: ${name} fails that entry without publishing it`, () => {
    const result = run({ answers: { [B]: answer } });
    assert.equal(result.publish, 1);
    assert.deepEqual(result.calls, [
      "login github-oidc",
      "publish entries/a/server.json",
      "publish entries/c/server.json",
    ]);
    assert.match(
      result.stdout,
      /::error::Could not tell whether .*server-b@2026\.1\.2 is in the MCP Registry/,
    );
  });

bashTest(
  "publish: unreadable answers and nothing missing still fail, with no login",
  () => {
    const result = run({ answers: { [A]: "200", [B]: "503", [C]: "200" } });
    assert.equal(result.publish, 1);
    assert.deepEqual(result.calls, []);
  },
);

bashTest(
  "publish: one refused entry does not stop the rest, and fails the job",
  () => {
    const result = run({ refuse: ["a"] });
    assert.equal(result.publish, 1);
    assert.deepEqual(result.calls, [
      "login github-oidc",
      "publish entries/a/server.json",
      "publish entries/b/server.json",
      "publish entries/c/server.json",
    ]);
    assert.match(
      result.stdout,
      /::error::The MCP Registry refused the entry for src\/a/,
    );
    assert.match(result.stdout, /Registered src\/b\./);
  },
);

bashTest(
  "publish: a refused entry is not retried, and nothing waits on it",
  () => {
    const result = run({ refuse: ["b"], budget: 600 });
    assert.equal(result.publish, 1);
    assert.equal(
      result.calls.filter((c) => c === "publish entries/b/server.json").length,
      1,
    );
    assert.deepEqual(result.sleeps, []);
  },
);

bashTest(
  "publish: package versions npm and PyPI do not serve yet are waited for first (#5828)",
  () => {
    const result = run({
      entries: JSON.stringify(entriesWithPackages()),
      unserved: { [NPM_A]: 2, [PYPI_B]: 1 },
    });
    assert.equal(result.publish, 0, result.stderr);
    // 10s, then 20s: b is served on the second look, a on the third.
    assert.deepEqual(result.sleeps, [10, 20]);
    assert.deepEqual(
      result.lookups.filter((u) => u === NPM_A || u === PYPI_B),
      [NPM_A, PYPI_B, NPM_A, PYPI_B, NPM_A],
    );
    assert.deepEqual(result.calls, [
      "login github-oidc",
      "publish entries/a/server.json",
      "publish entries/b/server.json",
      "publish entries/c/server.json",
    ]);
  },
);

for (const [registry, dir] of [
  ["npm", "a"],
  ["PyPI", "b"],
])
  bashTest(
    `publish: the registry's "version not found on ${registry}" refusal is retried (#5828)`,
    () => {
      const result = run({
        entries: JSON.stringify(entriesWithPackages()),
        lag: { [dir]: 2 },
      });
      assert.equal(result.publish, 0, result.stderr);
      assert.deepEqual(result.sleeps, [15, 30]);
      // Each retry logs in again first: the registry's token lasts five
      // minutes and the publisher does not refresh it.
      const publish = `publish entries/${dir}/server.json`;
      const others = ["a", "b", "c"]
        .filter((d) => d !== dir)
        .map((d) => `publish entries/${d}/server.json`);
      assert.deepEqual(result.calls, [
        "login github-oidc",
        ...(dir === "b" ? [others[0]] : []),
        publish,
        "login github-oidc",
        publish,
        "login github-oidc",
        publish,
        ...(dir === "b" ? [others[1]] : others),
      ]);
      assert.match(result.stdout, new RegExp(`Registered src/${dir}\\.`));
    },
  );

bashTest(
  "publish: a lag that outlasts the budget fails that entry alone",
  () => {
    const result = run({
      entries: JSON.stringify(entriesWithPackages()),
      lag: { a: 100 },
      budget: 100,
    });
    assert.equal(result.publish, 1);
    // 15 + 30 + 60 would pass 100, so the third retry is never slept.
    assert.deepEqual(result.sleeps, [15, 30]);
    assert.ok(result.sleeps.reduce((x, y) => x + y, 0) <= 100);
    assert.match(
      result.stdout,
      /::error::The MCP Registry still could not see src\/a's package at 1\.0\.0 after waiting 45s/,
    );
    assert.match(result.stdout, /Registered src\/b\./);
    assert.match(result.stdout, /Registered src\/c\./);
  },
);

bashTest(
  "publish: an unserved version does not wait past the budget, and its refusal fails",
  () => {
    const result = run({
      entries: JSON.stringify(entriesWithPackages()),
      unserved: { [NPM_A]: 1000 },
      lag: { a: 1000 },
      budget: 100,
    });
    assert.equal(result.publish, 1);
    // 10 + 20 + 40 = 70 waiting to be served, where the next 60 would pass
    // 100; then one 15s retry of the refusal, where the next 30 would pass it.
    assert.deepEqual(result.sleeps, [10, 20, 40, 15]);
    assert.match(
      result.stdout,
      /::error::The MCP Registry still could not see src\/a's package at 1\.0\.0 after waiting 85s/,
    );
    assert.match(result.stdout, /Registered src\/b\./);
  },
);

test("shape: the job holds the credential and waits for the release environment", () => {
  const job = registryJob();
  assert.deepEqual(job.permissions, { "id-token": "write" });
  assert.equal(job.environment, "release");
  assert.equal(typeof job["timeout-minutes"], "number");
});

test("shape: the publish step's wait budget sits well inside the job's timeout (#5828)", () => {
  const budget = Number(step(PUBLISH_STEP).env.REGISTRY_WAIT_SECONDS);
  assert.ok(Number.isInteger(budget) && budget > 0, "no wait budget is set");
  // Five minutes to spare for the lookups, the downloads and the publishes.
  assert.ok(
    budget + 300 <= registryJob()["timeout-minutes"] * 60,
    `a ${budget}s budget leaves too little of the job's timeout`,
  );
});

test("shape: it runs after both sets of package publish legs, whatever their result", () => {
  const job = registryJob();
  assert.deepEqual([...job.needs].sort(), [
    "detect-packages",
    "publish-npm",
    "publish-pypi",
  ]);
  assert.match(job.if, /!cancelled\(\)/);
  assert.match(job.if, /needs\.detect-packages\.result == 'success'/);
});

test("shape: it runs no action, so no checkout and no dependency install", () => {
  for (const s of registryJob().steps) {
    assert.equal(s.uses, undefined, `step \`${s.name}\` uses an action`);
    assert.doesNotMatch(s.run, /\bnpm (ci|install|i)\b|\bnpx\b|\bpip\b|\buv\b/);
  }
});

test("shape: the entries come from detect-packages, as a job output", () => {
  const detect = workflow().jobs["detect-packages"];
  assert.equal(
    detect.outputs.mcp_registry,
    "${{ steps.registry.outputs.mcp_registry }}",
  );
  const record = detect.steps.find((s) => s.id === "registry");
  assert.ok(record, "detect-packages has no step with id `registry`");
  assert.equal(record.run, "node scripts/mcp-registry-entries.mjs");
  assert.equal(
    step(WRITE_STEP).env.ENTRIES,
    "${{ needs.detect-packages.outputs.mcp_registry }}",
  );
});

test("shape: the publisher is pinned by release and checksum, verified before it is unpacked", () => {
  const job = registryJob();
  assert.match(job.env.MCP_PUBLISHER_VERSION, /^v\d+\.\d+\.\d+$/);
  assert.match(job.env.MCP_PUBLISHER_SHA256, /^[a-f0-9]{64}$/);
  const { run: script } = step(DOWNLOAD_STEP);
  assert.match(
    script,
    /github\.com\/modelcontextprotocol\/registry\/releases\/download\/\$MCP_PUBLISHER_VERSION\//,
  );
  assert.doesNotMatch(script, /releases\/latest/);
  const check = script.indexOf("sha256sum --check --strict");
  const unpack = script.indexOf("tar -xzf");
  assert.ok(check !== -1, "the download step no longer checks the archive");
  assert.ok(
    check < unpack,
    "the archive must be checked before it is unpacked",
  );
  assert.match(script, /\$MCP_PUBLISHER_SHA256 {2}\$ARCHIVE/);
});

test("shape: each npm or PyPI lookup is bounded in time (#5828)", () => {
  const probes = step(PUBLISH_STEP).run.match(/curl [^\n]*"\$url"\)" = 200/g);
  assert.ok(probes?.length, "the publish step no longer probes npm or PyPI");
  for (const probe of probes) {
    assert.match(probe, /--connect-timeout \d+/);
    assert.match(probe, /--max-time \d+/);
  }
  assert.match(
    step(PUBLISH_STEP).run,
    /\$\(\(SECONDS \+ \$1\)\) -le "\$budget"/,
  );
});

test("shape: the download comes first, and the only login is github-oidc", () => {
  const steps = registryJob().steps;
  assert.equal(steps[0].name, DOWNLOAD_STEP);
  const logins = steps.flatMap(
    (s) => s.run.match(/mcp-publisher login \S+/g) ?? [],
  );
  assert.deepEqual(logins, ["mcp-publisher login github-oidc"]);
  for (const s of steps) assert.doesNotMatch(s.run, /secrets\./);
});
