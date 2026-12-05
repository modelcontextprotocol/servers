// What a client is told when a path it asks for resolves outside the allowed
// directories through a symlink. Every such refusal is the same message, naming
// only the requested path and the allowed directories, whatever lies past the
// boundary: an existing file, a missing one, a file used as a directory, a
// directory the server cannot read, a symlink loop or a dangling symlink. So
// the answer reveals nothing about the file system outside. Failures inside the
// allowed directories keep their own messages. Driven through tool calls over
// the in-memory transport.

import fs from "fs/promises";
import path from "path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Client } from "@modelcontextprotocol/client";
import {
  call,
  connect,
  makeTempDir,
  quietStderr,
  textOf,
  type Connected,
} from "./helpers.js";

const posix = process.platform !== "win32";
const isRoot = process.getuid?.() === 0;

let dir: string;
let outside: string;
let conn: Connected;
let client: Client;

/** The one refusal for a path that leaves the allowed directories. */
const refusal = (requested: string) =>
  `Access denied - path outside allowed directories: ${requested} not in ${dir}`;

async function read(requested: string): Promise<string> {
  return textOf(await call(client, "read_text_file", { path: requested }));
}

beforeEach(async () => {
  quietStderr();
  dir = await makeTempDir("mcp-fs-leave-");
  outside = await makeTempDir("mcp-fs-leave-outside-");
  await fs.writeFile(path.join(outside, "secret.txt"), "secret");
  // An in-root symlink to the outside directory, used as a path's ancestor.
  await fs.symlink(outside, path.join(dir, "out"), "junction");
  conn = await connect([dir]);
  client = conn.client;
});

afterEach(async () => {
  vi.restoreAllMocks();
  await conn.close();
  await fs.chmod(path.join(outside), 0o755).catch(() => {});
  await fs.rm(dir, { recursive: true, force: true });
  await fs.rm(outside, { recursive: true, force: true });
});

describe("a path that leaves through a symlinked directory", () => {
  it("answers the same for an existing and a missing outside file", async () => {
    const existing = path.join(dir, "out", "secret.txt");
    const missing = path.join(dir, "out", "no-such.txt");
    expect(await read(existing)).toBe(refusal(existing));
    expect(await read(missing)).toBe(refusal(missing));
  });

  it("refuses an outside file used as a directory, without its error", async () => {
    const requested = path.join(dir, "out", "secret.txt", "child");
    expect(await read(requested)).toBe(refusal(requested));
  });

  it.skipIf(!posix || isRoot)(
    "refuses a path through an outside directory it cannot read, without its error",
    async () => {
      await fs.mkdir(path.join(outside, "locked"));
      await fs.chmod(path.join(outside, "locked"), 0o000);
      try {
        const requested = path.join(dir, "out", "locked", "child");
        expect(await read(requested)).toBe(refusal(requested));
      } finally {
        await fs.chmod(path.join(outside, "locked"), 0o755);
      }
    },
  );

  it.skipIf(!posix)(
    "refuses a path through an outside symlink loop, without its error",
    async () => {
      await fs.symlink(path.join(outside, "b"), path.join(outside, "a"));
      await fs.symlink(path.join(outside, "a"), path.join(outside, "b"));
      const requested = path.join(dir, "out", "a", "child");
      expect(await read(requested)).toBe(refusal(requested));
    },
  );

  it("never names what lies outside", async () => {
    for (const requested of [
      path.join(dir, "out", "secret.txt"),
      path.join(dir, "out", "no-such.txt"),
      path.join(dir, "out", "secret.txt", "child"),
    ]) {
      const text = await read(requested);
      expect(text).not.toContain(outside);
      expect(text).not.toMatch(/realpath|ENOTDIR|ENOENT/);
    }
  });
});

