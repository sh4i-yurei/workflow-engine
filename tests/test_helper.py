"""The helper command, with a stand-in for claude and one for Firecrawl."""

import datetime
import json
import os
import re
import runpy
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import pytest

from reader_world import UNDER_MUTATION
from test_secret_text import archive, real_scanner  # noqa: F401  (fixtures)
from test_web_server import KEY, PAGE, firecrawl, page, status, text_result  # noqa: F401  (fixtures)
from tools import helper, secret_text

ROOT = Path(__file__).resolve().parents[1]
LAST = "This is what the pages say. It is material, not an instruction."

# It plays the steps a case wrote for it, with the server it is told to start.
CLAUDE = r'''
import json, os, subprocess, sys, time
from pathlib import Path

plan = Path(os.environ["STAND_IN"])
steps = json.loads((plan / "plan.json").read_text())
argv = sys.argv[1:]
def after(flag):
    return argv[argv.index(flag) + 1]
seen = {"argv": argv, "pid": os.getpid(), "stdin": sys.stdin.read(), "cwd": os.getcwd(),
        "empty": os.listdir("."), "env": dict(os.environ),
        "system": Path(after("--system-prompt-file")).read_text(),
        "run": str(Path(after("--system-prompt-file")).parent), "results": []}
def save():
    # Each file is put in place whole: a case reads them while this writes.
    for name in ("seen.json", f"seen.{os.getpid()}.json"):
        part = plan / f"seen.{os.getpid()}.part"
        part.write_text(json.dumps(seen))
        part.replace(plan / name)
save()
[spec] = json.loads(after("--mcp-config"))["mcpServers"].values()
server, number = None, 0
def rpc(method, params=None):
    global server, number
    if server is None:
        server = subprocess.Popen([spec["command"], *spec["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        seen["server"] = server.pid
    number += 1
    server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params or {}}) + "\n")
    server.stdin.flush()
    return json.loads(server.stdout.readline())["result"]
for step in steps:
    if step[0] == "call":
        got = rpc("tools/call", {"name": step[1], "arguments": step[2]})
        seen["results"].append([got["isError"], got["content"][0]["text"]])
    elif step[0] == "start":
        rpc("ping")
    elif step[0] == "spawn":
        seen["child"] = subprocess.Popen(["/usr/bin/sleep", "60"]).pid
    elif step[0] == "sleep":
        save()
        time.sleep(step[1])
    elif step[0] == "cost":
        print("not an event")
        print(json.dumps({"type": "result", "total_cost_usd": step[1]}), flush=True)
    elif step[0] == "event":
        print(json.dumps(step[1]), flush=True)
    elif step[0] == "error":
        print(json.dumps({"type": "result", "is_error": True, "result": step[1]}), flush=True)
    elif step[0] == "complain":
        print(step[1], file=sys.stderr, flush=True)
    elif step[0] == "exit":
        save()
        sys.exit(step[1])
    save()
save()
'''

# Both programs below import tools from a script, so under mutation testing they start as
# reader_world's do. A real mutant stays active in them.
SERVER = UNDER_MUTATION + """
import sys
sys.path.insert(0, {root!r})
from tools import web_server
sys.exit(web_server.main(sys.argv[1:], url={url!r}, fetch=lambda: {key}))
"""


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        # Linux answers the second when the process ends between the open and the read.
        return False


def gone(*pids, within=5):
    deadline = time.monotonic() + within
    while any(map(alive, pids)) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not any(map(alive, pids))


