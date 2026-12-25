# @modelcontextprotocol/server-everything

## 2.5.1

### Patch Changes

- [#6009](https://github.com/modelcontextprotocol/servers/pull/6009) [`73ef42a`](https://github.com/modelcontextprotocol/servers/commit/73ef42a6376f0c19fdfd25e354709cd6a34a4be9) [@cliffhall](https://github.com/cliffhall) - Document that the Events methods need an `Mcp-Name` header over Streamable HTTP. With MCP TypeScript SDK 2.6.0, which a new install of this server already resolves to, an `events/poll`, `events/stream`, `events/subscribe` or `events/unsubscribe` request whose `Mcp-Name` is missing or differs from `params.name` is refused with HTTP 400 and `-32020`. Clients built on SDK 2.5.0 or earlier do not send the header for these methods and need to upgrade or set it. stdio is unaffected.

- [#5999](https://github.com/modelcontextprotocol/servers/pull/5999) [`a817e65`](https://github.com/modelcontextprotocol/servers/commit/a817e6563f8c880d7aab421dff2c98b96f569257) [@cliffhall](https://github.com/cliffhall) - With `MCP_AUTH_TOKENS` set, bind each 2025-era Streamable HTTP session to the principal that initialized it: any other principal's request for that session is answered `404 Session not found`, as if it did not exist.

## 2.5.0

### Minor Changes

- [#5966](https://github.com/modelcontextprotocol/servers/pull/5966) [`5a564d9`](https://github.com/modelcontextprotocol/servers/commit/5a564d9aa75340bd72be0d31f562457d6c77d259) [@cliffhall](https://github.com/cliffhall) - Serve webhook delivery for the Events extension. With the new `MCP_AUTH_TOKENS` variable, the Streamable HTTP transport requires a bearer token and knows which principal is calling; `events/subscribe` and `events/unsubscribe` then work, and `clock-tick` and `custom-event` advertise `webhook`. Deliveries are signed (Standard Webhooks), retried, and sent to `https` URLs on public addresses only; `EVENTS_WEBHOOK_ALLOWED_ORIGINS` admits a local receiver. Without tokens the server serves everyone as before, and the two methods answer `Forbidden` (-32024) instead of -32601. ([#5687](https://github.com/modelcontextprotocol/servers/issues/5687))

### Patch Changes

- [#5938](https://github.com/modelcontextprotocol/servers/pull/5938) [`d939209`](https://github.com/modelcontextprotocol/servers/commit/d939209664180cab4c70537c471034815f4b4f50) [@cliffhall](https://github.com/cliffhall) - `resource-prompt` answers a `resourceType` or `resourceId` value it does not accept with `-32602` (Invalid params) rather than `-32603` (Internal error). The messages are unchanged ([#5855](https://github.com/modelcontextprotocol/servers/issues/5855)).

- [#5952](https://github.com/modelcontextprotocol/servers/pull/5952) [`22c25f4`](https://github.com/modelcontextprotocol/servers/commit/22c25f404efb75eead230acb452de77ae857859c) [@cliffhall](https://github.com/cliffhall) - A 2025-era Streamable HTTP session is no longer ended as idle while a request it accepted is still running and the client's connection has dropped. The idle clock now starts when the request is answered or cancelled, so the client can resume the stream with `Last-Event-ID` and collect the result.

## 2.4.1

### Patch Changes

- [#5714](https://github.com/modelcontextprotocol/servers/pull/5714) [`ac38a2c`](https://github.com/modelcontextprotocol/servers/commit/ac38a2c3036f2b5e6c919df51e203f9032aa029d) [@cliffhall](https://github.com/cliffhall) - Ship the repository's `LICENSE` in the npm package, which `package.json` already pointed at but the tarball left out, and correct the README's license section, which said MIT only, to describe the MIT to Apache-2.0 transition terms in that file.

- [#5773](https://github.com/modelcontextprotocol/servers/pull/5773) [`a596a42`](https://github.com/modelcontextprotocol/servers/commit/a596a42843426aff485b0e42e835402896999d18) [@cliffhall](https://github.com/cliffhall) - Fix a resource handling issue in `gzip-file-as-resource`.

- [#5703](https://github.com/modelcontextprotocol/servers/pull/5703) [`f4acaa5`](https://github.com/modelcontextprotocol/servers/commit/f4acaa5f7b30a477167a1a98c995dcaf47e96f15) [@cliffhall](https://github.com/cliffhall) - `gzip-file-as-resource`: a `GZIP_MAX_FETCH_SIZE` or `GZIP_MAX_FETCH_TIME_MILLIS` value that is not a whole number (such as `10MB`, an empty string or a negative) now falls back to the documented default, with a one-line warning on stderr, instead of silently removing the size cap and aborting every fetch at once.

## 2.4.0

### Minor Changes

- [#5652](https://github.com/modelcontextprotocol/servers/pull/5652) [`21f18cb`](https://github.com/modelcontextprotocol/servers/commit/21f18cb4c695893f644d29ec512edf9e4d41c9df) [@cliffhall](https://github.com/cliffhall) - Serve the Events extension (`io.modelcontextprotocol/events`, SEP-3415) on protocol version 2026-07-28: `events/list`, `events/poll` and `events/stream`, with a replayable `clock-tick` event type (poll and push) and an emit-only `custom-event` (push), raised by the new `trigger-event` tool. Webhook delivery is not offered.

- [#5630](https://github.com/modelcontextprotocol/servers/pull/5630) [`a1137b8`](https://github.com/modelcontextprotocol/servers/commit/a1137b8e3be028baa193e4c03d396c6e78ec78ef) [@cliffhall](https://github.com/cliffhall) - The Streamable HTTP transport now evicts a 2025-era session that has been idle for 30 minutes: one with no request in flight and no stream open. Until now a session whose client never sent a DELETE stayed in memory, with its server instance, for the life of the process. An evicted session's next request is answered `404 Session not found`, the spec's signal for the client to initialize again. Set the new `SESSION_IDLE_TIMEOUT_MILLIS` environment variable to change the timeout, or to `0` to keep sessions until their client ends them. 2026-07-28 clients have no sessions and are unaffected. Thanks to [Pierpaolo1223](https://github.com/Pierpaolo1223) for the report and the measurements in [#5558](https://github.com/modelcontextprotocol/servers/issues/5558).

## 2.3.1

### Patch Changes

- [#5583](https://github.com/modelcontextprotocol/servers/pull/5583) [`66f641e`](https://github.com/modelcontextprotocol/servers/commit/66f641e9ae2fc7726a9420b15fbf68e0613a254b) [@cliffhall](https://github.com/cliffhall) - Fix GHSA-38j4-j742-j7r3.

## 2.3.0

### Minor Changes

- [#5452](https://github.com/modelcontextprotocol/servers/pull/5452) [`41a758c`](https://github.com/modelcontextprotocol/servers/commit/41a758c288398b7aa2b38f6ddaad43dd60e6498d) [@cliffhall](https://github.com/cliffhall) - The Streamable HTTP and HTTP+SSE transports now bind the loopback interface (`127.0.0.1`) by default instead of every interface, so a server started over HTTP is no longer reachable from other hosts on the network. Set the new `HOST` environment variable to widen the bind deliberately (`HOST=0.0.0.0`); the container image sets it. The listening line now names the bound address and port. Thanks to TheodorNEngoy for the prototype in [#3303](https://github.com/modelcontextprotocol/servers/issues/3303).

### Patch Changes

- [#5475](https://github.com/modelcontextprotocol/servers/pull/5475) [`2a73097`](https://github.com/modelcontextprotocol/servers/commit/2a7309707ce00d340bc8c29288084a1408f14efb) [@cliffhall](https://github.com/cliffhall) - Describe every tool input property in tools/list ([#3669](https://github.com/modelcontextprotocol/servers/issues/3669)). Every filesystem path argument now says how it is resolved and that it must stay inside the allowed directories, and `excludePatterns` says how its globs match (which differs between `directory_tree` and `search_files`). The memory server's top-level array arguments, and the everything server's `resourceType`, gain descriptions, and `get-resource-reference`'s `resourceId` no longer claims to fetch only text resources.

- [#5476](https://github.com/modelcontextprotocol/servers/pull/5476) [`6f16868`](https://github.com/modelcontextprotocol/servers/commit/6f1686851264517f5cec0dde54effa1f68473d44) [@cliffhall](https://github.com/cliffhall) - Raise the `express` dependency floor to `^5.3.0` (monthly dependency refresh).

- [#5478](https://github.com/modelcontextprotocol/servers/pull/5478) [`67b541c`](https://github.com/modelcontextprotocol/servers/commit/67b541cc7c862f67f419c4ab339b9c73e86e9e46) [@cliffhall](https://github.com/cliffhall) - Remove the unused `jszip` dependency. Nothing in the server imports it, so installs no longer pull in jszip and its transitive dependencies.

- [#5449](https://github.com/modelcontextprotocol/servers/pull/5449) [`1fbdd4e`](https://github.com/modelcontextprotocol/servers/commit/1fbdd4eaf948f883e374af0b18cba3b8b7678e8e) [@cliffhall](https://github.com/cliffhall) - `tasks/update` now measures the answers against its 64 KiB limit in UTF-8 bytes rather than string length, so non-ASCII answers can no longer exceed the byte budget.

## 2.2.1

### Patch Changes

- [#5436](https://github.com/modelcontextprotocol/servers/pull/5436) [`ee12fb1`](https://github.com/modelcontextprotocol/servers/commit/ee12fb1446585fe27407d4fe1a0205c3feffefa8) [@cliffhall](https://github.com/cliffhall) - Give the resource `gzip-file-as-resource` creates the light and dark resource icons, like every other resource. A 2025-era client now sees them on the session resource's `resources/list` entry and on the returned link; a 2026-07-28 client sees them on the minted resource link.

## 2.2.0

### Minor Changes

- [#5389](https://github.com/modelcontextprotocol/servers/pull/5389) [`35bed66`](https://github.com/modelcontextprotocol/servers/commit/35bed663e06c5985aafc04c8483baff8cad341e6) [@cliffhall](https://github.com/cliffhall) - Add light- and dark-themed icons (SEP-973) to the server info and to every tool, prompt, resource and resource template, in both protocol eras.

- [#5365](https://github.com/modelcontextprotocol/servers/pull/5365) [`3f867a0`](https://github.com/modelcontextprotocol/servers/commit/3f867a0f70ad5427abe45b7cabc620449c70bb30) [@cliffhall](https://github.com/cliffhall) - Add a resource collection example: reading `demo://resource/collection/summer-specials`, or the `demo://resource/collection/by-category/{category}` template, returns several contents in one `resources/read`, each under its item's own `demo://resource/collection/item/{itemId}` URI, which reads back on its own. Both templates complete their variable.

### Patch Changes

- [#5396](https://github.com/modelcontextprotocol/servers/pull/5396) [`25b4a5d`](https://github.com/modelcontextprotocol/servers/commit/25b4a5dc32911b2054f8a9351aa4058ebd552cd0) [@cliffhall](https://github.com/cliffhall) - `trigger-long-running-operation` now honors cancellation in both protocol eras: a cancelled call clears its pending timer and sends no further progress, so it no longer delays stdio shutdown ([#1124](https://github.com/modelcontextprotocol/servers/issues/1124), [#4846](https://github.com/modelcontextprotocol/servers/issues/4846)).

- [#5350](https://github.com/modelcontextprotocol/servers/pull/5350) [`4b54ad6`](https://github.com/modelcontextprotocol/servers/commit/4b54ad6e330f295d9c7b8701bd52a9fa36095c7e) [@cliffhall](https://github.com/cliffhall) - `resource-prompt` now names the values its arguments accept in `prompts/list`: `resourceType` must be "Text" or "Blob", and `resourceId` must be a positive integer. Prompt arguments carry no schema, so clients had no way to learn these before calling the prompt.

## 2.1.0

### Minor Changes

- [#5293](https://github.com/modelcontextprotocol/servers/pull/5293) [`f0c74aa`](https://github.com/modelcontextprotocol/servers/commit/f0c74aac70ab45d22b7d9e9373cd09460ec3e82e) [@cliffhall](https://github.com/cliffhall) - `get-env` now masks the values of credential-like environment variables (names with a `KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `CREDENTIAL`, `AUTH` or `COOKIE` segment) as `"<redacted>"`. Set `GET_ENV_INCLUDE_SECRETS=1` to return every value unmasked.

- [#5295](https://github.com/modelcontextprotocol/servers/pull/5295) [`344a4bd`](https://github.com/modelcontextprotocol/servers/commit/344a4bdf3914bebb514a8f27196aa96db2e3b828) [@cliffhall](https://github.com/cliffhall) - `gzip-file-as-resource` now refuses to fetch from loopback, private, link-local (cloud metadata) and other non-public addresses, on the caller's URL and on every redirect hop, and applies `GZIP_ALLOWED_DOMAINS` to every hop too. Set `GZIP_ALLOW_PRIVATE_IPS=1` to fetch from a local or private origin as before.

### Patch Changes

- [#5289](https://github.com/modelcontextprotocol/servers/pull/5289) [`d4a8eb0`](https://github.com/modelcontextprotocol/servers/commit/d4a8eb0dd8b889a047938a6be0783923dd174ff1) [@cliffhall](https://github.com/cliffhall) - `trigger-elicitation-request` now summarizes an accepted form by the fields the form actually asks for: it lists the favorite first line and the five enum fields, and no longer reports `color` or `petType`, which the form never defined.

- [#5290](https://github.com/modelcontextprotocol/servers/pull/5290) [`81a1e63`](https://github.com/modelcontextprotocol/servers/commit/81a1e63b261fbe169e7f729aeca0a392b473ded8) [@cliffhall](https://github.com/cliffhall) - `gzip-file-as-resource` now fails with an error naming the URL and HTTP status when the fetch returns a non-2xx response, instead of gzipping the error page as the file.

- [#5297](https://github.com/modelcontextprotocol/servers/pull/5297) [`9130496`](https://github.com/modelcontextprotocol/servers/commit/9130496ad3a64483d4bd9414111327b1dea39fb0) [@cliffhall](https://github.com/cliffhall) - `get-resource-links`: rename the misleading `isOdd` flag to `isText`, and say in its JSDoc and in `docs/features.md` that even IDs are Text resources and odd IDs are Blob resources. The JSDoc headers of `get-resource-links` and `trigger-long-running-operation` now name the tool their file registers. No behavior change.

- [#5298](https://github.com/modelcontextprotocol/servers/pull/5298) [`e220d44`](https://github.com/modelcontextprotocol/servers/commit/e220d444a304630db4eb5acb240a6afc72d220ab) [@cliffhall](https://github.com/cliffhall) - `get-tiny-image` (and `get-annotated-message`'s image) now returns a fully valid PNG: the embedded logo's corrupt `iCCP` color-profile chunk, whose CRC-32 did not match and which strict decoders rejected, is removed. The pixels are unchanged.

## 2.0.1

### Patch Changes

- [#5241](https://github.com/modelcontextprotocol/servers/pull/5241) [`64d488d`](https://github.com/modelcontextprotocol/servers/commit/64d488da642ecef61f3651a7cd565980a010ea5f) [@cliffhall](https://github.com/cliffhall) - Harden request handling in the HTTP transports.

## 2.0.0

### Major Changes

- [#5118](https://github.com/modelcontextprotocol/servers/pull/5118) [`5b400a6`](https://github.com/modelcontextprotocol/servers/commit/5b400a6ec05bd883522665ebeae110bf1a2744ff) [@cliffhall](https://github.com/cliffhall) - Move to the TypeScript SDK v2 packages (`@modelcontextprotocol/server`, `@modelcontextprotocol/node`, and `@modelcontextprotocol/server-legacy` for the deprecated HTTP+SSE transport) from `@modelcontextprotocol/sdk` 1.x ([#4856](https://github.com/modelcontextprotocol/servers/issues/4856)). The task tools `simulate-research-query`, `trigger-sampling-request-async` and `trigger-elicitation-request-async` are removed, and the server no longer advertises the `tasks` capability, because SDK v2 dropped the experimental tasks layer they were built on; they return on the tasks extension in [#4852](https://github.com/modelcontextprotocol/servers/issues/4852). Breaking for clients: the server now requires Node.js 24 or later; over stdio, a single incoming JSON-RPC message larger than 10 MiB now closes the connection (the SDK v2 default read-buffer cap; SDK 1.x buffered without a limit); an unknown tool name is rejected with JSON-RPC error `-32602` instead of returning an `isError` result; error messages no longer carry the `MCP error <code>: ` prefix, and input-validation messages name the field first (`field: message`); tool schemas in `tools/list` declare JSON Schema 2020-12 instead of draft-07; and tools no longer advertise `execution.taskSupport`. The optional `state` argument of `args-prompt` now carries its description.

### Minor Changes

- [#5131](https://github.com/modelcontextprotocol/servers/pull/5131) [`419200b`](https://github.com/modelcontextprotocol/servers/commit/419200b8a4d1e66c294575930ac7be29d4b37330) [@cliffhall](https://github.com/cliffhall) - Serve the 2026-07-28 protocol revision alongside the 2025 era ([#4852](https://github.com/modelcontextprotocol/servers/issues/4852)), over stdio (`serveStdio`) and Streamable HTTP (one `/mcp` endpoint: `createMcpHandler` for 2026-07-28 requests, the existing sessionful transport for 2025-era clients). New for 2026-07-28 clients: `server/discover`, multi-round-trip requests (`input_required`) for the elicitation, sampling and roots tools, `subscriptions/listen` change notifications, cache hints (`ttlMs` / `cacheScope`), and the tasks extension (`io.modelcontextprotocol/tasks`, advertised under `capabilities.extensions`), on which `simulate-research-query`, `trigger-sampling-request-async` and `trigger-elicitation-request-async` return. New tools on both eras: `trigger-multi-step-elicitation` (`requestState` across rounds), `trigger-log-messages` (per-request log levels), `trigger-list-changed`, `trigger-resource-update`, and `get-header-params` (`x-mcp-header` and JSON Schema 2020-12 schemas). `toggle-simulated-logging` and `toggle-subscriber-updates` are offered to 2025-era clients only, labelled deprecated with the roots, sampling and logging tools. For 2025-era clients: `get-roots-list` asks the client for its roots on every call; a failed sampling, elicitation or roots request is reported as `Fulfilling input required by 'tools/call' failed: <message>`; a read of a dynamic resource with an invalid id is answered `-32602` with the URI in `data`; and the toggle tools' messages and the subscription acknowledgements no longer name a session id. `gzip-file-as-resource` limits its `name` argument to 255 characters. The HTTP+SSE transport prints a deprecation warning on start.

## 1.0.0

The first semantic version, resuming semver after the date-stamped releases (last `2026.8.31`). It describes everything since `2026.8.31`, and is the last release of the legacy-era server, on the 1.x MCP SDK.

### Patch Changes

- [#5014](https://github.com/modelcontextprotocol/servers/pull/5014) [`8ea5e05`](https://github.com/modelcontextprotocol/servers/commit/8ea5e0541a448abc10f179dcb7807995336cde6e) [@cliffhall](https://github.com/cliffhall) - Fix the async task tools: `trigger-elicitation-request-async` now stops polling before the 10-minute TTL it requests for the client's task runs out, instead of polling past it and failing on a task the client has expired ([#4986](https://github.com/modelcontextprotocol/servers/issues/4986)); and `trigger-sampling-request-async` reports the status message of a client task that is already finished when it is created, instead of "No message" ([#4987](https://github.com/modelcontextprotocol/servers/issues/4987)). `trigger-elicitation-request-async` had the same flaw and gets the same fix.

- [#5005](https://github.com/modelcontextprotocol/servers/pull/5005) [`63dc92f`](https://github.com/modelcontextprotocol/servers/commit/63dc92f0e95992faf9d3e339cb8a51b1090d138b) [@cliffhall](https://github.com/cliffhall) - Label dynamic blob resources `application/octet-stream`, matching their resource template, instead of `text/plain`. This applies to `resources/read`, the `get-resource-reference` and `get-resource-links` tools, and the `resource-prompt` prompt; blob resource links are now described as "binary blob resource".

- [#5034](https://github.com/modelcontextprotocol/servers/pull/5034) [`6bed4c5`](https://github.com/modelcontextprotocol/servers/commit/6bed4c5f7c219e77fe90b9e4b14cdb9f3f7e9503) [@cliffhall](https://github.com/cliffhall) - Server instructions no longer tell every client to use tools that are registered only for clients declaring a capability; they list those tools and the capability each needs ([#4792](https://github.com/modelcontextprotocol/servers/issues/4792), ported from [#4835](https://github.com/modelcontextprotocol/servers/issues/4835)). `trigger-elicitation-request` and `trigger-elicitation-request-async` are now registered only for clients that support form-mode elicitation, so a client that declared only URL-mode elicitation no longer sees tools it cannot answer ([#4985](https://github.com/modelcontextprotocol/servers/issues/4985)).

- [#5053](https://github.com/modelcontextprotocol/servers/pull/5053) [`c63255a`](https://github.com/modelcontextprotocol/servers/commit/c63255ae9616b110d6089fa343fcfdf3f5def534) [@cliffhall](https://github.com/cliffhall) - Stop shipping the compiled test suite and Vitest config in the published package: the build now excludes `__tests__/`, `*.test.ts`, `*.spec.ts` and `vitest.config.ts`, as the other TypeScript servers' builds do.

- [#5087](https://github.com/modelcontextprotocol/servers/pull/5087) [`09edf63`](https://github.com/modelcontextprotocol/servers/commit/09edf633b93cdaf094ba43622294d587afcd1023) [@cliffhall](https://github.com/cliffhall) - Require `@modelcontextprotocol/sdk` 1.31.0 or later (was `^1.30.0`), so an install can no longer resolve an SDK version affected by GHSA-6qxp-vccf-f47h. The advisory concerns the SDK's OAuth client, which this server does not use.

- [#5032](https://github.com/modelcontextprotocol/servers/pull/5032) [`d4fb2f4`](https://github.com/modelcontextprotocol/servers/commit/d4fb2f4f11efc084d97958dbecefa12c03020bd9) [@cliffhall](https://github.com/cliffhall) - Session resources are now tracked per server, so two sessions that create a session resource with the same name (for example via `gzip-file-as-resource`) no longer evict each other's resource ([#4808](https://github.com/modelcontextprotocol/servers/issues/4808)).

- [#5020](https://github.com/modelcontextprotocol/servers/pull/5020) [`f7af617`](https://github.com/modelcontextprotocol/servers/commit/f7af617ead2d4c7faf10338159a280d6387a1475) [@cliffhall](https://github.com/cliffhall) - The HTTP+SSE transport now answers requests for sessions it cannot serve instead of leaving them hanging or failing with a 500: `POST /message` for an unknown session returns `404` (and `400` with no `sessionId`), and `GET /sse?sessionId=…` returns `409` for a session that already has its stream and `404` for an unknown one. Each carries a JSON-RPC error body.

- [#5006](https://github.com/modelcontextprotocol/servers/pull/5006) [`dbd1b2e`](https://github.com/modelcontextprotocol/servers/commit/dbd1b2e699714074c6355ddf60e1fb832f139d7f) [@cliffhall](https://github.com/cliffhall) - Streamable HTTP: answer an unknown or ended session ID with `404 Not Found` (carrying the request's `id` on a POST) instead of `400`; replay only the resumed stream's events after a `Last-Event-ID`, and refuse an unknown one; close every open session on shutdown.

- [#4970](https://github.com/modelcontextprotocol/servers/pull/4970) [`c449b5e`](https://github.com/modelcontextprotocol/servers/commit/c449b5e71b7c9cc926a39799a2dcf0ec401d3a20) [@cliffhall](https://github.com/cliffhall) - Internal refactor for in-process testing, with no change in behavior: the launcher only starts a transport when run as the binary, and the stdio, SSE and Streamable HTTP transport modules export their start-up (`startStdioServer`, `startSseServer`, `startStreamableHttpServer`, and `createApp()` for the HTTP transports) instead of starting a server when imported.

- [#4936](https://github.com/modelcontextprotocol/servers/pull/4936) [`feb251d`](https://github.com/modelcontextprotocol/servers/commit/feb251d2fd0057570125ba0ba25e98c84f8c5b5c) [@cliffhall](https://github.com/cliffhall) - The HTTP+SSE transport no longer prints "Server is running" and stays up when its port is already in use: it reports the port and exits non-zero, as Streamable HTTP does. Streamable HTTP no longer prints its listening line before that error.
