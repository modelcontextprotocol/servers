# @modelcontextprotocol/server-memory

## 2.2.5

### Patch Changes

- [#6053](https://github.com/modelcontextprotocol/servers/pull/6053) [`34c43b8`](https://github.com/modelcontextprotocol/servers/commit/34c43b846812a400115d2a601ecfca3a25d7abb3) [@cliffhall](https://github.com/cliffhall) - `search_nodes` finds a query ending in the Greek letter sigma inside a longer word: `ΟΣ` now matches `ΟΣΛΟ` as well as `ΒΟΛΟΣ`. Lowercasing gave the letter a different form in each, so the first was missed ([#6042](https://github.com/modelcontextprotocol/servers/issues/6042)).

## 2.2.4

### Patch Changes

- [#5946](https://github.com/modelcontextprotocol/servers/pull/5946) [`0fff3e1`](https://github.com/modelcontextprotocol/servers/commit/0fff3e1dd3af682f2319e9ab0b5d3c1900f60fbe) [@cliffhall](https://github.com/cliffhall) - `read_graph`'s description no longer says to use the tool only when you need everything, which contradicted its own options ([#5731](https://github.com/modelcontextprotocol/servers/issues/5731)). It still warns that a call without options returns the whole graph, and now says that `entityTypes` filters by type and `observationLimit: 0` gives a cheap overview to follow with `open_nodes`.

- [#5942](https://github.com/modelcontextprotocol/servers/pull/5942) [`df87956`](https://github.com/modelcontextprotocol/servers/commit/df87956b30200023dee8e0f84b3633f54ed14c19) [@cliffhall](https://github.com/cliffhall) - Expand a leading `~\` in `MEMORY_FILE_PATH` to the home directory on Windows, as `~/` already is, instead of resolving it under the server's own directory. On POSIX a backslash is a filename character, so `~\name` there still names a literal file.

- [#5939](https://github.com/modelcontextprotocol/servers/pull/5939) [`63eeddf`](https://github.com/modelcontextprotocol/servers/commit/63eeddf57f08d36f487caf8e70737cd83bf24af9) [@cliffhall](https://github.com/cliffhall) - `delete_entities` counts a name listed more than once in a request as one. Asking for `["A", "A", "Z"]` with only `A` stored now reports `Deleted 1 of 2 entities. Not found: Z`, where it used to report `Deleted 2 of 3 entities`, and a repeated missing name is listed once.

- [#5945](https://github.com/modelcontextprotocol/servers/pull/5945) [`394989f`](https://github.com/modelcontextprotocol/servers/commit/394989f8050eb944341cf5b0b333a70fc98698ca) [@cliffhall](https://github.com/cliffhall) - The `add_observations` description now says that the call is all-or-nothing: if any entity it names does not exist, the whole call fails and nothing in it is saved. The behavior is unchanged.

- [#5949](https://github.com/modelcontextprotocol/servers/pull/5949) [`f52d13e`](https://github.com/modelcontextprotocol/servers/commit/f52d13ee3e3d1743ced2cecb87a2881a14b6b7dc) [@cliffhall](https://github.com/cliffhall) - `delete_entities`, `delete_observations` and `delete_relations` no longer write the memory file when they match nothing: a no-op delete creates no empty file, and leaves an existing one untouched instead of rewriting it

## 2.2.3

### Patch Changes

- [#5707](https://github.com/modelcontextprotocol/servers/pull/5707) [`9167dc5`](https://github.com/modelcontextprotocol/servers/commit/9167dc56c9e68c355c6cf79e1eca48e120e9fb6f) [@cliffhall](https://github.com/cliffhall) - `create_entities` now stores a string repeated within one entity's observations once, as `add_observations` does, so a later `delete_observations` reports the count it was asked for.

- [#5708](https://github.com/modelcontextprotocol/servers/pull/5708) [`edb349e`](https://github.com/modelcontextprotocol/servers/commit/edb349e3cf443893df273538957cc504810ed940) [@cliffhall](https://github.com/cliffhall) - `create_relations` now reports the relations it skipped because they already exist (or repeat an earlier relation in the same call): the structured result lists them in a new optional `skipped` array, a second text item names them, and the tool description says so. Skipped relations are still not added again ([#5654](https://github.com/modelcontextprotocol/servers/issues/5654)).

- [#5711](https://github.com/modelcontextprotocol/servers/pull/5711) [`2b64c89`](https://github.com/modelcontextprotocol/servers/commit/2b64c89517c87398d61723a3e896c3b1022ae137) [@cliffhall](https://github.com/cliffhall) - `delete_relations` and `delete_observations` count a request item listed more than once as one item, so a repeated relation or observation no longer reports "Deleted 1 of 2" as if part of the deletion missed. A requested observation or relation stored more than once also counts once.

- [#5719](https://github.com/modelcontextprotocol/servers/pull/5719) [`b076e50`](https://github.com/modelcontextprotocol/servers/commit/b076e507fddcd0b1635fd4fe2d218ef2541940e7) [@cliffhall](https://github.com/cliffhall) - Clearing a lock guard (`<memory file>.lock.break`) left by a crash no longer deletes it by path. It is renamed aside and checked to be the file judged stale, so when two servers clear the same crash-left guard at once, the second no longer removes a live guard a third server took in between ([#5624](https://github.com/modelcontextprotocol/servers/issues/5624)).

- [#5770](https://github.com/modelcontextprotocol/servers/pull/5770) [`22e6d1f`](https://github.com/modelcontextprotocol/servers/commit/22e6d1f7b8d771f69e05067cedd4f44f90a8e452) [@cliffhall](https://github.com/cliffhall) - Hardens the memory server's lock-file heartbeat. It now refreshes the lock through a single open file handle — opening the lock path once, confirming the lock is a regular file, and reading the owner token and updating its timestamp through that handle — rather than operating on the path by name in separate steps.

- [#5713](https://github.com/modelcontextprotocol/servers/pull/5713) [`90e20f7`](https://github.com/modelcontextprotocol/servers/commit/90e20f77340eb9dcc1c1239128d91457b67d4e1a) [@cliffhall](https://github.com/cliffhall) - When the directory holding `MEMORY_FILE_PATH` does not exist, every tool now fails with an error naming the memory file and its directory, instead of reads returning an empty graph while writes failed with a raw `ENOENT` on the internal `.lock` file.

- [#5769](https://github.com/modelcontextprotocol/servers/pull/5769) [`5fb78f3`](https://github.com/modelcontextprotocol/servers/commit/5fb78f3e935928e575050699ec34823201b17deb) [@cliffhall](https://github.com/cliffhall) - Hardens how the memory server preserves the memory file's permission bits when it saves. The bits are now read from the same file handle the graph is loaded through, rather than from a separate lookup of the path at save time, so a saved file reliably keeps the mode of the file it replaces.

- [#5714](https://github.com/modelcontextprotocol/servers/pull/5714) [`ac38a2c`](https://github.com/modelcontextprotocol/servers/commit/ac38a2c3036f2b5e6c919df51e203f9032aa029d) [@cliffhall](https://github.com/cliffhall) - Ship the repository's `LICENSE` in the npm package, which `package.json` already pointed at but the tarball left out, and correct the README's license section, which said MIT only, to describe the MIT to Apache-2.0 transition terms in that file.

- [#5724](https://github.com/modelcontextprotocol/servers/pull/5724) [`f7adcea`](https://github.com/modelcontextprotocol/servers/commit/f7adcea5f00cbbc2d1fb67f10b5f54c7845a3339) [@cliffhall](https://github.com/cliffhall) - The write tools (`create_entities`, `create_relations`, `add_observations`, `delete_entities`, `delete_observations`, `delete_relations`) match requested items against the graph through Set and Map lookups instead of a scan per item, so large graphs and batches write much faster and hold the file lock for less time. Results, their order and every message are unchanged.

## 2.2.2

### Patch Changes

- [#5676](https://github.com/modelcontextprotocol/servers/pull/5676) [`ba351a3`](https://github.com/modelcontextprotocol/servers/commit/ba351a32d8960db8317983929a232308610689ba) [@cliffhall](https://github.com/cliffhall) - fix(memory): GHSA-48j5-hj63-c82c

- [#5623](https://github.com/modelcontextprotocol/servers/pull/5623) [`0f3ff98`](https://github.com/modelcontextprotocol/servers/commit/0f3ff986d092533a3b713ed9b8223e3eac488f92) [@cliffhall](https://github.com/cliffhall) - Close three narrow gaps in how the memory file lock changes hands between server processes: a writer could start while a live lock was momentarily moved aside by a server checking a stale one, a lock could be put back after its holder had finished (delaying later writes by up to 30 seconds), and a server releasing a lock it had held past the stale timeout could remove the lock of the server that took over. The momentary `<memory file>.lock.break` file now orders every release and stale-lock break, and a server that has just created the lock waits for it to go before writing. Servers on this version and on 2.2.1 or earlier can still share a memory file; the older server's own releases and acquisitions keep those gaps.

- [#5637](https://github.com/modelcontextprotocol/servers/pull/5637) [`7e0a6c4`](https://github.com/modelcontextprotocol/servers/commit/7e0a6c46853c82158c6cb80f81cfc995cf893c5f) [@cliffhall](https://github.com/cliffhall) - Keep the memory file lock exclusive on Windows when a stale-lock break takes a live lock aside by mistake: putting it back is retried while Windows briefly refuses to replace the lock another writer created in the gap, instead of giving up and letting that writer run beside the live lock's holder ([#5635](https://github.com/modelcontextprotocol/servers/issues/5635)).

## 2.2.1

### Patch Changes

- [#5596](https://github.com/modelcontextprotocol/servers/pull/5596) [`af86b99`](https://github.com/modelcontextprotocol/servers/commit/af86b99080b0f4af52ca6a8f4f1e043921ec6140) [@cliffhall](https://github.com/cliffhall) - Remove the memory file lock when the server is stopped while serving Streamable HTTP: a write still in flight at shutdown no longer leaves its lock behind for the next writer, and a second SIGINT or SIGTERM exits at once instead of waiting for the listener to close.

## 2.2.0

### Minor Changes

- [#5536](https://github.com/modelcontextprotocol/servers/pull/5536) [`311c0fd`](https://github.com/modelcontextprotocol/servers/commit/311c0fdc953f38da08153fd2e8d134d03c8e168b) [@cliffhall](https://github.com/cliffhall) - Serve Streamable HTTP as well as stdio ([#576](https://github.com/modelcontextprotocol/servers/issues/576)). `--transport streamable-http` serves the server on one `/mcp` endpoint, for 2026-07-28 and 2025-era clients alike, at `HOST`:`PORT` (`127.0.0.1:3001` by default); stdio stays the default. Over HTTP the filesystem server requires its allowed directories on the command line, since it cannot ask a client for its Roots, and the sequential-thinking history belongs to the server process rather than to one connection.

- [#5534](https://github.com/modelcontextprotocol/servers/pull/5534) [`1c00bfa`](https://github.com/modelcontextprotocol/servers/commit/1c00bfa0f3a38faee6be46631f95928726e37ab1) [@cliffhall](https://github.com/cliffhall) - Add opt-in write limits: `MEMORY_MAX_ENTITIES`, `MEMORY_MAX_RELATIONS` and `MEMORY_MAX_FILE_BYTES` cap how large the write tools may grow the graph, and the README now documents that every write rewrites the whole memory file.

### Patch Changes

- [#5530](https://github.com/modelcontextprotocol/servers/pull/5530) [`37bff57`](https://github.com/modelcontextprotocol/servers/commit/37bff572435208d09b5b7403edf638c88871cc14) [@cliffhall](https://github.com/cliffhall) - Remove the memory file lock the server holds when it is stopped by SIGINT or SIGTERM, or exits, so the next writer does not wait for it to go stale.

- [#5563](https://github.com/modelcontextprotocol/servers/pull/5563) [`d57917b`](https://github.com/modelcontextprotocol/servers/commit/d57917bc0661f7342a50272be572e04f8962a6ca) [@cliffhall](https://github.com/cliffhall) - Stop a server breaking a stale memory file lock from deleting a live lock that replaced it in the meantime, which let two writers change the memory file at once and lose a write. The stale lock is now moved aside, checked to be the file that was judged stale, and only then deleted.

## 2.1.1

### Patch Changes

- [#5475](https://github.com/modelcontextprotocol/servers/pull/5475) [`2a73097`](https://github.com/modelcontextprotocol/servers/commit/2a7309707ce00d340bc8c29288084a1408f14efb) [@cliffhall](https://github.com/cliffhall) - Describe every tool input property in tools/list ([#3669](https://github.com/modelcontextprotocol/servers/issues/3669)). Every filesystem path argument now says how it is resolved and that it must stay inside the allowed directories, and `excludePatterns` says how its globs match (which differs between `directory_tree` and `search_files`). The memory server's top-level array arguments, and the everything server's `resourceType`, gain descriptions, and `get-resource-reference`'s `resourceId` no longer claims to fetch only text resources.

- [#5460](https://github.com/modelcontextprotocol/servers/pull/5460) [`5bfe0ae`](https://github.com/modelcontextprotocol/servers/commit/5bfe0ae7301e0d0902a6a18f945c4b9d5c02ec24) [@cliffhall](https://github.com/cliffhall) - The `delete_entities` and `delete_relations` descriptions now say when to use each one and name the other: `delete_entities` removes whole entities with their observations and every relation that touches them, while `delete_relations` removes a link and keeps both entities. `delete_relations` also states that a relation is deleted only on an exact match of `from`, `to` and `relationType`, and points to `open_nodes` for reading the stored type first.

- [#5462](https://github.com/modelcontextprotocol/servers/pull/5462) [`b17b76a`](https://github.com/modelcontextprotocol/servers/commit/b17b76ac3be801b0edf9b7554dbd9e1eeea434cf) [@cliffhall](https://github.com/cliffhall) - Fix the file lock's heartbeat refreshing a lock file this process no longer owns: once a lock is broken as stale and re-taken by another process, the previous holder stops refreshing it, so a crashed new owner's lock can still go stale and be broken.

## 2.1.0

### Minor Changes

- [#5394](https://github.com/modelcontextprotocol/servers/pull/5394) [`27148ef`](https://github.com/modelcontextprotocol/servers/commit/27148ef87d8836a0ca138b807866967cca04ca7a) [@cliffhall](https://github.com/cliffhall) - Add optional lightweight read modes, so a large graph need not be returned whole: `observationLimit` on `read_graph`, `search_nodes` and `open_nodes` caps the observations returned per entity and adds each entity's total as `observationCount` (`0` gives an overview of names, types and counts), `entityTypes` on `read_graph` keeps only entities of those types, and `limit` on `search_nodes` caps the number of matches. Calls without them return what they always have. The `read_graph` description now says when to use it rather than `search_nodes` or `open_nodes`.

### Patch Changes

- [#5362](https://github.com/modelcontextprotocol/servers/pull/5362) [`3a412f5`](https://github.com/modelcontextprotocol/servers/commit/3a412f57262e9ecada94dd7d44fc5367c5e64c80) [@cliffhall](https://github.com/cliffhall) - Warn on stderr at startup when the memory file is inside a `node_modules` directory, where reinstalling or updating the server, or clearing the npx cache, can delete it, and recommend in the README setting `MEMORY_FILE_PATH` to an absolute path you own. The default path is unchanged.

- [#5349](https://github.com/modelcontextprotocol/servers/pull/5349) [`d7ebd6f`](https://github.com/modelcontextprotocol/servers/commit/d7ebd6fbce355230b0ab1c383da07d23f90368d8) [@cliffhall](https://github.com/cliffhall) - `create_entities`, `create_relations` and `add_observations` now declare `idempotentHint: true`. Each already skips what is stored, so repeating a call with the same arguments has no additional effect on the graph, as with the delete tools.

- [#5357](https://github.com/modelcontextprotocol/servers/pull/5357) [`01062fc`](https://github.com/modelcontextprotocol/servers/commit/01062fc80b9c70355a6216d10c564cf9459e2680) [@cliffhall](https://github.com/cliffhall) - `add_observations` stores an observation repeated within one call once, and reports it once in `addedObservations`, instead of storing it twice.

- [#5393](https://github.com/modelcontextprotocol/servers/pull/5393) [`942d8f1`](https://github.com/modelcontextprotocol/servers/commit/942d8f155e44242a34aa89f6943f2c21eac3047b) [@cliffhall](https://github.com/cliffhall) - The `search_nodes` and `open_nodes` tool descriptions now say when to use each one and which sibling read tool to prefer instead, so a model looks an entity up by name with `open_nodes`, searches by keyword with `search_nodes`, and leaves `read_graph` for when it needs the whole graph.

## 2.0.1

### Patch Changes

- [#5291](https://github.com/modelcontextprotocol/servers/pull/5291) [`91d3745`](https://github.com/modelcontextprotocol/servers/commit/91d3745b9dd604c503e182aef19a9caaf85f0629) [@cliffhall](https://github.com/cliffhall) - A failed `memory.json` to `memory.jsonl` migration now stops startup with an error naming both paths and the cause, instead of being silently ignored and starting the server on an empty graph.

- [#5292](https://github.com/modelcontextprotocol/servers/pull/5292) [`df743d4`](https://github.com/modelcontextprotocol/servers/commit/df743d41b076691c3aebc90bf1a0943e6935fcce) [@cliffhall](https://github.com/cliffhall) - Keep the fields the server does not model on stored entities and relations (a `createdAt` written by an older version or another client, say) when a write saves the graph. Before, every write dropped them from the memory file, even an empty `create_entities` call, so `create_entities`, `create_relations` and `add_observations` destroyed data despite declaring `destructiveHint: false`. A record a delete tool removes still goes with its fields, and the fields never appear in tool results.

## 2.0.0

### Major Changes

- [#5118](https://github.com/modelcontextprotocol/servers/pull/5118) [`5b400a6`](https://github.com/modelcontextprotocol/servers/commit/5b400a6ec05bd883522665ebeae110bf1a2744ff) [@cliffhall](https://github.com/cliffhall) - Move to the TypeScript SDK v2 packages (`@modelcontextprotocol/server`) from `@modelcontextprotocol/sdk` 1.x ([#4856](https://github.com/modelcontextprotocol/servers/issues/4856)). Breaking for clients: the server now requires Node.js 24 or later; over stdio, a single incoming JSON-RPC message larger than 10 MiB now closes the connection (the SDK v2 default read-buffer cap; SDK 1.x buffered without a limit); an unknown tool name is rejected with JSON-RPC error `-32602` instead of returning an `isError` result; error messages no longer carry the `MCP error <code>: ` prefix, and input-validation messages name the field first (`field: message`); tool schemas in `tools/list` declare JSON Schema 2020-12 instead of draft-07; and tools no longer advertise `execution.taskSupport`.

### Minor Changes

- [#5131](https://github.com/modelcontextprotocol/servers/pull/5131) [`419200b`](https://github.com/modelcontextprotocol/servers/commit/419200b8a4d1e66c294575930ac7be29d4b37330) [@cliffhall](https://github.com/cliffhall) - Serve the 2026-07-28 protocol revision alongside the 2025 era on stdio, through the SDK's `serveStdio` entry ([#4852](https://github.com/modelcontextprotocol/servers/issues/4852)). A 2026-07-28 client gets `notifications/resources/updated` for `memory://knowledge-graph` on a `subscriptions/listen` stream whose `resourceSubscriptions` name it; 2025-era clients still subscribe with `resources/subscribe`.

## 1.0.0

The first semantic version, resuming semver after the date-stamped releases (last `2026.8.31`). It describes everything since `2026.8.31`, and is the last release of the legacy-era server, on the 1.x MCP SDK.

### Patch Changes

- [#5008](https://github.com/modelcontextprotocol/servers/pull/5008) [`bb8aa6f`](https://github.com/modelcontextprotocol/servers/commit/bb8aa6fd73b2a2fd68bc7084292296d2b0084780) [@cliffhall](https://github.com/cliffhall) - `create_entities` now reports the entities it skipped because their name already exists (or repeats earlier in the same call): the structured result lists them in a new optional `skipped` array, a second text item names them and points to `add_observations`, and the tool description says so. Skipped entities are still not created and their observations are still not added ([#4887](https://github.com/modelcontextprotocol/servers/issues/4887)).

- [#4970](https://github.com/modelcontextprotocol/servers/pull/4970) [`a8127ba`](https://github.com/modelcontextprotocol/servers/commit/a8127ba956c12c7f6597b43765f1f7a68aee0d7e) [@cliffhall](https://github.com/cliffhall) - Build the server with an exported `createServer()` factory and start stdio only when the package is run as a program, so importing the module no longer starts a server. Behavior over stdio is unchanged.

- [#5037](https://github.com/modelcontextprotocol/servers/pull/5037) [`7be08e9`](https://github.com/modelcontextprotocol/servers/commit/7be08e97f399721c215de52bfb74a5030c20f78f) [@cliffhall](https://github.com/cliffhall) - Two server processes sharing one memory file no longer silently discard each other's writes: every write tool now holds an exclusive lock file (`<memory file>.lock`) while it reads, changes and saves the graph, and a lock left by a crashed server is recovered automatically ([#4797](https://github.com/modelcontextprotocol/servers/issues/4797)).

- [#4937](https://github.com/modelcontextprotocol/servers/pull/4937) [`478db6a`](https://github.com/modelcontextprotocol/servers/commit/478db6a5d5bc0bec3196e2c8c9461ec1597ded34) [@cliffhall](https://github.com/cliffhall) - Internal: `ensureMemoryFilePath` accepts the directory its default files live in, so the server's tests no longer write into the package directory. No change to how the server chooses or migrates its memory file.

- [#5035](https://github.com/modelcontextprotocol/servers/pull/5035) [`2b1305f`](https://github.com/modelcontextprotocol/servers/commit/2b1305fc0db794cdf1bd57ca83d13fb8a195e869) [@cliffhall](https://github.com/cliffhall) - Lines in the memory file that the server cannot read (malformed JSON, an entity or relation that fails validation, an unknown record type) are no longer deleted by the next write. They are still left out of the graph, and are now written back unchanged after the graph's own lines.

- [#5053](https://github.com/modelcontextprotocol/servers/pull/5053) [`c63255a`](https://github.com/modelcontextprotocol/servers/commit/c63255ae9616b110d6089fa343fcfdf3f5def534) [@cliffhall](https://github.com/cliffhall) - Stop shipping the compiled test helper `dist/__tests__/helpers.js` in the published package: the build now excludes everything under `__tests__/`, not just `*.test.ts`.

- [#5013](https://github.com/modelcontextprotocol/servers/pull/5013) [`819ae90`](https://github.com/modelcontextprotocol/servers/commit/819ae904cc08ab0b208ccb91addc3169b3ece85b) [@cliffhall](https://github.com/cliffhall) - Saving the knowledge graph keeps the memory file's permission bits (an operator's `0600` no longer comes back `0644`), and a write to a read-only memory file now fails with `EACCES` instead of silently replacing it ([#4827](https://github.com/modelcontextprotocol/servers/issues/4827)).

- [#5087](https://github.com/modelcontextprotocol/servers/pull/5087) [`09edf63`](https://github.com/modelcontextprotocol/servers/commit/09edf633b93cdaf094ba43622294d587afcd1023) [@cliffhall](https://github.com/cliffhall) - Require `@modelcontextprotocol/sdk` 1.31.0 or later (was `^1.30.0`), so an install can no longer resolve an SDK version affected by GHSA-6qxp-vccf-f47h. The advisory concerns the SDK's OAuth client, which this server does not use.
