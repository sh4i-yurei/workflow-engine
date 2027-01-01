import configparser
import json
import os
import re
import runpy
import shlex
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import rigs_up


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/rigs_up"
ALL_UP = json.loads((FIXTURES / "rig-ps-nodes-all-up.json").read_text())
NEVER = json.loads((FIXTURES / "rig-ps-never-started-seat.json").read_text())
FULL = json.loads((FIXTURES / "rig-ps-full-seat.json").read_text())
DAEMON_DOWN = {"error": True}
ARGS = ["--wait-seconds", "2", "--poll-seconds", "0"]
STOPPED = "advisor-lead@kernel"
NORMAL = "17 seats running, 1 stopped on purpose (advisor-lead@kernel)"
STEP3N = (
    "rigs-up: step 3 of 4: 17 seats running, 1 stopped on purpose "
    "(advisor-lead@kernel), 1 recorded and never started "
    "(never.owner@oq-rigsup-fields)"
)


def changed(names, **values):
    seats = json.loads(json.dumps(ALL_UP))
    for seat in seats:
        if seat["canonicalSessionName"] in names or seat["rigName"] in names:
            seat.update(values)
    return seats


@pytest.fixture(autouse=True)
def container_marker(monkeypatch):
    original = Path.read_text
    marker = ['name="dev"\n']

    def read_text(path, *args, **kwargs):
        if path == Path("/run/.containerenv"):
            if marker[0] is None:
                raise FileNotFoundError(path)
            return marker[0]
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return lambda value: marker.__setitem__(0, value)


@pytest.fixture
def fake_rig(tmp_path, monkeypatch):
    binary = tmp_path / "rig"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "folder = Path(__file__).parent\n"
        "args = sys.argv[1:]\n"
        "tty = os.isatty(0)\n"
        "input_text = None if tty else sys.stdin.read()\n"
        "with (folder / 'calls').open('a') as log:\n"
        "    log.write(json.dumps({'args': args, 'tty': tty, 'stdin': input_text}) + '\\n')\n"
        "if args == ['ps', '--nodes', '-A', '--json']:\n"
        "    responses = json.loads((folder / 'responses').read_text())\n"
        "    count_file = folder / 'count'\n"
        "    count = int(count_file.read_text()) if count_file.exists() else 0\n"
        "    count_file.write_text(str(count + 1))\n"
        "    response = responses[min(count, len(responses) - 1)]\n"
        "    if isinstance(response, dict) and response.get('error'):\n"
        "        sys.stderr.write((folder / 'daemon-error').read_text())\n"
        "        sys.exit(1)\n"
        "    print(json.dumps(response))\n"
        "elif args == ['ps', '--nodes', '-A', '--json', '--full']:\n"
        "    code = int(os.environ.get('FAKE_FULL_RC', '0'))\n"
        "    if code == 0:\n"
        "        sys.stdout.buffer.write((folder / 'full').read_bytes() if (folder / 'full').exists() else b'[]')\n"
        "    sys.exit(code)\n"
        "elif args == ['daemon', 'start', '--wait-for-kernel']:\n"
        "    print('daemon started')\n"
        "    sys.exit(int(os.environ.get('FAKE_DAEMON_RC', '0')))\n"
        "elif args[:1] == ['up'] and '--fresh' in args:\n"
        "    print('restored')\n"
        "    sys.exit(int(os.environ.get('FAKE_FRESH_RC', '0')))\n"
        "elif args[:2] == ['seat', 'stop']:\n"
        "    print('stopped')\n"
        "    sys.exit(int(os.environ.get('FAKE_STOP_RC', '0')))\n"
        "elif args == ['start', '--last']:\n"
        "    print('Daemon and kernel are up.')\n"
        "    sys.exit(int(os.environ.get('FAKE_START_RC', '0')))\n"
        "elif args == ['up', 'kernel', '--existing']:\n"
        "    print('  advisor.lead: awaiting-decision — no session started.', file=sys.stderr)\n"
        "    sys.exit(int(os.environ.get('FAKE_UP_RC', '1')))\n"
        "elif args == ['config', 'get', 'agents.operator_session']:\n"
        "    print(os.environ.get('FAKE_OPERATOR', 'main-lead@hq'))\n"
        "    sys.exit(int(os.environ.get('FAKE_CONFIG_RC', '0')))\n"
        "elif args[:2] == ['queue', 'create']:\n"
        "    print('Queue create request ID: qitem-20261122004930-1680a595ce40161d (not proof of persistence).')\n"
        "    sys.exit(int(os.environ.get('FAKE_QUEUE_RC', '0')))\n"
        "else:\n"
        "    sys.exit(3)\n"
    )
    binary.chmod(0o755)
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "with (Path(__file__).parent / 'systemctl-calls').open('a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
    )
    systemctl.chmod(0o755)
    (tmp_path / "daemon-error").write_text(
        (FIXTURES / "rig-ps-daemon-down.stderr").read_text()
    )
    (tmp_path / "responses").write_text(json.dumps([ALL_UP]))
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    (tmp_path / "empty-home").mkdir()
    monkeypatch.delenv("CONTAINER_ID", raising=False)
    execs = []
    monkeypatch.setattr(
        os, "execvp", lambda file, args: execs.append([file, *args[1:]])
    )

    def set_responses(*responses):
        (tmp_path / "responses").write_text(json.dumps(responses))

    def calls():
        path = tmp_path / "calls"
        return (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    return set_responses, calls, execs


@pytest.fixture
def fake_full(fake_rig, tmp_path):
    def set_full(text):
        if isinstance(text, bytes):
            (tmp_path / "full").write_bytes(text)
        else:
            (tmp_path / "full").write_text(text)

    return set_full


@pytest.fixture
def fake_herdr(fake_rig, tmp_path, monkeypatch):
    binary = tmp_path / "herdr"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "folder = Path(__file__).parent\n"
        "tty = os.isatty(0)\n"
        "input_text = None if tty else sys.stdin.read()\n"
        "with (folder / 'herdr-calls').open('a') as log:\n"
        "    log.write(json.dumps({'args': sys.argv[1:], 'tty': tty, 'stdin': input_text}) + '\\n')\n"
        "sys.stdout.buffer.write((folder / 'herdr-reply').read_bytes())\n"
        "sys.exit(int(os.environ.get('FAKE_HERDR_RC', '0')))\n"
    )
    binary.chmod(0o755)

    def reply(value):
        if isinstance(value, bytes):
            (tmp_path / "herdr-reply").write_bytes(value)
        else:
            (tmp_path / "herdr-reply").write_text(value)

    def calls():
        path = tmp_path / "herdr-calls"
        return (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    reply((FIXTURES / "herdr-status-server-running.json").read_text())
    return reply, calls


def printed(capsys):
    out = capsys.readouterr()
    return out.out.splitlines(), out.err


STEP_LINES = [
    "rigs-up: step 1 of 4: every rig is already running",
    "rigs-up: step 2 of 4: the kernel is already running",
    f"rigs-up: step 3 of 4: {NORMAL}",
]


def test_running_herdr_is_left_alone(fake_herdr, fake_rig, capfd):
    _, herdr_calls = fake_herdr
    _, rig_calls, execs = fake_rig
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"y\n")
    os.close(write_fd)
    old_fd = os.dup(0)
    try:
        os.dup2(read_fd, 0)
        os.close(read_fd)
        assert rigs_up.main(ARGS) == 0
    finally:
        os.dup2(old_fd, 0)
        os.close(old_fd)
    out, err = capfd.readouterr()
    assert out.splitlines() == STEP_LINES + [
        "rigs-up: step 4 of 4: told main-lead@hq the start is done; herdr is already running"
    ]
    assert err == ""
    assert execs == []
    assert herdr_calls() == [
        {"args": ["status", "server", "--json"], "tty": False, "stdin": ""}
    ]
    body = rig_calls()[-1]["args"][-1]
    assert re.fullmatch(
        r"rigs-up finished at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z: 17 seats running, 1 stopped on purpose \(advisor-lead@kernel\)\. herdr is already running, so it was left as it is\.",
        body,
    )