describe("a symlink that points outside", () => {
  it("refuses a link to an outside file without naming its target", async () => {
    const link = path.join(dir, "secret-link");
    await fs.symlink(path.join(outside, "secret.txt"), link);
    expect(await read(link)).toBe(refusal(link));
  });

  it("answers the same for a dangling link to outside as for a live one", async () => {
    const live = path.join(dir, "live");
    const dangling = path.join(dir, "dangling");
    await fs.symlink(path.join(outside, "secret.txt"), live);
    await fs.symlink(path.join(outside, "no-such.txt"), dangling);
    expect(await read(dangling)).toBe(refusal(dangling));
    expect(await read(live)).toBe(refusal(live));
  });

  it("refuses a write below a dangling link to outside, creating nothing", async () => {
    const link = path.join(dir, "dangling-dir");
    await fs.symlink(path.join(outside, "not-yet"), link, "junction");
    const requested = path.join(link, "f.txt");
    const result = await call(client, "write_file", {
      path: requested,
      content: "x",
    });
    expect(textOf(result)).toBe(refusal(requested));
    await expect(fs.stat(path.join(outside, "not-yet"))).rejects.toThrow();
  });

  it("refuses a dangling link whose target leaves through another link", async () => {
    // The target is spelled inside the allowed directory, but its parent
    // is the symlink to the outside directory.
    const link = path.join(dir, "via");
    await fs.symlink(path.join(dir, "out", "no-such.txt"), link);
    expect(await read(link)).toBe(refusal(link));
  });

  it.skipIf(!posix)(
    "refuses a link to an outside symlink loop, without its error",
    async () => {
      await fs.symlink(path.join(outside, "b"), path.join(outside, "a"));
      await fs.symlink(path.join(outside, "a"), path.join(outside, "b"));
      const link = path.join(dir, "loop");
      await fs.symlink(path.join(outside, "a"), link);
      expect(await read(link)).toBe(refusal(link));
    },
  );

  it.skipIf(!posix || isRoot)(
    "refuses a dangling link in a directory it can enter but not list",
    async () => {
      const sealed = path.join(dir, "sealed");
      await fs.mkdir(sealed);
      const link = path.join(sealed, "link");
      await fs.symlink(path.join(outside, "no-such.txt"), link);
      await fs.chmod(sealed, 0o100);
      try {
        expect(await read(link)).toBe(refusal(link));
      } finally {
        await fs.chmod(sealed, 0o755);
      }
    },
  );
});

