// The read-only checks compare directories by identity as well as by
// spelling. These tests pin that a path reaching a read-only directory (or,
// for a move, a directory above one) under a spelling no recorded string
// names is refused; that create_directory steps down only into the directory
// it created, never through a link; and that the symlinks a read-only
// directory is given through are recorded, so the directories holding them
// count as containing it.
//
// A second spelling of one directory is stood in for with a symlink, and
// fs.realpath is made to keep the requested spelling of paths under it, so
// validation returns a spelling that reaches the directory on disk but
// matches none of the recorded strings.

import { execFileSync } from "child_process";
import fs from "fs/promises";
import fsSync from "fs";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { validatePath } from "../lib.js";
import {
  assertWritable,
  resolveReadOnlyDirectories as resolveRecord,
  type ReadOnlyDirectories,
} from "../read-only-directories.js";
import { createDirectoryInPlace } from "../pinned-directory.js";
import { createServer } from "../server.js";
import { Client, InMemoryTransport } from "@modelcontextprotocol/client";
import { call, makeTempDir, quietStderr, textOf } from "./helpers.js";

const symlinks = process.platform !== "win32";
const realPlatform = process.platform;

let root: string;
let closers: Array<() => Promise<void>>;

/** Resolve the read-only directories, releasing what they hold after the test. */
async function resolveReadOnlyDirectories(
  directories: readonly string[],
): Promise<ReadOnlyDirectories> {
  const record = await resolveRecord(directories);
  closers.push(() => record.close());
  return record;
}

beforeEach(async () => {
  quietStderr();
  root = await makeTempDir("mcp-fs-ro-identity-");
  closers = [];
});

afterEach(async () => {
  Object.defineProperty(process, "platform", { value: realPlatform });
  for (const close of closers.reverse()) await close();
  vi.restoreAllMocks();
  await fs.rm(root, { recursive: true, force: true });
});

/** A client for a server allowing `allowed`, with `readOnly` marked. */
async function connect(
  allowed: string[],
  readOnlyDirectories: ReadOnlyDirectories,
): Promise<Client> {
  const server = createServer(allowed, { readOnlyDirectories });
  const client = new Client({ name: "fs-ro-identity", version: "0.0.0" });
  const [clientTransport, serverTransport] =
    InMemoryTransport.createLinkedPair();
  await Promise.all([
    server.connect(serverTransport),
    client.connect(clientTransport),
  ]);
  closers.push(async () => {
    await client.close();
    await server.close();
  });
  return client;
}

/**
 * Make `alias`, a symlink, behave as a second name of its target, as another
 * spelling of a name does on a case-insensitive volume: that is a directory
 * entry, not a link, so fs.lstat reports what the same path under the target
 * is, and fs.realpath keeps the spelling of any path under it, as Linux's
 * realpath does there.
 */
function realpathKeepsSpelling(alias: string): void {
  const target = fsSync.realpathSync(alias);
  const under = (p: fsSync.PathLike): string | undefined => {
    const requested = String(p);
    if (requested === alias) return target;
    return requested.startsWith(`${alias}${path.sep}`)
      ? path.join(target, requested.slice(alias.length))
      : undefined;
  };
  const realRealpath = fs.realpath.bind(fs);
  vi.spyOn(fs, "realpath").mockImplementation(async (p, opts) => {
    if (under(p) !== undefined) {
      await realRealpath(p, opts);
      return String(p);
    }
    return realRealpath(p, opts);
  });
  const realLstat = fs.lstat.bind(fs);
  vi.spyOn(fs, "lstat").mockImplementation(((
    p: fsSync.PathLike,
    opts?: fsSync.StatOptions,
  ) => realLstat(under(p) ?? p, opts)) as typeof fs.lstat);
}

