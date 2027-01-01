"""Behaviour of the one-pass Codex usage follower (slice cases C1-C21)."""

import json
import os
import shlex
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import codex_limits


REAL_RUN = codex_limits.subprocess.run
T = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)
STAMP = "2026-12-11T12:00:00Z"
RESET = "2026-12-11T13:00:00Z"
SEAT = "p-builder@r"
ROW = "qitem-test"


@pytest.fixture(autouse=True)
def inside_dev_marker(monkeypatch):
    original = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == Path("/run/.containerenv"):
            return 'name="dev"\n'
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


@pytest.fixture
def host_restart(monkeypatch):
    calls = []
    inside_calls = []
    monkeypatch.setattr(codex_limits, "_inside_dev", lambda: False, raising=False)
    monkeypatch.setenv("PATH", "/p")
    monkeypatch.setattr(
        codex_limits.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append((command, kwargs)) or SimpleNamespace(returncode=0)
        ),
    )
    monkeypatch.setattr(
        codex_limits,
        "latest_records",
        lambda home: inside_calls.append("usage") or (None, None),
    )
    monkeypatch.setattr(
        codex_limits,
        "declared_codex",
        lambda rigs: inside_calls.append("declared") or set(),
    )
    monkeypatch.setattr(
        codex_limits, "seats", lambda: inside_calls.append("seats") or []
    )
    monkeypatch.setattr(
        codex_limits, "run_pass", lambda *args: inside_calls.append("pass")
    )
    return calls, inside_calls


@pytest.mark.parametrize("exit_code", [0, 3])
def test_host_pass_restarts_before_usage_read(
    host_restart, monkeypatch, exit_code, capsys
):
    calls, inside_calls = host_restart
    monkeypatch.setattr(
        codex_limits.subprocess,
        "run",
        lambda command, **kwargs: (
            calls.append((command, kwargs)) or SimpleNamespace(returncode=exit_code)
        ),
    )
    result = codex_limits.main(["pass"])
    assert calls == [
        (
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                "env",
                "PATH=/p",
                os.path.realpath(codex_limits.__file__),
                "pass",
            ],
            {"check": False},
        )
    ]
    assert result == exit_code
    assert inside_calls == []
    assert capsys.readouterr() == ("", "")


def test_host_restart_preserves_explicit_arguments(host_restart):
    calls, _ = host_restart
    codex_limits.main(["status", "--codex-home", "/x"])
    assert calls
    assert calls[0][0][-3:] == ["status", "--codex-home", "/x"]


def test_host_restart_preserves_claude_tier_arguments(host_restart):
    calls, inside_calls = host_restart
    flags = ["--claude-model", "claude-sonnet-5-6", "--claude-effort", "medium"]
    assert codex_limits.main(["pass", *flags]) == 0
    assert calls[0][0][-5:] == ["pass", *flags]
    assert inside_calls == []


def test_host_restart_uses_process_arguments_when_omitted(host_restart, monkeypatch):
    import sys

    calls, _ = host_restart
    monkeypatch.setattr(sys, "argv", ["codex-limits", "pass"])
    codex_limits.main()
    assert calls
    assert calls[0][0][-1] == "pass"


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
    assert hasattr(codex_limits, "_inside_dev")
    assert codex_limits._inside_dev() is expected


def record(when, kind, *, primary=None, secondary=None, limit_id="codex"):
    payload = {"type": kind}
    if kind == "token_count":
        payload["rate_limits"] = {
            "limit_id": limit_id,
            "primary": primary,
            "secondary": secondary,
        }
    else:
        payload["error"] = {"codex_error_info": "usage_limit_exceeded"}
    return {
        "timestamp": when.isoformat().replace("+00:00", "Z"),
        "type": "event_msg",
        "payload": payload,
    }


def window(used, reset, minutes=300):
    return {
        "used_percent": used,
        "resets_at": int(reset.timestamp()),
        "window_minutes": minutes,
    }


def seat(**changes):
    value = {
        "rigName": "r",
        "logicalId": "p.builder",
        "canonicalSessionName": SEAT,
        "runtime": "codex",
        "sessionStatus": "running",
        "activity": "idle",
        "assignedWorkCount": 0,
        "intentionallyStopped": False,
    }
    value.update(changes)
    return value


def owner():
    return seat(
        logicalId="p.owner", canonicalSessionName="p-owner@r", runtime="claude-code"
    )


class Rig:
    def __init__(
        self, monkeypatch, seats=(), row=None, fail_ps=False, fail_switch=False
    ):
        self.calls = []
        self.hangs = []
        self.late_output = ""
        self.limits = []
        self.seats = list(seats)
        self.row = row
        self.fail_ps = fail_ps
        self.fail_switch = fail_switch
        self.switch_output = None
        self.transitions = []
        self.ps_output = None
        self.queue_output = None
        self.transitions_output = None
        self.queue_rc = 0
        self.transitions_rc = 0
        self.database_path = None
        self.config_rc = 0
        monkeypatch.setattr(codex_limits.subprocess, "run", self.run)

    def run(self, command, **kwargs):
        if any(command[1 : 1 + len(prefix)] == prefix for prefix in self.hangs):
            self.calls.append(command)
            # A call with no limit gets this answer, late.
            return REAL_RUN(["sh", "-c", 'sleep 3; printf %s "$1"', "sh", self.late_output], **kwargs)
        self.limits.append(kwargs.pop("timeout", None))
        assert kwargs == {
            "stdin": codex_limits.subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "check": False,
        }
        assert command[0] == "rig"
        self.calls.append(command)
        if command[1:4] == ["config", "get", "db.path"]:
            return SimpleNamespace(
                returncode=self.config_rc,
                stdout=str(self.database_path) if self.database_path else "",
                stderr="config failed" if self.config_rc else "",
            )
        if command[1] == "ps":
            assert command == ["rig", "ps", "--nodes", "-A", "--json"]
            return SimpleNamespace(
                returncode=int(self.fail_ps),
                stdout=self.ps_output
                if self.ps_output is not None
                else json.dumps({"entries": self.seats}),
                stderr="ps failed" if self.fail_ps else "",
            )
        if command[1:3] == ["queue", "list"]:
            assert command == [
                "rig",
                "queue",
                "list",
                "--state",
                "in-progress",
                "--full",
                "-A",
                "--json",
            ]
            rows = (
                []
                if self.row is None
                else [
                    {
                        "qitemId": self.row,
                        "destinationSession": SEAT,
                        "state": "in-progress",
                        "claimedAt": STAMP,
                    }
                ]
            )
            return SimpleNamespace(
                returncode=self.queue_rc,
                stdout=self.queue_output
                if self.queue_output is not None
                else json.dumps(rows),
                stderr="queue failed" if self.queue_rc else "",
            )
        if command[1:3] == ["queue", "transitions"]:
            assert command == ["rig", "queue", "transitions", ROW, "--full", "--json"]
            return SimpleNamespace(
                returncode=self.transitions_rc,
                stdout=self.transitions_output
                if self.transitions_output is not None
                else json.dumps(self.transitions),
                stderr="transitions failed" if self.transitions_rc else "",
            )
        if command[:3] == ["rig", "seat", "set-runtime"]:
            return SimpleNamespace(
                returncode=int(self.fail_switch),
                stdout=self.switch_output
                if self.switch_output is not None
                else ""
                if self.fail_switch
                else f"Switched {SEAT} (switch 01SWITCH)",
                stderr="switch failed" if self.fail_switch else "",
            )
        if command[:3] == ["rig", "queue", "update"]:
            note = command[command.index("--note") + 1]
            self.transitions.append(
                {"actorSession": "codex-limits@external", "transitionNote": note}
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    (home / "config.toml").parent.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(
        "[notice]\nhide_rate_limit_model_nudge = true\n", encoding="utf-8"
    )
    sessions = home / "sessions" / "2026" / "12" / "11"
    sessions.mkdir(parents=True)
    rigs = tmp_path / "rigs"
    rigs.mkdir()
    (rigs / "r.yaml").write_text(
        "name: r\npods:\n  - id: p\n    members:\n      - id: builder\n        runtime: codex\n",
        encoding="utf-8",
    )
    rig = Rig(monkeypatch)
    database = tmp_path / "openrig.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute(
            "CREATE TABLE seat_runtime_switches (canonical_session TEXT, "
            "from_runtime TEXT, to_runtime TEXT, phase TEXT, created_at TEXT)"
        )
        connection.commit()
    rig.database_path = database

    def write(index, lines, mtime=None):
        path = sessions / f"rollout-{index}.jsonl"
        path.write_text(
            "\n".join(
                json.dumps(line) if isinstance(line, dict) else line for line in lines
            )
            + "\n",
            encoding="utf-8",
        )
        os.utime(path, (mtime or T.timestamp(), mtime or T.timestamp()))
        return path

    def call(action="status", now=T):
        return codex_limits.main(
            [action, "--codex-home", str(home), "--rigs-dir", str(rigs)], now=now
        )

    return home, rigs, rig, write, call