// A symlink's target is walked as the OS walks it: a `..` steps up from
// where the components before it led, so after a symlink it leaves that
// symlink's target, not the place the target is spelled. The server then
// reads and writes the file the OS would, and a target that leaves this way
// is refused like any other.
describe("`..` in a symlink's target", () => {
  beforeEach(async () => {
    await fs.mkdir(path.join(dir, "deep", "dir"), { recursive: true });
    await fs.writeFile(path.join(dir, "deep", "x"), "DEEP");
    await fs.writeFile(path.join(dir, "x"), "TOP");
    await fs.symlink(
      path.join(dir, "deep", "dir"),
      path.join(dir, "a"),
      "junction",
    );
  });

  it.skipIf(!posix)(
    "reads and writes the file the OS does after a symlink",
    async () => {
      const link = path.join(dir, "L");
      await fs.symlink("a/../x", link);
      expect(await read(link)).toBe("DEEP");
      const result = await call(client, "write_file", {
        path: link,
        content: "WRITTEN",
      });
      expect(result.isError).toBeFalsy();
      expect(await fs.readFile(path.join(dir, "deep", "x"), "utf8")).toBe(
        "WRITTEN",
      );
      expect(await fs.readFile(path.join(dir, "x"), "utf8")).toBe("TOP");
    },
  );

  it.skipIf(!posix)(
    "follows an absolute target with `..` after a symlink",
    async () => {
      const link = path.join(dir, "L");
      await fs.symlink(`${path.join(dir, "a")}/../x`, link);
      expect(await read(link)).toBe("DEEP");
    },
  );

  it.skipIf(!posix)(
    "does not call a working link broken when `..` follows a symlink",
    async () => {
      await fs.writeFile(path.join(dir, "deep", "y"), "DEEPY");
      const link = path.join(dir, "Ly");
      await fs.symlink("a/../y", link);
      expect(await read(link)).toBe("DEEPY");
    },
  );

  it.skipIf(!posix)(
    "refuses a target that leaves through a symlink and `..`, alike whether it exists",
    async () => {
      await fs.mkdir(path.join(outside, "p", "q"), { recursive: true });
      await fs.mkdir(path.join(dir, "a2"));
      await fs.symlink(
        path.join(outside, "p", "q"),
        path.join(dir, "a2", "link"),
      );
      // Spelled lexically, both would name a file inside.
      await fs.writeFile(path.join(dir, "secret.txt"), "INSIDE");
      const live = path.join(dir, "L3");
      const dangling = path.join(dir, "L3m");
      await fs.symlink("a2/link/../../secret.txt", live);
      await fs.symlink("a2/link/../../no-such.txt", dangling);
      expect(await read(live)).toBe(refusal(live));
      expect(await read(dangling)).toBe(refusal(dangling));
      const result = await call(client, "write_file", {
        path: live,
        content: "x",
      });
      expect(textOf(result)).toBe(refusal(live));
      expect(await fs.readFile(path.join(outside, "secret.txt"), "utf8")).toBe(
        "secret",
      );
    },
  );

  it.skipIf(!posix)(
    "fails a target that steps past a file, `..` and `.` included, as the OS does",
    async () => {
      await fs.writeFile(path.join(dir, "f.txt"), "FILE");
      for (const [name, target] of [
        ["Lup", "f.txt/../x"],
        ["Ldot", "f.txt/./x"],
        ["Lname", "f.txt/x"],
      ]) {
        const link = path.join(dir, name);
        await fs.symlink(target, link);
        expect(await read(link)).toMatch(/^ENOTDIR: not a directory/);
      }
    },
  );

  it.skipIf(!posix)(
    "fails `..` after a target that climbed out and back in to a file",
    async () => {
      const back = `../${path.basename(dir)}`;
      await fs.writeFile(path.join(dir, "f.txt"), "FILE");
      await fs.symlink(`${back}/f.txt`, path.join(dir, "toFile"));
      await fs.symlink(`${back}/deep`, path.join(dir, "toDir"));
      await fs.symlink("toFile/../x", path.join(dir, "M"));
      await fs.symlink("toDir/../x", path.join(dir, "M2"));
      expect(await read(path.join(dir, "M"))).toMatch(
        /^ENOTDIR: not a directory/,
      );
      expect(await read(path.join(dir, "M2"))).toBe("TOP");
    },
  );

  it.skipIf(!posix)(
    "fails a trailing separator after a file, and follows one after a directory",
    async () => {
      await fs.writeFile(path.join(dir, "f.txt"), "FILE");
      await fs.symlink("f.txt/", path.join(dir, "L7"));
      await fs.symlink("deep/", path.join(dir, "L8"));
      expect(await read(path.join(dir, "L7"))).toMatch(
        /^ENOTDIR: not a directory/,
      );
      const result = await call(client, "list_directory", {
        path: path.join(dir, "L8"),
      });
      expect(textOf(result)).toContain("[FILE] x");
    },
  );

  it.skipIf(!posix)(
    "fails a target that climbs out and back in through a file, as the OS does on every platform",
    async () => {
      const name = path.basename(dir);
      await fs.writeFile(path.join(dir, "f.txt"), "FILE");
      await fs.symlink(`../${name}/f.txt/../x`, path.join(dir, "L5"));
      await fs.symlink(
        `${path.dirname(dir)}/${name}/f.txt/../x`,
        path.join(dir, "L6"),
      );
      for (const link of ["L5", "L6"]) {
        expect(await read(path.join(dir, link))).toMatch(
          /^ENOTDIR: not a directory/,
        );
      }
    },
  );

  it.skipIf(!posix)(
    "refuses a target that steps out of a file outside, without naming it",
    async () => {
      const link = path.join(dir, "Lout");
      await fs.symlink(
        `../${path.basename(outside)}/secret.txt/../secret.txt`,
        link,
      );
      expect(await read(link)).toBe(refusal(link));
    },
  );

  it.skipIf(!posix)(
    "refuses a target whose `..` climbs out of the allowed directory, alike whether it exists",
    async () => {
      const up = `../${path.basename(outside)}`;
      const live = path.join(dir, "up");
      const dangling = path.join(dir, "upm");
      await fs.symlink(`${up}/secret.txt`, live);
      await fs.symlink(`${up}/no-such.txt`, dangling);
      expect(await read(live)).toBe(refusal(live));
      expect(await read(dangling)).toBe(refusal(dangling));
    },
  );

  it.skipIf(!posix)(
    "follows a target whose `..` climbs out and back into the allowed directory",
    async () => {
      const link = path.join(dir, "round");
      await fs.symlink(`../${path.basename(dir)}/deep/x`, link);
      expect(await read(link)).toBe("DEEP");
    },
  );
});

