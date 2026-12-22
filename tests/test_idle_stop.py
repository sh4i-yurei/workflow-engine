"""Behaviour of the idle-stop pass (idle-stop slice 01, cases 1-19).

The daemon API, every ``rig`` call and the clock are faked. The activity
history is a temporary SQLite database built with the daemon's real ``events``
and ``seat_runtime_switches`` columns.
"""

import codecs
import io
import json
import locale
import shlex
import sqlite3
import sys
import urllib.error
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import idle_stop, rigs_up


NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
WAKE_TEXT = "idle-stop started you again: check your queue."

EVENTS_TABLE = """CREATE TABLE events (
      seq         INTEGER PRIMARY KEY AUTOINCREMENT,
      rig_id      TEXT,
      node_id     TEXT,
      type        TEXT NOT NULL,
      payload     TEXT NOT NULL,
      created_at  TEXT NOT NULL DEFAULT (datetime('now'))
    )"""

SWITCHES_TABLE = """CREATE TABLE "seat_runtime_switches" (
      id TEXT PRIMARY KEY,
      node_id TEXT NOT NULL,
      canonical_session TEXT NOT NULL,
      staging_session TEXT NOT NULL UNIQUE,
      predecessor_pane TEXT NOT NULL,
      successor_pane TEXT,
      predecessor_generation TEXT NOT NULL,
      successor_generation TEXT NOT NULL UNIQUE,
      from_runtime TEXT NOT NULL CHECK (length(trim(from_runtime)) > 0),
      to_runtime TEXT NOT NULL CHECK (length(trim(to_runtime)) > 0),
      phase TEXT NOT NULL DEFAULT 'preparing'
        CHECK (phase IN ('preparing', 'confirmed', 'committed', 'finished', 'abandoned')),
      reason TEXT NOT NULL,
      requested_by TEXT,
      plan_json TEXT NOT NULL,
      confirmation_note TEXT,
      confirmed_at TEXT,
      successor_resume_type TEXT,
      successor_resume_token TEXT,
      committed_at TEXT,
      deadline_at TEXT NOT NULL,
      outcome TEXT,
      attention TEXT,
      created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
      updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
      verified_adoption_generation TEXT,
      CHECK ((phase IN ('committed', 'finished')) = (committed_at IS NOT NULL))
    )"""


def ago(minutes):
    """The daemon database's created_at form, minutes before NOW."""
    return (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def iso(minutes):
    """The API's timestamp form, minutes before NOW."""
    moment = NOW - timedelta(minutes=minutes)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class World:
    """A fake daemon: its API, its database and the rig command."""

    def __init__(self, tmp_path, monkeypatch):
        self.rigs = {}
        self.reads = {}
        self.on_reread = {}
        self.calls = []
        self.bodies = []
        self.failures = {}
        self.queue_rows = []
        self.queue_list_rc = 0
        self.queue_list_stdout = None
        self.config_rc = {}
        self.config_stdout = {}
        self.api_error = None
        self.api_raw = None
        self.node_error = None
        self.database = tmp_path / "openrig.sqlite"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(EVENTS_TABLE)
            connection.execute(SWITCHES_TABLE)
            connection.commit()
        monkeypatch.setattr(idle_stop.subprocess, "run", self.run)
        monkeypatch.setattr(idle_stop.urllib.request, "urlopen", self.urlopen)

    # The daemon's state.

    def add(self, rig, name, **changes):
        entry = {
            "nodeId": f"node-{name}-{rig}",
            "rigId": f"id-{rig}",
            "rigName": rig,
            "logicalId": f"pod.{name}",
            "canonicalSessionName": f"{name}@{rig}",
            "nodeKind": "agent",
            "runtime": "claude-code",
            "sessionStatus": "running",
            "startupStatus": "ready",
            "intentionallyStopped": False,
            "activityState": {
                "activity": "idle-at-prompt",
                "display": "idle",
                "needsInput": {"count": 0, "reason": None},
            },
            "arbitratedNeedsInput": None,
            "pendingWorkCount": 0,
            "inProgressWorkCount": 0,
            "blockedWorkCount": 0,
            "assignedWorkCount": 0,
            "restorePolicy": "resume_if_possible",
            "resumeType": "claude_id",
            "resumeToken": f"token-{name}",
            "sessionStartedAt": iso(600),
            "startupCompletedAt": iso(599),
            "lastActivityAt": iso(600),
        }
        entry.update(changes)
        self.rigs.setdefault(rig, []).append(entry)
        return entry

    def add_stopped(self, rig, name, reason, rows=1, **changes):
        fields = {
            "sessionStatus": "exited",
            "intentionallyStopped": True,
            "activityState": None,
            "pendingWorkCount": rows,
            "assignedWorkCount": rows,
        }
        fields.update(changes)
        entry = self.add(rig, name, **fields)
        self.stopped(entry, reason, 20)
        return entry

    def event(self, node, kind, payload, minutes):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "INSERT INTO events (rig_id, node_id, type, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (node["rigId"], node["nodeId"], kind, payload, ago(minutes)),
            )
            connection.commit()

    def activity(self, node, minutes, state="idle"):
        payload = {
            "type": "agent.activity",
            "rigId": node["rigId"],
            "nodeId": node["nodeId"],
            "sessionName": node["canonicalSessionName"],
            "runtime": node["runtime"],
            "activity": {"state": state, "reason": "stop"},
        }
        self.event(node, "agent.activity", json.dumps(payload), minutes)

    def stopped(self, node, reason, minutes, operator="someone@somewhere"):
        payload = {
            "type": "session.stopped",
            "rigId": node["rigId"],
            "nodeId": node["nodeId"],
            "sessionId": "session-1",
            "sessionName": node["canonicalSessionName"],
            "reason": reason,
            "operator": operator,
        }
        self.event(node, "session.stopped", json.dumps(payload), minutes)

    def restore_stops(self, node, *minutes):
        """The stops rigs-up records at each boot, oldest first."""
        for moment in minutes:
            self.stopped(node, rigs_up.RESTORE_STOP_REASON, moment, operator=None)

    def switch(self, node, phase):
        committed = (
            "2026-12-17T11:00:00.000Z" if phase in {"committed", "finished"} else None
        )
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "INSERT INTO seat_runtime_switches (id, node_id, canonical_session, "
                "staging_session, predecessor_pane, predecessor_generation, "
                "successor_generation, from_runtime, to_runtime, phase, reason, "
                "plan_json, committed_at, deadline_at) "
                "VALUES (?, ?, ?, ?, 'pane', 'g1', ?, 'codex', 'claude-code', ?, "
                "'limit', '{}', ?, '2026-12-17T12:30:00.000Z')",
                (
                    f"switch-{phase}-{node['nodeId']}",
                    node["nodeId"],
                    node["canonicalSessionName"],
                    f"staging-{phase}-{node['nodeId']}",
                    f"g2-{phase}-{node['nodeId']}",
                    phase,
                    committed,
                ),
            )
            connection.commit()

    def fail(self, *prefix, rc=1, stderr="refused", stdout=""):
        self.failures[prefix] = (rc, stderr, stdout)

    # The fakes.

    def urlopen(self, url, timeout=None):
        assert timeout is not None
        assert url.startswith("http://127.0.0.1:7433/api/rigs")
        if self.api_error is not None:
            raise self.api_error
        if self.api_raw is not None:
            return io.BytesIO(self.api_raw)
        if url == "http://127.0.0.1:7433/api/rigs":
            payload = [{"id": f"id-{name}", "name": name} for name in self.rigs]
            return io.BytesIO(json.dumps(payload).encode())
        prefix = "http://127.0.0.1:7433/api/rigs/id-"
        assert url.startswith(prefix) and url.endswith("/nodes"), url
        rig = url[len(prefix) : -len("/nodes")]
        self.reads[rig] = self.reads.get(rig, 0) + 1
        if self.reads[rig] > 1:
            if self.node_error is not None:
                raise self.node_error
            hook = self.on_reread.pop(rig, None)
            if hook is not None:
                hook()
        return io.BytesIO(json.dumps(self.rigs[rig]).encode())

    def run(self, command, **kwargs):
        assert kwargs == {
            "stdin": idle_stop.subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "check": False,
        }
        assert command[0] == "rig"
        args = command[1:]
        self.calls.append(args)
        if args[:2] == ["config", "get"]:
            key = args[2]
            rc = self.config_rc.get(key, 0)
            values = {
                "daemon.host": "127.0.0.1\n",
                "daemon.port": "7433\n",
                "db.path": f"{self.database}\n",
            }
            return SimpleNamespace(
                returncode=rc,
                stdout=self.config_stdout.get(key, "" if rc else values[key]),
                stderr="config unreadable" if rc else "",
            )
        if args[:2] == ["queue", "list"]:
            stdout = (
                self.queue_list_stdout
                if self.queue_list_stdout is not None
                else json.dumps(self.queue_rows)
            )
            return SimpleNamespace(
                returncode=self.queue_list_rc,
                stdout=stdout,
                stderr="list failed" if self.queue_list_rc else "",
            )
        if args[:2] == ["queue", "create"]:
            body = args[args.index("--body-file") + 1]
            self.bodies.append(Path(body).read_text(encoding="utf-8"))
        for prefix, (rc, stderr, stdout) in self.failures.items():
            if tuple(args[: len(prefix)]) == prefix:
                return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")

    # Reading the result.

    def stops(self):
        return [call for call in self.calls if call[:2] == ["seat", "stop"]]

    def stopped_seats(self):
        return [call[2] for call in self.stops()]

    def launches(self):
        return [call for call in self.calls if call[0] == "launch"]

    def sends(self):
        return [call for call in self.calls if call[0] == "send"]

    def creates(self):
        return [call for call in self.calls if call[:2] == ["queue", "create"]]

    def actions(self):
        return [
            call
            for call in self.calls
            if call[:2] == ["seat", "stop"]
            or call[0] in {"launch", "send"}
            or call[0] == "queue"
        ]

    def main(self, *args):
        return idle_stop.main(list(args), now=NOW)


