# Releasing

How the packages in this repository are versioned and published, and what to do when a publish fails.

## How versioning works

**No workflow computes or stamps a version at release time.** The version in each package's manifest is the source of truth, and it changes only through a reviewed pull request on `v2/main`. The two languages use different schemes, for a reason that comes from their registries.

### TypeScript servers: semver, managed by changesets

`everything`, `filesystem`, `memory` and `sequentialthinking` use **semver**, managed by [changesets](https://github.com/changesets/changesets).

- A PR that changes what one of them publishes includes a **changeset**: a small file under [`.changeset/`](.changeset/README.md), created with `npm run changeset`, naming the package, the bump type and the line that becomes its CHANGELOG entry.
- Merged changesets accumulate on `v2/main`. On every push there, [`version-packages.yml`](.github/workflows/version-packages.yml) creates or updates one rolling **"Version Packages" PR** that consumes them: it bumps each affected `package.json`, writes the package's `CHANGELOG.md`, deletes the consumed changeset files and refreshes `package-lock.json`. Merging that PR is what changes a version.
- Each server reports that same version in its MCP `serverInfo`, read from `package.json` at run time, so the bump needs no matching source edit.

Semver policy:

| Bump | When |
| --- | --- |
| **patch** | A bug fix |
| **minor** | A new tool, prompt, resource or option |
| **major** | A breaking change: a tool removed or renamed, a schema change that breaks clients, a protocol or Node floor bump |

The semver line starts at **`1.0.0`** for all four packages. Their earlier releases were date-stamped (`2025.x`, `2026.x`), which sorts above any semver number, but `npm install` and `npx` resolve the `latest` dist-tag rather than the highest number, so publishing `1.x` is what users get. npm will not move `latest` to a lower version implicitly, so `release.yml` always passes the dist-tag explicitly, and chooses it at publish time: `latest` for the move from the date-stamped line to `1.x` and for any version higher than the registry's current `latest`, and `backfill` otherwise. The second case is an older release's failed leg re-run after a newer version has published: the version becomes installable by number, and `latest` does not move backward. Once `1.0.0` is live, a scope maintainer deprecates the date-stamped range (`>=2025.0.0 <2027.0.0`) by hand, once; the `release` skill has the command and the check to run first.

### Python servers: CalVer

`fetch`, `git` and `time` use **CalVer** (`2026.8.1`). pip and uv have no dist-tags and always install the numerically highest version, so the existing `2026.x` line on PyPI has to keep climbing.

A maintainer dispatches the **Prepare Python Release** workflow ([`prepare-python-release.yml`](.github/workflows/prepare-python-release.yml)) on `v2/main`, giving it the number of the milestone's release issue. It runs [`scripts/prepare-python-release.mjs`](scripts/prepare-python-release.mjs), which stamps today's date onto each Python package with a shipped change since its last version bump, refreshes its `uv.lock`, and opens a PR whose body starts with `Closes #<release issue>`. A package with no such change is left alone.

GitHub only lists a `workflow_dispatch` workflow that exists on the default branch (`main`). Until the first milestone merge carries this one there, run the same script locally on a branch cut from `origin/v2/main` and open the PR by hand:

```bash
node scripts/prepare-python-release.mjs    # prints one "name: old -> new" line per stamped package
```

### PRs opened by these workflows

> [!NOTE]
> Both workflows push their PR's branch with the workflow token, and a push made with that token starts no workflow, so each one then dispatches the TypeScript, Python, DCO and MCP interface diff workflows on that branch (`workflow_dispatch` is the one event the token can start). A PR does not list dispatched checks, so each dispatched run also reports itself on the PR's head commit as a status: `TypeScript (dispatched)`, `Python (dispatched)`, `DCO (dispatched)` and `Interface diff (dispatched)`; wait for them to pass before merging. Closing and reopening the PR does not start the CI workflows: that fires `pull_request`, and those run on `push`. The token's `pull_request` events do not run DCO or the diff either: GitHub holds those runs as `action_required` (#5173), so the PR may also list them as pending or failed with no jobs; the `(dispatched)` statuses are the results. To run one again by hand: `gh workflow run typescript.yml --ref <branch>` (or `python.yml`, `dco.yml`, `mcp-interface-diff.yml`). The Version Packages PR's body is rewritten on every push to `v2/main`, so it is linked to the release issue with `addCloseIssueReferences` (which lives outside the body), carries a `Part of #N` comment as its textual record, and gets `Part of #N` as its body's first line only immediately before it is merged. The Prepare Python Release PR keeps its `Closes #N` line and is linked to the release issue with `addCloseIssueReferences` too, as every PR into `v2/main` is. The repository setting **Settings → Actions → General → Allow GitHub Actions to create and approve pull requests** must be on, or the workflows fail at the step that opens the PR.

## How publishing works

Publishing is triggered by a maintainer **publishing a GitHub Release** whose tag is on `main`. There is no scheduled or merge-triggered release. The release tag is only a label: it carries no version, and nothing compares it with one. What the workflow does check is where the tag points: a Release whose commit is not on `main` fails before any publish job can start, since `main` only receives reviewed milestone merges.

[`release.yml`](.github/workflows/release.yml) runs on `release: published`, checked out at the release tag. It handles every package as its own pair of jobs, a build and a publish (`fail-fast: false`, so one package's failure never blocks another):

| Job | Holds | Does |
| --- | --- | --- |
| **Build** (`build-npm`, `build-pypi`) | No `id-token`, no environment | Installs dependencies, **runs the package's tests** (for Python, the whole `validate:py` chain: ruff, pyright, pytest), then runs **`pack:verify`**: it builds the tarball or wheel, installs it into an empty directory and boots the installed server. Uploads that verified artifact |
| **Publish** (`publish-npm`, `publish-pypi`) | `id-token: write` and the `release` environment (a required reviewer must approve each deployment) | Downloads the artifact, checks that its name and version are the ones the released commit declares for that package, and hands it to the registry. No checkout, no dependency install, no build |
| **Register** (`publish-mcp-registry`, one job for all seven servers) | `id-token: write` and the `release` environment | After the publish jobs: lists each server in the [MCP Registry](https://registry.modelcontextprotocol.io/) at the version just published. No checkout, no dependency install, no action. See [The MCP Registry](#the-mcp-registry) |

The split is about what runs next to the publish credential. Installing dependencies runs their lifecycle scripts, and a build runs a toolchain; in a job that can mint an OIDC token, any of that code could publish. Here the token only ever sits beside the registry client and SHA-pinned actions. Every action in the build and publish jobs is pinned to a commit SHA, enforced by `npm run verify:action-pins`.

The build jobs finish before the publish jobs ask for approval, so **wait for every build leg to finish before approving the `release` environment**, and read their logs: they say what each package will do. A package whose build leg passed is safe to approve. One failed build leg does not hold the others back: approve the healthy packages, and handle the failed one as described under [When a publish fails](#when-a-publish-fails).

The **registry-diff guard** is what makes a release idempotent and self-healing. A package whose version is already on the registry is **skipped, not failed**:

- **npm**: [`scripts/npm-publish-guard.mjs`](scripts/npm-publish-guard.mjs) asks the registry whether the version exists, in the build job. For a published version the job builds nothing and uploads a `SKIP` marker, and the publish job exits cleanly on it. A package the registry has never seen counts as "publish it", so a new server's first release works. An answer the guard cannot read fails the job rather than guessing.
- **PyPI**: `skip-existing` on the upload action.

So a release publishes exactly the packages whose version moved, and a package whose publish failed is picked up by the next release with nothing to clean up.

**Authentication is OIDC trusted publishing on both registries. There are no registry tokens.**

- **npm**: each `@modelcontextprotocol/*` package is registered on npmjs.com with a [trusted publisher](https://docs.npmjs.com/trusted-publishers) bound to this repository, workflow filename `release.yml`, and environment `release` (the binding is case-sensitive). Packages publish with [provenance attestations](https://docs.npmjs.com/generating-provenance-statements).
- **PyPI**: published via [PyPI trusted publishing](https://docs.pypi.org/trusted-publishers/) using `pypa/gh-action-pypi-publish`, with the same `release.yml` + `release` environment binding.

Because of those bindings, the publish jobs must stay in `release.yml` and keep the `release` environment.

### The MCP Registry

Each server is also listed in the official [MCP Registry](https://registry.modelcontextprotocol.io/), where clients look servers up, under the name `io.github.modelcontextprotocol/server-<name>`. A listing is not a package: it is a `server.json` that points at the npm or PyPI package, and the registry stores one per version.

- **The entry is `src/<server>/server.json`, and it carries no version.** [`scripts/mcp-registry-entries.mjs`](scripts/mcp-registry-entries.mjs) stamps the version from `package.json` or `pyproject.toml` on the released commit, so the manifests stay the only place a version lives. It runs in `detect-packages`, and it fails the release before anything is built if an entry is malformed or disagrees with its package. The same check runs in the script tests, so a bad entry fails CI on the PR that introduces it.
- **The registry verifies the package, not this repository.** It accepts an entry only when the published package names the server: `mcpName` in `package.json` for npm, and an `mcp-name: <name>` marker in the README for PyPI. The current version of every package carries one. That is also why `publish-mcp-registry` runs after the publish jobs: the version it registers must already be on npm or PyPI.
- **Authentication is GitHub OIDC, with no token and no account.** `mcp-publisher login github-oidc` exchanges the job's OIDC token for the `io.github.modelcontextprotocol/*` namespace, which the registry grants to any workflow in this organization. The interactive `mcp-publisher login github` cannot publish to an organization namespace at all, so this job is the way these entries are published; do not register one from a laptop.
- **It is one more `release` environment approval**, and it arrives after the package publish jobs finish, so it is approved separately from them. The registry does not look at the environment; it is there so that registering, like publishing, waits for a maintainer.
- **A version the registry already lists is skipped, not failed**, so a re-run or a later release registers only what is missing. A published entry cannot be edited: a change to a title or description reaches the registry with the server's next version.
- **`mcp-publisher` is pinned** in the job's `env`, by release tag and by the SHA-256 of that release's Linux archive, which the job checks before unpacking it. To move to a newer release, change both together:

  ```bash
  gh api repos/modelcontextprotocol/registry/releases/tags/<tag> \
    --jq '.assets[] | select(.name == "mcp-publisher_linux_amd64.tar.gz") | .digest'
  ```

- **It waits for npm and PyPI to serve the version first.** A just-published version can take minutes to appear, and the registry refuses an entry whose package version it cannot see yet (#5828). So the job polls each pending entry's package version until npm or PyPI serves it, then publishes, and retries a publish the registry refused for that reason alone (its "version '…' was not found (status: 404)" refusal), with a capped backoff. Every other refusal fails at once. All of the waiting shares one budget, `REGISTRY_WAIT_SECONDS` on the publish step, which bounds both the time slept and the step's elapsed time and is kept well inside the job's `timeout-minutes`; the script tests pin both. Each npm or PyPI lookup has its own timeout, and the job logs in to the registry again after each retry delay, since the registry's token lasts five minutes.

When the job fails, the packages are already published and are unaffected. A package that was only slow to appear needs nothing: the job waits for it. An entry that still could not be seen when the wait ran out ("still could not see … after waiting") belongs to a package whose own publish leg failed, or to a registry that is lagging far longer than usual: fix the publish leg first if it failed, then re-run the job. A registry outage is a re-run. The registry is in preview, so a change on its side that the pinned `mcp-publisher` cannot speak (an `invalid audience` error, say) is fixed by bumping the pin on `v2/main`; the entries it missed can only be registered from a later release, since a release runs the workflow as it is at its tag.

## Cutting a release

A release ships one **milestone**. The step-by-step procedure, with its commands, is the [`release` skill](.claude/skills/release/SKILL.md) (`/release`); this is its shape.

1. **A release issue**, `Release vX.Y.Z`, is filed for the milestone. Every PR below references it, and it stays open until the Release is published.
2. **Preparation PRs land on `v2/main`**, each starting with `Closes #<release issue>`:
   - the **audit** (`npm audit`, and `pip-audit` over each Python server's locked requirements): the report goes on the release issue, and any fix it forces is its own commit in a PR;
   - the **Version Packages** PR (TypeScript), which is linked to the release issue with `addCloseIssueReferences` and a `Part of #N` comment, and gets `Part of #N` as its body's first line just before merging, because the changesets action rewrites its body on every push;
   - the **Prepare Python Release** PR (Python), which keeps its `Closes #N` line and is also linked to the release issue with `addCloseIssueReferences`, since on `v2/main` a closing keyword is only a cross-reference.

   A milestone that touches both languages and needs an audit fix has all three. They are merged before the next step starts.
3. **The merge PR** takes `v2/main` into `main`. It is a pure merge: its branch is `origin/v2/main` with no commits of its own, and the merged tree equals `origin/v2/main`'s. Its body starts with `Part of #<release issue>`, not `Closes`, because `main` is the default branch and a closing keyword there would close the issue before anything is published. It is merged with a merge commit, never squashed. `main`'s ruleset requires its **Source is v2/main** check ([`main-source.yml`](.github/workflows/main-source.yml)), which runs on `pull_request_target`. GitHub has blocked that event by default in public repositories since 2026-12-02 ([docs](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)), so the check starts only because a repository Actions policy, `main-source: allow pull_request_target` (Settings → Actions; enforcement Active, rule "Restrict events" allowing `pull_request_target`, scoped to the workflow path `.github/workflows/main-source.yml`), allows it (#5827). If the check shows `startup_failure` with no jobs and never reports, the policy is missing, disabled or no longer matches the path: restore it, then close and reopen the PR to start a fresh run. The `release` skill reads the policy back before the merge PR opens.
4. **The release ledger** is linked from the merge PR. It records, for the merge branch's tree: `npm run local:gate`; `npm run pack:verify` for each package; each server-facing issue in the milestone exercised through a client; and a targeted probe for each issue with no client surface. The maintainers approve the merge on it. A finding is fixed on `v2/main` and merged in again, never committed to the merge branch.
5. **A maintainer publishes a GitHub Release** targeting the merge commit on `main` (the commit the ledger verified, chosen by SHA rather than by the branch name, which may have moved). [`scripts/release-notes.mjs`](scripts/release-notes.mjs) (`npm run release:notes`) writes the notes, one section per published package with its PRs and a Thanks section for the community members whose issues and advisories (`--advisory`) the release addresses and whose prototypes ship in it (`--thank`), and with `--draft` creates the draft Release under a tag named for the milestone (`vX.Y.Z`). The maintainer reads the draft and publishes it. The tag is a label, not a version.
6. **The build jobs run, then the maintainer approves the `release` environment deployments.** Each package publishes if its version is not on the registry yet; the rest skip cleanly. Once they finish, one more deployment asks for approval: `publish-mcp-registry`, which lists the published versions in the MCP Registry.
7. **The release issue is closed by hand**, and its card moves to Done.

## When a publish fails

A failed matrix leg means that one package did not publish; everything that succeeded stays published. When a package's **build** job fails, its publish job still asks for approval and then fails at the download step, having published nothing: there is no artifact for it to publish.

**A transient failure (a registry hiccup, a runner fault): re-run the failed jobs on the same run.**

```bash
gh run rerun <run-id> --failed --repo modelcontextprotocol/servers
```

- A re-run is still a `release.yml` run in the `release` environment, so it satisfies the trusted-publisher binding.
- It re-runs only the failed legs, at the original release tag. It publishes exactly the released code, and the registry-diff guard keeps already-published packages safe. If the failed leg was a build job, re-run it together with its publish job.
- It needs a fresh `release` environment approval, and the run must be complete first (approve or reject any pending deployments).
- The build jobs' artifacts are kept for **7 days**. Within that time, re-running a failed publish leg alone works, because the artifact it downloads is still there. After that (GitHub allows re-runs for about 30 days), re-run the package's build leg together with its publish leg, or the whole run (`gh run rerun <run-id>`): the build recreates the artifact, and the registry-diff guard skips whatever already published.

**A defect in the released code or in the workflow: fix it and release again.** A release event runs the workflow as it is at the tag, so a re-run repeats the same broken step. Fix it on `v2/main` through an ordinary PR, merge `v2/main` into `main`, and publish a new Release. The guard publishes whatever never reached the registry and skips the rest: no stranded versions, and no version edits to force it.

**Never:**

- Publish manually with an npm token or from a laptop. There are no registry tokens, and a manual publish would break the provenance chain.
- Edit a version by hand to force a publish. Versions change only through the Version Packages and Prepare Python Release PRs.

## Environment approvals

The `release` environment's required-reviewer list is configured in the repository settings (Settings → Environments → `release`). Reviewer rights come only from that list: repository admin does not confer deployment approval.