def test_not_running_herdr_starts(fake_herdr, fake_rig, capfd):
    reply, _ = fake_herdr
    reply((FIXTURES / "herdr-status-server-not-running.json").read_text())
    _, rig_calls, execs = fake_rig
    assert rigs_up.main(ARGS) == 0
    out, err = capfd.readouterr()
    assert out.splitlines() == STEP_LINES + [
        "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr"
    ]
    assert err == ""
    assert execs == [["herdr"]]
    assert rig_calls()[-1]["args"][-1].endswith(
        "herdr is starting now. Please rename the herdr agents and check them."
    )


@pytest.mark.parametrize(
    ("reply_text", "return_code"),
    [
        ((FIXTURES / "herdr-status-server-running.json").read_text(), 1),
        ("status: running\nversion: 0.9.5\n", 0),
        ("[]\n", 0),
        ('{"running": 1}\n', 0),
    ],
)
def test_herdr_status_other_results_start(
    fake_herdr, fake_rig, monkeypatch, reply_text, return_code
):
    reply, _ = fake_herdr
    reply(reply_text)
    monkeypatch.setenv("FAKE_HERDR_RC", str(return_code))
    _, _, execs = fake_rig
    assert rigs_up.main(ARGS) == 0
    assert execs == [["herdr"]]


def test_herdr_status_that_is_not_utf8_starts(fake_herdr, fake_rig):
    reply, _ = fake_herdr
    reply((FIXTURES / "herdr-status-server-running.json").read_text().encode("utf-16"))
    _, _, execs = fake_rig
    assert rigs_up.main(ARGS) == 0
    assert execs == [["herdr"]]


def test_running_herdr_queue_failure(fake_herdr, fake_rig, capfd, monkeypatch):
    _, _, execs = fake_rig
    monkeypatch.setenv("FAKE_QUEUE_RC", "1")
    assert rigs_up.main(ARGS) == 0
    out, err = capfd.readouterr()
    assert out.splitlines() == STEP_LINES + [
        "rigs-up: step 4 of 4: couldn't tell main-lead@hq (rig queue create exited 1); herdr is already running"
    ]
    assert err == ""
    assert execs == []


def test_all_up_and_queue_message(fake_rig, capsys):
    _, calls, execs = fake_rig
    assert rigs_up.main(ARGS) == 0
    actual = calls()
    assert [call["args"][:2] for call in actual] == [
        ["ps", "--nodes"],
        ["ps", "--nodes"],
        ["config", "get"],
        ["queue", "create"],
    ]
    assert actual[0]["args"] == actual[1]["args"] == ["ps", "--nodes", "-A", "--json"]
    queue = actual[3]["args"]
    assert queue[:-1] == [
        "queue",
        "create",
        "--source",
        "rigs-up@host",
        "--destination",
        "main-lead@hq",
        "--tags",
        "project:openrig-team,item:startup-command",
        "--summary",
        "rigs-up: start done",
        "--body",
    ]
    assert re.fullmatch(
        r"rigs-up finished at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z: 17 seats running, 1 stopped on purpose \(advisor-lead@kernel\)\. herdr is starting now\. Please rename the herdr agents and check them\.",
        queue[-1],
    )
    assert execs == [["herdr"]]
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: every rig is already running",
            "rigs-up: step 2 of 4: the kernel is already running",
            f"rigs-up: step 3 of 4: {NORMAL}",
            "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
        ],
        "",
    )


def test_reboot_does_not_answer_advisor(fake_rig, capsys, monkeypatch):
    set_responses, calls, execs = fake_rig
    set_responses(
        DAEMON_DOWN,
        changed(
            {"kernel", "platform"}, sessionStatus="exited", intentionallyStopped=False
        ),
        changed({"kernel"}, sessionStatus="exited", intentionallyStopped=False),
        changed({"backups-owner@platform"}, startupStatus="pending"),
        ALL_UP,
    )
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"y\n")
    os.close(write_fd)
    old_fd = os.dup(0)
    try:
        os.dup2(read_fd, 0)
        os.close(read_fd)
        assert rigs_up.main(ARGS) == 0
    finally:
        os.dup2(old_fd, 0)
        os.close(old_fd)
    actual = calls()
    assert [call["args"][:2] for call in actual] == [
        ["ps", "--nodes"],
        ["daemon", "start"],
        ["ps", "--nodes"],
        ["ps", "--nodes"],
        ["start", "--last"],
        ["ps", "--nodes"],
        ["up", "kernel"],
        ["ps", "--nodes"],
        ["ps", "--nodes"],
        ["config", "get"],
        ["queue", "create"],
    ]
    assert [(call["tty"], call["stdin"]) for call in actual] == [(False, "")] * 11
    assert execs == [["herdr"]]
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: starting OpenRig's daemon (rig daemon start --wait-for-kernel)",
            "rigs-up: step 1 of 4: restoring the rigs that were running (rig start --last)",
            "rigs-up: step 2 of 4: bringing the kernel back (rig up kernel --existing)",
            "rigs-up: rig up kernel --existing exited 1; checking the seats anyway",
            "rigs-up: step 3 of 4: waiting for 1 seats to be running",
            f"rigs-up: step 3 of 4: {NORMAL}",
            "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
        ],
        "",
    )


def test_daemon_never_answers(fake_rig, capsys):
    set_responses, calls, execs = fake_rig
    set_responses(DAEMON_DOWN)
    assert rigs_up.main(ARGS) == 1
    assert [x["args"] for x in calls()] == [
        ["ps", "--nodes", "-A", "--json"],
        ["daemon", "start", "--wait-for-kernel"],
        ["ps", "--nodes", "-A", "--json"],
        ["start", "--last"],
        ["ps", "--nodes", "-A", "--json"],
    ]
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: starting OpenRig's daemon (rig daemon start --wait-for-kernel)",
            "rigs-up: step 1 of 4: restoring the rigs that were running (rig start --last)",
        ],
        "rigs-up: failed at step 1: OpenRig's daemon isn't answering (rig ps --nodes -A --json exited 1)\n",
    )
    assert execs == []


def test_wait_times_out_with_sorted_names(fake_rig, capsys):
    set_responses, calls, execs = fake_rig
    set_responses(
        changed(
            {"backups-owner@platform", "operations-owner@operations"},
            sessionStatus="exited",
        )
    )
    assert rigs_up.main(["--wait-seconds", "0.2", "--poll-seconds", "0.05"]) == 1
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: restoring the rigs that were running (rig start --last)",
            "rigs-up: step 2 of 4: the kernel is already running",
            "rigs-up: step 3 of 4: waiting for 2 seats to be running",
        ],
        "rigs-up: failed at step 3: these seats aren't running after 0.2 seconds: backups-owner@platform, operations-owner@operations\n",
    )
    assert not any(c["args"][:2] == ["queue", "create"] for c in calls())
    assert execs == []


def test_wait_times_out_after_daemon_fails(fake_rig, capsys):
    set_responses, _, execs = fake_rig
    set_responses(
        changed({"platform"}, sessionStatus="exited"),
        changed({"platform"}, sessionStatus="exited"),
        DAEMON_DOWN,
    )
    assert rigs_up.main(["--wait-seconds", "0.2", "--poll-seconds", "0.05"]) == 1
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: restoring the rigs that were running (rig start --last)",
            "rigs-up: step 2 of 4: the kernel is already running",
        ],
        "rigs-up: failed at step 3: OpenRig's daemon isn't answering (rig ps --nodes -A --json exited 1)\n",
    )
    assert execs == []


def test_another_intentionally_stopped_seat(fake_rig, capsys):
    set_responses, calls, _ = fake_rig
    set_responses(
        changed(
            {"staging-environment-owner@platform"},
            sessionStatus="exited",
            intentionallyStopped=True,
        )
    )
    assert rigs_up.main(ARGS) == 0
    assert [x["args"][:2] for x in calls()] == [
        ["ps", "--nodes"],
        ["ps", "--nodes"],
        ["config", "get"],
        ["queue", "create"],
    ]
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: every rig is already running",
            "rigs-up: step 2 of 4: the kernel is already running",
            "rigs-up: step 3 of 4: 16 seats running, 2 stopped on purpose (advisor-lead@kernel, staging-environment-owner@platform)",
            "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
        ],
        "",
    )


