import { spawn } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export default function checker(pi: ExtensionAPI) {
  let running = false;
  let anotherWake = false;

  function run(cwd: string): Promise<void> {
    return new Promise((resolve, reject) => {
      const script = process.env.CHECKER_SCRIPT;
      if (!script) {
        reject(new Error("CHECKER_SCRIPT is missing"));
        return;
      }
      const child = spawn("/usr/bin/python3", [script, "run"], {
        cwd,
        shell: false,
        stdio: ["ignore", "ignore", "pipe"],
      });
      let stderr = "";
      child.stderr.setEncoding("utf8");
      child.stderr.on("data", chunk => { stderr += chunk; });
      child.on("error", reject);
      child.on("close", code => {
        if (stderr) process.stderr.write(stderr);
        if (code === 0) resolve();
        else reject(new Error(`checker.py exited ${code}`));
      });
    });
  }

  async function drain(cwd: string): Promise<void> {
    do {
      anotherWake = false;
      try {
        await run(cwd);
      } catch (error) {
        process.stderr.write(`${error}\n`);
      }
    } while (anotherWake);
    running = false;
  }

  pi.on("input", (event, ctx) => {
    if (event.text.startsWith("/") || event.source === "extension") {
      return { action: "continue" };
    }
    if (running) {
      anotherWake = true;
      return { action: "handled" };
    }
    running = true;
    void drain(ctx.cwd);
    return { action: "handled" };
  });
}
