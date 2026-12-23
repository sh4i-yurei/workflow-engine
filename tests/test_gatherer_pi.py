"""Real Pi 1.9.1 RPC tests of the gatherer extension against a scripted chat endpoint.

Each case starts Pi in RPC mode with a temporary copy of the committed agent folder
(`agents/gatherer/pi/`, with `baseUrl` pointed at a local fake endpoint), the fake `rig`
first on PATH, and drives the RPC pipe the way OpenRig's runner does: every wake is a
`prompt` with `streamingBehavior` `steer`.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import test_checker


pytestmark = pytest.mark.skipif(
    os.environ.get("GATHERER_PI") != "1", reason="Pi integration gate"
)
ROOT = Path(__file__).resolve().parents[1]
PI = ROOT / "node_modules/.bin/pi"
AGENT = ROOT / "agents/gatherer/pi"
NO_ROOM = (
    "[no room left for more reading: call answer_row now with what you found, "
    "or with no citations and an answer starting NOT FOUND:]"
)
REMINDER = (
    "You have not called answer_row. Call it now, with the lines you found as "
    "citations, or with an empty citations list and an answer starting NOT FOUND:"
)
LOOK_REFUSAL = (
    "answer refused: nothing has been looked at for this row yet. If the question "
    "names a file, read it; otherwise grep the folder the question names for one "
    "distinctive word or name from the question, read around the matches with offset "
    "and limit, then call answer_row."
)
NEUTRAL_EXAMPLE = (
    "For example, if the question were what port the proxy listens on, a call to "
    "answer_row would set citations to one entry with path proxy/config.yaml, line 3 "
    "and contains listen: 8080, and answer to The proxy listens on port 8080."
)
DESCRIPTION = (
    "Close the active row. citations: the lines that support your answer, each with "
    "path and line as results show them, last_line for a range of up to 12 lines, and "
    "contains, a few words copied from those lines. The tool quotes the lines itself. "
    "answer: two or three sentences. With no citations, the answer must start NOT FOUND:."
)
SLOW_CHECK = """\
import os, runpy, sys, time
from pathlib import Path
if sys.argv[1:2] == ["secret-check"]:
    Path(os.environ["FAKE_RIG_ROOT"], "secret-check-started").write_text("")
    time.sleep(30)
sys.argv[0] = os.environ["REAL_GATHERER_SCRIPT"]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
NON_REFUSAL_ANSWER_ERROR = """\
import os, runpy, sys
if sys.argv[1:2] == ["answer"]:
    print("Traceback: simulated answer failure", file=sys.stderr)
    sys.exit(1)
sys.argv[0] = os.environ["REAL_GATHERER_SCRIPT"]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
NOTE = re.compile(
    r"\[cut at line (\d+) of this result; read again with offset (\d+) to continue\]\n?$"
)
OVERFLOW = {
    "error": {
        "code": 400,
        "message": "the request exceeds the available context size, try increasing it",
        "type": "exceed_context_size_error",
    }
}
FAST_RETRY = {
    "enabled": True,
    "maxRetries": 1,
    "baseDelayMs": 1,
    "provider": {"maxRetries": 1, "maxRetryDelayMs": 0},
}
CLOCK = """\
const fs = require("fs");
const file = process.env.FAKE_CLOCK_FILE;
const real = Date.now;
let offset = 0;
function load() {
  try { offset = Number(fs.readFileSync(file, "utf8")) || 0; } catch (error) { offset = 0; }
}
load();
setInterval(load, 50).unref();
Date.now = () => real() + offset;
"""
RIG = """\
#!/usr/bin/env python3
import json, os, sys, tempfile, time
from pathlib import Path
root = Path(os.environ["FAKE_RIG_ROOT"])
args = sys.argv[1:]


def save(rows):
    with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as new:
        new.write(json.dumps(rows))
    os.replace(new.name, root / "rows.json")


