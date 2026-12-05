// Tests for the gate's server scope (#5759): a change confined to server
// directories gates those servers only, anything else gates every server, and
// the reason printed says which rule decided. Run via `npm run test:scripts`.

import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { SERVERS } from "./interface-diff-servers.mjs";
import { chooseScope, isChangeset } from "./gate-scope.mjs";

const names = (scope) => scope.servers.map((s) => s.name);

describe("chooseScope", () => {
  it("gates only the server a change is confined to", () => {
    const scope = chooseScope([
      "src/memory/index.ts",
      "src/memory/__tests__/knowledge-graph.test.ts",
    ]);
    assert.equal(scope.all, false);
    assert.deepEqual(names(scope), ["memory"]);
    assert.match(scope.reason, /`src\/memory\/`/);
  });

  it("gates each touched server, in table order, across languages", () => {
    const scope = chooseScope(["src/time/x.py", "src/memory/index.ts"]);
    assert.deepEqual(names(scope), ["memory", "time"]);
    assert.deepEqual(
      scope.servers.map((s) => s.language),
      ["ts", "py"],
    );
  });

  it("does not let a changeset widen the scope", () => {
    const scope = chooseScope([
      "src/memory/index.ts",
      ".changeset/brave-owls-sing.md",
    ]);
    assert.deepEqual(names(scope), ["memory"]);
    assert.match(scope.reason, /changeset/);
  });

  for (const wide of [
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "eslint.config.js",
    ".prettierrc",
    "scripts/smoke-servers.mjs",
    ".github/workflows/typescript.yml",
    ".changeset/config.json",
    ".changeset/README.md",
    "AGENTS.md",
    ".claude/skills/testing/SKILL.md",
    "docs/quality-gate.md",
    "README.md",
  ])
    it(`gates every server when \`${wide}\` changes`, () => {
      const scope = chooseScope(["src/memory/index.ts", wide]);
      assert.equal(scope.all, true);
      assert.deepEqual(
        names(scope),
        SERVERS.map((s) => s.name),
      );
      assert.match(scope.reason, /outside every server directory/);
      assert.ok(scope.reason.includes(`\`${wide}\``));
    });

  it("does not mistake a sibling directory for a server's", () => {
    // `src/memory-next/` is not `src/memory/`.
    const scope = chooseScope(["src/memory-next/index.ts"]);
    assert.equal(scope.all, true);
  });

  it("names at most three wide files in its reason", () => {
    const scope = chooseScope(["a", "b", "c", "d", "e"]);
    assert.match(scope.reason, /`a`, `b`, `c` and 2 more are outside/);
  });

  it("gates every server when nothing changed, rather than nothing", () => {
    const scope = chooseScope([]);
    assert.equal(scope.all, true);
    assert.match(scope.reason, /nothing changed/);
  });

  it("gates every server when only changesets changed", () => {
    const scope = chooseScope([".changeset/brave-owls-sing.md"]);
    assert.equal(scope.all, true);
    assert.match(scope.reason, /no server directory changed/);
  });

  it("reports `all` when every server is touched by name", () => {
    const scope = chooseScope(SERVERS.map((s) => `src/${s.name}/README.md`));
    assert.equal(scope.all, true);
    assert.equal(scope.servers.length, SERVERS.length);
  });
});

describe("isChangeset", () => {
  it("is a top-level .md under .changeset/, not its README or config", () => {
    assert.equal(isChangeset(".changeset/brave-owls-sing.md"), true);
    assert.equal(isChangeset(".changeset/README.md"), false);
    assert.equal(isChangeset(".changeset/config.json"), false);
    assert.equal(isChangeset(".changeset/nested/x.md"), false);
    assert.equal(isChangeset("docs/x.md"), false);
  });
});