describe.skipIf(!symlinks)("another spelling of a read-only directory", () => {
  let writable: string;
  let protectedDir: string;
  let alias: string;
  let readOnly: ReadOnlyDirectories;

  beforeEach(async () => {
    writable = path.join(root, "w");
    protectedDir = path.join(writable, "protected");
    // The short name vfat gives "protected"; any second name will do.
    alias = path.join(writable, "PROTEC~1");
    await fs.mkdir(protectedDir, { recursive: true });
    await fs.writeFile(path.join(protectedDir, "config"), "trusted\n");
    readOnly = await resolveReadOnlyDirectories([protectedDir]);
    await fs.symlink(protectedDir, alias);
    realpathKeepsSpelling(alias);
  });

  it("comes back from validation in a spelling no recorded string names", async () => {
    expect(await validatePath(path.join(alias, "x"), [writable], "read")).toBe(
      path.join(alias, "x"),
    );
  });

  it("refuses a write through it", async () => {
    await expect(
      validatePath(path.join(alias, "config"), [writable], "write", readOnly),
    ).rejects.toThrow(
      `Access denied - read-only directory: ${path.join(alias, "config")} is in ${protectedDir}`,
    );
    await expect(
      validatePath(
        path.join(alias, "new", "deeper"),
        [writable],
        "write",
        readOnly,
      ),
    ).rejects.toThrow("Access denied - read-only directory");
  });

  it("refuses to move it, out or back in", async () => {
    await expect(
      validatePath(alias, [writable], "move", readOnly),
    ).rejects.toThrow(`is in ${protectedDir}`);
  });

  it("refuses move_file on it over the protocol, and leaves it in place", async () => {
    const client = await connect([writable], readOnly);
    const moved = await call(client, "move_file", {
      source: alias,
      destination: path.join(writable, "moved"),
    });
    expect(moved.isError).toBe(true);
    expect(textOf(moved)).toContain("Access denied - read-only directory");
    expect(fsSync.existsSync(alias)).toBe(true);
    expect(fsSync.existsSync(path.join(writable, "moved"))).toBe(false);
  });

  it("still writes beside it", async () => {
    const beside = path.join(writable, "beside.txt");
    await expect(
      validatePath(beside, [writable], "write", readOnly),
    ).resolves.toBe(beside);
  });
});

describe.skipIf(!symlinks)(
  "another spelling of a read-only directory's ancestor",
  () => {
    it("refuses to move the ancestor through it", async () => {
      const writable = path.join(root, "w");
      const vault = path.join(writable, "a", "vault");
      await fs.mkdir(vault, { recursive: true });
      const readOnly = await resolveReadOnlyDirectories([vault]);
      const alias = path.join(writable, "A~1");
      await fs.symlink(path.join(writable, "a"), alias);
      realpathKeepsSpelling(alias);
      await expect(
        validatePath(alias, [writable], "move", readOnly),
      ).rejects.toThrow(`${alias} contains ${vault}`);
      // A write elsewhere under the ancestor stays allowed.
      await expect(
        validatePath(
          path.join(alias, "note.txt"),
          [writable],
          "write",
          readOnly,
        ),
      ).resolves.toBe(path.join(alias, "note.txt"));
    });
  },
);

describe.skipIf(!symlinks)(
  "another spelling of a directory holding a link on the way",
  () => {
    it("refuses to move it", async () => {
      // given = w/l1/ro, with w/l1 -> w/sub/l2 and w/sub/l2 -> w/real.
      const writable = path.join(root, "w");
      await fs.mkdir(path.join(writable, "real", "ro"), { recursive: true });
      await fs.mkdir(path.join(writable, "sub"));
      await fs.symlink(
        path.join(writable, "real"),
        path.join(writable, "sub", "l2"),
      );
      await fs.symlink(path.join("sub", "l2"), path.join(writable, "l1"));
      const readOnly = await resolveReadOnlyDirectories([
        path.join(writable, "l1", "ro"),
      ]);
      const alias = path.join(writable, "SUB~1");
      await fs.symlink(path.join(writable, "sub"), alias);
      realpathKeepsSpelling(alias);
      await expect(
        validatePath(alias, [writable], "move", readOnly),
      ).rejects.toThrow(
        `${alias} contains ${path.join(writable, "real", "ro")}`,
      );
    });
  },
);

