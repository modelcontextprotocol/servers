// Unit tests that readUpTo's memory follows the bytes it reads when the kernel
// returns less than was asked for (#6034). Short reads cannot be staged on a
// real file, so the file is a stub; the limits themselves are covered at the
// protocol level in read-size-limit.test.ts.

import { describe, expect, it } from "vitest";
import { readUpTo } from "../bounded-read.js";

describe("readUpTo with short reads", () => {
  const content = Buffer.from("0123456789".repeat(100));

  it("fills each buffer before it takes another", async () => {
    const buffers = new Set<Buffer>();
    const result = await readUpTo(
      {
        size: content.length,
        read: async (buffer, offset, length, position) => {
          buffers.add(buffer);
          const end = position + Math.min(length, 7);
          return { bytesRead: content.copy(buffer, offset, position, end) };
        },
        close: async () => {},
      },
      content.length,
    );
    expect(result.equals(content)).toBe(true);
    expect(buffers.size).toBe(1);
  });
});
