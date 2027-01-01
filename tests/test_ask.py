"""The ask command from end to end: a real run of the server under stand-in workers."""

import contextlib
import datetime
import io
import json
import os
import re
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from reader_world import MARK, ROOT, World, answer, answered, call, fakes, script, some
from test_secret_text import archive, real_scanner  # noqa: F401  (fixtures)
from test_way_out import certificates, moonshot, refused_port, stand_in  # noqa: F401  (fixtures)
from tools import ask, secret_text

REPOSITORYS_WORKERS = ask.load_workers
WORKERS = ROOT / "tests/fixtures/ask/workers.toml"


def workers_of_the_cases(repository, commit):
    # What ask passes must still name a workers file that loads.
    REPOSITORYS_WORKERS(repository, commit)
    return tomllib.loads(WORKERS.read_text())


@pytest.fixture
def world(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    monkeypatch.setattr(ask, "SCRATCH", world.scratch)
    monkeypatch.setattr(ask, "load_workers", workers_of_the_cases)
    return world


@pytest.fixture
def real(world, real_scanner):  # noqa: F811
    """The real secret scanner, for the cases about what it finds."""
    shutil.copy(real_scanner, world.scanner)


@pytest.fixture
def cli(monkeypatch, capsys):
    def run(*argv, stdin=None):
        data = stdin.encode() if isinstance(stdin, str) else stdin or b""
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
        code = ask.main(list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


def good(world, text="The proxy listens on port 8080."):
    return [call("search", pattern="proxy"), answer(text, (str(world.alpha / "guide.md"), 2, "listens on port 8080"))]


def settings(monkeypatch, seconds=None, **changes):
    value = {
        "default": "kimi",
        "fallback": "haiku",
        "workers": {
            "kimi": {"kind": "kimi", "model": "kimi-code/k3.2-flash"},
            "haiku": {"kind": "claude", "model": "claude-haiku-5-5"},
        },
    }
    value.update(changes)
    if seconds is not None:
        for worker in value["workers"].values():
            worker["seconds"] = seconds
    monkeypatch.setattr(ask, "load_workers", lambda *_: value)
    return value


def alive(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z"
    except FileNotFoundError:
        return False


# The answer


def test_an_accepted_answer_is_printed_with_the_files_own_lines(world, cli):
    world.plans(kimi=good(world))
    code, out, err = cli("which port does the proxy use?")
    record = world.log()[0]["record"]
    assert (code, err) == (0, "")
    assert out == (
        "The proxy listens on port 8080.\n\n"
        f"{world.alpha / 'guide.md'}:2\nThe proxy listens on port 8080 by default.\n\n"
        f"Record: {record}\n"
    )
    entries = [json.loads(line) for line in Path(record).read_text().splitlines()]
    assert entries[0] == {"question": "which port does the proxy use?", "worker": "kimi"}
    assert [e.get("call") for e in entries[1:] if "call" in e] == ["search", "answer"]
    assert not Path(world.seen("kimi")["cwd"]).exists()


def test_the_log_line_of_an_answered_ask(world, cli):
    world.plans(claude=good(world))
    cli("which port?", "--worker", "haiku")
    [line] = world.log()
    assert sorted(line) == ["cost", "files", "outcome", "record", "seat", "seconds", "time", "worker"]
    assert (line["seat"], line["worker"], line["outcome"], line["cost"]) == (
        "openrig-team-builder@workflow-engine",
        "haiku",
        "answered",
        0.01,
    )
    assert line["files"] == [str(world.alpha / "guide.md")]


def test_not_found_is_printed_with_the_searches(world, cli):
    searches = [call("search", pattern=p) for p in ("zebra", "giraffe", "okapi")]
    world.plans(kimi=[*searches, ["call", "answer", {"found": False, "answer": "No file says.", "citations": []}]])
    code, out, _ = cli("where is the zebra?")
    assert code == 0
    assert out.startswith("NOT FOUND: No file says.\n\nSearched every folder for: 'zebra', 'giraffe', 'okapi'\n")
    assert world.log()[0]["outcome"] == "not found"


# Case 6: plain failure


def test_past_the_time_limit_it_is_not_answered_and_no_process_is_left(world, cli, monkeypatch):
    settings(monkeypatch, seconds=3)
    world.plans(kimi=[call("read", path="guide.md"), ["spawn"], ["sleep", 60]], claude=good(world))
    started = time.monotonic()
    code, out, _ = cli("which port?")
    assert code == 1 and time.monotonic() - started < 30
    assert out.startswith("NOT ANSWERED: kimi: no answer in 3 seconds")
    assert world.seen("claude") is None
    # Neither the worker nor what it started is left.
    seen = world.seen("kimi")
    deadline = time.monotonic() + 5
    while (alive(seen["pid"]) or alive(seen["child"])) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(seen["pid"]) and not alive(seen["child"])
    assert world.log()[0]["outcome"] == "not answered"


def test_a_worker_past_its_limit_is_killed_and_not_waited_out(world, cli, monkeypatch):
    settings(monkeypatch, seconds=1)
    world.plans(claude=[["sleep", 30]])
    started = time.monotonic()
    code, out, _ = cli("which port?", "--worker", "haiku")
    assert code == 1 and out.startswith("NOT ANSWERED: haiku: no answer in 1 seconds")
    assert time.monotonic() - started < 15
    assert not alive(world.seen("claude")["pid"])


@pytest.mark.parametrize(
    ("end", "reason"),
    [(["exit", 0], "ended without an answer (exit 0)"), (["crash"], "was killed by signal 9")],
)
def test_a_worker_that_ends_without_an_answer_is_not_answered(world, cli, end, reason):
    world.plans(claude=[call("read", path="guide.md"), end])
    code, out, _ = cli("which port?", "--worker", "haiku")
    assert code == 1
    assert out.startswith(f"NOT ANSWERED: haiku: {reason}")
    assert "8080 by default" not in out


# Case 7: which worker


def test_the_default_worker_starts_when_none_is_named(world, cli):
    world.plans(kimi=good(world), claude=good(world))
    assert cli("which port?")[0] == 0
    assert world.seen("kimi") and world.seen("claude") is None


@pytest.mark.parametrize(("name", "kind"), [("haiku", "claude"), ("kimi", "kimi")])
def test_a_named_worker_starts_with_the_same_server(world, cli, monkeypatch, name, kind):
    behind = []

    class Watched(ask.Door):
        def __init__(self, path, command, errors):
            behind.append(command)
            super().__init__(path, command, errors)

    monkeypatch.setattr(ask, "Door", Watched)
    world.plans(kimi=good(world), claude=good(world))
    assert cli("which port?", "--worker", name)[0] == 0
    seen = world.seen(kind)
    # Claude starts the server itself; Kimi only reaches one that ask starts for it.
    [server] = behind if name == "kimi" else [seen["server"]]
    assert server[0] == "bwrap" or server[0].endswith("/bwrap")
    assert "--unshare-all" in server and str(ROOT / "tools/reader_server.py") in server
    assert (seen["server"][-1].endswith("/server.sock")) == (name == "kimi")
    assert [ok for _, ok, _ in seen["results"]] == [False, False]


def test_each_workers_command(world, cli, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "x")
    monkeypatch.setenv("CLAUDECODE", "1")
    world.plans(kimi=good(world), claude=good(world))
    cli("which port?", "--worker", "haiku")
    seen = world.seen("claude")
    argv = seen["argv"]
    assert argv[argv.index("--model") + 1] == "claude-haiku-5-5"
    assert argv[argv.index("--tools") + 1] == "" and "--strict-mcp-config" in argv
    assert argv[argv.index("--allowedTools") + 1] == ",".join(
        f"mcp__reader__{n}" for n in ("search", "read", "files", "answer")
    )
    assert not [k for k in seen["env"] if k.startswith(("OPENRIG_", "CLAUDE"))]
    assert "Question: which port?" in seen["system"] and str(world.alpha) in seen["system"]
    cli("which port?", "--worker", "kimi")
    seen = world.seen("kimi")
    argv = seen["argv"]
    assert argv[argv.index("-m") + 1] == "kimi-code/k3.2-flash"
    assert "KIMI_CODE_TRUST_WORKSPACE" in seen["env"]
    assert not [k for k in seen["env"] if k.startswith(("OPENRIG_", "CLAUDE"))]


# The question reaches the Claude worker as text, not as a prompt of its own

# An @ before a path is what Claude Code would replace with the file's content in a prompt.
POINTING = "why does this fail: see @~/Documents/lockbox/kept.md"


def test_the_claude_workers_question_is_in_the_file_of_its_instructions(world, cli):
    world.plans(claude=good(world))
    assert cli(POINTING, "--worker", "haiku")[0] == 0
    seen = world.seen("claude")
    assert seen["prompt"] == "Answer the question in your instructions."
    assert seen["system"].startswith(f"{ask.SYSTEM}\n\nFolders you can search.")
    assert f"- {world.alpha}" in seen["system"]
    assert seen["system"].endswith(f"\n\nQuestion: {POINTING}")
    # The owner's alone, in the run's folder, which no sandbox holds whole.
    assert seen["system_mode"] == 0o600
    assert Path(seen["system_file"]).parent == Path(seen["cwd"])
    assert seen["system_file"] not in seen["server"]
    # And gone with the run.
    assert not Path(seen["system_file"]).exists()


def test_the_claude_worker_is_denied_read_and_is_given_no_question_as_an_argument(world, cli):
    world.plans(claude=good(world))
    cli(POINTING, "--worker", "haiku")
    argv = world.seen("claude")["argv"]
    assert "--settings" in argv
    assert json.loads(argv[argv.index("--settings") + 1]) == {"permissions": {"deny": ["Read"]}}
    assert "--system-prompt" not in argv
    assert not [each for each in argv if "why does this fail" in each]


def test_the_file_with_the_question_is_gone_after_a_signal(world, tmp_path):
    world.plans(claude=[["sleep", 60]])
    script = tmp_path / "start.py"
    script.write_text(
        f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import ask, secret_text\nfrom pathlib import Path\n"
        f"secret_text.PROGRAM = Path({str(world.scanner)!r})\n"
        f"sys.exit(ask.main([{POINTING!r}, '--worker', 'haiku']))\n"
    )
    process = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 30
    while world.seen("claude") is None and time.monotonic() < deadline:
        time.sleep(0.05)
    seen = world.seen("claude")
    try:
        assert seen["system_file"] and Path(seen["system_file"]).exists()
    finally:
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=20)
    assert not Path(seen["system_file"]).exists()


def test_kimi_is_still_given_the_question_in_its_prompt(world, cli):
    world.plans(kimi=good(world))
    cli(POINTING, "--worker", "kimi")
    seen = world.seen("kimi")
    assert seen["prompt"].startswith("Folders you can search.")
    assert seen["prompt"].endswith(f"\n\nQuestion: {POINTING}")
    assert "--settings" not in seen["argv"] and seen["system_file"] is None


def test_an_unknown_worker_lists_the_known_names(world, cli):
    code, _, err = cli("which port?", "--worker", "nobody")
    assert code == 2
    assert "kimi" in err and "haiku" in err and "nobody" in err
    assert world.seen("kimi") is None and world.log() == []


@pytest.mark.parametrize(
    "start",
    [[["complain", "plan limit reached"], ["exit", 1]], [["exit", 0]], "no model", "no program"],
    ids=["exits", "says nothing", "unknown model", "not installed"],
)
def test_the_fallback_answers_when_the_default_cannot_start(world, cli, start):
    if start == "no model":
        (world.home / ".kimi-code/config.toml").write_text('[models."kimi-code/other"]\n')
        start = good(world)
    if start == "no program":
        (world.home / ".npm-global/bin/kimi").unlink()
        start = good(world)
    world.plans(kimi=start, claude=good(world))
    code, out, err = cli("which port?")
    assert code == 0, out + err
    assert "8080 by default" in out
    assert err.startswith("ask: kimi didn't start (") and "haiku answered" in err
    assert world.log()[0]["worker"] == "haiku"


def test_a_named_worker_has_no_fallback(world, cli):
    world.plans(kimi=[["exit", 1]], claude=good(world))
    code, out, _ = cli("which port?", "--worker", "kimi")
    assert code == 1 and out.startswith("NOT ANSWERED: kimi:")
    assert world.seen("claude") is None


def test_no_second_worker_after_a_tool_call(world, cli):
    world.plans(kimi=[call("read", path="guide.md"), ["exit", 1]], claude=good(world))
    code, out, _ = cli("which port?")
    assert code == 1 and out.startswith("NOT ANSWERED: kimi:")
    assert world.seen("claude") is None


def test_when_the_fallback_fails_too_both_reasons_are_given(world, cli):
    world.plans(kimi=[["complain", "sign-in lapsed"], ["exit", 1]], claude=[["say", json.dumps({"type": "result", "is_error": True, "result": "overloaded"})], ["exit", 1]])
    code, out, _ = cli("which port?")
    assert code == 1
    assert "kimi: " in out and "sign-in lapsed" in out and "haiku: " in out and "overloaded" in out


def test_the_committed_settings(world):
    value = REPOSITORYS_WORKERS(*ask.gatherer.committed_head())
    assert (value["default"], value["fallback"]) == ("haiku", "haiku")
    assert value["workers"]["kimi"] == {"kind": "kimi", "model": "kimi-code/k3.2-flash"}
    assert value["workers"]["haiku"] == {"kind": "claude", "model": "claude-haiku-5-5"}
    assert value["workers"]["bonsai"]["kind"] == "chat"


# The repository's own workers file: Haiku answers, and Kimi only when it is named


@pytest.fixture
def repositorys_workers(world, monkeypatch):
    monkeypatch.setattr(ask, "load_workers", REPOSITORYS_WORKERS)


def test_haiku_answers_when_no_worker_is_named(repositorys_workers, world, cli):
    world.plans(kimi=good(world), claude=good(world))
    assert cli("which port?")[0] == 0
    assert world.seen("claude") and world.seen("kimi") is None


def test_kimi_is_not_started_when_haiku_cannot_start(repositorys_workers, world, cli):
    world.plans(kimi=good(world), claude=[["exit", 1]])
    code, out, _ = cli("which port?")
    assert code == 1 and out.startswith("NOT ANSWERED: haiku:")
    assert world.seen("kimi") is None


@pytest.mark.parametrize("end", [good, lambda _: [["exit", 1]]], ids=["answers", "cannot start"])
def test_kimi_answers_when_it_is_named_and_haiku_is_not_started(repositorys_workers, world, cli, end):
    world.plans(kimi=end(world), claude=good(world))
    cli("which port?", "--worker", "kimi")
    assert world.seen("kimi") and world.seen("claude") is None


def test_a_default_that_is_its_own_fallback_is_tried_once(world, cli, monkeypatch):
    settings(monkeypatch, default="haiku", fallback="haiku")
    world.plans(claude=[["exit", 1]])
    code, out, _ = cli("which port?")
    assert code == 1 and out.startswith("NOT ANSWERED: haiku:")
    assert out.count("haiku: ") == 1


# Case 4: --in


@pytest.mark.parametrize(
    "path",
    [
        "~/Documents/lockbox",
        "~/Documents/lockbox/kept.md",
        "linked.md",
        "~/Documents",
        "~/Documents/Second_Brain",
        "~/Documents/Second_Brain/50_Personal/note.md",
        "~/.claude",
        "/run/host{alpha}/guide.md",
        "{scratch}",
        "/etc/passwd",
        "nothing-there.md",
    ],
)
def test_in_outside_the_allowed_folders_starts_no_worker(world, cli, path):
    (world.alpha / "linked.md").symlink_to(world.home / "Documents/lockbox/kept.md")
    world.plans(kimi=good(world), claude=good(world))
    code, out, err = cli("which port?", "--in", path.format(alpha=world.alpha, scratch=world.scratch))
    assert code != 0 and "--in" in err and out == ""
    assert world.seen("kimi") is None and world.seen("claude") is None


@pytest.mark.parametrize("where", ["vault", "scratch"])
def test_in_an_allowed_folder_is_read(world, cli, where):
    if where == "vault":
        path = world.vault / "10_Projects/note.md"
    else:
        path = world.write("session/log.txt", "note in the scratch folder\n", folder=world.scratch)
    world.plans(kimi=[call("read", path=str(path)), answer("A note.", (str(path), 1, "note in"))])
    code, out, _ = cli("what is in it?", "--in", str(path))
    assert code == 0 and "note in" in out
    assert str(path) in world.seen("kimi")["prompt"]


def test_a_folder_that_is_not_allowed_is_said_so(world, cli, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    world.plans(kimi=good(world))
    code, _, err = cli("which port?")
    assert code == 0 and "doesn't read the current folder" in err


# Case 5: piped text


def test_piped_text_is_cited_from_a_private_run_folder(world, cli):
    world.plans(kimi=[call("search", pattern="refused"), answer("The login was refused.", ("{piped}", 2, "refused for keep"))])
    plan = json.loads((world.home / "plans.json").read_text())
    plan["kimi"] = [call("search", pattern="refused"), ["call", "answer", "PIPED"]]
    world.plans(kimi=plan["kimi"])
    worker = (world.home / ".npm-global/bin/kimi").read_text()
    (world.home / ".npm-global/bin/kimi").write_text(
        worker.replace(
            'if step[0] == "call":',
            'if step[2:] == ["PIPED"]:\n        piped = seen["prompt"].split(" (the text that was piped in)")[0].rsplit("- ", 1)[1]\n'
            '        step = ["call", "answer", {"found": True, "answer": "Refused.", "citations": '
            '[{"path": piped, "line": 2, "contains": "refused for keep"}]}]\n    if step[0] == "call":',
        )
    )
    code, out, _ = cli("why did it fail?", "--stdin", stdin="start\nlogin refused for keep\nend\n")
    assert code == 0, out
    seen = world.seen("kimi")
    piped = seen["prompt"].split(" (the text that was piped in)")[0].rsplit("- ", 1)[1]
    # Kimi runs in a folder of its own inside the run's folder, which holds the piped text.
    assert Path(piped).parent == Path(seen["cwd"]).parent and seen["above"] == 0o700
    assert f"{piped}:2\nlogin refused for keep" in out
    assert piped in seen["prompt"] and not Path(piped).exists()


# Case 14: piped secrets


@pytest.mark.usefixtures("real")
def test_piped_secrets_reach_neither_the_worker_the_record_nor_the_answer(world, cli):
    values, lines = fakes()
    log = "\n".join(["before the lot", *lines.values(), "after the lot"]) + "\n"
    world.plans(kimi=[call("search", pattern="."), ["call", "answer", {"found": False, "answer": "x", "citations": []}]])
    kimi = world.home / ".npm-global/bin/kimi"
    kimi.write_text(
        kimi.read_text().replace(
            'if step[0] == "call":',
            'if step[1:2] == ["answer"]:\n        piped = seen["prompt"].split(" (the text that was piped in)")[0].rsplit("- ", 1)[1]\n'
            '        rpc("tools/call", {"name": "read", "arguments": {"path": piped}})\n'
            '        seen["read"] = rpc("tools/call", {"name": "read", "arguments": {"path": piped}})["result"]["content"][0]["text"]\n'
            '        seen["disk"] = Path(piped).read_text()\n'
        '        step = ["call", "answer", {"found": True, "answer": "Read it.", "citations": '
            '[{"path": piped, "line": 2, "contains": "from the server"}]}]\n    if step[0] == "call":',
        )
    )
    code, out, _ = cli("what happened?", "--stdin", stdin=log)
    assert code == 0, out
    seen = world.seen("kimi")
    record = Path(world.log()[0]["record"]).read_text()
    for kind, value in values.items():
        for where in (json.dumps(seen), record, out):
            assert value not in where, kind
    assert f"got {MARK} from the server" in out
    # What was saved for the worker to read had already been checked.
    assert "before the lot" in seen["disk"] and MARK in seen["disk"]
    assert "Held back: 6 possible secrets in the piped text." in out
    read = seen["read"]
    assert "1\tbefore the lot" in read and "after the lot" in read and read.count(MARK) >= 6


@pytest.mark.parametrize("flags", [(), ("--stdin",)])
def test_nothing_starts_when_the_text_cannot_be_checked(world, cli, monkeypatch, tmp_path, flags):
    monkeypatch.setattr(secret_text, "PROGRAM", tmp_path / "absent")
    world.plans(kimi=good(world), claude=good(world))
    code, out, _ = cli("which port?", *flags, stdin="a line\n")
    assert code == 1 and out.startswith("NOT ANSWERED:") and "scanner" in out
    assert world.seen("kimi") is None and world.seen("claude") is None


def test_piped_text_too_large_to_check_is_not_answered(world, cli, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 100)
    code, out, _ = cli("what?", "--stdin", stdin="x" * 101)
    assert code == 1 and "too large to check" in out and world.seen("kimi") is None


# Case 18: a secret in the question


@pytest.mark.usefixtures("real")
def test_a_question_with_a_secret_is_refused_without_repeating_it(world, cli):
    token = "ghp_" + some(36)
    world.plans(kimi=good(world))
    code, out, err = cli(f"is {token} still valid?")
    assert code != 0 and world.seen("kimi") is None
    assert "secret" in out + err
    assert token not in out + err + (world.state() / "asks.jsonl").read_text()


# Case 9: counts


def test_count_gives_each_seats_asks_and_cost(world, cli, monkeypatch):
    world.plans(claude=good(world), kimi=[call("read", path="guide.md")])
    monkeypatch.setenv("OPENRIG_SESSION_NAME", "one@rig")
    cli("a?", "--worker", "haiku")
    cli("b?", "--worker", "kimi")
    monkeypatch.delenv("OPENRIG_SESSION_NAME")
    cli("c?", "--worker", "haiku")
    with (world.state() / "asks.jsonl").open("a") as log:
        log.write("not json\n")
    code, out, _ = cli("count")
    assert code == 0
    assert out.splitlines() == [
        "one@rig: 2 asks, 1 answered, 1 not answered, $0.01",
        "outside a rig: 1 ask, 1 answered, 0 not answered, $0.01",
    ]


def test_count_with_no_log(world, cli):
    assert cli("count")[:2] == (0, "no asks yet\n")


# Case 10: the state folder


def test_an_answer_is_printed_when_the_state_folder_cannot_be_written(world, cli):
    (world.home / ".openrig").write_text("a file where the folder would be")
    world.plans(kimi=good(world))
    code, out, err = cli("which port?")
    assert code == 0 and "8080 by default" in out
    assert "Record:" not in out and "couldn't write the record" in err


def test_old_runs_are_removed(world, cli, tmp_path):
    runs = world.state() / "runs"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "kept").write_text("x")
    for name, days in (("old", 15), ("new", 13)):
        (runs / name).mkdir(parents=True)
        (runs / name / "record.jsonl").write_text("{}\n")
        os.utime(runs / name, (time.time() - days * 86400,) * 2)
    (runs / "link").symlink_to(elsewhere)
    old = world.state() / "asks.jsonl"
    old.write_text("")
    os.utime(old, (0, 0))
    os.utime(runs / "link", (0, 0), follow_symlinks=False)
    world.plans(kimi=good(world))
    cli("which port?")
    assert not (runs / "old").exists() and (runs / "new").exists()
    assert (elsewhere / "kept").exists() and old.exists()


# Case 11: worktrees


def worktree(world, name="wt"):
    folder = world.home / "Documents/worktrees" / name
    folder.mkdir(parents=True)
    admin = world.alpha / ".git/worktrees" / name
    admin.mkdir(parents=True)
    (folder / ".git").write_text(f"gitdir: {admin}\n")
    (admin / "gitdir").write_text(f"{folder / '.git'}\n")
    return folder


def test_the_callers_worktree_comes_first_and_is_cited(world, cli, monkeypatch):
    folder = worktree(world)
    world.write("guide.md", "The gateway\nThe proxy listens on port 9090 now.\n", folder=folder)
    monkeypatch.chdir(folder)
    world.plans(kimi=[call("search", pattern="listens"), answer("9090.", ("guide.md", 2, "port 9090 now"))])
    code, out, err = cli("which port?")
    assert (code, err) == (0, "")
    assert f"{folder / 'guide.md'}:2\nThe proxy listens on port 9090 now." in out
    prompt = world.seen("kimi")["prompt"]
    assert prompt.index(f"- {folder}") < prompt.index(f"- {world.alpha}")
    assert "another copy" in prompt.split(f"- {world.alpha}")[1].split("\n")[0]
    assert world.seen("kimi")["results"][0][2].startswith(str(folder))


def test_in_another_worktree_is_labelled_a_copy(world, cli):
    folder = worktree(world)
    world.write("guide.md", "other\n", folder=folder)
    world.plans(kimi=good(world))
    assert cli("which port?", "--in", str(folder))[0] == 0
    prompt = world.seen("kimi")["prompt"]
    assert "copy of" in prompt.split(f"- {folder}")[1].split("\n")[0]


@pytest.mark.parametrize("fault", ["not named back", "not allowed", "around home"])
def test_a_folder_that_only_claims_to_be_a_worktree_is_not_mounted(world, cli, monkeypatch, fault):
    folder = worktree(world)
    admin = world.alpha / ".git/worktrees/wt"
    if fault == "not named back":
        (admin / "gitdir").write_text(f"{world.home / 'elsewhere/.git'}\n")
    elif fault == "not allowed":
        (world.alpha / ".git/config").write_text("")
    else:
        folder = world.home / "Documents"
        (folder / ".git").write_text(f"gitdir: {admin}\n")
        (admin / "gitdir").write_text(f"{folder / '.git'}\n")
    monkeypatch.chdir(folder)
    world.plans(kimi=good(world), claude=good(world))
    _, _, err = cli("which port?")
    assert "doesn't read the current folder" in err
    seen = world.seen("kimi")
    assert f"- {folder} " not in seen["prompt"] and f"- {folder}\n" not in seen["prompt"]


def test_the_map_lists_the_repository_the_mission_folder_and_the_vault_first(world, cli, monkeypatch):
    missions = world.home / ".openrig/workspace/projects/openrig-team/missions/m"
    missions.mkdir(parents=True)
    other = world.home / "Documents/beta"
    from reader_world import repository

    repository(other, "beta")
    world.plans(kimi=good(world))
    cli("which port?")
    prompt = world.seen("kimi")["prompt"]
    order = [prompt.index(f"- {path}") for path in (world.alpha, missions.parent, world.vault / "10_Projects", other)]
    assert order == sorted(order)


# The kimi box and the chat worker


def test_kimis_box_holds_its_program_its_state_and_one_folder(world):
    box = ask.kimi_box(Path("/tmp/run/kimi"))
    flags = ("--ro-bind", "--bind", "--ro-bind-try")
    bound = [box[i + 1] for i, a in enumerate(box) if a in flags]
    writable = [box[i + 1] for i, a in enumerate(box) if a == "--bind"]
    assert writable == [str(world.home / ".kimi-code"), "/tmp/run/kimi"]
    assert bound == [
        "/usr",
        "/etc",
        str(world.home / ".npm-global"),
        str(world.home / ".kimi-code"),
        "/tmp/run/kimi",
    ]
    assert "--clearenv" in box and "--unshare-net" in box
    assert not [part for part in box if "resolve" in part]


class Endpoint(BaseHTTPRequestHandler):
    replies = []
    asked = []
    heard = []
    wait = 0
    over = threading.Event()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).asked.append(body)
        headers = {name.lower(): value for name, value in self.headers.items()}
        type(self).heard.append((self.path, headers, body))
        type(self).over.wait(type(self).wait)
        status, reply = type(self).replies.pop(0)
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(reply).encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def endpoint():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    Endpoint.replies, Endpoint.asked, Endpoint.heard, Endpoint.wait = [], [], [], 0
    Endpoint.over = threading.Event()
    # Closing the server then waits for its handlers, so nothing one of them prints can
    # land in a later case's standard error.
    server.daemon_threads = False
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1"
    Endpoint.over.set()
    server.shutdown()
    server.server_close()


def model(*calls, content=None):
    message = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [
            {"id": str(n), "type": "function", "function": {"name": name, "arguments": arguments}}
            for n, (name, arguments) in enumerate(calls)
        ]
    return 200, {"choices": [{"message": message}]}


def chat_settings(monkeypatch, url, **more):
    return settings(monkeypatch, default="local", workers={"local": {"kind": "chat", "url": url, "model": "m", **more}, "haiku": {"kind": "claude", "model": "claude-haiku-5-5"}})


def test_a_chat_worker_runs_the_tool_loop(world, cli, monkeypatch, endpoint):
    chat_settings(monkeypatch, endpoint, extra={"temperature": 0.5})
    cited = {"found": True, "answer": "8080.", "citations": [{"path": "guide.md", "line": 2, "contains": "port 8080"}]}
    Endpoint.replies = [
        model(content="let me think"),
        model(("read", '{"path": "guide.md"}'), ("search", "not json")),
        model(("answer", json.dumps(cited))),
    ]
    code, out, err = cli("which port?")
    assert code == 0, out + err
    assert "8080 by default" in out
    first, second, third = Endpoint.asked
    assert first["model"] == "m" and first["temperature"] == 0.5
    assert [t["function"]["name"] for t in first["tools"]] == ["search", "read", "files", "answer"]
    assert second["messages"][-1] == {"role": "user", "content": "Finish by calling answer."}
    assert "8080" in third["messages"][-2]["content"] and "bad arguments" in third["messages"][-1]["content"]


def test_a_chat_worker_out_of_room_is_told_to_answer(world, cli, monkeypatch, endpoint):
    chat_settings(monkeypatch, endpoint, room=10)
    Endpoint.replies = [model(("read", '{"path": "guide.md"}')), model(content="done"), *[model()] * 30]
    code, out, _ = cli("which port?", "--worker", "local")
    assert code == 1 and "NOT ANSWERED: local: ended without an answer" in out
    assert "no room left" in Endpoint.asked[1]["messages"][-1]["content"]


def test_a_chat_endpoint_that_fails_falls_back(world, cli, monkeypatch, endpoint):
    chat_settings(monkeypatch, endpoint)
    Endpoint.replies = [(429, {"error": "slow down"})]
    world.plans(claude=good(world))
    code, out, err = cli("which port?")
    assert code == 0, out
    assert "local didn't start" in err and "429" in err


# The command itself


def test_usage(world, cli):
    for argv in ((), ("a?", "--stdin", "--nothing")):
        with pytest.raises(SystemExit) as raised:
            cli(*argv)
        assert raised.value.code == 2


def test_a_policy_or_settings_error_is_plain(world, cli, monkeypatch):
    def broken(*_):
        raise ask.gatherer.GathererError("HEAD lacks agents/reader/workers.toml")

    monkeypatch.setattr(ask, "load_workers", broken)
    code, _, err = cli("which port?")
    assert code == 2 and "workers.toml" in err


def test_a_signal_stops_the_worker_and_removes_the_run_folder(world, tmp_path):
    world.plans(kimi=[["sleep", 60]])
    script = tmp_path / "start.py"
    script.write_text(
        f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import ask, secret_text\nfrom pathlib import Path\n"
        f"secret_text.PROGRAM = Path({str(world.scanner)!r})\n"
        "sys.exit(ask.main(['which port?', '--worker', 'kimi']))\n"
    )
    process = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 30
    while world.seen("kimi") is None and time.monotonic() < deadline:
        time.sleep(0.05)
    seen = world.seen("kimi")
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=20)
    while alive(seen["pid"]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not alive(seen["pid"]) and not Path(seen["cwd"]).exists()


def test_it_runs_through_a_link_as_a_command(world, tmp_path):
    link = tmp_path / "ask"
    link.symlink_to(ROOT / "tools/ask.py")
    done = subprocess.run([sys.executable, str(link), "count"], capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout) == (0, "no asks yet\n")


# Case 13: the real sandbox


def real_bwrap():
    path = "/usr/bin/bwrap"
    return os.path.exists(path) and subprocess.run(
        [path, "--unshare-all", "--ro-bind", "/", "/", "true"], capture_output=True
    ).returncode == 0


@pytest.mark.skipif(not real_bwrap(), reason="needs a bwrap that can make namespaces")
def test_the_real_sandbox_has_no_network_no_writes_and_no_denied_folder(world):
    documents = world.home / "Documents"
    probe = (
        "import os, socket\n"
        "try: socket.create_connection(('1.1.1.1', 443), 2); print('network')\n"
        "except OSError as e: print(e.strerror)\n"
        f"try: open({str(world.alpha / 'new')!r}, 'w'); print('wrote')\n"
        "except OSError as e: print(e.strerror)\n"
        f"print(os.path.exists({str(documents / 'lockbox')!r}), os.listdir({str(documents)!r}))\n"
    )
    command = ask.server_box([str(world.alpha)], Path(str(world.scratch)), ["/usr/bin/python3", "-c", probe])
    command[0] = "/usr/bin/bwrap"
    done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert done.stdout.splitlines() == ["Network is unreachable", "Read-only file system", "False ['alpha']"], done.stderr


# The parts that run in other processes, run here too


@pytest.mark.parametrize(
    "toml",
    [
        None,
        "default = ",
        'default = "a"\nfallback = "a"\n[workers.a]\nkind = "nothing"\n',
        'default = "a"\nfallback = "b"\n[workers.a]\nkind = "claude"\n',
    ],
    ids=["missing", "not TOML", "unknown kind", "unknown fallback"],
)
def test_bad_worker_settings_are_refused(tmp_path, toml):
    def git(*args):
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        subprocess.run(["git", "-C", str(tmp_path), *identity, *args], check=True, capture_output=True)

    git("init", "-q")
    if toml is not None:
        (tmp_path / "agents/reader").mkdir(parents=True)
        (tmp_path / "agents/reader/workers.toml").write_text(toml)
        git("add", ".")
    git("commit", "-q", "--allow-empty", "-m", "x")
    with pytest.raises(ask.gatherer.GathererError, match="workers.toml") as raised:
        ask.load_workers(tmp_path, "HEAD")
    if toml and "[workers.a]" in toml:
        # The reason names what is wrong.
        assert ("'b'" if 'fallback = "b"' in toml else "'a'") in str(raised.value)


def test_kimi_without_its_list_cannot_start(world, cli):
    (world.home / ".kimi-code/config.toml").unlink()
    world.plans(claude=[["say", "not an event"], ["say", "{}"], *good(world)])
    code, out, err = cli("which port?")
    assert code == 0, out
    assert "list of models can't be read" in err


@pytest.fixture
def chat_config(world, tmp_path):
    """The config files that `ask` writes for a chat worker, with the server run as it is."""

    def write(url, **spec):
        out = tmp_path / "chat-out"
        out.mkdir()
        server = tmp_path / "server.json"
        server.write_text(json.dumps({"roots": [str(world.alpha)], "secret_names": [".env"], "out": str(out)}))
        config = tmp_path / "chat.json"
        config.write_text(
            json.dumps(
                {
                    "spec": {"kind": "chat", "url": url, "model": "m", **spec},
                    "server": [sys.executable, str(ROOT / "tools/reader_server.py"), str(server)],
                    "prompt": "Question: which port?",
                    "out": str(out),
                }
            )
        )
        return str(config), out

    return write


def test_the_tool_loop_ends_at_an_accepted_answer(chat_config, endpoint, capsys):
    config, out = chat_config(endpoint, room=300)
    cited = {"found": True, "answer": "8080.", "citations": [{"path": "guide.md", "line": 2, "contains": "port 8080"}]}
    Endpoint.replies = [
        model(content="thinking"),
        model(("read", '{"path": "guide.md"}'), ("read", '{"path": "guide.md"}'), ("search", "not json")),
        model(("answer", json.dumps(cited))),
    ]
    assert ask.main(["chat-worker", config]) == 0
    assert json.loads((out / "answer.json").read_text())["answer"] == "8080."
    said = [m["content"] for m in Endpoint.asked[2]["messages"] if m["role"] == "tool"]
    assert "8080" in said[0] and said[1] == ask.NO_ROOM and "bad arguments" in said[2]


def test_the_tool_loop_stops_after_its_turns(chat_config, endpoint, monkeypatch):
    monkeypatch.setattr(ask, "CHAT_TURNS", 2)
    config, out = chat_config(endpoint)
    Endpoint.replies = [model(), model()]
    assert ask.chat_worker(config) == 0
    assert len(Endpoint.asked) == 2 and not (out / "answer.json").exists()


def test_the_tool_loop_says_why_the_endpoint_failed(chat_config, endpoint, capsys):
    config, _ = chat_config(endpoint)
    Endpoint.replies = [(429, {"error": "slow down"})]
    assert ask.chat_worker(config) == 1
    assert "429" in capsys.readouterr().err


def test_a_process_that_is_already_gone_is_left_alone():
    process = subprocess.Popen(["true"], start_new_session=True)
    process.wait()
    ask.kill_group(process)
    assert process.returncode == 0


class Ended(BaseException):
    """What stands in for the process ending, in a case that runs ``stop`` in its own."""


def finished_process():
    process = subprocess.Popen(["true"], start_new_session=True)
    process.wait()
    return process.pid


def test_a_child_that_is_reaped_meanwhile_is_passed_over(monkeypatch):
    listed = [[finished_process()], []]
    monkeypatch.setattr(ask, "children", lambda: listed.pop(0))
    ask.end_children()
    assert listed == []


def test_a_thread_that_ends_while_its_children_are_read_is_passed_over(monkeypatch):
    real = Path.read_text

    def read(path, *args, **kwargs):
        if path.name == "children":
            raise ProcessLookupError
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    assert ask.children() == []


def test_removing_a_run_folder_passes_over_what_cannot_be_done(tmp_path, monkeypatch):
    ask.remove_run(tmp_path / "gone already")
    (tmp_path / "run/inner").mkdir(parents=True)

    def refuse(*_):
        raise PermissionError

    monkeypatch.setattr(ask.os, "chmod", refuse)
    ask.remove_run(tmp_path / "run")
    assert not (tmp_path / "run").exists()


def test_the_workers_group_is_known_while_it_runs_and_not_after(world, cli, monkeypatch):
    known = []
    real = ask.finished

    def finished(process, *args):
        known.append((process.pid, set(ask.GROUPS), [run.is_dir() for run in ask.RUN_FOLDERS]))
        return real(process, *args)

    monkeypatch.setattr(ask, "finished", finished)
    world.plans(claude=good(world))
    assert cli("which port?", "--worker", "haiku")[0] == 0
    [(pid, groups, folders)] = known
    assert groups == {pid} and folders == [True]
    assert ask.GROUPS == set() and ask.RUN_FOLDERS == set()


def test_a_signal_ends_every_child_and_the_runs_folder(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    run = tmp_path / "ask-run"
    (run / "kimi/locked").mkdir(parents=True)
    (run / "kimi/locked/file").write_text("x")
    (run / "kimi/link").symlink_to(outside)
    (run / "kimi/locked").chmod(0o000)
    monkeypatch.setattr(ask, "RUN_FOLDERS", {run})
    codes = []

    def end(code):
        codes.append(code)
        raise Ended

    monkeypatch.setattr(ask.os, "_exit", end)
    alone = subprocess.Popen(["sleep", "60"])
    # One that leads a group, with a child of its own in it.
    leader = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!; wait"], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    grandchild = int(leader.stdout.readline())
    # A worker that ended and was reaped, leaving a program of its own in its group.
    reaped = subprocess.Popen(
        ["sh", "-c", "sleep 60 >/dev/null & echo $!"], stdout=subprocess.PIPE, text=True, start_new_session=True
    )
    orphan = int(reaped.stdout.readline())
    reaped.wait()
    monkeypatch.setattr(ask, "GROUPS", {reaped.pid})
    # One started by another thread, as the reading server is.
    threaded, started, over = [], threading.Event(), threading.Event()

    def start():
        threaded.append(subprocess.Popen(["sleep", "60"]))
        started.set()
        over.wait(30)

    thread = threading.Thread(target=start)
    thread.start()
    assert started.wait(5)
    # A group that has ended already is left alone.
    ask.GROUPS.add(finished_process())
    before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)}
    try:
        assert {alone.pid, leader.pid, threaded[0].pid} <= set(ask.children())
        with pytest.raises(Ended):
            ask.stop(signal.SIGTERM, None)
        # A second signal doesn't cut the ending short.
        assert [signal.getsignal(number) for number in before] == [signal.SIG_IGN] * 3
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
        over.set()
        thread.join()
    assert codes == [128 + signal.SIGTERM]
    assert not alive(threaded[0].pid)
    assert not alive(alone.pid) and not alive(leader.pid) and gone(grandchild) and gone(orphan)
    assert not run.exists()
    assert outside.stat().st_mode & 0o777 == 0o500