/** How many descriptors this process holds open on the directory at `p`. */
function heldOn(p: string): number {
  const { dev, ino } = fsSync.statSync(p, { bigint: true });
  return fsSync.readdirSync("/dev/fd").filter((fd) => {
    try {
      const held = fsSync.fstatSync(Number(fd), { bigint: true });
      return held.dev === dev && held.ino === ino;
    } catch {
      return false; // the descriptor readdir itself used, now closed
    }
  }).length;
}

describe.skipIf(!symlinks)("the directories an identity is read from", () => {
  it("are held open until close(), so the identity stays valid", async () => {
    const vault = path.join(root, "vault");
    await fs.mkdir(vault);
    expect(heldOn(vault)).toBe(0);
    const readOnly = await resolveRecord([vault]);
    expect(heldOn(vault)).toBe(1);
    await readOnly.close();
    expect(heldOn(vault)).toBe(0);
  });

  it("hold each directory holding a link on the way too", async () => {
    const writable = path.join(root, "w");
    await fs.mkdir(path.join(writable, "real", "ro"), { recursive: true });
    await fs.symlink(path.join(writable, "real"), path.join(writable, "l1"));
    const readOnly = await resolveRecord([path.join(writable, "l1", "ro")]);
    expect(heldOn(writable)).toBe(1);
    expect(heldOn(path.join(writable, "real", "ro"))).toBe(1);
    await readOnly.close();
    expect(heldOn(writable)).toBe(0);
  });

  it("refuses a FIFO at once, without opening it", async () => {
    const fifo = path.join(root, "fifo");
    execFileSync("mkfifo", [fifo]);
    await expect(resolveRecord([fifo])).rejects.toThrow("not a directory");
  }, 2_000);

  // Root reads any directory, so the refusal to open cannot be staged.
  const asRoot = process.getuid?.() === 0;

  it.skipIf(asRoot)(
    "start with a read-only directory that may be entered but not read",
    async () => {
      const vault = path.join(root, "vault");
      await fs.mkdir(vault);
      await fs.chmod(vault, 0o311);
      try {
        const readOnly = await resolveRecord([vault]);
        expect(readOnly.identities.size).toBe(1);
        await expect(
          assertWritable(path.join(vault, "x"), readOnly),
        ).rejects.toThrow("Access denied - read-only directory");
        await readOnly.close();
      } finally {
        await fs.chmod(vault, 0o755);
      }
    },
  );

  it.skipIf(asRoot)(
    "start with a directory holding a link on the way that may be entered but not read",
    async () => {
      const holder = path.join(root, "holder");
      await fs.mkdir(path.join(root, "real", "ro"), { recursive: true });
      await fs.mkdir(holder);
      await fs.symlink(path.join(root, "real"), path.join(holder, "link"));
      await fs.chmod(holder, 0o311);
      try {
        const readOnly = await resolveRecord([path.join(holder, "link", "ro")]);
        await expect(assertWritable(holder, readOnly, "move")).rejects.toThrow(
          "Access denied - read-only directory",
        );
        await readOnly.close();
      } finally {
        await fs.chmod(holder, 0o755);
      }
    },
  );

  it("are released when a later directory cannot be resolved", async () => {
    const vault = path.join(root, "vault");
    await fs.mkdir(vault);
    await expect(
      resolveRecord([vault, path.join(root, "missing")]),
    ).rejects.toThrow("is not an existing directory");
    expect(heldOn(vault)).toBe(0);
  });
});

