// Directory arguments the server cannot represent exactly are refused at
// startup. Node decodes the command line as UTF-8, replacing any byte sequence
// that is not valid UTF-8 with U+FFFD, so an argument holding U+FFFD (or an
// unpaired surrogate, which cannot be encoded back) may not name the
// directory the operator typed: it names whatever entry is spelled with the
// replacement character instead. The working directory, HOME and the names
// realpath returns are decoded the same way, so a valid argument can still
// become such a path once it is made absolute or resolved. These tests pin
// the helpers that recognise such a path; that parseArgs refuses one given as
// an allowed directory or as a --read-only-dir, naming its position; that
// both resolvers refuse a relative or `~` argument that expands to one, and a
// symlink whose target is one; and that main() does not start in any of
// those cases, even when a directory of exactly the lossy name exists.

import fs from "fs/promises";
import os from "os";
import path from "path";
import { PassThrough } from "node:stream";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { main, parseArgs, resolveAllowedDirectories } from "../index.js";
import {
  assertRepresentableDirectoryArgument,
  assertRepresentableDirectoryPath,
  isRepresentablePath,
} from "../path-utils.js";
import { resolveReadOnlyDirectories } from "../read-only-directories.js";
import { makeTempDir, quietStderr } from "./helpers.js";

const REPLACEMENT = String.fromCharCode(0xfffd);

let root: string;

beforeEach(async () => {
  quietStderr();
  root = await makeTempDir("mcp-fs-unrepresentable-");
});

afterEach(async () => {
  vi.restoreAllMocks();
  await fs.rm(root, { recursive: true, force: true });
});

describe("isRepresentablePath", () => {
  it("accepts ordinary and non-ASCII paths", () => {
    expect(isRepresentablePath("/tmp/project")).toBe(true);
    expect(isRepresentablePath("/tmp/café/日本語/😀")).toBe(true);
    expect(isRepresentablePath("")).toBe(true);
  });

  it("rejects a path holding the replacement character", () => {
    expect(isRepresentablePath(`/tmp/proj${REPLACEMENT}`)).toBe(false);
  });

  it("rejects a path holding an unpaired surrogate", () => {
    expect(isRepresentablePath("/tmp/proj\uD800")).toBe(false);
    expect(isRepresentablePath("/tmp/proj\uDC00x")).toBe(false);
  });
});

describe("assertRepresentableDirectoryArgument", () => {
  it("returns for a representable path", () => {
    expect(() =>
      assertRepresentableDirectoryArgument("/tmp/project", 1),
    ).not.toThrow();
  });

  it("throws naming the argument's position", () => {
    expect(() =>
      assertRepresentableDirectoryArgument(`/tmp/proj${REPLACEMENT}`, 3),
    ).toThrow(
      `Command-line argument 3 (${JSON.stringify(`/tmp/proj${REPLACEMENT}`)}) cannot be used`,
    );
  });
});

describe("assertRepresentableDirectoryPath", () => {
  it("returns for a representable path", () => {
    expect(() =>
      assertRepresentableDirectoryPath("/tmp/project", "project"),
    ).not.toThrow();
  });

  it("throws naming the argument and the path it resolved to", () => {
    expect(() =>
      assertRepresentableDirectoryPath(`/tmp/a${REPLACEMENT}/x`, "~/x"),
    ).toThrow(
      `Directory "~/x" resolves to ${JSON.stringify(`/tmp/a${REPLACEMENT}/x`)}, which cannot be used`,
    );
  });
});

describe("parseArgs with an unrepresentable directory", () => {
  it("refuses an allowed directory", () => {
    expect(() => parseArgs(["/ok", `/tmp/proj${REPLACEMENT}`])).toThrow(
      /^Command-line argument 2 /,
    );
  });

  it("refuses a --read-only-dir", () => {
    expect(() =>
      parseArgs(["/ok", "--read-only-dir", "/tmp/ro\uD800"]),
    ).toThrow(/^Command-line argument 3 /);
  });

  it("refuses one given after --", () => {
    expect(() => parseArgs(["--", `${REPLACEMENT}`])).toThrow(
      /^Command-line argument 2 /,
    );
  });

  it("still accepts non-ASCII directories", () => {
    expect(parseArgs(["/tmp/café"]).directories).toEqual(["/tmp/café"]);
  });
});

describe("main() with an unrepresentable directory", () => {
  it("does not start, even when a directory of that exact name exists", async () => {
    // The name the lossy decoding produces is a real, different entry on
    // disk; the server must not adopt it in place of the one meant.
    const lookalike = path.join(root, `proj${REPLACEMENT}`);
    await fs.mkdir(lookalike);
    await expect(
      main([lookalike], new PassThrough(), new PassThrough()),
    ).rejects.toThrow(/^Command-line argument 1 /);
    await expect(
      main(
        ["--read-only-dir", lookalike, root],
        new PassThrough(),
        new PassThrough(),
      ),
    ).rejects.toThrow(/^Command-line argument 2 /);
  });
});

describe("an argument that becomes unrepresentable once resolved", () => {
  let lossy: string;

  beforeEach(async () => {
    // Stands for the lossy name of a directory whose real name is not valid
    // UTF-8; as a real entry it is what the server would otherwise adopt.
    lossy = path.join(root, `a${REPLACEMENT}`);
    await fs.mkdir(path.join(lossy, "x"), { recursive: true });
  });

  it("refuses a relative argument from such a working directory", async () => {
    vi.spyOn(process, "cwd").mockReturnValue(lossy);
    await expect(resolveAllowedDirectories(["."])).rejects.toThrow(
      `Directory "." resolves to ${JSON.stringify(lossy)}`,
    );
    await expect(resolveReadOnlyDirectories(["x"])).rejects.toThrow(
      `Directory "x" resolves to ${JSON.stringify(path.join(lossy, "x"))}`,
    );
    await expect(
      main(["."], new PassThrough(), new PassThrough()),
    ).rejects.toThrow(`Directory "." resolves to`);
  });

  it("refuses ~ when the home directory is such a path", async () => {
    vi.spyOn(os, "homedir").mockReturnValue(lossy);
    await expect(resolveAllowedDirectories(["~/x"])).rejects.toThrow(
      `Directory "~/x" resolves to ${JSON.stringify(path.join(lossy, "x"))}`,
    );
    await expect(resolveReadOnlyDirectories(["~"])).rejects.toThrow(
      `Directory "~" resolves to ${JSON.stringify(lossy)}`,
    );
    await expect(
      main(["--read-only-dir", "~/x"], new PassThrough(), new PassThrough()),
    ).rejects.toThrow(`Directory "~/x" resolves to`);
  });

  it("refuses a symlink whose target resolves to such a path", async () => {
    const link = path.join(root, "good");
    await fs.symlink(lossy, link);
    const resolvedLossy = await fs.realpath(lossy);
    await expect(resolveAllowedDirectories([link])).rejects.toThrow(
      `Directory ${JSON.stringify(link)} resolves to ${JSON.stringify(resolvedLossy)}`,
    );
    await expect(resolveReadOnlyDirectories([link])).rejects.toThrow(
      `Directory ${JSON.stringify(link)} resolves to ${JSON.stringify(resolvedLossy)}`,
    );
    await expect(
      main([link], new PassThrough(), new PassThrough()),
    ).rejects.toThrow(`Directory ${JSON.stringify(link)} resolves to`);
  });

  it("still accepts a missing directory whose path is representable", async () => {
    const missing = path.join(root, "later");
    expect(await resolveAllowedDirectories([missing, root])).toContain(
      await fs.realpath(root),
    );
  });
});