def switch_row(rig, session, source, target, phase, when):
    with closing(sqlite3.connect(rig.database_path)) as connection:
        connection.execute(
            "INSERT INTO seat_runtime_switches VALUES (?, ?, ?, ?, ?)",
            (session, source, target, phase, when),
        )
        connection.commit()


def switches(rig):
    return [call for call in rig.calls if call[1:3] == ["seat", "set-runtime"]]


def kernel_seat(**changes):
    return seat(
        rigName="kernel",
        logicalId="queue.worker",
        canonicalSessionName="queue-worker@kernel",
        **changes,
    )


def tier_call(setup, action="pass", *flags):
    home, rigs, _, _, _ = setup
    try:
        return codex_limits.main(
            [action, "--codex-home", str(home), "--rigs-dir", str(rigs), *flags],
            now=T,
        )
    except SystemExit as exc:
        return exc.code


def test_s04_claude_move_carries_both_tier_flags(setup):
    _, _, rig, write, _ = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert (
        tier_call(
            setup,
            "pass",
            "--claude-model",
            "claude-sonnet-5-6",
            "--claude-effort",
            "medium",
        )
        == 0
    )
    assert switches(rig) == [
        [
            "rig",
            "seat",
            "set-runtime",
            SEAT,
            "--runtime",
            "claude-code",
            "--reason",
            f"Codex limited until {RESET} UTC",
            "--model",
            "claude-sonnet-5-6",
            "--effort",
            "medium",
        ]
    ]


@pytest.mark.parametrize(
    ("flag", "value", "tail"),
    [
        ("--claude-model", "claude-sonnet-5-6", ["--model", "claude-sonnet-5-6"]),
        ("--claude-effort", "medium", ["--effort", "medium"]),
    ],
)
def test_s04_independent_tier_flags(setup, flag, value, tail):
    _, _, rig, write, _ = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert tier_call(setup, "pass", flag, value) == 0
    assert switches(rig)[0][6:] == [
        "--reason",
        f"Codex limited until {RESET} UTC",
        *tail,
    ]


def test_s04_repeated_flags_use_last_value(setup):
    _, _, rig, write, _ = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert (
        tier_call(
            setup,
            "pass",
            "--claude-model",
            "old",
            "--claude-model",
            "claude-sonnet-5-6",
            "--claude-effort",
            "low",
            "--claude-effort",
            "medium",
        )
        == 0
    )
    assert switches(rig)[0][-4:] == [
        "--model",
        "claude-sonnet-5-6",
        "--effort",
        "medium",
    ]


def test_s04_codex_return_omits_claude_tier(setup, capsys):
    _, _, rig, _, _ = setup
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert (
        tier_call(
            setup,
            "pass",
            "--claude-model",
            "claude-sonnet-5-6",
            "--claude-effort",
            "medium",
        )
        == 0
    )
    assert switches(rig) == [
        [
            "rig",
            "seat",
            "set-runtime",
            SEAT,
            "--runtime",
            "codex",
            "--reason",
            "no Codex usage records found",
        ]
    ]
    message = f"Moved {SEAT} to codex: no Codex usage records found; switch 01SWITCH."
    assert capsys.readouterr().out == message + "\n"
    assert [c for c in rig.calls if c[1] == "send"] == [
        ["rig", "send", "--verify", "p-owner@r", message]
    ]


@pytest.mark.parametrize("flag", ["--claude-model", "--claude-effort"])
def test_s04_empty_tier_value_is_usage_error_before_rig(setup, capsys, flag):
    _, _, rig, _, _ = setup
    assert tier_call(setup, "pass", flag, "") == 2
    assert rig.calls == []
    error = capsys.readouterr().err
    assert error.splitlines()[-1] == f"codex-limits: error: {flag} value is empty"
    assert "unrecognized arguments" not in error


def test_s04_status_reports_tier_or_defaults(setup, capsys):
    assert (
        tier_call(
            setup,
            "status",
            "--claude-model",
            "claude-sonnet-5-6",
            "--claude-effort",
            "medium",
        )
        == 0
    )
    assert capsys.readouterr().out.splitlines()[:2] == [
        "not limited",
        "claude tier: claude-sonnet-5-6, medium",
    ]
    assert tier_call(setup, "status") == 0
    assert capsys.readouterr().out.splitlines()[:2] == [
        "not limited",
        "claude tier: default, default",
    ]