@pytest.fixture(autouse=True)
def inside_dev_marker(monkeypatch):
    original = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == Path("/run/.containerenv"):
            return 'name="dev"\n'
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def stop_call(seat, minutes):
    return [
        "seat",
        "stop",
        seat,
        "--reason",
        f"idle-stop: idle {minutes} min",
        "--operator",
        "idle-stop",
    ]


# Case 1: every rig, and the kernel left alone.


def test_01_pass_stops_idle_seat_on_any_rig_but_not_kernel(world, capsys):
    seat = world.add("a", "x")
    kernel = world.add("kernel", "k")
    world.activity(seat, 31)
    world.activity(kernel, 31)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 31)]
    assert capsys.readouterr().out == "stopped x@a (idle 31 min)\n"


def test_01_infrastructure_node_on_a_rig_is_never_touched(world):
    infra = world.add(
        "a", "operator-human", nodeKind="infrastructure", runtime="terminal"
    )
    world.activity(infra, 90)
    assert world.main("pass") == 0
    assert world.stops() == []


# Case 2: the threshold.


def test_02_twenty_nine_minutes_is_not_enough(world, capsys):
    seat = world.add("a", "x")
    world.activity(seat, 29)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == ""


def test_02_idle_minutes_lowers_the_threshold(world):
    seat = world.add("a", "x")
    world.activity(seat, 29)
    assert world.main("pass", "--idle-minutes", "10") == 0
    assert world.stops() == [stop_call("x@a", 29)]


def test_02_exactly_the_threshold_stops(world):
    seat = world.add("a", "x")
    world.activity(seat, 30)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 30)]


def test_02_idle_minutes_zero_stops_a_seat_idle_under_a_minute(world):
    seat = world.add("a", "x")
    world.activity(seat, 0)
    assert world.main("pass", "--idle-minutes", "0") == 0
    assert world.stops() == [stop_call("x@a", 0)]


@pytest.mark.parametrize(
    ("value", "complaint"), [("-1", "negative: -1"), ("ten", "not a whole number: ten")]
)
@pytest.mark.parametrize("option", ["--idle-minutes", "--max-stops"])
def test_02_numbers_must_be_whole_and_not_negative(
    world, capsys, option, value, complaint
):
    with pytest.raises(SystemExit) as result:
        world.main("pass", option, value)
    assert result.value.code == 2
    assert capsys.readouterr().err.endswith(
        f"idle-stop pass: error: argument {option}: {complaint}\n"
    )
    assert world.calls == []


# Case 3: the idle clock starts at the later of the newest event and the start.


def test_03_recent_startup_restarts_the_clock(world):
    seat = world.add("a", "x", startupCompletedAt=iso(5))
    world.activity(seat, 40)
    assert world.main("pass") == 0
    assert world.stops() == []


def test_03_session_start_counts_when_startup_is_not_complete(world):
    seat = world.add("a", "x", startupCompletedAt=None, sessionStartedAt=iso(5))
    world.activity(seat, 40)
    assert world.main("pass") == 0
    assert world.stops() == []


