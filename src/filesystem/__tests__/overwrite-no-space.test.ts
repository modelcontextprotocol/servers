// An overwrite that fails for lack of space must not cost the file its content
// (#5905). write_file and edit_file used to empty the file before writing, so
// on a full disk they left it cut short, and the error did not say so. They
// now write the part past the old end first, undo a write that fails, and say
// whether the file still holds its original content.
//
// A real full disk needs a mount, so a full one is stood in for at fs.write:
// `limitWrites` refuses bytes past a given size, writing what fits first,
// as the kernel does. The outcome is always read back from the real file.

import fs from "fs";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { overwriteFileInDirectory } from "../pinned-directory.js";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

type WriteCallback = (error: Error | null, written?: number) => void;
type Write = (
  fd: number,
  bytes: Buffer,
  offset: number,
  length: number,
  position: number,
  callback: WriteCallback,
) => void;

const UNCHANGED =
  "No changes were made. The file still holds its original content";
const DAMAGED = "The file may be damaged: it could not be restored";

const errno = (code: string) =>
  Object.assign(new Error(`${code}: stand-in`), { code });

const realWrite = fs.write as unknown as Write; // fs.write is overloaded; this is the one overload the server calls.
const realFtruncate = fs.ftruncate;

/** Stand in for fs.write with one function of the arguments the server passes. */
function replaceWrite(write: Write) {
  return vi
    .spyOn(fs, "write")
    .mockImplementation(write as unknown as typeof fs.write); // Same overload as above.
}

/**
 * Let the file grow only to `limit` bytes: what fits is written, as a short
 * write, and a write with no room at all fails with `code`.
 */
function limitWrites(limit: number, code: string = "ENOSPC") {
  return replaceWrite((fd, bytes, offset, length, position, callback) => {
    const room = limit - position;
    if (room <= 0) {
      callback(errno(code));
      return;
    }
    realWrite(fd, bytes, offset, Math.min(length, room), position, callback);
  });
}

let dir: string;
let file: string;

beforeEach(async () => {
  dir = await makeTempDir("mcp-fs-no-space-");
  file = path.join(dir, "notes.txt");
});

afterEach(() => {
  vi.restoreAllMocks();
  fs.rmSync(dir, { recursive: true, force: true });
});

describe("over the protocol, on a disk that fills up past the file's end", () => {
  const original = Array.from(
    { length: 600 },
    (_, i) => `line ${String(i).padStart(4, "0")}: important config value\n`,
  ).join("");
  let conn: Connected;

  beforeEach(async () => {
    quietStderr();
    conn = await connect([dir]);
    fs.writeFileSync(file, original);
  });

  afterEach(() => conn.close());

  const tools: [string, () => Record<string, unknown>][] = [
    [
      "edit_file",
      () => ({
        path: file,
        edits: [
          {
            oldText: "line 0000: important config value",
            newText:
              "line 0000: important config value\n" +
              "# added comment line\n".repeat(600),
          },
        ],
      }),
    ],
    ["write_file", () => ({ path: file, content: original + original })],
  ];

  it.each(tools)(
    "%s leaves the file byte for byte unchanged, and says so",
    async (name, args) => {
      const before = fs.statSync(file);
      limitWrites(original.length + 4096);

      const result = await call(conn.client, name, args());

      expect(result.isError).toBe(true);
      expect(textOf(result)).toContain("ENOSPC");
      expect(textOf(result)).toContain(UNCHANGED);
      expect(fs.readFileSync(file, "utf-8")).toBe(original);
      expect(fs.statSync(file).ino).toBe(before.ino);
    },
  );

  it.each(tools)(
    "%s says the file may be damaged when it cannot be restored",
    async (name, args) => {
      limitWrites(original.length + 4096);
      vi.spyOn(fs, "ftruncate").mockImplementation(((
        _fd: number,
        _length: number,
        callback: (error: Error) => void,
      ) => callback(errno("EIO"))) as typeof fs.ftruncate);

      const result = await call(conn.client, name, args());

      expect(result.isError).toBe(true);
      expect(textOf(result)).toContain("ENOSPC");
      expect(textOf(result)).toContain(DAMAGED);
      expect(textOf(result)).not.toContain("No changes were made");
    },
  );
});