with (root / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
rows = json.loads((root / "rows.json").read_text())
if args[1] == "list":
    time.sleep(float(os.environ.get("FAKE_RIG_DELAY", "0")))
    out = [r for r in rows if r["state"] in ("pending", "in-progress")]
elif args[1] == "claim":
    r = next(x for x in rows if x["qitemId"] == args[2])
    r["state"] = "in-progress"
    save(rows)
    out = r
elif args[1] == "show":
    out = next(x for x in rows if x["qitemId"] == args[2])
elif args[1] == "update":
    r = next(x for x in rows if x["qitemId"] == args[2])
    r["state"] = "done"
    r["resolution"] = next(x[13:] for x in args if x.startswith("--resolution="))
    save(rows)
    out = r
else:
    sys.exit(2)
print(json.dumps(out))
"""


def completion(step, number):
    """The streamed chunks of one scripted model turn."""
    chunk = {
        "id": f"chat-{number}",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gen",
        "choices": [{"index": 0, "delta": {}, "finish_reason": None}],
    }
    parts = []
    if "reasoning" in step:
        parts.append(
            {
                **chunk,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"reasoning_content": step["reasoning"]},
                        "finish_reason": None,
                    }
                ],
            }
        )
    tools = step.get("tools") or ([step] if "tool" in step else [])
    if tools:
        chunk["choices"][0]["delta"] = {
            "tool_calls": [
                {
                    "index": index,
                    "id": f"call-{number}-{index}",
                    "type": "function",
                    "function": {
                        "name": tool["tool"],
                        "arguments": tool["raw"]
                        if "raw" in tool
                        else json.dumps(tool.get("args", {})),
                    },
                }
                for index, tool in enumerate(tools)
            ]
        }
        finish = "tool_calls"
    elif "content" in step or "reasoning" not in step:
        chunk["choices"][0]["delta"] = {"content": step.get("content", "")}
        finish = "stop"
    else:
        finish = "stop"
    if tools or "content" in step or "reasoning" not in step:
        parts.append(chunk)
    finish = step.get("finish", finish)
    end = {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
    tokens = step.get("tokens", 4400)
    usage = {
        **chunk,
        "choices": [],
        "usage": {
            "prompt_tokens": tokens,
            "completion_tokens": 25,
            "total_tokens": tokens + 25,
        },
    }
    return [*parts, end, usage]


class Harness:
    def __init__(
        self,
        root,
        steps,
        rows=(),
        *,
        list_delay=0,
        default_step=None,
        settings=None,
        extension=True,
        slow_secret_check=False,
        answer_failure=False,
    ):
        self.root = root
        self.steps = list(steps)
        self.default_step = default_step or {"content": "finished"}
        self.requests = []
        self.events = []
        self.stderr = []
        script = root / "workflow-engine/tools/gatherer.py"
        script.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "tools/gatherer.py", script)
        root.joinpath("rows.json").write_text(json.dumps(list(rows)))
        root.joinpath("calls.jsonl").write_text("")
        root.joinpath("clock-offset").write_text("0")
        root.joinpath("clock.cjs").write_text(CLOCK)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        bin_dir.joinpath("rig").write_text(RIG)
        bin_dir.joinpath("rig").chmod(0o755)
        self._server = self._start_server()
        agent = self._prepare_agent(settings, extension)
        env = dict(os.environ)
        env.update(
            PATH=f"{bin_dir}:{env['PATH']}",
            HOME=str(root),
            FAKE_RIG_ROOT=str(root),
            FAKE_RIG_DELAY=str(list_delay),
            FAKE_CLOCK_FILE=str(root / "clock-offset"),
            NODE_OPTIONS=f"{env.get('NODE_OPTIONS', '')} --require {root / 'clock.cjs'}".strip(),
            OPENRIG_SESSION_NAME="test-gatherer@rig-x",
            PI_CODING_AGENT_DIR=str(agent),
            PI_OFFLINE="1",
            PI_SKIP_VERSION_CHECK="1",
            GATHERER_SCRIPT=str(ROOT / "tools/gatherer.py"),
        )
        if slow_secret_check:
            root.joinpath("slow-check.py").write_text(SLOW_CHECK)
            env["REAL_GATHERER_SCRIPT"] = env["GATHERER_SCRIPT"]
            env["GATHERER_SCRIPT"] = str(root / "slow-check.py")
        if answer_failure:
            root.joinpath("answer-failure.py").write_text(NON_REFUSAL_ANSWER_ERROR)
            env["REAL_GATHERER_SCRIPT"] = env["GATHERER_SCRIPT"]
            env["GATHERER_SCRIPT"] = str(root / "answer-failure.py")
        self._start_pi(env)

    def _start_pi(self, env):
        self.process = subprocess.Popen(
            [
                str(PI),
                "--mode",
                "rpc",
                "--model",
                "llamaswap/gen",
                "--no-session",
                "--no-skills",
                "--no-context-files",
                "--no-mcp",
                "--approve",
            ],
            cwd=self.root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._read_output, daemon=True).start()
        threading.Thread(target=self._read_errors, daemon=True).start()

    def _start_server(self):
        harness = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                assert self.path == "/v1/chat/completions"
                payload = json.loads(
                    self.rfile.read(int(self.headers["Content-Length"]))
                )
                harness.requests.append(payload)
                step = harness.steps.pop(0) if harness.steps else harness.default_step
                time.sleep(step.get("delay", 0))
                if step.get("status", 200) != 200:
                    body = json.dumps(step.get("body", {"error": {"message": "down"}}))
                    self.send_response(step["status"])
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body.encode())
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for part in completion(step, len(harness.requests)):
                    self.wfile.write(f"data: {json.dumps(part)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def _prepare_agent(self, settings_override, extension):
        agent = self.root / "agent"
        shutil.copytree(AGENT, agent)
        models = json.loads((agent / "models.json").read_text())
        models["providers"]["llamaswap"]["baseUrl"] = (
            f"http://127.0.0.1:{self._server.server_port}/v1"
        )
        (agent / "models.json").write_text(json.dumps(models))
        if settings_override:
            settings = json.loads((agent / "settings.json").read_text())
            settings.update(settings_override)
            (agent / "settings.json").write_text(json.dumps(settings))
        if not extension:
            shutil.rmtree(agent / "extensions", ignore_errors=True)
        return agent

    def _read_output(self):
        for line in self.process.stdout:
            try:
                self.events.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    def _read_errors(self):
        for line in self.process.stderr:
            self.stderr.append(line)

    def send(self, text, streaming="steer"):
        message = {
            "id": f"request-{time.monotonic_ns()}",
            "type": "prompt",
            "message": text,
        }
        if streaming:
            message["streamingBehavior"] = streaming
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        return message["id"]

    def abort(self):
        message = {"id": f"abort-{time.monotonic_ns()}", "type": "abort"}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()
        return message["id"]

    def until(self, condition, seconds=60, step=0.05):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if condition():
                return
            if self.process.poll() is not None:
                break
            time.sleep(step)
        pytest.fail(
            f"condition not met; exit={self.process.poll()} "
            f"stderr={''.join(self.stderr)[-2000:]} events={self.events[-4:]} "
            f"requests={len(self.requests)} calls={self.calls()}"
        )

    def response(self, request_id):
        found = []

        def answered():
            found[:] = [
                e
                for e in self.events
                if e.get("type") == "response" and e.get("id") == request_id
            ]
            return bool(found)

        self.until(answered)
        return found[0]

    def settled(self):
        return sum(1 for e in self.events if e.get("type") == "agent_settled")

    def wait_settled(self, count=1):
        self.until(lambda: self.settled() >= count)

    def set_clock(self, seconds):
        self.root.joinpath("clock-offset").write_text(str(int(seconds * 1000)))
        time.sleep(0.4)

    def calls(self):
        return [
            json.loads(line)
            for line in self.root.joinpath("calls.jsonl").read_text().splitlines()
        ]

    def rig(self, verb, row_id=None):
        return [
            c
            for c in self.calls()
            if c[1] == verb and (row_id is None or c[2] == row_id)
        ]

    def rows(self):
        return {
            r["qitemId"]: r
            for r in json.loads(self.root.joinpath("rows.json").read_text())
        }

    def close(self):
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self._server.shutdown()


class CheckerHarness(Harness):
    """Real Pi with the checker's files, a fake model the test can hold, and one row."""

    def __init__(self, root, body):
        self.root = root
        self.events = []
        self.stderr = []
        self.model = test_checker.Model()
        self.model.pause = threading.Event()
        self.requests = self.model.requests
        root.joinpath("rows.json").write_text(json.dumps([test_checker.row("A", body)]))
        root.joinpath("calls.jsonl").write_text("")
        bin_dir = root / "bin"
        bin_dir.mkdir()
        bin_dir.joinpath("rig").write_text(RIG)
        bin_dir.joinpath("rig").chmod(0o755)
        agent = root / "agent"
        shutil.copytree(ROOT / "agents/checker/pi", agent)
        models = json.loads((agent / "models.json").read_text())
        models["providers"]["llamaswap"]["baseUrl"] = (
            f"http://127.0.0.1:{self.model.server.server_port}/v1"
        )
        (agent / "models.json").write_text(json.dumps(models))
        env = dict(os.environ)
        # The seat runs checker.py by path, so it must import without help.
        env.pop("PYTHONPATH", None)
        env.update(
            PATH=f"{bin_dir}:{env['PATH']}",
            HOME=str(root),
            FAKE_RIG_ROOT=str(root),
            OPENRIG_SESSION_NAME="test-checker@rig-x",
            PI_CODING_AGENT_DIR=str(agent),
            PI_OFFLINE="1",
            PI_SKIP_VERSION_CHECK="1",
            CHECKER_SCRIPT=str(ROOT / "tools/checker.py"),
            CHECKER_READS=json.dumps([str(root)]),
        )
        self._start_pi(env)

    def close(self):
        self.model.pause.set()
        self.process.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
        self.model.close()


def row(name, body="Find the line", state="pending", tags=()):
    return {
        "qitemId": name,
        "tsCreated": f"2026-12-16T20:00:0{ord(name[0]) % 10}Z",
        "sourceSession": "caller@rig-x",
        "destinationSession": "test-gatherer@rig-x",
        "state": state,
        "tags": list(tags),
        "body": body,
    }


def task_prompt(row_id, body):
    return (
        f"Row {row_id}. Question from caller@rig-x:\n{body}\n"
        "Answer with the answer_row tool. Results show line numbers and paths: cite them as shown, never\n"
        f"count lines. {NEUTRAL_EXAMPLE}\n"
        "If the files do not hold the answer, call answer_row with no citations and an answer that starts\n"
        "NOT FOUND: and says where you looked."
    )


def wake(row_id):
    return f"Queue handoff: {row_id} - check your queue."


def answer(text="NOT FOUND: searched the named folder"):
    if text.startswith("NOT FOUND:"):
        return {"tool": "answer_row", "args": {"citations": [], "answer": text}}
    reference, quote, prose = text.split("\n", 2)
    path, number = reference.rsplit(":", 1)
    contains = quote if len(quote.strip()) >= 6 else quote + " placeholder"
    return {
        "tool": "answer_row",
        "args": {
            "citations": [{"path": path, "line": int(number), "contains": contains}],
            "answer": prose.strip(),
        },
    }


def read(path, tokens=4400):
    return {"tool": "read", "args": {"path": path}, "tokens": tokens}


def ls(path="."):
    return {"tool": "ls", "args": {"path": path}}


def text_of(message):
    content = message.get("content")
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content)
    return content or ""