def test_03_startup_counts_when_there_is_no_activity_event(world):
    world.add("a", "x", startupCompletedAt=iso(31))
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 31)]


def test_03_newest_event_of_any_state_counts(world):
    seat = world.add("a", "x")
    world.activity(seat, 50, state="idle")
    world.activity(seat, 33, state="unknown")
    world.activity(seat, 45, state="running")
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 33)]


def test_03_another_nodes_events_do_not_count(world):
    seat = world.add("a", "x")
    other = world.add("a", "y", assignedWorkCount=2)
    world.activity(seat, 31)
    world.activity(other, 1)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 31)]


@pytest.mark.parametrize("bad", [None, "", "not a time", 1734400000])
def test_03_no_readable_clock_means_no_stop(world, capsys, bad):
    world.add("a", "x", startupCompletedAt=bad, sessionStartedAt=bad)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert world.main("status") == 0
    assert "would stop" not in capsys.readouterr().out


def test_03_idle_start_in_the_future_is_not_idle(world, capsys):
    # A start 30 seconds after now, as a clock running ahead gives it, has
    # not been idle for any whole minute, so even --idle-minutes 0 leaves it.
    world.add("a", "x", startupCompletedAt="2026-12-17T12:00:30.000Z")
    assert world.main("pass", "--idle-minutes", "0") == 0
    assert world.stops() == []
    assert world.main("status", "--idle-minutes", "0") == 0
    assert "would stop" not in capsys.readouterr().out


# Case 4: the pane's last output time is ignored.


def test_04_last_activity_at_is_ignored(world):
    seat = world.add("a", "x", lastActivityAt=iso(1))
    world.activity(seat, 40)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]


# Case 5: each condition of the stop rule.

IDLE = {"activity": "idle-at-prompt", "display": "idle", "needsInput": {"count": 0}}


@pytest.mark.parametrize(
    "changes",
    [
        {"activityState": {**IDLE, "activity": "working"}},
        {"activityState": {**IDLE, "needsInput": {"count": 1, "reason": "prompt"}}},
        {"activityState": None},
        {"arbitratedNeedsInput": True},
        {"activityState": {**IDLE, "backgroundWork": [{"kind": "shell"}]}},
        {"activityState": {**IDLE, "backgroundWork": {"shells": 1}}},
        {"blockedWorkCount": 1, "assignedWorkCount": 1},
        {"assignedWorkCount": None},
        {"resumeToken": None},
        {"resumeToken": ""},
        {"restorePolicy": "checkpoint_only"},
        {"startupStatus": "pending"},
        {"sessionStatus": "exited"},
        {"nodeKind": "infrastructure"},
        {"runtime": "terminal"},
    ],
    ids=[
        "working",
        "needs-input",
        "no-activity-state",
        "arbitrated",
        "background-list",
        "background-map",
        "blocked-row",
        "unknown-work-count",
        "no-token",
        "empty-token",
        "checkpoint-only",
        "not-ready",
        "not-running",
        "infrastructure",
        "other-runtime",
    ],
)
def test_05_any_failed_condition_prevents_the_stop(world, capsys, changes):
    seat = world.add("a", "x", **changes)
    world.activity(seat, 40)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert world.main("status") == 0
    assert "would stop" not in capsys.readouterr().out


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "pi"])
def test_05_every_agent_runtime_is_considered(world, runtime):
    seat = world.add("a", "x", runtime=runtime)
    world.activity(seat, 40)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]


@pytest.mark.parametrize("phase", ["preparing", "confirmed", "committed"])
def test_05_switch_in_flight_prevents_the_stop(world, phase):
    seat = world.add("a", "x")
    world.activity(seat, 40)
    world.switch(seat, phase)
    assert world.main("pass") == 0
    assert world.stops() == []


@pytest.mark.parametrize("phase", ["finished", "abandoned"])
def test_05_settled_switch_does_not_prevent_the_stop(world, phase):
    seat = world.add("a", "x")
    world.activity(seat, 40)
    world.switch(seat, phase)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]


def test_05_empty_background_work_does_not_prevent_the_stop(world):
    seat = world.add("a", "x", activityState={**IDLE, "backgroundWork": []})
    world.activity(seat, 40)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]


def test_05_arbitrated_false_does_not_prevent_the_stop(world):
    seat = world.add("a", "x", arbitratedNeedsInput=False)
    world.activity(seat, 40)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]


# Case 6: protection.


def test_06_protected_seat_is_not_stopped(world):
    for name in ("x", "y"):
        world.activity(world.add("a", name), 40)
    assert world.main("pass", "--protect-seat", "x@a") == 0
    assert world.stopped_seats() == ["y@a"]


def test_06_protected_rig_is_not_stopped(world):
    world.activity(world.add("a", "x"), 40)
    world.activity(world.add("b", "y"), 40)
    assert world.main("pass", "--protect-rig", "a") == 0
    assert world.stopped_seats() == ["y@b"]


def test_06_default_protection_is_hq_and_kernel(world):
    for rig in ("hq", "kernel", "a"):
        world.activity(world.add(rig, "s"), 40)
    assert world.main("pass") == 0
    assert world.stopped_seats() == ["s@a"]


def test_06_named_protected_rigs_replace_the_default(world):
    for rig in ("hq", "kernel", "a"):
        world.activity(world.add(rig, "s"), 40)
    assert world.main("pass", "--protect-rig", "a") == 0
    assert sorted(world.stopped_seats()) == ["s@hq", "s@kernel"]


def test_06_protection_options_repeat(world):
    for rig in ("hq", "kernel", "a", "b"):
        for name in ("x", "y"):
            world.activity(world.add(rig, name), 40)
    assert (
        world.main(
            "pass",
            "--protect-rig",
            "hq",
            "--protect-rig",
            "kernel",
            "--protect-seat",
            "x@a",
            "--protect-seat",
            "y@b",
        )
        == 0
    )
    assert sorted(world.stopped_seats()) == ["x@b", "y@a"]


# Case 7: narrowing to named rigs.


def test_07_rig_option_narrows_the_pass(world):
    world.activity(world.add("a", "x"), 40)
    world.activity(world.add("b", "y"), 40)
    assert world.main("pass", "--rig", "a") == 0
    assert world.stopped_seats() == ["x@a"]
    assert "b" not in world.reads


def test_07_rig_option_repeats(world):
    for rig in ("a", "b", "c"):
        world.activity(world.add(rig, "s"), 40)
    assert world.main("pass", "--rig", "a", "--rig", "c") == 0
    assert sorted(world.stopped_seats()) == ["s@a", "s@c"]


