// Tests for how the memory server picks its graph file: MEMORY_FILE_PATH
// handling, the memory.json -> memory.jsonl migration, "~" expansion, and the
// startup warning for a graph file npm could delete (#4117).
//
// Every test runs ensureMemoryFilePath against its own temporary directory.
// Vitest runs test files in parallel, so files written beside the source are
// shared with every other test file; when importing ../index.js still started
// main(), its migration of the package directory moved them away mid-test
// (#4922).
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { promises as fs } from "fs";
import path from "path";
import os from "os";
import {
  ensureMemoryFilePath,
  defaultMemoryPath,
  expandHome,
  memoryFileLocationWarning,
} from "../index.js";

describe("ensureMemoryFilePath", () => {
  let originalEnv: string | undefined;
  let testDir: string;
  let oldMemoryPath: string;
  let newMemoryPath: string;

  beforeEach(async () => {
    // Save original environment variable
    originalEnv = process.env.MEMORY_FILE_PATH;
    // Delete environment variable
    delete process.env.MEMORY_FILE_PATH;

    testDir = await fs.mkdtemp(path.join(os.tmpdir(), "mcp-memory-file-path-"));
    oldMemoryPath = path.join(testDir, "memory.json");
    newMemoryPath = path.join(testDir, "memory.jsonl");
  });

  afterEach(async () => {
    // Restore original environment variable
    if (originalEnv !== undefined) {
      process.env.MEMORY_FILE_PATH = originalEnv;
    } else {
      delete process.env.MEMORY_FILE_PATH;
    }

    await fs.rm(testDir, { recursive: true, force: true });
  });

  describe("with MEMORY_FILE_PATH environment variable", () => {
    it("should return absolute path when MEMORY_FILE_PATH is absolute", async () => {
      const absolutePath = path.join(testDir, "custom-memory.jsonl");
      process.env.MEMORY_FILE_PATH = absolutePath;

      const result = await ensureMemoryFilePath(testDir);

      expect(result).toBe(absolutePath);
    });

    it("should convert relative path to absolute when MEMORY_FILE_PATH is relative", async () => {
      const relativePath = "custom-memory.jsonl";
      process.env.MEMORY_FILE_PATH = relativePath;

      const result = await ensureMemoryFilePath(testDir);

      expect(result).toBe(path.join(testDir, relativePath));
    });

    it("should resolve a relative path against the package directory by default", async () => {
      const relativePath = "custom-memory.jsonl";
      process.env.MEMORY_FILE_PATH = relativePath;

      // No base directory: the call the server makes. Touches no file.
      const result = await ensureMemoryFilePath();

      expect(result).toBe(
        path.join(path.dirname(defaultMemoryPath), relativePath),
      );
    });

    it("should handle Windows absolute paths", async () => {
      const windowsPath = "C:\\temp\\memory.jsonl";
      process.env.MEMORY_FILE_PATH = windowsPath;

      const result = await ensureMemoryFilePath(testDir);

      // On Windows, should return as-is; on Unix, will be treated as relative
      if (process.platform === "win32") {
        expect(result).toBe(windowsPath);
      } else {
        expect(path.isAbsolute(result)).toBe(true);
      }
    });

    it('should expand a leading "~/" to the home directory', async () => {
      process.env.MEMORY_FILE_PATH = "~/custom-memory.jsonl";

      const result = await ensureMemoryFilePath(testDir);

      expect(result).toBe(path.join(os.homedir(), "custom-memory.jsonl"));
      expect(path.isAbsolute(result)).toBe(true);
    });
  });

  describe("without MEMORY_FILE_PATH environment variable", () => {
    it("should return default path when no files exist", async () => {
      const result = await ensureMemoryFilePath(testDir);

      expect(result).toBe(newMemoryPath);
    });

    it("should migrate from memory.json to memory.jsonl when only old file exists", async () => {
      // Create old memory.json file
      await fs.writeFile(oldMemoryPath, '{"test":"data"}');

      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});

      const result = await ensureMemoryFilePath(testDir);

      expect(result).toBe(newMemoryPath);

      // Verify migration happened
      const newFileExists = await fs
        .access(newMemoryPath)
        .then(() => true)
        .catch(() => false);
      const oldFileExists = await fs
        .access(oldMemoryPath)
        .then(() => true)
        .catch(() => false);

      expect(newFileExists).toBe(true);
      expect(oldFileExists).toBe(false);

      // Verify console messages
      expect(consoleErrorSpy).toHaveBeenCalledWith(
        expect.stringContaining("DETECTED: Found legacy memory.json file"),
      );
      expect(consoleErrorSpy).toHaveBeenCalledWith(
        expect.stringContaining("COMPLETED: Successfully migrated"),
      );

      consoleErrorSpy.mockRestore();
    });

    it("should use new file when both old and new files exist", async () => {
      // Create both files
      await fs.writeFile(oldMemoryPath, '{"old":"data"}');
      await fs.writeFile(newMemoryPath, '{"new":"data"}');

      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});

      const result = await ensureMemoryFilePath(testDir);

      expect(result).toBe(newMemoryPath);

      // Verify no migration happened (both files should still exist)
      const newFileExists = await fs
        .access(newMemoryPath)
        .then(() => true)
        .catch(() => false);
      const oldFileExists = await fs
        .access(oldMemoryPath)
        .then(() => true)
        .catch(() => false);

      expect(newFileExists).toBe(true);
      expect(oldFileExists).toBe(true);

      // Verify no console messages about migration
      expect(consoleErrorSpy).not.toHaveBeenCalled();

      consoleErrorSpy.mockRestore();
    });

    it("should preserve file content during migration", async () => {
      const testContent = '{"entities": [{"name": "test", "type": "person"}]}';
      await fs.writeFile(oldMemoryPath, testContent);

      await ensureMemoryFilePath(testDir);

      const migratedContent = await fs.readFile(newMemoryPath, "utf-8");
      expect(migratedContent).toBe(testContent);
    });

    // #5203: a failed rename used to be read as "no legacy file", so the
    // server started on an empty memory.jsonl and the graph vanished from view.
    it("throws, naming both paths and the cause, when the migration rename fails", async () => {
      const testContent = '{"type":"entity","name":"kept"}';
      await fs.writeFile(oldMemoryPath, testContent);

      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});
      const cause = Object.assign(new Error("EACCES: permission denied"), {
        code: "EACCES",
      });
      const renameSpy = vi.spyOn(fs, "rename").mockRejectedValueOnce(cause);

      try {
        const failure = await ensureMemoryFilePath(testDir).then(
          () => null,
          (error: unknown) => error,
        );

        expect(failure).toBeInstanceOf(Error);
        const message = (failure as Error).message;
        expect(message).toContain(oldMemoryPath);
        expect(message).toContain(newMemoryPath);
        expect(message).toContain("EACCES: permission denied");
        expect((failure as Error).cause).toBe(cause);

        // The legacy graph is untouched and no empty replacement was created.
        expect(await fs.readFile(oldMemoryPath, "utf-8")).toBe(testContent);
        await expect(fs.access(newMemoryPath)).rejects.toThrow();
        expect(consoleErrorSpy).not.toHaveBeenCalledWith(
          expect.stringContaining("COMPLETED"),
        );
      } finally {
        renameSpy.mockRestore();
        consoleErrorSpy.mockRestore();
      }
    });

    it("reports a non-Error rename rejection by its string form", async () => {
      await fs.writeFile(oldMemoryPath, "{}");
      const consoleErrorSpy = vi
        .spyOn(console, "error")
        .mockImplementation(() => {});
      const renameSpy = vi
        .spyOn(fs, "rename")
        .mockRejectedValueOnce("rename refused");

      try {
        await expect(ensureMemoryFilePath(testDir)).rejects.toThrow(
          /memory\.json to .*memory\.jsonl: rename refused/,
        );
      } finally {
        renameSpy.mockRestore();
        consoleErrorSpy.mockRestore();
      }
    });

    it("propagates an existence-check failure other than ENOENT", async () => {
      const denied = Object.assign(new Error("EACCES: permission denied"), {
        code: "EACCES",
      });
      const accessSpy = vi.spyOn(fs, "access").mockRejectedValueOnce(denied);

      try {
        await expect(ensureMemoryFilePath(testDir)).rejects.toBe(denied);
      } finally {
        accessSpy.mockRestore();
      }
    });
  });

  describe("defaultMemoryPath", () => {
    it("should end with memory.jsonl", () => {
      expect(defaultMemoryPath).toMatch(/memory\.jsonl$/);
    });

    it("should be an absolute path", () => {
      expect(path.isAbsolute(defaultMemoryPath)).toBe(true);
    });
  });
});