def user_texts(request):
    return [text_of(m) for m in request["messages"] if m.get("role") == "user"]


def tool_texts(request):
    return [text_of(m) for m in request["messages"] if m.get("role") == "tool"]


def body(request):
    return json.dumps(request)


def lines_file(path, letter):
    """A 12,000-byte file of 120 lines of 100 bytes each."""
    contents = "".join(
        f"{letter}{index:03d}" + letter * 95 + "\n" for index in range(120)
    )
    assert len(contents.encode()) == 12000
    path.write_text(contents)
    return contents


@pytest.fixture
def run_pi(tmp_path):
    running = []

    def start(steps, rows=(), **options):
        case_root = tmp_path / f"case-{len(running)}"
        case_root.mkdir()
        harness = Harness(case_root, steps, rows, **options)
        running.append(harness)
        return harness

    yield start
    for harness in running:
        harness.close()


def test_x1_wake_text_is_replaced_by_the_queue_task(run_pi):
    h = run_pi([ls(), answer()], [row("A", "Where is the route?")])
    h.send("any wake text at all")
    h.wait_settled()
    first = h.requests[0]
    assert user_texts(first)[-1] == task_prompt("A", "Where is the route?")
    assert "any wake text at all" not in body(first)


@pytest.mark.parametrize(
    "rows", [[], [row("F", tags=["stuck-sweep-finding"], state="pending")]]
)
def test_x2_idle_wake_spends_no_model_request(run_pi, rows):
    h = run_pi([], rows)
    reply = h.response(h.send(wake("F")))
    assert reply["success"] is True
    assert len(h.rig("list")) == 1
    time.sleep(1)
    assert h.requests == []
    assert h.rig("claim") == []
    assert h.settled() == 0


def test_x3_wakes_while_busy_do_not_mix_rows(run_pi):
    steps = [
        {**read("a.txt"), "delay": 3},
        answer(),
        ls(),
        answer(),
    ]
    h = run_pi(steps, [row("A", "Body of question A"), row("B", "Body of question B")])
    (h.root / "a.txt").write_text("UNIQUE-A-LINE-7731\n")
    h.send(wake("A"))
    h.until(lambda: len(h.requests) >= 1)
    first_wake = h.response(h.send("Queue handoff: A - steer wake one."))
    second_wake = h.response(h.send("Queue handoff: B - steer wake two."))
    assert first_wake["success"] and second_wake["success"]
    h.until(lambda: h.rows()["B"]["state"] == "done")
    h.wait_settled(2)
    for request in h.requests:
        assert "steer wake one" not in body(request)
        assert "steer wake two" not in body(request)
    assert len(h.rig("update", "A")) == 1
    assert len(h.rig("claim", "B")) == 1
    b_requests = [r for r in h.requests if "Row B. Question" in body(r)]
    assert b_requests, "row B never started"
    assert "Body of question A" not in body(b_requests[0])
    assert "UNIQUE-A-LINE-7731" not in body(b_requests[0])
    assert all("Row B. Question" not in body(r) for r in h.requests[:2])