describe("assertWritable by identity", () => {
  it("skips the identity walk when no read-only directory has one", async () => {
    const stat = vi.spyOn(fs, "stat");
    await assertWritable(path.join(root, "x"), {
      directories: [],
      spellings: [],
      identities: new Map(),
      ancestors: new Map(),
      close: async () => {},
    });
    expect(stat).not.toHaveBeenCalled();
  });

  it("reports a stat failure other than a missing entry", async () => {
    const vault = path.join(root, "vault");
    await fs.mkdir(vault);
    const readOnly = await resolveReadOnlyDirectories([vault]);
    vi.spyOn(fs, "stat").mockRejectedValueOnce(
      Object.assign(new Error("EACCES: stand-in"), { code: "EACCES" }),
    );
    await expect(
      assertWritable(path.join(root, "other"), readOnly),
    ).rejects.toThrow("EACCES");
  });

  it("records no identity for a volume that reports no inode (Windows, which stats the path)", async () => {
    const vault = path.join(root, "vault");
    await fs.mkdir(vault);
    Object.defineProperty(process, "platform", { value: "win32" });
    const realStat = fs.stat.bind(fs);
    vi.spyOn(fs, "stat").mockImplementation((async (
      p: fsSync.PathLike,
      opts?: fsSync.StatOptions,
    ) => {
      const stats = await realStat(p, { ...opts, bigint: true });
      return Object.assign(stats, { ino: 0n });
    }) as typeof fs.stat);
    const readOnly = await resolveReadOnlyDirectories([vault]);
    expect(readOnly.identities.size).toBe(0);
    expect(readOnly.ancestors.size).toBe(0);
    await expect(
      assertWritable(path.join(root, "other"), readOnly),
    ).resolves.toBeUndefined();
  });
});

describe.skipIf(!symlinks)(
  "a read-only directory named through symlinks",
  () => {
    let writable: string;
    let given: string;

    beforeEach(async () => {
      // given = w/l1/ro, with w/l1 -> w/sub/l2 and w/sub/l2 -> w/real.
      writable = path.join(root, "w");
      await fs.mkdir(path.join(writable, "real", "ro"), { recursive: true });
      await fs.writeFile(
        path.join(writable, "real", "ro", "config"),
        "trusted\n",
      );
      await fs.mkdir(path.join(writable, "sub"));
      await fs.symlink(
        path.join(writable, "real"),
        path.join(writable, "sub", "l2"),
      );
      await fs.symlink(path.join("sub", "l2"), path.join(writable, "l1"));
      given = path.join(writable, "l1", "ro");
    });

    it("records every link on the way and the spelling through each", async () => {
      const readOnly = await resolveReadOnlyDirectories([given]);
      expect(readOnly.directories).toEqual([
        given,
        path.join(writable, "real", "ro"),
      ]);
      expect(readOnly.spellings).toEqual([
        given,
        path.join(writable, "l1"),
        path.join(writable, "sub", "l2", "ro"),
        path.join(writable, "sub", "l2"),
        path.join(writable, "real", "ro"),
      ]);
    });

    it("refuses to move the directory that holds a link on the way", async () => {
      const readOnly = await resolveReadOnlyDirectories([given]);
      const client = await connect([writable], readOnly);
      const moved = await call(client, "move_file", {
        source: path.join(writable, "sub"),
        destination: path.join(writable, "sub2"),
      });
      expect(moved.isError).toBe(true);
      expect(textOf(moved)).toContain(
        `contains ${path.join(writable, "sub", "l2")}`,
      );
      // The given path still names the read-only directory, and stays refused.
      const written = await call(client, "write_file", {
        path: path.join(given, "config"),
        content: "changed",
      });
      expect(written.isError).toBe(true);
      expect(textOf(written)).toContain("Access denied - read-only directory");
      expect(
        await fs.readFile(path.join(writable, "real", "ro", "config"), "utf8"),
      ).toBe("trusted\n");
    });

    it("takes .. in a link's target after the link's own directory", async () => {
      await fs.mkdir(path.join(writable, "deep"));
      await fs.symlink(
        path.join("..", "real"),
        path.join(writable, "deep", "up"),
      );
      const readOnly = await resolveReadOnlyDirectories([
        path.join(writable, "deep", "up", "ro"),
      ]);
      expect(readOnly.spellings).toEqual([
        path.join(writable, "deep", "up", "ro"),
        path.join(writable, "deep", "up"),
        path.join(writable, "real", "ro"),
      ]);
    });

    it("records no spelling that joins away a .. after another link", async () => {
      // w/hop -> s/../x, with w/s -> w/other/deep, so the kernel reaches
      // w/other/x; joined by text, the target would read w/x.
      await fs.mkdir(path.join(writable, "other", "deep"), { recursive: true });
      await fs.mkdir(path.join(writable, "other", "x", "ro"), {
        recursive: true,
      });
      await fs.symlink(
        path.join(writable, "other", "deep"),
        path.join(writable, "s"),
      );
      // Not path.join, which would fold the target to "x" by text.
      await fs.symlink(
        ["s", "..", "x"].join(path.sep),
        path.join(writable, "hop"),
      );
      const readOnly = await resolveReadOnlyDirectories([
        path.join(writable, "hop", "ro"),
      ]);
      expect(readOnly.spellings).not.toContain(path.join(writable, "x", "ro"));
      expect(readOnly.spellings).toContain(
        path.join(writable, "other", "x", "ro"),
      );
    });

    it("refuses a loop of links it walks into", async () => {
      const loop = path.join(writable, "loop");
      await fs.symlink("loop", loop);
      // realpath would refuse the loop itself; let it through, to reach the walk.
      const realRealpath = fs.realpath.bind(fs);
      vi.spyOn(fs, "realpath").mockImplementation(async (p, opts) =>
        String(p) === loop ? writable : realRealpath(p, opts),
      );
      await expect(resolveReadOnlyDirectories([loop])).rejects.toThrow(
        "too many symbolic links",
      );
    });
  },
);

