// The extensions read_media_file recognizes beyond the 11 it started with, and
// what it does with every other file (#5862). The type comes from the extension
// alone, so the bytes here are deliberately not those of any real format: a
// test that passed because of the contents would be testing sniffing, which the
// tool does not do. The original 11 extensions are in server-tools.test.ts.
//
// file-resources.ts keeps a table of its own for resources/read. The last test
// keeps the two from giving one file two different types.

import fs from "fs/promises";
import path from "path";
import { pathToFileURL } from "url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fileResourceContents } from "../file-resources.js";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  type Connected,
} from "./helpers.js";

const BYTES = Buffer.from([0x00, 0x01, 0xfe, 0xff]);
const OOXML = "application/vnd.openxmlformats-officedocument";

const MEDIA: Array<[string, string, "image" | "audio"]> = [
  ["a.apng", "image/apng", "image"],
  ["a.avif", "image/avif", "image"],
  ["a.heic", "image/heic", "image"],
  ["a.heif", "image/heif", "image"],
  ["a.ico", "image/x-icon", "image"],
  ["a.jxl", "image/jxl", "image"],
  ["a.tif", "image/tiff", "image"],
  ["a.TIFF", "image/tiff", "image"],
  ["a.aac", "audio/aac", "audio"],
  ["a.aif", "audio/aiff", "audio"],
  ["a.aiff", "audio/aiff", "audio"],
  ["a.m4a", "audio/mp4", "audio"],
  ["a.mid", "audio/midi", "audio"],
  ["a.midi", "audio/midi", "audio"],
  ["a.oga", "audio/ogg", "audio"],
  ["a.opus", "audio/ogg", "audio"],
];

const OTHER: Array<[string, string]> = [
  ["a.mov", "video/quicktime"],
  ["a.mp4", "video/mp4"],
  ["a.webm", "video/webm"],
  ["a.docx", `${OOXML}.wordprocessingml.document`],
  ["a.gz", "application/gzip"],
  ["a.PDF", "application/pdf"],
  ["a.pptx", `${OOXML}.presentationml.presentation`],
  ["a.xlsx", `${OOXML}.spreadsheetml.sheet`],
  ["a.zip", "application/zip"],
  ["a.csv", "text/csv"],
  ["a.htm", "text/html"],
  ["a.html", "text/html"],
  ["a.json", "application/json"],
  ["a.md", "text/markdown"],
  ["a.txt", "text/plain"],
  ["a.xml", "application/xml"],
];

let dir: string;
let conn: Connected;

beforeEach(async () => {
  // The server logs its roots decision to stderr on every connect.
  quietStderr();
  dir = await makeTempDir("mcp-fs-media-types-");
  conn = await connect([dir]);
});

afterEach(async () => {
  vi.restoreAllMocks();
  await conn.close();
  await fs.rm(dir, { recursive: true, force: true });
});

async function readMedia(name: string, bytes: Buffer = BYTES) {
  const file = path.join(dir, name);
  await fs.writeFile(file, bytes);
  return call(conn.client, "read_media_file", { path: file });
}

/** The embedded resource result expected for `name`. */
function resourceResult(name: string, mimeType: string, bytes: Buffer = BYTES) {
  const block = {
    type: "resource",
    resource: {
      uri: pathToFileURL(path.join(dir, name)).href,
      mimeType,
      blob: bytes.toString("base64"),
    },
  };
  return { content: [block], structuredContent: { content: [block] } };
}

describe("read_media_file MIME types (#5862)", () => {
  it.each(MEDIA)(
    "returns %s as %s in an %s block",
    async (name, mimeType, type) => {
      const block = { type, data: BYTES.toString("base64"), mimeType };
      expect(await readMedia(name)).toEqual({
        content: [block],
        structuredContent: { content: [block] },
      });
    },
  );

  it.each(OTHER)(
    "returns %s as an embedded %s resource",
    async (name, mimeType) => {
      expect(await readMedia(name)).toEqual(resourceResult(name, mimeType));
    },
  );

  it.each(["photo", "a.unknown", ".png"])(
    "returns %s, which has no recognized extension, as octet-stream whatever its contents",
    async (name) => {
      const png = Buffer.from("89504e470d0a1a0a", "hex");
      expect(await readMedia(name, png)).toEqual(
        resourceResult(name, "application/octet-stream", png),
      );
    },
  );

  it("says in its description where the type comes from and what the fallback is", async () => {
    const { tools } = await conn.client.listTools();
    const description = tools.find(
      (t) => t.name === "read_media_file",
    )?.description;
    expect(description).toContain("from the file extension alone");
    expect(description).toContain("application/octet-stream");
    expect(description).toContain("use read_text_file");
  });

  it("gives a file the type resources/read gives it, where that has one", () => {
    const disagreements = [...MEDIA, ...OTHER].flatMap(([name, mimeType]) => {
      const resource = fileResourceContents("file:///a", name, BYTES).mimeType;
      return resource === "application/octet-stream" || resource === mimeType
        ? []
        : [`${name}: ${mimeType} here, ${resource} as a resource`];
    });
    expect(disagreements).toEqual([]);
  });
});