def test_s04_move_note_names_model_and_keeps_resume_nudge(setup, capsys):
    _, _, rig, write, _ = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    rig.row = ROW
    assert (
        tier_call(
            setup,
            "pass",
            "--claude-model",
            "claude-sonnet-5-6",
            "--claude-effort",
            "medium",
        )
        == 0
    )
    message = f"Moved {SEAT} to claude-code (claude-sonnet-5-6): Codex limited until {RESET} UTC; switch 01SWITCH."
    assert capsys.readouterr().out == message + "\n"
    assert next(c for c in rig.calls if c[1:3] == ["queue", "update"])[-1] == message
    assert next(c for c in rig.calls if c[1] == "send") == [
        "rig",
        "send",
        "--verify",
        SEAT,
        f"Codex hit its usage limit and this seat is now on Claude. Resume {ROW}.",
    ]


def test_s04_refused_model_keeps_failure_note_and_backoff(setup, capsys):
    _, _, rig, write, _ = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    rig.row = ROW
    rig.fail_switch = True
    flags = ("--claude-model", "refused-model", "--claude-effort", "medium")
    assert tier_call(setup, "pass", *flags) == 0
    assert capsys.readouterr() == (
        f"refused {SEAT} to claude-code\n",
        f"Refused {SEAT} to claude-code: switch failed\n",
    )
    assert next(c for c in rig.calls if c[1:3] == ["queue", "update"])[-1] == (
        f"Failed to move to claude-code: Codex limited until {RESET} UTC; switch failed"
    )
    switch_row(rig, SEAT, "codex", "claude-code", "abandoned", STAMP)
    rig.calls.clear()
    assert tier_call(setup, "pass", *flags) == 0
    assert switches(rig) == []
    assert (
        capsys.readouterr().out
        == f"backing off {SEAT} to claude-code until 2026-12-11T12:05:00Z\n"
    )


def test_s03_every_codex_seat_moves_to_claude_without_owner(setup, capsys):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [kernel_seat()]
    assert call("pass") == 0
    assert switches(rig) == [
        [
            "rig",
            "seat",
            "set-runtime",
            "queue-worker@kernel",
            "--runtime",
            "claude-code",
            "--reason",
            f"Codex limited until {RESET} UTC",
        ]
    ]
    assert not any(item[1] == "send" for item in rig.calls)


def test_s03_history_returns_undeclared_seat_but_latest_reverse_does_not(setup):
    _, _, rig, _, call = setup
    rig.seats = [kernel_seat(runtime="claude-code")]
    switch_row(rig, "queue-worker@kernel", "codex", "claude-code", "finished", STAMP)
    assert call("pass") == 0
    assert switches(rig)[0][3:6] == ["queue-worker@kernel", "--runtime", "codex"]
    rig.calls.clear()
    switch_row(
        rig,
        "queue-worker@kernel",
        "claude-code",
        "codex",
        "finished",
        "2026-12-11T12:01:00Z",
    )
    assert call("pass") == 0
    assert switches(rig) == []


def test_s03_declared_seat_returns_with_empty_history(setup):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    assert call("pass") == 0
    assert switches(rig)[0][3:6] == [SEAT, "--runtime", "codex"]


def test_s03_invalid_team_file_does_not_hide_later_valid_team(setup):
    _, rigs, rig, _, call = setup
    (rigs / "a.yaml").write_text("invalid\n", encoding="utf-8")
    rig.seats = [seat(runtime="claude-code")]
    assert call("pass") == 0
    assert [item[3:6] for item in switches(rig)] == [[SEAT, "--runtime", "codex"]]


@pytest.mark.parametrize(
    ("config_rc", "database_path", "warning"),
    [
        (1, "present", "config failed"),
        (0, None, "database path missing"),
    ],
)
def test_s03_history_path_failure_reports_exact_reason(
    setup, capsys, config_rc, database_path, warning
):
    _, _, rig, _, call = setup
    rig.config_rc = config_rc
    if database_path is None:
        rig.database_path = None
    assert call("status") == 0
    assert capsys.readouterr().err == f"switch history unavailable: {warning}\n"


def test_s03_default_team_directory_controls_return(setup, monkeypatch, tmp_path):
    home, _, rig, _, _ = setup
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    default_rigs = tmp_path / "Documents" / "workflow-engine" / "rigs"
    default_rigs.mkdir(parents=True)
    (default_rigs / "r.yaml").write_text(
        "name: r\npods:\n  - id: p\n    members:\n      - id: builder\n"
        "        runtime: codex\n",
        encoding="utf-8",
    )
    rig.seats = [seat(runtime="claude-code")]
    assert codex_limits.main(["pass", "--codex-home", str(home)], now=T) == 0
    assert [item[3:6] for item in switches(rig)] == [[SEAT, "--runtime", "codex"]]


@pytest.mark.parametrize(
    ("filters", "expected"),
    [(["r"], [SEAT]), (["r", "kernel"], [SEAT, "queue-worker@kernel"])],
)
def test_s03_repeatable_rig_filter(setup, filters, expected):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat(), kernel_seat()]
    args = ["pass", "--codex-home", str(setup[0]), "--rigs-dir", str(setup[1])]
    for name in filters:
        args.extend(["--rig", name])
    assert codex_limits.main(args, now=T) == 0
    assert [item[3] for item in switches(rig)] == expected


def test_s03_status_rig_filter_excludes_other_rigs(setup, capsys):
    home, rigs, rig, write, _ = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat(), kernel_seat()]
    assert (
        codex_limits.main(
            [
                "status",
                "--codex-home",
                str(home),
                "--rigs-dir",
                str(rigs),
                "--rig",
                "kernel",
            ],
            now=T,
        )
        == 0
    )
    assert capsys.readouterr().out == (
        f"limited until {RESET}\nclaude tier: default, default\n"
        "would move queue-worker@kernel to claude-code\n"
        "model nudge hidden\n"
    )


