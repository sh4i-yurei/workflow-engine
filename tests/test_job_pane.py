"""Public command behaviour for the job pane tool."""

import json
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest


FIXTURES = Path(__file__).parent / "fixtures" / "job_pane"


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
    for key in list(os.environ):
        if key.startswith("FAKE_") and key != "FAKE_HERDR_DIR":
            monkeypatch.delenv(key, raising=False)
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
    (fake / "state.json").write_text(json.dumps(value))


def calls(fake):
    path = fake / "calls"
    return (
        [json.loads(line) for line in path.read_text().splitlines()]
        if path.exists()
        else []
    )


def start(extra=(), command=("true",)):
    from tools import job_pane

    return job_pane.main(["start", *extra, "oq8", "checks", "job.log", "--", *command])


def run_limited(command, timeout=8):
    from tools import job_pane

    stdout = io.StringIO()
    stderr = io.StringIO()
    result = {}

    def invoke():
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result["code"] = job_pane.main(
                ["run", "oq8", "checks", "job.log", "--", *command]
            )

    thread = threading.Thread(target=invoke, daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), "job-pane run exceeded the test deadline"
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
    import glob

    script = Path.cwd() / "apply.sh"
    script.write_text("echo applying\n")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    before = set(glob.glob("/tmp/job-pane-*"))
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
    assert set(glob.glob("/tmp/job-pane-*")) == before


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
            "-m",
            "tools.job_pane",
            "start",
            "oq8",
            "checks",
            f"job{i}.log",
            "--",
            "true",
        ]
        for i in (1, 2)
    ]
    processes = [
        subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env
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
        runpy.run_path(job_pane.__file__, run_name="__main__")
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
