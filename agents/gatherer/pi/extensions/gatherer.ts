import { spawn } from "node:child_process";
import { isContextOverflow, type AssistantMessage } from "@earendil-works/pi-ai";
import type { ExtensionAPI, ExtensionContext, ToolResultEvent, ToolResultEventResult } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

type CommandResult = { code: number; stdout: string; stderr: string };
type Task = { action: "task"; id: string; source: string; body: string };
type TakeResult = Task | { action: "idle" | "error"; message?: string };
// The model copies the shape it is shown, so no text it reads shows the call as JSON: a JSON
// example made it write the arguments as plain text instead of calling the tool.
const NEUTRAL_EXAMPLE = "For example, if the question were what port the proxy listens on, a call to answer_row would set citations to one entry with path proxy/config.yaml, line 3 and contains listen: 8080, and answer to The proxy listens on port 8080.";
const REMINDER = "You have not called answer_row. Call it now, with the lines you found as citations, or with an empty citations list and an answer starting NOT FOUND:";
const REFUSAL_LIMIT = 4;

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
    const path = process.env.GATHERER_SCRIPT;
    if (!path) throw new Error("GATHERER_SCRIPT is missing");
    return path;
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
      "Answer with the answer_row tool. Results show line numbers and paths: cite them as shown, never\n" +
      `count lines. ${NEUTRAL_EXAMPLE}\n` +
      "If the files do not hold the answer, call answer_row with no citations and an answer that starts\n" +
      "NOT FOUND: and says where you looked.";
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
    if (["read", "grep", "find", "ls"].includes(event.toolName) && typeof event.input.path === "string") {
      const checked = await run(ctx.cwd, ["secret-check", "--path", event.input.path], "", ctx.signal);
      if (checked.code !== 0) return { block: true, reason: "that file may hold a secret and is not read" };
    }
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
      return { block: true, reason: "tool limit reached: call answer_row now with what you found, or with no citations and an answer starting NOT FOUND:" };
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
    // Only a text result that is not an error can be numbered or have its paths made citable;
    // every result is still capped, so it counts against the row's budget.
    const citable = !event.isError && event.content.some(part => part.type === "text");
    if (citable && event.toolName === "read" && typeof event.input.path === "string") {
      const limit = event.input.limit;
      // Any other offset or limit takes Pi's whole-file path, whose slicing has its own meaning.
      const numberable = (offset === undefined || (Number.isInteger(offset) && (offset as number) >= 1)) &&
        (limit === undefined || (Number.isInteger(limit) && (limit as number) >= 1));
      if (numberable) {
        args.push("--tool", "read", "--path", event.input.path);
        if (limit !== undefined) args.push("--limit", String(limit));
        const truncation = (event.details as { truncation?: { firstLineExceedsLimit?: boolean; outputLines?: number } } | undefined)?.truncation;
        if (truncation?.firstLineExceedsLimit) args.push("--shown", "0");
        else if (typeof truncation?.outputLines === "number") args.push("--shown", String(truncation.outputLines));
      }
    } else if (citable && (event.toolName === "grep" || event.toolName === "find")) {
      args.push("--tool", event.toolName, "--path", typeof event.input.path === "string" ? event.input.path : ctx.cwd);
    }
    const result = await run(ctx.cwd, args, content, ctx.signal);
    if (result.code !== 0) return { content: [{ type: "text" as const, text: result.stderr || "cap failed" }], isError: true };
    resultBytes += Buffer.byteLength(result.stdout);
    return { content: [{ type: "text" as const, text: result.stdout }] };
  }

  // One count for both kinds of refused answer: a call gatherer.py refuses in execute, and a call
  // Pi's schema check refuses before execute runs. The fourth fails the row and ends the run.
  // finished is set before fail starts, so a refusal that arrives meanwhile is not counted again.
  async function refuse(ctx: ExtensionContext, reason: string): Promise<void> {
    refusedAnswers++;
    if (refusedAnswers < REFUSAL_LIMIT || !active || finished) return;
    finished = true;
    await run(ctx.cwd, ["fail", active, `answer refused: ${reason}`]);
    ctx.abort();
  }

  pi.registerTool({
    name: "answer_row",
    label: "Answer row",
    description: "Close the active row. citations: the lines that support your answer, each with path and line as results show them, last_line for a range of up to 12 lines, and contains, a few words copied from those lines. The tool quotes the lines itself. answer: two or three sentences. With no citations, the answer must start NOT FOUND:.",
    parameters: Type.Object({
      citations: Type.Array(Type.Object({
        path: Type.String(),
        line: Type.Integer(),
        last_line: Type.Optional(Type.Integer()),
        contains: Type.String(),
      }), { description: "the lines that support the answer" }),
      answer: Type.String({ description: "two or three sentences, or NOT FOUND: what was searched" }),
    }),
    async execute(_id, params, signal, _update, ctx) {
      if (!active || finished) return reply("no active row", { isError: true });
      const result = await run(ctx.cwd, ["answer", active, "--looked", String(calls)], JSON.stringify(params), signal);
      if (result.code === 0) {
        finished = true;
        return reply("answer accepted", { terminate: true });
      }
      if (result.code === 3) {
        finished = true;
        ctx.abort();
        return reply(result.stderr, { isError: true, terminate: true });
      }
      await refuse(ctx, result.stderr.trim());
      return reply(result.stderr, { isError: true, terminate: finished });
    },
  });

  // A call that fails Pi's schema check never reaches execute: Pi answers it with its own error
  // and emits tool_execution_end with no durationMs. An abort also ends a call that way, with
  // "Operation aborted", so nothing is counted once the run's signal is aborted.
  pi.on("tool_execution_end", async (event, ctx) => {
    if (event.toolName !== "answer_row" || !event.isError || event.durationMs !== undefined) return;
    if (!active || finished || ctx.signal?.aborted) return;
    const content = (event.result?.content ?? []) as { type: string; text?: string }[];
    const text = content.map(part => part.type === "text" ? part.text ?? "" : "").join("");
    // Pi appends the arguments after a blank line; the resolution keeps only the error.
    const cut = text.indexOf("\n\nReceived arguments:");
    await refuse(ctx, (cut >= 0 ? text.slice(0, cut) : text).trim());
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
    const plain = lastReply?.content.filter(part => part.type === "text").map(part => part.text).join("").trim() ?? "";
    let refusal = "";
    if (plain.startsWith("NOT FOUND:")) {
      const result = await run(ctx.cwd, ["answer", active, "--looked", String(calls)], JSON.stringify({ citations: [], answer: plain }), ctx.signal);
      if (result.code === 0 || result.code === 3) { finished = true; return; }
      if (result.code === 1 && result.stderr.trim().startsWith("answer refused:")) refusal = result.stderr.trim();
    }
    if (blockedCalls >= 5) {
      const result = await run(ctx.cwd, ["fail", active, "tool limit"], "", ctx.signal);
      if (result.code === 0) finished = true;
      return;
    }
    if (plainEnds++ === 0) {
      return {
        entries: [...event.entries, { type: "custom_message" as const, customType: "gatherer-reminder", content: refusal ? `${refusal} ${REMINDER}` : REMINDER, display: false }],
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