def test_x4_reading_budget_is_cumulative_across_turns(run_pi):
    steps = [
        read("a.txt", 4400),
        read("b.txt", 8400),
        read("c.txt", 10300),
        answer(),
    ]
    h = run_pi(steps, [row("A")])
    first = lines_file(h.root / "a.txt", "a")
    second = lines_file(h.root / "b.txt", "b")
    lines_file(h.root / "c.txt", "c")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 4
    assert tool_texts(h.requests[1])[-1].startswith("1: " + first.splitlines()[0])
    cut = tool_texts(h.requests[2])[-1]
    note = NOTE.search(cut)
    assert note, cut[-200:]
    kept = cut[: note.start()]
    assert len(kept.encode()) <= 5520
    assert (
        kept and kept.startswith("1: " + second.splitlines()[0]) and kept.endswith("\n")
    )
    assert int(note.group(2)) == kept.count("\n") + 1
    assert tool_texts(h.requests[3])[-1].rstrip("\n") == NO_ROOM


def test_x5_valid_answer_closes_the_row_with_no_further_request(run_pi):
    h = run_pi([ls(), answer()], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 2
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: searched the named folder"


def test_x5_answer_in_the_same_turn_as_a_read_closes_once(run_pi):
    h = run_pi(
        [{"tools": [answer(), read("a.txt")]}, read("a.txt")],
        [row("A")],
    )
    (h.root / "a.txt").write_text("alpha\n")
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 2
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: searched the named folder"


def test_look_p6_first_answer_refused_then_look_allows_answer(run_pi):
    h = run_pi([answer(), ls(), answer()], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 3
    assert tool_texts(h.requests[1])[-1] == LOOK_REFUSAL + "\n"
    assert h.rig("update", "A") and len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: searched the named folder"


def test_look_p7_four_no_look_answers_fail_the_row(run_pi):
    h = run_pi([answer()] * 4, [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 4
    assert len(h.rig("update", "A")) == 1
    resolution = h.rows()["A"]["resolution"]
    assert resolution.startswith("NOT ANSWERED: answer refused: answer refused: ")
    assert "nothing has been looked at for this row yet." in resolution


def test_look_p8_plain_not_found_refusal_is_in_exact_reminder(run_pi):
    h = run_pi([{"content": "NOT FOUND: nothing here"}] * 2, [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    reminders = [
        text_of(m) for m in h.requests[1]["messages"] if REMINDER in text_of(m)
    ]
    assert reminders == [LOOK_REFUSAL + " " + REMINDER]
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT ANSWERED: answer_row not called"


def test_look_p8b_plain_not_found_closes_after_look(run_pi):
    h = run_pi(
        [
            {"content": "NOT FOUND: nothing here"},
            ls(),
            {"content": "NOT FOUND: nothing here"},
        ],
        [row("A")],
    )
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 3
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: nothing here"


def test_look_p8d_non_refusal_stderr_stays_out_of_reminder(run_pi):
    h = run_pi(
        [{"content": "NOT FOUND: nothing here"}, {"content": "Still here"}],
        [row("A")],
        answer_failure=True,
    )
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    reminders = [
        text_of(m) for m in h.requests[1]["messages"] if REMINDER in text_of(m)
    ]
    assert reminders == [REMINDER]
    assert "Traceback" not in body(h.requests[1])


def test_look_p9_blocked_secret_read_does_not_count(run_pi):
    h = run_pi([read("~/Documents/alpha/.env"), answer()], [row("A")])
    alpha = h.root / "Documents/alpha"
    alpha.mkdir(parents=True)
    (alpha / ".env").write_text("private\n")
    h.send(wake("A"))
    h.until(lambda: len(h.requests) >= 3)
    assert "that file may hold a secret" in tool_texts(h.requests[1])[-1]
    assert tool_texts(h.requests[2])[-1] == LOOK_REFUSAL + "\n"
    assert h.rig("update", "A") == []


def test_look_p10_count_resets_for_next_row(run_pi):
    h = run_pi([ls(), answer(), answer()], [row("A"), row("B")])
    h.send(wake("A"))
    h.until(lambda: len(h.requests) >= 3)
    assert h.rows()["A"]["resolution"] == "NOT FOUND: searched the named folder"
    assert tool_texts(h.requests[2]) == []
    h.until(lambda: len(h.requests) >= 4)
    assert tool_texts(h.requests[3])[-1] == LOOK_REFUSAL + "\n"
    assert h.rig("update", "B") == []


def test_x6_refused_answer_names_the_reference_and_the_run_continues(run_pi):
    good = "a.txt:1\nalpha value\n\nThe file starts with alpha."
    h = run_pi(
        [ls(), answer("a.txt:5\nalpha value\n\nWrong line."), answer(good)],
        [row("A")],
    )
    (h.root / "a.txt").write_text("alpha value\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 3
    refusal = tool_texts(h.requests[2])[-1]
    assert "a.txt:5" in refusal
    assert len(h.rig("update", "A")) == 1
    assert (
        h.rows()["A"]["resolution"]
        == f"{h.root / 'a.txt'}:1\nalpha value\n\nThe file starts with alpha."
    )


def test_x6_four_refused_answers_fail_the_row(run_pi):
    h = run_pi(
        [ls(), answer("a.txt:5\nalpha value\n\nWrong line.")]
        + [answer("a.txt:5\nalpha value\n\nWrong line.")] * 3,
        [row("A")],
    )
    (h.root / "a.txt").write_text("alpha value\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 5
    assert len(h.rig("update", "A")) == 1
    resolution = h.rows()["A"]["resolution"]
    assert resolution.startswith("NOT ANSWERED: answer refused")
    assert "a.txt:5" in resolution


def test_x7_two_plain_endings_get_one_reminder_then_fail(run_pi):
    h = run_pi([{"content": "I found it"}, {"content": "Still no call"}], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    assert all(REMINDER not in text_of(m) for m in h.requests[0]["messages"])
    assert sum(REMINDER in text_of(m) for m in h.requests[1]["messages"]) == 1
    updates = h.rig("update", "A")
    assert len(updates) == 1
    assert h.rows()["A"]["resolution"] == "NOT ANSWERED: answer_row not called"


def test_x7_plain_ending_then_answer_closes_with_the_answer(run_pi):
    h = run_pi(
        [{"content": "I found it"}, ls(), answer("NOT FOUND: looked in src/")],
        [row("A")],
    )
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 3
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: looked in src/"


def test_p4_reasoning_is_replayed_before_answer(run_pi):
    h = run_pi(
        [{"reasoning": "R1", **ls()}, answer("NOT FOUND: looked in src/")], [row("A")]
    )
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    assistants = [m for m in h.requests[1]["messages"] if m.get("role") == "assistant"]
    assert [m.get("reasoning_content") for m in assistants] == ["R1"]
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: looked in src/"


def test_p5_two_cut_reasoning_replies_get_one_reminder_then_fail(run_pi):
    h = run_pi(
        [
            {"reasoning": "R1", "finish": "length"},
            {"reasoning": "R2", "finish": "length"},
        ],
        [row("A")],
    )
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    assert all(REMINDER not in text_of(m) for m in h.requests[0]["messages"])
    assert sum(REMINDER in text_of(m) for m in h.requests[1]["messages"]) == 1
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT ANSWERED: answer_row not called"


def test_x8_thinking_on_read_tools_only_and_no_summarising(run_pi):
    h = run_pi([read("a.txt")] * 5 + [answer()], [row("A")])
    (h.root / "a.txt").write_text("alpha\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 6
    for request in h.requests:
        assert request["chat_template_kwargs"]["enable_thinking"] is True
        assert request["chat_template_kwargs"]["preserve_thinking"] is True
        assert sorted(tool["function"]["name"] for tool in request["tools"]) == [
            "answer_row",
            "find",
            "grep",
            "ls",
            "read",
        ]
        assert "context summarization assistant" not in body(request)


def test_x9_tool_limit_blocks_aborts_and_fails(run_pi):
    h = run_pi([read("a.txt")] * 31, [row("A")])
    (h.root / "a.txt").write_text("alpha\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 30
    for number in range(1, 26):
        assert "tool limit reached" not in tool_texts(h.requests[number])[-1]
    for number in range(26, 30):
        assert "tool limit reached" in tool_texts(h.requests[number])[-1]
    assert any(
        m.get("stopReason") == "aborted"
        for e in h.events
        if e.get("type") == "agent_end"
        for m in e.get("messages", [])
    )
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT ANSWERED: tool limit"


@pytest.mark.parametrize("command", ["/followup hello", "/openrig-compact"])
def test_x10_slash_commands_pass_through_untouched(run_pi, command):
    def outcome(harness):
        reply = harness.response(harness.send(command))
        disposition = reply.get("data", {}).get("disposition")
        if disposition == "started":
            harness.wait_settled()
        return reply["success"], disposition, [user_texts(r) for r in harness.requests]

    with_extension = run_pi([], [row("A")])
    without_extension = run_pi([], [row("A")], extension=False)
    assert outcome(with_extension) == outcome(without_extension)
    assert with_extension.rig("list") == []
    assert with_extension.rows()["A"]["state"] == "pending"


def test_x11_settle_time_take_is_single_flight(run_pi):
    h = run_pi(
        [ls(), answer(), ls(), answer(), ls(), answer()],
        [row("A"), row("B"), row("C")],
        list_delay=1,
    )
    h.send(wake("A"))
    h.until(lambda: any(e.get("type") == "agent_end" for e in h.events), step=0.01)
    h.send(wake("B"))
    h.until(lambda: h.rows()["C"]["state"] == "done")
    h.wait_settled(3)
    assert len(h.rig("claim", "B")) == 1
    calls = h.calls()
    b_closed = calls.index(next(c for c in calls if c[1] == "update" and c[2] == "B"))
    c_claimed = calls.index(next(c for c in calls if c[1] == "claim" and c[2] == "C"))
    assert c_claimed > b_closed
    b_prompts = [
        e
        for e in h.events
        if e.get("type") == "message_end"
        and e["message"].get("role") == "user"
        and text_of(e["message"]).startswith("Row B.")
    ]
    assert len(b_prompts) == 1
    assert not any("Row B." in body(r) and "Row C." in body(r) for r in h.requests)


def test_x12_reads_in_one_turn_share_the_budget(run_pi):
    h = run_pi(
        [{"tools": [read("a.txt"), read("b.txt")], "tokens": 4400}, answer()],
        [row("A")],
    )
    first = lines_file(h.root / "a.txt", "a")
    second = lines_file(h.root / "b.txt", "b")
    h.send(wake("A"))
    h.wait_settled()
    results = tool_texts(h.requests[1])
    assert len(results) == 2
    kept = [NOTE.sub("", text) for text in results]
    assert sum(len(text.encode()) for text in kept) <= 17520
    assert sum(1 for text in results if NOTE.search(text)) == 2
    assert kept[0].startswith("1: " + first.splitlines()[0]) or kept[0].startswith(
        "1: " + second.splitlines()[0]
    )
    assert kept[1].startswith("1: " + first.splitlines()[0]) or kept[1].startswith(
        "1: " + second.splitlines()[0]
    )


def test_x13_context_overflow_fails_the_row(run_pi):
    h = run_pi([{"status": 400, "body": OVERFLOW}], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 1
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT ANSWERED: context overflow"


@pytest.mark.parametrize("status", [502, 404])
def test_x13_service_failure_leaves_the_row_and_resumes_it_once(run_pi, status):
    h = run_pi(
        [],
        [row("A")],
        default_step={"status": status, "body": {"error": {"message": "service down"}}},
        settings={"retry": FAST_RETRY} if status == 502 else None,
    )
    h.send(wake("A"))
    h.wait_settled()
    if status == 502:
        assert len(h.requests) > 1, "Pi did not retry the 502"
    assert len(h.rig("show", "A")) == 1
    h.set_clock(9 * 60)
    h.response(h.send(wake("A")))
    assert len(h.rig("show", "A")) == 1
    h.set_clock(10 * 60 + 1)
    h.response(h.send(wake("A")))
    h.wait_settled(2)
    assert len(h.rig("show", "A")) == 2
    h.set_clock(25 * 60)
    h.response(h.send(wake("A")))
    assert len(h.rig("show", "A")) == 2
    assert h.rig("update") == []
    assert h.rows()["A"]["state"] == "in-progress"


def test_tuning_x1_real_pi_read_has_citable_line_numbers(run_pi):
    h = run_pi(
        [
            read("f.txt"),
            {"tool": "read", "args": {"path": "f.txt", "offset": 2, "limit": 2}},
            {"tool": "read", "args": {"path": "f.txt", "limit": 0}},
            answer(),
        ],
        [row("A")],
    )
    (h.root / "f.txt").write_text("l1\nl2\nl3\nl4\nl5\n")
    h.send(wake("A"))
    h.wait_settled()
    whole = tool_texts(h.requests[1])[-1]
    assert whole.rstrip("\n") == "1: l1\n2: l2\n3: l3\n4: l4\n5: l5"
    assert "6: " not in whole
    ranged = tool_texts(h.requests[2])[-1]
    assert ranged.startswith("2: l2\n3: l3\n\n[")
    assert re.fullmatch(
        r"2: l2\n3: l3\n\n\[\d+ more lines in file\. Use offset=4 to continue\.\]\n?",
        ranged,
    ), ranged
    unnumbered = tool_texts(h.requests[3])[-1]
    assert not re.search(r"(?m)^\d+: ", unnumbered), unnumbered


def test_tuning_x2_large_read_numbers_every_shown_line_exactly(run_pi):
    h = run_pi([read("a.txt"), answer()], [row("A")])
    (h.root / "a.txt").write_text("".join(f"l{n}\n" for n in range(1, 2101)))
    h.send(wake("A"))
    h.wait_settled()
    result = tool_texts(h.requests[1])[-1]
    cut = NOTE.search(result)
    assert cut, result[-200:]
    kept = result[: cut.start()].split("\n")
    assert kept[-1] == ""
    kept = kept[:-1]
    assert kept == [f"{n}: l{n}" for n in range(1, len(kept) + 1)]
    assert int(cut.group(1)) == len(kept) + 1 == int(cut.group(2))
    assert "2001: " not in result


def test_tuning_x3_real_pi_grep_paths_are_citable(run_pi):
    h = run_pi(
        [
            {"tool": "grep", "args": {"pattern": "needle", "path": "sub"}},
            {"tool": "grep", "args": {"pattern": "needle", "path": "sub/deep/b.txt"}},
            answer(),
        ],
        [row("A")],
    )
    (h.root / "sub/deep").mkdir(parents=True)
    (h.root / "sub/a.txt").write_text("needle one\n")
    (h.root / "sub/deep/b.txt").write_text("hay\nneedle two\n")
    h.send(wake("A"))
    h.wait_settled()
    folder = tool_texts(h.requests[1])[-1]
    assert "sub/a.txt:1: needle one" in folder
    assert "sub/deep/b.txt:2: needle two" in folder
    assert tool_texts(h.requests[2])[-1].startswith("sub/deep/b.txt:2: needle two")


def structured_answer(
    path="a.txt",
    line=1,
    contains="first line",
    answer_text="The first line is present.",
):
    return {
        "tool": "answer_row",
        "args": {
            "citations": [{"path": path, "line": line, "contains": contains}],
            "answer": answer_text,
        },
    }


def test_tuning_x4_valid_structured_answer_closes_with_no_further_request(run_pi):
    h = run_pi([ls(), structured_answer()], [row("A")])
    (h.root / "a.txt").write_text("first line\n")
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 2
    assert len(h.rig("update", "A")) == 1
    assert (
        h.rows()["A"]["resolution"]
        == f"{h.root / 'a.txt'}:1\nfirst line\n\nThe first line is present."
    )


def test_tuning_x4_wrong_line_is_refused_with_numbered_lines_then_closes(run_pi):
    h = run_pi(
        [
            ls(),
            structured_answer(line=2, contains="third line"),
            structured_answer(),
        ],
        [row("A")],
    )
    (h.root / "a.txt").write_text("first line\nsecond line\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 3
    refusal = tool_texts(h.requests[2])[-1]
    assert "citation 1" in refusal and "a.txt:2" in refusal
    assert "1: first line" in refusal and "2: second line" in refusal
    assert len(h.rig("update", "A")) == 1
    assert (
        h.rows()["A"]["resolution"]
        == f"{h.root / 'a.txt'}:1\nfirst line\n\nThe first line is present."
    )


def test_citation_match_p13_a_wrong_line_moves_to_its_one_place_and_closes(run_pi):
    h = run_pi([ls(), structured_answer(line=2, contains="first line")], [row("A")])
    (h.root / "a.txt").write_text("first line\nsecond line\n")
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 2
    assert len(h.rig("update", "A")) == 1
    assert (
        h.rows()["A"]["resolution"]
        == f"{h.root / 'a.txt'}:1 (cited as line 2)\nfirst line\n\n"
        "The first line is present."
    )


STRING_CITATIONS = {
    "tool": "answer_row",
    "args": {"citations": "a.txt:1 first line", "answer": "It is there."},
}
UNPARSEABLE = {"tool": "answer_row", "raw": '{"answer": "' + "x" * 3000}
PI_REFUSED = 'Validation failed for tool "answer_row":'


def first_line_closed(h):
    return f"{h.root / 'a.txt'}:1\nfirst line\n\nThe first line is present."


def test_answer_call_x2_string_citations_fail_pi_check_and_four_fail_the_row(run_pi):
    h = run_pi([STRING_CITATIONS] * 4, [row("A")])
    (h.root / "a.txt").write_text("first line\n")
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) <= 4
    for request in h.requests[1:]:
        assert tool_texts(request)[-1].startswith(PI_REFUSED)
    assert len(h.rig("update", "A")) == 1
    resolution = h.rows()["A"]["resolution"]
    assert resolution.startswith(f"NOT ANSWERED: answer refused: {PI_REFUSED}")
    assert "Received arguments" not in resolution


def test_answer_call_x3_pi_and_gatherer_refusals_share_one_count(run_pi):
    off_line = structured_answer(contains="nowhere in this file")
    h = run_pi([STRING_CITATIONS, STRING_CITATIONS, off_line, off_line], [row("A")])
    (h.root / "a.txt").write_text("first line\n")
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 4
    assert tool_texts(h.requests[1])[-1].startswith(PI_REFUSED)
    assert tool_texts(h.requests[3])[-1].startswith("answer refused: ")
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"].startswith("NOT ANSWERED: answer refused: ")


def test_answer_call_x4_a_pi_refusal_then_a_good_call_closes_the_row(run_pi):
    h = run_pi([STRING_CITATIONS, ls(), structured_answer()], [row("A")])
    (h.root / "a.txt").write_text("first line\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 3
    assert PI_REFUSED in tool_texts(h.requests[1])[-1]
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == first_line_closed(h)


@pytest.mark.parametrize(
    "citations",
    [
        [{"path": "a.txt", "line": 1.5, "contains": "first line"}],
        [{"path": "a.txt", "line": "1", "contains": "first line"}],
        {"path": "a.txt", "line": 1, "contains": "first line"},
    ],
    ids=["fractional-line", "string-line", "lone-object"],
)
def test_answer_call_x5_pi_coercion_closes_the_row_on_line_1(run_pi, citations):
    call = {
        "tool": "answer_row",
        "args": {"citations": citations, "answer": "The first line is present."},
    }
    h = run_pi([ls(), call], [row("A")])
    (h.root / "a.txt").write_text("first line\n")
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 2
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == first_line_closed(h)


def test_answer_call_x7_unparseable_arguments_count_and_four_fail_the_row(run_pi):
    h = run_pi([UNPARSEABLE] * 4, [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) <= 4
    assert len(h.rig("update", "A")) == 1
    resolution = h.rows()["A"]["resolution"]
    assert resolution.startswith(
        'NOT ANSWERED: answer refused: Invalid arguments for tool "answer_row":'
    )
    assert len(resolution.encode()) < 2000


def test_answer_call_x8_five_failures_in_one_reply_fail_the_row_once(run_pi):
    h = run_pi([{"tools": [STRING_CITATIONS] * 5}], [row("A")])
    (h.root / "a.txt").write_text("first line\n")
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 1
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"].startswith("NOT ANSWERED: answer refused: ")


def test_answer_call_x9_an_aborted_answer_call_is_not_counted(run_pi):
    h = run_pi(
        [STRING_CITATIONS] * 3 + [{"tools": [read("a.txt"), STRING_CITATIONS]}],
        [row("A")],
        default_step=structured_answer(),
        slow_secret_check=True,
    )
    (h.root / "a.txt").write_text("first line\n")
    h.send(wake("A"))
    h.until(lambda: (h.root / "secret-check-started").exists())
    assert h.response(h.abort())["success"] is True
    h.wait_settled()
    time.sleep(1)
    ends = [
        e
        for e in h.events
        if e.get("type") == "tool_execution_end" and e.get("toolName") == "answer_row"
    ]
    assert len(ends) == 4
    # Three counted refusals came first, so a counted abort would have been the fourth.
    assert all(text_of(e["result"]).startswith(PI_REFUSED) for e in ends[:3])
    assert text_of(ends[3]["result"]) == "Operation aborted"
    assert ends[3]["isError"] is True and "durationMs" not in ends[3]
    refusals = [
        c
        for c in h.rig("update", "A")
        if any(x.startswith("--resolution=NOT ANSWERED: answer refused") for x in c)
    ]
    assert refusals == []


def test_tuning_x5_plain_not_found_closes_without_reminder(run_pi):
    h = run_pi([ls(), {"content": "NOT FOUND: looked in tools/"}], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 2
    assert REMINDER not in body(h.requests[0])
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: looked in tools/"


def test_tuning_x5_reminder_has_the_new_wording(run_pi):
    h = run_pi([{"content": "I found it"}, {"content": "Still no call"}], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    reminders = [
        text_of(m) for m in h.requests[1]["messages"] if REMINDER in text_of(m)
    ]
    assert reminders == [REMINDER]
    assert all('{"citations"' not in text_of(m) for m in h.requests[1]["messages"])
    assert "start with NOT FOUND" not in body(h.requests[1])
    assert h.rows()["A"]["resolution"] == "NOT ANSWERED: answer_row not called"


def test_answer_call_x1_prompt_description_and_schema_carry_no_json_call(run_pi):
    h = run_pi([ls(), answer()], [row("A", "Where is the window set?")])
    h.send(wake("A"))
    h.wait_settled()
    request = h.requests[0]
    assert user_texts(request)[-1] == task_prompt("A", "Where is the window set?")
    tool = next(t for t in request["tools"] if t["function"]["name"] == "answer_row")
    assert tool["function"]["description"] == DESCRIPTION
    parameters = tool["function"]["parameters"]
    assert sorted(parameters["required"]) == ["answer", "citations"]
    citations = parameters["properties"]["citations"]
    assert citations["type"] == "array"
    assert sorted(citations["items"]["required"]) == ["contains", "line", "path"]
    assert citations["items"]["properties"]["line"]["type"] == "integer"
    assert citations["items"]["properties"]["last_line"]["type"] == "integer"
    texts = [
        text_of(m)
        for m in request["messages"]
        if m.get("role") in ("system", "developer", "user")
    ]
    texts += [t["function"]["description"] for t in request["tools"]]
    assert any(m.get("role") in ("system", "developer") for m in request["messages"])
    assert all('{"citations"' not in text for text in texts)
    assert "start with NOT FOUND" not in body(request)


def test_global_x1_secret_named_file_created_after_start_is_blocked(run_pi):
    h = run_pi(
        [
            read("~/Documents/alpha/.env"),
            {
                "tool": "grep",
                "args": {"pattern": "private", "path": "~/Documents/alpha/.env"},
            },
            read("~/Documents/alpha/a.py"),
            answer(),
        ],
        [row("A")],
    )
    alpha = h.root / "Documents/alpha"
    alpha.mkdir(parents=True)
    (alpha / "a.py").write_text("def run(x):\n")
    (alpha / ".env").write_text("private\n")
    h.send(wake("A"))
    h.wait_settled()
    assert (
        "that file may hold a secret and is not read" in tool_texts(h.requests[1])[-1]
    )
    assert (
        "that file may hold a secret and is not read" in tool_texts(h.requests[2])[-1]
    )
    assert "def run(x):" in tool_texts(h.requests[3])[-1]


# Slice 05: the fake rig writes rows.json only when a call changes a row, and then in
# one step, so a test that polls the file never reads it empty or half written.


def fake_rig_root(tmp_path, rows):
    tmp_path.joinpath("rig").write_text(RIG)
    root = tmp_path / "root"
    root.mkdir()
    root.joinpath("rows.json").write_text(json.dumps(rows))
    root.joinpath("calls.jsonl").write_text("")
    return root


def fake_rig(root, *args, delay=0):
    """One call of the fake rig, as keyword arguments for subprocess.run or Popen."""
    return dict(
        args=[sys.executable, str(root.parent / "rig"), "queue", *args],
        env={**os.environ, "FAKE_RIG_ROOT": str(root), "FAKE_RIG_DELAY": str(delay)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def calls_and_rows(root):
    lines = root.joinpath("calls.jsonl").read_text().splitlines()
    calls = [json.loads(line) for line in lines]
    return calls, json.loads(root.joinpath("rows.json").read_text())


def test_fake_rig_r1_list_and_show_leave_rows_json_untouched(tmp_path):
    rows = [row("A"), row("B", state="in-progress"), row("C", state="done")]
    root = fake_rig_root(tmp_path, rows)
    path = root / "rows.json"
    os.utime(path, ns=(10**9, 10**9))
    before = path.stat()
    listed = subprocess.run(**fake_rig(root, "list"), timeout=10)
    shown = subprocess.run(**fake_rig(root, "show", "A"), timeout=10)
    assert (listed.returncode, json.loads(listed.stdout)) == (0, rows[:2])
    assert (shown.returncode, json.loads(shown.stdout)) == (0, rows[0])
    after = path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert calls_and_rows(root) == ([["queue", "list"], ["queue", "show", "A"]], rows)


def test_fake_rig_r1_list_and_show_work_on_a_read_only_rows_file(tmp_path):
    rows = [row("A"), row("B", state="done")]
    root = fake_rig_root(tmp_path, rows)
    root.joinpath("rows.json").chmod(0o444)
    listed = subprocess.run(**fake_rig(root, "list"), timeout=10)
    shown = subprocess.run(**fake_rig(root, "show", "B"), timeout=10)
    assert (listed.returncode, listed.stderr) == (0, "")
    assert (shown.returncode, shown.stderr) == (0, "")
    assert (json.loads(listed.stdout), json.loads(shown.stdout)) == ([rows[0]], rows[1])


def test_fake_rig_r1b_a_claim_during_a_slow_list_is_kept(tmp_path):
    rows = [row("A"), row("B")]
    root = fake_rig_root(tmp_path, rows)
    listing = subprocess.Popen(**fake_rig(root, "list", delay=1))
    deadline = time.monotonic() + 10
    while "list" not in root.joinpath("calls.jsonl").read_text():
        assert time.monotonic() < deadline, "the list call never started"
        time.sleep(0.01)
    time.sleep(0.3)
    claimed = subprocess.run(**fake_rig(root, "claim", "B"), timeout=10)
    listed, _ = listing.communicate(timeout=10)
    assert (claimed.returncode, listing.returncode) == (0, 0)
    assert json.loads(listed) == rows
    assert calls_and_rows(root)[1] == [rows[0], {**rows[1], "state": "in-progress"}]


@pytest.mark.parametrize(
    ("args", "changed"),
    [
        (["claim", "A"], {"state": "in-progress"}),
        (["update", "A", "--resolution=x"], {"state": "done", "resolution": "x"}),
    ],
    ids=["claim", "update"],
)
def test_fake_rig_r2_a_change_replaces_rows_json_in_one_step(tmp_path, args, changed):
    rows = [row("A"), row("B")]
    root = fake_rig_root(tmp_path, rows)
    old = root.joinpath("rows.json").read_bytes()
    with root.joinpath("rows.json").open("rb") as reader:
        result = subprocess.run(**fake_rig(root, *args), timeout=10)
        assert reader.read() == old
    assert (result.returncode, result.stderr) == (0, "")
    assert json.loads(result.stdout) == {**rows[0], **changed}
    assert calls_and_rows(root) == (
        [["queue", *args]],
        [{**rows[0], **changed}, rows[1]],
    )
    assert sorted(p.name for p in root.iterdir()) == ["calls.jsonl", "rows.json"]


@pytest.mark.parametrize(
    "args", [["claim", "Z"], ["merge", "A"]], ids=["unknown-id", "unknown-verb"]
)
def test_fake_rig_r2_a_failed_call_leaves_rows_json_alone(tmp_path, args):
    root = fake_rig_root(tmp_path, [row("A")])
    old = root.joinpath("rows.json").read_bytes()
    result = subprocess.run(**fake_rig(root, *args), timeout=10)
    assert result.returncode != 0
    assert root.joinpath("rows.json").read_bytes() == old
    assert sorted(p.name for p in root.iterdir()) == ["calls.jsonl", "rows.json"]


def test_checker_x1_a_wake_runs_the_checker_and_never_prompts_pis_model(tmp_path):
    source = tmp_path / "source.txt"
    source.write_text("the build passed\n")
    pi = CheckerHarness(tmp_path, f"CHECK log {source}\n1. the build passed")
    try:
        pi.send(wake("A"))
        pi.until(lambda: len(pi.requests) == 1)
        # The model holds its reply, so the first run is still going.
        assert pi.response(pi.send(wake("A")))["success"] is True
        time.sleep(1)
        assert len(pi.rig("list")) == 1
        pi.model.pause.set()
        pi.until(lambda: len(pi.rig("list")) == 3, seconds=20)
        time.sleep(1)
        # The first run lists, checks the row and lists again. The one more run lists
        # once and finds nothing.
        assert [call[1] for call in pi.calls()] == [
            "list",
            "claim",
            "show",
            "update",
            "list",
            "list",
        ]
        assert pi.rows()["A"]["state"] == "done"
        assert pi.rows()["A"]["resolution"] == (
            f"CHECKED 1 claims against {source}: 0 flagged, 0 unreadable.\n"
            f"NO FLAG 1: the build passed\n{test_checker.CAUTION}"
        )
        assert pi.requests == [
            {
                "model": "gen",
                "temperature": 0,
                "max_tokens": 8,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [
                    {"role": "system", "content": test_checker.SYSTEM["log"]},
                    {
                        "role": "user",
                        "content": "Log:\n\nthe build passed\n\n\nClaim: the build passed",
                    },
                ],
            }
        ]
    finally:
        pi.close()