describe("expandHome", () => {
  it('expands a bare "~" to the home directory', () => {
    expect(expandHome("~")).toBe(os.homedir());
  });

  it('expands a leading "~/" to the home directory', () => {
    expect(expandHome("~/notes/memory.jsonl")).toBe(
      path.join(os.homedir(), "notes/memory.jsonl"),
    );
  });

  it('leaves a "~" not followed by a separator unchanged', () => {
    expect(expandHome("~backup.jsonl")).toBe("~backup.jsonl");
  });

  // On POSIX a backslash is a filename character, so ~\notes.jsonl names a
  // file, not one in the home directory (#5735). win32-file-path.test.ts
  // covers the Windows expansion.
  it("leaves ~\\ alone on POSIX", () => {
    const realPlatform = process.platform;
    Object.defineProperty(process, "platform", { value: "linux" });
    try {
      expect(expandHome("~\\notes.jsonl")).toBe("~\\notes.jsonl");
    } finally {
      Object.defineProperty(process, "platform", { value: realPlatform });
    }
  });

  it("leaves absolute paths unchanged", () => {
    expect(expandHome("/var/data/memory.jsonl")).toBe("/var/data/memory.jsonl");
  });

  it("leaves relative paths unchanged", () => {
    expect(expandHome(path.join("data", "memory.jsonl"))).toBe(
      path.join("data", "memory.jsonl"),
    );
  });
});