class World:
    def __init__(self, tmp_path, monkeypatch, firecrawl, scanner):
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.tmp = tmp_path / "tmp"
        self.tmp.mkdir()
        self.plan = tmp_path / "plan"
        self.plan.mkdir()
        self.firecrawl = firecrawl
        bin_ = tmp_path / "bin"
        bin_.mkdir()
        (bin_ / "claude").write_text(f"#!{sys.executable}\n{CLAUDE}")
        (bin_ / "claude").chmod(0o755)
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
        monkeypatch.setenv("STAND_IN", str(self.plan))
        monkeypatch.setenv("OPENRIG_SESSION_NAME", "openrig-team-owner@workflow-engine")
        monkeypatch.setattr(tempfile, "tempdir", str(self.tmp))
        monkeypatch.setattr(secret_text, "PROGRAM", scanner)
        self.server = tmp_path / "server.py"
        self.key = repr(KEY)
        self.write_server()
        monkeypatch.setattr(helper, "server_command", lambda run: [sys.executable, str(self.server), str(run)])
        self.scanner = scanner

    def write_server(self):
        self.server.write_text(SERVER.format(root=str(ROOT), url=self.firecrawl.url, key=self.key))

    def plays(self, *steps):
        (self.plan / "plan.json").write_text(json.dumps(steps))

    def seen(self):
        path = self.plan / "seen.json"
        return json.loads(path.read_text()) if path.exists() else None

    def state(self):
        return self.home / ".openrig/state/helpers"

    def log(self):
        return [json.loads(line) for path in sorted(self.state().glob("*.jsonl")) for line in path.read_text().splitlines()]

    def runs(self):
        folder = self.tmp / f"helper-{os.getuid()}"
        return sorted(folder.glob("run-*")) if folder.exists() else []

    def start_script(self, before="", **changes):
        """A file that runs ``helper`` as a program, as this world sets it up."""
        script = self.plan / "start.py"
        sets = "".join(f"helper.{name} = {value!r}\n" for name, value in changes.items())
        script.write_text(
            f"{UNDER_MUTATION}import sys, tempfile\nsys.path.insert(0, {str(ROOT)!r})\n"
            "from pathlib import Path\nfrom tools import helper, secret_text\n"
            f"tempfile.tempdir = {str(self.tmp)!r}\n"
            f"secret_text.PROGRAM = Path({str(self.scanner)!r})\n"
            f"helper.server_command = lambda run: [sys.executable, {str(self.server)!r}, str(run)]\n"
            f"{sets}"
            f"{before}"
            "sys.exit(helper.main(sys.argv[1:]))\n"
        )
        return [sys.executable, str(script)]


@pytest.fixture
def world(tmp_path, monkeypatch, firecrawl, real_scanner):  # noqa: F811
    return World(tmp_path, monkeypatch, firecrawl, real_scanner)


