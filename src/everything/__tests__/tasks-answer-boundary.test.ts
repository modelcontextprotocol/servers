/**
 * The exact boundary of the cap on a `tasks/update`'s answers (#5830): answers
 * that serialize to exactly `MAX_ANSWER_BYTES` are taken, and one byte more is
 * refused, leaving the task waiting. `tasks.test.ts` covers answers well over
 * the cap and that it counts UTF-8 bytes; like it, this file speaks raw
 * JSON-RPC, since the SDK client has no tasks support of its own.
 */
import { afterEach, describe, expect, it } from "vitest";
import {
  clearTasks,
  MAX_ANSWER_BYTES,
  TASKS_EXTENSION,
} from "../server/tasks.js";
import { connectRaw, type RawSession } from "./harness.js";

let peer: RawSession;

afterEach(async () => {
  await peer?.close();
  clearTasks();
});

/** Start a task that waits for a sampling answer, and return its id. */
async function startWaitingTask(): Promise<string> {
  peer = await connectRaw({
    extensions: { [TASKS_EXTENSION]: {} },
    sampling: {},
  });
  const created = await peer.call("trigger-sampling-request-async", {
    prompt: "p",
  });
  expect(created.status).toBe("input_required");
  return created.taskId as string;
}

/** A sampling answer holding `text`, as a `tasks/update` carries it. */
function answersWith(text: string) {
  return {
    "sampling-1": {
      role: "assistant",
      model: "m",
      content: { type: "text", text },
    },
  };
}

/** Answers that serialize to exactly `bytes` bytes, and the text they hold. */
function answersOfSize(bytes: number) {
  const overhead = Buffer.byteLength(JSON.stringify(answersWith("")), "utf8");
  const text = "x".repeat(bytes - overhead);
  const inputResponses = answersWith(text);
  expect(Buffer.byteLength(JSON.stringify(inputResponses), "utf8")).toBe(bytes);
  return { inputResponses, text };
}

describe("tasks/update at the answer size limit", () => {
  it("takes answers of exactly MAX_ANSWER_BYTES, and completes with them", async () => {
    const taskId = await startWaitingTask();
    const { inputResponses, text } = answersOfSize(MAX_ANSWER_BYTES);
    await peer.result("tasks/update", { taskId, inputResponses });

    const task = await peer.get(taskId);
    expect(task.status).toBe("completed");
    const { content } = task.result as { content: { text: string }[] };
    const sampled = JSON.parse(
      content[0].text.replace("LLM sampling result: \n", ""),
    ) as { content: { text: string } };
    // Compared as a boolean, so that a failure does not print 64 KiB of x.
    expect(sampled.content.text === text).toBe(true);
  });

  it("refuses answers one byte over MAX_ANSWER_BYTES with -32602, leaving the task waiting", async () => {
    const taskId = await startWaitingTask();
    const { inputResponses } = answersOfSize(MAX_ANSWER_BYTES + 1);
    const response = await peer.request("tasks/update", {
      taskId,
      inputResponses,
    });
    expect(response.error).toMatchObject({
      code: -32602,
      message: `Invalid params for tasks/update: the answers are ${MAX_ANSWER_BYTES + 1} bytes, over the ${MAX_ANSWER_BYTES}-byte limit; the task is unchanged`,
    });

    const task = await peer.get(taskId);
    expect(task.status).toBe("input_required");
    expect(Object.keys(task.inputRequests as object)).toEqual(["sampling-1"]);
  });
});
