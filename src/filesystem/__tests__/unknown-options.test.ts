// Tests that an argument meant as an option but not one the server knows stops
// it from starting (#6068). Taken for a directory that does not exist, it was
// skipped with a warning most clients hide, so a mistyped --read-only started
// the server writable. The parseArgs tests pin which arguments are refused and
// how a directory named like one can still be given; the main() tests check
// that nothing is served, on either transport.

import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { PassThrough } from "node:stream";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { main, parseArgs } from "../index.js";

describe("parseArgs with an unknown option", () => {
  it.each([
    "--readonly",
    "--read-only=true",
    "--READ-ONLY",
    "--read-only-dirs",
    "-read-only",
    "-r",
    "-",
    "\u2014read-only",
    "\u2013-read-only",
    "\u2212-read-only",
  ])("refuses %j, naming it", (arg) => {
    for (const args of [
      [arg, "/a"],
      ["/a", arg],
      ["--read-only", arg, "/a"],
    ]) {
      expect(() => parseArgs(args)).toThrow(
        `Unknown option ${JSON.stringify(arg)}`,
      );
    }
  });

  it("takes a directory named like an option after -- or as a path", () => {
    expect(parseArgs(["./--readonly", "--", "--readonly", "-r"])).toMatchObject(
      { directories: ["./--readonly", "--readonly", "-r"], readOnly: false },
    );
  });

  it("takes a dash anywhere but at the start as part of a directory", () => {
    expect(parseArgs(["/a--b", "c-d"]).directories).toEqual(["/a--b", "c-d"]);
  });
});

describe("parseArgs with --read-only-dir=<path>", () => {
  it("reads the path after the first equals sign", () => {
    expect(
      parseArgs(["--read-only-dir=/a=b", "/c", "--read-only-dir", "/d"]),
    ).toMatchObject({
      readOnlyDirectories: ["/a=b", "/d"],
      directories: ["/c"],
    });
  });

  it("throws when the path is empty or is not valid UTF-8 text", () => {
    expect(() => parseArgs(["--read-only-dir=", "/a"])).toThrow(
      "--read-only-dir needs a directory after it",
    );
    expect(() => parseArgs(["/a", "--read-only-dir=/tmp/\uFFFD"])).toThrow(
      /UTF-8/,
    );
  });
});

describe("main with an unknown option", () => {
  let dir: string;

  beforeEach(async () => {
    dir = await fs.mkdtemp(path.join(os.tmpdir(), "unknown-options-"));
    vi.spyOn(console, "error").mockImplementation(() => {});
  });

  afterEach(async () => {
    vi.restoreAllMocks();
    await fs.rm(dir, { recursive: true, force: true });
  });

  it.each([[[]], [["--transport", "streamable-http"]]])(
    "does not start with %j",
    async (transport) => {
      const stdout = new PassThrough();
      await expect(
        main([...transport, "--readonly", dir], new PassThrough(), stdout),
      ).rejects.toThrow('Unknown option "--readonly"');
      expect(stdout.read()).toBeNull();
    },
  );
});
