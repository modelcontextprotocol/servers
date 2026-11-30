// Tests for the pure parts of pack-and-verify (#4873): the command line, the
// tarball check and where an installed command lives. The rest of the script
// is `npm pack`, `npm install`, `uv build` and a real server boot, which need
// the network and are exercised by running `npm run pack:verify` itself.
// One test is a guard on the repository as it stands (#5639): each npm
// package's file list, from an offline `npm pack --dry-run`, holds the license
// file its manifest names, with the same text as the root LICENSE. That runs
// in `validate:guards`, so a package that would publish without it fails
// before release rather than at it. Run via `npm run test:scripts`.

import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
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
import {
  LICENSE_PENDING,
  artifactDirProblem,
  consumerEnv,
  installedLaunch,
  isDistribution,
  isTestFile,
  licenseFile,
  main,
  parseArgs,
  tarballProblems,
} from "./pack-and-verify.mjs";
import { SERVERS } from "./smoke-servers.mjs";

const repoRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
);

test("parseArgs separates server names from --out", () => {
  assert.deepEqual(parseArgs([]), { names: [], out: undefined });
  assert.deepEqual(parseArgs(["memory", "--out", "dist-out", "time"]), {
    names: ["memory", "time"],
    out: "dist-out",
  });
});

test("parseArgs rejects --out with no directory, and unknown options", () => {
  assert.throws(() => parseArgs(["--out"]), /needs a directory/);
  assert.throws(() => parseArgs(["--out", "--keep"]), /needs a directory/);
  assert.throws(() => parseArgs(["--keep"]), /unknown option: --keep/);
});

test("a tarball that holds its bin target has no problems", () => {
  const manifest = { name: "@scope/pkg", bin: { cmd: "dist/index.js" } };
  assert.deepEqual(
    tarballProblems(manifest, ["package.json", "README.md", "dist/index.js"]),
    [],
  );
  // `./dist/index.js` and `dist/index.js` are the same file.
  assert.deepEqual(
    tarballProblems({ ...manifest, bin: { cmd: "./dist/index.js" } }, [
      "dist/index.js",
    ]),
    [],
  );
});

test("a bin target missing from the tarball is named", () => {
  const manifest = { name: "@scope/pkg", bin: { cmd: "dist/index.js" } };
  assert.deepEqual(tarballProblems(manifest, ["package.json", "README.md"]), [
    "bin `cmd` points at dist/index.js, which is not in the tarball",
  ]);
});

test("the string form of bin is read, and a missing bin is a problem", () => {
  assert.deepEqual(
    tarballProblems({ name: "@scope/pkg", bin: "cli.js" }, ["package.json"]),
    ["bin `pkg` points at cli.js, which is not in the tarball"],
  );
  assert.deepEqual(tarballProblems({ name: "x" }, ["package.json"]), [
    "package.json declares no `bin`",
  ]);
});

test("a test or test-config file in the tarball is named (#4930)", () => {
  const manifest = { name: "@scope/pkg", bin: { cmd: "dist/index.js" } };
  assert.deepEqual(
    tarballProblems(manifest, [
      "package.json",
      "dist/index.js",
      "dist/__tests__/tools.test.js",
      "dist/vitest.config.js",
    ]),
    [
      "dist/__tests__/tools.test.js is a test file, which a package does not ship",
      "dist/vitest.config.js is a test file, which a package does not ship",
    ],
  );
});

test("a license file the manifest names must be in the tarball (#5639)", () => {
  const manifest = {
    name: "@scope/pkg",
    bin: { cmd: "dist/index.js" },
    license: "SEE LICENSE IN LICENSE",
  };
  assert.deepEqual(tarballProblems(manifest, ["dist/index.js", "LICENSE"]), []);
  assert.deepEqual(tarballProblems(manifest, ["dist/index.js"]), [
    'package.json says "SEE LICENSE IN LICENSE", but LICENSE is not in the tarball',
  ]);
  // An SPDX expression names no file, so there is nothing to look for.
  assert.deepEqual(
    tarballProblems({ ...manifest, license: "MIT" }, ["dist/index.js"]),
    [],
  );
  // A package still waiting on its fix (#5700) is passed meanwhile.
  const [pending] = LICENSE_PENDING;
  assert.deepEqual(
    tarballProblems({ ...manifest, name: pending }, ["dist/index.js"]),
    [],
  );
});

test("licenseFile reads the SEE LICENSE IN form, and only that", () => {
  assert.equal(licenseFile({ license: "SEE LICENSE IN LICENSE" }), "LICENSE");
  assert.equal(
    licenseFile({ license: "SEE LICENSE IN docs/LICENSE.txt" }),
    "docs/LICENSE.txt",
  );
  assert.equal(licenseFile({ license: "Apache-2.0" }), null);
  assert.equal(licenseFile({}), null);
});

