/**
 * Covers how `gzip-file-as-resource`'s `fetchSafely` buffers a response body
 * it reads in many small chunks: the bytes are copied out of each chunk as it
 * arrives, so the chunk objects the stream hands over are not kept until the
 * end, and the result is still complete and in order.
 *
 * `fetch` is stubbed to answer with a body that hands out one-byte views of a
 * single shared buffer, rewriting that byte before each one. An
 * implementation that keeps the views and joins them at the end sees only the
 * last value written; one that copies each chunk on arrival sees every byte.
 * It runs once with a length the buffer's doubling lands on exactly and once
 * with a length it overshoots, so both ways the result is handed back are
 * exercised. The stream's high-water mark is 0, so the next byte is written only when
 * the reader asks for it, after the previous chunk has been handled. The
 * stubbed host is never looked up in DNS, since private addresses are opted
 * in.
 */
import "./private-ips-opted-in.js";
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
import { connect, contentOf, contentOfType, type Session } from "./harness.js";

const DRIP_HOST = "drip.example";

/** The byte the body carries at `index`. */
const byteAt = (index: number): number => (index * 7 + 3) % 251;

/** A body of `length` one-byte chunks, each a view of the same buffer. */
function dripBody(length: number): ReadableStream<Uint8Array> {
  const shared = new Uint8Array(1);
  let sent = 0;
  return new ReadableStream<Uint8Array>(
    {
      pull(controller) {
        if (sent === length) {
          controller.close();
          return;
        }
        shared[0] = byteAt(sent++);
        controller.enqueue(new Uint8Array(shared.buffer, 0, 1));
      },
    },
    { highWaterMark: 0 },
  );
}

beforeAll(() => {
  const realFetch = globalThis.fetch;
  vi.stubGlobal("fetch", (input: URL, init?: RequestInit) => {
    if (input.hostname !== DRIP_HOST) return realFetch(input, init);
    // The path names the body's length: http://drip.example/<length>
    return Promise.resolve(
      new Response(dripBody(Number(input.pathname.slice(1)))),
    );
  });
});

afterAll(() => {
  vi.unstubAllGlobals();
});

let session: Session | undefined;

afterEach(async () => {
  await session?.close();
  session = undefined;
});

describe("gzip-file-as-resource fetch buffering", () => {
  it.each([
    ["fills the buffer exactly", 4096],
    ["leaves the buffer part full", 4095],
  ])(
    "copies each chunk as it arrives, keeping every byte in order (%s)",
    async (_label, length) => {
      session = await connect();
      const result = await session.client.callTool({
        name: "gzip-file-as-resource",
        arguments: {
          name: "drip.gz",
          data: `http://${DRIP_HOST}/${length}`,
          outputType: "resource",
        },
      });
      const { resource } = contentOfType(contentOf(result)[0], "resource");
      const blob = "blob" in resource ? resource.blob : "";
      const body = gunzipSync(Buffer.from(blob, "base64"));
      const expected = Buffer.from(Array.from({ length }, (_, i) => byteAt(i)));
      expect(body.length).toBe(length);
      expect(body.equals(expected)).toBe(true);
    },
  );
});