def test_s03_history_connection_rejects_writes(setup, monkeypatch):
    _, _, rig, _, call = setup
    original_connect = sqlite3.connect
    observed = []

    def inspect_connection(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        observed.append((args, kwargs))
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE should_not_exist (value TEXT)")
        return connection

    monkeypatch.setattr(codex_limits.sqlite3, "connect", inspect_connection)
    assert call("status") == 0
    assert observed == [((f"file:{rig.database_path}?mode=ro",), {"uri": True})]


@pytest.mark.parametrize(
    ("count", "age_minutes", "expected_wait", "skipped"),
    [
        (1, 4, 5, True),
        (1, 6, 5, False),
        (3, 19, 20, True),
        (3, 21, 20, False),
        (10, 359, 360, True),
        (10, 361, 360, False),
    ],
)
def test_s03_backoff_uses_exponential_wait_and_cap(
    setup, capsys, count, age_minutes, expected_wait, skipped
):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    newest = T - timedelta(minutes=age_minutes)
    for index in range(count):
        switch_row(
            rig,
            SEAT,
            "claude-code",
            "codex",
            "abandoned",
            (newest - timedelta(seconds=count - index - 1))
            .isoformat()
            .replace("+00:00", "Z"),
        )
    assert call("pass") == 0
    output = capsys.readouterr().out
    if skipped:
        assert switches(rig) == []
        assert (
            output
            == f"backing off {SEAT} to codex until {codex_limits.utc(newest + timedelta(minutes=expected_wait))}\n"
        )
    else:
        assert len(switches(rig)) == 1


def test_s03_backoff_ends_at_exact_deadline(setup, capsys):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    switch_row(rig, SEAT, "claude-code", "codex", "abandoned", "2026-12-11T11:55:00Z")
    assert call("pass") == 0
    assert [item[3:6] for item in switches(rig)] == [[SEAT, "--runtime", "codex"]]
    assert "backing off" not in capsys.readouterr().out


def test_s03_backoff_one_seat_does_not_hide_another(setup):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code"), kernel_seat(runtime="claude-code")]
    switch_row(rig, SEAT, "claude-code", "codex", "abandoned", "2026-12-11T11:59:00Z")
    switch_row(rig, "queue-worker@kernel", "codex", "claude-code", "finished", STAMP)
    assert call("pass") == 0
    assert [item[3:6] for item in switches(rig)] == [
        ["queue-worker@kernel", "--runtime", "codex"]
    ]


def test_s03_status_shows_backoff_in_place_of_move(setup, capsys):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    switch_row(rig, SEAT, "claude-code", "codex", "abandoned", "2026-12-11T11:59:00Z")
    assert call("status") == 0
    assert capsys.readouterr().out == (
        "not limited\nclaude tier: default, default\nbacking off p-builder@r to codex until 2026-12-11T12:04:00Z\n"
        "model nudge hidden\n"
    )


def test_s03_finished_resets_backoff_and_other_target_does_not_count(setup):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    switch_row(rig, SEAT, "claude-code", "codex", "abandoned", "2026-12-11T11:59:00Z")
    switch_row(rig, SEAT, "codex", "claude-code", "finished", "2026-12-11T11:59:30Z")
    switch_row(rig, SEAT, "codex", "claude-code", "abandoned", "2026-12-11T11:59:45Z")
    assert call("pass") == 0
    assert len(switches(rig)) == 1


def test_s03_abandoned_row_at_finished_time_does_not_count(setup, capsys):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    switch_row(rig, SEAT, "codex", "claude-code", "finished", "2026-12-11T11:59:00Z")
    switch_row(rig, SEAT, "claude-code", "codex", "abandoned", "2026-12-11T11:59:00Z")
    assert call("pass") == 0
    assert [item[3:6] for item in switches(rig)] == [[SEAT, "--runtime", "codex"]]
    assert "backing off" not in capsys.readouterr().out


def test_s03_invalid_history_timestamp_does_not_back_off(setup):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    switch_row(rig, SEAT, "claude-code", "codex", "abandoned", "invalid")
    assert call("pass") == 0
    assert [item[3:6] for item in switches(rig)] == [[SEAT, "--runtime", "codex"]]


@pytest.mark.parametrize("broken", ["config", "missing", "schema"])
def test_s03_history_unavailable_falls_back_once(setup, capsys, broken):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code"), kernel_seat(runtime="claude-code")]
    switch_row(rig, "queue-worker@kernel", "codex", "claude-code", "finished", STAMP)
    if broken == "config":
        rig.config_rc = 1
    elif broken == "missing":
        rig.database_path = rig.database_path.with_name("missing.sqlite")
    else:
        with closing(sqlite3.connect(rig.database_path)) as connection:
            connection.execute("DROP TABLE seat_runtime_switches")
            connection.execute(
                "CREATE TABLE seat_runtime_switches (canonical_session TEXT)"
            )
            connection.commit()
    assert call("pass") == 0
    captured = capsys.readouterr()
    assert captured.err.count("switch history unavailable:") == 1
    assert [item[3] for item in switches(rig)] == [SEAT]


@pytest.mark.parametrize(
    ("contents", "line"),
    [
        ("[notice]\nhide_rate_limit_model_nudge = true\n", "model nudge hidden"),
        ("[notice]\nhide_rate_limit_model_nudge = false\n", "model nudge shown"),
        ("[notice]\nother = true\n", "model nudge shown"),
        ("invalid = [\n", "model nudge shown"),
        (None, "model nudge shown"),
    ],
)
def test_s03_model_nudge_status_and_pass(setup, capsys, contents, line):
    home, _, rig, _, call = setup
    if contents is not None:
        (home / "config.toml").write_text(contents, encoding="utf-8")
    else:
        (home / "config.toml").unlink()
    assert call("status") == 0
    assert (
        capsys.readouterr().out
        == f"not limited\nclaude tier: default, default\n{line}\n"
    )
    assert call("pass") == 0
    warning = "warning: Codex may stop seats at its switch-model menu; set [notice] hide_rate_limit_model_nudge = true\n"
    assert capsys.readouterr().err == ("" if line == "model nudge hidden" else warning)


def test_s03_undecodable_config_counts_as_nudge_shown(setup, capsys):
    home, _, _, _, call = setup
    (home / "config.toml").write_bytes(b"\xff")
    assert call("status") == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge shown\n"
    )


def test_c1_primary_full_until_reset(setup, capsys):
    _, _, _, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_c2_expired_reset_is_clear(setup, capsys):
    _, _, _, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    assert call(now=T + timedelta(hours=1, seconds=1)) == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_c3_secondary_full_controls_later_reset(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(
                T,
                "token_count",
                primary=window(40, T + timedelta(hours=1)),
                secondary=window(100, T + timedelta(days=3)),
            )
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "limited until 2026-12-14T12:00:00Z\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_c4_error_uses_future_primary_reset(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(
                T - timedelta(minutes=1),
                "token_count",
                primary=window(95, T + timedelta(hours=2)),
            ),
            record(T, "task_complete"),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "limited until 2026-12-11T14:00:00Z\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_c5_error_uses_window_duration_when_reset_past(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(
                T - timedelta(minutes=1),
                "token_count",
                primary=window(95, T - timedelta(minutes=1)),
            ),
            record(T, "task_complete"),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "limited until 2026-12-11T17:00:00Z\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_c6_new_clear_record_ends_error(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(T - timedelta(minutes=1), "task_complete"),
            record(T, "token_count", primary=window(0, T + timedelta(hours=5))),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_c7_premium_null_windows_ignored(setup, capsys):
    _, _, _, write, call = setup
    write(1, [record(T, "token_count", limit_id="premium")])
    assert call() == 0
    assert capsys.readouterr() == (
        "not limited\nclaude tier: default, default\nmodel nudge hidden\n",
        "",
    )


def test_c8_reads_older_file_and_skips_junk(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))],
        T.timestamp(),
    )
    write(
        2, ["not json", {"timestamp": STAMP, "type": "event_msg"}], T.timestamp() + 10
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_c9_does_not_open_older_files(setup, monkeypatch):
    _, _, _, write, call = setup
    for n in range(10):
        write(
            n,
            [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))],
            T.timestamp() - 9 + n,
        )
    original = Path.open
    opened = []

    def counting_open(path, *args, **kwargs):
        if path.name.startswith("rollout-"):
            opened.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert call() == 0
    assert opened == ["rollout-9.jsonl"]