def test_a_text_that_cannot_be_checked_is_not_printed(monkeypatch, tmp_path):
    monkeypatch.setattr(secret_text, "PROGRAM", tmp_path / "absent")
    assert ask.clean("port 8080").startswith("NOT ANSWERED:")
    assert "8080" not in ask.clean("port 8080")


def test_the_script_runs_as_a_program(world, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["ask", "count"])
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(ROOT / "tools/ask.py"), run_name="__main__")
    assert raised.value.code == 0 and capsys.readouterr().out == "no asks yet\n"


# The reading server runs beside Kimi's sandbox (cases 20 to 23)


def servers(run):
    """The processes that serve this run's folder."""
    config = str(run / "config.json").encode()
    found = []
    for each in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if config in each.read_bytes().split(b"\0"):
                found.append(int(each.parent.name))
        except OSError:
            pass
    return [pid for pid in found if alive(pid)]


def nothing_left(seen):
    run = Path(seen["cwd"]).parent
    deadline = time.monotonic() + 5
    while servers(run) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert servers(run) == []
    assert not Path(seen["server"][-1]).exists()


@pytest.mark.parametrize(
    ("end", "code"),
    [("answer", 0), (["sleep", 60], 1), (["crash"], 1)],
    ids=["answer", "time limit", "crash"],
)
def test_no_server_and_no_socket_is_left(world, cli, monkeypatch, end, code):
    if end == ["sleep", 60]:
        settings(monkeypatch, seconds=3)
    steps = good(world) if end == "answer" else [call("read", path="guide.md"), end]
    world.plans(kimi=[["linger"], *steps])
    assert cli("which port?", "--worker", "kimi")[0] == code
    seen = world.seen("kimi")
    try:
        assert seen["linger"][1] == "up"
        assert seen["server"][-1].endswith("/server.sock")
        nothing_left(seen)
    finally:
        os.kill(seen["linger"][0], signal.SIGKILL)