def test_crashed_advisor_restarts(fake_rig, capsys, monkeypatch):
    set_responses, calls, _ = fake_rig
    monkeypatch.setenv("FAKE_UP_RC", "0")
    set_responses(
        changed({STOPPED}, intentionallyStopped=False),
        changed({STOPPED}, sessionStatus="running", intentionallyStopped=False),
    )
    assert rigs_up.main(ARGS) == 0
    assert [x["args"][:2] for x in calls()] == [
        ["ps", "--nodes"],
        ["up", "kernel"],
        ["ps", "--nodes"],
        ["config", "get"],
        ["queue", "create"],
    ]
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: every rig is already running",
            "rigs-up: step 2 of 4: bringing the kernel back (rig up kernel --existing)",
            "rigs-up: step 3 of 4: 18 seats running, none stopped on purpose",
            "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
        ],
        "",
    )


@pytest.mark.parametrize("start_rc", [0, 1])
def test_platform_restores(fake_rig, capsys, monkeypatch, start_rc):
    set_responses, calls, execs = fake_rig
    monkeypatch.setenv("FAKE_START_RC", str(start_rc))
    set_responses(changed({"platform"}, sessionStatus="exited"), ALL_UP)
    assert rigs_up.main(ARGS) == 0
    assert [x["args"][:2] for x in calls()] == [
        ["ps", "--nodes"],
        ["ps", "--nodes"],
        ["start", "--last"],
        ["ps", "--nodes"],
        ["ps", "--nodes"],
        ["config", "get"],
        ["queue", "create"],
    ]
    expected = [
        "rigs-up: step 1 of 4: restoring the rigs that were running (rig start --last)"
    ]
    if start_rc:
        expected.append("rigs-up: rig start --last exited 1; checking the seats anyway")
    expected += [
        "rigs-up: step 2 of 4: the kernel is already running",
        f"rigs-up: step 3 of 4: {NORMAL}",
        "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
    ]
    assert printed(capsys) == (expected, "")
    assert execs == [["herdr"]]


def test_stopped_advisor_returns(fake_rig, capsys):
    set_responses, calls, _ = fake_rig
    set_responses(
        changed(
            {STOPPED},
            sessionStatus="running",
            startupStatus="ready",
            intentionallyStopped=False,
        )
    )
    assert rigs_up.main(ARGS) == 0
    assert [x["args"][:2] for x in calls()] == [
        ["ps", "--nodes"],
        ["ps", "--nodes"],
        ["config", "get"],
        ["queue", "create"],
    ]
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: every rig is already running",
            "rigs-up: step 2 of 4: the kernel is already running",
            "rigs-up: step 3 of 4: 18 seats running, none stopped on purpose",
            "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
        ],
        "",
    )


@pytest.mark.parametrize("marker", [None, 'name="kali"\n'])
def test_host_reexec(fake_rig, capsys, monkeypatch, container_marker, marker):
    _, calls, execs = fake_rig
    container_marker(marker)
    monkeypatch.delenv("CONTAINER_ID", raising=False)
    monkeypatch.setattr(
        rigs_up.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0)
    )
    assert rigs_up.main(["--wait-seconds", "5"]) == 0
    assert execs == [
        [
            "distrobox",
            "enter",
            "dev",
            "--",
            str(ROOT / "tools/rigs_up.py"),
            "--wait-seconds",
            "5",
        ]
    ]
    assert calls() == []
    assert printed(capsys) == (["rigs-up: entering the dev container"], "")


def test_seat_shell_runs_in_place_without_container_id(fake_rig, capsys, tmp_path):
    _, _, execs = fake_rig
    assert rigs_up.main(ARGS) == 0
    assert (tmp_path / "systemctl-calls").exists() is False
    assert execs == [["herdr"]]
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: every rig is already running",
            "rigs-up: step 2 of 4: the kernel is already running",
            f"rigs-up: step 3 of 4: {NORMAL}",
            "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
        ],
        "",
    )


def test_host_path_ignores_container_id(
    fake_rig, capsys, monkeypatch, container_marker
):
    _, _, execs = fake_rig
    container_marker(None)
    monkeypatch.setenv("CONTAINER_ID", "dev")
    assert rigs_up.main(["--wait-seconds", "5"]) == 0
    assert execs == [
        [
            "distrobox",
            "enter",
            "dev",
            "--",
            str(ROOT / "tools/rigs_up.py"),
            "--wait-seconds",
            "5",
        ]
    ]
    assert printed(capsys) == (["rigs-up: entering the dev container"], "")


@pytest.mark.parametrize(
    ("marker", "expected"),
    [('name="dev"\n', True), ('name="other"\n', False), (OSError("unreadable"), False)],
)
def test_inside_dev_checks_container_marker(monkeypatch, marker, expected):
    def read_text(path, *args, **kwargs):
        assert path == Path("/run/.containerenv")
        if isinstance(marker, OSError):
            raise marker
        return marker

    monkeypatch.setattr(Path, "read_text", read_text)
    assert hasattr(rigs_up, "_inside_dev")
    assert rigs_up._inside_dev() is expected


def test_queue_failure_still_opens_herdr(fake_rig, capsys, monkeypatch):
    _, _, execs = fake_rig
    monkeypatch.setenv("FAKE_QUEUE_RC", "1")
    assert rigs_up.main(ARGS) == 0
    assert printed(capsys) == (
        [
            "rigs-up: step 1 of 4: every rig is already running",
            "rigs-up: step 2 of 4: the kernel is already running",
            f"rigs-up: step 3 of 4: {NORMAL}",
            "rigs-up: step 4 of 4: couldn't tell main-lead@hq (rig queue create exited 1); starting herdr anyway",
        ],
        "",
    )
    assert execs == [["herdr"]]


def test_herdr_missing(fake_rig, capsys, monkeypatch):
    def missing(file, args):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "execvp", missing)
    assert rigs_up.main(ARGS) == 1
    assert (
        printed(capsys)[1]
        == "rigs-up: failed at step 4: couldn't start herdr: No such file or directory\n"
    )


@pytest.mark.parametrize(
    ("option", "value", "message"),
    [
        ("--wait-seconds", "0", "must be a number of seconds above 0"),
        ("--wait-seconds", "soon", "must be a number of seconds above 0"),
        ("--poll-seconds", "-1", "must be a number of seconds, 0 or more"),
        ("--poll-seconds", "often", "must be a number of seconds, 0 or more"),
    ],
)
def test_bad_arguments(fake_rig, capsys, option, value, message):
    _, calls, _ = fake_rig
    with pytest.raises(SystemExit) as error:
        rigs_up.main([option, value])
    assert error.value.code == 2
    assert (
        capsys.readouterr().err.splitlines()[-1]
        == f"rigs-up: error: argument {option}: {message}"
    )
    assert calls() == []


def test_help(fake_rig, capsys):
    with pytest.raises(SystemExit) as error:
        rigs_up.main(["--help"])
    assert error.value.code == 0
    output = " ".join(capsys.readouterr().out.split())
    assert "how long to wait for every seat, in seconds (default: 600)" in output
    assert "how often to check the seats, in seconds (default: 5)" in output


def test_entrypoint(fake_rig, monkeypatch):
    _, _, execs = fake_rig
    monkeypatch.setattr(sys, "argv", [str(ROOT / "tools/rigs_up.py"), *ARGS])
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(ROOT / "tools/rigs_up.py"), run_name="__main__")
    assert error.value.code == 0
    assert execs == [["herdr"]]


def test_exec_gets_full_argument_lists(fake_rig, monkeypatch, container_marker):
    full = []
    monkeypatch.setattr(
        os, "execvp", lambda file, args: full.append([file, list(args)])
    )
    assert rigs_up.main(ARGS) == 0
    container_marker(None)
    monkeypatch.setattr(
        rigs_up.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0)
    )
    assert rigs_up.main(["--wait-seconds", "5"]) == 0
    assert full == [
        ["herdr", ["herdr"]],
        [
            "distrobox",
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                str(ROOT / "tools/rigs_up.py"),
                "--wait-seconds",
                "5",
            ],
        ],
    ]


def test_host_reexec_without_arguments_forwards_sys_argv(
    fake_rig, monkeypatch, container_marker
):
    full = []
    monkeypatch.setattr(
        os, "execvp", lambda file, args: full.append([file, list(args)])
    )
    container_marker(None)
    monkeypatch.setattr(
        rigs_up.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0)
    )
    monkeypatch.setattr(
        sys, "argv", [str(ROOT / "tools/rigs_up.py"), "--wait-seconds", "7"]
    )
    assert rigs_up.main() == 0
    assert full == [
        [
            "distrobox",
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                str(ROOT / "tools/rigs_up.py"),
                "--wait-seconds",
                "7",
            ],
        ]
    ]


