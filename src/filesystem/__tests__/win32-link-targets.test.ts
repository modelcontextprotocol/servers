// How path validation reads a symlink's target on Windows, characterized on
// any host: `path` is replaced by `path.win32`, `process.platform` reads
// "win32", and the file system is mocked. Two target forms exist only there:
// one rooted on the current drive (`\foo`), which the OS places on the drive
// of the symlink's own directory, and a drive-relative one (`C:foo`), which
// only the OS can place, so it is resolved by realpath as the fixed string the
// symlink spells and admitted only if that lands inside.

import type { PathLike, Stats } from "fs";
import {
  afterAll,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";

vi.mock("path", async () => {
  const actual = await vi.importActual<typeof import("path")>("path");
  return { ...actual.win32, default: actual.win32 };
});
vi.mock("fs/promises");

const fs = (await import("fs/promises")).default;
const { validatePath } = await import("../lib.js");

const mockFs = vi.mocked(fs);
const mockReadlink = vi.mocked(
  fs.readlink as (path: PathLike) => Promise<string>,
);
const mockReaddirNames = vi.mocked(
  fs.readdir as (path: PathLike) => Promise<string[]>,
);

const realPlatform = process.platform;
beforeAll(() => {
  Object.defineProperty(process, "platform", { value: "win32" });
});
afterAll(() => {
  Object.defineProperty(process, "platform", { value: realPlatform });
});

const directory = {
  isSymbolicLink: () => false,
  isDirectory: () => true,
} as Stats;
const symlink = { isSymbolicLink: () => true } as Stats;
const enoent = () =>
  Object.assign(new Error("ENOENT"), {
    code: "ENOENT",
  }) as NodeJS.ErrnoException;

/**
 * A file system holding the given entries (path → stats) and symlinks
 * (path → raw target), where realpath answers from `real` or echoes the path.
 */
function fileSystem(
  entries: Record<string, Stats>,
  links: Record<string, string>,
  real: Record<string, string> = {},
) {
  mockFs.lstat.mockImplementation((async (p: PathLike) => {
    const key = p.toString();
    if (key in links) return symlink;
    if (key in entries) return entries[key];
    throw enoent();
  }) as typeof fs.lstat);
  mockReadlink.mockImplementation(async (p: PathLike) => links[p.toString()]);
  mockFs.realpath.mockImplementation((async (p: PathLike) => {
    const key = p.toString();
    if (key in real) return real[key];
    if (key in entries || key.endsWith(":\\allowed")) return key;
    throw enoent();
  }) as typeof fs.realpath);
  mockReaddirNames.mockResolvedValue([]);
}

describe("symlink targets on Windows", () => {
  beforeEach(() => {
    vi.resetAllMocks();
  });

  it("places a target rooted on the current drive on the symlink's drive", async () => {
    fileSystem(
      { "D:\\allowed\\target": directory },
      { "D:\\allowed\\link": "\\allowed\\target" },
    );
    await expect(
      validatePath("D:\\allowed\\link\\new.txt", ["D:\\allowed"], "read"),
    ).resolves.toBe("D:\\allowed\\target\\new.txt");
  });

  it("refuses a target rooted on the current drive that leaves", async () => {
    fileSystem({}, { "D:\\allowed\\link": "\\elsewhere" });
    await expect(
      validatePath("D:\\allowed\\link\\x", ["D:\\allowed"], "read"),
    ).rejects.toThrow(
      "Access denied - path outside allowed directories: D:\\allowed\\link\\x not in D:\\allowed",
    );
    expect(mockFs.realpath).toHaveBeenCalledWith("D:\\elsewhere");
  });

  it("resolves a drive-relative target as the fixed string it is", async () => {
    fileSystem(
      { "C:\\allowed\\real": directory },
      { "C:\\allowed\\link": "C:real" },
      { "C:real": "C:\\allowed\\real" },
    );
    await expect(
      validatePath("C:\\allowed\\link\\new.txt", ["C:\\allowed"], "read"),
    ).resolves.toBe("C:\\allowed\\real\\new.txt");
    expect(mockFs.realpath).toHaveBeenCalledWith("C:real");
  });

  it("refuses a drive-relative target that lands outside", async () => {
    fileSystem(
      {},
      { "C:\\allowed\\link": "E:secret" },
      { "E:secret": "E:\\secret" },
    );
    await expect(
      validatePath("C:\\allowed\\link", ["C:\\allowed"], "read"),
    ).rejects.toThrow(
      "Access denied - path outside allowed directories: C:\\allowed\\link not in C:\\allowed",
    );
  });
});
