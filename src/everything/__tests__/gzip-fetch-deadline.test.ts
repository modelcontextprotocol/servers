/**
 * Characterizes `GZIP_MAX_FETCH_TIME_MILLIS`, the deadline on a
 * `gzip-file-as-resource` fetch. The tool reads its environment once, when its
 * module loads, so a deadline short enough to test covers every fetch in the
 * file that sets it. On a busy machine even a loopback fetch can outlast it
 * (#5937), so this file holds only a fetch that must be aborted: a test that
 * expects one to complete belongs in a file that leaves the deadline at its
 * default, such as `gzip-limits.test.ts`. The fixture is on loopback, so the
 * file also sets `GZIP_ALLOW_PRIVATE_IPS`.
 */
import { createServer as createHttpServer, type Server } from "node:http";
import { once } from "node:events";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import type { Session } from "./harness.js";

let harness: typeof import("./harness.js");
let http: Server;
let url: string;

beforeAll(async () => {
  vi.stubEnv("GZIP_MAX_FETCH_TIME_MILLIS", "150");
  vi.stubEnv("GZIP_ALLOW_PRIVATE_IPS", "1");
  harness = await import("./harness.js");

  http = createHttpServer(() => {}); // takes the request and never answers
  http.listen(0, "127.0.0.1");
  await once(http, "listening");
  const address = http.address();
  if (address === null || typeof address === "string")
    throw new Error("no port");
  url = `http://127.0.0.1:${address.port}/hang`;
});

afterAll(async () => {
  vi.unstubAllEnvs();
  http.closeAllConnections();
  await new Promise((resolve) => http.close(resolve));
});

let session: Session | undefined;

afterEach(async () => {
  await session?.close();
  session = undefined;
});

describe("gzip-file-as-resource fetch deadline", () => {
  it("aborts a fetch that takes longer than GZIP_MAX_FETCH_TIME_MILLIS", async () => {
    session = await harness.connect();
    const result = await session.client.callTool({
      name: "gzip-file-as-resource",
      arguments: { name: "hang.gz", data: url },
    });
    expect(harness.textOf(harness.contentOf(result)[0])).toBe(
      `Fetching ${url} took more than 150 ms and was aborted.`,
    );
  });
});