UNIT_START = ["systemctl", "--user", "start", "dev-container.service"]
HOST_ENTER = [
    "distrobox",
    "enter",
    "dev",
    "--",
    str(ROOT / "tools/rigs_up.py"),
    "--wait-seconds",
    "5",
]
RETRY_LINE = (
    "rigs-up: dev-container.service failed to start (exit {}); trying once more"
)
GIVE_UP_LINE = (
    "rigs-up: dev-container.service failed twice (exit {}); not entering the dev "
    "container, because only that unit may start it. See: systemctl --user status "
    "dev-container.service"
)


@pytest.fixture
def host_unit(monkeypatch, container_marker):
    """Fake the unit starts on the host: one outcome per systemctl call."""
    calls = []
    outcomes = []
    container_marker(None)

    def start(command, **kwargs):
        calls.append(("start", command))
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(returncode=outcome)

    monkeypatch.setattr(rigs_up.subprocess, "run", start)
    monkeypatch.setattr(
        rigs_up.os, "execvp", lambda name, args: calls.append(("exec", name, args))
    )

    def run(*sequence):
        outcomes[:] = sequence
        return rigs_up.main(["--wait-seconds", "5"])

    return run, calls


def test_host_starts_container_unit_before_reexec(host_unit, capsys):
    run, calls = host_unit
    assert run(0) == 0
    assert calls == [("start", UNIT_START), ("exec", "distrobox", HOST_ENTER)]
    out, err = capsys.readouterr()
    assert out.splitlines() == ["rigs-up: entering the dev container"]
    assert err == ""


def test_host_retries_a_failed_unit_start_then_enters(host_unit, capsys):
    run, calls = host_unit
    assert run(5, 0) == 0
    assert calls == [
        ("start", UNIT_START),
        ("start", UNIT_START),
        ("exec", "distrobox", HOST_ENTER),
    ]
    out, err = capsys.readouterr()
    assert out.splitlines() == ["rigs-up: entering the dev container"]
    assert err.splitlines() == [RETRY_LINE.format(5)]


@pytest.mark.parametrize("second", [5, 3])
def test_host_unit_failing_twice_does_not_enter(host_unit, capsys, second):
    run, calls = host_unit
    assert run(5, second) == 1
    assert calls == [("start", UNIT_START), ("start", UNIT_START)]
    out, err = capsys.readouterr()
    assert "entering" not in out
    assert err.splitlines() == [RETRY_LINE.format(5), GIVE_UP_LINE.format(second)]


def test_host_without_systemctl_does_not_enter(host_unit, capsys):
    run, calls = host_unit
    assert run(FileNotFoundError("systemctl missing")) == 1
    assert calls == [("start", UNIT_START)]
    out, err = capsys.readouterr()
    assert "entering" not in out
    assert err.splitlines() == [
        "rigs-up: could not run systemctl: systemctl missing; "
        "not entering the dev container"
    ]


@pytest.mark.parametrize("codes", [[0], [5, 0], [5, 5]])
def test_host_unit_start_keeps_off_the_terminal(
    fake_rig, tmp_path, monkeypatch, capfd, codes, container_marker
):
    _, _, execs = fake_rig
    (tmp_path / "systemctl-codes").write_text(json.dumps(codes))
    binary = tmp_path / "systemctl"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "folder = Path(__file__).parent\n"
        "tty = os.isatty(0)\n"
        "input_text = None if tty else sys.stdin.read()\n"
        "with (folder / 'systemctl-calls').open('a') as log:\n"
        "    log.write(json.dumps({'args': sys.argv[1:], 'tty': tty, 'stdin': input_text}) + '\\n')\n"
        "codes = json.loads((folder / 'systemctl-codes').read_text())\n"
        "(folder / 'systemctl-codes').write_text(json.dumps(codes[1:]))\n"
        "sys.stdout.buffer.write(bytes([255, 254]) + b' systemctl output\\n')\n"
        "sys.stderr.buffer.write(bytes([255, 254]) + b' systemctl error\\n')\n"
        "sys.exit(codes[0])\n"
    )
    binary.chmod(0o755)
    container_marker(None)
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"y\n")
    os.close(write_fd)
    old_fd = os.dup(0)
    try:
        os.dup2(read_fd, 0)
        os.close(read_fd)
        returned = rigs_up.main(["--wait-seconds", "5"])
    finally:
        os.dup2(old_fd, 0)
        os.close(old_fd)
    out, err = capfd.readouterr()
    expected_err = [RETRY_LINE.format(5)] if codes[0] else []
    if codes[-1]:
        expected_err.append(GIVE_UP_LINE.format(codes[-1]))
    assert err.splitlines() == expected_err
    calls = [
        json.loads(line)
        for line in (tmp_path / "systemctl-calls").read_text().splitlines()
    ]
    assert calls == [
        {
            "args": ["--user", "start", "dev-container.service"],
            "tty": False,
            "stdin": "",
        }
    ] * len(codes)
    if codes[-1]:
        assert returned == 1
        assert out == ""
        assert execs == []
    else:
        assert returned == 0
        assert out.splitlines() == ["rigs-up: entering the dev container"]
        assert execs == [HOST_ENTER]


def test_autostart_window_waits_after_rigs_up_ends():
    entry = configparser.ConfigParser(interpolation=None)
    entry.read(ROOT / "autostart/rigs-up.desktop", encoding="utf-8")
    assert shlex.split(entry["Desktop Entry"]["Exec"]) == [
        "/var/home/sh4i_yurei/.local/bin/ghostty",
        "--wait-after-command=true",
        "-e",
        "/var/home/sh4i_yurei/.local/bin/rigs-up",
    ]


def test_inside_the_container_the_unit_is_not_started(fake_rig, monkeypatch):
    started = []
    run = rigs_up.subprocess.run

    def recording(command, *args, **kwargs):
        if command and command[0] == "systemctl":
            started.append(command)
            return SimpleNamespace(returncode=0)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(rigs_up.subprocess, "run", recording)
    assert rigs_up.main(ARGS) == 0
    assert started == []


def test_queue_output_stays_off_the_terminal(fake_rig, capfd):
    assert rigs_up.main(ARGS) == 0
    out, err = capfd.readouterr()
    assert out.splitlines() == [
        "rigs-up: step 1 of 4: every rig is already running",
        "rigs-up: step 2 of 4: the kernel is already running",
        f"rigs-up: step 3 of 4: {NORMAL}",
        "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
    ]
    assert err == ""


def test_never_started_beside_running_seats(fake_rig, capsys):
    set_responses, calls, _ = fake_rig
    set_responses(ALL_UP + [NEVER])
    assert rigs_up.main(ARGS) == 0
    lines, err = printed(capsys)
    assert STEP3N in lines
    assert err == ""
    assert not any(call["args"][:2] == ["start", "--last"] for call in calls())
    assert (
        STEP3N.removeprefix("rigs-up: step 3 of 4: ") + "." in calls()[-1]["args"][-1]
    )


def test_never_started_beside_down_seat(fake_rig, capsys):
    set_responses, calls, _ = fake_rig
    down = changed(
        {"openrig-team-owner@workflow-engine"},
        sessionStatus="exited",
        startupStatus="ready",
        lifecycleState="detached",
    )
    set_responses(down + [NEVER], ALL_UP + [NEVER])
    assert rigs_up.main(ARGS) == 0
    lines, err = printed(capsys)
    assert STEP3N in lines
    assert err == ""
    assert sum(call["args"] == ["start", "--last"] for call in calls()) == 1


def test_operator_address_from_config(fake_herdr, fake_rig, monkeypatch, capfd):
    _, rig_calls, execs = fake_rig
    monkeypatch.setenv("FAKE_OPERATOR", "main-operator@hq")
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"y\n")
    os.close(write_fd)
    old_fd = os.dup(0)
    try:
        os.dup2(read_fd, 0)
        os.close(read_fd)
        assert rigs_up.main(ARGS) == 0
    finally:
        os.dup2(old_fd, 0)
        os.close(old_fd)
    calls = rig_calls()
    queue = calls[-1]["args"]
    assert queue[queue.index("--destination") + 1] == "main-operator@hq"
    assert [
        call
        for call in calls
        if call["args"] == ["config", "get", "agents.operator_session"]
    ] == [
        {
            "args": ["config", "get", "agents.operator_session"],
            "tty": False,
            "stdin": "",
        }
    ]
    assert execs == []
    out, err = capfd.readouterr()
    assert err == ""
    assert out.splitlines()[-1] == (
        "rigs-up: step 4 of 4: told main-operator@hq the start is done; herdr is already running"
    )