def test_c10_limited_switch_notes_row_and_resumes(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    rig.row = ROW
    assert call("pass") == 0
    commands = rig.calls
    assert [c[0:3] for c in commands].count(["rig", "seat", "set-runtime"]) == 1
    switch = next(c for c in commands if c[1:3] == ["seat", "set-runtime"])
    assert switch[:5] == ["rig", "seat", "set-runtime", SEAT, "--runtime"]
    assert switch[5] == "claude-code"
    assert switch[6:] == ["--reason", f"Codex limited until {RESET} UTC"]
    note = next(c for c in commands if c[1:3] == ["queue", "update"])
    assert note[:6] == [
        "rig",
        "queue",
        "update",
        ROW,
        "--source",
        "codex-limits@external",
    ]
    assert RESET in note[-1] and "01SWITCH" in note[-1] and "claude-code" in note[-1]
    send = next(c for c in commands if c[1] == "send")
    assert send[:3] == ["rig", "send", "--verify"] and send[3] == SEAT
    assert ROW in send[-1] and "usage limit" in send[-1]


def test_limited_switch_note_uses_utc_in_non_utc_timezone(setup, monkeypatch):
    _, _, rig, write, call = setup
    reset = datetime(2026, 12, 11, 12, 46, 17, tzinfo=timezone.utc)
    write(1, [record(T, "token_count", primary=window(100, reset))])
    rig.seats = [seat()]
    rig.row = ROW

    try:
        with monkeypatch.context() as zone:
            zone.setenv("TZ", "EST+5")
            time.tzset()
            assert call("pass") == 0
    finally:
        time.tzset()

    expected = "Codex limited until 2026-12-11T12:46:17Z UTC"
    switch = next(c for c in rig.calls if c[1:3] == ["seat", "set-runtime"])
    note = next(c for c in rig.calls if c[1:3] == ["queue", "update"])
    assert switch[switch.index("--reason") + 1] == expected
    assert expected in note[note.index("--note") + 1]


def test_c11_working_codex_seat_waits(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat(activity="working")]
    assert call("pass") == 0
    assert not any(c[1] in {"seat", "send"} for c in rig.calls)


def test_c12_undeclared_codex_seat_moves_to_claude(setup):
    _, rigs, rig, write, call = setup
    (rigs / "r.yaml").write_text(
        "name: r\npods:\n  - id: p\n    members:\n      - id: builder\n        runtime: claude-code\n",
        encoding="utf-8",
    )
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert call("pass") == 0
    assert [item[3:6] for item in switches(rig)] == [[SEAT, "--runtime", "claude-code"]]


def test_c13_clear_idle_claude_seat_returns_and_informs_owner(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(12, T + timedelta(hours=5)))])
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("pass") == 0
    switch = next(c for c in rig.calls if c[1:3] == ["seat", "set-runtime"])
    assert switch[3:6] == [SEAT, "--runtime", "codex"]
    assert switch[6:] == ["--reason", f"Codex usage 12% at {STAMP} UTC"]
    sends = [c for c in rig.calls if c[1] == "send"]
    assert len(sends) == 1 and sends[0][:4] == ["rig", "send", "--verify", "p-owner@r"]


@pytest.mark.parametrize("changes", [{"assignedWorkCount": 1}, {"activity": "working"}])
def test_c14_c15_busy_claude_seat_waits(setup, changes):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code", **changes)]
    assert call("pass") == 0
    assert not any(c[1] == "seat" for c in rig.calls)


@pytest.mark.parametrize(
    "changes", [{"sessionStatus": "exited"}, {"intentionallyStopped": True}]
)
def test_c16_stopped_seat_is_never_touched(setup, changes):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat(**changes)]
    assert call("pass") == 0
    assert not any(c[1] in {"seat", "send"} for c in rig.calls)


def test_c17_failure_note_is_deduplicated(setup, capsys):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    rig.row = ROW
    rig.fail_switch = True
    assert call("pass") == 0
    assert "switch failed" in capsys.readouterr().err
    assert len([c for c in rig.calls if c[1:3] == ["queue", "update"]]) == 1
    note_command = next(c for c in rig.calls if c[1:3] == ["queue", "update"])
    assert note_command[3] == ROW
    assert (
        note_command[-1]
        == f"Failed to move to claude-code: Codex limited until {RESET} UTC; switch failed"
    )
    assert call("pass") == 0
    assert len([c for c in rig.calls if c[1:3] == ["queue", "update"]]) == 1


def test_c18_bad_yaml_does_not_hide_valid_member(setup, capsys):
    _, rigs, rig, write, call = setup
    (rigs / "bad.yaml").write_text("pods: [\n", encoding="utf-8")
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert call("pass") == 0
    captured = capsys.readouterr()
    assert "bad.yaml" in captured.err and captured.err.count("bad.yaml") == 1
    assert any(c[1:3] == ["seat", "set-runtime"] for c in rig.calls)


def test_c19_no_moves_prints_nothing(setup, capsys):
    _, _, rig, _, call = setup
    rig.seats = [seat()]
    assert call("pass") == 0
    assert capsys.readouterr() == ("", "")


def test_c20_failed_seat_list_stops_pass(setup, capsys):
    _, _, rig, _, call = setup
    rig.fail_ps = True
    assert call("pass") != 0
    assert capsys.readouterr().err == "could not read rig seat list\n"
    assert not any(c[1] == "seat" for c in rig.calls)


def test_c21_status_is_read_only_and_lists_candidate(setup, capsys):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nwould move {SEAT} to claude-code\nmodel nudge hidden\n"
    )
    assert not any(c[1] in {"seat", "queue", "send"} for c in rig.calls)


def test_c22_no_records_return_to_codex_with_honest_basis(setup):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("pass") == 0
    assert any(c[1:3] == ["seat", "set-runtime"] and c[5] == "codex" for c in rig.calls)
    sends = [c for c in rig.calls if c[1] == "send"]
    assert len(sends) == 1
    assert sends[0][:4] == ["rig", "send", "--verify", "p-owner@r"]
    assert (
        sends[0][-1]
        == f"Moved {SEAT} to codex: no Codex usage records found; switch 01SWITCH."
    )


@pytest.mark.parametrize("row", [ROW, None])
def test_successful_switch_without_id_reports_unknown_in_record_or_owner_line(
    setup, row, capsys
):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code"), owner()]
    rig.row = row
    rig.switch_output = "Switched runtime"

    assert call("pass") == 0
    expected = f"Moved {SEAT} to codex: no Codex usage records found; switch unknown."
    assert capsys.readouterr().out == expected + "\n"
    if row:
        notes = [c for c in rig.calls if c[1:3] == ["queue", "update"]]
        assert len(notes) == 1 and notes[0][-1] == expected
    else:
        sends = [c for c in rig.calls if c[1] == "send"]
        assert len(sends) == 1 and sends[0][-1] == expected