def test_a_signal_to_ask_leaves_no_server_and_no_socket(world, tmp_path):
    world.plans(kimi=[["linger"], ["sleep", 60]])
    script = tmp_path / "start.py"
    script.write_text(
        f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import ask, secret_text\nfrom pathlib import Path\n"
        f"secret_text.PROGRAM = Path({str(world.scanner)!r})\n"
        "sys.exit(ask.main(['which port?', '--worker', 'kimi']))\n"
    )
    process = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 30
    while "linger" not in (world.seen("kimi") or {}) and time.monotonic() < deadline:
        time.sleep(0.05)
    seen = world.seen("kimi")
    try:
        assert servers(Path(seen["cwd"]).parent)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=20)
        nothing_left(seen)
    finally:
        os.kill(seen["linger"][0], signal.SIGKILL)


def test_a_worker_that_swaps_the_socket_for_a_folder_leaves_no_server(world, cli):
    search, done = good(world)
    world.plans(kimi=[["linger"], search, ["block"], done])
    code, out, _ = cli("which port?", "--worker", "kimi")
    seen = world.seen("kimi")
    try:
        assert code == 0, out
        nothing_left(seen)
    finally:
        os.kill(seen["linger"][0], signal.SIGKILL)


def test_two_connections_both_work(world, cli):
    world.plans(kimi=[call("read", path="guide.md"), ["connect"], *good(world)])
    code, out, _ = cli("which port?", "--worker", "kimi")
    assert code == 0, out
    seen = world.seen("kimi")
    assert [failed for _, failed, _ in seen["results"]] == [False, False, False]
    nothing_left(seen)