@pytest.mark.parametrize(
    ("return_code", "reason"),
    [(1, "exited 1"), (0, "printed nothing")],
)
def test_config_read_failure_starts_herdr(
    fake_herdr, fake_rig, monkeypatch, capfd, return_code, reason
):
    reply, _ = fake_herdr
    reply((FIXTURES / "herdr-status-server-not-running.json").read_text())
    _, calls, execs = fake_rig
    monkeypatch.setenv("FAKE_OPERATOR", "")
    monkeypatch.setenv("FAKE_CONFIG_RC", str(return_code))
    assert rigs_up.main(ARGS) == 0
    assert not any(call["args"][:2] == ["queue", "create"] for call in calls())
    assert execs == [["herdr"]]
    out, err = capfd.readouterr()
    assert err == ""
    assert out.splitlines()[-1] == (
        f"rigs-up: step 4 of 4: couldn't tell Operator (rig config get agents.operator_session {reason}); starting herdr anyway"
    )


def test_config_read_failure_leaves_running_herdr(
    fake_herdr, fake_rig, monkeypatch, capfd
):
    _, calls, execs = fake_rig
    monkeypatch.setenv("FAKE_OPERATOR", "")
    monkeypatch.setenv("FAKE_CONFIG_RC", "1")
    assert rigs_up.main(ARGS) == 0
    assert not any(call["args"][:2] == ["queue", "create"] for call in calls())
    assert execs == []
    out, err = capfd.readouterr()
    assert err == ""
    assert out.splitlines()[-1] == (
        "rigs-up: step 4 of 4: couldn't tell Operator (rig config get agents.operator_session exited 1); herdr is already running"
    )


def test_never_started_with_none_stopped(fake_rig, capsys):
    set_responses, _, _ = fake_rig
    up = changed(
        {STOPPED},
        intentionallyStopped=False,
        sessionStatus="running",
        startupStatus="ready",
    )
    set_responses(up + [NEVER])
    assert rigs_up.main(ARGS) == 0
    lines, err = printed(capsys)
    assert (
        "rigs-up: step 3 of 4: 18 seats running, none stopped on purpose, "
        "1 recorded and never started (never.owner@oq-rigsup-fields)"
    ) in lines
    assert err == ""


def test_never_started_kernel_seat(fake_rig, capsys):
    set_responses, calls, _ = fake_rig
    set_responses(ALL_UP + [dict(NEVER, rigName="kernel")])
    assert rigs_up.main(ARGS) == 0
    assert not any(
        call["args"][:2] in (["start", "--last"], ["up", "kernel"]) for call in calls()
    )
    lines, err = printed(capsys)
    assert (
        "rigs-up: step 3 of 4: 17 seats running, 1 stopped on purpose "
        "(advisor-lead@kernel), 1 recorded and never started (never.owner@kernel)"
    ) in lines
    assert err == ""


def test_never_started_marked_stopped(fake_rig, capsys):
    set_responses, _, _ = fake_rig
    set_responses(ALL_UP + [dict(NEVER, intentionallyStopped=True)])
    assert rigs_up.main(ARGS) == 0
    lines, err = printed(capsys)
    assert STEP3N in lines
    assert err == ""


def test_two_never_started_seats_are_sorted_and_joined(fake_rig, capsys):
    set_responses, _, _ = fake_rig
    set_responses(ALL_UP + [NEVER, dict(NEVER, logicalId="another.owner")])
    assert rigs_up.main(ARGS) == 0
    lines, err = printed(capsys)
    assert (
        "rigs-up: step 3 of 4: 17 seats running, 1 stopped on purpose "
        "(advisor-lead@kernel), 2 recorded and never started "
        "(another.owner@oq-rigsup-fields, never.owner@oq-rigsup-fields)"
    ) in lines
    assert err == ""


def test_queue_message_time_is_utc(fake_rig, monkeypatch):
    import re
    import time
    from datetime import datetime, timezone

    _, calls, _ = fake_rig
    with monkeypatch.context() as zone:
        zone.setenv("TZ", "America/Chicago")
        time.tzset()
        before = datetime.now(timezone.utc).replace(microsecond=0)
        assert rigs_up.main(ARGS) == 0
        after = datetime.now(timezone.utc)
    time.tzset()
    body = calls()[-1]["args"][-1]
    stamp = re.match(r"rigs-up finished at (\S+Z):", body).group(1)
    made = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert before <= made <= after


def test_help_lines_name_their_options(fake_rig, capsys):
    with pytest.raises(SystemExit):
        rigs_up.main(["--help"])
    output = " ".join(capsys.readouterr().out.split())
    assert (
        "--wait-seconds WAIT_SECONDS how long to wait for every seat, in seconds (default: 600)"
        in output
    )
    assert (
        "--poll-seconds POLL_SECONDS how often to check the seats, in seconds (default: 5)"
        in output
    )


def F(rig, lid, tokens):
    return dict(
        FULL,
        rigName=rig,
        logicalId=lid,
        contextUsage=dict(FULL["contextUsage"], totalInputTokens=tokens),
    )


def D(*names):
    return changed(
        set(names),
        sessionStatus="exited",
        startupStatus="ready",
        lifecycleState="detached",
    )


def S(seats, name):
    result = json.loads(json.dumps(seats))
    for seat in result:
        if seat["canonicalSessionName"] == name:
            seat.update(intentionallyStopped=True, sessionStatus="exited")
    return result


RESTORING = (
    "rigs-up: step 1 of 4: restoring the rigs that were running (rig start --last)"
)
PS_ARGS = ["ps", "--nodes", "-A", "--json"]
FULL_ARGS = PS_ARGS + ["--full"]
OWNER = "openrig-team-owner@workflow-engine"
FRESH_OWNER = ["up", "workflow-engine", "--existing", "--fresh", "openrig-team.owner"]


def run_restore(fake_rig, fake_full, capfd, first, full, *later, kernel_stderr=False):
    responses, calls, _ = fake_rig
    responses(first, *(later or (ALL_UP,)))
    fake_full(full if isinstance(full, (str, bytes)) else json.dumps(full))
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"y\n")
    os.close(write_fd)
    old_fd = os.dup(0)
    try:
        os.dup2(read_fd, 0)
        os.close(read_fd)
        assert rigs_up.main(ARGS) == 0
    finally:
        os.dup2(old_fd, 0)
        os.close(old_fd)
    out, err = capfd.readouterr()
    if kernel_stderr:
        assert err == "  advisor.lead: awaiting-decision — no session started.\n"
    else:
        assert err == ""
    return [call["args"] for call in calls()], out.splitlines(), calls()


def test_big_seat_restores_fresh(fake_rig, fake_full, capfd):
    calls, lines, raw = run_restore(
        fake_rig,
        fake_full,
        capfd,
        D(OWNER),
        [
            F("workflow-engine", "openrig-team.owner", 100001),
            F("workflow-engine", "workflow-engine.owner", 500000),
            F("workflow-engine", "openrig-team.owner", 5),
        ],
    )
    assert calls[:4] == [PS_ARGS, FULL_ARGS, FRESH_OWNER, ["start", "--last"]]
    for call in raw[1:3]:
        assert (call["tty"], call["stdin"]) == (False, "")
    assert lines.index(
        "rigs-up: step 1 of 4: restoring workflow-engine with openrig-team.owner started fresh (rig up workflow-engine --existing --fresh)"
    ) < lines.index(RESTORING)


def test_exact_threshold_is_not_fresh(fake_rig, fake_full, capfd):
    calls, lines, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        D(OWNER),
        [F("workflow-engine", "openrig-team.owner", 100000)],
    )
    assert calls[:3] == [PS_ARGS, FULL_ARGS, ["start", "--last"]]
    assert not any("started fresh" in line for line in lines)