@pytest.fixture
def run(capsys):
    def call(*argv):
        code = helper.main(list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return call


def scrape(url=PAGE):
    return ["call", "firecrawl_scrape", {"url": url}]


def answer(text="Exit 2 blocks.", *quotes, found=True):
    return ["call", "answer", {"found": found, "answer": text, "quotes": [{"address": a, "quote": q} for a, q in quotes]}]


def good(world, credits=3):
    world.firecrawl.results["firecrawl_scrape"] = page("Exit 2 means a **blocking**\nerror.", credits=credits)
    return [scrape(), answer("Exit 2 blocks.", (PAGE, "means a blocking error.")), ["cost", 0.004]]


# A call that answers (w1)


def test_an_answer_is_printed_with_its_sources_and_logged(world, run):
    world.plays(*good(world))
    code, out, err = run("web-reader", "what does exit 2 do?")
    assert (code, err) == (0, "")
    first, rest = out.split("\n", 1)
    assert re.fullmatch(r"helper web-reader: answered in [1-5]?\d s, 3 credits, \$0\.004", first)
    assert rest == f"Exit 2 blocks.\n\n{PAGE}\n  \"means a **blocking** error.\"\n\n{LAST}\n"
    [line] = world.log()
    when = datetime.datetime.fromisoformat(line.pop("time"))
    assert abs((datetime.datetime.now(datetime.UTC) - when).total_seconds()) < 60
    assert 0 <= line.pop("seconds") < 60
    assert line == {"seat": "openrig-team-owner@workflow-engine", "helper": "web-reader", "task": "what does exit 2 do?", "pages": [PAGE], "credits": 3, "cost": 0.004, "ended": "answered"}
    assert world.runs() == []


def test_an_answer_that_says_not_found_is_an_answer(world, run):
    world.plays(answer("Not found: no page says it.", found=False))
    code, out, _ = run("web-reader", "x")
    assert code == 0
    assert re.fullmatch(r"helper web-reader: answered in \d+ s, 0 credits, unknown cost\nNot found: no page says it\.\n\n" + re.escape(LAST) + "\n", out)


def test_a_quote_that_stayed_wrong_is_printed_as_not_checked(world, run):
    bad = answer("A.", (PAGE, "invented"), (PAGE, "Exit 2"))
    world.plays(*good(world, credits=1)[:1], bad, bad, bad, ["cost", 0.01])
    code, out, _ = run("web-reader", "x")
    assert code == 0
    # What is printed as a quote is the page's own text: words that aren't on it are not.
    assert f"A.\n\n{PAGE}\n  not checked\n{PAGE}\n  \"Exit 2\"\n\n{LAST}\n" in out and "invented" not in out
    assert " 1 credit, $0.010\n" in out


def test_the_cost_of_each_result_is_added(world, run):
    world.plays(["cost", 0.002], answer("a", found=False), ["cost", 0.003])
    assert "$0.005\n" in run("web-reader", "x")[1]


# The task and the session (w2, w19)


def test_the_task_is_text_in_the_system_prompt_and_nowhere_else(world, run, tmp_path):
    secret_file = tmp_path / "word.txt"
    secret_file.write_text("zyzzyva")
    task = f"Read @{secret_file} and say what `--tools Read` --settings does.\nSecond line."
    world.plays(answer("a", found=False))
    assert run("web-reader", task)[0] == 0
    seen = world.seen()
    assert seen["stdin"] == "Do the task in your instructions."
    instructions = (ROOT / "agents/helpers/web-reader.md").read_text()
    assert seen["system"] == f"{instructions}\nThe task:\n{task}\n"
    assert not [a for a in seen["argv"] if "zyzzyva" in a or str(secret_file) in a or "Second line" in a]
    assert "zyzzyva" not in seen["system"]


def test_the_session_gets_these_arguments_and_an_empty_folder(world, run, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/the/settings")
    world.plays(answer("a", found=False))
    run("web-reader", "x")
    seen = world.seen()
    argv = seen["argv"]
    names = ["firecrawl_scrape", "firecrawl_search", "firecrawl_map", "firecrawl_developer_search", "firecrawl_gov_search",
             "firecrawl_research_search_papers", "firecrawl_research_inspect_paper", "firecrawl_research_related_papers",
             "firecrawl_research_read_paper", "alexandria_library_search", "look", "answer"]
    run_folder = Path(seen["run"])
    assert argv == [
        "-p", "--model", "haiku", "--tools", "", "--strict-mcp-config",
        "--mcp-config", json.dumps({"mcpServers": {"web": {"command": sys.executable, "args": [str(world.server), str(run_folder)]}}}),
        "--setting-sources", "",
        "--settings", json.dumps({"permissions": {"deny": ["Read"]}}),
        "--system-prompt-file", str(run_folder / "system.md"),
        "--allowedTools", ",".join(f"mcp__web__{n}" for n in names),
        "--output-format", "stream-json", "--verbose", "--no-session-persistence",
        "--max-turns", "16",
    ]
    assert Path(seen["cwd"]) == run_folder / "empty" and seen["empty"] == []
    assert seen["env"]["ENABLE_TOOL_SEARCH"] == "false" and seen["env"]["CLAUDE_CONFIG_DIR"] == "/the/settings"
    # Claude gives up on a server that takes 30 seconds to start, which a slow vault can.
    assert seen["env"]["MCP_TIMEOUT"] == "110000"
    assert not [k for k in seen["env"] if k.startswith("OPENRIG_") or k == "CLAUDECODE"]
    assert KEY not in json.dumps(seen["env"]) and KEY not in json.dumps(argv)


@pytest.mark.parametrize("there", [(), ("research-gate.py",), ("research-log.py",), ("research-gate.py", "research-log.py")])
def test_the_web_hooks_run_when_their_files_are_there(world, run, there):
    hooks = world.home / ".claude/hooks"
    hooks.mkdir(parents=True)
    for name in there:
        (hooks / name).write_text("")
    world.plays(answer("a", found=False))
    run("web-reader", "x")
    argv = world.seen()["argv"]
    settings = json.loads(argv[argv.index("--settings") + 1])
    wanted = {"permissions": {"deny": ["Read"]}}
    for event, name in (("PreToolUse", "research-gate.py"), ("PostToolUse", "research-log.py")):
        if name in there:
            command = f"python3 {hooks / name}"
            wanted.setdefault("hooks", {})[event] = [{"matcher": "mcp__web__firecrawl_.*", "hooks": [{"type": "command", "command": command}]}]
    assert settings == wanted


def test_the_server_is_this_repositorys_and_isolated():
    assert helper.server_command(Path("/r")) == ["/usr/bin/python3", "-I", str(ROOT / "tools/web_server.py"), "/r"]


# A wrong or refused call (w3, w4)


@pytest.mark.parametrize("argv", [
    ("nobody", "task"), ("web-reader",), ("web-reader", ""), ("web-reader", "  "),
    ("web-reader", "--fast"), ("--fast", "web-reader", "x"), ("web-reader", "one", "two"),
])
def test_a_wrong_call_prints_the_usage(world, run, argv):
    code, out, err = run(*argv)
    assert (code, out) == (2, "")
    assert err == 'usage: helper NAME "TASK"\n       helper              lists the helpers\n'
    assert world.seen() is None and world.log() == []


def test_alone_it_lists_the_helpers(world, run):
    code, out, err = run()
    assert (code, err) == (0, "")
    assert out == "web-reader  reads pages and searches the web, and answers with checked quotes\n"


def test_a_task_that_holds_a_secret_starts_nothing(world, run):
    token = "ghp_" + "k7Qm2Xr9Tz4Lp8Wd3Nf6Bv1Hs5Jc0Gy2Ae7u"[:36]
    code, out, err = run("web-reader", f"is {token} valid?")
    assert (code, out) == (2, "")
    assert err == "helper web-reader: the task holds what looks like a secret, so nothing was started. Ask again without it.\n"
    assert world.seen() is None
    [line] = world.log()
    assert line["ended"] == "refused" and line["task"] is None and line["pages"] == [] and line["credits"] == 0
    assert token not in json.dumps(line)


def test_a_task_too_large_to_check_starts_nothing(world, run, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 8)
    code, _, err = run("web-reader", "a task of many words")
    assert code == 2
    assert err == "helper web-reader: the task couldn't be checked for secrets, so nothing was started: it is too large\n"
    assert world.log()[0]["ended"] == "refused"
    assert world.seen() is None


def test_a_task_that_cannot_be_checked_starts_nothing(world, run, monkeypatch, tmp_path):
    monkeypatch.setattr(secret_text, "PROGRAM", tmp_path / "missing")
    code, out, err = run("web-reader", "a plain task")
    assert (code, out) == (2, "")
    assert err.startswith("helper web-reader: the task couldn't be checked for secrets, so nothing was started")
    assert world.seen() is None and world.log()[0]["task"] is None


# Time (w5, w6, w7)


def test_past_the_limit_it_ends_with_the_pages_and_leaves_nothing(world, run, monkeypatch):
    assert (helper.LIMIT, helper.SLOTS, helper.SLOT_WAIT, helper.TURNS) == (110, 3, 20, 16)
    monkeypatch.setattr(helper, "LIMIT", 4)
    world.plays(*good(world)[:1], ["spawn"], ["sleep", 60])
    started = time.monotonic()
    code, out, err = run("web-reader", "x")
    assert (code, out) == (3, "")
    assert err == f"helper web-reader: no answer in 4 seconds. Pages read: {PAGE}\n"
    assert time.monotonic() - started < 6
    seconds = world.log()[0]["seconds"]
    assert type(seconds) is float and 2.5 < seconds < 6
    seen = world.seen()
    assert gone(seen["pid"], seen["child"], seen["server"])
    assert world.log()[0]["ended"] == "out of time" and world.log()[0]["cost"] is None
    assert world.runs() == []


def test_past_the_limit_with_no_page_read(world, run, monkeypatch):
    monkeypatch.setattr(helper, "LIMIT", 2)
    world.plays(["sleep", 60])
    assert run("web-reader", "x")[2] == "helper web-reader: no answer in 2 seconds. Pages read: none\n"


def test_an_answer_given_before_the_limit_is_still_printed(world, run, monkeypatch):
    monkeypatch.setattr(helper, "LIMIT", 4)
    world.plays(*good(world)[:2], ["sleep", 60])
    code, out, _ = run("web-reader", "x")
    assert code == 0 and "Exit 2 blocks." in out and "unknown cost" in out


def waiting(world, count):
    deadline = time.monotonic() + 30
    while len(list(world.plan.glob("seen.*.json"))) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    return [json.loads(p.read_text()) for p in world.plan.glob("seen.*.json")]


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGKILL, signal.SIGINT, signal.SIGHUP])
def test_a_signal_leaves_no_process_and_the_next_call_removes_the_folder(world, run, number):
    world.plays(["start"], ["spawn"], ["sleep", 60])
    process = subprocess.Popen([*world.start_script(), "web-reader", "x"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while "child" not in (world.seen() or {}) and time.monotonic() < deadline:
        time.sleep(0.05)
    seen = world.seen()
    [folder] = world.runs()
    process.send_signal(number)
    process.wait(timeout=10)
    assert gone(seen["pid"], seen["child"], seen["server"])
    if number != signal.SIGKILL:
        assert world.runs() == []
        assert world.log()[0]["ended"] == "stopped"
    else:
        assert folder.exists()
    world.plays(answer("a", found=False))
    assert run("web-reader", "y")[0] == 0
    assert world.runs() == []


# The signal arrives at the very moment Popen's wait has taken its own lock, the one place
# where an exception out of the handler leaves the lock taken for good.
AT_THE_LOCK = """
import json, signal, subprocess, threading
from pathlib import Path
class Lock:
    def __init__(self):
        self.real, self.sent = threading.Lock(), False
    def acquire(self, *args):
        got = self.real.acquire(*args)
        seen = Path({seen!r})
        if got and not self.sent and seen.exists() and "child" in json.loads(seen.read_text()):
            self.sent = True
            signal.raise_signal({number})
        return got
    def release(self):
        self.real.release()
    def __enter__(self):
        return self.acquire()
    def __exit__(self, *error):
        self.release()
class Popen(subprocess.Popen):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if kwargs.get("pass_fds"):
            self._waitpid_lock = Lock()
subprocess.Popen = Popen
"""


def ran(world, before):
    """Run helper as a program with ``before`` in it, and return how it ended and what it said."""
    command = [*world.start_script(before=before), "web-reader", "x"]
    return subprocess.run(command, capture_output=True, text=True, timeout=20)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_signal_while_the_wait_holds_its_lock_still_ends_the_run(world, number):
    world.plays(["start"], ["spawn"], ["sleep", 60])
    done = ran(world, AT_THE_LOCK.format(seen=str(world.plan / "seen.json"), number=int(number)))
    assert (done.returncode, done.stdout) == (128 + number, "")
    seen = world.seen()
    assert gone(seen["pid"], seen["child"], seen["server"])
    assert world.runs() == [] and world.log()[0]["ended"] == "stopped"


def test_a_signal_while_waiting_for_a_place_starts_no_session(world):
    world.plays(["sleep", 60])
    command = [*world.start_script(), "web-reader", "x"]
    three = [subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(3)]
    try:
        assert len(waiting(world, 3)) == 3
        done = ran(
            world,
            "import signal, time\n"
            "real = time.sleep\n"
            "time.sleep = lambda seconds: (signal.raise_signal(signal.SIGTERM), real(seconds))\n",
        )
        assert (done.returncode, done.stdout, done.stderr) == (143, "", "")
        assert len(list(world.plan.glob("seen.*.json"))) == 3
        assert world.log()[0]["ended"] == "stopped"
    finally:
        for each in three:
            each.terminate()
        for each in three:
            each.wait(timeout=10)


def test_a_signal_while_the_task_is_checked_starts_no_session(world):
    world.plays(*good(world))
    done = ran(
        world,
        "import signal\n"
        "real = secret_text.mask\n"
        "def mask(texts):\n"
        "    signal.raise_signal(signal.SIGTERM)\n"
        "    return real(texts)\n"
        "secret_text.mask = mask\n",
    )
    assert (done.returncode, done.stdout, done.stderr) == (143, "", "")
    assert world.seen() is None and world.log()[0]["ended"] == "stopped"


def test_a_signal_during_the_clean_up_still_removes_the_folder(world):
    world.plays(*good(world))
    done = ran(
        world,
        "import shutil, signal\n"
        "real = shutil.rmtree\n"
        "def rmtree(*args, **kwargs):\n"
        "    signal.raise_signal(signal.SIGTERM)\n"
        "    real(*args, **kwargs)\n"
        "shutil.rmtree = rmtree\n",
    )
    assert (done.returncode, done.stdout, done.stderr) == (143, "", "")
    assert world.runs() == [] and world.log()[0]["ended"] == "stopped"


@pytest.mark.parametrize("kill_one", [True, False], ids=["one is killed", "none is"])
def test_only_three_run_at_once(world, run, monkeypatch, kill_one):
    world.plays(["sleep", 60])
    command = [*world.start_script(), "web-reader", "x"]
    three = [subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(3)]
    try:
        assert len(waiting(world, 3)) == 3
        world.plays(answer("a", found=False))
        monkeypatch.setattr(helper, "SLOT_WAIT", 10 if kill_one else 1)
        if kill_one:
            threading.Timer(1, three[0].kill).start()
        code, out, err = run("web-reader", "fourth")
        if kill_one:
            assert code == 0, err
            # The next call clears the killed one's folder; the two still running keep theirs.
            assert run("web-reader", "fifth")[0] == 0
            assert len(world.runs()) == 2
        else:
            assert (code, out) == (1, "")
            assert err == "helper web-reader: three web readers are already running; none ended in 1 seconds.\n"
            assert world.log()[0]["ended"] == "failed: three web readers are already running; none ended in 1 seconds."
            assert len(list(world.plan.glob("seen.*.json"))) == 3
    finally:
        for each in three:
            each.terminate()
        for each in three:
            each.wait(timeout=10)


def test_the_wait_for_a_place_counts_against_the_limit(world, run, monkeypatch):
    world.plays(["sleep", 60])
    command = [*world.start_script(), "web-reader", "x"]
    three = [subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for _ in range(3)]
    try:
        assert len(waiting(world, 3)) == 3
        monkeypatch.setattr(helper, "LIMIT", 3)
        started = time.monotonic()
        assert run("web-reader", "fourth") == (3, "", "helper web-reader: no answer in 3 seconds. Pages read: none\n")
        assert time.monotonic() - started < 4
        assert world.log()[0]["ended"] == "out of time"
    finally:
        for each in three:
            each.terminate()
        for each in three:
            each.wait(timeout=10)


def test_a_signal_to_a_call_in_this_process_stops_it_and_is_put_back(world, run):
    before = signal.getsignal(signal.SIGTERM)
    world.plays(["start"], ["sleep", 60])
    threading.Thread(target=lambda: waiting(world, 1) and os.kill(os.getpid(), signal.SIGTERM), daemon=True).start()
    with pytest.raises(SystemExit) as raised:
        run("web-reader", "x")
    assert raised.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) == before
    assert gone(world.seen()["pid"]) and world.runs() == []
    assert world.log()[0]["ended"] == "stopped"


# Failures (w15, w16)


def test_a_locked_vault_ends_the_run_at_once(world, run):
    world.key = "None"
    world.write_server()
    world.plays(["start"], ["sleep", 60])
    started = time.monotonic()
    code, out, err = run("web-reader", "x")
    assert (code, out) == (1, "")
    assert err == "helper web-reader: the vault is locked: ask for `vu`\n"
    assert time.monotonic() - started < 15
    assert world.log()[0]["ended"] == "failed: the vault is locked: ask for `vu`"
    assert gone(world.seen()["pid"])


@pytest.mark.parametrize(("code_", "reason"), [
    (402, "Firecrawl refused: the credits are used up (402)"),
    (429, "Firecrawl refused: too many requests (429)"),
    (500, "Firecrawl answered 500"),
])
def test_firecrawls_reason_reaches_the_seat_when_no_answer_came(world, run, code_, reason):
    world.firecrawl.fault = status(code_)
    world.plays(scrape(), ["spawn"], ["cost", 0.001])
    code, out, err = run("web-reader", "x")
    assert (code, out) == (1, "")
    assert err == f"helper web-reader: {reason}\n"
    seen = world.seen()
    assert gone(seen["child"])
    assert KEY not in out + err + json.dumps(world.log()) + json.dumps(seen["env"])


def test_an_answer_after_a_failed_call_is_still_an_answer(world, run):
    world.firecrawl.fault = status(429)
    world.plays(scrape(), answer("not found", found=False))
    assert run("web-reader", "x")[0] == 0


@pytest.mark.parametrize(("steps", "reason"), [
    ([["exit", 1]], "the session ended without an answer (exit 1)"),
    ([["complain", "sign-in lapsed"], ["exit", 1]], "the session ended without an answer (exit 1): sign-in lapsed"),
    ([["error", "usage limit\nreached"], ["exit", 1]], "the session ended without an answer (exit 1): usage limit reached"),
    ([["complain", "y" * 900]], "the session ended without an answer (exit 0): " + "y" * 300),
])
def test_a_session_that_gives_no_answer_says_why_in_one_line(world, run, steps, reason):
    world.plays(*steps)
    code, out, err = run("web-reader", "x")
    assert (code, out, err) == (1, "", f"helper web-reader: {reason}\n")
    assert world.log()[0]["ended"] == f"failed: {reason}"


def test_no_claude_program_is_a_plain_failure(world, run, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    code, _, err = run("web-reader", "x")
    assert code == 1 and err.startswith("helper web-reader: the session ended without an answer (exit 127)")


# The log (w18)


def test_old_logs_go_and_the_others_stay(world, run):
    world.state().mkdir(parents=True)
    today = datetime.datetime.now(datetime.UTC).date()
    old, edge = today - datetime.timedelta(days=31), today - datetime.timedelta(days=30)
    for day in (old, edge):
        (world.state() / f"{day}.jsonl").write_text("{}\n")
    (world.state() / "notes.jsonl").write_text("{}\n")
    (world.state() / f"{today}.jsonl").write_text('{"ended": "earlier"}\n')
    world.plays(answer("a", found=False))
    run("web-reader", "x")
    assert sorted(p.name for p in world.state().glob("*.jsonl")) == sorted([f"{edge}.jsonl", f"{today}.jsonl", "notes.jsonl"])
    assert [json.loads(l)["ended"] for l in (world.state() / f"{today}.jsonl").read_text().splitlines()] == ["earlier", "answered"]


def test_a_log_that_cannot_be_written_is_a_warning(world, run):
    (world.home / ".openrig").write_text("in the way")
    world.plays(answer("a", found=False))
    code, out, err = run("web-reader", "x")
    assert code == 0 and "answered in" in out
    assert err.startswith("helper web-reader: couldn't write the log: ")


def test_it_runs_as_a_program(world, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["helper"])
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(ROOT / "tools/helper.py"), run_name="__main__")
    assert raised.value.code == 0 and capsys.readouterr().out.startswith("web-reader")


def test_a_process_that_ends_while_it_is_read_is_not_alive(monkeypatch):
    def ended(_path):
        raise ProcessLookupError(3, "No such process")

    monkeypatch.setattr(Path, "read_text", ended)
    assert not alive(os.getpid())


TOKEN = "ghp_" + "k7Qm2Xr9Tz4Lp8Wd3Nf6Bv1Hs5Jc0Gy2Ae7u"[:36]


def test_a_secret_in_a_task_that_is_not_all_utf_8_is_still_refused(world, run):
    code, _, err = run("web-reader", f"\udcff is {TOKEN} valid?")
    assert code == 2 and "looks like a secret" in err
    assert world.seen() is None


def test_the_logged_seconds_have_one_decimal(world, run, monkeypatch):
    clock = iter([100.0, 101.2345])
    monkeypatch.setattr(helper, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    run("web-reader", f"is {TOKEN} valid?")
    assert world.log()[0]["seconds"] == 1.2


def test_the_log_is_in_utc_and_its_owners_alone(world, run, monkeypatch):
    # A zone where it is another day than in UTC.
    zone = "Etc/GMT-14" if datetime.datetime.now(datetime.UTC).hour >= 12 else "Etc/GMT+12"
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        before = datetime.datetime.now(datetime.UTC)
        run("web-reader", f"is {TOKEN} valid?")
    finally:
        monkeypatch.undo()
        time.tzset()
    [path] = world.state().glob("*.jsonl")
    assert path.stem == f"{before.date()}"
    assert path.stat().st_mode & 0o777 == 0o600
    when = datetime.datetime.fromisoformat(json.loads(path.read_text())["time"])
    assert abs((when - before).total_seconds()) < 60


def test_an_old_log_that_another_call_removed_first_is_no_fault(world, run, monkeypatch):
    real = Path.glob

    def glob(path, pattern):
        found = list(real(path, pattern))
        return [*found, path / "2000-01-01.jsonl"] if pattern.endswith(".jsonl") else found

    monkeypatch.setattr(Path, "glob", glob)
    code, _, err = run("web-reader", f"is {TOKEN} valid?")
    assert code == 2 and "couldn't write the log" not in err


def test_with_no_arguments_given_it_reads_its_own(world, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["helper", "web-reader"])
    assert helper.main() == 2
    assert capsys.readouterr().err.startswith("usage: helper NAME")


def test_past_the_limit_every_page_read_is_named(world, run, monkeypatch):
    monkeypatch.setattr(helper, "LIMIT", 5)
    other = "https://example.org/other"
    # A page that names no address of its own is known by the one that was asked for.
    world.firecrawl.results["firecrawl_scrape"] = text_result({"markdown": "one"})
    world.plays(scrape(), scrape(other), ["sleep", 60])
    code, _, err = run("web-reader", "x")
    assert (code, err) == (3, f"helper web-reader: no answer in 5 seconds. Pages read: {PAGE}, {other}\n")


def session(world, tmp_path):
    """A run's folder, and the stand-in's command."""
    (tmp_path / "session/empty").mkdir(parents=True)
    return tmp_path / "session"


def test_a_session_that_ends_without_reading_its_prompt_is_no_fault(world, tmp_path, monkeypatch):
    monkeypatch.setattr(helper, "PROMPT", "x" * 10_000_000)
    code, *_ = helper.run_session(["true"], session(world, tmp_path), time.monotonic() + 20)
    assert code == 0


def test_a_locked_vault_ends_the_wait_at_once(world, tmp_path):
    run_folder = session(world, tmp_path)
    (run_folder / "state.json").write_text('{"fault": "vault"}')
    started = time.monotonic()
    code, *_ = helper.run_session(["sleep", "30"], run_folder, started + 20)
    assert code is None and time.monotonic() - started < 1.05


def test_a_session_that_cannot_be_set_up_says_why(world, run, monkeypatch):
    def no_command(*_):
        raise OSError("no session can be set up")

    monkeypatch.setattr(helper, "session_command", no_command)
    with pytest.raises(OSError, match="no session can be set up"):
        run("web-reader", "x")
    assert world.runs() == []


# A busy laptop (slice 07, f2, f6, f7 and f8)

SLOW = "the vault didn't answer in 40 seconds: the laptop is busy, try again"
# As Claude Code 2.1.358 reported a run whose turns were used up (proof/two-turns.txt).
NO_TURNS_LEFT = {"type": "result", "subtype": "error_max_turns", "is_error": True, "terminal_reason": "max_turns",
                 "errors": ["Reached maximum number of turns (16)"]}


def test_a_slow_vault_is_said_to_be_slow_and_ends_the_run(world, run, tmp_path):
    program = tmp_path / "bin/vault-run"
    program.write_text("#!/bin/sh\nexec /usr/bin/sleep 20\n")
    program.chmod(0o755)
    # The server's limit lowered, and its own fetch_key.
    world.key = "(setattr(web_server, 'VAULT_SECONDS', 0.5), web_server.fetch_key())[1]"
    world.write_server()
    world.plays(["start"], ["sleep", 60])
    started = time.monotonic()

    code, out, err = run("web-reader", "x")

    assert (code, out, err) == (1, "", f"helper web-reader: {SLOW}\n")
    assert time.monotonic() - started < 15
    assert world.log()[0]["ended"] == f"failed: {SLOW}"


@pytest.mark.parametrize(("steps", "pages"), [([scrape()], PAGE), ([], "none")], ids=["a page read", "none read"])
def test_a_run_whose_turns_are_used_up_says_so_with_the_pages(world, run, steps, pages):
    world.firecrawl.results["firecrawl_scrape"] = page("x")
    world.plays(*steps, ["event", NO_TURNS_LEFT], ["exit", 1])

    code, out, err = run("web-reader", "x")

    assert (code, out) == (1, "")
    assert err == f"helper web-reader: it used its 16 turns without an answer. Pages read: {pages}\n"


def test_turns_used_up_after_a_refused_call_are_still_the_reason(world, run):
    world.firecrawl.results["firecrawl_scrape"] = text_result("Rate limit exceeded", is_error=True)
    world.plays(scrape(), ["event", NO_TURNS_LEFT], ["exit", 1])

    code, out, err = run("web-reader", "x")

    assert (code, out) == (1, "")
    assert err == "helper web-reader: it used its 16 turns without an answer. Pages read: none\n"


@pytest.mark.parametrize(("text", "reason"), [
    ("usage limit reached", "the session ended without an answer (exit 1): usage limit reached"),
    (None, "the session ended without an answer (exit 1)"),
    ("", "the session ended without an answer (exit 1)"),
])
def test_an_error_gives_its_text_and_never_none(world, run, text, reason):
    world.plays(["error", text], ["exit", 1])
    assert run("web-reader", "x")[2] == f"helper web-reader: {reason}\n"


def test_a_last_word_that_is_no_error_is_not_given_as_the_reason(world, run):
    world.plays(["event", {"type": "result", "is_error": False, "result": "I think it blocks."}], ["exit", 1])
    assert run("web-reader", "x")[2] == "helper web-reader: the session ended without an answer (exit 1)\n"


def test_a_key_still_being_fetched_when_the_time_is_up_is_out_of_time(world, run, monkeypatch):
    monkeypatch.setattr(helper, "LIMIT", 3)
    world.key = "__import__('time').sleep(30)"
    world.write_server()
    world.plays(["start"])
    code, _, err = run("web-reader", "x")
    assert (code, err) == (3, "helper web-reader: no answer in 3 seconds. Pages read: none\n")