def test_c23_recent_usage_basis_in_owner_line(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(12, T + timedelta(hours=5)))])
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("pass") == 0
    sends = [c for c in rig.calls if c[1] == "send"]
    assert len(sends) == 1
    assert "Codex usage 12% at 2026-12-11T12:00:00Z UTC" in sends[0][-1]
    assert "01SWITCH" in sends[0][-1]


def test_c24_failed_return_without_row_does_not_notify_owner(setup, capsys):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    rig.fail_switch = True
    assert call("pass") == 0
    assert "switch failed" in capsys.readouterr().err
    assert not any(c[1] == "send" or c[1:3] == ["queue", "update"] for c in rig.calls)
    assert call("pass") == 0
    assert len([c for c in rig.calls if c[1:3] == ["seat", "set-runtime"]]) == 2


def test_c25_expired_error_without_rate_uses_error_end_basis(setup):
    _, _, rig, write, call = setup
    error_time = T - timedelta(hours=6)
    write(1, [record(error_time, "task_complete")])
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("pass") == 0
    assert any(c[1:3] == ["seat", "set-runtime"] and c[5] == "codex" for c in rig.calls)
    sends = [c for c in rig.calls if c[1] == "send"]
    assert len(sends) == 1
    assert (
        "Codex limit hit at 2026-12-11T06:00:00Z UTC ended at 2026-12-11T11:00:00Z UTC"
        in sends[0][-1]
    )


def test_c26_newer_error_uses_past_rate_reset_as_end(setup):
    _, _, rig, write, call = setup
    rate_time = T - timedelta(hours=3)
    error_time = T - timedelta(hours=2)
    write(
        1,
        [
            record(
                rate_time, "token_count", primary=window(12, T - timedelta(hours=1))
            ),
            record(error_time, "task_complete"),
        ],
    )
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("pass") == 0
    sends = [c for c in rig.calls if c[1] == "send"]
    assert len(sends) == 1
    assert (
        "Codex limit hit at 2026-12-11T10:00:00Z UTC ended at 2026-12-11T11:00:00Z UTC"
        in sends[0][-1]
    )
    assert "Codex usage 12%" not in sends[0][-1]


def test_malformed_rollout_lines_are_skipped_and_latest_timestamps_win(setup, capsys):
    _, _, _, write, call = setup
    old = record(T - timedelta(minutes=2), "task_complete")
    latest = record(T, "token_count", primary=window(100, T + timedelta(hours=1)))
    write(
        1,
        [
            old,
            {"type": "event_msg", "timestamp": "bad", "payload": {}},
            '["not an object"]',
            {"type": "turn_context", "timestamp": STAMP},
            {
                "type": "event_msg",
                "timestamp": STAMP,
                "payload": {"type": "task_complete", "error": {}},
            },
            latest,
            record(
                T - timedelta(minutes=3),
                "token_count",
                primary=window(0, T + timedelta(hours=5)),
            ),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_rollout_without_final_newline_and_missing_sessions(setup, capsys):
    home, _, _, write, call = setup
    path = write(
        1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))]
    )
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )
    path.unlink()
    (home / "sessions").rename(home / "old-sessions")
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


@pytest.mark.parametrize("reset", ["bad", 10**100])
def test_invalid_reset_is_not_a_full_window(setup, capsys, reset):
    _, _, _, write, call = setup
    write(
        1, [record(T, "token_count", primary={"used_percent": 100, "resets_at": reset})]
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_invalid_window_minutes_does_not_invent_expiry(setup, capsys):
    _, _, _, write, call = setup
    rate = record(
        T - timedelta(minutes=1),
        "token_count",
        primary={"used_percent": 90, "resets_at": 1, "window_minutes": "bad"},
    )
    write(1, [rate, record(T, "task_complete")])
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_bad_team_files_are_skipped_without_hiding_valid_one(setup, capsys):
    _, rigs, rig, write, call = setup
    (rigs / "scalar.yaml").write_text("scalar\n", encoding="utf-8")
    (rigs / "bad-member.yaml").write_text(
        "name: r\npods:\n  - id: p\n    members:\n      - runtime: codex\n",
        encoding="utf-8",
    )
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert call("pass") == 0
    assert "bad-member.yaml" in capsys.readouterr().err
    assert any(c[1:3] == ["seat", "set-runtime"] for c in rig.calls)


@pytest.mark.parametrize("output", ["not json", "{}"])
def test_malformed_seat_inventory_fails_before_switch(setup, capsys, output):
    _, _, rig, _, call = setup
    rig.ps_output = output
    assert call("pass") == 1
    assert capsys.readouterr().err == "could not read rig seat list\n"
    assert not any(c[1] == "seat" for c in rig.calls)


def test_return_with_claimed_row_notes_it_without_owner_send(setup):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code"), owner()]
    rig.row = ROW
    assert call("pass") == 0
    assert any(
        c[1:3] == ["queue", "update"] and "no Codex usage records found" in c[-1]
        for c in rig.calls
    )
    assert not any(c[1] == "send" for c in rig.calls)


def test_no_owner_seat_only_logs_success(setup, capsys):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code")]
    assert call("pass") == 0
    assert "switch 01SWITCH" in capsys.readouterr().out
    assert not any(c[1] == "send" for c in rig.calls)


def test_bad_queue_inventory_still_reports_switch(setup, capsys):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code"), owner()]
    rig.queue_output = "not json"
    assert call("pass") == 0
    assert "switch 01SWITCH" in capsys.readouterr().out


def test_failure_note_is_written_when_transition_read_fails(setup, capsys):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    rig.row = ROW
    rig.fail_switch = True
    rig.transitions_rc = 1
    assert call("pass") == 0
    assert "switch failed" in capsys.readouterr().err
    assert any(c[1:3] == ["queue", "update"] for c in rig.calls)


def test_cli_entrypoint_reports_status(setup, monkeypatch, capsys):
    import runpy
    import sys

    home, rigs, _, _, _ = setup
    monkeypatch.setattr(
        sys,
        "argv",
        ["codex-limits", "status", "--codex-home", str(home), "--rigs-dir", str(rigs)],
    )
    with pytest.raises(SystemExit) as result:
        runpy.run_module("tools.codex_limits", run_name="__main__")
    assert result.value.code == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_empty_rollout_and_unrelated_events_are_ignored(setup, capsys):
    _, _, _, write, call = setup
    write(
        1, ["", {"timestamp": STAMP, "type": "event_msg", "payload": {"type": "other"}}]
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_older_records_in_same_file_do_not_replace_newest(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(
                T - timedelta(minutes=4),
                "token_count",
                primary=window(0, T + timedelta(hours=5)),
            ),
            record(T, "token_count", primary=window(100, T + timedelta(hours=1))),
            record(T - timedelta(minutes=3), "task_complete"),
            record(T - timedelta(minutes=2), "task_complete"),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_rollout_order_uses_mtime_and_stops_at_equal_boundary(setup, monkeypatch):
    _, _, _, write, call = setup
    write(
        "z",
        [
            record(
                T - timedelta(hours=1),
                "token_count",
                primary=window(0, T + timedelta(hours=5)),
            )
        ],
        T.timestamp() - 100,
    )
    write(
        "a",
        [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))],
        T.timestamp(),
    )
    original = Path.open
    opened = []

    def counting_open(path, *args, **kwargs):
        if path.name.startswith("rollout-"):
            opened.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert call() == 0
    assert opened == ["rollout-a.jsonl"]


def test_long_rollout_crosses_read_chunk_boundary(setup, capsys):
    _, _, _, write, call = setup
    path = write(
        1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))]
    )
    with path.open("ab") as handle:
        handle.write(b"x" * 70000 + b"\n")
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_default_paths_and_help_banner(setup, monkeypatch, tmp_path, capsys):
    _, _, rig, _, _ = setup
    home = tmp_path / ".codex" / "sessions"
    home.mkdir(parents=True)
    (home.parent / "config.toml").write_text(
        "[notice]\nhide_rate_limit_model_nudge = true\n", encoding="utf-8"
    )
    (home / "rollout-default.jsonl").write_text(
        json.dumps(
            record(T, "token_count", primary=window(100, T + timedelta(hours=1)))
        )
        + "\n",
        encoding="utf-8",
    )
    rigs = tmp_path / "Documents" / "workflow-engine" / "rigs"
    rigs.mkdir(parents=True)
    (rigs / "r.yaml").write_text(
        "name: r\npods:\n  - id: p\n    members:\n      - id: builder\n        runtime: codex\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    rig.seats = [seat()]
    assert codex_limits.main(["status"], now=T) == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nwould move {SEAT} to claude-code\nmodel nudge hidden\n"
    )
    with pytest.raises(SystemExit) as result:
        codex_limits.main(["--help"])
    assert result.value.code == 0
    assert "usage: codex-limits" in capsys.readouterr().out


