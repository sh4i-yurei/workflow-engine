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
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(
    os.environ.get("GATHERER_PI") != "1", reason="Pi integration gate"
)
ROOT = Path(__file__).resolve().parents[1]
PI = ROOT / "node_modules/.bin/pi"
AGENT = ROOT / "agents/gatherer/pi"
NO_ROOM = (
    "[no room left for more reading: call answer_row now with what you have, "
    "or start with NOT FOUND:]"
)
REMINDER = (
    "You have not called answer_row. Call it now with what you found, "
    "or start with NOT FOUND:"
)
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
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["FAKE_RIG_ROOT"])
args = sys.argv[1:]
with (root / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(args) + "\\n")
rows = json.loads((root / "rows.json").read_text())
if args[1] == "list":
    time.sleep(float(os.environ.get("FAKE_RIG_DELAY", "0")))
    out = [r for r in rows if r["state"] in ("pending", "in-progress")]
elif args[1] == "claim":
    r = next(x for x in rows if x["qitemId"] == args[2])
    r["state"] = "in-progress"
    out = r
elif args[1] == "show":
    out = next(x for x in rows if x["qitemId"] == args[2])
elif args[1] == "update":
    r = next(x for x in rows if x["qitemId"] == args[2])
    r["state"] = "done"
    r["resolution"] = next(x[13:] for x in args if x.startswith("--resolution="))
    out = r
else:
    sys.exit(2)
(root / "rows.json").write_text(json.dumps(rows))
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
                        "arguments": json.dumps(tool.get("args", {})),
                    },
                }
                for index, tool in enumerate(tools)
            ]
        }
        finish = "tool_calls"
    else:
        chunk["choices"][0]["delta"] = {"content": step.get("content", "")}
        finish = "stop"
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
    return [chunk, end, usage]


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
            FAKE_RIG_ROOT=str(root),
            FAKE_RIG_DELAY=str(list_delay),
            FAKE_CLOCK_FILE=str(root / "clock-offset"),
            NODE_OPTIONS=f"{env.get('NODE_OPTIONS', '')} --require {root / 'clock.cjs'}".strip(),
            OPENRIG_SESSION_NAME="test-gatherer@rig-x",
            PI_CODING_AGENT_DIR=str(agent),
            PI_OFFLINE="1",
            PI_SKIP_VERSION_CHECK="1",
        )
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
            cwd=root,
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
        "Answer it with answer_row. Give each fact as a block: a line with path:line or path:first-last,\n"
        "then the exact lines from the file (at most 12), then a blank line. After the blocks, two or three\n"
        "sentences that answer the question. If the files do not hold the answer, start with NOT FOUND:\n"
        "and say where you looked."
    )


def wake(row_id):
    return f"Queue handoff: {row_id} - check your queue."


def answer(text="NOT FOUND: searched the named folder"):
    return {"tool": "answer_row", "args": {"answer": text}}


def read(path, tokens=4400):
    return {"tool": "read", "args": {"path": path}, "tokens": tokens}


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
    h = run_pi([answer()], [row("A", "Where is the route?")])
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
    assert tool_texts(h.requests[1])[-1].rstrip("\n") == first.rstrip("\n")
    cut = tool_texts(h.requests[2])[-1]
    note = NOTE.search(cut)
    assert note, cut[-200:]
    kept = cut[: note.start()]
    assert len(kept.encode()) <= 5520
    assert kept and second.startswith(kept) and kept.endswith("\n")
    assert int(note.group(2)) == kept.count("\n") + 1
    assert tool_texts(h.requests[3])[-1].rstrip("\n") == NO_ROOM


def test_x5_valid_answer_closes_the_row_with_no_further_request(run_pi):
    h = run_pi([answer()], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    time.sleep(1)
    assert len(h.requests) == 1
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


def test_x6_refused_answer_names_the_reference_and_the_run_continues(run_pi):
    good = "a.txt:1\nalpha\n\nThe file starts with alpha."
    h = run_pi([answer("a.txt:5\nalpha\n\nWrong line."), answer(good)], [row("A")])
    (h.root / "a.txt").write_text("alpha\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    refusal = tool_texts(h.requests[1])[-1]
    assert "a.txt:5" in refusal
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == good


def test_x6_four_refused_answers_fail_the_row(run_pi):
    h = run_pi([answer("a.txt:5\nalpha\n\nWrong line.")] * 4, [row("A")])
    (h.root / "a.txt").write_text("alpha\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 4
    assert len(h.rig("update", "A")) == 1
    resolution = h.rows()["A"]["resolution"]
    assert resolution.startswith("NOT ANSWERED: answer refused")
    assert "a.txt:5" in resolution


def test_x7_two_plain_endings_get_one_reminder_then_fail(run_pi):
    h = run_pi([{"content": "I found it"}, {"content": "Still no call"}], [row("A")])
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    assert REMINDER not in body(h.requests[0])
    assert body(h.requests[1]).count(REMINDER) == 1
    updates = h.rig("update", "A")
    assert len(updates) == 1
    assert h.rows()["A"]["resolution"] == "NOT ANSWERED: answer_row not called"


def test_x7_plain_ending_then_answer_closes_with_the_answer(run_pi):
    h = run_pi(
        [{"content": "I found it"}, answer("NOT FOUND: looked in src/")], [row("A")]
    )
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 2
    assert len(h.rig("update", "A")) == 1
    assert h.rows()["A"]["resolution"] == "NOT FOUND: looked in src/"


def test_x8_thinking_off_read_tools_only_and_no_summarising(run_pi):
    h = run_pi([read("a.txt")] * 5 + [answer()], [row("A")])
    (h.root / "a.txt").write_text("alpha\n")
    h.send(wake("A"))
    h.wait_settled()
    assert len(h.requests) == 6
    for request in h.requests:
        assert request["chat_template_kwargs"]["enable_thinking"] is False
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
        [answer(), answer(), answer()],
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
    assert sum(1 for text in results if NOTE.search(text)) == 1
    assert {kept[0].rstrip("\n"), kept[1].rstrip("\n")} & {
        first.rstrip("\n"),
        second.rstrip("\n"),
    }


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