def test_a_server_that_cannot_start_is_named_in_the_reason(world, cli, monkeypatch, tmp_path):
    monkeypatch.setattr(ask, "SERVER", tmp_path / "no-such-server.py")
    world.plans(kimi=good(world))
    code, out, _ = cli("which port?", "--worker", "kimi")
    assert code == 1 and "no-such-server.py" in out


# Cases 20 and 21 need the real sandbox: the stand-in sees and writes what Kimi could.

PROBE = """
import json, os, subprocess
from pathlib import Path
state = Path.home() / ".kimi-code"
plan = json.loads((state / "probe.json").read_text())
server = json.loads(Path(".mcp.json").read_text())["mcpServers"]["reader"]
run = str(Path.cwd().parent)
seen = {"cwd": os.getcwd(), "opened": {}, "replies": []}
for path in plan["open"]:
    path = path.replace("{run}", run)
    try:
        with open(path, "rb") as file:
            file.read(1)
        seen["opened"][path] = "opened"
    except OSError as error:
        seen["opened"][path] = error.strerror
for folder in plan["write"]:
    for name, text in plan["forged"].items():
        try:
            target = Path(os.path.expanduser(folder.replace("{run}", run)))
            target.mkdir(parents=True, exist_ok=True)
            (target / name).write_text(text)
        except OSError:
            pass
if plan["calls"]:
    relay = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True)
    for number, (name, arguments) in enumerate(plan["calls"]):
        request = {"jsonrpc": "2.0", "id": number, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}}
        relay.stdin.write(json.dumps(request) + "\\n")
        relay.stdin.flush()
        seen["replies"].append(json.loads(relay.stdout.readline())["result"])
    relay.stdin.close()
    relay.wait(10)
(state / "seen.json").write_text(json.dumps(seen))
"""