def test_fresh_rigs_and_ids_are_sorted(fake_rig, fake_full, capfd):
    calls, lines, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        D(
            "token-baseline-and-quick-wins-owner@workflow-engine",
            OWNER,
            "backups-owner@platform",
        ),
        [
            F("workflow-engine", "token-baseline-and-quick-wins.owner", 200000),
            F("workflow-engine", "openrig-team.owner", 150000),
            F("platform", "backups.owner", 120000),
        ],
    )
    assert calls[:5] == [
        PS_ARGS,
        FULL_ARGS,
        ["up", "platform", "--existing", "--fresh", "backups.owner"],
        [
            "up",
            "workflow-engine",
            "--existing",
            "--fresh",
            "openrig-team.owner",
            "token-baseline-and-quick-wins.owner",
        ],
        ["start", "--last"],
    ]
    assert (
        "rigs-up: step 1 of 4: restoring workflow-engine with openrig-team.owner, token-baseline-and-quick-wins.owner started fresh (rig up workflow-engine --existing --fresh)"
        in lines
    )


def test_unusable_sizes_and_other_runtime_are_not_fresh(fake_rig, fake_full, capfd):
    seats = D(
        "backups-owner@platform",
        "operations-owner@operations",
        OWNER,
        "workflow-upkeep-rules@tooling",
        "workflow-upkeep-owner@tooling",
    )
    next(
        seat
        for seat in seats
        if seat["canonicalSessionName"] == "backups-owner@platform"
    )["runtime"] = "codex"
    records = [
        F("platform", "backups.owner", 300000),
        dict(
            F("operations", "operations.owner", 300000),
            contextUsage=dict(
                FULL["contextUsage"], availability="unknown", totalInputTokens=None
            ),
        ),
        F("workflow-engine", "openrig-team.owner", True),
        F("tooling", "workflow-upkeep.owner", 300000.0),
        "not a seat",
        {
            "logicalId": "workflow-upkeep.rules",
            "contextUsage": {"totalInputTokens": 300000},
        },
    ]
    calls, _, _ = run_restore(fake_rig, fake_full, capfd, seats, records)
    assert calls[:3] == [PS_ARGS, FULL_ARGS, ["start", "--last"]]


def test_kernel_size_does_not_join_fresh_restore(fake_rig, fake_full, capfd):
    seats = D(OWNER)
    next(seat for seat in seats if seat["canonicalSessionName"] == STOPPED).update(
        intentionallyStopped=False, sessionStatus="exited"
    )
    calls, _, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        seats,
        [
            F("kernel", "advisor.lead", 300000),
            F("workflow-engine", "openrig-team.owner", 300000),
        ],
        seats,
        ALL_UP,
        kernel_stderr=True,
    )
    assert [c for c in calls if "--fresh" in c] == [FRESH_OWNER]
    assert ["up", "kernel", "--existing"] in calls


@pytest.mark.parametrize(
    "full, rc, warning",
    [
        ("[]", "1", "exited 1"),
        ("{}", "0", "printed no seat list"),
        ("not json", "0", "printed no seat list"),
    ],
)
def test_size_read_failure_carries_on(
    fake_rig, fake_full, capfd, monkeypatch, full, rc, warning
):
    monkeypatch.setenv("FAKE_FULL_RC", rc)
    calls, lines, _ = run_restore(fake_rig, fake_full, capfd, D(OWNER), full)
    assert calls[:3] == [PS_ARGS, FULL_ARGS, ["start", "--last"]]
    assert (
        f"rigs-up: step 1 of 4: couldn't read the seats' context sizes (rig ps --nodes -A --json --full {warning}); no seat is started fresh for its size"
        in lines
    )


def test_failed_fresh_restore_carries_on(fake_rig, fake_full, capfd, monkeypatch):
    monkeypatch.setenv("FAKE_FRESH_RC", "2")
    calls, lines, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        D(OWNER),
        [F("workflow-engine", "openrig-team.owner", 100001)],
    )
    assert calls[:4] == [PS_ARGS, FULL_ARGS, FRESH_OWNER, ["start", "--last"]]
    assert (
        "rigs-up: step 1 of 4: rig up workflow-engine --existing --fresh exited 2; carrying on"
        in lines
    )


def test_stopped_seat_is_restopped(fake_rig, fake_full, capfd):
    seats = S(D(OWNER), "work-system-owner@workflow-engine")
    calls, lines, raw = run_restore(fake_rig, fake_full, capfd, seats, "[]")
    assert calls[:5] == [
        PS_ARGS,
        FULL_ARGS,
        ["up", "workflow-engine", "--existing", "--fresh", "work-system.owner"],
        [
            "seat",
            "stop",
            "work-system-owner@workflow-engine",
            "--reason",
            "rigs-up: stopped on purpose before the restart",
        ],
        ["start", "--last"],
    ]
    assert [(call["tty"], call["stdin"]) for call in raw[2:4]] == [(False, "")] * 2
    assert "stopped" not in lines
    assert (
        lines.index(
            "rigs-up: step 1 of 4: restoring workflow-engine with work-system.owner started fresh (rig up workflow-engine --existing --fresh)"
        )
        < lines.index(
            "rigs-up: step 1 of 4: stopped work-system-owner@workflow-engine again, as it was before the restart"
        )
        < lines.index(RESTORING)
    )


def test_rig_with_nothing_fresh_leaves_later_rigs_restored(fake_rig, fake_full, capfd):
    calls, _, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        D(OWNER, "backups-owner@platform"),
        [F("workflow-engine", "openrig-team.owner", 300000)],
    )
    assert calls[2] == [
        "up",
        "workflow-engine",
        "--existing",
        "--fresh",
        "openrig-team.owner",
    ]


def test_size_read_that_is_not_text_carries_on(fake_rig, fake_full, capfd):
    calls, lines, _ = run_restore(fake_rig, fake_full, capfd, D(OWNER), b"\xff\xfe[")
    assert (
        "rigs-up: step 1 of 4: couldn't read the seats' context sizes "
        "(rig ps --nodes -A --json --full printed no seat list); "
        "no seat is started fresh for its size"
    ) in lines
    assert calls[:3] == [PS_ARGS, FULL_ARGS, ["start", "--last"]]


def test_big_and_stopped_seats_are_sorted(fake_rig, fake_full, capfd):
    seats = S(
        S(D(OWNER), "work-system-owner@workflow-engine"),
        "token-baseline-and-quick-wins-owner@workflow-engine",
    )
    calls, _, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        seats,
        [F("workflow-engine", "openrig-team.owner", 300000)],
    )
    assert calls[2:6] == [
        [
            "up",
            "workflow-engine",
            "--existing",
            "--fresh",
            "openrig-team.owner",
            "token-baseline-and-quick-wins.owner",
            "work-system.owner",
        ],
        [
            "seat",
            "stop",
            "token-baseline-and-quick-wins-owner@workflow-engine",
            "--reason",
            "rigs-up: stopped on purpose before the restart",
        ],
        [
            "seat",
            "stop",
            "work-system-owner@workflow-engine",
            "--reason",
            "rigs-up: stopped on purpose before the restart",
        ],
        ["start", "--last"],
    ]


def test_stopped_seat_in_other_rig_is_left_alone(fake_rig, fake_full, capfd):
    calls, _, _ = run_restore(
        fake_rig, fake_full, capfd, S(D(OWNER), "backups-owner@platform"), "[]"
    )
    assert calls[:3] == [PS_ARGS, FULL_ARGS, ["start", "--last"]]


def test_failed_restop_is_reported(fake_rig, fake_full, capfd, monkeypatch):
    monkeypatch.setenv("FAKE_FRESH_RC", "2")
    monkeypatch.setenv("FAKE_STOP_RC", "1")
    calls, lines, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        S(D(OWNER), "work-system-owner@workflow-engine"),
        "[]",
    )
    assert calls[2][:2] == ["up", "workflow-engine"]
    assert calls[3][:2] == ["seat", "stop"]
    assert calls[4] == ["start", "--last"]
    assert (
        "rigs-up: step 1 of 4: couldn't stop work-system-owner@workflow-engine again (rig seat stop exited 1); stop it by hand"
        in lines
    )


