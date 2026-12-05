// Which servers the pre-push gate runs its per-server stages for (#5759).
//
// The gate's per-server stages (each TypeScript server's checks and coverage,
// each Python server's checks and coverage, and the boot smoke) used to run
// all seven servers whatever a change touched, so a fix confined to
// `src/memory/` waited on the fetch, git and everything suites too. This
// module decides the scope from the files a change touched, and says why, so
// the gate log can print the decision:
//
//   - Every changed path is under `src/<server>/` for one or more known
//     servers: those servers only.
//   - Any other path (a root manifest or lockfile, `scripts/`, a workflow,
//     the root TypeScript, lint or format configuration, `AGENTS.md`, a skill,
//     a doc): every server, as before. The rule is "anything outside a server
//     directory", not a list of repository-wide files, because a list goes
//     stale silently and an unlisted file would then scope a change it can
//     break. Over-gating costs minutes; under-gating costs a red `v2/main`.
//   - The one exception is a pending changeset (`.changeset/<name>.md`): it is
//     release metadata for a server the same change already touches, and every
//     TypeScript change carries one. `.changeset/config.json` and
//     `.changeset/README.md` are not changesets, so they still select every
//     server.
//   - No server selected at all (an empty change, as when the gate checks
//     `v2/main` itself, or a change of changesets alone): every server, since
//     a gate that ran nothing would pass vacuously.
//
// The root guards (`validate:guards`, `verify:dco`, `verify:install-fresh`,
// `verify:skills:cli`) are not scoped; the gate runs them every time. The
// interface diff and the image smoke make their own, finer selection
// (`interface-diff-servers.mjs`, `image-smoke.mjs`), so this module does not
// drive them.
//
// Pure: it takes the changed paths and the server table and returns the
// decision. `scripts/gate-servers.mjs` reads the paths from git.

import { SERVERS } from "./interface-diff-servers.mjs";

/** A pending changeset: `.changeset/<name>.md`, but not its README. */
export function isChangeset(file) {
  return (
    /^\.changeset\/[^/]+\.md$/.test(file) && file !== ".changeset/README.md"
  );
}

/**
 * The servers whose per-server stages a change needs, in `servers` order.
 *
 * @param {string[]} changedFiles repository-relative, `/`-separated paths
 * @param {{ name: string, language: string }[]} [servers]
 * @returns {{ all: boolean, reason: string,
 *   servers: { name: string, language: string }[] }}
 */
export function chooseScope(changedFiles, servers = SERVERS) {
  const every = (reason) => ({ all: true, reason, servers: [...servers] });
  const owner = (file) =>
    servers.find((s) => file.startsWith(`src/${s.name}/`));

  const wide = changedFiles.filter((f) => !owner(f) && !isChangeset(f));
  if (wide.length > 0) {
    const first = wide.slice(0, 3).map((f) => `\`${f}\``);
    const more = wide.length > 3 ? ` and ${wide.length - 3} more` : "";
    return every(
      `${first.join(", ")}${more} ${wide.length === 1 ? "is" : "are"} outside every server directory`,
    );
  }

  const touched = new Set(
    changedFiles.map((f) => owner(f)?.name).filter(Boolean),
  );
  if (touched.size === 0)
    return every(
      changedFiles.length === 0
        ? "nothing changed against the base"
        : "no server directory changed",
    );

  const chosen = servers.filter((s) => touched.has(s.name));
  return {
    all: chosen.length === servers.length,
    reason: `every changed file is under ${chosen
      .map((s) => `\`src/${s.name}/\``)
      .join(
        ", ",
      )}${changedFiles.some(isChangeset) ? " (or is a changeset)" : ""}`,
    servers: chosen,
  };
}