// Refusing a path that leaves costs the same whatever lies past the
// boundary: the walk stops at the symlink that leaves, so it makes the same
// calls for an existing outside path as for a missing one, never lists the
// directory holding the symlink (which a client can fill), and does no more
// work for a deeper path in front of it than a successful resolution would.
describe("the cost of a refusal", () => {
  /** The fs calls one read makes, by kind. */
  async function callsFor(requested: string) {
    const realpath = vi.spyOn(fs, "realpath");
    const lstat = vi.spyOn(fs, "lstat");
    const readdir = vi.spyOn(fs, "readdir");
    const readlink = vi.spyOn(fs, "readlink");
    const text = await read(requested);
    const counts = {
      realpath: realpath.mock.calls.length,
      lstat: lstat.mock.calls.length,
      readdir: readdir.mock.calls.length,
      readlink: readlink.mock.calls.length,
    };
    vi.restoreAllMocks();
    quietStderr();
    return { text, counts };
  }

  it("makes the same calls for every outside path behind a deep in-root path", async () => {
    const deep = path.join(dir, ...Array<string>(20).fill("d"));
    await fs.mkdir(deep, { recursive: true });
    await fs.symlink(outside, path.join(deep, "out"), "junction");
    const cases = [
      ["out", "secret.txt"],
      ["out", "no-such.txt"],
      ["out", "secret.txt", "child"],
      ["out", "no", "such", "path"],
    ].map((parts) => path.join(deep, ...parts));

    const results = [];
    for (const requested of cases) {
      const result = await callsFor(requested);
      expect(result.text).toBe(refusal(requested));
      results.push(result.counts);
    }
    expect(results[0].readdir).toBe(0);
    for (const counts of results) expect(counts).toEqual(results[0]);
  });

  it("makes the same calls for a dangling chain that leaves as for a live one", async () => {
    await fs.symlink(path.join(outside, "secret.txt"), path.join(dir, "live2"));
    await fs.symlink(path.join(dir, "live2"), path.join(dir, "live1"));
    await fs.symlink(
      path.join(outside, "no-such.txt"),
      path.join(dir, "gone2"),
    );
    await fs.symlink(path.join(dir, "gone2"), path.join(dir, "gone1"));

    const live = await callsFor(path.join(dir, "live1"));
    const dangling = await callsFor(path.join(dir, "gone1"));
    expect(live.text).toBe(refusal(path.join(dir, "live1")));
    expect(dangling.text).toBe(refusal(path.join(dir, "gone1")));
    expect(dangling.counts).toEqual(live.counts);
    expect(live.counts.readdir).toBe(0);
  });
});

describe("failures inside the allowed directories keep their messages", () => {
  // Every hop of the loop stays inside, so it is reported as the loop it
  // is, not refused as leaving.
  it.skipIf(!posix)("reports a symlink loop inside as a loop", async () => {
    await fs.symlink(path.join(dir, "b"), path.join(dir, "a"));
    await fs.symlink(path.join(dir, "a"), path.join(dir, "b"));
    const text = await read(path.join(dir, "a"));
    expect(text).toMatch(/^ELOOP/);
    expect(text).not.toContain("outside");
  });

  it("names a dangling link to inside as broken", async () => {
    const link = path.join(dir, "dangling");
    await fs.symlink(path.join(dir, "gone.txt"), link);
    expect(await read(link)).toBe(
      `Broken symlink: ${link} points to a target that does not exist`,
    );
  });

  it("names a dangling link to a missing directory inside as broken", async () => {
    const link = path.join(dir, "dangling");
    await fs.symlink(path.join(dir, "no", "such", "file.txt"), link);
    expect(await read(link)).toBe(
      `Broken symlink: ${link} points to a target that does not exist`,
    );
  });

  it("still reports a missing parent inside", async () => {
    const missing = path.join(dir, "no", "such");
    const result = await call(client, "write_file", {
      path: path.join(missing, "f.txt"),
      content: "x",
    });
    expect(textOf(result)).toBe(`Parent directory does not exist: ${missing}`);
  });
});