def test_daemon_starts_before_size_read(fake_rig, fake_full, capfd):
    calls, lines, raw = run_restore(
        fake_rig,
        fake_full,
        capfd,
        DAEMON_DOWN,
        [F("workflow-engine", "openrig-team.owner", 250000)],
        D(OWNER),
        ALL_UP,
    )
    assert calls[:6] == [
        PS_ARGS,
        ["daemon", "start", "--wait-for-kernel"],
        PS_ARGS,
        FULL_ARGS,
        FRESH_OWNER,
        ["start", "--last"],
    ]
    assert (raw[1]["tty"], raw[1]["stdin"]) == (False, "")
    assert (
        lines[0]
        == "rigs-up: step 1 of 4: starting OpenRig's daemon (rig daemon start --wait-for-kernel)"
    )
    assert "daemon started" in lines and "restored" in lines
    assert "stopped" not in lines and "[]" not in lines


def test_daemon_exit_code_does_not_hide_running_seats(
    fake_rig, fake_full, capfd, monkeypatch
):
    monkeypatch.setenv("FAKE_DAEMON_RC", "1")
    calls, lines, _ = run_restore(fake_rig, fake_full, capfd, DAEMON_DOWN, "[]", ALL_UP)
    assert calls[:2] == [PS_ARGS, ["daemon", "start", "--wait-for-kernel"]]
    assert calls[2] == PS_ARGS
    assert FULL_ARGS not in calls and ["start", "--last"] not in calls
    assert "rigs-up: step 1 of 4: every rig is already running" in lines


def test_never_started_stopped_seat_is_not_restored(fake_rig, fake_full, capfd):
    never = dict(NEVER, rigName="workflow-engine", intentionallyStopped=True)
    calls, _, _ = run_restore(
        fake_rig, fake_full, capfd, D(OWNER) + [never], "[]", ALL_UP + [never]
    )
    assert calls[:3] == [PS_ARGS, FULL_ARGS, ["start", "--last"]]


def test_running_pending_seat_is_not_fresh(fake_rig, fake_full, capfd):
    seats = D(OWNER)
    next(seat for seat in seats if seat["canonicalSessionName"] == OWNER).update(
        sessionStatus="running", startupStatus="pending"
    )
    calls, _, _ = run_restore(
        fake_rig,
        fake_full,
        capfd,
        seats,
        [F("workflow-engine", "openrig-team.owner", 300000)],
    )
    assert calls[:3] == [PS_ARGS, FULL_ARGS, ["start", "--last"]]


# A Codex seat held at the "Hooks need review" screen, as rig ps recorded a real one.
HELD = {
    "sessionStatus": "running",
    "startupStatus": "attention_required",
    "agentActivity": {"state": "needs_input", "reason": "hook_trust_gate"},
    "latestError": "Startup requires attention: Codex is waiting for hook trust approval.",
}
QUEUE_WORKER = "queue-worker@kernel"
OPERATOR_AGENT = "operator-agent@kernel"
KERNEL_UP = [
    "rigs-up: step 1 of 4: every rig is already running",
    "rigs-up: step 2 of 4: bringing the kernel back (rig up kernel --existing)",
    "rigs-up: rig up kernel --existing exited 1; checking the seats anyway",
]
REVIEW_ADVICE = "a person reviews these on each seat's screen, not an agent. When no review screen is left, run: "


def commands(*seats):
    return "; ".join(
        f"rig seat continue {seat} || rig seat clear-attention {seat}" for seat in seats
    )


def hook(event, trust, command, source="user"):
    return {
        "eventName": event,
        "trustStatus": trust,
        "command": command,
        "sourcePath": "/home/me/.codex/hooks.json",
        "source": source,
    }


TRUSTED = [
    hook("preToolUse", "trusted", "guard.py"),
    hook("stop", "trusted", "notify.py"),
    hook("sessionStart", "trusted", "start.py"),
]
ONE_CHANGED = [TRUSTED[0], hook("stop", "modified", "notify.py"), TRUSTED[2]]
CHANGED_LINE = 'hook to review: Stop, changed, "notify.py", in /home/me/.codex/hooks.json'


def held(*names, **others):
    seats = changed(set(names), **HELD)
    for seat in seats:
        seat.update(others.get(seat["canonicalSessionName"].split("@")[0].replace("-", "_"), {}))
    return seats


@pytest.fixture
def fake_codex(fake_rig, fake_herdr, tmp_path, monkeypatch):
    reply, _ = fake_herdr
    reply('{"running": false}')
    binary = tmp_path / "codex"
    binary.write_text(f"#!{sys.executable}\n" + (FIXTURES / "stand-in-codex.py").read_text())
    binary.chmod(0o755)
    home = tmp_path / "empty-home"
    (home / ".codex").mkdir()
    (home / ".codex/config.toml").write_text("model = 'none'\n")
    log = tmp_path / "codex-log"
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.delenv("FAKE_CODEX", raising=False)
    written = {}

    def snapshot():
        return {path.name: path.read_bytes() for path in (home / ".codex").iterdir()}

    def hooks(listed):
        (home / ".codex/hooks.json").write_text(json.dumps(listed))
        written.update(snapshot())

    def entries():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def asked():
        questions = [entry for entry in entries() if "cwds" in entry]
        assert all(q == {"cwd": str(home), "cwds": [str(home)]} for q in questions)
        return len(questions)

    hooks(TRUSTED)
    yield SimpleNamespace(
        hooks=hooks,
        asked=asked,
        starts=lambda: len([e for e in entries() if "pid" in e]),
        own_sessions=lambda: [e["own_session"] for e in entries() if "own_session" in e],
        methods=lambda: [e["method"] for e in entries() if "method" in e],
        pids=lambda: [e["pid"] for e in entries() if "pid" in e],
        path=binary,
    )
    assert snapshot() == written


def row(calls):
    rows = [call["args"] for call in calls() if call["args"][:2] == ["queue", "create"]]
    assert len(rows) == 1
    arguments = rows[0]
    return arguments[arguments.index("--summary") + 1], arguments[arguments.index("--body") + 1]


def test_held_seats_finish_the_start_and_name_the_changed_hook(fake_codex, fake_rig, capsys):
    set_responses, calls, execs = fake_rig
    set_responses(held(QUEUE_WORKER, OPERATOR_AGENT))
    fake_codex.hooks(ONE_CHANGED)
    started = time.monotonic()

    assert rigs_up.main(["--wait-seconds", "30", "--poll-seconds", "0"]) == 0

    assert time.monotonic() - started < 10
    summary = (
        "15 seats running, 1 stopped on purpose (advisor-lead@kernel), "
        f"2 waiting for a hook review ({OPERATOR_AGENT}, {QUEUE_WORKER})"
    )
    advice = REVIEW_ADVICE + commands(OPERATOR_AGENT, QUEUE_WORKER)
    assert printed(capsys)[0] == [
        *KERNEL_UP,
        f"rigs-up: step 3 of 4: {summary}",
        f"rigs-up: {CHANGED_LINE}",
        f"rigs-up: {advice}",
        "rigs-up: step 4 of 4: told main-lead@hq the start is done; starting herdr",
    ]
    title, body = row(calls)
    assert title == "rigs-up: start done, Codex seats wait for a hook review"
    assert re.fullmatch(
        r"rigs-up finished at \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z: "
        + re.escape(f"{summary}. herdr is starting now. Please rename the herdr agents and check them.\n{CHANGED_LINE}\n{advice}"),
        body,
    )
    assert execs == [["herdr"]]
    assert fake_codex.asked() == 1


def test_codex_is_asked_by_its_protocol_in_a_session_of_its_own_with_nothing_on_screen(fake_codex, fake_rig, capfd):
    set_responses, _, _ = fake_rig
    set_responses(held(QUEUE_WORKER))
    fake_codex.hooks(ONE_CHANGED)

    assert rigs_up.main(ARGS) == 0

    out, err = printed(capfd)
    assert f"rigs-up: {CHANGED_LINE}" in out
    assert "stand-in codex" not in err
    assert fake_codex.own_sessions() == [True]
    assert fake_codex.methods() == ["initialize", "initialized", "hooks/list"]


def test_an_answer_with_no_other_message_before_it_is_read(fake_codex, fake_rig, capsys, monkeypatch):
    set_responses, _, _ = fake_rig
    set_responses(held(QUEUE_WORKER))
    fake_codex.hooks(ONE_CHANGED)
    monkeypatch.setenv("FAKE_CODEX", "quiet")
    # A wait for a message that never comes ends here.
    monkeypatch.setattr(rigs_up, "HOOK_LIST_SECONDS", 5)

    assert rigs_up.main(SHORT) == 0

    assert f"rigs-up: {CHANGED_LINE}" in printed(capsys)[0]