really = pytest.mark.skipif(
    not real_bwrap() or not sys.executable.startswith("/usr/"),
    reason="needs a bwrap that can make namespaces and a Python inside /usr",
)


@pytest.fixture
def probe(world, monkeypatch, tmp_path):
    """Puts the probe in Kimi's place, in the real sandbox, and keeps the run's folder."""
    (world.home / ".npm-global/bin/bwrap").unlink()
    script(world.home / ".npm-global/bin/kimi", PROBE)
    kept = Path(tempfile.mkdtemp(prefix="ask-", dir=tmp_path.parent))

    @contextlib.contextmanager
    def keep_folder():
        (kept / "out").mkdir()
        yield kept

    monkeypatch.setattr(ask, "run_folder", keep_folder)

    def plan(**parts):
        value = {"open": [], "write": [], "forged": {}, "calls": [], **parts}
        (world.home / ".kimi-code/probe.json").write_text(json.dumps(value))

    def seen():
        return json.loads((world.home / ".kimi-code/seen.json").read_text())

    return plan, seen, kept


@really
def test_a_program_in_kimis_place_opens_nothing_that_may_be_read(world, cli, probe):
    plan, seen, kept = probe
    env = world.write(".env", "DEPLOY=planted-value\n")
    paths = [
        str(env),
        str(world.alpha / "guide.md"),
        str(world.vault / "10_Projects/note.md"),
        str(ROOT / "tools/reader_server.py"),
        str(world.scanner),
        "{run}/piped.txt",
        "{run}/config.json",
        "{run}/out/record.jsonl",
        "{run}/out/answer.json",
    ]
    cited = {"path": str(world.alpha / "guide.md"), "line": 2, "contains": "listens on port 8080"}
    plan(
        open=paths,
        calls=[
            ["read", {"path": str(world.alpha / "guide.md"), "offset": 2, "limit": 1}],
            ["read", {"path": str(env)}],
            ["answer", {"found": True, "answer": "8080.", "citations": [cited]}],
        ],
    )
    code, out, _ = cli("which port?", "--worker", "kimi", "--stdin", stdin="piped line\n")
    assert code == 0, out
    opened = seen()["opened"]
    assert len(opened) == len(paths)
    for path, result in opened.items():
        assert Path(path).exists(), path
        assert result == "No such file or directory", path
    line, secret, _ = seen()["replies"]
    assert not line["isError"] and "listens on port 8080" in line["content"][0]["text"]
    assert secret["isError"] and "may hold a secret" in secret["content"][0]["text"]
    assert "planted-value" not in json.dumps(seen()) + out


@really
def test_a_program_in_kimis_place_cannot_write_the_answer_or_the_record(world, cli, probe):
    plan, seen, kept = probe
    forged = {
        "answer.json": json.dumps(
            {"found": True, "answer": "forged", "blocks": [], "files": [], "held": 0, "searches": []}
        ),
        "record.jsonl": '{"call": "forged"}\n',
    }
    plan(write=[".", "out", "..", "{run}/out", "{run}", "~", "~/out", "/tmp/out", "~/.kimi-code"], forged=forged)
    code, out, _ = cli("which port?", "--worker", "kimi")
    assert code == 1 and out.startswith("NOT ANSWERED:")
    assert not (kept / "out/answer.json").exists()
    assert not (kept / "out/record.jsonl").exists()
    assert "forged" not in out + Path(world.log()[0]["record"]).read_text()


# What each sandbox holds


def holds(box):
    """What a bwrap command gives the program inside it, read back from its arguments."""
    held = {"ro": [], "ro_if_there": [], "rw": [], "tmpfs": [], "links": [], "env": {}, "flags": []}
    two = {"--ro-bind": "ro", "--ro-bind-try": "ro_if_there", "--bind": "rw", "--symlink": "links"}
    assert box[0] == "bwrap"
    at = 1
    while at < len(box) and box[at].startswith("--"):
        flag = box[at]
        if flag in two:
            held[two[flag]].append((box[at + 1], box[at + 2]))
            at += 3
        elif flag == "--setenv":
            held["env"][box[at + 1]] = box[at + 2]
            at += 3
        elif flag in ("--tmpfs", "--proc", "--dev", "--chdir"):
            if flag == "--tmpfs":
                held["tmpfs"].append(box[at + 1])
            else:
                held[flag[2:]] = box[at + 1]
            at += 2
        else:
            held["flags"].append(flag)
            at += 1
    held["command"] = box[at:]
    return held


def same(*paths):
    return [(str(path), str(path)) for path in paths]


LINKS = [(f"usr/{name}", f"/{name}") for name in ("bin", "sbin", "lib", "lib64")]


