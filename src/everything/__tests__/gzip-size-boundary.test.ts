/**
 * The exact boundary of `GZIP_MAX_FETCH_SIZE` in `gzip-file-as-resource`
 * (#5830): a body of exactly the limit is in, one byte more is out. The limit
 * is checked twice, against the declared `Content-Length` and against the
 * bytes read, so each size is served both ways; a `data:` URL goes through the
 * second check too, down to a body of zero bytes.
 *
 * The tool reads its environment once, when its module loads, so this file
 * sets a 16-byte limit before it imports the server. It is apart from
 * `gzip-limits.test.ts` because that file also sets a 150 ms fetch deadline,
 * which a test that expects a fetch to succeed should not race. The fixture is
 * on loopback, so it also sets `GZIP_ALLOW_PRIVATE_IPS`.
 */
import { createServer as createHttpServer, type Server } from "node:http";
import { once } from "node:events";
import { gunzipSync } from "node:zlib";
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

const LIMIT = 16;
const AT_LIMIT = "a".repeat(LIMIT);
const ONE_OVER = "a".repeat(LIMIT + 1);

let harness: typeof import("./harness.js");
let http: Server;
let base: string;

beforeAll(async () => {
  vi.stubEnv("GZIP_MAX_FETCH_SIZE", String(LIMIT));
  vi.stubEnv("GZIP_ALLOW_PRIVATE_IPS", "1");
  harness = await import("./harness.js");

  // /declared/<body> and /chunked/<body> serve <body> with and without a
  // Content-Length header.
  http = createHttpServer((req, res) => {
    const [, framing, body] = (req.url ?? "").split("/");
    if (framing === "declared") {
      res.writeHead(200, { "content-length": String(body.length) });
    } else {
      res.writeHead(200, { "transfer-encoding": "chunked" });
    }
    res.end(body);
  });
  http.listen(0, "127.0.0.1");
  await once(http, "listening");
  const address = http.address();
  if (address === null || typeof address === "string")
    throw new Error("no port");
  base = `http://127.0.0.1:${address.port}`;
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

async function gzip(data: string) {
  session = await harness.connect();
  return session.client.callTool({
    name: "gzip-file-as-resource",
    arguments: { name: "boundary.gz", data, outputType: "resource" },
  });
}

/** The fetched bytes, as the client gets them back from the gzipped result. */
async function fetched(data: string): Promise<string> {
  const [block] = harness.contentOf(await gzip(data));
  const { resource } = harness.contentOfType(block, "resource");
  if (!("blob" in resource)) throw new Error("expected a blob resource");
  return gunzipSync(Buffer.from(resource.blob, "base64")).toString();
}

describe("gzip-file-as-resource at the size limit", () => {
  it("fetches a body that declares exactly the limit", async () => {
    expect(await fetched(`${base}/declared/${AT_LIMIT}`)).toBe(AT_LIMIT);
  });

  it("fetches a body of exactly the limit that declares no length", async () => {
    expect(await fetched(`${base}/chunked/${AT_LIMIT}`)).toBe(AT_LIMIT);
  });

  it("accepts a data: URL of exactly the limit", async () => {
    expect(await fetched(`data:text/plain,${AT_LIMIT}`)).toBe(AT_LIMIT);
  });

  it("accepts a data: URL of zero bytes", async () => {
    expect(await fetched("data:text/plain,")).toBe("");
  });

  it("refuses a body that declares one byte over the limit", async () => {
    const url = `${base}/declared/${ONE_OVER}`;
    const result = await gzip(url);
    expect(result.isError).toBe(true);
    expect(harness.textOf(harness.contentOf(result)[0])).toBe(
      `Content-Length for ${url} exceeds max of ${LIMIT}: ${LIMIT + 1}`,
    );
  });

  it.each([
    ["a body that declares no length", () => `${base}/chunked/${ONE_OVER}`],
    ["a data: URL", () => `data:text/plain,${ONE_OVER}`],
  ])("refuses %s, one byte over the limit", async (_, urlOf) => {
    const url = urlOf();
    const result = await gzip(url);
    expect(result.isError).toBe(true);
    expect(harness.textOf(harness.contentOf(result)[0])).toBe(
      `Response from ${url} exceeds ${LIMIT} bytes`,
    );
  });
});