def test_every_unreviewed_hook_is_listed_in_order_with_its_command_escaped(fake_codex, fake_rig, capsys):
    set_responses, _, _ = fake_rig
    set_responses(held(QUEUE_WORKER))
    fake_codex.hooks(
        [
            hook("preToolUse", "untrusted", "guard.py", source="plugin"),
            hook("stop", "untrusted", 'printf "\x1b[2J"'),
            hook("sessionStart", "untrusted", "start.py"),
        ]
    )

    assert rigs_up.main(ARGS) == 0

    listed = [line for line in printed(capsys)[0] if "hook to review" in line]
    assert listed == [
        'rigs-up: hook to review: PreToolUse, new, "guard.py", in /home/me/.codex/hooks.json',
        'rigs-up: hook to review: Stop, new, "printf \\"\\u001b[2J\\"", in /home/me/.codex/hooks.json',
        'rigs-up: hook to review: SessionStart, new, "start.py", in /home/me/.codex/hooks.json',
    ]


def test_held_part_follows_the_never_started_part(fake_codex, fake_rig, capsys):
    set_responses, _, _ = fake_rig
    set_responses(held(QUEUE_WORKER) + [NEVER])
    fake_codex.hooks(ONE_CHANGED)

    assert rigs_up.main(ARGS) == 0

    assert (
        "rigs-up: step 3 of 4: 16 seats running, 1 stopped on purpose (advisor-lead@kernel), "
        "1 recorded and never started (never.owner@oq-rigsup-fields), "
        f"1 waiting for a hook review ({QUEUE_WORKER})"
    ) in printed(capsys)[0]


def fails_as_today(execs, calls, capsys, *names):
    out, err = printed(capsys)
    assert err.endswith(
        f"rigs-up: failed at step 3: these seats aren't running after 0.5 seconds: {', '.join(sorted(names))}\n"
    )
    assert "Traceback" not in err
    assert not any("hook" in line for line in out)
    assert not any(call["args"][:2] == ["queue", "create"] for call in calls())
    assert execs == []


SHORT = ["--wait-seconds", "0.5", "--poll-seconds", "0"]


@pytest.mark.parametrize(
    "other",
    [
        {"main_lead": {"sessionStatus": "exited"}},
        {"operator_agent": {"sessionStatus": "detached", "startupStatus": "attention_required",
                            "agentActivity": {"state": "unknown", "reason": "no_runtime_hook"}}},
    ],
    ids=["a Claude seat down", "a dead Codex seat"],
)
def test_codex_is_not_asked_while_another_seat_is_down(fake_codex, fake_rig, capsys, other):
    set_responses, calls, execs = fake_rig
    set_responses(held(QUEUE_WORKER, **other))
    fake_codex.hooks(ONE_CHANGED)
    name = {"main_lead": "main-lead@hq", "operator_agent": OPERATOR_AGENT}[next(iter(other))]

    assert rigs_up.main(SHORT) == 1

    fails_as_today(execs, calls, capsys, QUEUE_WORKER, name)
    assert fake_codex.starts() == 0


def test_codex_is_asked_once_the_other_seat_is_up(fake_codex, fake_rig, capsys):
    set_responses, _, execs = fake_rig
    slow = held(QUEUE_WORKER, main_lead={"sessionStatus": "exited"})
    set_responses(slow, slow, slow, slow, held(QUEUE_WORKER))
    fake_codex.hooks(ONE_CHANGED)

    assert rigs_up.main(ARGS) == 0

    assert f"rigs-up: {CHANGED_LINE}" in printed(capsys)[0]
    assert execs == [["herdr"]]
    assert fake_codex.asked() == 1


@pytest.mark.parametrize(
    "name, values",
    [
        (QUEUE_WORKER, {**HELD, "sessionStatus": "detached",
                        "agentActivity": {"state": "unknown", "reason": "no_runtime_hook"}}),
        (QUEUE_WORKER, {**HELD, "sessionStatus": "detached"}),
        (QUEUE_WORKER, {**HELD, "agentActivity": None}),
        (QUEUE_WORKER, {**HELD, "agentActivity": {}}),
        ("main-lead@hq", HELD),
    ],
    ids=["detached with the old error", "detached with the held reason", "no activity", "empty activity", "a Claude seat"],
)
def test_a_seat_that_is_not_held_does_not_ask_codex(fake_codex, fake_rig, capsys, name, values):
    set_responses, calls, execs = fake_rig
    set_responses(changed({name}, **values))
    fake_codex.hooks(ONE_CHANGED)

    assert rigs_up.main(SHORT) == 1

    fails_as_today(execs, calls, capsys, name)
    assert fake_codex.starts() == 0


def test_a_seat_with_no_activity_field_is_not_held(fake_codex, fake_rig, capsys):
    set_responses, calls, execs = fake_rig
    seats = changed({QUEUE_WORKER}, **HELD)
    for seat in seats:
        if seat["canonicalSessionName"] == QUEUE_WORKER:
            del seat["agentActivity"]
    set_responses(seats)

    assert rigs_up.main(SHORT) == 1

    fails_as_today(execs, calls, capsys, QUEUE_WORKER)
    assert fake_codex.starts() == 0


@pytest.mark.parametrize("listed", [TRUSTED, []], ids=["every hook trusted", "no hooks"])
def test_nothing_to_review_keeps_waiting_and_asks_once(fake_codex, fake_rig, capsys, listed):
    set_responses, calls, execs = fake_rig
    set_responses(held(QUEUE_WORKER))
    fake_codex.hooks(listed)

    assert rigs_up.main(SHORT) == 1

    fails_as_today(execs, calls, capsys, QUEUE_WORKER)
    assert fake_codex.asked() == 1


def test_a_held_seat_that_comes_up_finishes_as_today(fake_codex, fake_rig, capsys):
    set_responses, calls, _ = fake_rig
    set_responses(held(QUEUE_WORKER), held(QUEUE_WORKER), held(QUEUE_WORKER), ALL_UP)

    assert rigs_up.main(ARGS) == 0

    assert f"rigs-up: step 3 of 4: {NORMAL}" in printed(capsys)[0]
    assert row(calls)[0] == "rigs-up: start done"
    assert fake_codex.asked() == 1


@pytest.mark.parametrize("fault", ["error", "exit", "noresult", "notjson", "notutf8", "silent", "absent"])
def test_codex_that_cannot_tell_changes_nothing(fake_codex, fake_rig, capsys, monkeypatch, tmp_path, fault):
    set_responses, calls, execs = fake_rig
    set_responses(held(QUEUE_WORKER))
    fake_codex.hooks(ONE_CHANGED)
    monkeypatch.setattr(rigs_up, "HOOK_LIST_SECONDS", 1, raising=False)
    if fault == "absent":
        fake_codex.path.unlink()
        monkeypatch.setenv("PATH", str(tmp_path))
    else:
        monkeypatch.setenv("FAKE_CODEX", fault)
    started = time.monotonic()

    assert rigs_up.main(SHORT) == 1

    # The silent one sleeps for 20 seconds, so this is the limit that ended it.
    assert time.monotonic() - started < 10
    fails_as_today(execs, calls, capsys, QUEUE_WORKER)
    assert len(fake_codex.pids()) == {"silent": 2, "absent": 0}.get(fault, 1)
    deadline = time.monotonic() + 5
    while any(running(pid) for pid in fake_codex.pids()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert [pid for pid in fake_codex.pids() if running(pid)] == []


def running(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return state != "Z"


def test_a_running_herdr_keeps_its_sentence_on_the_first_line(fake_codex, fake_rig, fake_herdr):
    set_responses, calls, execs = fake_rig
    reply, _ = fake_herdr
    reply((FIXTURES / "herdr-status-server-running.json").read_text())
    set_responses(held(QUEUE_WORKER))
    fake_codex.hooks(ONE_CHANGED)

    assert rigs_up.main(ARGS) == 0

    assert row(calls)[1].splitlines()[0].endswith("herdr is already running, so it was left as it is.")
    assert execs == []
