// MEMORY_FILE_PATH on Windows, characterized on any host (#5735). As in the
// filesystem server's win32.test.ts, the `path` module is replaced by
// `path.win32` and `process.platform` reads "win32", and the home directory is
// stubbed to a Windows spelling, since the host's may be POSIX. version.js is
// stubbed because it reads package.json from disk as index.js loads, which
// path.win32 cannot locate on a POSIX host. file-path.test.ts covers the
// POSIX side, where a backslash is a filename character.
import os from "os";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

vi.mock("path", async () => {
  const actual = await vi.importActual<typeof import("path")>("path");
  return { ...actual.win32, default: actual.win32 };
});
vi.mock("../version.js", () => ({ SERVER_VERSION: "0.0.0-test" }));

const { ensureMemoryFilePath, expandHome } = await import("../index.js");

const realPlatform = process.platform;
const home = "C:\\Users\\Alice";
const serverDir = "C:\\packages\\server-memory\\dist";

beforeAll(() => {
  Object.defineProperty(process, "platform", { value: "win32" });
  vi.spyOn(os, "homedir").mockReturnValue(home);
});

afterAll(() => {
  Object.defineProperty(process, "platform", { value: realPlatform });
  vi.restoreAllMocks();
});

describe("expandHome on win32", () => {
  it("expands ~\\ to the home directory, as ~/ is", () => {
    expect(expandHome("~\\notes\\memory.jsonl")).toBe(
      "C:\\Users\\Alice\\notes\\memory.jsonl",
    );
    expect(expandHome("~\\memory.jsonl")).toBe(expandHome("~/memory.jsonl"));
  });

  it("leaves a ~ that is not a whole leading segment alone", () => {
    expect(expandHome("~someone\\notes.jsonl")).toBe("~someone\\notes.jsonl");
    expect(expandHome("C:\\~\\notes.jsonl")).toBe("C:\\~\\notes.jsonl");
  });
});

describe("ensureMemoryFilePath on win32", () => {
  it.each([
    ["~\\custom-memory.jsonl", `${home}\\custom-memory.jsonl`],
    ["~/custom-memory.jsonl", `${home}\\custom-memory.jsonl`],
    ["~someone\\notes.jsonl", `${serverDir}\\~someone\\notes.jsonl`],
  ])("resolves MEMORY_FILE_PATH=%s to %s", async (configured, expected) => {
    vi.stubEnv("MEMORY_FILE_PATH", configured);
    try {
      expect(await ensureMemoryFilePath(serverDir)).toBe(expected);
    } finally {
      vi.unstubAllEnvs();
    }
  });
});
