/**
 * Pins what `gzip-file-as-resource` does when `GZIP_MAX_FETCH_SIZE` or
 * `GZIP_MAX_FETCH_TIME_MILLIS` holds a value that cannot be used as a limit
 * (#5642): it falls back to the documented default (10 MiB, 30000 ms) and
 * writes a one-line warning to stderr, never stdout, which carries the stdio
 * transport's messages. Before the fix the value parsed to NaN, so the size
 * cap silently stopped applying and every fetch timed out at once.
 *
 * The tool reads both variables once, when its module loads, so this file
 * sets them, and spies on stdout and stderr, before it imports the server
 * (vitest gives each test file its own module graph). The spies also keep the
 * expected warnings off the console. The fixture is on loopback, so the file
 * sets `GZIP_ALLOW_PRIVATE_IPS` too. `limitFromEnv`'s other unusable inputs
 * are covered by calling it directly.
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
  type MockInstance,
} from "vitest";
import type { Session } from "./harness.js";

const TEN_MIB = 10 * 1024 * 1024;

let harness: typeof import("./harness.js");
let limitFromEnv: typeof import("../tools/gzip-file-as-resource.js").limitFromEnv;
let http: Server;
let base: string;
let stderr: MockInstance<typeof process.stderr.write>;
let stdout: MockInstance<typeof process.stdout.write>;
// What the module wrote while it loaded, captured before any test runs.
let stderrAtLoad: string;
let stdoutAtLoad: string;

function written(spy: MockInstance): string {
  return spy.mock.calls.map((call) => String(call[0])).join("");
}

beforeAll(async () => {
  vi.stubEnv("GZIP_MAX_FETCH_SIZE", "not-a-number");
  vi.stubEnv("GZIP_MAX_FETCH_TIME_MILLIS", "30s");
  vi.stubEnv("GZIP_ALLOW_PRIVATE_IPS", "1");
  stderr = vi.spyOn(process.stderr, "write").mockImplementation(() => true);
  stdout = vi.spyOn(process.stdout, "write").mockImplementation(() => true);
  try {
    harness = await import("./harness.js");
    ({ limitFromEnv } = await import("../tools/gzip-file-as-resource.js"));
  } finally {
    stderrAtLoad = written(stderr);
    stdoutAtLoad = written(stdout);
    stdout.mockRestore();
  }

  http = createHttpServer((req, res) => {
    if (req.url === "/big") {
      res.writeHead(200, { "content-length": String(TEN_MIB + 1) });
      res.end(Buffer.alloc(TEN_MIB + 1, 0x61));
      return;
    }
    if (req.url === "/slow") {
      // Slower than the 1 ms a NaN timeout collapses to, far inside 30 s.
      setTimeout(() => res.end("slow"), 200);
      return;
    }
    res.end("small");
  });
  http.listen(0);
  await once(http, "listening");
  const address = http.address();
  if (address === null || typeof address === "string")
    throw new Error("no port");
  base = `http://127.0.0.1:${address.port}`;
});

afterAll(async () => {
  stderr.mockRestore();
  vi.unstubAllEnvs();
  http.closeAllConnections();
  await new Promise((resolve) => http.close(resolve));
});

const sessions: Session[] = [];

afterEach(async () => {
  await Promise.all(sessions.splice(0).map((s) => s.close()));
});

async function gzip(path: string, name: string) {
  const s = await harness.connect();
  sessions.push(s);
  return s.client.callTool({
    name: "gzip-file-as-resource",
    arguments: { name, data: `${base}${path}` },
  });
}

describe("gzip-file-as-resource with unusable limit values", () => {
  it("warns on stderr for each variable, naming the default it uses", () => {
    expect(stderrAtLoad).toContain(
      'Warning: GZIP_MAX_FETCH_SIZE="not-a-number" is not a whole number from 0 to 9007199254740991; using the default, 10485760.\n',
    );
    expect(stderrAtLoad).toContain(
      'Warning: GZIP_MAX_FETCH_TIME_MILLIS="30s" is not a whole number from 0 to 2147483647; using the default, 30000.\n',
    );
  });

  it("writes nothing to stdout, which the stdio transport owns", () => {
    expect(stdoutAtLoad).toBe("");
  });

  it("still fetches a small file (the tool itself works)", async () => {
    const result = await gzip("/small", "small.txt.gz");
    expect(result.isError).toBeFalsy();
  });

  it("refuses a fetch larger than the documented 10 MiB cap", async () => {
    const result = await gzip("/big", "big.bin.gz");
    expect(result.isError).toBe(true);
    expect(harness.textOf(harness.contentOf(result)[0])).toBe(
      `Content-Length for ${base}/big exceeds max of ${TEN_MIB}: ${TEN_MIB + 1}`,
    );
  });

  it("gives a fetch the documented 30 s, not the 1 ms a NaN timeout means", async () => {
    const result = await gzip("/slow", "slow.txt.gz");
    expect(result.isError).toBeFalsy();
  });
});

describe("limitFromEnv", () => {
  it.each([
    ["0", 0],
    ["16", 16],
    [" 150 ", 150],
    ["2147483647", 2147483647],
  ])("uses a whole number in range: %j", (raw, expected) => {
    stderr.mockClear();
    expect(limitFromEnv("LIMIT", raw, 7, 2147483647)).toBe(expected);
    expect(stderr).not.toHaveBeenCalled();
  });

  it("uses the default, silently, when the variable is unset", () => {
    stderr.mockClear();
    expect(limitFromEnv("LIMIT", undefined, 7)).toBe(7);
    expect(stderr).not.toHaveBeenCalled();
  });

  it.each(["", "   ", "10MB", "-1", "1.5", "Infinity", "NaN", "2147483648"])(
    "falls back to the default, with a warning, for %j",
    (raw) => {
      stderr.mockClear();
      expect(limitFromEnv("LIMIT", raw, 7, 2147483647)).toBe(7);
      expect(written(stderr)).toBe(
        `Warning: LIMIT=${JSON.stringify(raw)} is not a whole number from 0 to 2147483647; using the default, 7.\n`,
      );
    },
  );

  it("bounds a limit by MAX_SAFE_INTEGER when no maximum is given", () => {
    stderr.mockClear();
    expect(limitFromEnv("LIMIT", "1e300", 7)).toBe(7);
    expect(stderr).toHaveBeenCalledOnce();
  });
});