describe("overwriteFileInDirectory", () => {
  const overwrite = (content: string, unchangedFrom?: Buffer) =>
    overwriteFileInDirectory(
      file,
      content,
      fs.lstatSync(file, { bigint: true }),
      undefined,
      unchangedFrom,
    );
  const read = () => fs.readFileSync(file, "utf-8");

  it.each([
    ["longer", "original", "a much longer replacement"],
    ["shorter", "a much longer original", "short"],
    ["the same length", "original", "replaced"],
    ["empty", "original", ""],
    ["written to an empty file", "", "new"],
    // The old end, byte 5, falls inside the second character.
    ["split inside a character at the old end", "12345", "€€€ 日本語 😀"],
  ])("writes content that is %s", async (_name, before, after) => {
    fs.writeFileSync(file, before);
    await overwrite(after);
    expect(read()).toBe(after);
    fs.writeFileSync(file, before);
    await overwrite(after, Buffer.from(before));
    expect(read()).toBe(after);
  });

  it("finishes after short writes", async () => {
    fs.writeFileSync(file, "original");
    const write = replaceWrite((fd, bytes, offset, length, position, done) =>
      realWrite(fd, bytes, offset, Math.min(length, 3), position, done),
    );
    await overwrite("a much longer replacement");
    expect(read()).toBe("a much longer replacement");
    expect(write.mock.calls.length).toBeGreaterThan(2);
  });

  it("writes past the old end before it changes an original byte", async () => {
    fs.writeFileSync(file, "original");
    const positions: number[] = [];
    replaceWrite((fd, bytes, offset, length, position, callback) => {
      positions.push(position);
      realWrite(fd, bytes, offset, length, position, callback);
    });
    const ftruncate = vi.spyOn(fs, "ftruncate");
    await overwrite("replaced, and longer");
    expect(positions).toEqual([8, 0]);
    expect(ftruncate.mock.calls.map((args) => args[1])).toEqual([20]);
  });

  it.each(["EDQUOT", "EFBIG", "EIO"])(
    "undoes a write that fails with %s, and keeps the code",
    async (code) => {
      fs.writeFileSync(file, "original");
      limitWrites(12, code);
      await expect(overwrite("a much longer replacement")).rejects.toThrow(
        expect.objectContaining({
          code,
          message: `Could not write ${file}: ${code}: stand-in. ${UNCHANGED}`,
        }),
      );
      expect(read()).toBe("original");
    },
  );

  // A hole in a sparse file, or any block on a copy-on-write filesystem,
  // needs space to be overwritten.
  it.each([
    ["longer", "original", "a much longer replacement"],
    ["shorter", "a much longer original", "shorter"],
  ])(
    "puts back the bytes already overwritten when %s content fails partway over them",
    async (_name, before, after) => {
      fs.writeFileSync(file, before);
      // The first five bytes can be overwritten; the next cannot.
      replaceWrite((fd, bytes, offset, length, position, callback) => {
        if (position === 5) {
          callback(errno("ENOSPC"));
          return;
        }
        const fits = position === 0 ? Math.min(length, 5) : length;
        realWrite(fd, bytes, offset, fits, position, callback);
      });
      await expect(overwrite(after)).rejects.toThrow(UNCHANGED);
      expect(read()).toBe(before);
    },
  );

  it("says the file may be damaged when the overwritten bytes cannot be put back", async () => {
    fs.writeFileSync(file, "original");
    let full = false;
    replaceWrite((fd, bytes, offset, _length, position, callback) => {
      if (full) {
        callback(errno("ENOSPC"));
        return;
      }
      full = true;
      realWrite(fd, bytes, offset, 3, position, callback);
    });
    await expect(overwrite("replaced")).rejects.toThrow(DAMAGED);
    expect(read()).toBe("repginal");
  });

  it("says the file is unchanged when putting the bytes back fails but they never changed", async () => {
    fs.writeFileSync(file, "original");
    let full = false;
    replaceWrite((fd, bytes, offset, _length, position, callback) => {
      if (full) {
        callback(errno("ENOSPC"));
        return;
      }
      full = true;
      realWrite(fd, bytes, offset, 3, position, callback);
    });
    await expect(overwrite("oriental")).rejects.toThrow(UNCHANGED);
    expect(read()).toBe("original");
  });

  it("does not claim the file is unchanged when it cannot be read back", async () => {
    fs.writeFileSync(file, "original");
    replaceWrite((_fd, _bytes, _offset, _length, _position, callback) => {
      vi.spyOn(fs, "read").mockImplementation(((...args: unknown[]) => {
        (args[args.length - 1] as (error: Error) => void)(errno("EIO"));
      }) as typeof fs.read);
      callback(errno("EIO"));
    });
    await expect(overwrite("replaced")).rejects.toThrow(DAMAGED);
  });

  it("does not claim the file is unchanged when a failed cut lost its end", async () => {
    fs.writeFileSync(file, "a much longer original");
    vi.spyOn(fs, "ftruncate").mockImplementationOnce(((
      fd: number,
      length: number,
      callback: (error: Error) => void,
    ) =>
      realFtruncate(fd, length, () =>
        callback(errno("EIO")),
      )) as typeof fs.ftruncate);
    await expect(overwrite("short")).rejects.toThrow(DAMAGED);
  });

  it("does not claim the file is unchanged when the failed write changed it", async () => {
    fs.writeFileSync(file, "original");
    replaceWrite((fd, bytes, offset, length, position, callback) =>
      realWrite(fd, bytes, offset, length, position, () =>
        callback(errno("EIO")),
      ),
    );
    await expect(overwrite("replaced")).rejects.toThrow(DAMAGED);
  });

  // NFS can report a failed write only here.
  it("says the file may be damaged when closing it after the write fails", async () => {
    fs.writeFileSync(file, "original");
    const realClose = fs.close;
    vi.spyOn(fs, "close").mockImplementationOnce(((
      fd: number,
      callback: (error: Error) => void,
    ) => realClose(fd, () => callback(errno("EDQUOT")))) as typeof fs.close);
    await expect(overwrite("new")).rejects.toThrow(DAMAGED);
  });

  it("reports a close failure as it is when nothing was written", async () => {
    fs.writeFileSync(file, "original");
    const realClose = fs.close;
    vi.spyOn(fs, "close").mockImplementationOnce(((
      fd: number,
      callback: (error: Error) => void,
    ) => realClose(fd, () => callback(errno("EIO")))) as typeof fs.close);
    await expect(
      overwrite("new", Buffer.from("something else")),
    ).rejects.toThrow(/^EIO: stand-in$/);
    expect(read()).toBe("original");
  });
});