# Case 8: a few per pass, longest idle first.


def seven_idle_seats(world):
    for index, minutes in enumerate([33, 37, 31, 36, 34, 32, 35]):
        world.activity(world.add("a", f"s{index}"), minutes)


def test_08_five_longest_idle_are_stopped(world):
    seven_idle_seats(world)
    assert world.main("pass") == 0
    assert world.stops() == [
        stop_call("s1@a", 37),
        stop_call("s3@a", 36),
        stop_call("s6@a", 35),
        stop_call("s4@a", 34),
        stop_call("s0@a", 33),
    ]


def test_08_max_stops_sets_the_cap(world):
    seven_idle_seats(world)
    assert world.main("pass", "--max-stops", "2") == 0
    assert world.stopped_seats() == ["s1@a", "s3@a"]


def test_08_max_stops_zero_stops_nothing(world, capsys):
    seven_idle_seats(world)
    assert world.main("pass", "--max-stops", "0") == 0
    assert world.stops() == []
    assert world.main("status", "--max-stops", "0") == 0
    assert "would stop" not in capsys.readouterr().out


def test_08_seat_left_at_recheck_does_not_use_the_cap(world, capsys):
    seven_idle_seats(world)
    longest = world.rigs["a"][1]

    def start_working():
        longest["activityState"] = {**IDLE, "activity": "working"}

    world.on_reread["a"] = start_working
    assert world.main("pass", "--max-stops", "1") == 0
    assert world.stopped_seats() == ["s3@a"]
    out = capsys.readouterr().out
    assert out.startswith("left s1@a: ")


def test_08_seat_gone_at_recheck_does_not_use_the_cap(world, capsys):
    gone = world.add("a", "x")
    world.activity(gone, 50)
    world.activity(world.add("b", "y"), 40)
    world.on_reread["a"] = lambda: world.rigs["a"].remove(gone)
    assert world.main("pass", "--max-stops", "1") == 0
    assert world.stops() == [stop_call("y@b", 40)]
    assert capsys.readouterr().out == (
        "left x@a: no longer listed\nstopped y@b (idle 40 min)\n"
    )


def test_08_rig_unreadable_at_recheck_does_not_use_the_cap(world, capsys):
    world.activity(world.add("a", "x"), 50)
    world.activity(world.add("b", "y"), 40)

    def refuse():
        raise urllib.error.URLError("connection refused")

    world.on_reread["a"] = refuse
    assert world.main("pass", "--max-stops", "1") == 0
    assert world.stops() == [stop_call("y@b", 40)]
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("left x@a: nodes unreadable: ")
    assert lines[1:] == ["stopped y@b (idle 40 min)"]


def test_08_seats_idle_since_the_same_moment_are_all_stopped(world):
    # No activity events: both seats' idle clocks are their shared start time.
    world.add("a", "x")
    world.add("a", "y")
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 599), stop_call("y@a", 599)]


# Case 9: the re-check before each stop.


def lose_the_idle_clock(world, seat):
    seat.update(startupCompletedAt=None, sessionStartedAt=None)


@pytest.mark.parametrize(
    "change, reason",
    [
        (
            lambda world, seat: seat.update(sessionStatus="exited"),
            "not running and ready",
        ),
        (
            lambda world, seat: seat.update(
                activityState={**IDLE, "needsInput": {"count": 1, "reason": "prompt"}}
            ),
            "needs input",
        ),
        (lambda world, seat: seat.update(arbitratedNeedsInput=True), "needs input"),
        (
            lambda world, seat: seat.update(
                activityState={**IDLE, "backgroundWork": [{"kind": "shell"}]}
            ),
            "background work",
        ),
        (lambda world, seat: seat.update(assignedWorkCount=None), "work count unknown"),
        (lambda world, seat: seat.update(resumeToken=None), "cannot resume"),
        (
            lambda world, seat: world.switch(seat, "preparing"),
            "runtime switch in progress",
        ),
        (lose_the_idle_clock, "no idle clock"),
    ],
    ids=[
        "not-running",
        "needs-input",
        "arbitrated",
        "background-work",
        "unknown-work-count",
        "no-token",
        "switch",
        "no-idle-clock",
    ],
)
def test_09_recheck_says_why_the_seat_was_left(world, capsys, change, reason):
    # No activity events: the idle clock is the seat's start, 599 minutes ago.
    seat = world.add("a", "x")
    world.on_reread["a"] = lambda: change(world, seat)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == f"left x@a: {reason}\n"


def test_09_recheck_finds_the_seat_working(world, capsys):
    seat = world.add("a", "x")
    world.activity(seat, 40)
    world.on_reread["a"] = lambda: seat.update(
        activityState={**IDLE, "activity": "working"}
    )
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: activity working\n"


def test_09_recheck_finds_a_row(world, capsys):
    seat = world.add("a", "x")
    world.activity(seat, 40)
    world.on_reread["a"] = lambda: seat.update(assignedWorkCount=1, pendingWorkCount=1)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: holds 1 rows\n"


def test_09_recheck_reads_the_idle_clock_again(world, capsys):
    seat = world.add("a", "x")
    world.activity(seat, 40)
    world.on_reread["a"] = lambda: world.activity(seat, 2, state="running")
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: idle 2 min\n"


def test_09_recheck_finds_the_seat_gone(world, capsys):
    seat = world.add("a", "x")
    world.activity(seat, 40)
    world.on_reread["a"] = lambda: world.rigs["a"].remove(seat)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: no longer listed\n"


def test_09_recheck_cannot_read_the_rig(world, capsys):
    world.activity(world.add("a", "x"), 40)
    world.activity(world.add("b", "y"), 40)
    world.node_error = urllib.error.URLError("connection refused")
    assert world.main("pass") == 0
    assert world.stops() == []
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("left x@a: nodes unreadable: ")
    assert "connection refused" in lines[0]
    assert lines[1].startswith("left y@b: nodes unreadable: ")


# Case 10: waking a seat this tool stopped.


