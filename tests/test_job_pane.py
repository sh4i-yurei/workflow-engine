"""Public command behaviour for the job pane tool."""

import hashlib
import json
from datetime import datetime, timezone
from contextlib import redirect_stderr, redirect_stdout
import glob
import io
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid
import warnings

import pytest


FIXTURES = Path(__file__).parent / "fixtures" / "job_pane"


BWRAP = """#!/bin/sh
{ for word in "$@"; do printf '%s\\0' "$word"; done; printf '\\036\\0'; } >> "$FAKE_HERDR_DIR/boxes"
if [ -n "$FAKE_BWRAP_FAIL" ]; then echo "$FAKE_BWRAP_FAIL" >&2; exit 1; fi
while [ "$1" != -- ]; do shift; done
shift
exec "$@"
"""


def write_list(home, text):
    folder = home / ".config/openrig-seats"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "write-folders").write_text(text)


@pytest.fixture
def fake(tmp_path, monkeypatch):
    from tools import job_pane

    work = tmp_path / "work"
    work.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "herdr"
    wrapper.write_text(
        f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(FIXTURES / 'fake_herdr.py')!r}, run_name='__main__')\n"
    )
    wrapper.chmod(0o755)
    workspace = json.loads((FIXTURES / "workspace.json").read_text())
    team_tab = json.loads((FIXTURES / "tab.json").read_text())
    jobs_tab = {
        "tab_id": "wK:t6Y",
        "workspace_id": "wK",
        "label": "jobs",
        "number": 222,
        "pane_count": 3,
    }
    sample = json.loads((FIXTURES / "pane.json").read_text())["result"]["pane"]
    panes = []
    for pane_id, tab_id, rows, label in [
        ("wK:p2", "wK:t2", 16, "workflow-engine.owner"),
        ("wK:p4", "wK:t2", 16, "work-system.owner"),
        ("wK:p3", "wK:t2", 15, "openrig-team.owner"),
        ("wK:p5", "wK:t2", 15, "token-baseline-and-quick-wins.owner"),
        ("wK:pTK", "wK:t6Y", 16, "openrig-team: 14 reply vault-commit"),
        ("wK:pVQ", "wK:t6Y", 15, "work-system-owner: oq8 capture-fixtures"),
        ("wK:pTT", "wK:t6Y", 33, "workflow-engine-owner: verification vault-commit"),
    ]:
        pane = {
            **sample,
            "pane_id": pane_id,
            "tab_id": tab_id,
            "label": label,
            "scroll": {**sample["scroll"], "viewport_rows": rows},
        }
        panes.append(pane)
        (tmp_path / f"screen-{pane_id.replace(':', '-')}.txt").write_text(
            "📦[sh4i_yurei@dev scratchpad]$\n"
        )
    state = {
        "workspaces": [workspace],
        "tabs": [team_tab, jobs_tab],
        "panes": panes,
        "next": 0,
        "prompt_due": {},
        "prompted": {},
        "pids": {},
        "lost": [],
    }
    (tmp_path / "state.json").write_text(json.dumps(state))
    monkeypatch.setenv("FAKE_HERDR_DIR", str(tmp_path))
    monkeypatch.setenv("OPENRIG_SESSION_NAME", "work-system-owner@workflow-engine")
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    # A made-up home with its own list of writable folders, and a bwrap that only records
    # what it was asked for: CI may have none that can make namespaces.
    home = tmp_path / "home"
    (home / "listed").mkdir(parents=True)
    write_list(home, "~/listed\n")
    monkeypatch.setenv("HOME", str(home))
    stand_in = bin_dir / "bwrap"
    stand_in.write_text(BWRAP)
    stand_in.chmod(0o755)
    for key in list(os.environ):
        if key.startswith("FAKE_") and key != "FAKE_HERDR_DIR":
            monkeypatch.delenv(key, raising=False)
    # job-pane locks its own file. Each test locks a private copy, so tests running
    # side by side, as mutation workers do, never see each other's lock.
    lock = tmp_path / "job-pane"
    shutil.copyfile(job_pane.__file__, lock)
    monkeypatch.setattr(job_pane, "__file__", str(lock))
    monkeypatch.chdir(work)
    yield tmp_path
    for pid in json.loads((tmp_path / "state.json").read_text())["pids"].values():
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def state(fake):
    return json.loads((fake / "state.json").read_text())


def seed(fake, value):
    # In one step, as the stand-in does: a pane's shell may be reading it.
    new = fake / "state.seed"
    new.write_text(json.dumps(value))
    os.replace(new, fake / "state.json")


def marked(script, body):
    """Write body under a line unique to this run, so its private copy is told apart."""
    script.write_text(f"# {uuid.uuid4().hex}\n{body}")
    return script


def copies(script):
    """The /tmp/job-pane-* folders holding a copy of script, whoever else is running."""
    data = script.read_bytes()
    found = set()
    for folder in glob.glob("/tmp/job-pane-*"):
        try:
            if any(entry.read_bytes() == data for entry in Path(folder).iterdir()):
                found.add(folder)
        except OSError:
            continue
    return found


def calls(fake):
    path = fake / "calls"
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


def start(extra=(), command=("sleep", "30")):
    """Start a job. It stays until the test ends, because its pane closes with it."""
    from tools import job_pane

    return job_pane.main(["start", *extra, "oq8", "checks", "job.log", "--", *command])


def run_limited(command, timeout=8, extra=()):
    return main_limited(
        ["run", *extra, "oq8", "checks", "job.log", "--", *command], timeout
    )


def main_limited(args, timeout=8):
    from tools import job_pane

    stdout = io.StringIO()
    stderr = io.StringIO()
    result = {}

    def invoke():
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result["code"] = job_pane.main(args)

    thread = threading.Thread(target=invoke, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), f"job-pane {args[0]} exceeded the test deadline"
    return SimpleNamespace(
        returncode=result["code"], stdout=stdout.getvalue(), stderr=stderr.getvalue()
    )


def handle(capsys):
    output = capsys.readouterr()
    assert output.err == ""
    return json.loads(output.out)


def wait_limited(handle_value, timeout=8):
    result = subprocess.run(
        [sys.executable, "-m", "tools.job_pane", "wait", json.dumps(handle_value)],
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)},
        cwd=str(Path(__file__).parent.parent),
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_start_requires_a_seat(monkeypatch, capsys):
    from tools import job_pane

    monkeypatch.delenv("OPENRIG_SESSION_NAME", raising=False)
    assert job_pane.main(["start", "oq8", "checks", "job.log", "--", "true"]) == 2
    assert capsys.readouterr() == (
        "",
        "job-pane: no seat: set OPENRIG_SESSION_NAME or pass --seat <name>@<rig>\n",
    )


@pytest.mark.parametrize(
    "value", ["work-system-owner", "a@b@c", "@workflow-engine", "work-system-owner@"]
)
def test_start_rejects_bad_seat(monkeypatch, capsys, value):
    from tools import job_pane

    monkeypatch.setenv("OPENRIG_SESSION_NAME", value)
    assert job_pane.main(["start", "oq8", "checks", "job.log", "--", "true"]) == 2
    assert capsys.readouterr() == (
        "",
        f'job-pane: bad seat "{value}": expected <name>@<rig>\n',
    )


@pytest.mark.parametrize("verb", ["wait", "close"])
def test_handle_must_be_start_output(capsys, verb):
    from tools import job_pane

    assert job_pane.main([verb, json.dumps([])]) == 2
    assert capsys.readouterr() == (
        "",
        "job-pane: bad handle; expected the JSON line job-pane start printed\n",
    )


def test_live_layout_and_handle(fake, capsys, monkeypatch):
    from tools import job_pane

    monkeypatch.setenv("FAKE_LOCK_FILE", job_pane.__file__)
    assert start(["--agent", "codex"]) == 0
    result = handle(capsys)
    assert set(result) == {"pane_id", "token", "label", "log", "started_at", "agent"}
    assert result["label"] == "work-system-owner: oq8 checks"
    assert result["agent"] == "codex"
    assert len(result["token"]) == 12
    assert result["log"] == str(Path.cwd() / "job.log")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", result["started_at"])
    assert any(
        p["pane_id"] == result["pane_id"] and p["tab_id"] == "wK:t6Y"
        for p in state(fake)["panes"]
    )
    got = calls(fake)
    assert [call["args"][:2] for call in got] == [
        ["workspace", "list"],
        ["tab", "list"],
        ["pane", "list"],
        ["pane", "split"],
        ["pane", "rename"],
        ["pane", "wait-output"],
        ["pane", "report-agent"],
        ["pane", "run"],
    ]
    assert got[3]["args"] == [
        "pane",
        "split",
        "wK:pTT",
        "--direction",
        "down",
        "--ratio",
        "0.5",
        "--cwd",
        str(Path.cwd()),
        "--no-focus",
    ]
    assert [call["locked"] for call in got] == [
        False,
        True,
        True,
        True,
        True,
        False,
        False,
        False,
    ]
    assert got[5]["args"][-4:] == ["--regex", r"@dev [^]]*\]\$", "--timeout", "30000"]
    assert got[6]["args"] == [
        "pane",
        "report-agent",
        result["pane_id"],
        "--source",
        "work-system-owner",
        "--agent",
        "codex",
        "--state",
        "working",
    ]


@pytest.mark.parametrize(
    "command,expected,rc",
    [
        (("printf", "%s\\n", "a b", "$HOME", "it's"), "a b\n$HOME\nit's\n", 0),
        (("sh", "-c", "echo failing; exit 3"), "failing\n", 3),
    ],
)
def test_job_output_and_wait_from_new_process(fake, capsys, command, expected, rc):
    assert start(command=command) == 0
    result = handle(capsys)
    assert wait_limited(result) == {"outcome": "finished", "rc": rc}
    assert (
        Path(result["log"]).read_text()
        == expected + f"AGENT-EXIT-{result['token']} rc={rc}\n"
    )


def test_wait_timeout_keeps_pane(fake, capsys):
    from tools import job_pane

    assert start(command=("sleep", "30")) == 0
    result = handle(capsys)
    assert job_pane.main(["wait", "--timeout-seconds", "1", json.dumps(result)]) == 0
    assert json.loads(capsys.readouterr().out) == {"outcome": "timed_out"}
    assert any(p["pane_id"] == result["pane_id"] for p in state(fake)["panes"])


def test_close_own_pane_and_release_agent(fake, capsys):
    from tools import job_pane

    assert start(["--agent", "claude"], command=("sleep", "30")) == 0
    result = handle(capsys)
    assert job_pane.main(["close", json.dumps(result)]) == 0
    assert capsys.readouterr() == ("", "")
    assert not any(p["pane_id"] == result["pane_id"] for p in state(fake)["panes"])
    assert [call["args"][:2] for call in calls(fake)[-4:]] == [
        ["pane", "get"],
        ["pane", "report-agent"],
        ["pane", "release-agent"],
        ["pane", "close"],
    ]


@pytest.mark.parametrize("pane_id", ["wK:pTK", "wK:pVQ"])
def test_close_refuses_another_seat(fake, capsys, pane_id):
    from tools import job_pane

    result = {
        "pane_id": pane_id,
        "token": "ae3d183063e6",
        "label": "anything",
        "log": str(Path.cwd() / "job.log"),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": None,
    }
    args = ["close", json.dumps(result)]
    if pane_id == "wK:pVQ":
        args[1:1] = ["--seat", "work-system@workflow-engine"]
    assert job_pane.main(args) == 2
    assert "refused: pane" in capsys.readouterr().err
    assert any(p["pane_id"] == pane_id for p in state(fake)["panes"])


def test_hash_mismatch_refuses_before_herdr(fake, capsys):
    from tools import job_pane

    script = Path.cwd() / "apply.sh"
    script.write_text("echo something else\n")
    assert start(["--expect-sha256", "0" * 64], command=(str(script),)) == 3
    assert "no pane opened" in capsys.readouterr().err
    assert calls(fake) == []