// A volume that compares names byte for byte holds "K" (U+004B) and the
// KELVIN SIGN (U+212A), whose NFC form is "K", side by side.
const KELVIN = "K";
function holdsKelvinTwin(): boolean {
  const probe = fsSync.mkdtempSync(path.join(fsSync.realpathSync(root), "p-"));
  try {
    fsSync.mkdirSync(path.join(probe, KELVIN));
    fsSync.mkdirSync(path.join(probe, "K"));
    return fsSync.readdirSync(probe).length === 2;
  } catch {
    return false;
  } finally {
    fsSync.rmSync(probe, { recursive: true, force: true });
  }
}

describe.skipIf(!symlinks)("create_directory's step down", () => {
  it("refuses a link to a twin swapped in after mkdir, where the volume holds both", async ({
    skip,
  }) => {
    if (!holdsKelvinTwin()) skip();
    const writable = path.join(root, "w");
    const twin = path.join(writable, KELVIN);
    await fs.mkdir(twin, { recursive: true });
    const realMkdir = fsSync.mkdirSync.bind(fsSync);
    let fired = false;
    vi.spyOn(fsSync, "mkdirSync").mockImplementation(((
      name: fsSync.PathLike,
      options?: fsSync.MakeDirectoryOptions,
    ) => {
      const made = realMkdir(name, options);
      if (!fired && name === "K") {
        // The new K is replaced by a link to its twin.
        fired = true;
        fsSync.rmdirSync("K");
        fsSync.symlinkSync(KELVIN, "K");
      }
      return made;
    }) as typeof fsSync.mkdirSync);
    expect(() =>
      createDirectoryInPlace(path.join(writable, "K", "pwned")),
    ).toThrow("Access denied - a directory on the path changed");
    expect(fsSync.readdirSync(twin)).toEqual([]);
  });
});