def test_10_pass_wakes_seat_stopped_by_idle_stop_with_a_row(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    assert world.main("pass") == 0
    assert world.actions() == [
        ["launch", "a", "pod.x", "--json"],
        ["send", "--verify", "x@a", WAKE_TEXT],
    ]
    assert capsys.readouterr().out == "woke x@a\n"


def test_10_waking_has_no_cap(world):
    for index in range(7):
        world.add_stopped("a", f"s{index}", "idle-stop: idle 31 min", rows=2)
    assert world.main("pass", "--max-stops", "1") == 0
    assert len(world.launches()) == 7
    assert len(world.sends()) == 7


@pytest.mark.parametrize(
    "field", ["pendingWorkCount", "inProgressWorkCount", "blockedWorkCount"]
)
def test_10_any_assigned_row_wakes(world, field):
    world.add_stopped(
        "a", "x", "idle-stop: idle 31 min", rows=0, **{field: 1, "assignedWorkCount": 1}
    )
    assert world.main("pass") == 0
    assert world.launches() == [["launch", "a", "pod.x", "--json"]]


# Case 11: seats that are not woken.


def test_11_no_rows_no_wake(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min", rows=0)
    assert world.main("pass") == 0
    assert world.actions() == []


def test_11_another_reason_is_never_woken(world):
    world.add_stopped(
        "a", "x", "Gatherer slice O3 proof: stop after the claim, before the answer"
    )
    assert world.main("pass") == 0
    assert world.actions() == []


def test_11_only_the_newest_stop_counts(world):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.stopped(seat, "manual test", 5)
    assert world.main("pass") == 0
    assert world.actions() == []


def test_11_newest_stop_ours_after_an_older_other_one_wakes(world):
    seat = world.add_stopped("a", "x", "rig_down")
    world.stopped(seat, "idle-stop: idle 40 min", 5)
    assert world.main("pass") == 0
    assert world.launches() == [["launch", "a", "pod.x", "--json"]]


def test_11_seat_not_stopped_on_purpose_is_not_woken(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min", intentionallyStopped=False)
    assert world.main("pass") == 0
    assert world.actions() == []


def test_11_seat_with_no_stop_event_is_not_woken(world):
    world.add(
        "a", "x", sessionStatus="exited", intentionallyStopped=True, assignedWorkCount=1
    )
    assert world.main("pass") == 0
    assert world.actions() == []


@pytest.mark.parametrize(
    "payload", ["not json", "[]", '{"type": "session.stopped"}', '{"reason": 5}']
)
def test_11_unreadable_stop_payload_is_not_woken(world, payload):
    seat = world.add(
        "a", "x", sessionStatus="exited", intentionallyStopped=True, assignedWorkCount=1
    )
    world.event(seat, "session.stopped", payload, 5)
    assert world.main("pass") == 0
    assert world.actions() == []


def test_11_infrastructure_node_is_never_woken(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min", nodeKind="infrastructure")
    assert world.main("pass") == 0
    assert world.actions() == []


# Reboots: the stops rigs-up records at boot don't hide who stopped a seat.

HAND_STOP = "Role move to agents/project-manager, Mark's yes on qitem-20261210"


def three_passes(world):
    for minute in range(3):
        moment = NOW + timedelta(minutes=minute)
        assert idle_stop.main(["pass"], now=moment) == 0


def test_restart_1_seat_idle_stop_stopped_is_woken_after_a_reboot(world, capsys):
    seat = world.add_stopped("a", "x", "idle-stop: idle 30 min")
    world.restore_stops(seat, 10)
    assert world.main("pass") == 0
    assert world.actions() == [
        ["launch", "a", "pod.x", "--json"],
        ["send", "--verify", "x@a", WAKE_TEXT],
    ]
    assert capsys.readouterr().out == "woke x@a\n"


def test_restart_2_three_reboots_still_wake_once(world, capsys):
    seat = world.add_stopped("a", "x", "idle-stop: idle 30 min")
    world.restore_stops(seat, 15, 10, 5)
    assert world.main("pass") == 0
    assert world.actions() == [
        ["launch", "a", "pod.x", "--json"],
        ["send", "--verify", "x@a", WAKE_TEXT],
    ]
    assert capsys.readouterr().out == "woke x@a\n"


@pytest.mark.parametrize("boots", [(10,), (15, 10, 5)])
def test_restart_3_seat_stopped_by_hand_stays_down(world, boots):
    seat = world.add_stopped("a", "x", HAND_STOP)
    world.restore_stops(seat, *boots)
    three_passes(world)
    assert world.actions() == []


@pytest.mark.parametrize("boots", [(), (10, 5)])
def test_restart_4_seat_with_only_restore_stops_stays_down(world, boots):
    seat = world.add_stopped("a", "x", rigs_up.RESTORE_STOP_REASON)
    world.restore_stops(seat, *boots)
    three_passes(world)
    assert world.actions() == []


def test_restart_5_hand_stop_after_idle_stop_decides(world):
    seat = world.add_stopped("a", "x", "idle-stop: idle 30 min")
    world.stopped(seat, HAND_STOP, 15)
    world.restore_stops(seat, 10)
    assert world.main("pass") == 0
    assert world.actions() == []


def test_restart_6_another_rigs_up_reason_decides(world):
    seat = world.add_stopped("a", "x", "idle-stop: idle 30 min")
    world.stopped(seat, "rigs-up: something else", 10, operator=None)
    assert world.main("pass") == 0
    assert world.actions() == []


@pytest.mark.parametrize(
    "payload", ["not json", "[]", '{"type": "session.stopped"}', '{"reason": 5}']
)
def test_restart_7_unreadable_stop_ends_the_walk(world, payload):
    seat = world.add_stopped("a", "x", "idle-stop: idle 30 min")
    world.event(seat, "session.stopped", payload, 15)
    world.restore_stops(seat, 10)
    assert world.main("pass") == 0
    assert world.actions() == []


@pytest.mark.parametrize("changes", [{"rows": 0}, {"intentionallyStopped": False}])
def test_restart_8_other_wake_conditions_still_hold(world, changes):
    seat = world.add_stopped("a", "x", "idle-stop: idle 30 min", **changes)
    world.restore_stops(seat, 10)
    assert world.main("pass") == 0
    assert world.actions() == []


def test_restart_9_status_names_only_the_seat_idle_stop_stopped(world, capsys):
    ours = world.add_stopped("a", "x", "idle-stop: idle 30 min")
    world.restore_stops(ours, 15, 10, 5)
    by_hand = world.add_stopped("a", "y", HAND_STOP)
    world.restore_stops(by_hand, 15, 10, 5)
    assert world.main("status") == 0
    assert capsys.readouterr().out == (
        "would wake x@a (1 rows)\nprotected rig hq\nprotected rig kernel\n"
    )
    assert world.actions() == []


def test_restart_10_newest_stop_ours_after_an_older_restore_stop_wakes(world):
    seat = world.add_stopped("a", "x", rigs_up.RESTORE_STOP_REASON)
    world.stopped(seat, "idle-stop: idle 40 min", 5)
    assert world.main("pass") == 0
    assert world.launches() == [["launch", "a", "pod.x", "--json"]]


def test_restart_11_both_tools_name_the_same_restore_reason():
    assert idle_stop.RESTORE_STOP_REASON == rigs_up.RESTORE_STOP_REASON


# Case 12: protection does not apply to waking.


def test_12_protected_seat_stopped_by_idle_stop_is_woken(world):
    world.add_stopped("kernel", "k", "idle-stop: idle 31 min")
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    assert world.main("pass", "--protect-seat", "x@a") == 0
    assert sorted(call[1] for call in world.launches()) == ["a", "kernel"]


# Case 13: a wake that fails raises one row to Operator.


def test_13_failed_launch_raises_one_row_and_goes_on(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.fail("launch", "a", "pod.x", stderr="launch broke\nsecond line")
    assert world.main("pass") == 0
    out = capsys.readouterr().out
    assert "wake failed x@a: launch broke second line\n" in out
    assert "woke y@a\n" in out
    assert [call for call in world.calls if call[0] == "queue"] == [
        [
            "queue",
            "list",
            "--destination",
            "main-lead@hq",
            "--tag",
            "idle-stop-seat:x@a",
            "--json",
        ],
        world.creates()[0],
    ]
    create = world.creates()[0]
    assert create[:7] == [
        "queue",
        "create",
        "--source",
        "idle-stop",
        "--destination",
        "main-lead@hq",
        "--tags",
    ]
    assert create[7] == "project:openrig-team,item:idle-stop,idle-stop-seat:x@a"
    assert create[8] == "--body-file"
    assert not Path(create[9]).exists()
    body = world.bodies[0]
    assert "x@a" in body
    assert "rig launch a pod.x --json" in body
    assert "exit code 1" in body
    assert "launch broke\nsecond line" in body
    assert "by hand" in body
    assert world.sends() == [["send", "--verify", "y@a", WAKE_TEXT]]


def test_13_failed_send_raises_a_row_naming_the_send(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("send", stderr="unconfirmed", rc=1)
    assert world.main("pass") == 0
    assert capsys.readouterr().out == "wake failed x@a: unconfirmed\n"
    assert len(world.creates()) == 1
    assert shlex.join(["rig", "send", "--verify", "x@a", WAKE_TEXT]) in world.bodies[0]


def test_13_row_body_in_full_when_the_output_is_on_stdout(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("send", rc=1, stderr="", stdout="  not\nconfirmed  \n")
    assert world.main("pass") == 0
    assert capsys.readouterr().out == "wake failed x@a: not confirmed\n"
    assert world.bodies == [
        "idle-stop could not wake x@a.\n"
        "\n"
        "The command was:\n"
        "\n"
        "    rig send --verify x@a 'idle-stop started you again: check your queue.'\n"
        "\n"
        "It failed with exit code 1. Its error output:\n"
        "\n"
        "not\nconfirmed\n"
        "\n"
        "The seat holds queue rows. If it is still stopped, Operator can start it by "
        "hand with `rig launch a pod.x --json`. Either way, tell it to check its "
        "queue.\n"
    ]


@pytest.fixture
def ascii_locale():
    """The C locale's ASCII text encoding, for the length of one test."""
    if sys.flags.utf8_mode:
        pytest.skip("Python's UTF-8 mode ignores the locale's text encoding")
    saved = locale.setlocale(locale.LC_CTYPE)
    locale.setlocale(locale.LC_CTYPE, "C")
    try:
        assert codecs.lookup(locale.getencoding()).name == "ascii"
        yield
    finally:
        locale.setlocale(locale.LC_CTYPE, saved)


def test_13_row_body_is_utf8_under_an_ascii_locale(world, capsys, ascii_locale):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("launch", stderr="can\u2019t start \u00e9t\u00e9")
    assert world.main("pass") == 0
    assert (
        capsys.readouterr().out == "wake failed x@a: can\u2019t start \u00e9t\u00e9\n"
    )
    assert len(world.bodies) == 1
    assert "\n\ncan\u2019t start \u00e9t\u00e9\n\n" in world.bodies[0]


@pytest.mark.parametrize("state", ["pending", "in-progress", "blocked"])
def test_13_open_row_for_the_seat_means_no_new_row(world, state):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("launch")
    world.queue_rows = [
        {"qitemId": "q1", "state": state, "tags": ["idle-stop-seat:x@a"]}
    ]
    assert world.main("pass") == 0
    assert world.creates() == []


@pytest.mark.parametrize("state", ["done", "handed-off", "failed"])
def test_13_closed_row_for_the_seat_does_not_block_a_new_one(world, state):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("launch")
    world.queue_rows = [
        {"qitemId": "q1", "state": state, "tags": ["idle-stop-seat:x@a"]}
    ]
    assert world.main("pass") == 0
    assert len(world.creates()) == 1


@pytest.mark.parametrize("stdout", ["not json", '{"rows": []}', "[5]"])
def test_13_unreadable_row_list_still_raises_the_row(world, stdout):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("launch")
    world.queue_list_stdout = stdout
    assert world.main("pass") == 0
    assert len(world.creates()) == 1


def test_13_failed_row_list_still_raises_the_row(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("launch")
    world.queue_list_rc = 1
    assert world.main("pass") == 0
    assert len(world.creates()) == 1


def test_13_failed_row_create_is_reported_and_pass_goes_on(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.fail("launch", "a", "pod.x")
    world.fail("queue", "create", stderr="queue down")
    assert world.main("pass") == 0
    captured = capsys.readouterr()
    assert "row failed x@a: queue down" in captured.err
    assert "woke y@a\n" in captured.out


def test_13_failure_with_no_output_names_the_exit_code(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("launch", rc=4, stderr="")
    assert world.main("pass") == 0
    assert "wake failed x@a: exit code 4\n" in capsys.readouterr().out
    assert "exit code 4" in world.bodies[0]
    assert world.bodies[0] == (
        "idle-stop could not wake x@a.\n"
        "\n"
        "The command was:\n"
        "\n"
        "    rig launch a pod.x --json\n"
        "\n"
        "It failed with exit code 4. Its error output:\n"
        "\n"
        "\n"
        "\n"
        "The seat holds queue rows. If it is still stopped, Operator can start it by "
        "hand with `rig launch a pod.x --json`. Either way, tell it to check its "
        "queue.\n"
    )


# Case 14: a failed stop does not end the pass.


def test_14_failed_stop_does_not_stop_the_pass(world, capsys):
    world.activity(world.add("a", "x"), 40)
    world.activity(world.add("a", "y"), 35)
    world.fail("seat", "stop", "x@a", stderr="seat busy")
    assert world.main("pass") == 0
    assert world.stopped_seats() == ["x@a", "y@a"]
    assert capsys.readouterr().out == (
        "stop failed x@a: seat busy\nstopped y@a (idle 35 min)\n"
    )


def test_14_failed_stop_does_not_use_the_cap(world):
    world.activity(world.add("a", "x"), 40)
    world.activity(world.add("a", "y"), 35)
    world.fail("seat", "stop", "x@a")
    assert world.main("pass", "--max-stops", "1") == 0
    assert world.stopped_seats() == ["x@a", "y@a"]


# Case 15: an unreadable API means no action and exit 1.


RIGS_URL = "http://127.0.0.1:7433/api/rigs"


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (
            lambda w: setattr(w, "api_error", urllib.error.URLError("refused")),
            f"{RIGS_URL}: <urlopen error refused>",
        ),
        (
            lambda w: setattr(w, "api_error", ConnectionResetError("reset")),
            f"{RIGS_URL}: reset",
        ),
        (
            lambda w: setattr(w, "api_raw", b"<html>not json</html>"),
            f"{RIGS_URL}: Expecting value: line 1 column 1 (char 0)",
        ),
        (
            lambda w: setattr(w, "api_raw", b'{"rigs": []}'),
            "/api/rigs: unexpected answer",
        ),
        (lambda w: setattr(w, "api_raw", b"[5]"), "/api/rigs: unexpected answer"),
        (
            lambda w: setattr(w, "api_raw", b'[{"id": "id-a"}]'),
            "/api/rigs: unexpected answer",
        ),
        (
            lambda w: w.config_rc.update({"daemon.host": 1}),
            "cannot read daemon.host: config unreadable",
        ),
        (
            lambda w: w.config_rc.update({"daemon.port": 1}),
            "cannot read daemon.port: config unreadable",
        ),
        (
            lambda w: w.config_stdout.update({"daemon.host": " \n"}),
            "cannot read daemon.host: exit code 0",
        ),
        (
            lambda w: w.config_stdout.update({"daemon.port": "\n"}),
            "cannot read daemon.port: exit code 0",
        ),
    ],
    ids=[
        "unreachable",
        "reset",
        "invalid-json",
        "not-a-list",
        "not-objects",
        "no-name",
        "no-host",
        "no-port",
        "empty-host",
        "empty-port",
    ],
)
def test_15_unreadable_api_exits_1_without_acting(world, capsys, setup, message):
    world.activity(world.add("a", "x"), 40)
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    setup(world)
    assert world.main("pass") == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"daemon API unreadable: {message}\n"
    assert world.actions() == []


@pytest.mark.parametrize(
    ("nodes", "message"),
    [
        ({"nodes": []}, "unexpected answer"),
        ([5], "unexpected answer"),
        (
            [{"nodeKind": "agent", "runtime": "codex", "nodeId": "n"}],
            "agent node without its names",
        ),
    ],
    ids=["not-a-list", "not-objects", "no-session-name"],
)
def test_15_unexpected_nodes_exit_1_without_acting(world, capsys, nodes, message):
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.rigs["b"] = nodes
    assert world.main("pass") == 1
    captured = capsys.readouterr()
    assert captured.err == (f"daemon API unreadable: /api/rigs/id-b/nodes: {message}\n")
    assert world.actions() == []


def test_15_status_also_exits_1(world, capsys):
    world.api_error = urllib.error.URLError("refused")
    assert world.main("status") == 1
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


# Case 16: unavailable history means no stop and no wake, and exit 0.


def drop(world, statement):
    with closing(sqlite3.connect(world.database)) as connection:
        connection.executescript(statement)
        connection.commit()


@pytest.mark.parametrize(
    ("breakage", "message"),
    [
        (
            lambda w: w.config_rc.update({"db.path": 1}),
            "cannot read db.path: config unreadable",
        ),
        (
            lambda w: w.config_stdout.update({"db.path": "  \n"}),
            "cannot read db.path: exit code 0",
        ),
        (
            lambda w: drop(w, "DROP TABLE events;"),
            "events lacks created_at, node_id, payload, seq, type",
        ),
        (
            lambda w: drop(w, "ALTER TABLE events DROP COLUMN payload;"),
            "events lacks payload",
        ),
        (
            lambda w: drop(w, "ALTER TABLE events DROP COLUMN node_id;"),
            "events lacks node_id",
        ),
        (
            lambda w: drop(
                w,
                "ALTER TABLE events DROP COLUMN payload; "
                "ALTER TABLE events DROP COLUMN node_id;",
            ),
            "events lacks node_id, payload",
        ),
        (
            lambda w: drop(w, "DROP TABLE seat_runtime_switches;"),
            "seat_runtime_switches lacks canonical_session, phase",
        ),
        (
            lambda w: drop(
                w,
                "DROP TABLE seat_runtime_switches; "
                "CREATE TABLE seat_runtime_switches (id TEXT, canonical_session TEXT);",
            ),
            "seat_runtime_switches lacks phase",
        ),
        (lambda w: w.database.unlink(), "{db}: unable to open database file"),
    ],
    ids=[
        "no-path",
        "empty-path",
        "no-events",
        "no-payload",
        "no-node-id",
        "no-payload-or-node-id",
        "no-switches",
        "no-phase",
        "no-file",
    ],
)
def test_16_unavailable_history_stops_and_wakes_nothing(
    world, capsys, breakage, message
):
    world.activity(world.add("a", "x"), 40)
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    breakage(world)
    assert world.main("pass") == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    expected = message.format(db=world.database)
    assert captured.err == f"activity history unavailable: {expected}\n"
    assert world.actions() == []


def test_16_status_reports_unavailable_history_and_protection(world, capsys):
    world.activity(world.add("a", "x"), 40)
    world.config_rc["db.path"] = 1
    assert world.main("status") == 0
    captured = capsys.readouterr()
    assert captured.out == "protected rig hq\nprotected rig kernel\n"
    assert captured.err.startswith("activity history unavailable: ")


# Case 17: the database is opened read-only.


def test_17_history_connection_rejects_writes(world, monkeypatch):
    world.activity(world.add("a", "x"), 40)
    original = sqlite3.connect
    observed = []

    def inspect(*args, **kwargs):
        connection = original(*args, **kwargs)
        observed.append((args, kwargs))
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE should_not_exist (value TEXT)")
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM events")
        return connection

    monkeypatch.setattr(idle_stop.sqlite3, "connect", inspect)
    assert world.main("pass") == 0
    assert observed == [((f"file:{world.database}?mode=ro",), {"uri": True})]
    with closing(original(world.database)) as connection:
        assert connection.execute("SELECT count(*) FROM events").fetchone() == (1,)


# Case 18: status changes nothing.


def test_18_status_prints_and_changes_nothing(world, capsys):
    world.activity(world.add("a", "x"), 41)
    world.add_stopped("a", "y", "idle-stop: idle 31 min", rows=2)
    assert world.main("status", "--protect-rig", "hq", "--protect-rig", "kernel") == 0
    assert capsys.readouterr().out == (
        "would wake y@a (2 rows)\n"
        "would stop x@a (idle 41 min)\n"
        "protected rig hq\n"
        "protected rig kernel\n"
    )
    assert world.actions() == []
    assert world.reads == {"a": 1}


def test_18_status_applies_the_cap_and_lists_protection_once(world, capsys):
    seven_idle_seats(world)
    assert (
        world.main(
            "status", "--max-stops", "2", "--protect-rig", "z", "--protect-rig", "z"
        )
        == 0
    )
    assert capsys.readouterr().out == (
        "would stop s1@a (idle 37 min)\n"
        "would stop s3@a (idle 36 min)\n"
        "protected rig z\n"
    )
    assert world.actions() == []


# Case 19: the dev container.


@pytest.fixture
def host_run(monkeypatch):
    calls = []
    monkeypatch.setattr(idle_stop, "_inside_dev", lambda: False)
    monkeypatch.setenv("PATH", "/p")

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=calls_exit[0])

    calls_exit = [0]
    monkeypatch.setattr(idle_stop.subprocess, "run", run)
    monkeypatch.setattr(
        idle_stop.urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("the host side read the API"),
    )
    return calls, calls_exit


@pytest.mark.parametrize("code", [0, 3])
def test_19_outside_the_container_reruns_inside(host_run, code):
    calls, calls_exit = host_run
    calls_exit[0] = code
    assert idle_stop.main(["pass", "--rig", "a"]) == code
    assert calls == [
        (
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                "env",
                "PATH=/p",
                str(Path(idle_stop.__file__).resolve()),
                "pass",
                "--rig",
                "a",
            ],
            {"check": False},
        )
    ]


def test_19_outside_the_container_uses_process_arguments(host_run, monkeypatch):
    calls, _ = host_run
    monkeypatch.setattr(sys, "argv", ["idle-stop", "status"])
    assert idle_stop.main() == 0
    assert calls[0][0][-1] == "status"


def test_19_inside_the_container_runs_directly(world, capsys):
    world.activity(world.add("a", "x"), 40)
    assert world.main("status") == 0
    assert not any(call[0] == "distrobox" for call in world.calls)
    assert "would stop x@a (idle 40 min)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("marker", "expected"),
    [('name="dev"\n', True), ('name="other"\n', False), (OSError("unreadable"), False)],
)
def test_19_inside_dev_checks_container_marker(monkeypatch, marker, expected):
    def read_text(path, *args, **kwargs):
        assert path == Path("/run/.containerenv")
        if isinstance(marker, OSError):
            raise marker
        return marker

    monkeypatch.setattr(Path, "read_text", read_text)
    assert idle_stop._inside_dev() is expected


def test_19_module_entry_runs_status_with_the_real_clock(world, monkeypatch, capsys):
    import runpy

    seat = world.add("a", "x")
    with closing(sqlite3.connect(world.database)) as connection:
        connection.execute(
            "INSERT INTO events (rig_id, node_id, type, payload, created_at) "
            "VALUES ('id-a', ?, 'agent.activity', '{}', '2000-01-01 00:00:00')",
            (seat["nodeId"],),
        )
        connection.commit()
    seat["startupCompletedAt"] = "2000-01-01T00:00:00.000Z"
    monkeypatch.setattr(sys, "argv", ["idle-stop", "status", "--protect-rig", "hq"])
    with pytest.raises(SystemExit) as result:
        runpy.run_module("tools.idle_stop", run_name="__main__")
    assert result.value.code == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("would stop x@a (idle ")
    assert out[1] == "protected rig hq"


def test_19_main_without_a_clock_reads_the_real_one(world, capsys):
    start = datetime(2000, 1, 1, tzinfo=timezone.utc)
    world.add(
        "a",
        "x",
        sessionStartedAt="2000-01-01T00:00:00.000Z",
        startupCompletedAt="2000-01-01T00:00:00.000Z",
        lastActivityAt="2000-01-01T00:00:00.000Z",
    )
    before = datetime.now(timezone.utc)
    assert idle_stop.main(["status", "--protect-rig", "hq"]) == 0
    after = datetime.now(timezone.utc)
    lowest = int((before - start).total_seconds() // 60)
    highest = int((after - start).total_seconds() // 60)
    allowed = [
        f"would stop x@a (idle {minutes} min)"
        for minutes in range(lowest, highest + 1)
    ]
    out = capsys.readouterr().out.splitlines()
    assert out[0] in allowed
    assert out[1:] == ["protected rig hq"]


# The command line.


@pytest.fixture
def plain_help(monkeypatch):
    """Help text as one wide, colourless block, the same on every Python."""
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)


def help_text(world, capsys, *args):
    with pytest.raises(SystemExit) as result:
        world.main(*args)
    assert result.value.code == 0
    assert world.calls == []
    return " ".join(capsys.readouterr().out.split())


def test_cli_help_names_the_tool_and_its_actions(world, capsys, plain_help):
    text = help_text(world, capsys, "--help")
    assert text.startswith("usage: idle-stop [-h] {status,pass} ... ")
    assert " Stop idle OpenRig seats and wake them for work. " in text
    assert " status say what a pass would do " in text
    assert " pass stop idle seats and wake stopped ones" in text


@pytest.mark.parametrize("action", ["status", "pass"])
def test_cli_action_help_names_each_option_value(world, capsys, plain_help, action):
    text = help_text(world, capsys, action, "--help")
    assert text.startswith(
        f"usage: idle-stop {action} [-h] [--rig NAME] [--protect-rig NAME] "
        "[--protect-seat SEAT] [--idle-minutes IDLE_MINUTES] "
        "[--max-stops MAX_STOPS] "
    )


def test_cli_without_an_action_is_refused(world, capsys, plain_help):
    world.activity(world.add("a", "x"), 40)
    with pytest.raises(SystemExit) as result:
        world.main()
    assert result.value.code == 2
    assert world.calls == []
    assert capsys.readouterr().err.endswith(
        "idle-stop: error: the following arguments are required: action\n"
    )