describe("memoryFileLocationWarning", () => {
  it("warns about a file inside an npx or npm install's node_modules", () => {
    const installed = path.join(
      os.homedir(),
      ".npm",
      "_npx",
      "abc123",
      "node_modules",
      "@modelcontextprotocol",
      "server-memory",
      "dist",
      "memory.jsonl",
    );
    const warning = memoryFileLocationWarning(installed);
    expect(warning).toContain(installed);
    expect(warning).toContain("node_modules");
    expect(warning).toContain("MEMORY_FILE_PATH");
  });

  it("warns about a Windows path inside node_modules on any platform", () => {
    expect(
      memoryFileLocationWarning(
        "C:\\Users\\me\\AppData\\npm\\node_modules\\@modelcontextprotocol\\server-memory\\dist\\memory.jsonl",
      ),
    ).toContain("node_modules");
  });

  it("does not warn about a file outside node_modules", () => {
    expect(
      memoryFileLocationWarning(path.join(os.homedir(), "memory.jsonl")),
    ).toBeUndefined();
  });

  it("does not warn about a directory whose name only contains node_modules", () => {
    expect(
      memoryFileLocationWarning(
        path.join(os.homedir(), "my_node_modules_notes", "memory.jsonl"),
      ),
    ).toBeUndefined();
  });

  it("does not warn about the Docker image's /app/dist, which the setup mounts as a volume", () => {
    expect(
      memoryFileLocationWarning(
        path.join(path.sep, "app", "dist", "memory.jsonl"),
      ),
    ).toBeUndefined();
  });
});