def test_failed_queue_list_does_not_claim_a_row(setup):
    _, _, rig, _, call = setup
    rig.seats = [seat(runtime="claude-code"), owner()]
    rig.queue_rc = 1
    assert call("pass") == 0
    assert not any(c[1:3] == ["queue", "update"] for c in rig.calls)


def test_bad_transition_history_does_not_crash_failure_logging(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    rig.row = ROW
    rig.fail_switch = True
    rig.transitions_output = "not json"
    assert call("pass") == 0
    assert any(c[1:3] == ["queue", "update"] for c in rig.calls)


def test_equal_reset_time_is_clear(setup, capsys):
    _, _, rig, write, call = setup
    write(1, [record(T - timedelta(minutes=1), "token_count", primary=window(100, T))])
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("status", now=T) == 0
    assert (
        capsys.readouterr().out
        == f"not limited\nclaude tier: default, default\nwould move {SEAT} to codex\nmodel nudge hidden\n"
    )


def test_error_at_same_time_as_reset_uses_window_minutes(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(T - timedelta(minutes=1), "token_count", primary=window(90, T)),
            record(T, "task_complete"),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "limited until 2026-12-11T17:00:00Z\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_premium_record_after_codex_record_does_not_replace_it(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(
                T - timedelta(minutes=1),
                "token_count",
                primary=window(100, T + timedelta(hours=1)),
            ),
            record(T, "token_count", limit_id="premium"),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_malformed_task_complete_error_is_ignored(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(
                T - timedelta(minutes=1),
                "token_count",
                primary=window(0, T + timedelta(hours=5)),
            ),
            {
                "timestamp": STAMP,
                "type": "event_msg",
                "payload": {"type": "task_complete", "error": None},
            },
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "not limited\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_unmanaged_or_stopped_seat_before_managed_seat_does_not_hide_it(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [
        seat(logicalId="unmanaged", canonicalSessionName="other@r"),
        seat(sessionStatus="exited", canonicalSessionName="stopped@r"),
        seat(),
    ]
    assert call("pass") == 0
    assert [item[3] for item in switches(rig)] == ["other@r", SEAT]


def test_invalid_action_is_rejected(setup, capsys):
    with pytest.raises(SystemExit) as result:
        codex_limits.main(["launch"])
    assert result.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_pass_at_exact_reset_moves_idle_claude_seat_back(setup):
    _, _, rig, write, call = setup
    write(1, [record(T - timedelta(minutes=1), "token_count", primary=window(100, T))])
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("pass", now=T) == 0
    assert any(c[1:3] == ["seat", "set-runtime"] and c[5] == "codex" for c in rig.calls)


def test_invalid_last_records_do_not_hide_earlier_rate(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(T, "token_count", primary=window(100, T + timedelta(hours=1))),
            {"type": "event_msg", "timestamp": STAMP},
            {"type": "turn_context", "timestamp": STAMP},
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_equal_mtime_boundary_avoids_opening_older_file(setup, monkeypatch):
    _, _, _, write, call = setup
    write(
        "older",
        [record(T, "token_count", primary=window(0, T + timedelta(hours=5)))],
        T.timestamp(),
    )
    write(
        "newer",
        [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))],
        T.timestamp() + 1,
    )
    original = Path.open
    opened = []

    def counting_open(path, *args, **kwargs):
        if path.name.startswith("rollout-"):
            opened.append(path.name)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert call() == 0
    assert opened == ["rollout-newer.jsonl"]


def test_invalid_team_file_before_valid_one_is_skipped(setup, capsys):
    _, rigs, rig, write, call = setup
    (rigs / "a-invalid.yaml").write_text("scalar\n", encoding="utf-8")
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    assert call("pass") == 0
    assert "Moved" in capsys.readouterr().out


def test_flat_seat_list_is_accepted(setup, capsys):
    _, _, rig, _, call = setup
    rig.ps_output = json.dumps([seat(runtime="claude-code"), owner()])
    assert call("status") == 0
    assert (
        capsys.readouterr().out
        == f"not limited\nclaude tier: default, default\nwould move {SEAT} to codex\nmodel nudge hidden\n"
    )


def test_only_claimed_in_progress_row_gets_note(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat(), owner()]
    rig.queue_output = json.dumps(
        [
            {
                "qitemId": ROW,
                "destinationSession": SEAT,
                "state": "done",
                "claimedAt": STAMP,
            }
        ]
    )
    assert call("pass") == 0
    assert not any(c[1:3] == ["queue", "update"] for c in rig.calls)