def test_prompt_timeout_closes_pane(fake, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_PROMPT_DELAY", "never")
    monkeypatch.setenv("FAKE_TIME_SCALE", "0.01")
    assert start() == 1
    assert "no shell prompt" in capsys.readouterr().err
    assert len(state(fake)["panes"]) == 7
    assert calls(fake)[-1]["args"][:2] == ["pane", "close"]


def test_slow_prompt_keeps_command(fake, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_PROMPT_DELAY", "1.5")
    assert start(command=("echo", "ran")) == 0
    result = handle(capsys)
    assert wait_limited(result) == {"outcome": "finished", "rc": 0}
    assert (
        Path(result["log"]).read_text() == f"ran\nAGENT-EXIT-{result['token']} rc=0\n"
    )
    assert state(fake)["lost"] == []


def test_run_exits_with_job_status_and_closes(fake):
    completed = run_limited(["sh", "-c", "echo hi; exit 3"])
    assert completed.returncode == 3
    assert completed.stderr == ""
    lines = completed.stdout.splitlines()
    assert len(lines) == 2
    result = json.loads(lines[0])
    assert json.loads(lines[1]) == {"outcome": "finished", "rc": 3}
    assert Path(result["log"]).read_text() == f"hi\nAGENT-EXIT-{result['token']} rc=3\n"
    assert len(state(fake)["panes"]) == 7


@pytest.mark.parametrize(
    "label,rig",
    [
        ("HQ (Operator)", "hq"),
        ("Keepbreath.ing", "keepbreath-ing"),
        ("Workflow engine", "workflow-engine"),
        ("Tooling!", "tooling"),
    ],
)
def test_workspace_slug(fake, capsys, label, rig):
    value = state(fake)
    value["workspaces"] = [
        {"workspace_id": "wX", "label": "Something else"},
        {"workspace_id": "wY", "label": label},
    ]
    value["tabs"] = [
        {"tab_id": "wY:t1", "workspace_id": "wY", "label": "Jobs", "pane_count": 1}
    ]
    pane = value["panes"][0]
    pane.update(pane_id="wY:p1", tab_id="wY:t1", workspace_id="wY")
    value["panes"] = [pane]
    seed(fake, value)
    assert start(["--seat", f"owner@{rig}"]) == 0
    result = handle(capsys)
    assert (
        next(p for p in state(fake)["panes"] if p["pane_id"] == result["pane_id"])[
            "tab_id"
        ]
        == "wY:t1"
    )


@pytest.mark.parametrize(
    "rig,duplicate,error",
    [
        ("services", False, "no herdr workspace matches rig services"),
        ("workflow-engine", True, "2 herdr workspaces match rig workflow-engine"),
    ],
)
def test_workspace_refusal(fake, capsys, rig, duplicate, error):
    value = state(fake)
    if duplicate:
        value["workspaces"].append({"workspace_id": "wX", "label": "workflow-engine"})
    seed(fake, value)
    assert start(["--seat", f"owner@{rig}"]) == 2
    assert capsys.readouterr() == ("", f"job-pane: {error}\n")
    assert [call["args"][:2] for call in calls(fake)] == [["workspace", "list"]]


@pytest.mark.parametrize(
    "layout,expected_source,direction",
    [
        ([("Jobs", [16])], "wK:pA", "right"),
        ([("Jobs", [16, 20, 20])], "wK:pB", "down"),
        (
            [("Jobs 3", [10]), ("Jobs", [10, 10, 10, 10]), ("jobs 2", [10, 20])],
            "wK:pC2",
            "down",
        ),
    ],
)
def test_tab_choice_and_split(fake, capsys, layout, expected_source, direction):
    value = state(fake)
    value["tabs"] = [value["tabs"][0]]
    value["panes"] = [p for p in value["panes"] if p["tab_id"] == "wK:t2"]
    letters = iter("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
    for tab_index, (label, rows) in enumerate(layout):
        tab_id = f"wK:tJ{tab_index}"
        value["tabs"].append(
            {
                "tab_id": tab_id,
                "workspace_id": "wK",
                "label": label,
                "pane_count": len(rows),
                "number": 1,
            }
        )
        for row in rows:
            letter = next(letters)
            pane_id = f"wK:p{letter}"
            if expected_source == "wK:pC2" and label == "jobs 2":
                pane_id = f"wK:pC{len([p for p in value['panes'] if p['tab_id'] == tab_id]) + 1}"
            pane = {
                **value["panes"][0],
                "pane_id": pane_id,
                "tab_id": tab_id,
                "scroll": {"viewport_rows": row},
            }
            value["panes"].append(pane)
    seed(fake, value)
    assert start() == 0
    handle(capsys)
    split = next(
        call["args"] for call in calls(fake) if call["args"][:2] == ["pane", "split"]
    )
    assert split[2] == expected_source
    assert split[4] == direction


@pytest.mark.parametrize(
    "labels,expected",
    [
        ([], "Jobs"),
        (["Jobs", "Jobs 5"], "Jobs 6"),
        (["jobs"], "Jobs 2"),
    ],
)
def test_create_jobs_tab_when_full(fake, capsys, labels, expected):
    value = state(fake)
    value["tabs"] = [value["tabs"][0]]
    value["panes"] = [p for p in value["panes"] if p["tab_id"] == "wK:t2"]
    for index, label in enumerate(labels):
        tab_id = f"wK:tJ{index}"
        value["tabs"].append(
            {
                "tab_id": tab_id,
                "workspace_id": "wK",
                "label": label,
                "pane_count": 4,
                "number": 1,
            }
        )
        for n in range(4):
            value["panes"].append(
                {**value["panes"][0], "pane_id": f"wK:pJ{index}{n}", "tab_id": tab_id}
            )
    seed(fake, value)
    assert start() == 0
    handle(capsys)
    create = next(call for call in calls(fake) if call["args"][:2] == ["tab", "create"])
    assert create["args"][create["args"].index("--label") + 1] == expected


@pytest.mark.parametrize(
    "extra,log,error",
    [
        (["--cwd", "nowhere"], "job.log", "no folder"),
        ([], "gone/x.log", "no folder"),
    ],
)
def test_path_refusal_before_herdr(fake, capsys, extra, log, error):
    from tools import job_pane

    assert job_pane.main(["start", *extra, "oq8", "checks", log, "--", "true"]) == 2
    assert error in capsys.readouterr().err
    assert calls(fake) == []


def test_relative_paths_and_existing_log(fake, capsys):
    (Path.cwd() / "sub").mkdir()
    (Path.cwd() / "logs").mkdir()
    log = Path.cwd() / "logs" / "x.log"
    log.write_text("old line\n")
    from tools import job_pane

    assert (
        job_pane.main(
            ["start", "--cwd", "sub", "oq8", "checks", "logs/x.log", "--", "pwd"]
        )
        == 0
    )
    result = handle(capsys)
    assert result["log"] == str(log)
    assert wait_limited(result) == {"outcome": "finished", "rc": 0}
    assert (
        log.read_text() == f"{Path.cwd() / 'sub'}\nAGENT-EXIT-{result['token']} rc=0\n"
    )


@pytest.mark.parametrize("value", ["xyz", "f" * 63])
def test_bad_hash_input(fake, capsys, value):
    assert start(["--expect-sha256", value]) == 2
    assert "expected 64 hex digits" in capsys.readouterr().err
    assert calls(fake) == []


def test_hash_private_copy(fake, capsys):
    import hashlib

    script = Path.cwd() / "apply plan.sh"
    script.write_text("echo applying\nexit 4\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest().upper()
    assert start(["--expect-sha256", digest], command=(str(script),)) == 0
    result = handle(capsys)
    typed = next(
        call["args"][3] for call in calls(fake) if call["args"][:2] == ["pane", "run"]
    )
    assert str(script) not in typed
    assert "/bin/bash '/tmp/job-pane-" in typed
    assert wait_limited(result) == {"outcome": "finished", "rc": 4}
    assert (
        Path(result["log"]).read_text()
        == f"applying\nAGENT-EXIT-{result['token']} rc=4\n"
    )


@pytest.mark.parametrize(
    "pane_id,contents,expected",
    [
        ("wK:gone", "AGENT-EXIT-ae3d183063e6 rc=5\n", {"outcome": "finished", "rc": 5}),
        ("wK:gone", "output\n", {"outcome": "pane_gone"}),
        (
            "wK:gone",
            "AGENT-EXIT-ae3d183063e6 rc=5 trailing\n",
            {"outcome": "pane_gone"},
        ),
        ("wK:gone", "AGENT-EXIT-000000000000 rc=5\n", {"outcome": "pane_gone"}),
    ],
)
def test_missing_pane_uses_whole_token_line_in_log(
    fake, capsys, pane_id, contents, expected
):
    from tools import job_pane

    log = Path.cwd() / "job.log"
    log.write_text(contents)
    result = {
        "pane_id": pane_id,
        "token": "ae3d183063e6",
        "label": "work-system-owner: oq8 checks",
        "log": str(log),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": None,
    }
    assert job_pane.main(["wait", json.dumps(result)]) == 0
    assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.parametrize("verb", ["wait", "close"])
@pytest.mark.parametrize("value", ["not json", "[]", '{"pane_id": "x"}'])
def test_bad_handle_variants(fake, capsys, verb, value):
    from tools import job_pane

    assert job_pane.main([verb, value]) == 2
    assert "bad handle" in capsys.readouterr().err
    assert calls(fake) == []


@pytest.mark.parametrize("value", ["0", "1.5", "abc", "-1"])
def test_bad_timeout_uses_argparse(fake, value):
    from tools import job_pane

    with pytest.raises(SystemExit) as error:
        job_pane.main(["wait", "--timeout-seconds", value, "not json"])
    assert error.value.code == 2
    assert calls(fake) == []


@pytest.mark.parametrize("verb", ["wait", "close"])
@pytest.mark.parametrize("value", ["not json", "{}"])
def test_wait_close_reject_command_first(fake, capsys, verb, value):
    from tools import job_pane

    assert job_pane.main([verb, value, "--", "x"]) == 2
    assert capsys.readouterr().err == f"job-pane: {verb} takes no command\n"
    assert calls(fake) == []


@pytest.mark.parametrize(
    "words",
    [
        "workspace list",
        "tab list",
        "pane list",
        "pane split",
        "pane rename",
        "pane run",
        "pane wait-output",
    ],
)
def test_herdr_failures(fake, capsys, monkeypatch, words):
    monkeypatch.setenv("FAKE_FAIL", words)
    assert start() == 1
    assert capsys.readouterr() == (
        "",
        f"job-pane: herdr {words} failed: injected failure in {words}\n",
    )
    assert len(state(fake)["panes"]) == 7
    if words in ("pane rename", "pane run", "pane wait-output"):
        assert calls(fake)[-1]["args"][:2] == ["pane", "close"]


@pytest.mark.parametrize(
    "words", ["workspace list", "tab list", "pane list", "pane split"]
)
def test_herdr_shape_failures(fake, capsys, monkeypatch, words):
    monkeypatch.setenv("FAKE_SHAPE", words)
    assert start() == 1
    assert capsys.readouterr() == (
        "",
        f"job-pane: herdr {words} answered in a shape job-pane doesn't know\n",
    )


def test_plain_herdr_failure(fake, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "workspace list")
    monkeypatch.setenv("FAKE_FAIL_TEXT", "  plain failure  ")
    assert start() == 1
    assert (
        capsys.readouterr().err
        == "job-pane: herdr workspace list failed: plain failure\n"
    )


@pytest.mark.parametrize("words", ["pane rename,pane close", "pane run,pane close"])
def test_cleanup_failure_keeps_original_error(fake, capsys, monkeypatch, words):
    monkeypatch.setenv("FAKE_FAIL", words)
    assert start() == 1
    original = words.split(",")[0]
    assert (
        capsys.readouterr().err
        == f"job-pane: herdr {original} failed: injected failure in {original}\n"
    )
    assert calls(fake)[-1]["args"][:2] == ["pane", "close"]


def test_shape_text_and_missing_herdr(fake, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_SHAPE", "workspace list")
    for value in ("not json", ""):
        monkeypatch.setenv("FAKE_SHAPE_TEXT", value)
        assert start() == 1
        assert (
            capsys.readouterr().err
            == "job-pane: herdr workspace list answered in a shape job-pane doesn't know\n"
        )
    monkeypatch.delenv("FAKE_SHAPE")
    empty = tmp_path / "empty"
    empty.mkdir()
    # Only herdr is to be missing: the try of the job's limits needs these two.
    (empty / "bwrap").symlink_to(fake / "bin/bwrap")
    (empty / "true").symlink_to("/usr/bin/true")
    monkeypatch.setenv("PATH", str(empty))
    assert start() == 1
    assert capsys.readouterr().err == "job-pane: herdr not found on PATH\n"


@pytest.mark.parametrize(
    "key,value",
    [
        ("workspaces", {}),
        ("workspaces", [{"workspace_id": "wK", "label": 3}]),
        ("tabs", {}),
        ("tabs", [{"tab_id": "wK:t6Y", "label": "Jobs", "pane_count": "two"}]),
        ("panes", {}),
        ("workspaces", [{"workspace_id": "wK"}]),
        ("workspaces", [{"label": "Workflow engine"}]),
        ("tabs", [{"tab_id": "wK:t6Y", "pane_count": 1}]),
        ("tabs", [{"label": "Jobs", "pane_count": 1}]),
        ("tabs", [{"tab_id": "wK:t6Y", "label": "Jobs"}]),
        ("tabs", [{"tab_id": 6, "label": "Jobs", "pane_count": 1}]),
        ("panes", [{"pane_id": "wK:pTK"}]),
        ("panes", [{"tab_id": "wK:t6Y"}]),
        (
            "panes",
            [
                {"tab_id": "wK:t6Y", "pane_id": "wK:pTK"},
                {"tab_id": "wK:t6Y", "pane_id": "wK:pVQ"},
            ],
        ),
    ],
)
def test_malformed_herdr_records(fake, capsys, monkeypatch, key, value):
    words = {"workspaces": "workspace list", "tabs": "tab list", "panes": "pane list"}[
        key
    ]
    monkeypatch.setenv("FAKE_SHAPE", words)
    monkeypatch.setenv("FAKE_SHAPE_TEXT", json.dumps({"result": {key: value}}))
    assert start() == 1
    assert (
        capsys.readouterr().err
        == f"job-pane: herdr {words} answered in a shape job-pane doesn't know\n"
    )


def test_jobs_tab_without_panes(fake, capsys):
    value = state(fake)
    value["tabs"][1]["pane_count"] = 2
    value["panes"] = [p for p in value["panes"] if p["tab_id"] != "wK:t6Y"]
    seed(fake, value)
    assert start() == 1
    assert capsys.readouterr().err == "job-pane: tab wK:t6Y has no panes to split\n"


def test_no_command(fake, capsys):
    assert start(command=()) == 2
    assert capsys.readouterr().err == "job-pane: no command: put it after --\n"
    assert calls(fake) == []


def test_hash_bad_arity_and_missing_script(fake, capsys):
    digest = "0" * 64
    assert start(["--expect-sha256", digest], command=("one", "two")) == 2
    assert "takes exactly one script" in capsys.readouterr().err
    assert start(["--expect-sha256", digest], command=("missing.sh",)) == 2
    assert (
        capsys.readouterr().err == f"job-pane: no script {Path.cwd() / 'missing.sh'}\n"
    )
    assert calls(fake) == []


def test_hash_copy_removed_after_workspace_and_run_failures(fake, capsys, monkeypatch):
    import hashlib

    script = marked(Path.cwd() / "apply.sh", "echo applying\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    assert (
        start(
            ["--seat", "owner@services", "--expect-sha256", digest],
            command=(str(script),),
        )
        == 2
    )
    assert "no herdr workspace" in capsys.readouterr().err
    monkeypatch.setenv("FAKE_FAIL", "pane run")
    assert start(["--expect-sha256", digest], command=(str(script),)) == 1
    assert "pane run failed" in capsys.readouterr().err
    assert copies(script) == set()


def test_missing_log_and_multiple_lines(fake, capsys):
    from tools import job_pane

    value = {
        "pane_id": "wK:gone",
        "token": "ae3d183063e6",
        "label": "work-system-owner: oq8 checks",
        "log": str(Path.cwd() / "job.log"),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": None,
    }
    assert job_pane.main(["wait", json.dumps(value)]) == 0
    assert json.loads(capsys.readouterr().out) == {"outcome": "pane_gone"}
    Path(value["log"]).write_text(
        "AGENT-EXIT-ae3d183063e6 rc=5\nAGENT-EXIT-ae3d183063e6 rc=9\n"
    )
    assert job_pane.main(["wait", json.dumps(value)]) == 0
    assert json.loads(capsys.readouterr().out) == {"outcome": "finished", "rc": 5}


@pytest.mark.parametrize(
    "words,code",
    [
        ("pane report-agent", "pane_not_found"),
        ("pane release-agent", "pane_not_found"),
        ("pane close", "pane_not_found"),
        ("pane close", "fake_failure"),
    ],
)
def test_close_race_and_failure(fake, capsys, monkeypatch, words, code):
    from tools import job_pane

    assert start(["--agent", "claude"], command=("sleep", "30")) == 0
    result = handle(capsys)
    monkeypatch.setenv("FAKE_FAIL", words)
    monkeypatch.setenv("FAKE_FAIL_CODE", code)
    assert job_pane.main(["close", json.dumps(result)]) == (
        0 if code == "pane_not_found" else 1
    )
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == (
        ""
        if code == "pane_not_found"
        else "job-pane: herdr pane close failed: injected failure in pane close\n"
    )


def test_close_already_gone_and_get_failure(fake, capsys, monkeypatch):
    from tools import job_pane

    value = {
        "pane_id": "wK:gone",
        "token": "ae3d183063e6",
        "label": "work-system-owner: oq8 checks",
        "log": str(Path.cwd() / "job.log"),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": None,
    }
    assert job_pane.main(["close", json.dumps(value)]) == 0
    assert capsys.readouterr() == ("", "")
    value["pane_id"] = "wK:pVQ"
    monkeypatch.setenv("FAKE_FAIL", "pane get")
    assert job_pane.main(["close", json.dumps(value)]) == 1
    assert (
        capsys.readouterr().err
        == "job-pane: herdr pane get failed: injected failure in pane get\n"
    )


def test_invalid_agent_in_handle(fake, capsys):
    from tools import job_pane

    value = {
        "pane_id": "wK:pVQ",
        "token": "ae3d183063e6",
        "label": "work-system-owner: oq8 checks",
        "log": str(Path.cwd() / "job.log"),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": "gemini",
    }
    assert job_pane.main(["wait", json.dumps(value)]) == 2
    assert (
        capsys.readouterr().err
        == "job-pane: bad handle; expected the JSON line job-pane start printed\n"
    )


def test_wait_bad_shape(fake, capsys, monkeypatch):
    from tools import job_pane

    value = {
        "pane_id": "wK:pVQ",
        "token": "ae3d183063e6",
        "label": "work-system-owner: oq8 checks",
        "log": str(Path.cwd() / "job.log"),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": None,
    }
    monkeypatch.setenv("FAKE_SHAPE", "pane wait-output")
    monkeypatch.setenv("FAKE_SHAPE_TEXT", '{"result": {"matched_line": "no code"}}')
    assert job_pane.main(["wait", json.dumps(value)]) == 1
    assert (
        capsys.readouterr().err
        == "job-pane: herdr pane wait-output answered in a shape job-pane doesn't know\n"
    )


def test_run_reports_pane_gone(fake):
    output = run_limited(["sh", "-c", 'sleep 0.5; herdr pane close "$FAKE_PANE_ID"'])
    assert output.returncode == 1
    lines = output.stdout.splitlines()
    assert len(lines) == 2
    result = json.loads(lines[0])
    assert json.loads(lines[1]) == {"outcome": "pane_gone"}
    assert (
        output.stderr
        == f"job-pane: pane {result['pane_id']} closed before the job ended; no end line in {result['log']}\n"
    )


def test_module_entry_uses_sys_argv(fake):
    result = subprocess.run(
        [sys.executable, "-m", "tools.job_pane", "wait", "not json"],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)},
        cwd=str(Path(__file__).parent.parent),
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert (
        result.stderr
        == "job-pane: bad handle; expected the JSON line job-pane start printed\n"
    )


@pytest.mark.parametrize("label", [None, "missing"])
def test_close_refuses_unlabelled_pane(fake, capsys, label):
    from tools import job_pane

    value = state(fake)
    pane = value["panes"][5]
    if label is None:
        pane["label"] = None
    else:
        pane.pop("label")
    seed(fake, value)
    result = {
        "pane_id": pane["pane_id"],
        "token": "ae3d183063e6",
        "label": "work-system-owner: oq8 checks",
        "log": str(Path.cwd() / "job.log"),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": None,
    }
    assert job_pane.main(["close", json.dumps(result)]) == 2
    assert 'is labelled ""' in capsys.readouterr().err
    assert calls(fake)[-1]["args"][:2] == ["pane", "get"]


def test_tab_create_bad_shape(fake, capsys, monkeypatch):
    value = state(fake)
    value["tabs"] = [value["tabs"][0]]
    seed(fake, value)
    monkeypatch.setenv("FAKE_SHAPE", "tab create")
    assert start() == 1
    assert (
        capsys.readouterr().err
        == "job-pane: herdr tab create answered in a shape job-pane doesn't know\n"
    )


def test_two_starts_share_the_lock(fake, monkeypatch):
    from tools import job_pane

    monkeypatch.setenv("FAKE_LOCK_FILE", job_pane.__file__)
    monkeypatch.setenv("FAKE_LIST_DELAY", "0.5")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)}
    commands = [
        [
            sys.executable,
            job_pane.__file__,
            "start",
            "--cwd",
            str(Path.cwd()),
            "oq8",
            "checks",
            str(Path.cwd() / f"job{i}.log"),
            "--",
            "sleep",
            "30",
        ]
        for i in (1, 2)
    ]
    processes = [
        subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=str(Path(__file__).parent.parent),
        )
        for command in commands
    ]
    results = [process.communicate(timeout=8) for process in processes]
    assert all(process.returncode == 0 for process in processes), results
    value = state(fake)
    assert (
        next(tab for tab in value["tabs"] if tab["tab_id"] == "wK:t6Y")["pane_count"]
        == 4
    )
    assert len([tab for tab in value["tabs"] if tab["label"] == "Jobs 2"]) == 1


def test_run_close_failure_retains_outcome(fake, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "pane get")
    output = run_limited(["true"])
    assert output.returncode == 1
    assert len(output.stdout.splitlines()) == 2
    assert json.loads(output.stdout.splitlines()[1]) == {"outcome": "finished", "rc": 0}
    assert (
        output.stderr
        == "job-pane: herdr pane get failed: injected failure in pane get\n"
    )


def test_main_module_file_rejects_bad_handle(fake, capsys, monkeypatch):
    import runpy
    from tools import job_pane

    monkeypatch.setattr(sys, "argv", ["job-pane", "wait", "not json"])
    with pytest.raises(SystemExit) as error:
        # The fixture points __file__ at a private lock copy; run the module's own file.
        runpy.run_path(job_pane.__spec__.origin, run_name="__main__")
    assert error.value.code == 2
    assert capsys.readouterr() == (
        "",
        "job-pane: bad handle; expected the JSON line job-pane start printed\n",
    )


def test_start_without_separator_rejects_before_herdr(fake, capsys):
    from tools import job_pane

    assert job_pane.main(["start", "oq8", "checks", "job.log"]) == 2
    assert capsys.readouterr().err == "job-pane: no command: put it after --\n"
    assert calls(fake) == []


def test_close_requires_seat_before_herdr(fake, capsys, monkeypatch):
    from tools import job_pane

    value = {
        "pane_id": "wK:pVQ",
        "token": "ae3d183063e6",
        "label": "work-system-owner: oq8 checks",
        "log": str(Path.cwd() / "job.log"),
        "started_at": "2026-12-02T23:05:00Z",
        "agent": None,
    }
    monkeypatch.delenv("OPENRIG_SESSION_NAME", raising=False)
    assert job_pane.main(["close", json.dumps(value)]) == 2
    assert (
        capsys.readouterr().err
        == "job-pane: no seat: set OPENRIG_SESSION_NAME or pass --seat <name>@<rig>\n"
    )
    assert calls(fake) == []


def test_run_requires_seat_before_herdr(fake, capsys, monkeypatch):
    from tools import job_pane

    monkeypatch.delenv("OPENRIG_SESSION_NAME", raising=False)
    assert job_pane.main(["run", "oq8", "checks", "job.log", "--", "true"]) == 2
    assert (
        capsys.readouterr().err
        == "job-pane: no seat: set OPENRIG_SESSION_NAME or pass --seat <name>@<rig>\n"
    )
    assert calls(fake) == []


# ---- round 1 proof ----

SEEDED = {
    "pane_id": "wK:pVQ",
    "token": "ae3d183063e6",
    "label": "work-system-owner: oq8 checks",
    "log": "job.log",
    "started_at": "2026-12-02T23:05:00Z",
    "agent": None,
}
BAD_HANDLE = "job-pane: bad handle; expected the JSON line job-pane start printed\n"


def limited(args, timeout=8):
    from tools import job_pane

    stdout, stderr, result = io.StringIO(), io.StringIO(), {}

    def invoke():
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result["code"] = job_pane.main(args)

    thread = threading.Thread(target=invoke, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), "job-pane exceeded the test deadline"
    return SimpleNamespace(
        returncode=result["code"], stdout=stdout.getvalue(), stderr=stderr.getvalue()
    )


def seeded(**changes):
    value = {**SEEDED, "log": str(Path.cwd() / "job.log"), **changes}
    return {k: v for k, v in value.items() if v is not KeyError}


@pytest.mark.parametrize("verb", ["wait", "close"])
@pytest.mark.parametrize(
    "value",
    [
        lambda: "not json",
        lambda: "[]",
        lambda: json.dumps(seeded(token=KeyError)),
        lambda: json.dumps(seeded(pane_id=7)),
        lambda: json.dumps(seeded(agent="gemini")),
        lambda: json.dumps(seeded(pane_id="wK:gone", agent="gemini")),
    ],
)
def test_r1_a6_bad_handles(fake, verb, value):
    out = limited([verb, value()])
    assert (out.returncode, out.stdout, out.stderr) == (2, "", BAD_HANDLE)
    assert calls(fake) == []


@pytest.mark.parametrize("verb", ["wait", "close"])
def test_r1_codex_handle(fake, capsys, verb):
    assert start(["--agent", "codex"], command=("true",) if verb == "wait" else ("sleep", "30")) == 0
    result = handle(capsys)
    out = limited([verb, json.dumps(result)])
    assert out.returncode == 0, out.stderr
    if verb == "wait":
        assert json.loads(out.stdout) == {"outcome": "finished", "rc": 0}
    else:
        pane = result["pane_id"]
        assert [c["args"] for c in calls(fake)[-4:]] == [
            ["pane", "get", pane],
            ["pane", "report-agent", pane, "--source", "work-system-owner", "--agent", "codex", "--state", "idle"],
            ["pane", "release-agent", pane, "--source", "work-system-owner", "--agent", "codex"],
            ["pane", "close", pane],
        ]


@pytest.mark.parametrize(
    "contents",
    [
        b"AGENT-EXIT-ae3d183063e6 rc=5 \n",
        b"AGENT-EXIT-ae3d183063e6 rc=5X\n",
    ],
)
def test_r1_a4_log_lines(fake, contents):
    (Path.cwd() / "job.log").write_bytes(contents)
    out = limited(["wait", json.dumps(seeded(pane_id="wK:gone"))])
    assert (out.returncode, out.stderr) == (0, "")
    assert json.loads(out.stdout) == {"outcome": "pane_gone"}


def test_a_log_with_a_byte_that_is_not_utf8_still_gives_the_code(fake):
    (Path.cwd() / "job.log").write_bytes(b"\xff\nAGENT-EXIT-ae3d183063e6 rc=5\n")
    out = limited(["wait", json.dumps(seeded(pane_id="wK:gone"))])
    assert (out.returncode, out.stderr) == (0, "")
    assert json.loads(out.stdout) == {"outcome": "finished", "rc": 5}


def test_r1_a1_a2_wait_calls(fake, capsys):
    assert start(command=("sleep", "30")) == 0
    first = handle(capsys)
    assert limited(["wait", "--timeout-seconds", "1", json.dumps(first)]).returncode == 0
    regex = f"AGENT-EXIT-{first['token']} rc=[0-9]+"
    assert calls(fake)[-1]["args"] == [
        "pane", "wait-output", first["pane_id"], "--regex", regex,
        "--source", "recent-unwrapped", "--timeout", "1000",
    ]
    assert start(command=("true",)) == 0
    second = handle(capsys)
    out = limited(["wait", json.dumps(second)])
    assert json.loads(out.stdout) == {"outcome": "finished", "rc": 0}
    assert calls(fake)[-1]["args"] == [
        "pane", "wait-output", second["pane_id"], "--regex",
        f"AGENT-EXIT-{second['token']} rc=[0-9]+", "--source", "recent-unwrapped",
    ]


def test_r1_a10_wait_default_shape(fake, monkeypatch):
    monkeypatch.setenv("FAKE_SHAPE", "pane wait-output")
    out = limited(["wait", json.dumps(seeded())])
    assert (out.returncode, out.stdout, out.stderr) == (
        1, "", "job-pane: herdr pane wait-output answered in a shape job-pane doesn't know\n"
    )


def test_r1_c1_close_calls(fake, capsys):
    assert start(["--agent", "claude"], command=("sleep", "30")) == 0
    result = handle(capsys)
    pane = result["pane_id"]
    out = limited(["close", json.dumps(result)])
    assert (out.returncode, out.stdout, out.stderr) == (0, "", "")
    assert [c["args"] for c in calls(fake)[-4:]] == [
        ["pane", "get", pane],
        ["pane", "report-agent", pane, "--source", "work-system-owner", "--agent", "claude", "--state", "idle"],
        ["pane", "release-agent", pane, "--source", "work-system-owner", "--agent", "claude"],
        ["pane", "close", pane],
    ]


def test_r1_close_get_shape(fake, monkeypatch):
    monkeypatch.setenv("FAKE_SHAPE", "pane get")
    out = limited(["close", json.dumps(seeded())])
    assert (out.returncode, out.stdout, out.stderr) == (
        1, "", "job-pane: herdr pane get answered in a shape job-pane doesn't know\n"
    )
    assert ["pane", "close"] not in [c["args"][:2] for c in calls(fake)]


def test_r1_s2_empty_seat(fake, monkeypatch):
    monkeypatch.setenv("OPENRIG_SESSION_NAME", "")
    out = limited(["start", "oq8", "checks", "job.log", "--", "true"])
    assert (out.returncode, out.stdout, out.stderr) == (
        2, "", "job-pane: no seat: set OPENRIG_SESSION_NAME or pass --seat <name>@<rig>\n"
    )
    assert calls(fake) == []


@pytest.mark.parametrize("through", ["env", "flag"])
@pytest.mark.parametrize(
    "value", ["work-system-owner", "a@b@c", "@workflow-engine", "work-system-owner@"]
)
def test_r1_s3_bad_seat(fake, monkeypatch, through, value):
    extra = []
    if through == "env":
        monkeypatch.setenv("OPENRIG_SESSION_NAME", value)
    else:
        extra = ["--seat", value]
    out = limited(["start", *extra, "oq8", "checks", "job.log", "--", "true"])
    assert (out.returncode, out.stdout, out.stderr) == (
        2, "", f'job-pane: bad seat "{value}": expected <name>@<rig>\n'
    )
    assert calls(fake) == []


def test_r1_s5_close_bad_seat(fake):
    out = limited(["close", "--seat", "a@b@c", json.dumps(seeded())])
    assert (out.returncode, out.stdout, out.stderr) == (
        2, "", 'job-pane: bad seat "a@b@c": expected <name>@<rig>\n'
    )
    assert calls(fake) == []


def test_r1_s4_seat_flag(fake, capsys):
    value = state(fake)
    value["workspaces"].append({**value["workspaces"][0], "workspace_id": "wP", "label": "Platform"})
    value["tabs"].append({"tab_id": "wP:t1", "workspace_id": "wP", "label": "Jobs", "number": 1, "pane_count": 1})
    pane = {**value["panes"][0], "pane_id": "wP:p1", "tab_id": "wP:t1", "workspace_id": "wP", "label": "x"}
    pane["scroll"] = {**pane["scroll"], "viewport_rows": 30}
    value["panes"].append(pane)
    seed(fake, value)
    from tools import job_pane

    assert job_pane.main(["start", "--seat", "backups-owner@platform", "oq8", "restore", "job.log", "--", "sleep", "30"]) == 0
    result = handle(capsys)
    assert result["label"] == "backups-owner: oq8 restore"
    new = next(p for p in state(fake)["panes"] if p["pane_id"] == result["pane_id"])
    assert (new["tab_id"], new["label"]) == ("wP:t1", "backups-owner: oq8 restore")
    split = next(c["args"] for c in calls(fake) if c["args"][:2] == ["pane", "split"])
    assert split == ["pane", "split", "wP:p1", "--direction", "right", "--ratio", "0.5", "--cwd", str(Path.cwd()), "--no-focus"]


def test_r1_t5_full_tabs(fake, capsys, monkeypatch):
    from tools import job_pane

    monkeypatch.setenv("FAKE_LOCK_FILE", job_pane.__file__)
    (Path.cwd() / "d").mkdir()
    d = str(Path.cwd() / "d")
    value = state(fake)
    value["tabs"] = [value["tabs"][0]]
    value["panes"] = [p for p in value["panes"] if p["tab_id"] == "wK:t2"]
    for index, label in enumerate(["Jobs", "Jobs 5"]):
        tab_id = f"wK:tJ{index}"
        value["tabs"].append({"tab_id": tab_id, "workspace_id": "wK", "label": label, "pane_count": 4, "number": 1})
        for n in range(4):
            value["panes"].append({**value["panes"][0], "pane_id": f"wK:pJ{index}{n}", "tab_id": tab_id})
    seed(fake, value)
    assert job_pane.main(["start", "--cwd", d, "oq8", "checks", "job.log", "--", "sleep", "30"]) == 0
    result = handle(capsys)
    got = calls(fake)
    assert ["pane", "split"] not in [c["args"][:2] for c in got]
    create = next(c for c in got if c["args"][:2] == ["tab", "create"])
    assert create["args"] == ["tab", "create", "--workspace", "wK", "--label", "Jobs 6", "--cwd", d, "--no-focus"]
    assert create["locked"] is True
    after = state(fake)
    new_tab = next(t for t in after["tabs"] if t["label"] == "Jobs 6")
    new = next(p for p in after["panes"] if p["pane_id"] == result["pane_id"])
    assert (new["tab_id"], new["label"]) == (new_tab["tab_id"], "work-system-owner: oq8 checks")


def test_r1_p2_no_prompt_line(fake, monkeypatch):
    monkeypatch.setenv("FAKE_PROMPT_DELAY", "never")
    monkeypatch.setenv("FAKE_TIME_SCALE", "0.01")
    out = limited(["start", "oq8", "checks", "job.log", "--", "true"])
    assert (out.returncode, out.stdout, out.stderr) == (
        1, "", "job-pane: no shell prompt in pane wK:pNEW1 after 30 seconds; pane closed\n"
    )
    assert len(state(fake)["panes"]) == 7
    assert ["pane", "run"] not in [c["args"][:2] for c in calls(fake)]


def test_r1_j3_start_returns_quickly(fake):
    out = limited(["start", "oq8", "checks", "job.log", "--", "sleep", "30"], timeout=10)
    assert out.returncode == 0
    result = json.loads(out.stdout)
    timed = limited(["wait", "--timeout-seconds", "1", json.dumps(result)])
    assert json.loads(timed.stdout) == {"outcome": "timed_out"}
    assert any(p["pane_id"] == result["pane_id"] for p in state(fake)["panes"])


def test_r1_j4_no_agent(fake, capsys):
    (Path.cwd() / "d").mkdir()
    from tools import job_pane

    assert job_pane.main(["start", "--cwd", "d", "oq8", "builder", "job.log", "--", "true"]) == 0
    result = handle(capsys)
    assert result["agent"] is None
    assert result["label"] == "work-system-owner: oq8 builder"
    assert ["pane", "report-agent"] not in [c["args"][:2] for c in calls(fake)]


def test_r1_h1_private_folder_lifetime(fake, capsys):
    folder = Path.cwd() / "plan dir"
    folder.mkdir()
    script = folder / "apply plan.sh"
    marked(script, "sleep 1\necho applying\nexit 4\n")
    import hashlib

    digest = hashlib.sha256(script.read_bytes()).hexdigest().upper()
    from tools import job_pane

    assert job_pane.main(["start", "--expect-sha256", digest, "oq8", "checks", "job.log", "--", str(script)]) == 0
    result = handle(capsys)
    assert len(copies(script)) == 1
    typed = next(c["args"][3] for c in calls(fake) if c["args"][:2] == ["pane", "run"])
    assert str(script) not in typed
    out = limited(["wait", json.dumps(result)])
    assert json.loads(out.stdout) == {"outcome": "finished", "rc": 4}
    assert copies(script) == set()


def test_r2_private_copy_in_tmp_and_read_only(fake, capsys, monkeypatch, tmp_path):
    import hashlib
    import stat
    import tempfile

    caller_tmp = tmp_path / "caller-tmp"
    caller_tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(caller_tmp))
    script = marked(Path.cwd() / "apply.sh", "sleep 1\necho applying\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    from tools import job_pane

    assert job_pane.main(["start", "--expect-sha256", digest, "oq8", "checks", "job.log", "--", str(script)]) == 0
    result = handle(capsys)
    (folder,) = copies(script)
    assert list(caller_tmp.iterdir()) == []
    assert stat.S_IMODE((Path(folder) / "apply.sh").stat().st_mode) == 0o400
    out = limited(["wait", json.dumps(result)])
    assert json.loads(out.stdout) == {"outcome": "finished", "rc": 0}
    assert copies(script) == set()


def test_r1_h2_refusal_line(fake):
    import hashlib

    script = marked(Path.cwd() / "apply.sh", "echo one\n")
    old = hashlib.sha256(script.read_bytes()).hexdigest()
    marked(script, "echo two\n")
    new = hashlib.sha256(script.read_bytes()).hexdigest()
    out = limited(["start", "--expect-sha256", old, "oq8", "checks", "job.log", "--", str(script)])
    assert (out.returncode, out.stdout, out.stderr) == (
        3, "", f"job-pane: refused: {script} has sha256 {new}, expected {old}; no pane opened\n"
    )
    assert copies(script) == set()
    assert calls(fake) == []


def test_r1_whole_refusal_lines(fake):
    c = Path.cwd()
    cases = [
        (["start", "--cwd", "nowhere", "oq8", "checks", "job.log", "--", "true"], 2, f"job-pane: no folder {c}/nowhere\n"),
        (["start", "oq8", "checks", "gone/x.log", "--", "true"], 2, f"job-pane: no folder {c}/gone for the log {c}/gone/x.log\n"),
        (["start", "--expect-sha256", "xyz", "oq8", "checks", "job.log", "--", "true"], 2, 'job-pane: bad sha256 "xyz": expected 64 hex digits\n'),
        (["start", "--expect-sha256", "0" * 64, "oq8", "checks", "job.log", "--", "one", "two"], 2, "job-pane: --expect-sha256 takes exactly one script after --\n"),
    ]
    for args, code, line in cases:
        out = limited(args)
        assert (out.returncode, out.stdout, out.stderr) == (code, "", line)
    assert calls(fake) == []


@pytest.mark.parametrize(
    "pane_id,seat,label,name",
    [
        ("wK:pVQ", "work-system@workflow-engine", "work-system-owner: oq8 capture-fixtures", "work-system"),
        ("wK:pTK", None, "openrig-team: 14 reply vault-commit", "work-system-owner"),
    ],
)
def test_r1_c3_whole_line(fake, pane_id, seat, label, name):
    extra = ["--seat", seat] if seat else []
    out = limited(["close", *extra, json.dumps(seeded(pane_id=pane_id))])
    assert (out.returncode, out.stdout, out.stderr) == (
        2, "", f'job-pane: refused: pane {pane_id} is labelled "{label}", not one of {name}\'s\n'
    )
    assert ["pane", "close"] not in [c["args"][:2] for c in calls(fake)]


def test_r1_h4_h5_whole_lines(fake, monkeypatch):
    import hashlib

    script = marked(Path.cwd() / "apply.sh", "echo applying\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    out = limited(["start", "--seat", "owner@services", "--expect-sha256", digest, "oq8", "checks", "job.log", "--", str(script)])
    assert (out.returncode, out.stdout, out.stderr) == (2, "", "job-pane: no herdr workspace matches rig services\n")
    monkeypatch.setenv("FAKE_FAIL", "pane run")
    out = limited(["start", "--expect-sha256", digest, "oq8", "checks", "job.log", "--", str(script)])
    assert (out.returncode, out.stdout, out.stderr) == (1, "", "job-pane: herdr pane run failed: injected failure in pane run\n")
    assert copies(script) == set()


def test_r1_a8_wait_herdr_failure(fake, monkeypatch):
    monkeypatch.setenv("FAKE_FAIL", "pane wait-output")
    out = limited(["wait", json.dumps(seeded())])
    assert (out.returncode, out.stdout, out.stderr) == (
        1, "", "job-pane: herdr pane wait-output failed: injected failure in pane wait-output\n"
    )


@pytest.mark.parametrize("words,code", [("pane split", "pane_not_found"), ("pane run", "timeout")])
def test_r1_f9_codes_are_plain_failures(fake, monkeypatch, words, code):
    monkeypatch.setenv("FAKE_FAIL", words)
    monkeypatch.setenv("FAKE_FAIL_CODE", code)
    out = limited(["start", "oq8", "checks", "job.log", "--", "true"])
    assert (out.returncode, out.stdout, out.stderr) == (
        1, "", f"job-pane: herdr {words} failed: injected failure in {words}\n"
    )


def test_r1_f8_cleanup_failure(fake, monkeypatch):
    from tools import job_pane

    monkeypatch.setenv("FAKE_LOCK_FILE", job_pane.__file__)
    monkeypatch.setenv("FAKE_FAIL", "pane rename,pane close")
    out = limited(["start", "oq8", "checks", "job.log", "--", "true"])
    assert (out.returncode, out.stdout, out.stderr) == (
        1, "", "job-pane: herdr pane rename failed: injected failure in pane rename\n"
    )
    assert len(state(fake)["panes"]) == 8
    last = calls(fake)[-1]
    assert last["args"][:2] == ["pane", "close"] and last["locked"] is True


def test_r2_prompt_wait_answer_shape(fake, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SHAPE", "pane wait-output")
    monkeypatch.setenv("FAKE_SHAPE_TEXT", "not json")
    assert start() == 1
    assert capsys.readouterr() == (
        "",
        "job-pane: herdr pane wait-output answered in a shape job-pane doesn't know\n",
    )
    assert calls(fake)[-1]["args"][:2] == ["pane", "close"]
    assert len(state(fake)["panes"]) == 7


def test_r2_tied_jobs_tabs_keep_herdr_order(fake, capsys):
    value = state(fake)
    value["tabs"].insert(
        1,
        {"tab_id": "wK:tZ", "workspace_id": "wK", "label": "Jobs 1", "number": 9, "pane_count": 1},
    )
    value["panes"].append({**value["panes"][0], "pane_id": "wK:pZ", "tab_id": "wK:tZ", "label": "x"})
    seed(fake, value)
    assert start() == 0
    result = handle(capsys)
    new = next(p for p in state(fake)["panes"] if p["pane_id"] == result["pane_id"])
    assert new["tab_id"] == "wK:tZ"


def test_r2_herdr_never_reads_the_callers_input(fake, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_READ_STDIN", "1")
    read_end, write_end = os.pipe()
    os.write(write_end, b"caller input\n")
    os.close(write_end)
    saved = os.dup(0)
    os.dup2(read_end, 0)
    os.close(read_end)
    try:
        assert start() == 0
    finally:
        os.dup2(saved, 0)
        os.close(saved)
    handle(capsys)
    assert {c["stdin"] for c in calls(fake)} == {""}


def test_r2_start_time_is_utc(fake, capsys):
    import time
    from datetime import datetime, timezone

    saved = os.environ.get("TZ")
    os.environ["TZ"] = "EST+5"
    time.tzset()
    try:
        before = datetime.now(timezone.utc).replace(microsecond=0)
        assert start() == 0
        after = datetime.now(timezone.utc)
    finally:
        if saved is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = saved
        time.tzset()
    started = datetime.strptime(handle(capsys)["started_at"], "%Y-%m-%dT%H:%M:%SZ")
    assert before <= started.replace(tzinfo=timezone.utc) <= after


@pytest.mark.parametrize("value", ["0", "soon"])
def test_r2_wait_timeout_must_be_positive(capsys, monkeypatch, value):
    from tools import job_pane

    monkeypatch.setenv("PYTHON_COLORS", "0")
    with pytest.raises(SystemExit) as error:
        job_pane.main(["wait", "--timeout-seconds", value, "{}"])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""


def test_r2_verb_required(capsys, monkeypatch):
    from tools import job_pane

    monkeypatch.setenv("PYTHON_COLORS", "0")
    with pytest.raises(SystemExit) as error:
        job_pane.main([])
    assert error.value.code == 2
    assert capsys.readouterr().err.endswith(
        "job-pane: error: the following arguments are required: verb\n"
    )


def test_r2_agent_must_be_known(fake, capsys, monkeypatch):
    monkeypatch.setenv("PYTHON_COLORS", "0")
    with pytest.raises(SystemExit) as error:
        start(["--agent", "gpt"])
    assert error.value.code == 2
    assert "job-pane start: error: argument --agent: invalid choice: 'gpt'" in capsys.readouterr().err
    assert calls(fake) == []


def test_r2_main_reads_sys_argv(monkeypatch, capsys):
    from tools import job_pane

    monkeypatch.setattr(sys, "argv", ["job-pane", "wait", "not json"])
    assert job_pane.main() == 2
    assert capsys.readouterr() == (
        "",
        "job-pane: bad handle; expected the JSON line job-pane start printed\n",
    )


def test_r2_run_closes_as_the_named_seat(fake):
    # A log that can't take the end line keeps the pane, so that run has to close it.
    # tee and the job start at the same moment, so the job waits until the log is there.
    logged = "echo started; until [ -s job.log ]; do sleep 0.01; done"
    keeps = ["sh", "-c", f"{logged}; rm job.log; mkdir job.log"]
    out = run_limited(keeps, extra=["--seat", "other-owner@workflow-engine"])
    assert (out.returncode, out.stderr) == (0, "")
    assert calls(fake)[-1]["args"][:2] == ["pane", "close"]
    assert len(state(fake)["panes"]) == 7


# Panes herdr could not restore after a reboot carry restore_error and no scroll field.
RESTORED = {
    "agent_status": "unknown",
    "cwd": "/tmp/claude-1000/x/scratchpad/mclone (deleted)",
    "focused": False,
    "label": "work-system-owner: oq8 stress",
    "pane_id": "wK:pXD",
    "restore_error": "Saved directory is unavailable. Restore the directory and restart this session.",
    "revision": 0,
    "tab_id": "wK:t60",
    "terminal_id": "term_661c1d860e58216",
    "workspace_id": "wK",
}


def restored(pane_id, label):
    return {**RESTORED, "pane_id": pane_id, "label": label}


def layout(fake, tabs):
    value = state(fake)
    value["tabs"] = [value["tabs"][0]]
    team = [p for p in value["panes"] if p["tab_id"] == "wK:t2"]
    value["panes"] = list(team)
    for index, (label, panes) in enumerate(tabs):
        tab_id = f"wK:t6{index}"
        value["tabs"].append({"tab_id": tab_id, "workspace_id": "wK", "label": label,
                              "pane_count": len(panes), "number": 1})
        for pane in panes:
            if pane == "live":
                pane = {**team[0], "pane_id": f"wK:pL{index}", "label": "x: live",
                        "scroll": {"max_offset_from_bottom": 0, "offset_from_bottom": 0, "viewport_rows": 11}}
            elif pane == "bare":
                pane = {k: v for k, v in team[0].items() if k != "scroll"}
                pane.update(pane_id=f"wK:pB{index}")
            value["panes"].append({**pane, "tab_id": tab_id})
    seed(fake, value)


def split_source(fake):
    found = [c["args"] for c in calls(fake) if c["args"][:2] == ["pane", "split"]]
    return found[0] if found else None


def created(fake):
    found = [c["args"] for c in calls(fake) if c["args"][:2] == ["tab", "create"]]
    return found[0][found[0].index("--label") + 1] if found else None


def closed(fake):
    return [c["args"][2] for c in calls(fake) if c["args"][:2] == ["pane", "close"]]


def test_restored_case1_live_beside_restored(fake, capsys):
    layout(fake, [("Jobs", ["live", restored("wK:pXD", "work-system-owner: oq8 stress")])])
    assert start() == 0
    handle(capsys)
    assert split_source(fake)[2] == "wK:pL0"
    assert closed(fake) == []


def test_restored_case2_two_restored(fake, capsys):
    layout(fake, [("Jobs", [restored("wK:pXD", "work-system-owner: oq8 stress"),
                            restored("wK:pWW", "work-system-owner: oq8 mutation repro")])])
    assert start() == 0
    handle(capsys)
    assert split_source(fake) is None
    assert created(fake) == "Jobs 2"
    assert closed(fake) == []


def test_restored_case3_one_restored_alone(fake, capsys):
    layout(fake, [("Jobs", [restored("wK:pXD", "work-system-owner: oq8 stress")])])
    assert start() == 0
    handle(capsys)
    assert split_source(fake) is None
    assert created(fake) == "Jobs 2"


def test_restored_case4_next_tab_with_room(fake, capsys):
    layout(fake, [("Jobs", [restored("wK:pXD", "a: b c")]), ("Jobs 2", ["live"])])
    assert start() == 0
    handle(capsys)
    assert split_source(fake)[2] == "wK:pL1"
    assert created(fake) is None


def test_restored_case5_bare_pane_still_refused(fake, capsys):
    layout(fake, [("Jobs", ["live", "bare"])])
    assert start() != 0
    assert "herdr pane list answered in a shape job-pane doesn't know" in capsys.readouterr().err
    assert split_source(fake) is None and created(fake) is None


def test_restored_case6_restored_counts_toward_four(fake, capsys):
    layout(fake, [("Jobs", ["live", "live", "live", restored("wK:pXD", "a: b c")])])
    assert start() == 0
    handle(capsys)
    assert split_source(fake) is None
    assert created(fake) == "Jobs 2"


def test_restored_live_pane_without_row_count_is_refused(fake, capsys):
    layout(fake, [("Jobs", ["live", "live"])])
    value = state(fake)
    value["panes"][-1]["scroll"] = {}
    seed(fake, value)
    assert start() != 0
    assert capsys.readouterr().err == (
        "job-pane: herdr pane list answered in a shape job-pane doesn't know\n"
    )
    assert split_source(fake) is None and created(fake) is None


def test_restored_live_pane_without_id_is_refused(fake, capsys):
    layout(fake, [("Jobs", ["live", "live"])])
    value = state(fake)
    for pane in value["panes"]:
        if pane["tab_id"] == "wK:t60":
            del pane["pane_id"]
    seed(fake, value)
    assert start() != 0
    assert capsys.readouterr().err == (
        "job-pane: herdr pane list answered in a shape job-pane doesn't know\n"
    )
    assert split_source(fake) is None and created(fake) is None


# Seat identity: a plain job acts as the seat that started it (Work system decision 29).
# A real herdr pane starts with no OPENRIG_ variable. The fake herdr inherits the test's
# environment, so each test rewrites its wrapper to drop every OPENRIG_ variable first:
# what the job then sees is only what job-pane passed it.

SEAT = "work-system-owner@workflow-engine"
NODE = "work-system.owner@workflow-engine"
TOKEN = "hooktoken-6f1d2c9a7b"
PRINT = [
    sys.executable,
    "-c",
    "import os, json; print(json.dumps({k: v for k, v in os.environ.items() if k.startswith('OPENRIG_')}))",
]


@pytest.fixture
def pane_env(fake, monkeypatch):
    wrapper = fake / "bin" / "herdr"
    wrapper.write_text(
        f"#!{sys.executable}\nimport os, runpy\n"
        "for key in [k for k in os.environ if k.startswith('OPENRIG_')]:\n"
        "    del os.environ[key]\n"
        f"runpy.run_path({str(FIXTURES / 'fake_herdr.py')!r}, run_name='__main__')\n"
    )
    monkeypatch.setenv("OPENRIG_SESSION_NAME", SEAT)
    monkeypatch.delenv("OPENRIG_NODE_ID", raising=False)
    monkeypatch.delenv("OPENRIG_ACTIVITY_HOOK_TOKEN", raising=False)
    return fake


def seen(fake):
    first = (fake / "work" / "job.log").read_text().splitlines()[0]
    return json.loads(first)


def typed_lines(fake):
    return [c["args"][3] for c in calls(fake) if c["args"][:2] == ["pane", "run"]]


def test_case1_plain_job_gets_both(pane_env, monkeypatch):
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    assert run_limited(PRINT).returncode == 0
    assert seen(pane_env) == {"OPENRIG_SESSION_NAME": SEAT, "OPENRIG_NODE_ID": NODE}


def test_case2_unset_node_id_is_not_passed(pane_env):
    assert run_limited(PRINT).returncode == 0
    assert seen(pane_env) == {"OPENRIG_SESSION_NAME": SEAT}


def test_case3_agent_job_gets_neither(pane_env, monkeypatch):
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    assert run_limited(PRINT, extra=["--agent", "claude"]).returncode == 0
    assert seen(pane_env) == {}


def test_case4_other_seat_gets_neither(pane_env, monkeypatch):
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    assert (
        run_limited(PRINT, extra=["--seat", "other-owner@workflow-engine"]).returncode
        == 0
    )
    assert seen(pane_env) == {}


def test_case5_token_never_passed_or_typed(pane_env, monkeypatch):
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    monkeypatch.setenv("OPENRIG_ACTIVITY_HOOK_TOKEN", TOKEN)
    monkeypatch.setenv("OPENRIG_HOME", "/home/x/.openrig")
    assert run_limited(PRINT).returncode == 0
    assert seen(pane_env) == {"OPENRIG_SESSION_NAME": SEAT, "OPENRIG_NODE_ID": NODE}
    assert all(TOKEN not in line for line in typed_lines(pane_env))


def test_case6_values_reach_the_job_exactly(pane_env, monkeypatch):
    odd = "-n node 'one' \"two\" $(touch pwned) ; `touch pwned2` back\\slash !bang é   spaced"
    monkeypatch.setenv("OPENRIG_NODE_ID", odd)
    assert run_limited(PRINT).returncode == 0
    assert seen(pane_env)["OPENRIG_NODE_ID"] == odd
    assert not list((pane_env / "work").glob("pwned*"))


def test_case7_checked_script_job_gets_both(pane_env, monkeypatch):
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    script = pane_env / "work" / "print.sh"
    script.write_text(shlex.join(PRINT) + "\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    assert run_limited([str(script)], extra=["--expect-sha256", digest]).returncode == 0
    assert seen(pane_env) == {"OPENRIG_SESSION_NAME": SEAT, "OPENRIG_NODE_ID": NODE}


def test_case8_seat_flag_without_own_seat_gets_neither(pane_env, monkeypatch):
    monkeypatch.delenv("OPENRIG_SESSION_NAME")
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    assert run_limited(PRINT, extra=["--seat", SEAT]).returncode == 0
    assert seen(pane_env) == {}


def test_case9_seat_flag_naming_own_seat_gets_both(pane_env, monkeypatch):
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    assert run_limited(PRINT, extra=["--seat", SEAT]).returncode == 0
    assert seen(pane_env) == {"OPENRIG_SESSION_NAME": SEAT, "OPENRIG_NODE_ID": NODE}


def test_case10_empty_node_id_is_not_passed(pane_env, monkeypatch):
    monkeypatch.setenv("OPENRIG_NODE_ID", "")
    assert run_limited(PRINT).returncode == 0
    assert seen(pane_env) == {"OPENRIG_SESSION_NAME": SEAT}


def test_case11_close_refuses_handle_without_agent(pane_env, capsys):
    # Issue #48: a handle missing the agent key is a bad handle, refused like any other.
    from tools import job_pane

    assert start() == 0
    value = handle(capsys)
    del value["agent"]
    assert job_pane.main(["close", json.dumps(value)]) == 2
    assert capsys.readouterr() == (
        "",
        "job-pane: bad handle; expected the JSON line job-pane start printed\n",
    )
    assert [c for c in calls(pane_env) if c["args"][:2] == ["pane", "close"]] == []


def test_case11b_wait_refuses_handle_without_agent(pane_env, capsys):
    # Issue #48 belongs in _handle, so wait refuses the handle too, before any herdr call.
    from tools import job_pane

    assert start() == 0
    value = handle(capsys)
    del value["agent"]
    before = len(calls(pane_env))
    assert job_pane.main(["wait", "--timeout-seconds", "3", json.dumps(value)]) == 2
    assert capsys.readouterr() == (
        "",
        "job-pane: bad handle; expected the JSON line job-pane start printed\n",
    )
    assert len(calls(pane_env)) == before


def test_case11c_handle_with_null_agent_is_still_accepted(pane_env, capsys):
    # Handles printed today carry "agent": null; they stay good handles.
    from tools import job_pane

    assert start() == 0
    value = handle(capsys)
    assert value["agent"] is None
    assert job_pane.main(["wait", "--timeout-seconds", "3", json.dumps(value)]) == 0


def test_case12_same_name_other_rig_gets_neither(pane_env, monkeypatch):
    # A seat with the same name in another rig is another seat: compare whole addresses.
    current = state(pane_env)
    current["workspaces"][0]["label"] = "Other rig"
    seed(pane_env, current)
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    other = "work-system-owner@other-rig"
    assert run_limited(PRINT, extra=["--seat", other]).returncode == 0
    assert seen(pane_env) == {}


@pytest.mark.parametrize(
    "bad", ["node\x03x", "node\x1b[0m", "node\nx", "node\x7f", "node\x85"]
)
def test_case13_control_character_is_refused(pane_env, monkeypatch, bad):
    # Typed into a live pane, a control character is a key press, not text.
    monkeypatch.setenv("OPENRIG_NODE_ID", bad)
    result = run_limited(PRINT)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == (
        "job-pane: OPENRIG_NODE_ID holds a control character; "
        "refusing to type it into a pane\n"
    )
    assert calls(pane_env) == []


def test_case13c_control_character_in_session_name_is_refused(pane_env, monkeypatch):
    # The seat's shape check lets a control character through; the same refusal applies.
    monkeypatch.setenv("OPENRIG_SESSION_NAME", "work-system-own\x03er@workflow-engine")
    result = run_limited(PRINT)
    assert result.returncode == 2
    assert result.stderr == (
        "job-pane: OPENRIG_SESSION_NAME holds a control character; "
        "refusing to type it into a pane\n"
    )
    assert calls(pane_env) == []


def test_case13b_control_character_not_passed_is_not_refused(pane_env, monkeypatch):
    # An --agent job passes neither variable, so a bad node id doesn't stop it.
    monkeypatch.setenv("OPENRIG_NODE_ID", "node\x03x")
    assert run_limited(PRINT, extra=["--agent", "claude"]).returncode == 0
    assert seen(pane_env) == {}


ENV_KEYS = [
    sys.executable,
    "-c",
    "import os, json; print(json.dumps(sorted(os.environ)))",
]


def test_case14_no_other_variable_is_passed(pane_env, monkeypatch):
    # The job's whole environment differs from an --agent job's by the two names only.
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    assert run_limited(ENV_KEYS, extra=["--agent", "claude"]).returncode == 0
    without = set(seen(pane_env))
    assert run_limited(ENV_KEYS).returncode == 0
    with_identity = set(seen(pane_env))
    assert with_identity - without == {"OPENRIG_SESSION_NAME", "OPENRIG_NODE_ID"}
    assert without - with_identity == set()


def test_case15_start_passes_both(pane_env, monkeypatch, capsys):
    monkeypatch.setenv("OPENRIG_NODE_ID", NODE)
    assert start(command=PRINT) == 0
    assert wait_limited(handle(capsys)) == {"outcome": "finished", "rc": 0}
    assert seen(pane_env) == {"OPENRIG_SESSION_NAME": SEAT, "OPENRIG_NODE_ID": NODE}


def test_case13d_control_character_for_other_seat_is_not_refused(pane_env, monkeypatch):
    # A job for another seat passes neither variable, so a bad node id doesn't stop it.
    monkeypatch.setenv("OPENRIG_NODE_ID", "node\x03x")
    assert (
        run_limited(PRINT, extra=["--seat", "other-owner@workflow-engine"]).returncode
        == 0
    )
    assert seen(pane_env) == {}


# A pane that closes itself


def is_open(fake, result):
    return any(pane["pane_id"] == result["pane_id"] for pane in state(fake)["panes"])


def closes(fake, result, seconds=8):
    """Say whether the pane goes away by itself."""
    until = time.monotonic() + seconds
    while is_open(fake, result):
        if time.monotonic() > until:
            return False
        time.sleep(0.05)
    return True


@pytest.mark.parametrize("rc", [0, 3, 143])
def test_a_pane_nobody_waits_for_closes_when_its_job_ends(fake, capsys, rc):
    assert start(command=("sh", "-c", f"echo out; exit {rc}")) == 0
    result = handle(capsys)
    assert closes(fake, result)
    assert Path(result["log"]).read_text() == (
        f"out\nAGENT-EXIT-{result['token']} rc={rc}\n"
    )


def test_a_pane_closes_when_the_command_that_waits_for_it_was_killed(fake):
    go_on = fake / "go-on"
    waits = f"until [ -e {go_on} ]; do sleep 0.05; done"
    # Without -u the handle would only come through the pipe when the job has ended.
    command = [sys.executable, "-u", "-m", "tools.job_pane", "run"]
    command += ["--cwd", str(Path.cwd()), "oq8", "checks"]
    # mutmut's code in the program needs the repository root as its folder.
    running = subprocess.Popen(
        [*command, str(fake / "job.log"), "--", "sh", "-c", waits],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)},
        cwd=str(Path(__file__).parent.parent),
    )
    result = json.loads(running.stdout.readline())
    running.kill()
    running.wait()
    assert is_open(fake, result)
    go_on.touch()
    assert closes(fake, result)


def test_wait_and_close_work_after_the_pane_closed_itself(fake, capsys):
    from tools import job_pane

    assert start(["--agent", "claude"], command=("sh", "-c", "exit 4")) == 0
    result = handle(capsys)
    assert closes(fake, result)
    assert job_pane.main(["wait", json.dumps(result)]) == 0
    assert json.loads(capsys.readouterr().out) == {"outcome": "finished", "rc": 4}
    assert job_pane.main(["close", json.dumps(result)]) == 0
    assert capsys.readouterr() == ("", "")


def test_a_pane_stays_when_its_log_cannot_take_the_end_line(fake, capsys):
    logs = fake / "logs"
    logs.mkdir()
    from tools import job_pane

    log = str(logs / "job.log")
    logged = f"echo started; until [ -s {log} ]; do sleep 0.01; done"
    gone = ("sh", "-c", f"{logged}; rm -rf {logs}; exit 5")
    assert job_pane.main(["start", "oq8", "checks", log, "--", *gone]) == 0
    result = handle(capsys)
    assert wait_limited(result) == {"outcome": "finished", "rc": 5}
    assert not closes(fake, result, seconds=1)


def test_a_checked_script_leaves_neither_pane_nor_copy(fake, capsys):
    script = marked(fake / "apply.sh", "echo applying\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    assert start(["--expect-sha256", digest], command=(str(script),)) == 0
    result = handle(capsys)
    assert closes(fake, result)
    assert copies(script) == set()


def test_only_its_own_pane_closes(fake, capsys):
    before = [pane["pane_id"] for pane in state(fake)["panes"]]
    assert start(command=("true",)) == 0
    assert closes(fake, handle(capsys))
    assert [pane["pane_id"] for pane in state(fake)["panes"]] == before


@pytest.mark.parametrize(
    "printed", ["out", r"caf\351\n"], ids=["no final newline", "a byte that is not UTF-8"]
)
def test_wait_reads_the_code_of_a_closed_pane_whatever_the_job_printed(
    fake, capsys, printed
):
    from tools import job_pane

    assert start(command=("sh", "-c", f"printf '{printed}'; exit 4")) == 0
    result = handle(capsys)
    assert closes(fake, result)
    assert job_pane.main(["wait", json.dumps(result)]) == 0
    assert json.loads(capsys.readouterr().out) == {"outcome": "finished", "rc": 4}


@pytest.mark.parametrize("pane", ["still open", "closed"])
def test_wait_takes_the_number_after_its_own_end_line(fake, capsys, pane):
    # A log that can't take the end line keeps the pane. /dev/full fails only after tee has
    # shown the line, so nothing comes between the job's last words and it.
    logged = "echo started; until [ -s job.log ]; do sleep 0.01; done; "
    keeps = f"{logged}ln -sf /dev/full job.log; " if pane == "still open" else ""
    assert start(command=("sh", "-c", f"{keeps}printf rc=9; exit 4")) == 0
    result = handle(capsys)
    if pane == "closed":
        assert closes(fake, result)
    waited = main_limited(["wait", json.dumps(result)])
    assert waited.returncode == 0
    assert json.loads(waited.stdout) == {"outcome": "finished", "rc": 4}
    assert is_open(fake, result) is (pane == "still open")


# Slice 04: a job writes only in its seat's folders. The cases are those of the slice's table,
# named by their number. Each runs with the stand-in bwrap, which shows what was asked for.
# Those that need a refusal run with the real one too, where it can make namespaces.


def real_bwrap():
    path = "/usr/bin/bwrap"
    return os.path.exists(path) and subprocess.run(
        [path, "--unshare-all", "--ro-bind", "/", "/", "--bind", "/tmp", "/tmp", "true"], capture_output=True
    ).returncode == 0


needs_bwrap = pytest.mark.skipif(not real_bwrap(), reason="needs a bwrap that can make namespaces")


# A bwrap that can make namespaces may still not do all that a case needs: Ubuntu's AppArmor
# profile, as on CI's runner, lets no bwrap run inside one. So these try what the case does.


def nests():
    """Whether a job inside the limits can start a bwrap of its own."""
    bwrap = shutil.which("bwrap")
    inner = [bwrap, "--ro-bind", "/", "/", "true"]
    return subprocess.run([bwrap, *box(), *inner], capture_output=True).returncode == 0


def dies_with_parent():
    """Whether a command inside the limits ends when the shell that started bwrap is killed.
    An AppArmor profile that changes on exec can clear the signal that does it."""
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        mark = Path(folder) / "pid"
        inner = ["sh", "-c", f"echo $$ > {mark}; exec sleep 30"]
        # The second command keeps the shell from becoming bwrap.
        shell = subprocess.Popen(["bash", "-c", f"{shlex.join([shutil.which('bwrap'), *box(), *inner])}; true"])
        deadline = time.monotonic() + 10
        while not (mark.exists() and mark.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int(mark.read_text())
        shell.kill()
        shell.wait()
        deadline = time.monotonic() + 5
        while running(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        if not running(pid):
            return True
        os.kill(pid, signal.SIGKILL)
        return False


def asked(fake):
    """The arguments of each bwrap that ran, in order."""
    path = fake / "boxes"
    if not path.exists():
        return []
    return [each.split("\0")[:-1] for each in path.read_text().split("\x1e\0") if each]


def box(folders=(), kept=()):
    """The whole list of mounts of one job, in order."""
    run = f"/run/user/{os.getuid()}"
    words = ["--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc", "--bind", "/tmp", "/tmp", "--bind-try", run, run]
    for folder in folders:
        words += ["--bind", str(folder), str(folder)]
    for file in kept:
        words += ["--ro-bind", str(file), str(file)]
    return [*words, "--die-with-parent", "--"]


def job(command, extra=(), log="job.log", timeout=30):
    """Run a job to its end: job-pane's answer, and the job's log without the end line."""
    done = main_limited(["run", *extra, "oq8", "checks", log, "--", *command], timeout)
    path = Path(log)
    said = path.read_text() if path.exists() else ""
    return done, re.sub(r"AGENT-EXIT-\w+ rc=\d+\n", "", said)


@pytest.fixture
def real(fake, monkeypatch):
    """The real bwrap, and a made-up home outside /tmp, which the limits leave writable."""
    (fake / "bin" / "bwrap").unlink()
    home = Path(tempfile.mkdtemp(prefix="job-pane-home-", dir="/var/tmp")).resolve()
    (home / "listed").mkdir()
    write_list(home, "~/listed\n")
    monkeypatch.setenv("HOME", str(home))
    yield home
    shutil.rmtree(home)


def touch(*paths):
    """A job that tries to write each path and says how it went."""
    tries = "".join(f"touch {shlex.quote(str(path))} 2>&1 && echo wrote; " for path in paths)
    return ("sh", "-c", tries + "true")


def refused(said):
    return said.count("Read-only file system")


def limit_log(home):
    folder = home / ".openrig/state/job-limits"
    lines = [line for path in sorted(folder.glob("*.jsonl")) for line in path.read_text().splitlines()]
    return [json.loads(line) for line in lines]


def entry(line, **expected):
    """Check every field of a line of the limits' log."""
    line = dict(line)
    when = datetime.fromisoformat(line.pop("time"))
    assert abs((datetime.now(timezone.utc) - when).total_seconds()) < 60
    assert line == {"seat": "work-system-owner@workflow-engine", "item": "oq8", "job": "checks", "reason": None, "folders": [], **expected}


def label_of(done):
    return json.loads(done.stdout.splitlines()[0])["label"]


def test_j1_a_job_is_asked_into_the_listed_folders(fake):
    home = fake / "home"
    done, _ = job(("true",))
    assert done.returncode == 0 and done.stderr == ""
    mounts = box([home / "listed"])
    assert asked(fake) == [[*mounts, "true"], [*mounts, "true"]]
    assert label_of(done) == "work-system-owner: oq8 checks"
    assert limit_log(home) == []


@needs_bwrap
def test_j1_and_j13_a_job_writes_where_it_may_and_nowhere_else(real):
    (real / "repository").mkdir()
    may = [real / "listed/a", Path(f"/tmp/job-pane-j1-{uuid.uuid4().hex}")]
    may_not = [real / "in-home", real / "repository/b"]
    try:
        done, said = job(touch(*may, *may_not))
        assert done.returncode == 0, done.stderr
        assert said.count("wrote") == 2 and refused(said) == 2
        assert all(path.exists() for path in may) and not any(path.exists() for path in may_not)
        # j13: the whole of what the job runs is inside.
        _, said = job(("bash", "-c", f"cd /; touch {real}/x"), log="j13.log")
        assert refused(said) == 1 and not (real / "x").exists()
    finally:
        may[1].unlink(missing_ok=True)


@pytest.mark.parametrize("command,code", [(("true",), 0), (("sh", "-c", "exit 7"), 7), (("sh", "-c", "kill -TERM $$"), 143)])
@pytest.mark.parametrize("sandbox", ["stand-in", pytest.param("real", marks=needs_bwrap)])
def test_j2_the_end_line_and_the_exit_code_are_as_without_limits(fake, request, sandbox, command, code):
    if sandbox == "real":
        request.getfixturevalue("real")
    done, _ = job(command)
    assert done.returncode == code, done.stderr
    # A shell may first say that its job was terminated, with limits and without.
    assert re.search(rf"(\A|\n)AGENT-EXIT-\w+ rc={code}\n\Z", Path("job.log").read_text())


J3 = "# comment\n# limits: off\n\n~/listed\n~/x\n~/with a space\n~/missing\n"


def test_j3_comments_blanks_and_missing_folders_are_passed_over(fake):
    home = fake / "home"
    (home / "x").mkdir()
    (home / "with a space").mkdir()
    write_list(home, J3)
    done, _ = job(("true",))
    assert done.returncode == 0, done.stderr
    assert asked(fake)[-1] == [*box([home / "listed", home / "x", home / "with a space"]), "true"]
    assert "limits off" not in label_of(done)


@needs_bwrap
def test_j3_a_folder_with_a_space_in_its_path_is_writable(real):
    (real / "x").mkdir()
    (real / "with a space").mkdir()
    write_list(real, J3)
    done, said = job(touch(real / "with a space/a", real / "x/a", real / "in-home"))
    assert done.returncode == 0, done.stderr
    assert said.count("wrote") == 2 and refused(said) == 1


def test_j4_and_j22_write_adds_folders_to_one_job(fake):
    home = fake / "home"
    (home / "one").mkdir()
    (home / "two").mkdir()
    done, _ = job(("true",), ["--write", str(home / "one")])
    assert label_of(done) == "work-system-owner: oq8 checks [+1 folder]"
    assert asked(fake)[-1] == [*box([home / "listed", home / "one"]), "true"]
    done, _ = job(("true",), ["--write", str(home / "one"), "--write", str(home / "two")])
    assert label_of(done) == "work-system-owner: oq8 checks [+2 folders]"
    assert asked(fake)[-1] == [*box([home / "listed", home / "one", home / "two"]), "true"]
    first, second = limit_log(home)
    entry(first, limits="more", folders=[str(home / "one")])
    entry(second, limits="more", folders=[str(home / "one"), str(home / "two")])


@pytest.fixture
def kept(fake, request):
    """A made-up home whose list keeps one file read-only in a listed folder."""
    home = request.getfixturevalue("real") if request.param == "real" else fake / "home"
    (home / "settings").mkdir()
    (home / "settings/kept.json").write_text("as it was\n")
    write_list(home, "!~/settings/kept.json\n~/listed\n~/settings\n")
    return home


SANDBOXES = ["stand-in", pytest.param("real", marks=needs_bwrap)]


@pytest.mark.parametrize("kept", ["stand-in"], indirect=True)
def test_j4_and_j14_a_kept_file_is_mounted_last(fake, kept):
    done, _ = job(("true",), ["--write", str(kept / "settings")])
    assert done.returncode == 0, done.stderr
    folders = [kept / "listed", kept / "settings", kept / "settings"]
    assert asked(fake)[-1] == [*box(folders, [kept / "settings/kept.json"]), "true"]


@pytest.mark.parametrize("kept", SANDBOXES, indirect=True)
@pytest.mark.parametrize("how", ["name", "link"])
def test_j4_and_j23_write_of_a_kept_file_is_refused(fake, capsys, kept, how):
    target = kept / "settings/kept.json"
    if how == "link":
        target = kept / "a-link"
        target.symlink_to(kept / "settings/kept.json")
    assert start(["--write", str(target)]) == 2
    assert "is kept read-only" in capsys.readouterr().err
    assert calls(fake) == []


@needs_bwrap
@pytest.mark.parametrize("kept", ["real"], indirect=True)
def test_j14_a_kept_file_stays_whatever_the_job_tries(fake, kept):
    file = kept / "settings/kept.json"
    tries = (
        f"echo changed > {file}; touch {kept}/settings/new && mv {kept}/settings/new {file}; rm -f {file}; "
        f"touch {kept}/settings/beside && echo wrote"
    )
    done, said = job(("sh", "-c", tries), ["--write", str(kept / "settings")])
    assert done.returncode == 0, done.stderr
    assert file.read_text() == "as it was\n"
    assert "wrote" in said and (kept / "settings/beside").exists()
    assert len([line for line in said.splitlines() if "Read-only file system" in line or "busy" in line]) == 3, said


def test_j4_and_j23_write_needs_a_folder_that_exists(fake, capsys):
    assert start(["--write", str(fake / "home/none")]) == 2
    assert capsys.readouterr().err == f"job-pane: --write {fake}/home/none: no such folder\n"
    assert calls(fake) == []


@pytest.mark.parametrize("value", ["/", "~", "{above}", "{link}"])
def test_j23_write_of_the_home_folder_or_above_it_is_refused(fake, capsys, value):
    (fake / "to-home").symlink_to(fake / "home")
    value = value.format(above=fake, link=fake / "to-home")
    assert start(["--write", value]) == 2
    assert "would be no limit at all" in capsys.readouterr().err
    assert calls(fake) == []


def test_j23_a_relative_folder_counts_from_the_jobs_folder(fake):
    (Path.cwd() / "sub/more").mkdir(parents=True)
    done, _ = job(("true",), ["--cwd", "sub", "--write", "more"])
    assert done.returncode == 0, done.stderr
    assert asked(fake)[-1] == [*box([fake / "home/listed", Path.cwd() / "sub/more"]), "true"]


def test_j23_write_and_no_limits_together_are_refused(fake, capsys):
    assert start(["--write", str(fake / "home/listed"), "--no-limits", "why"]) == 2
    assert capsys.readouterr().err == "job-pane: --write and --no-limits can't go together\n"
    assert calls(fake) == []


@pytest.mark.parametrize("reason", ["", " "])
def test_j5_no_limits_needs_a_reason(fake, capsys, reason):
    assert start(["--no-limits", reason]) == 2
    assert capsys.readouterr().err == "job-pane: --no-limits needs a reason\n"
    assert calls(fake) == []


def typed_command(fake):
    [line] = typed_lines(fake)
    return line


def as_today(line, body):
    """The typed line is the one without limits, to the letter."""
    log = shlex.quote(str(Path.cwd() / "job.log"))
    token = re.search(r"AGENT-EXIT-(\w+)", line)[1]
    assert line == f'{{ OPENRIG_SESSION_NAME=work-system-owner@workflow-engine {body}; }} 2>&1 | tee {log}; echo "AGENT-EXIT-{token} rc=${{PIPESTATUS[0]}}" | tee -a {log} && exit'


def test_j5_no_limits_runs_without_bwrap_labelled_and_logged(fake, monkeypatch):
    monkeypatch.delenv("OPENRIG_NODE_ID", raising=False)
    done, _ = job(("true",), ["--no-limits", "an installation"])
    assert done.returncode == 0, done.stderr
    assert asked(fake) == []
    as_today(typed_command(fake), "true")
    assert label_of(done) == "work-system-owner: oq8 checks [no limits]"
    [line] = limit_log(fake / "home")
    entry(line, limits="none", reason="an installation")


@pytest.mark.parametrize("broken", ["missing", "a relative line"])
def test_j18_no_limits_works_without_a_good_list(fake, broken):
    path = fake / "home/.config/openrig-seats/write-folders"
    if broken == "missing":
        path.unlink()
    else:
        path.write_text("relative\n")
    done, _ = job(("true",), ["--no-limits", "the list is broken"])
    assert done.returncode == 0 and done.stderr == ""


def nothing_started(fake, capsys, code=1):
    assert start() == code
    err = capsys.readouterr().err
    assert calls(fake) == []
    assert "--no-limits" in err
    return err


@pytest.mark.parametrize("fault", ["missing", "unreadable", "not text"])
def test_j6_a_list_that_cannot_be_read_starts_nothing(fake, capsys, fault):
    path = fake / "home/.config/openrig-seats/write-folders"
    path.unlink()
    if fault == "unreadable":
        path.mkdir()
    if fault == "not text":
        path.write_bytes(b"\xff\n")
    assert str(path) in nothing_started(fake, capsys)


def test_j6_a_missing_bwrap_starts_nothing(fake, capsys, monkeypatch):
    (fake / "bin/bwrap").unlink()
    monkeypatch.setenv("PATH", str(fake / "bin"))
    assert "bwrap not found" in nothing_started(fake, capsys)


def test_j6_a_mount_that_fails_starts_nothing_and_says_why(fake, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_BWRAP_FAIL", "bwrap: Can't mkdir /x: Permission denied")
    assert "bwrap: Can't mkdir /x: Permission denied" in nothing_started(fake, capsys)
    # The try had the job's own mounts.
    assert asked(fake) == [[*box([fake / "home/listed"]), "true"]]


@pytest.mark.parametrize("options", [[], ["--write", "more"]], ids=["plain", "with --write"])
def test_j7_the_switch_off_runs_the_job_as_today(fake, monkeypatch, options):
    monkeypatch.delenv("OPENRIG_NODE_ID", raising=False)
    (Path.cwd() / "more").mkdir()
    write_list(fake / "home", "limits: off\n~/listed\n")
    done, _ = job(("true",), options)
    assert done.returncode == 0 and done.stderr == ""
    assert asked(fake) == []
    as_today(typed_command(fake), "true")
    assert label_of(done) == "work-system-owner: oq8 checks [limits off]"
    [line] = limit_log(fake / "home")
    entry(line, limits="off", folders=[str(Path.cwd() / "more")] if options else [])


def test_j11_the_switch_is_the_first_line_and_nothing_else(fake, capsys):
    home = fake / "home"
    write_list(home, "limits: off\n~/listed\n")
    done, _ = job(("true",))
    assert "limits off" in label_of(done) and asked(fake) == []
    write_list(home, "~/listed\n")
    done, _ = job(("true",))
    assert "[" not in label_of(done) and len(asked(fake)) == 2
    (home / ".config/openrig-seats/write-folders").unlink()
    assert start() == 1
    write_list(home, "~/listed\nlimits: off\n")
    assert start() == 1
    assert "line 2: limits: off" in capsys.readouterr().err


@pytest.mark.parametrize("sandbox", SANDBOXES)
def test_j8_a_checked_script_runs_as_its_private_copy_inside_the_limits(fake, request, sandbox):
    home = request.getfixturevalue("real") if sandbox == "real" else fake / "home"
    script = marked(Path.cwd() / "apply.sh", f"touch {home}/listed/ran && echo applied\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    done, said = job((str(script),), ["--expect-sha256", digest])
    assert done.returncode == 0, done.stderr
    assert said == "applied\n" and copies(script) == set()
    if sandbox == "stand-in":
        assert asked(fake)[-1][:-1] == [*box([home / "listed"]), "/bin/bash"]
        assert asked(fake)[-1][-1].startswith("/tmp/job-pane-")


def test_j25_a_refused_start_leaves_no_private_copy(fake, capsys, monkeypatch):
    script = marked(Path.cwd() / "apply.sh", "true\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    monkeypatch.setenv("FAKE_BWRAP_FAIL", "bwrap: no")
    assert start(["--expect-sha256", digest], command=(str(script),)) == 1
    assert copies(script) == set() and calls(fake) == []


@pytest.mark.parametrize("sandbox", SANDBOXES)
def test_j9_a_link_out_of_a_listed_folder_is_no_way_out(fake, request, sandbox):
    home = request.getfixturevalue("real") if sandbox == "real" else fake / "home"
    (home / "unlisted").mkdir()
    (home / "listed/out").symlink_to(home / "unlisted")
    done, said = job(touch(home / "listed/out/a"))
    assert done.returncode == 0, done.stderr
    if sandbox == "real":
        assert refused(said) == 1 and not (home / "unlisted/a").exists()
    else:
        assert asked(fake)[-1][:-3] == box([home / "listed"])


@pytest.mark.parametrize("sandbox", SANDBOXES)
def test_j10_a_job_can_start_bwrap_and_reach_other_programs(fake, request, sandbox):
    if sandbox == "real":
        request.getfixturevalue("real")
        if not nests():
            pytest.skip("this bwrap lets no bwrap run inside it")
    tool = fake / "bin/rig"
    tool.write_text("#!/bin/sh\necho a row\n")
    tool.chmod(0o755)
    inner = "bwrap --ro-bind / / -- echo inner" if sandbox == "real" else "echo inner"
    done, said = job(("sh", "-c", f"{inner} && rig queue && herdr workspace list >/dev/null && echo herdr"))
    assert done.returncode == 0, said
    assert said == "inner\na row\nherdr\n"


@pytest.mark.parametrize("sandbox", SANDBOXES)
def test_j15_the_log_is_written_outside_the_limits(fake, request, sandbox):
    home = request.getfixturevalue("real") if sandbox == "real" else fake / "home"
    (home / "repository").mkdir()
    for folder in (home, home / "repository"):
        log = folder / "job.log"
        done, said = job(("sh", "-c", f"echo said; touch {folder}/beside 2>&1 || true"), log=str(log))
        assert done.returncode == 0, done.stderr
        assert log.read_text().startswith("said\n") and "AGENT-EXIT-" in log.read_text()
        if sandbox == "real":
            assert refused(said) == 1 and not (folder / "beside").exists()


@pytest.mark.parametrize("sandbox", SANDBOXES)
def test_j16_links_in_the_list_are_followed_to_their_real_place(fake, request, sandbox):
    home = request.getfixturevalue("real") if sandbox == "real" else fake / "home"
    (home / "real").mkdir()
    (home / "folder").symlink_to(home / "real")
    (home / "dangling").symlink_to(home / "nowhere")
    (home / "elsewhere").mkdir()
    (home / "elsewhere/file").write_text("as it was\n")
    (home / "listed/kept").symlink_to(home / "elsewhere/file")
    write_list(home, "~/listed\n~/folder\n~/dangling\n!~/listed/kept\n")
    done, said = job(("sh", "-c", f"touch {home}/folder/a && echo wrote; echo changed > {home}/listed/kept; true"))
    assert done.returncode == 0, done.stderr
    if sandbox == "real":
        assert "wrote" in said and refused(said) == 1
        assert (home / "real/a").exists() and (home / "elsewhere/file").read_text() == "as it was\n"
    else:
        assert asked(fake)[-1][:-3] == box([home / "listed", home / "real"], [home / "elsewhere/file"])


@pytest.mark.parametrize("text,line", [
    ("~/listed\nrelative/path\n", "line 2: relative/path"),
    ("~\n", "line 1: ~"),
    ("/\n", "line 1: /"),
    ("~/\n", "line 1: ~/"),
    ("{above}\n", "line 1: {above}"),
    ("~/to-home\n", "line 1: ~/to-home"),
    ("~/listed\n!~/other/file\n", "line 2: !~/other/file"),
    ("!~/listed/deeper/file\n~/listed\n", "line 1: !~/listed/deeper/file"),
    ("!relative\n", "line 1: !relative"),
    (" limits: off\n", "line 1:  limits: off"),
    ("limits: off # x\n", "line 1: limits: off # x"),
    ("  \n", "line 1:   "),
])
def test_j17_a_list_with_a_fault_refuses_every_job(fake, capsys, text, line):
    home = fake / "home"
    (home / "to-home").symlink_to(home)
    write_list(home, text.format(above=fake))
    assert line.format(above=fake) in nothing_started(fake, capsys)


def test_j19_a_log_of_the_limits_that_cannot_be_written_is_one_warning(fake):
    state_folder = fake / "home/.openrig/state"
    state_folder.mkdir(parents=True)
    (state_folder / "job-limits").write_text("a file where the folder belongs")
    done, said = job(("echo", "ran"), ["--no-limits", "why"])
    assert done.returncode == 0 and said == "ran\n"
    [warning] = done.stderr.splitlines()
    assert warning.startswith("job-pane: warning: couldn't write the log of jobs with more than the usual limits: ")


def test_j20_the_repositorys_list_has_no_fault_and_keeps_the_limits_on(tmp_path):
    from tools import job_pane

    text = (Path(__file__).resolve().parents[1] / "rigs/write-folders").read_text()
    home = tmp_path / "home"
    folders, kept_files = job_pane._read_list(text, str(home))
    assert "limits: off" not in text.splitlines()
    assert f"{home}/.claude" in [path for path, _ in folders]
    assert [path for path, _ in kept_files] == [f"{home}/.claude/{name}" for name in ("settings.json", "settings.local.json", "CLAUDE.md")]
    assert all(os.path.dirname(path) in [folder for folder, _ in folders] for path, _ in kept_files)


@needs_bwrap
@pytest.mark.parametrize("kept", ["real"], indirect=True)
def test_j21_a_file_replaced_from_outside_is_no_longer_kept(fake, kept):
    """A known limit, written down: a mount can't follow a rename."""
    file = kept / "settings/kept.json"
    wait = f"touch {kept}/listed/waiting; until [ -e {kept}/listed/go ]; do sleep 0.02; done; echo changed > {file} && echo wrote"
    assert start(command=("sh", "-c", wait)) == 0
    deadline = time.monotonic() + 20
    while not (kept / "listed/waiting").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    (kept / "settings/new").write_text("replaced\n")
    os.replace(kept / "settings/new", file)
    (kept / "listed/go").touch()
    while file.read_text() != "changed\n" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert file.read_text() == "changed\n"


def test_j12_with_limits_a_log_that_cannot_take_the_end_line_keeps_the_pane(fake, capsys):
    from tools import job_pane

    logged = "echo started; until [ -s job.log ]; do sleep 0.01; done; "
    assert start(command=("sh", "-c", f"{logged}ln -sf /dev/full job.log; exit 4")) == 0
    result = handle(capsys)
    assert typed_command(fake).count("bwrap") == 1
    assert not closes(fake, result, seconds=1)
    assert job_pane.main(["wait", json.dumps(result)]) == 0
    assert json.loads(capsys.readouterr().out) == {"outcome": "finished", "rc": 4}


def parent(pid):
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[1])


def running(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


@needs_bwrap
def test_j24_the_job_ends_when_the_panes_shell_is_killed(fake, capsys, real):
    if not dies_with_parent():
        pytest.skip("this bwrap's command does not end with bwrap's parent")
    assert start(command=("sh", "-c", f"echo $$ > {real}/listed/pid; exec sleep 60")) == 0
    deadline = time.monotonic() + 20
    mark = real / "listed/pid"
    while not (mark.exists() and mark.read_text().strip()) and time.monotonic() < deadline:
        time.sleep(0.02)
    pid = int(mark.read_text())
    shell = pid
    while Path(f"/proc/{shell}/comm").read_text().strip() in ("sleep", "sh", "bwrap"):
        shell = parent(shell)
    os.kill(shell, signal.SIGKILL)
    while running(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not running(pid)


def test_j6_a_bwrap_that_cannot_be_started_starts_nothing(fake, capsys):
    (fake / "bin/bwrap").write_text("#!/no/such/program\n")
    assert "bwrap can't be started" in nothing_started(fake, capsys)


def test_j6_a_missing_bwrap_is_said_in_full(fake, capsys, monkeypatch):
    (fake / "bin/bwrap").unlink()
    monkeypatch.setenv("PATH", str(fake / "bin"))
    assert nothing_started(fake, capsys) == (
        'job-pane: bwrap not found on PATH; no pane opened. Fix it, or run the job with --no-limits "reason"\n'
    )


def test_start_help_names_the_options_of_the_limits(capsys):
    from tools import job_pane

    with pytest.raises(SystemExit):
        job_pane.main(["start", "--help"])
    said = capsys.readouterr().out
    assert "--write FOLDER" in said and "--no-limits REASON" in said


def test_j6_the_try_runs_in_the_jobs_own_folder(fake, capsys):
    shut = Path.cwd() / "shut"
    shut.mkdir()
    shut.chmod(0o600)
    try:
        assert start(["--cwd", "shut"]) == 1
    finally:
        shut.chmod(0o700)
    assert "Permission denied" in capsys.readouterr().err
    assert calls(fake) == []


def test_j6_what_bwrap_says_is_passed_on_even_when_it_is_not_utf_8(fake, capsys):
    (fake / "bin/bwrap").write_text("#!/bin/sh\nprintf 'bwrap: \\377 no\\n' >&2\nexit 1\n")
    assert "bwrap: \ufffd no" in nothing_started(fake, capsys)


def test_j3_a_folder_written_with_a_slash_or_ending_in_a_letter_is_read_as_it_is(fake):
    home = fake / "home"
    (home / "settings").mkdir()
    (home / "settings/kept").write_text("as it was\n")
    (home / "boxX").mkdir()
    write_list(home, "~/settings/\n!~/settings/kept\n~/boxX\n")
    done, _ = job(("true",))
    assert done.returncode == 0, done.stderr
    assert asked(fake)[-1] == [*box([home / "settings", home / "boxX"], [home / "settings/kept"]), "true"]


def test_j5_a_job_is_logged_without_a_warning(fake, capsys):
    with warnings.catch_warnings(record=True) as warned:
        warnings.simplefilter("always")
        assert start(["--no-limits", "why"], command=("true",)) == 0
    assert capsys.readouterr().err == ""
    assert [str(each.message) for each in warned if each.category is RuntimeWarning] == []
    assert [line["reason"] for line in limit_log(fake / "home")] == ["why"]
