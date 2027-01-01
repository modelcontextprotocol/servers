// edit_file on files that are not valid UTF-8 (#5837). The file used to be
// decoded leniently and written back whole, so every byte that is not valid
// UTF-8, on every line, became U+FFFD while the diff showed only the requested
// edit. Such a file is now refused with its bytes unchanged, dry runs
// included. The other half of the fix is what must NOT be refused: anything
// that decodes and encodes back to the same bytes, which includes a file with
// a byte order mark, one that really contains U+FFFD, and UTF-16 ASCII text
// without a byte order mark (NUL bytes are valid UTF-8). These tests drive
// edit_file over the protocol and compare raw bytes.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  call,
  connect,
  diffOf,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

describe("edit_file and the file's encoding", () => {
  let dir: string;
  let conn: Connected;
  let file: string;

  beforeEach(async () => {
    quietStderr();
    dir = await makeTempDir("mcp-fs-edit-non-utf8-");
    conn = await connect([dir]);
    file = path.join(dir, "file.txt");
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await conn.close();
    await fs.rm(dir, { recursive: true, force: true });
  });

  function edit(oldText: string, newText: string, dryRun = false) {
    return call(conn.client, "edit_file", {
      path: file,
      edits: [{ oldText, newText }],
      dryRun,
    });
  }

  /** `bytes` between two ASCII lines, the last of which the tests edit. */
  function withLines(...bytes: number[]): Buffer {
    return Buffer.concat([
      Buffer.from("line one\n"),
      Buffer.from(bytes),
      Buffer.from("\nline three\n"),
    ]);
  }

  const refused: Array<[string, Buffer]> = [
    // "Привіт", the issue's fixture.
    ["Windows-1251", withLines(0xcf, 0xf0, 0xe8, 0xe2, 0xb3, 0xf2)],
    // "café"
    ["Latin-1", withLines(0x63, 0x61, 0x66, 0xe9)],
    // "日本"
    ["Shift_JIS", withLines(0x93, 0xfa, 0x96, 0x7b)],
    [
      "UTF-16LE with a byte order mark",
      Buffer.from("﻿line one\nline three\n", "utf16le"),
    ],
    [
      "UTF-16BE with a byte order mark",
      Buffer.from("﻿line one\nline three\n", "utf16le").swap16(),
    ],
    [
      "UTF-8 cut inside its last character",
      Buffer.concat([Buffer.from("line three\n"), Buffer.from([0xe2, 0x82])]),
    ],
  ];

  describe.each(refused)("%s", (_name, bytes) => {
    it.each([false, true])(
      "is refused and left unchanged (dryRun: %s)",
      async (dryRun) => {
        await fs.writeFile(file, bytes);
        const result = await edit("line three", "line 3", dryRun);
        expect(result.isError).toBe(true);
        expect(textOf(result)).toContain(
          `Cannot edit ${file}: the file is not valid UTF-8 text. ` +
            "No changes were made.",
        );
        expect((await fs.readFile(file)).equals(bytes)).toBe(true);
      },
    );
  });

  it("is refused for its encoding even when oldText matches nothing", async () => {
    await fs.writeFile(file, withLines(0xe9));
    const result = await edit("not in the file", "x");
    expect(result.isError).toBe(true);
    expect(textOf(result)).toContain("not valid UTF-8 text");
  });

  it("edits the file once it has been converted to UTF-8", async () => {
    await fs.writeFile(file, withLines(0x63, 0x61, 0x66, 0xe9));
    expect((await edit("line three", "line 3")).isError).toBe(true);
    await fs.writeFile(file, "line one\ncafé\nline three\n");
    expect((await edit("line three", "line 3")).isError).toBeFalsy();
    expect(await fs.readFile(file, "utf-8")).toBe("line one\ncafé\nline 3\n");
  });

  const edited: Array<[string, string]> = [
    ["multi-byte characters", "line one\nПривіт 日本 🎉\nline three\n"],
    ["a byte order mark", "﻿line one\r\ncafé\r\nline three\r\n"],
    ["U+FFFD itself", "line one\na � b\nline three\n"],
    ["mixed line endings", "line one\r\ncafé\nline three\r\n"],
  ];

  it.each(edited)(
    "edits valid UTF-8 with %s, changing only the edited text",
    async (_name, text) => {
      await fs.writeFile(file, text);
      const preview = await edit("line three", "line 3", true);
      expect(preview.isError).toBeFalsy();
      expect((await fs.readFile(file)).equals(Buffer.from(text))).toBe(true);

      const result = await edit("line three", "line 3");
      expect(result.isError).toBeFalsy();
      expect(diffOf(result)).toBe(diffOf(preview));
      expect(
        (await fs.readFile(file)).equals(
          Buffer.from(text.replace("line three", "line 3")),
        ),
      ).toBe(true);
    },
  );

  it("keeps the byte order mark when the first line is edited", async () => {
    await fs.writeFile(file, "﻿line one\nline two\n");
    const result = await edit("line one", "line 1");
    expect(result.isError).toBeFalsy();
    expect(await fs.readFile(file, "utf-8")).toBe("﻿line 1\nline two\n");
  });

  it("edits UTF-16 ASCII text without a byte order mark losslessly", async () => {
    // Its NUL bytes are valid UTF-8, so every byte the edit does not name
    // goes back as it was, the CR NUL LF NUL line endings included.
    const utf16 = (text: string) => Buffer.from(text, "utf16le");
    await fs.writeFile(file, utf16("line one\r\nline two\r\n"));
    const result = await edit(
      utf16("two").toString("utf-8"),
      utf16("2").toString("utf-8"),
    );
    expect(result.isError).toBeFalsy();
    expect(
      (await fs.readFile(file)).equals(utf16("line one\r\nline 2\r\n")),
    ).toBe(true);
  });
});