def test_failed_first_seat_does_not_hide_second_eligible_seat(setup, capsys):
    _, rigs, rig, write, call = setup
    (rigs / "r.yaml").write_text(
        "name: r\npods:\n  - id: p\n    members:\n      - id: builder\n        runtime: codex\n      - id: second\n        runtime: codex\n",
        encoding="utf-8",
    )
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat(), seat(logicalId="p.second", canonicalSessionName="p-second@r")]
    rig.fail_switch = True
    assert call("pass") == 0
    assert len([c for c in rig.calls if c[1:3] == ["seat", "set-runtime"]]) == 2
    assert (
        capsys.readouterr().out
        == f"refused {SEAT} to claude-code\nrefused p-second@r to claude-code\n"
    )


def test_nested_pod_owner_receives_return_notice(setup):
    _, rigs, rig, _, call = setup
    (rigs / "r.yaml").write_text(
        "name: r\npods:\n  - id: p.sub\n    members:\n      - id: builder\n        runtime: codex\n",
        encoding="utf-8",
    )
    rig.seats = [
        seat(logicalId="p.sub.builder", runtime="claude-code"),
        owner() | {"logicalId": "p.sub.owner", "canonicalSessionName": "p-sub-owner@r"},
    ]
    assert call("pass") == 0
    assert any(c[:4] == ["rig", "send", "--verify", "p-sub-owner@r"] for c in rig.calls)


def test_default_clock_uses_aware_utc(setup, monkeypatch, capsys):
    home, rigs, rig, write, _ = setup
    now = datetime.now(timezone.utc)
    write(
        1, [record(now, "token_count", primary=window(100, now + timedelta(hours=1)))]
    )
    rig.seats = [seat()]
    assert (
        codex_limits.main(
            ["status", "--codex-home", str(home), "--rigs-dir", str(rigs)]
        )
        == 0
    )
    assert "limited until" in capsys.readouterr().out


def test_equal_rate_and_error_times_do_not_start_a_new_limit(setup):
    _, _, rig, write, call = setup
    write(
        1,
        [
            record(T, "task_complete"),
            record(T, "token_count", primary=window(12, T + timedelta(hours=1))),
        ],
    )
    rig.seats = [seat(runtime="claude-code"), owner()]
    assert call("pass") == 0
    sends = [c for c in rig.calls if c[1] == "send"]
    assert len(sends) == 1
    assert f"Codex usage 12% at {STAMP} UTC" in sends[0][-1]


def test_invalid_primary_window_does_not_crash_status(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(T - timedelta(minutes=1), "token_count", primary=None),
            record(T, "task_complete"),
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == "limited until 2026-12-11T17:00:00Z\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_rate_without_primary_is_skipped_before_error_fallback(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(T - timedelta(minutes=1), "token_count", primary=None),
            record(T, "task_complete"),
        ],
    )
    assert call(now=T) == 0
    assert (
        capsys.readouterr().out
        == "limited until 2026-12-11T17:00:00Z\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_missing_rate_limits_record_does_not_hide_valid_rate(setup, capsys):
    _, _, _, write, call = setup
    write(
        1,
        [
            record(T, "token_count", primary=window(100, T + timedelta(hours=1))),
            {
                "timestamp": STAMP,
                "type": "event_msg",
                "payload": {"type": "token_count", "rate_limits": None},
            },
        ],
    )
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


def test_large_rollout_is_read_in_bounded_chunks(setup, monkeypatch, capsys):
    _, _, _, write, call = setup
    path = write(
        1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))]
    )
    with path.open("ab") as handle:
        handle.write(b"x" * 300000 + b"\n")
    original = Path.open

    class BoundedFile:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def seek(self, *args):
            return self.handle.seek(*args)

        def tell(self):
            return self.handle.tell()

        def read(self, size=None):
            assert size is not None and size <= 131072
            return self.handle.read(size)

    def bounded_open(file, *args, **kwargs):
        handle = original(file, *args, **kwargs)
        return BoundedFile(handle) if file.name.startswith("rollout-") else handle

    monkeypatch.setattr(Path, "open", bounded_open)
    assert call() == 0
    assert (
        capsys.readouterr().out
        == f"limited until {RESET}\nclaude tier: default, default\nmodel nudge hidden\n"
    )


# The time limit on each call of rig (slice 08, cases l5-l8)


def hang(rig, monkeypatch, *prefix):
    """The calls that start with ``prefix`` give no answer, with the limit lowered."""
    monkeypatch.setattr(codex_limits, "RIG_TIMEOUT_SECONDS", 0.3, raising=False)
    rig.hangs.append(list(prefix))


def test_l5_a_rig_that_hangs_is_ended_at_the_limit(tmp_path, monkeypatch):
    pid = tmp_path / "pid"
    program = tmp_path / "rig"
    # The sleep is bounded, so that a call without a limit ends and fails the case.
    program.write_text(f"#!/bin/sh\necho $$ > {shlex.quote(str(pid))}\nexec sleep 5\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setattr(codex_limits, "RIG_TIMEOUT_SECONDS", 0.5, raising=False)
    started = time.monotonic()

    result = codex_limits.rig("queue", "list")

    assert time.monotonic() - started < 4
    assert result.args == ["rig", "queue", "list"]
    assert (result.returncode, result.stdout, result.stderr) == (
        124,
        "",
        "rig queue gave no answer in 0.5 seconds; it may have worked all the same",
    )
    assert not Path(f"/proc/{pid.read_text().strip()}").exists()


def test_l6_a_seat_list_at_the_limit_ends_the_pass(setup, capsys, monkeypatch):
    _, _, rig, _, call = setup
    rig.seats = [seat()]
    rig.late_output = json.dumps({"entries": rig.seats})
    hang(rig, monkeypatch, "ps")

    assert call("pass") == 1

    assert capsys.readouterr().err == "could not read rig seat list\n"
    assert not any(c[1] == "seat" for c in rig.calls)


def test_l7_a_move_at_the_limit_is_noted_and_the_next_seat_is_moved(setup, capsys, monkeypatch):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat(), seat(logicalId="p.other", canonicalSessionName="p-other@r")]
    rig.row = ROW
    hang(rig, monkeypatch, "seat", "set-runtime", SEAT)

    assert call("pass") == 0

    text = "rig seat gave no answer in 0.3 seconds; it may have worked all the same"
    [update] = [c for c in rig.calls if c[1:3] == ["queue", "update"]]
    assert update[-1] == f"Failed to move to claude-code: Codex limited until {RESET} UTC; {text}"
    out, err = capsys.readouterr()
    assert err == f"Refused {SEAT} to claude-code: {text}\n"
    assert "Moved p-other@r to claude-code" in out
    # Nothing is tried again: the first call may have worked.
    assert [call[1:4] for call in rig.calls].count(["seat", "set-runtime", SEAT]) == 1


def test_l8_every_call_of_rig_has_a_limit_of_180_seconds(setup):
    _, _, rig, write, call = setup
    write(1, [record(T, "token_count", primary=window(100, T + timedelta(hours=1)))])
    rig.seats = [seat()]
    rig.row = ROW

    assert call("pass") == 0

    assert switches(rig)
    assert rig.limits == [180] * len(rig.calls)
