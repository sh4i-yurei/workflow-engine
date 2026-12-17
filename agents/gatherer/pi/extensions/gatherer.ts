import { spawn } from "node:child_process";
import { join } from "node:path";
import { isContextOverflow, type AssistantMessage } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext, ToolResultEvent, ToolResultEventResult } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

type CommandResult = { code: number; stdout: string; stderr: string };
type Task = { action: "task"; id: string; source: string; body: string };
type TakeResult = Task | { action: "idle" | "error"; message?: string };

function reply(text: string, extra: { isError?: boolean; terminate?: boolean } = {}) {
  return { content: [{ type: "text" as const, text }], details: {}, ...extra };
}

export default function gatherer(pi: ExtensionAPI) {
  let active: string | null = null;
  let taking = false;
  let finished = false;
  let calls = 0;
  let blockedCalls = 0;
  let refusedAnswers = 0;
  let plainEnds = 0;
  let resultBytes = 0;
  let lastReply: AssistantMessage | null = null;
  const attempted = new Set<string>();
  const retryAfter = new Map<string, number>();
  const resumed = new Set<string>();

  function script(cwd: string): string {
    return join(cwd, "workflow-engine", "tools", "gatherer.py");
  }

  function run(cwd: string, args: string[], input = "", signal?: AbortSignal): Promise<CommandResult> {
    return new Promise((resolve, reject) => {
      const child = spawn("/usr/bin/python3", [script(cwd), ...args], {
        cwd,
        shell: false,
        stdio: ["pipe", "pipe", "pipe"],
      });
      let stdout = "";
      let stderr = "";
      let done = false;
      const stop = () => child.kill("SIGTERM");
      const timer = setTimeout(stop, 120_000);
      signal?.addEventListener("abort", stop, { once: true });
      child.stdout.setEncoding("utf8");
      child.stderr.setEncoding("utf8");
      child.stdout.on("data", chunk => { stdout += chunk; });
      child.stderr.on("data", chunk => { stderr += chunk; });
      child.on("error", error => {
        if (!done) {
          done = true;
          clearTimeout(timer);
          signal?.removeEventListener("abort", stop);
          reject(error);
        }
      });
      child.on("close", code => {
        if (!done) {
          done = true;
          clearTimeout(timer);
          signal?.removeEventListener("abort", stop);
          resolve({ code: code ?? 1, stdout, stderr });
        }
      });
      child.stdin.end(input);
    });
  }

  function prompt(task: Task): string {
    return `Row ${task.id}. Question from ${task.source}:\n${task.body}\n` +
      "Answer it with answer_row. Give each fact as a block: a line with path:line or path:first-last,\n" +
      "then the exact lines from the file (at most 12), then a blank line. After the blocks, two or three\n" +
      "sentences that answer the question. If the files do not hold the answer, start with NOT FOUND:\n" +
      "and say where you looked.";
  }

  function activate(task: Task): void {
    attempted.add(task.id);
    active = task.id;
    taking = false;
    finished = false;
    calls = 0;
    blockedCalls = 0;
    refusedAnswers = 0;
    plainEnds = 0;
    resultBytes = 0;
    lastReply = null;
  }

  async function take(cwd: string, signal?: AbortSignal): Promise<TakeResult> {
    const now = Date.now();
    for (const [id, until] of retryAfter) {
      if (until <= now) {
        attempted.delete(id);
        retryAfter.delete(id);
        resumed.add(id);
      }
    }
    const result = await run(cwd, ["take", "--attempted", [...attempted].join(",")], "", signal);
    if (result.code !== 0) return { action: "error", message: result.stderr || result.stdout };
    return JSON.parse(result.stdout) as TakeResult;
  }

  pi.on("input", async (event, ctx) => {
    if (event.text.startsWith("/") || event.source === "extension") return { action: "continue" };
    if (active || taking) return { action: "handled" };
    taking = true;
    try {
      const next = await take(ctx.cwd, ctx.signal);
      if (next.action !== "task") {
        taking = false;
        return { action: "handled" };
      }
      activate(next);
      return { action: "transform", text: prompt(next) };
    } catch {
      taking = false;
      return { action: "handled" };
    }
  });

  pi.on("context", async event => {
    if (!active) return { messages: event.messages };
    const prefix = `Row ${active}.`;
    let start = -1;
    for (let index = 0; index < event.messages.length; index++) {
      const message = event.messages[index];
      if (message.role !== "user") continue;
      const text = typeof message.content === "string"
        ? message.content
        : message.content.map(part => part.type === "text" ? part.text : "").join("");
      if (text.startsWith(prefix)) start = index;
    }
    return { messages: start >= 0 ? event.messages.slice(start) : event.messages };
  });

  pi.on("session_before_compact", async () => ({ cancel: true }));
  pi.on("turn_start", async () => { resultBytes = 0; });

  pi.on("tool_call", async (event, ctx) => {
    if (!active || event.toolName === "answer_row") return;
    // An accepted answer in a batch with another call still gets one more model turn (G11);
    // nothing in that turn may run, and blocking with terminate ends the run.
    if (finished) return { block: true, reason: "row already answered", terminate: true };
    if (calls >= 25) {
      blockedCalls++;
      if (blockedCalls >= 5) {
        const result = await run(ctx.cwd, ["fail", active, "tool limit"], "", ctx.signal);
        if (result.code === 0) finished = true;
        ctx.abort();
      }
      return { block: true, reason: "tool limit reached: call answer_row now, or start with NOT FOUND:" };
    }
    calls++;
  });

  // Pi runs the calls of one turn in parallel, so their tool_result hooks can overlap. The budget
  // counts the results already passed in this turn, so the caps run one at a time.
  let capping: Promise<unknown> = Promise.resolve();

  pi.on("tool_result", async (event, ctx) => {
    if (!active || !["read", "grep", "find", "ls"].includes(event.toolName)) return;
    const turn = capping.then(() => capResult(event, ctx));
    capping = turn.catch(() => undefined);
    return turn;
  });

  async function capResult(event: ToolResultEvent, ctx: ExtensionContext): Promise<ToolResultEventResult> {
    const content = event.content.map(part => part.type === "text" ? part.text : "").join("\n");
    const usage = ctx.getContextUsage();
    const used = (usage?.tokens ?? 0) + Math.ceil(resultBytes / 3);
    // A cut read continues at the file line after the last one kept, so cap needs
    // the number of file lines before this result's first line (read's offset is 1-indexed).
    const offset = event.toolName === "read" ? event.input.offset : undefined;
    const start = typeof offset === "number" && offset > 0 ? Math.floor(offset) - 1 : 0;
    const args = ["cap", "--used-tokens", String(used), "--start", String(start)];
    const result = await run(ctx.cwd, args, content, ctx.signal);
    if (result.code !== 0) return { content: [{ type: "text" as const, text: result.stderr || "cap failed" }], isError: true };
    resultBytes += Buffer.byteLength(result.stdout);
    return { content: [{ type: "text" as const, text: result.stdout }] };
  }

  pi.registerTool({
    name: "answer_row",
    label: "Answer row",
    description: "Submit checked path:line excerpts and close the active gathering row.",
    parameters: Type.Object({ answer: Type.String() }),
    async execute(_id, params, signal, _update, ctx) {
      if (!active || finished) return reply("no active row", { isError: true });
      const result = await run(ctx.cwd, ["answer", active], params.answer, signal);
      if (result.code === 0) {
        finished = true;
        return reply("answer accepted", { terminate: true });
      }
      if (result.code === 3) {
        finished = true;
        ctx.abort();
        return reply(result.stderr, { isError: true, terminate: true });
      }
      refusedAnswers++;
      if (refusedAnswers >= 4) {
        const failed = await run(ctx.cwd, ["fail", active, `answer refused: ${result.stderr.trim()}`], "", signal);
        if (failed.code === 0) finished = true;
        return reply(result.stderr, { isError: true, terminate: finished });
      }
      return reply(result.stderr, { isError: true });
    },
  });

  // agent_end fires for every attempt, including one Pi's retry repeats, so only the last
  // reply of the latest attempt says how the run ended.
  pi.on("agent_end", async event => {
    const replies = event.messages.filter((message): message is AssistantMessage => message.role === "assistant");
    lastReply = replies.at(-1) ?? null;
  });

  pi.on("agent_before_settle", async (event, ctx) => {
    if (!active || finished) return;
    if (lastReply && isContextOverflow(lastReply, ctx.model?.contextWindow)) {
      const result = await run(ctx.cwd, ["fail", active, "context overflow"], "", ctx.signal);
      if (result.code === 0) finished = true;
      return;
    }
    // Any other provider error is the service failing: the row stays in progress.
    if (lastReply?.stopReason === "error") return;
    if (blockedCalls >= 5) {
      const result = await run(ctx.cwd, ["fail", active, "tool limit"], "", ctx.signal);
      if (result.code === 0) finished = true;
      return;
    }
    if (plainEnds++ === 0) {
      return {
        entries: [...event.entries, { type: "custom_message" as const, customType: "gatherer-reminder", content: "You have not called answer_row. Call it now with what you found, or start with NOT FOUND:", display: false }],
        continue: true,
      };
    }
    const result = await run(ctx.cwd, ["fail", active, "answer_row not called"], "", ctx.signal);
    if (result.code === 0) finished = true;
  });

  pi.on("agent_settled", async (_event, ctx) => {
    if (!active) return;
    // A row the service failed is pulled again once, after 10 minutes; a second failure leaves it
    // in progress for the overdue check.
    if (!finished && !resumed.has(active)) retryAfter.set(active, Date.now() + 600_000);
    active = null;
    taking = true;
    try {
      const next = await take(ctx.cwd, ctx.signal);
      if (next.action === "task") {
        activate(next);
        pi.sendUserMessage(prompt(next));
      } else taking = false;
    } catch {
      taking = false;
    }
  });
}