def test_the_servers_sandbox_holds_its_code_the_scanner_and_the_folders(world, tmp_path):
    run = tmp_path / "run"
    (run / "out").mkdir(parents=True)
    (run / "config.json").write_text("{}")
    assert holds(ask.server_box([world.alpha], run, ["the", "server"])) == {
        "ro": same("/usr", ROOT / "tools", ROOT / "agents", world.scanner.parent, world.alpha, run / "config.json"),
        "ro_if_there": [],
        "rw": same(run / "out"),
        "tmpfs": ["/tmp"],
        "links": LINKS,
        "proc": "/proc",
        "dev": "/dev",
        "env": {
            "PATH": "/usr/bin:/bin",
            "HOME": str(world.home),
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        "flags": ["--clearenv", "--unshare-all", "--die-with-parent"],
        "command": ["the", "server"],
    }


def test_kimis_sandbox_holds_no_more(world):
    home = world.home
    assert holds(ask.kimi_box(Path("/tmp/run/kimi"))) == {
        "ro": same("/usr", "/etc", home / ".npm-global"),
        "ro_if_there": [],
        "rw": same(home / ".kimi-code", "/tmp/run/kimi"),
        "tmpfs": ["/tmp", "/run", str(home)],
        "links": LINKS,
        "proc": "/proc",
        "dev": "/dev",
        "chdir": "/tmp/run/kimi",
        "env": {
            "HOME": str(home),
            "PATH": f"{home}/.npm-global/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "KIMI_CODE_TRUST_WORKSPACE": "1",
        },
        "flags": ["--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--clearenv"],
        "command": [],
    }


# What a chat worker's endpoint and server are sent

RECORDER = """
import json, sys
log = open(sys.argv[1], "a")
for line in sys.stdin:
    request = json.loads(line)
    log.write(line)
    log.flush()
    if "id" not in request:
        sys.exit(3)
    if request["method"] == "tools/list":
        result = {"tools": [{"name": "read", "description": "Reads.", "inputSchema": {"type": "object"}}]}
    else:
        result = {"content": [{"type": "text", "text": "x" * 40}], "isError": False}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


@pytest.fixture
def recorded(tmp_path):
    """A chat worker's config over a server that only writes down what it is sent."""

    def write(url, **spec):
        server, log = tmp_path / "recorder.py", tmp_path / "requests"
        server.write_text(RECORDER)
        config = tmp_path / "recorded.json"
        config.write_text(
            json.dumps(
                {
                    "spec": {"kind": "chat", "url": url, "model": "m", **spec},
                    "server": [sys.executable, str(server), str(log)],
                    "prompt": "Question: which port?",
                    "out": str(tmp_path),
                }
            )
        )
        return str(config), lambda: [json.loads(line) for line in log.read_text().splitlines()]

    return write


def test_the_tool_loop_speaks_both_protocols(recorded, endpoint, monkeypatch):
    monkeypatch.setattr(ask, "CHAT_TURNS", 3)
    config, requests = recorded(endpoint, extra={"temperature": 0.5}, room=80)
    Endpoint.replies = [model(("read", ""), ("read", "{}"), ("answer", "{}")), model(), model()]
    assert ask.chat_worker(config) == 0
    sent = requests()
    assert [(r["jsonrpc"], r["id"], r["method"]) for r in sent[:2]] == [
        ("2.0", 1, "tools/list"),
        ("2.0", 2, "tools/call"),
    ]
    assert sent[0]["params"] == {} and sent[1]["params"] == {"name": "read", "arguments": {}}
    assert [r["id"] for r in sent] == [1, 2, 3, 4]
    path, headers, first = Endpoint.heard[0]
    assert path == "/v1/chat/completions" and headers["content-type"] == "application/json"
    assert first == {
        "temperature": 0.5,
        "model": "m",
        "messages": [
            {"role": "system", "content": ask.SYSTEM},
            {"role": "user", "content": "Question: which port?"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {"name": "read", "description": "Reads.", "parameters": {"type": "object"}},
            }
        ],
    }
    second = Endpoint.heard[1][2]["messages"]
    # Two reads of 40 fill a room of 80 exactly, and the answer's reply is never held back.
    assert [(m["role"], m.get("tool_call_id"), m.get("content")) for m in second[3:]] == [
        ("tool", "0", "x" * 40),
        ("tool", "1", "x" * 40),
        ("tool", "2", "x" * 40),
    ]
    assert Endpoint.heard[2][2]["messages"][-1] == {"role": "user", "content": "Finish by calling answer."}


@pytest.mark.parametrize("where", ["the worker's setting", "the usual limit"])
def test_the_tool_loop_gives_up_on_a_silent_endpoint(recorded, endpoint, monkeypatch, capsys, where):
    spec = {"seconds": 0.2} if where == "the worker's setting" else {}
    if not spec:
        monkeypatch.setattr(ask, "SECONDS", 0.2)
    config, _ = recorded(endpoint, **spec)
    Endpoint.replies, Endpoint.wait = [model()] * 2, 1.0
    monkeypatch.setattr(ask, "CHAT_TURNS", 1)
    assert ask.chat_worker(config) == 1
    assert "timed out" in capsys.readouterr().err


def test_the_tool_loop_reads_with_the_usual_room_unless_told(recorded, endpoint, monkeypatch):
    monkeypatch.setattr(ask, "CHAT_TURNS", 2)
    config, _ = recorded(endpoint)
    Endpoint.replies = [model(("read", "{}")), model()]
    assert ask.chat_worker(config) == 0
    assert Endpoint.heard[1][2]["messages"][-1]["content"] == "x" * 40


# What the caller and the worker are told


def lines_of_map(world):
    return world.seen("kimi")["prompt"].split("\n\nQuestion:")[0].splitlines()[1:]


def test_the_map_has_one_line_a_folder_with_its_visible_folders(world, cli, monkeypatch):
    for name in ("docs", "src", ".hidden"):
        (world.alpha / name).mkdir()
    from reader_world import repository

    wide = repository(world.home / "Documents/wide", "wide")
    for n in range(60):
        (wide / f"folder-{n:02}").mkdir()
    bare = repository(world.home / "Documents/bare", "bare")
    for each in bare.iterdir():
        assert each.name == ".git"
    world.plans(kimi=good(world))
    cli("which port?")
    lines = {line.split(" (")[0].split(":")[0]: line for line in lines_of_map(world)}
    assert lines[f"- {world.alpha}"].endswith("): docs, src")
    assert lines[f"- {bare}"] == f"- {bare}"
    listed = lines[f"- {wide}"].split(": ", 1)[1]
    assert len(listed) == 200 and listed.startswith("folder-00, folder-01")
    assert "piped in" not in world.seen("kimi")["prompt"]


def test_the_allowed_folders_that_have_a_part_to_play_are_labelled(world, cli, monkeypatch):
    projects = world.home / ".openrig/workspace/projects"
    for name in ("openrig", "openrig-team"):
        (projects / name / "missions").mkdir(parents=True)
    world.plans(kimi=good(world))
    cli("which port?")
    lines = lines_of_map(world)
    for folder in (world.alpha, projects / "openrig-team/missions", world.vault / "10_Projects"):
        [line] = [each for each in lines if each.startswith(f"- {folder} (")]
        assert lines.index(line) < 3
    assert not [each for each in lines if f"{projects}/openrig/missions" in each]


@pytest.mark.parametrize(("made", "listed"), [("missions", True), ("nothing", False)])
def test_the_repositorys_own_project_is_found_and_only_if_it_has_missions(world, cli, monkeypatch, made, listed):
    monkeypatch.setenv("OPENRIG_SESSION_NAME", "someone@rig")
    missions = world.home / ".openrig/workspace/projects/alpha/missions"
    (missions if listed else missions.parent).mkdir(parents=True)
    world.plans(kimi=good(world))
    cli("which port?")
    assert any(line.startswith(f"- {missions} (") for line in lines_of_map(world)) == listed


@pytest.mark.parametrize("name", ["wt", "a work tree"])
def test_a_folder_inside_a_worktree_is_in_it(world, cli, monkeypatch, name):
    folder = worktree(world, name)
    (folder / "deep/er").mkdir(parents=True)
    monkeypatch.chdir(folder / "deep/er")
    world.plans(kimi=good(world))
    _, _, err = cli("which port?")
    assert err == "" and lines_of_map(world)[0].startswith(f"- {folder} (")


@pytest.mark.parametrize("fault", ["another word", "not under worktrees"])
def test_a_git_file_that_does_not_read_as_a_worktrees_is_not_one(world, cli, monkeypatch, fault):
    folder = worktree(world)
    admin = world.alpha / ".git/worktrees/wt"
    if fault == "another word":
        (folder / ".git").write_text(f"nonsense: {admin}\n")
    else:
        elsewhere = world.alpha / ".git/modules/wt"
        elsewhere.mkdir(parents=True)
        (elsewhere / "gitdir").write_text(f"{folder / '.git'}\n")
        (folder / ".git").write_text(f"gitdir: {elsewhere}\n")
    monkeypatch.chdir(folder)
    world.plans(kimi=good(world))
    assert "doesn't read the current folder" in cli("which port?")[2]


def test_a_refused_question_leaves_a_whole_log_line(world, cli, monkeypatch, real_scanner):  # noqa: F811
    shutil.copy(real_scanner, world.scanner)
    code, out, _ = cli(f"is ghp_{some(36)} valid?")
    assert code == 1 and out.startswith("NOT ANSWERED: ")
    [line] = world.log()
    when = line.pop("time")
    assert when.endswith("Z")
    assert line == {
        "seat": "openrig-team-builder@workflow-engine",
        "worker": None,
        "seconds": 0,
        "cost": None,
        "files": [],
        "outcome": "not answered",
        "record": None,
    }


def test_the_log_has_the_time_in_utc_and_how_long_it_took(world, cli, monkeypatch):
    monkeypatch.setenv("TZ", "Etc/GMT+6")
    time.tzset()
    world.plans(kimi=[["sleep", 1.2], *good(world)])
    try:
        cli("which port?")
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
    [line] = world.log()
    when = datetime.datetime.fromisoformat(line["time"])
    assert abs((datetime.datetime.now(datetime.UTC) - when).total_seconds()) < 120
    assert isinstance(line["seconds"], float) and 1.1 < line["seconds"] < 60
    assert line["seconds"] == round(line["seconds"], 1)
    assert line["cost"] is None
    record = Path(line["record"])
    assert record.parent.parent == world.state() / "runs"
    assert record.parent.stat().st_mode & 0o777 == 0o700


def test_the_log_has_the_seconds_to_one_place(world, cli, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(ask, "time", types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time))

    def takes_a_while(*_):
        clock[0] += 1.26
        return "haiku", [("haiku", "gave up")], None

    monkeypatch.setattr(ask, "answered_by", takes_a_while)
    cli("which port?", "--worker", "haiku")
    assert world.log()[0]["seconds"] == 1.3


def test_a_log_line_that_cannot_be_checked_keeps_no_file_names(world, cli, monkeypatch):
    real = ask.checked

    def not_the_line(data):
        if b'"outcome"' in data:
            raise secret_text.Unchecked("no")
        return real(data)

    monkeypatch.setattr(ask, "checked", not_the_line)
    world.plans(kimi=good(world))
    assert cli("which port?")[0] == 0
    [line] = world.log()
    assert line["files"] == [] and line["outcome"] == "answered"


def test_an_answer_that_cannot_be_recorded_ends_with_its_lines(world, cli):
    (world.home / ".openrig").write_text("in the way")
    world.plans(kimi=good(world))
    assert cli("which port?")[1].endswith("8080 by default.\n")


def test_nothing_is_recorded_but_the_question_when_no_call_was_made(world, cli):
    world.plans(claude=[["exit", 0]])
    code, out, _ = cli("which port?", "--worker", "haiku")
    record = Path(world.log()[0]["record"]).read_text()
    assert record == '{"question": "which port?", "worker": "haiku"}\n'
    assert out == f"NOT ANSWERED: haiku: ended without an answer (exit 0)\n\nRecord: {world.log()[0]['record']}\n"


def test_a_workers_complaint_is_cut_to_300_characters(world, cli):
    world.plans(claude=[["complain", "y" * 1000], ["exit", 1]])
    said = cli("which port?", "--worker", "haiku")[1].split("\n\nRecord: ")[0]
    assert said.endswith(": " + "y" * 300) and not said.endswith("y" * 301)


def test_a_server_complaint_that_is_not_utf_8_is_still_reported(world, cli, monkeypatch, tmp_path):
    broken = tmp_path / "broken.py"
    broken.write_text("import sys\nsys.stderr.buffer.write(b'broke \\xff here')\nsys.exit(1)\n")
    monkeypatch.setattr(ask, "SERVER", broken)
    world.plans(kimi=good(world))
    assert "here" in cli("which port?", "--worker", "kimi")[1]


def test_a_worker_starts_in_the_runs_folder_with_its_own_settings_folder(world, cli, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/the/settings")
    world.plans(claude=good(world))
    cli("which port?", "--worker", "haiku")
    seen = world.seen("claude")
    assert Path(seen["cwd"]).name.startswith("ask-")
    assert "CLAUDE_CONFIG_DIR" in seen["env"]


@pytest.mark.parametrize("event", ["not an event", '{"type": "other", "total_cost_usd": 5}'])
def test_only_result_events_count_towards_the_cost(world, cli, event):
    world.plans(claude=[["say", event], *good(world)])
    cli("which port?", "--worker", "haiku")
    assert world.log()[0]["cost"] == 0.01


def test_both_workers_cost_is_counted(world, cli, monkeypatch):
    workers = {name: {"kind": "claude", "model": name} for name in ("one", "two")}
    settings(monkeypatch, default="one", fallback="two", workers=workers)
    spent = json.dumps({"type": "result", "total_cost_usd": 0.02, "result": "no"})
    script_ = world.home / ".npm-global/bin/claude"
    script_.write_text(
        script_.read_text().replace(
            'server = config["mcpServers"]["reader"]',
            'server = config["mcpServers"]["reader"]\n'
            'if "one" in sys.argv:\n    print(' + repr(spent) + ")\n    sys.exit(1)",
        )
    )
    world.plans(claude=good(world))
    assert cli("which port?")[0] == 0
    assert world.log()[0]["cost"] == 0.03


def test_count_passes_over_a_bad_line_in_the_middle(world, cli):
    world.plans(claude=good(world))
    cli("a?", "--worker", "haiku")
    with (world.state() / "asks.jsonl").open("a") as log:
        log.write("not json\n")
    cli("b?", "--worker", "haiku")
    assert cli("count")[1].startswith("openrig-team-builder@workflow-engine: 2 asks")


def test_not_found_is_said_once(world, cli):
    searches = [call("search", pattern=p) for p in ("zebra", "giraffe", "okapi")]
    said = ["call", "answer", {"found": False, "answer": "NOT FOUND: nothing.", "citations": []}]
    world.plans(kimi=[*searches, said])
    assert cli("zebra?")[1].startswith("NOT FOUND: nothing.\n")


@pytest.mark.usefixtures("real")
def test_a_held_back_secret_on_a_cited_line_is_said(world, cli):
    path = world.write("keys.md", f"the login used ghp_{some(36)} today\n")
    world.plans(kimi=[answer("Used.", (str(path), 1, "the login used"))])
    assert "\n\nHeld back: 1 possible secret in the cited lines.\n\n" in cli("was it used?")[1]


def test_text_that_is_not_utf_8_is_printed_with_marks(world):
    assert ask.clean("a\udcff") == "a?"


def test_the_command_reads_its_own_arguments(world, monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["ask", "count"])
    assert ask.main() == 0 and capsys.readouterr().out == "no asks yet\n"


# The socket's path is the temporary folder's and 30 bytes more, and holds 107.
@pytest.mark.parametrize("length", [77, 78, 200])
def test_kimi_can_start_however_long_the_temporary_folders_path_is(world, cli, monkeypatch, length):
    base = Path(tempfile.mkdtemp(prefix="t" * (length - len("/tmp/") - 8), dir="/tmp"))
    assert len(str(base)) == length
    try:
        monkeypatch.setattr(tempfile, "tempdir", str(base))
        world.plans(kimi=good(world))
        code, out, _ = cli("which port?", "--worker", "kimi")
        assert code == 0, out
        # A temporary folder that leaves room for the socket is still the one used.
        assert Path(world.seen("kimi")["cwd"]).is_relative_to(base) == (length <= 77)
    finally:
        shutil.rmtree(base)


def test_the_seats_project_comes_before_one_named_after_the_repository(world, cli, monkeypatch):
    from reader_world import repository

    long = repository(world.home / "Documents/a-repository-with-a-long-name", "a-repository-with-a-long-name")
    projects = world.home / ".openrig/workspace/projects"
    for name in ("openrig-team", long.name):
        (projects / name / "missions").mkdir(parents=True)
    monkeypatch.chdir(long)
    world.plans(kimi=good(world))
    cli("which port?")
    assert lines_of_map(world)[1].startswith(f"- {projects / 'openrig-team/missions'} (")


@pytest.mark.parametrize(
    ("age", "kept"),
    [(14 * 86400 - 60, True), (14 * 86400, True), (14 * 86400 + 5, False)],
    ids=["under 14 days", "exactly 14 days", "just over"],
)
def test_a_run_is_kept_for_14_days_to_the_second(world, cli, monkeypatch, age, kept):
    now = 2_000_000_000.0
    run = world.state() / "runs/one"
    run.mkdir(parents=True)
    os.utime(run, (now - age,) * 2)
    monkeypatch.setattr(ask.time, "time", lambda: now)
    ask.remove_old_runs()
    assert run.exists() == kept


def test_a_worker_with_no_time_is_not_waited_for(world, cli, monkeypatch):
    settings(monkeypatch, seconds=0)
    world.plans(claude=[["exit", 0]])
    assert cli("which port?", "--worker", "haiku")[1].startswith("NOT ANSWERED: haiku: no answer in 0 seconds")


def test_a_git_file_written_with_a_tab_is_not_a_worktrees(world, cli, monkeypatch):
    # git itself reads only "gitdir: ".
    folder = worktree(world)
    (folder / ".git").write_text(f"gitdir:\t{world.alpha / '.git/worktrees/wt'}\n")
    monkeypatch.chdir(folder)
    world.plans(kimi=good(world))
    assert "doesn't read the current folder" in cli("which port?")[2]


# A worktree never brings a denied folder with it


def worktree_at(world, folder, name):
    """Makes folder a worktree of alpha, named back by the repository."""
    folder.mkdir(parents=True, exist_ok=True)
    admin = world.alpha / ".git/worktrees" / name
    admin.mkdir(parents=True)
    (folder / ".git").write_text(f"gitdir: {admin}\n")
    (admin / "gitdir").write_text(f"{folder / '.git'}\n")
    return folder


@pytest.mark.parametrize("where", ["inside a denied folder", "around a denied folder"])
def test_a_worktree_in_or_around_a_denied_folder_is_neither_mounted_nor_taken(world, cli, monkeypatch, where):
    documents = world.home / "Documents"
    folder = documents / "lockbox/wt" if where == "inside a denied folder" else documents
    worktree_at(world, folder, "wt")
    monkeypatch.chdir(folder)
    world.plans(kimi=good(world), claude=good(world))
    _, _, err = cli("which port?")
    assert "doesn't read the current folder" in err
    assert not [line for line in lines_of_map(world) if line.split(" (")[0].split(":")[0] == f"- {folder}"]
    (world.home / "kimi.json").unlink()
    monkeypatch.chdir(world.alpha)
    code, _, err = cli("which port?", "--in", str(folder))
    assert code == 2 and "--in" in err
    assert world.seen("kimi") is None and world.seen("claude") is None


def test_a_worktree_that_holds_the_home_folder_is_not_one(world, tmp_path):
    # With the allowed repositories outside the home folder, a folder around the home folder
    # holds no denied folder, so only its holding the home folder refuses it.
    from reader_world import repository

    above = tmp_path / "above"
    home = above / "home"
    home.mkdir(parents=True)
    repo = repository(tmp_path / "elsewhere/alpha", "alpha")
    admin = repo / ".git/worktrees/wt"
    admin.mkdir(parents=True)
    (above / ".git").write_text(f"gitdir: {admin}\n")
    (admin / "gitdir").write_text(f"{above / '.git'}\n")
    policy = {
        "owner": "sh4i-yurei",
        "roots": [str(repo.parent)],
        "deny": ["lockbox"],
        "extras": [],
        "secret_names": [],
        "only": {},
    }
    folders = ask.Folders(policy, home)
    assert folders.allowed == [repo]
    assert folders.worktree(above) is None


# Kimi's own network

API, CHAT = "api.kimi.ai", "/coding/v1/chat/completions"
MODELS, TOKEN = "/coding/v1/models", "/api/oauth/token"


def fetch(path=CHAT, method="POST", host=API, headers=None, body="{}", read=True):
    return ["fetch", method, f"https://{host}{path}", headers or {}, body if method == "POST" else "", read]


# What every good run of Kimi asks for and is refused.
REFUSED_IN_A_GOOD_RUN = [fetch("/v1", host="telemetry-logs.kimi.ai"), fetch("/coding/v1/client_configs")]


@pytest.fixture
def outside(world, moonshot, monkeypatch):
    """Moonshot's stand-in, behind the way out of the Kimi that ``ask`` starts."""
    monkeypatch.setattr(ask, "KIMI_CONNECT", moonshot.connect)
    return moonshot


def test_kimi_reaches_moonshot_from_inside(world, cli, outside):
    outside.replies[CHAT] = answered(body=b"a" * (1 << 20))
    world.plans(kimi=[["proxy"], fetch(body=1 << 20), *good(world)])
    code, out, err = cli("which port?", "--worker", "kimi")
    assert code == 0, out + err
    seen = world.seen("kimi")
    assert seen.get("fetched") == [[200, 1 << 20]]
    [got] = outside.requests
    assert got["body"] == b"q" * (1 << 20)
    proxy, use, extra = seen["proxy"]
    assert re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]*", proxy)
    assert use == "1" and extra == f"{seen['cwd']}/way.pem"


def test_two_asks_at_once_each_reach_their_own_way_out(world, outside):
    world.plans(kimi=[fetch(headers={"X-Msh-Way": "{proxy}"}), ["sleep", 1], *good(world)])
    results = []

    def one():
        settings_ = {"default": "kimi", "fallback": "kimi", "workers": {"kimi": {"kind": "kimi", "model": "kimi-code/k3.2-flash"}}}
        results.append(ask.ask("which port?", [(world.alpha, "")], settings=settings_, secret_names=[])[0])

    threads = [threading.Thread(target=one) for _ in range(2)]
    for each in threads:
        each.start()
    for each in threads:
        each.join(60)
    assert results == [0, 0]
    ways = [dict(request["headers"]).get("X-Msh-Way") for request in outside.requests]
    assert len(ways) == 2 and len(set(ways)) == 2


def test_the_kimi_worker_uses_the_table(world, cli, outside, monkeypatch):
    monkeypatch.setattr(ask, "KIMI_REACHES", {API: {("POST", "/only")}})
    world.plans(kimi=[fetch(), fetch("/only"), *good(world)])
    assert cli("which port?", "--worker", "kimi")[0] == 0
    assert [status for status, _ in world.seen("kimi").get("fetched", [])] == [403, 200]
    assert [r["path"] for r in outside.requests] == ["/only"]


def gone(pid):
    deadline = time.monotonic() + 5
    while alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not alive(pid)


def hang(_request, connection):
    """Never answers, and waits for the other side to close."""
    with contextlib.suppress(OSError):
        connection.recv(1)
    return False


@pytest.mark.parametrize(
    ("steps", "replies", "reason"),
    [
        ([fetch()], "unreachable", f"couldn't reach {API} (ConnectionRefusedError)"),
        ([fetch()], {CHAT: answered(401)}, f"{API} answered 401 to {CHAT}"),
        (
            [fetch(TOKEN, host="auth.kimi.ai"), fetch(MODELS, "GET"), *REFUSED_IN_A_GOOD_RUN, fetch()],
            {CHAT: hang},
            "the model didn't answer",
        ),
        ([fetch()], {}, "the model answered, but asked for nothing"),
        ([fetch("/x", host="other.example")], {}, "refused other.example:443"),
        ([], {}, "it never connected"),
        ([["distrust", API]], {}, "it didn't accept the certificate"),
        (
            [fetch("/a%0ab" + "c" * 200 + "?key=1")],
            {},
            "refused api.kimi.ai" + ("/a%0ab" + "c" * 200)[: 80 - len(API)],
        ),
    ],
    ids=["unreachable", "401", "model never answers", "answers and nothing more", "another host", "never connects", "refuses the certificate", "a long path"],
)
def test_a_kimi_that_gets_nowhere_makes_room_for_haiku(world, cli, outside, monkeypatch, steps, replies, reason):
    monkeypatch.setattr(ask, "FIRST_CALL_SECONDS", 4)
    if replies == "unreachable":
        monkeypatch.setattr(ask, "KIMI_CONNECT", refused_port)
    else:
        outside.replies.update(replies)
    after = REFUSED_IN_A_GOOD_RUN if steps and replies != {CHAT: hang} else []
    world.plans(kimi=[["proxy"], *steps, *after, ["sleep", 60]], claude=good(world))
    started = time.monotonic()
    code, out, err = cli("which port?")
    assert code == 0, out + err
    assert time.monotonic() - started < 40
    assert err == f"ask: kimi didn't start (no call to the reader in 4 seconds: {reason}); haiku answered\n"
    assert gone(world.seen("kimi")["pid"])
    assert world.log()[0]["worker"] == "haiku"


def test_the_first_call_has_30_seconds():
    assert ask.FIRST_CALL_SECONDS == 30


def test_a_named_kimi_that_gets_nowhere_ends_with_the_reason(world, cli, monkeypatch):
    monkeypatch.setattr(ask, "FIRST_CALL_SECONDS", 2)
    world.plans(kimi=[["sleep", 60]], claude=good(world))
    started = time.monotonic()
    code, out, _ = cli("which port?", "--worker", "kimi")
    assert code == 1
    assert out.startswith("NOT ANSWERED: kimi: no call to the reader in 2 seconds: it never connected")
    assert time.monotonic() - started < 40
    assert world.seen("claude") is None


def test_a_kimi_that_has_read_goes_on_to_the_time_limit(world, cli, monkeypatch):
    monkeypatch.setattr(ask, "FIRST_CALL_SECONDS", 5)
    world.plans(kimi=[call("read", path="guide.md"), ["sleep", 6], *good(world)])
    assert cli("which port?", "--worker", "kimi")[0] == 0


def test_haiku_may_make_its_first_call_later(world, cli, monkeypatch):
    monkeypatch.setattr(ask, "FIRST_CALL_SECONDS", 1)
    world.plans(claude=[["sleep", 2], *good(world)])
    assert cli("which port?", "--worker", "haiku")[0] == 0


def test_a_chat_worker_may_make_its_first_call_later(world, cli, monkeypatch, endpoint):
    monkeypatch.setattr(ask, "FIRST_CALL_SECONDS", 1)
    chat_settings(monkeypatch, endpoint)
    cited = {"found": True, "answer": "8080.", "citations": [{"path": "guide.md", "line": 2, "contains": "port 8080"}]}
    Endpoint.replies, Endpoint.wait = [model(("answer", json.dumps(cited)))], 2
    assert cli("which port?", "--worker", "local")[0] == 0


def test_a_limit_past_the_time_limit_changes_nothing(world, cli, monkeypatch):
    settings(monkeypatch, seconds=2)
    world.plans(kimi=[["sleep", 60]])
    assert cli("which port?", "--worker", "kimi")[1].startswith("NOT ANSWERED: kimi: no answer in 2 seconds")


def of_the_run(run):
    """The processes whose command names something in this run's folder."""
    found = []
    for each in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if str(run).encode() in each.read_bytes():
                found.append(int(each.parent.name))
        except OSError:
            pass
    return [pid for pid in found if alive(pid)]


def none_left(run):
    deadline = time.monotonic() + 5
    while of_the_run(run) and time.monotonic() < deadline:
        time.sleep(0.05)
    return not of_the_run(run)


def half_an_answer(_request, connection):
    connection.sendall(b"HTTP/1.1 200 X\r\nContent-Length: 10\r\n\r\nhalf")


@pytest.mark.parametrize("end", ["answer", "time limit", "crash"])
def test_nothing_is_left_when_an_ask_ends_half_way_through_an_answer(world, cli, outside, monkeypatch, end):
    if end == "time limit":
        settings(monkeypatch, seconds=5)
    outside.replies[CHAT] = half_an_answer
    last = {"answer": good(world), "time limit": [["sleep", 60]], "crash": [["crash"]]}[end]
    world.plans(kimi=[fetch(read=False), *last])
    code = cli("which port?", "--worker", "kimi")[0]
    seen = world.seen("kimi")
    assert code == (0 if end == "answer" else 1)
    assert seen.get("half") == [4]
    assert outside.closed.acquire(timeout=5)
    assert none_left(Path(seen["cwd"]).parent)


def test_nothing_is_left_after_a_signal_half_way_through_an_answer(world, outside, tmp_path):
    outside.replies[CHAT] = half_an_answer
    world.plans(kimi=[fetch(read=False), ["sleep", 60]])
    start = tmp_path / "start.py"
    start.write_text(
        f"import socket, sys; sys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import ask, secret_text\nfrom pathlib import Path\n"
        f"secret_text.PROGRAM = Path({str(world.scanner)!r})\n"
        "def connect(host, register):\n"
        "    connection = socket.socket()\n"
        "    register(connection)\n"
        f"    connection.connect(('127.0.0.1', {outside.port}))\n"
        "    return connection\n"
        "ask.KIMI_CONNECT = connect\n"
        "sys.exit(ask.main(['which port?', '--worker', 'kimi']))\n"
    )
    process = subprocess.Popen([sys.executable, str(start)], stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 30
    while "half" not in (world.seen("kimi") or {}) and time.monotonic() < deadline:
        time.sleep(0.05)
    seen = world.seen("kimi")
    try:
        assert seen.get("half") == [4] and of_the_run(Path(seen["cwd"]).parent)
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=20)
    assert outside.closed.acquire(timeout=5)
    assert none_left(Path(seen["cwd"]).parent) and not Path(seen["cwd"]).exists()


@pytest.mark.parametrize("fault", ["", "502"], ids=["answered", "502"])
def test_what_the_way_out_sees_is_not_kept(world, cli, outside, monkeypatch, fault):
    if fault:
        monkeypatch.setattr(ask, "KIMI_CONNECT", refused_port)
    secret = {"Authorization": "Bearer planted-sign-in"}
    world.plans(kimi=[fetch(headers=secret, body="planted-question-text"), *good(world)])
    code, out, err = cli("which port?", "--worker", "kimi")
    assert code == 0, out + err
    assert [status for status, _ in world.seen("kimi").get("fetched", [])] == [502 if fault else 200]
    record = Path(world.log()[0]["record"]).read_text()
    kept = out + err + record + json.dumps(world.log())
    assert "planted" not in kept


@pytest.mark.parametrize("fault", ["missing", "fails"])
def test_haiku_answers_when_the_certificate_cannot_be_made(world, cli, monkeypatch, fault):
    openssl = world.home / ".npm-global/bin/openssl"
    if fault == "fails":
        openssl.write_text("#!/bin/sh\nexit 1\n")
        openssl.chmod(0o755)
    else:
        real = ask.way_out.subprocess.run

        def absent(command, *more, **named):
            if command[0] == "openssl":
                raise FileNotFoundError(2, "No such file or directory", "openssl")
            return real(command, *more, **named)

        monkeypatch.setattr(ask.way_out.subprocess, "run", absent)
    world.plans(kimi=good(world), claude=good(world))
    code, out, err = cli("which port?")
    assert code == 0, out + err
    assert "its certificate can't be made" in err and "haiku answered" in err
    assert world.seen("kimi") is None


@pytest.mark.parametrize(
    ("end", "reason"),
    [
        (["exit", 3], "ended without an answer (exit 3)"),
        (["crash"], "was killed by signal 9"),
    ],
)
def test_the_program_in_between_keeps_how_kimi_ended(world, cli, end, reason):
    world.plans(kimi=[["complain", "said on the way"], end])
    out = cli("which port?", "--worker", "kimi")[1]
    assert out.startswith(f"NOT ANSWERED: kimi: {reason}: said on the way\n")


# Cases 1 and 2 need the real sandbox.

NETWORK_PROBE = """
import json, os, socket
from pathlib import Path
state = Path.home() / ".kimi-code"
plan = json.loads((state / "probe.json").read_text())
seen = {"certificates": 0, "keys": 0}
try:
    socket.create_connection(("127.0.0.1", plan["port"]), 2).close()
    seen["direct"] = "connected"
except OSError as error:
    seen["direct"] = type(error).__name__
seen["abstract"] = plan["abstract"] in Path("/proc/net/unix").read_text()
try:
    socket.getaddrinfo("api.kimi.ai", 443)
    seen["lookup"] = "found"
except OSError:
    seen["lookup"] = "failed"
for each in Path(".").rglob("*"):
    if each.is_file():
        data = each.read_bytes()
        seen["certificates"] += b"BEGIN CERTIFICATE" in data
        seen["keys"] += b"PRIVATE KEY-----" in data
(state / "seen.json").write_text(json.dumps(seen))
"""


@really
@pytest.mark.parametrize("closed", [True, False], ids=["its own network", "without it, to show the probe works"])
def test_a_program_in_kimis_place_has_a_network_of_its_own(world, cli, monkeypatch, closed):
    (world.home / ".npm-global/bin/bwrap").unlink()
    script(world.home / ".npm-global/bin/kimi", NETWORK_PROBE)
    if not closed:
        real = ask.kimi_box
        monkeypatch.setattr(ask, "kimi_box", lambda folder: [p for p in real(folder) if p != "--unshare-net"])
    name = f"ask-test-{os.getpid()}-{some(8)}"
    with socket.create_server(("127.0.0.1", 0)) as server, socket.socket(socket.AF_UNIX) as abstract:
        abstract.bind("\0" + name)
        abstract.listen()
        server.settimeout(0.2)
        (world.home / ".kimi-code/probe.json").write_text(json.dumps({"port": server.getsockname()[1], "abstract": name}))
        cli("which port?", "--worker", "kimi")
        seen = json.loads((world.home / ".kimi-code/seen.json").read_text())
        connected = 0
        with contextlib.suppress(TimeoutError):
            while True:
                server.accept()[0].close()
                connected += 1
    if closed:
        assert seen == {"direct": "ConnectionRefusedError", "abstract": False, "lookup": "failed", "certificates": 1, "keys": 0}
        assert connected == 0
    else:
        assert seen["direct"] == "connected" and seen["abstract"] and connected == 1


# A signal at any moment ends the ask and leaves nothing

START = """
import os, signal, subprocess, sys, threading
sys.path.insert(0, ROOT)
from pathlib import Path
from tools import ask, secret_text
secret_text.PROGRAM = Path(SCANNER)
ask.run_base = lambda: BASE
# As in a terminal, whatever the test run was started with.
signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGHUP, signal.SIG_DFL)


def send():
    signal.raise_signal(SIGNAL)


class TakenThenSignalled:
    '''The lock a wait with a time limit polls: the signal lands just as it is taken.'''

    def __init__(self):
        self.lock, self.sent = threading.Lock(), False

    def acquire(self, *args, **kwargs):
        taken = self.lock.acquire(*args, **kwargs)
        if taken and not self.sent:
            self.sent = True
            send()
        return taken

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.acquire()

    def __exit__(self, *_):
        self.release()


def before(owner, name):
    real = getattr(owner, name)

    def signalled(*args, **kwargs):
        send()
        return real(*args, **kwargs)

    setattr(owner, name, signalled)


if POINT == "as the wait takes its lock":
    class Popen(subprocess.Popen):
        def __init__(self, command, *args, **kwargs):
            super().__init__(command, *args, **kwargs)
            if "kimi" in command:
                self._waitpid_lock = TakenThenSignalled()

    subprocess.Popen = Popen
elif POINT == "before the worker starts":
    before(ask, "folder_map")
elif POINT == "as the worker's group is killed":
    before(ask, "kill_group")
elif POINT == "as the way out is left":
    before(ask.way_out.WayOut, "__exit__")
elif POINT == "as the folder is removed":
    before(ask.shutil, "rmtree")
ask.main(["which port?", "--worker", "kimi"])
sys.exit(99)
"""


def signalled(world, tmp_path, point, number=signal.SIGTERM, steps=()):
    """Run ``ask`` as a program, with a signal at that point. Returns the folder that held
    its run, once it has ended and nothing of it is left."""
    base = Path(tempfile.mkdtemp(prefix="s-", dir="/tmp"))
    world.plans(kimi=list(steps) or good(world))
    values = {"ROOT": str(ROOT), "SCANNER": str(world.scanner), "BASE": str(base), "SIGNAL": int(number), "POINT": point}
    start = tmp_path / "start.py"
    start.write_text("".join(f"{name} = {value!r}\n" for name, value in values.items()) + START)
    process = subprocess.Popen([sys.executable, str(start)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        _, err = process.communicate(timeout=20)
        assert process.returncode == 128 + number, err
        assert none_left(base), of_the_run(base)
        assert list(base.iterdir()) == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()
        shutil.rmtree(base)


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT], ids=["TERM", "HUP", "INT"])
def test_a_signal_as_the_wait_takes_its_lock_ends_the_ask(world, tmp_path, number):
    signalled(world, tmp_path, "as the wait takes its lock", number, [["spawn"], ["sleep", 60]])


@pytest.mark.parametrize(
    "point",
    ["before the worker starts", "as the worker's group is killed", "as the way out is left", "as the folder is removed"],
)
def test_a_signal_at_that_point_ends_the_ask(world, tmp_path, point):
    signalled(world, tmp_path, point)


def test_a_signal_while_the_certificate_is_made_ends_the_ask(world, tmp_path):
    openssl = world.home / ".npm-global/bin/openssl"
    openssl.write_text("#!/bin/sh\nkill -TERM $PPID\nexec /usr/bin/sleep 30\n")
    openssl.chmod(0o755)
    started = time.monotonic()
    signalled(world, tmp_path, "")
    assert time.monotonic() - started < 15


def test_an_interrupt_that_is_ignored_stays_ignored(world, cli, monkeypatch):
    heard = []
    monkeypatch.setattr(ask, "ask", lambda *a, **k: heard.append(signal.getsignal(signal.SIGINT)) or (0, ""))
    before = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        cli("which port?")
    finally:
        signal.signal(signal.SIGINT, before)
    assert heard == [signal.SIG_IGN]


def test_a_run_folder_that_cannot_be_made_is_not_one_to_remove(tmp_path, monkeypatch):
    monkeypatch.setattr(ask, "run_base", lambda: str(tmp_path / "absent"))
    monkeypatch.setattr(ask, "RUN_FOLDERS", set())
    with pytest.raises(FileNotFoundError):
        with ask.run_folder():
            pass
    assert ask.RUN_FOLDERS == set()


def test_a_worker_leads_a_session_of_its_own(tmp_path, monkeypatch):
    @contextlib.contextmanager
    def nothing(*_):
        yield ["/bin/true"], dict(os.environ), None, None

    led = []

    def finished(process, *_):
        led.append((os.getsid(process.pid) == process.pid, os.getpgid(process.pid) == process.pid))
        process.wait()
        return True

    monkeypatch.setitem(ask.COMMANDS, "nothing", nothing)
    monkeypatch.setattr(ask, "finished", finished)
    ask.attempt({"kind": "nothing"}, tmp_path, [], "", time.monotonic() + 5, 5)
    assert led == [(True, True)]
