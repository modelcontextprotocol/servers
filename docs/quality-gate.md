# The quality gate

This is the reference for what is checked before code reaches `v2/main`: the
stages of the pre-push gate, what GitHub CI runs and where, and how the two
relate. The rule itself (run the gate before every push) is in
[`AGENTS.md`](../AGENTS.md#before-pushing). Diagnosing a failing stage is the
`pre-push-gate` skill. This file is the only place the stage list is written
out; everything else points here.

## Two tiers, one set of checks

| Tier          | Command                                                                                                                     | Where                                                                                                                                                                                                                                                                                                                                                                                               | When                          |
| ------------- | --------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------- |
| Inner loop    | `npm run validate -w src/<server>`, `npm run validate:py -- <server>`                                                       | Your machine                                                                                                                                                                                                                                                                                                                                                                                        | While iterating on one server |
| Draft gate    | `npm run local:gate:draft`                                                                                                  | Your machine, under the same lease                                                                                                                                                                                                                                                                                                                                                                  | Before a push to a draft PR   |
| Pre-push gate | `npm run local:gate`                                                                                                        | Your machine, under a lease                                                                                                                                                                                                                                                                                                                                                                         | Before every other push       |
| CI            | `.github/workflows/typescript.yml`, `python.yml`, `mcp-interface-diff.yml`, `image-smoke.yml`; `dco.yml`; `main-source.yml` | GitHub, on every push and pull request (`mcp-interface-diff.yml` diffs, and `image-smoke.yml` builds, only the servers the change touches; a draft PR skips the coverage gates, the boot smoke, the interface diff and the image smoke); `dco.yml` on pull requests only; `main-source.yml` on pull requests into `main` only, and not mirrored by a gate stage, since no local push targets `main` | Before merge                  |

**`npm run local:gate` runs every check CI runs.** CI splits the same checks
into parallel jobs on a fresh install; the gate runs them in sequence on your
checkout, for the servers your change touches ([scope](#which-servers-the-gate-runs)). So a green gate means every check CI applies has already passed on
your machine. It is the strongest predictor of a green CI there is here, though
not a proof: CI runs on Linux, on a fresh `npm ci`, with Node 24 (the oldest
supported) and each Python server's pinned interpreter, and `typescript.yml`'s
`validate` job runs each TypeScript server on Node 24 and 26, one parallel leg
per version. The gate runs on whichever Node you have; use Node 24, the
development version and the floor.

**There are two exceptions.** The first is the Windows legs (#1149): `test-windows` in both
workflows runs each server's test suite (`npm test`, `pytest`) on a
`windows-latest` runner. The gate runs the same suites, but only on your
machine's OS, so a Windows-only failure (a drive letter, a UNC path, a missing
`O_NOFOLLOW`, a locked file) shows up first in CI. When a PR touches
platform-specific code, wait for those legs, not just the gate.

The second is **Source is v2/main** (`main-source.yml`), which runs only on a
pull request into `main` and checks that its head is already on `v2/main`. No
local push targets `main`, so the gate has nothing to check there and no stage
mirrors it.

The inner-loop commands are subsets. They are for speed while working, and are
never a substitute for the gate.

## The stages of `local:gate`

`local:gate` is exactly `node scripts/gate-lease.mjs npm run local:gate:stages`:
the [lease](#the-gate-lease) around the stages, and nothing else. The stages run
in this order, and the first failure stops the run. Stages 4 to 9 are the
**per-server stages**: `scripts/gate-servers.mjs` runs them, once, for the
servers the change touches ([below](#which-servers-the-gate-runs)), and prints
the command and the time of each.

| #   | Stage                              | What it checks                                                                                                                                                                                                                                                                                              | CI counterpart                                                                                                                   |
| --- | ---------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| 1   | `verify:install-fresh`             | Every package in `node_modules` is at the version `package-lock.json` records, and every `package.json` declares what the lockfile says it does                                                                                                                                                             | None needed: CI installs with `npm ci`                                                                                           |
| 2   | `verify:dco`                       | Every commit in `origin/v2/main..HEAD` carries a `Signed-off-by:` trailer matching its author or committer (merge and bot commits exempt)                                                                                                                                                                   | `dco.yml` → **DCO signoff**, over the pull request's `base.sha..head.sha`                                                        |
| 3   | `validate:guards`                  | The root guards, listed [below](#the-root-guards)                                                                                                                                                                                                                                                           | `typescript.yml` → **Root guards**                                                                                               |
| 4   | `check` (per TypeScript server)    | `format:check`, `lint` (`--max-warnings 0`), `typecheck`, `build`: the workspace's `validate` without its tests                                                                                                                                                                                             | `typescript.yml` → **Validate \<server\> (Node \<n\>)** (one leg per server per Node: 24 and 26, in parallel)                    |
| 5   | `coverage` (per TypeScript server) | The test suite, once, under `vitest run --coverage`, failing on any failed test and when any file is below 90% on lines, statements, functions or branches                                                                                                                                                  | `typescript.yml` → **Coverage \<server\>** (one leg each; on a draft, the Node 24 **Validate** leg runs the plain suite instead) |
| 6   | `validate:py -- --no-pytest`       | Per Python server: `uv sync --locked`, `ruff check`, `ruff format --check`, `pyright`, `uv build`                                                                                                                                                                                                           | `python.yml` → **Test \<server\>** (one leg each; on a draft it also runs `pytest`)                                              |
| 7   | `coverage:py`                      | Per Python server: `uv sync --locked`, then the suite, once, under `uv run --frozen pytest --cov --cov-report=term-missing --cov-report=json`; then **every file** in `coverage.json` must reach **90% on lines and 90% on branches**                                                                       | `python.yml` → **Coverage \<server\>** (one leg each)                                                                            |
| 8   | `smoke`                            | Each server boots over each transport it implements and answers one tool call                                                                                                                                                                                                                               | `typescript.yml` → **Boot smoke** (every server)                                                                                 |
| 9   | `conformance`                      | The pinned MCP conformance suite (`@modelcontextprotocol/conformance`) against each server it covers (`everything` so far), over Streamable HTTP, at the `2025-11-25` and `2026-07-28` requirement sets; every failing check must be listed in that server's baseline, and every listed one must still fail | `typescript.yml` → **Conformance suite** (every server it covers)                                                                |
| 10  | `verify:skills:cli`                | `claude plugin validate` on `.claude/skills`, at the pinned CLI version                                                                                                                                                                                                                                     | `typescript.yml` → **Root guards**                                                                                               |
| 11  | `interface-diff`                   | For each server the change touches, its MCP interface (capabilities, tools, prompts, resources, resource templates) in this checkout's build, diffed against the same server built from the base. It fails only when a diff cannot run; a changed interface is reported, not failed                         | `mcp-interface-diff.yml` → **Choose the servers to diff**, then **Diff \<server\>** (one leg each, and a PR comment each)        |
| 12  | `image-smoke`                      | For each server the change touches, its Docker image: it builds, a client lists its tools over `docker run -i`, and `docker stop` ends it without killing it, `memory` leaving no lock file behind                                                                                                          | `image-smoke.yml` → **Choose the images to build**, then **Image \<server\>** (one leg each)                                     |

### Which servers the gate runs

The per-server stages (4 to 9) run for the servers the change touches, decided
by `scripts/lib/gate-scope.mjs` from every file changed since the merge base
with `origin/v2/main`, committed or not (#5759):

- **Every changed file is under `src/<server>/`** for one or more servers:
  those servers only. A pending changeset (`.changeset/<name>.md`) does not
  widen the scope; it describes a server the change already touches.
- **Any other file changed**: every server. That is anything outside a server
  directory: a root manifest or lockfile, `scripts/`, a workflow,
  `.changeset/config.json`, the root TypeScript, lint or format configuration,
  `AGENTS.md`, a skill, a doc. The rule is deliberately "outside a server
  directory" rather than a list of repository-wide files, which would go stale
  silently.
- **No server selected** (nothing changed, as when the gate checks `v2/main`
  itself, or only changesets): every server, rather than nothing.

The gate prints its decision before running anything:

```
[gate] base 002bcceed159
[gate] servers: memory — every changed file is under `src/memory/`
```

`GATE_BASE=<ref> npm run local:gate` scopes against another commit, such as
a stacked branch's parent; stages 11 and 12 read it too, so every stage
compares against the same base. Stages 1 to 3 and 10 are not scoped: they check the
repository, and run every time. Stages 11 and 12 make their own, finer
selection (below), so a change to a root file runs every per-server stage but
diffs and builds only the servers it can reach.

### Each suite runs once

Each test suite runs once per gate, under coverage (#5759). A coverage run
executes the same tests and fails on any failed test, so the plain `vitest run`
and `pytest` passes that used to run before it caught nothing more. Stage 4 is
each workspace's `check` (its `validate` is `check` and then `test`), and
stage 6 is `validate:py` with `--no-pytest`. Outside the gate nothing changes:
`npm test`, `uv run pytest`, `npm run validate -w src/<server>` and
`npm run validate:py -- <server>` still run the plain suite, fast, as the
inner loop.

CI does the same: the **Coverage** legs run each suite instrumented, so the
Node 24 **Validate** leg and the Python **Test** leg leave the tests to them.
The Node 26 leg always runs the suite, and the Windows legs run it on their
own OS.

### Draft pull requests

A draft PR does not need the full gate on every push (#5759):

- **While a PR is a draft**, a push needs `npm run local:gate:draft`:
  `verify:dco`, then the touched servers' full `validate` (format, lint,
  typecheck, build and tests) and `validate:py`, with no coverage, no
  smoke and no conformance suite. It runs under the same lease as `local:gate`.
- **Marking it ready for review** needs a full `npm run local:gate`, exit 0,
  first.
- **After that, every push** needs `npm run local:gate` as usual.

CI follows the same line. In `typescript.yml` and `python.yml`, a `draft` job
looks up whether the pushed branch has an open draft PR; if it does, the
**Coverage** legs, the **Boot smoke** and the **Conformance suite** are
skipped, and the Node 24
**Validate** leg and the Python **Test** legs run the plain suite in their
place. `mcp-interface-diff.yml` and `image-smoke.yml` skip a draft's runs
entirely. Marking the PR ready (`ready_for_review`) runs exactly what was
skipped, and every later push runs everything. A branch with no open PR, a
dispatch, and a failed lookup all count as not a draft.

### Notes on the stages

- **`verify:install-fresh` is first on purpose.** The gate never runs
  `npm ci`, so a checkout whose `node_modules` predates a pulled dependency
  bump would be tested against dependencies CI does not use, and the failure
  would show up later as a test reporting the old dependency's behavior. The
  Python servers need no counterpart: stage 6 begins each server with
  `uv sync --locked`, which brings its environment to its lockfile.
- **`verify:dco` checks the commits you are about to push**, the same rule
  CI's **DCO signoff** job applies to a pull request (`scripts/verify-dco.mjs`
  for both). It needs `origin/v2/main` to exist locally, and on a stacked
  branch it also checks the lower branch's commits
  (`npm run verify:dco -- --base <rev>` checks a range of your choosing). A
  failure names each unsigned commit and the `git rebase --signoff` repair.
- **`coverage` is the TypeScript test suite, instrumented.** It is a separate
  command from `test` and `validate` so the inner loop stays fast, and a
  separate CI job so it gets its own runner. The 90% per-file thresholds are
  set in each server's `vitest.config.ts` (`coverage.thresholds`,
  `perFile: true`), not on the command line, so
  `npm run coverage -w src/<server>` enforces exactly what the gate does.
  Over several servers, npm runs every workspace named even after one fails,
  and exits non-zero if any did, so the failing workspace's report is not
  necessarily the last thing printed.
- **`validate:py` carries on after a failing server**, so one run reports
  every verdict, and exits non-zero if any failed. Within a server it stops
  at the first failing step.
- **`coverage:py` is per file, not a total.** coverage.py's own `fail_under`
  compares the sum across a package, so one well-tested module can carry an
  untested one; `scripts/lib/py-coverage.mjs` reads `coverage.json` and checks
  each file on its own. Lines and branches are the two dimensions coverage.py
  measures (it has no function dimension); a file with no branches counts as
  100% on them. What is measured is each server's `[tool.coverage.run]`
  (`branch = true`, `source` set to its package). Like `validate:py` it carries
  on after a failing server, and its summary names every file and dimension
  below 90. A failing test fails it, before the per-file check is read.
- **`verify:skills:cli` needs the network** when the pinned Claude Code CLI is
  not the one installed: it fetches it with `npx`. `validate:py` needs it too
  when a server's environment is missing or behind its lockfile, since
  `uv sync --locked` then downloads packages (and the pinned interpreter, if
  `uv` does not have it); `coverage:py` begins with the same sync, which is a
  no-op once `validate:py` has run; `interface-diff` needs it for the
  base's `npm ci` and `uv sync`; and `image-smoke` needs it for a build whose
  layers Docker has not cached (base images, `npm ci`, `uv sync`, `apt-get`).
  With warm caches those are the only stages that can fail offline.
- **`smoke` launches what a user launches**: the built `dist/index.js` for a
  TypeScript server, the console script through `uv run --no-sync` for a Python
  one. stdio and Streamable HTTP for all seven; HTTP+SSE as well for
  `everything`. The servers are given nothing outside the machine to talk to
  and none of your files: `fetch` is pointed at a page the smoke serves on the
  loopback interface, and the HTTP transports listen on a free port rather
  than the default 3001. It runs after `check` and `validate:py` because it
  needs the build and each Python server's synced environment; it creates
  neither.
- **`conformance` runs an outside reading of the spec** (#5657): the
  servers' own tests share their authors' reading, and these are reference
  servers. It runs the `@modelcontextprotocol/conformance` CLI, an
  exact-pinned root devDependency (so it needs no network), against each
  server in scope that `CONFORMANCE` in `scripts/conformance.mjs` lists
  (`everything` so far; the others are follow-ups), started from its build
  on a free loopback port. Each protocol era is a requirement set,
  `--requirements 2025-11-25` (the initialize handshake) and
  `--requirements 2026-07-28` (stateless), each against a freshly started
  server. Only Streamable HTTP: the suite cannot launch a stdio server, and
  stdio stays the boot smoke's.
- **`conformance` judges against a baseline, never a skip list.** A server's
  expected failures are `src/<server>/conformance/<revision>.yml`, one
  `<scenario>:<check-id>` per entry (never a whole scenario), each with a
  trailing comment giving the reason and its issue. An unlisted failure or
  SHOULD warning fails the stage, and so does a listed check that now passes
  or whose scenario no longer runs: a fix removes its entry in the same
  change. The suite itself judges only the scenarios a requirement set
  scores, so the script also audits the unscored ones (Tasks, pending
  scenarios) from the results the suite writes. To re-run one server:
  `npm run conformance -- <server>`, after `npm run build -w src/<server>`.
  A new suite version is pinned deliberately, with the baselines updated in
  the same change; the SDK watch files an issue when one is published.
- **`interface-diff` compares against the merge-base with `origin/v2/main`**
  locally (`-- --base <ref>` names another), and against the PR's base, the
  commit before the push, or the previous release's tag in CI. It builds the
  base from an export of that commit under `node_modules/.cache/` and removes
  it afterwards; the head is the build `check` made (and, for a Python
  server, the environment `validate:py` synced). It drives the
  `mcp-server-diff` CLI, an exact-pinned root devDependency, which probes with
  the 2026-07-28 `server/discover` first and falls back to the `initialize`
  handshake, so it covers a server in either era. Its `npm ci` of the base
  needs the network when the npm cache is cold, and it needs
  `origin/v2/main` fetched.
- **`interface-diff` diffs only the servers the change touches** (#5428),
  with the same selection in CI and the gate
  (`scripts/lib/interface-diff-servers.mjs`): a file under `src/<server>/`;
  for a TypeScript server, the root `tsconfig.json` or a `package-lock.json`
  edit that changes a package the server resolves (its dependency tree is
  walked in both lockfiles, so a lockfile rewrite that reaches no server
  selects none); and every server when the diff tooling or the pinned
  `mcp-server-diff` changes. A change that touches no server diffs nothing
  and passes. `-- --server <name>` or `-- --all` diffs servers regardless,
  and `-- --list` prints the selection without diffing.
- **`image-smoke` needs a running Docker daemon, but only when the change
  touches an image** (#5598). It selects as `interface-diff` does
  (`selectImages` in `scripts/image-smoke.mjs`): a file under `src/<server>/`;
  for a TypeScript server, the root `.npmrc` or `tsconfig.json`, which its
  image copies, or a `package-lock.json` edit that changes a package the
  server installs; and every image when the image tooling changes. A change
  that touches none builds nothing and passes with no Docker at all. One that
  does, with no daemon answering, **fails rather than skips**: start Docker
  and re-run. It builds from the working tree, with the command each
  Dockerfile documents (the repository root as the context for a TypeScript
  server, the server's directory for a Python one), under the tag
  `mcp-image-smoke/<server>:local`, which each run reuses. A build with warm
  layers takes a few seconds per image. `-- --server <name>` or `-- --all`
  builds images regardless, and `-- --list` prints the selection without
  building. In CI a manual run of `image-smoke.yml` builds all seven.
- **`image-smoke` asserts a clean stop of every image** (#5611). A container
  Docker has to kill exits 137, and that fails. `everything` and `memory`
  declare `STOPSIGNAL SIGINT` and handle it; `filesystem` and
  `sequentialthinking` handle the default `SIGTERM`; the Python images run
  under `tini`, so the server is not PID 1 and the signal ends it (exit 143).
  For `memory` it also makes a write first and checks that the graph's
  directory holds the graph and nothing else after the stop, so the lock
  #5485 removes on a signal is gone.
- `python.yml` also has a **Build \<server\>** job per server that re-runs
  pyright and `uv build` and uploads the built distribution. It checks nothing
  stage 6 does not.

### The root guards

`npm run validate:guards` is the part of `validate` that no per-server check
covers: the repo-wide tooling and the guards that keep the gate itself honest.

| Guard                            | Fails when                                                                                                                                                                                                                                                                                                |
| -------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `format:check:root`, `lint:root` | A file under `scripts/` or a root config is unformatted or has a lint finding                                                                                                                                                                                                                             |
| `verify:format-coverage`         | A tracked source file is covered by no `format:check` glob                                                                                                                                                                                                                                                |
| `verify:skills`                  | A skill's frontmatter does not parse, declares no invocation mode, lacks eval cases, or the listing exceeds its budget; or a skills gate has come unwired                                                                                                                                                 |
| `verify:typecheck-coverage`      | A tracked TypeScript file lands in no `tsc` program                                                                                                                                                                                                                                                       |
| `verify:dep-lockstep`            | Two workspaces declare different ranges of a shared toolchain package                                                                                                                                                                                                                                     |
| `verify:no-test-retries`         | A test declares a retry (Vitest's `retry`, a pytest rerun plugin or marker)                                                                                                                                                                                                                               |
| `verify:action-pins`             | A job that holds a credential (`id-token: write`, `packages: write`, a secret other than `GITHUB_TOKEN`), or whose artifact such a job downloads, or whose outputs such a job reads (`detect-packages` in `release.yml`), uses an action that is not pinned to a commit SHA with a `# vX.Y.Z` comment     |
| `test:scripts`                   | A guard's own unit tests fail. These include the workflow guard: a workflow invokes a `local:*` script, a CI job has no `timeout-minutes`, or `local:gate` is no longer exactly the lease wrapper around stages that include every check above (the per-server stages through `scripts/gate-servers.mjs`) |

## What is in neither tier

- **`npm run skills:eval`** spends real model calls and is non-deterministic,
  so it is in neither the gate nor CI. Run the whole suite when adding a skill
  or editing a description ([`skill-authoring.md`](./skill-authoring.md)).
- **Coverage is not in this list: it is in both tiers.** The per-file gates are stages above: `coverage`
  (stage 5) for the TypeScript servers and `coverage:py` (stage 7) for the
  Python servers, each with its own CI job, and in both tiers they are where
  the suite runs ([once](#each-suite-runs-once)). They are also the coverage
  commands: `npm run coverage -w src/<server>` and
  `npm run coverage:py -- <server>` for one server. They stay out of
  `validate`, `validate:py` and the plain `uv run pytest` loop on purpose,
  since an instrumented run is slower and a per-file floor judges a finished
  change, not each edit.
- **`npm run pack:verify`** builds each package's publish artifact (the npm
  tarball, the wheel), installs it into an empty directory and boots the
  installed server. It catches what the boot smoke cannot, since the smoke
  runs the checkout: a file missing from the tarball, a dependency that only
  resolves inside the workspace. It also fails an npm tarball that ships a
  test, a test helper or a test runner's config, and one that leaves out the
  license file its `package.json` names (`SEE LICENSE IN LICENSE`). It needs
  the network, so it is not a gate
  stage. `release.yml` runs it before anything publishes, and the `release`
  skill runs it by hand for the release ledger.
- **`npm run format`** rewrites files, so it is something you run, not
  something the gate does. The gate only checks.
- **Publishing** (`release.yml`) runs only when a maintainer publishes a
  GitHub Release. Before it publishes anything it re-runs each package's
  tests and `pack:verify` on the released commit, in jobs that hold no
  credential. The two workflows that open version PRs
  (`version-packages.yml`, `prepare-python-release.yml`) check nothing. See
  [`RELEASING.md`](../RELEASING.md).

## Keeping the two tiers in step

The claim "the gate runs every check CI runs" is only worth something if it
cannot go stale quietly, so the script tests hold it in place:

- **A check added to CI is added to `local:gate:stages` in the same change.**
  `scripts/lib/workflow-gate.test.mjs` derives this from the workflows: every
  npm script and every `scripts/*.mjs` that a push or pull-request workflow
  runs must be reached by `local:gate`, either through its npm chain or as a
  step `scripts/gate-servers.mjs` runs for the full scope (`gatePlan`), so a
  check added to CI alone fails the script tests. It reads script names, so a check written as a bare command in
  a workflow step (not behind an npm script) is outside what it can see; put
  new checks behind a script.
- **No workflow invokes a `local:*` script.** The prefix means local-only. CI
  runs the same checks as separate jobs, and a workflow that ran the gate
  itself would queue on a lease nothing else shares and collapse the parallel
  legs into one.
- **Every CI job declares `timeout-minutes`**, so a hung job goes red in
  minutes instead of holding a runner for GitHub's six-hour default. The
  current values are 10 to 30 times the observed run time of each job.
- **No test retries**, in either language. A retry turns a test that fails
  some of the time into a green one, on the only gate between that test and
  `v2/main`.

## The gate lease

Agent sessions work in separate worktrees of one checkout, and each runs the
gate before pushing. Two gates at once compete for every core, so both slow
down and any time-sensitive test is measured on a machine it was not written
for. `local:gate` therefore runs under a **machine-wide lease**
(`scripts/gate-lease.mjs`, ported from the MCP Inspector): one gate runs, and
any other started meanwhile waits its turn. A machine with cores to spare can
let more than one run at once ([below](#lease-slots)).

What you see when another gate holds the lease:

```
gate-lease: pid 12345 in /path/to/other-worktree, running for 40s holds the gate lease; waiting for its turn so the gates do not contend. SERVERS_SKIP_GATE_LEASE=1 runs anyway.
```

- **Waiters start in arrival order.** A waiting gate re-checks every 2 seconds
  and prints `still waiting` once a minute.
- **A holder that is killed releases by itself.** It stops refreshing its lock,
  which goes stale after 30 seconds and is taken over by the next waiter.
  Nothing needs cleaning up by hand, with one exception: a dead holder's lock
  directory that cannot be removed (a stray file in it, or permissions). The
  waiter then names the path when it gives up.
- **A waiter gives up after 45 minutes** in total, with a message naming the
  holder. That budget is not reset as the queue ahead drains.
- **A lease that cannot be set up does not fail the gate.** If the lease
  directory cannot be created or written, the gate runs without it and says
  so. A waiter that gives up (above) is the one way the lease ends a run.
- **`SERVERS_SKIP_GATE_LEASE=1`** runs without the lease. It does not get a
  result sooner than waiting would: an overlapped run is slower than a queued
  one. `SERVERS_GATE_LEASE_DIR` moves the lease directory, which lives under
  `$XDG_RUNTIME_DIR` or the system temp directory by default, never inside a
  worktree.

The lease covers `local:gate` and `local:gate:draft` only. A bare
`npm run validate` or `npm test` in another session does not take it.

### Lease slots

**`SERVERS_GATE_LEASE_SLOTS=N`** lets up to N gates hold the lease at once
(#5757). Unset, it is 1, and everything above holds exactly as written.

- **Each gate gets an even share of the cores.** Most stages use a core or
  two (the builds, pyright and pytest run one at a time), but Vitest starts
  one worker per core less one. With N slots the lease sets
  `VITEST_MAX_WORKERS` for the gate it runs to the core count divided by N,
  never below 1, so N gates together ask for about what one gate does alone.
  The gate's first line says what it chose:
  `gate-lease: N lease slots; this gate's Vitest runs use W workers`. A
  `VITEST_MAX_WORKERS` you set yourself is kept. CI and a bare `npm test` are
  untouched.
- **Each slot is a lock of its own** (`local-gate.lock`, then
  `local-gate-1.lock` and so on), with the same stale takeover after 30
  seconds and the same holder record.
- **The queue keeps its order.** Only the gate at the head of the queue asks
  for a slot, as with one, and it takes the first free one. Gates therefore
  start a poll (2 seconds) apart even when several slots are free, which keeps
  two of them from taking over the same dead holder's slot at once. While
  every slot is held, the waiting line names each holder:
  `all N gate lease slots are held (…)`.
- **Set it machine-wide or not at all.** Each gate reads the count from its
  own environment, so a session that sees 1 while others see 3 waits only for
  the first slot, and runs beside the other two. Export it from the shell
  profile every session starts from.
- **Pick N by measuring.** Time one gate alone, then N at once, over a few
  runs each. A count that makes gates fail on time limits, or finish no
  sooner in total, is too high. A value that is not a whole number of at
  least 1 is reported and treated as 1.