test("each npm package ships the root LICENSE its manifest names, unless pending", () => {
  const rootLicense = readFileSync(path.join(repoRoot, "LICENSE"), "utf8");
  const npmServers = SERVERS.filter((s) => s.language === "ts");
  assert.ok(npmServers.length > 0, "no TypeScript servers found");
  const names = new Set();
  for (const server of npmServers) {
    const pkgDir = path.join(repoRoot, "src", server.name);
    const manifest = JSON.parse(
      readFileSync(path.join(pkgDir, "package.json"), "utf8"),
    );
    names.add(manifest.name);
    const file = licenseFile(manifest);
    assert.ok(file, `${manifest.name}: license is not "SEE LICENSE IN <file>"`);
    // What `npm pack` would put in the tarball, read without building it:
    // `--ignore-scripts` skips the `prepare` build, and `--dry-run` writes
    // nothing. The license file does not depend on the build.
    const res = spawnSync(
      "npm",
      ["pack", "--dry-run", "--json", "--ignore-scripts"],
      { cwd: pkgDir, encoding: "utf8", shell: process.platform === "win32" },
    );
    assert.equal(res.status, 0, `npm pack failed in ${pkgDir}: ${res.stderr}`);
    const shipped = JSON.parse(res.stdout)[0].files.some(
      (f) => path.posix.normalize(f.path) === path.posix.normalize(file),
    );
    if (LICENSE_PENDING.has(manifest.name)) {
      assert.ok(
        !shipped,
        `${manifest.name} now ships ${file}: remove it from LICENSE_PENDING`,
      );
      continue;
    }
    assert.ok(shipped, `${manifest.name}: ${file} is not in its tarball`);
    assert.equal(
      readFileSync(path.join(pkgDir, file), "utf8"),
      rootLicense,
      `src/${server.name}/${file} differs from the root LICENSE: copy it again`,
    );
  }
  for (const pending of LICENSE_PENDING)
    assert.ok(
      names.has(pending),
      `LICENSE_PENDING names ${pending}, which is not a package here`,
    );
});

test("isTestFile matches tests, helpers and runner configs, nothing else", () => {
  for (const f of [
    "dist/__tests__/helpers.js",
    "dist/__tests__/server.test.d.ts",
    "dist/tools/echo.test.js",
    "dist/tools/echo.spec.mjs",
    "dist/tools/echo.test.js.map",
    "dist/vitest.config.js",
    "vitest.config.ts",
  ])
    assert.equal(isTestFile(f), true, f);
  for (const f of [
    "dist/index.js",
    "dist/tools/test-helpers.js",
    "dist/tools/get-test.js",
    "dist/docs/testing.md",
    "dist/__tests__.js",
    "README.md",
  ])
    assert.equal(isTestFile(f), false, f);
});

test("installedLaunch runs what each installer put in place", () => {
  const c = path.join("tmp", "consumer");
  const bin = {
    command: "mcp-server-memory",
    packageName: "@modelcontextprotocol/server-memory",
    target: "dist/index.js",
  };
  assert.deepEqual(installedLaunch("ts", c, bin, "linux"), {
    command: path.join(c, "node_modules", ".bin", "mcp-server-memory"),
    args: [],
  });
  assert.deepEqual(
    installedLaunch("py", c, { command: "mcp-server-time" }, "darwin"),
    { command: path.join(c, ".venv", "bin", "mcp-server-time"), args: [] },
  );
  assert.deepEqual(
    installedLaunch("py", c, { command: "mcp-server-time" }, "win32"),
    {
      command: path.join(c, ".venv", "Scripts", "mcp-server-time.exe"),
      args: [],
    },
  );
});

test("installedLaunch hands node the bin file on Windows, not the .cmd shim", () => {
  const c = path.join("tmp", "consumer");
  // A `.cmd` cannot be spawned without a shell, and the HTTP transports are
  // launched without one.
  assert.deepEqual(
    installedLaunch(
      "ts",
      c,
      {
        command: "mcp-server-everything",
        packageName: "@modelcontextprotocol/server-everything",
        target: "dist/index.js",
      },
      "win32",
      "node.exe",
    ),
    {
      command: "node.exe",
      args: [
        path.join(
          c,
          "node_modules",
          "@modelcontextprotocol",
          "server-everything",
          "dist/index.js",
        ),
      ],
    },
  );
});

test("an artifact directory must be absent or empty; nothing is deleted", () => {
  const root = mkdtempSync(path.join(tmpdir(), "pack-out-"));
  try {
    assert.equal(artifactDirProblem(path.join(root, "absent")), null);
    const empty = path.join(root, "empty");
    mkdirSync(empty);
    assert.equal(artifactDirProblem(empty), null);
    const full = path.join(root, "full");
    mkdirSync(full);
    writeFileSync(path.join(full, "index.ts"), "source");
    assert.match(artifactDirProblem(full), /already exists and is not empty/);
    assert.match(
      artifactDirProblem(path.join(full, "index.ts")),
      /is not a directory/,
    );
    // The refusal is the whole behavior: the file is still there.
    assert.equal(existsSync(path.join(full, "index.ts")), true);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("consumerEnv drops what would lend the server code from outside its install", () => {
  const env = consumerEnv({
    PATH: "/usr/bin",
    HOME: "/home/u",
    PYTHONPATH: "/checkout/src",
    VIRTUAL_ENV: "/checkout/.venv",
    NODE_PATH: "/checkout/node_modules",
    NODE_OPTIONS: "--require ./hook.js",
    Pythonpath: "windows-spelling",
    HTTPS_PROXY: "http://proxy",
  });
  assert.deepEqual(env, {
    PATH: "/usr/bin",
    HOME: "/home/u",
    HTTPS_PROXY: "http://proxy",
  });
});

test("only wheels and sdists are distributions", () => {
  assert.equal(
    isDistribution("mcp_server_time-2026.8.1-py3-none-any.whl"),
    true,
  );
  assert.equal(isDistribution("mcp_server_time-2026.8.1.tar.gz"), true);
  assert.equal(isDistribution(".gitignore"), false);
});

test("main rejects an unknown server or option before doing any work", async (t) => {
  const err = t.mock.method(console, "error", () => {});
  assert.equal(await main(["no-such-server"]), 2);
  assert.equal(await main(["--bogus"]), 2);
  assert.match(err.mock.calls[0].arguments[0], /unknown server/);
});
