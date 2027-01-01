"""Behaviour of the idle-stop pass (idle-stop slice 01, cases 1-19, and slice 02).

The daemon API, every ``rig`` call and the clock are faked. The activity
history is a temporary SQLite database built with the daemon's real columns of
the six tables the tool reads: ``events``, ``seat_runtime_switches``,
``queue_items``, ``queue_transition_wakes``, ``watchdog_jobs`` and
``watchdog_history``.
"""

import codecs
import io
import json
import locale
import os
import shlex
import sqlite3
import sys
import time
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

# The next four are the daemon's own CREATE TABLE statements, read from the live
# database's sqlite_master.
QUEUE_TABLE = """CREATE TABLE queue_items (qitem_id TEXT PRIMARY KEY,
    ts_created TEXT NOT NULL, ts_updated TEXT NOT NULL,
    source_session TEXT NOT NULL, destination_session TEXT NOT NULL,
    state TEXT NOT NULL, priority TEXT NOT NULL DEFAULT 'routine', tier TEXT,
    tags TEXT, blocked_on TEXT, handed_off_to TEXT, handed_off_from TEXT,
    expires_at TEXT, chain_of_record TEXT, body TEXT NOT NULL,
    closure_reason TEXT, closure_target TEXT, closure_required_at TEXT,
    claimed_at TEXT, last_nudge_attempt TEXT, last_nudge_result TEXT,
    last_heartbeat TEXT, resolution TEXT, target_repo TEXT, summary TEXT,
    evidence_ref TEXT, minting_generation_uuid TEXT,
    claimed_by_generation_uuid TEXT,
    human_intent TEXT CHECK (human_intent IN ('decision', 'update')),
    human_detail TEXT, reply_to TEXT, human_questions TEXT, human_answers TEXT,
    last_nudge_input_box TEXT, delegated_decision TEXT, content_erased_at TEXT,
    return_route TEXT, return_route_basis TEXT, relayed_answers TEXT,
    evidence_ref_roots TEXT)"""

WAKES_TABLE = """CREATE TABLE queue_transition_wakes (
    transition_id INTEGER PRIMARY KEY, qitem_id TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('armed', 'fired')),
    wake_kind TEXT NOT NULL CHECK (wake_kind IN ('watchdog', 'timer', 'blocker')),
    wake_ref TEXT NOT NULL, delivery_status TEXT)"""

JOBS_TABLE = """CREATE TABLE watchdog_jobs (job_id TEXT PRIMARY KEY,
    policy TEXT NOT NULL, spec_yaml TEXT NOT NULL, target_session TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL, active_wake_interval_seconds INTEGER,
    scan_interval_seconds INTEGER, last_evaluation_at TEXT, last_fire_at TEXT,
    actionable INTEGER NOT NULL DEFAULT 0, last_actionable_at TEXT,
    state TEXT NOT NULL DEFAULT 'active', registered_by_session TEXT NOT NULL,
    registered_at TEXT NOT NULL, terminal_reason TEXT,
    registered_by_generation_uuid TEXT, target_generation_uuid TEXT,
    watched_file_path TEXT, threshold_bytes INTEGER, requires_job_id TEXT,
    last_fired_generation_uuid TEXT, watched_file_generation_uuid TEXT,
    last_fired_condition TEXT, threshold_tokens INTEGER, threshold_percent REAL,
    threshold_compactions INTEGER, threshold_floor_tokens INTEGER)"""

HISTORY_TABLE = """CREATE TABLE watchdog_history (history_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES watchdog_jobs(job_id),
    evaluated_at TEXT NOT NULL, outcome TEXT NOT NULL, skip_reason TEXT,
    delivery_target_session TEXT, delivery_status TEXT, delivery_message TEXT,
    evaluation_notes TEXT)"""


def timer_text(qitem):
    return (
        f"idle-stop started you again: the wake timer for {qitem} fired while you "
        "were stopped, and OpenRig will deliver it within 5 minutes."
    )


def ago(minutes):
    """The daemon database's created_at form, minutes before NOW."""
    return (NOW - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def iso(minutes):
    """The API's timestamp form, minutes before NOW."""
    moment = NOW - timedelta(minutes=minutes)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")


REAL_RUN = idle_stop.subprocess.run


def hanging_rig(tmp_path, monkeypatch):
    """A real ``rig`` on the path that sleeps. Returns the file that gets its process id.

    The sleep is bounded, so that a call without a limit ends and fails the case.
    """
    pid = tmp_path / "pid"
    program = tmp_path / "rig"
    program.write_text(f"#!/bin/sh\necho $$ > {shlex.quote(str(pid))}\nexec sleep 5\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return pid


class World:
    """A fake daemon: its API, its database and the rig command."""

    def __init__(self, tmp_path, monkeypatch):
        self.rigs = {}
        self.reads = {}
        self.on_reread = {}
        self.calls = []
        self.bodies = []
        self.failures = {}
        self.hangs = []
        self.limits = []
        self.once = {}
        self.now = 1000.0
        self.slept = []
        self.takes = {}
        self.call_times = []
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
            for table in (
                EVENTS_TABLE,
                SWITCHES_TABLE,
                QUEUE_TABLE,
                WAKES_TABLE,
                JOBS_TABLE,
                HISTORY_TABLE,
            ):
                connection.execute(table)
            connection.commit()
        self.history_rows = 0
        monkeypatch.setattr(idle_stop.subprocess, "run", self.run)
        monkeypatch.setattr(idle_stop.urllib.request, "urlopen", self.urlopen)
        # The pass's own clock: a wait takes no real time.
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep)
        monkeypatch.setattr(idle_stop, "time", clock, raising=False)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def fail_once(self, *prefix, rc=1, stderr="refused"):
        """One call that starts with ``prefix`` fails; asked again, the one after it fails."""
        self.once.setdefault(prefix, []).append((rc, stderr, ""))

    def times_of(self, word):
        """When each call of ``rig <word>`` was made, by the pass's clock."""
        return [moment for call, moment in self.call_times if call[0] == word]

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

    def event(self, node, kind, payload, minutes, created_at=None):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "INSERT INTO events (rig_id, node_id, type, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    node["rigId"],
                    node["nodeId"],
                    kind,
                    payload,
                    created_at or ago(minutes),
                ),
            )
            connection.commit()

    def sql(self, statement, values):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(statement, values)
            connection.commit()

    def queue_row(self, node, qitem, state="blocked"):
        """A queue row for the seat, with the columns `rig queue create` fills."""
        self.sql(
            "INSERT INTO queue_items (qitem_id, ts_created, ts_updated, "
            "source_session, destination_session, state, tags, blocked_on, body) "
            "VALUES (?, ?, ?, 'idle-stop-gate', ?, ?, 'project:openrig-team', "
            "'external:idle-stop-gate', 'Close this row with the word.')",
            (qitem, iso(60), iso(60), node["canonicalSessionName"], state),
        )

    def set_state(self, qitem, state):
        self.sql("UPDATE queue_items SET state = ? WHERE qitem_id = ?", (state, qitem))

    def wake_entry(self, qitem, phase, kind, ref):
        """One queue_transition_wakes entry, as the daemon appends them."""
        self.sql(
            "INSERT INTO queue_transition_wakes (qitem_id, phase, wake_kind, "
            "wake_ref, delivery_status) VALUES (?, ?, ?, ?, ?)",
            (qitem, phase, kind, ref, "ok" if phase == "fired" else None),
        )

    def job(self, job_id, node, state="active"):
        """The periodic-reminder job `rig queue block --wake-after` registers."""
        self.sql(
            "INSERT INTO watchdog_jobs (job_id, policy, spec_yaml, target_session, "
            "interval_seconds, state, registered_by_session, registered_at, "
            "terminal_reason) VALUES (?, 'periodic-reminder', 'policy: x', ?, 240, "
            "?, 'queue', ?, ?)",
            (
                job_id,
                node["canonicalSessionName"],
                state,
                iso(60),
                "park_timer_fired_once" if state == "terminal" else None,
            ),
        )

    def history(self, job_id, outcome, evaluated_at, history_id=None):
        """One evaluation of the job: `failed` when the seat was not found."""
        self.history_rows += 1
        failed = outcome == "failed"
        self.sql(
            "INSERT INTO watchdog_history (history_id, job_id, evaluated_at, outcome, "
            "delivery_status, evaluation_notes) VALUES (?, ?, ?, ?, ?, ?)",
            (
                history_id or f"history-{self.history_rows:03}",
                job_id,
                evaluated_at,
                outcome,
                "failed" if failed else "ok",
                json.dumps(
                    {"deliveryReason": "Session x not found", "retryAt": evaluated_at}
                    if failed
                    else {}
                ),
            ),
        )

    def park(self, node, qitem, history=(), job_state="active"):
        """A row blocked on an outside gate with a wake timer, and the timer's
        evaluations as (outcome, minutes before NOW) pairs. Returns the job id."""
        job_id = f"job-{qitem}"
        self.queue_row(node, qitem)
        self.wake_entry(qitem, "armed", "timer", job_id)
        self.job(job_id, node, job_state)
        for outcome, minutes in history:
            self.history(job_id, outcome, iso(minutes))
        return job_id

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
        if any(command[1 : 1 + len(prefix)] == prefix for prefix in self.hangs):
            self.calls.append(command[1:])
            self.call_times.append((command[1:], self.now))
            return REAL_RUN(["sleep", "3"], **kwargs)
        self.limits.append(kwargs.pop("timeout", None))
        assert kwargs == {
            "stdin": idle_stop.subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "check": False,
        }
        assert command[0] == "rig"
        args = command[1:]
        self.calls.append(args)
        self.call_times.append((args, self.now))
        self.now += self.takes.get(tuple(args[:3]), 0)
        for prefix, queued in self.once.items():
            if tuple(args[: len(prefix)]) == prefix and queued:
                rc, stderr, stdout = queued.pop(0)
                return SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)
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
        (lambda world, seat: seat.update(pendingWorkCount=None), "work count unknown"),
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
    assert capsys.readouterr().out == "left x@a: holds 1 active rows\n"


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


@pytest.mark.parametrize("field", ["pendingWorkCount", "inProgressWorkCount"])
def test_10_any_active_row_wakes(world, field):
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
        "a",
        "x",
        sessionStatus="exited",
        intentionallyStopped=True,
        pendingWorkCount=1,
        assignedWorkCount=1,
    )
    assert world.main("pass") == 0
    assert world.actions() == []


@pytest.mark.parametrize(
    "payload", ["not json", "[]", '{"type": "session.stopped"}', '{"reason": 5}']
)
def test_11_unreadable_stop_payload_is_not_woken(world, payload):
    seat = world.add(
        "a",
        "x",
        sessionStatus="exited",
        intentionallyStopped=True,
        pendingWorkCount=1,
        assignedWorkCount=1,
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
        "would wake x@a (1 active rows)\nprotected rig hq\nprotected rig kernel\n"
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
    assert capsys.readouterr().out == "wake failed x@a: unconfirmed\n" * 2
    assert len(world.creates()) == 1
    assert shlex.join(["rig", "send", "--verify", "x@a", WAKE_TEXT]) in world.bodies[0]


def test_13_row_body_in_full_when_the_output_is_on_stdout(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("send", rc=1, stderr="", stdout="  not\nconfirmed  \n")
    assert world.main("pass") == 0
    assert capsys.readouterr().out == "wake failed x@a: not confirmed\n" * 2
    tried = (
        "    rig send --verify x@a 'idle-stop started you again: check your queue.'\n"
        "\n"
        "It failed with exit code 1. Its error output:\n"
        "\n"
        "not\nconfirmed\n"
        "\n"
    )
    # The stand-in's seat stays down, so the second try launches it and sends again.
    assert world.bodies == [
        "idle-stop could not wake x@a, in two tries.\n"
        "\n"
        "The first try's command was:\n"
        "\n"
        f"{tried}"
        "The second try's command was:\n"
        "\n"
        f"{tried}"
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
        capsys.readouterr().out == "wake failed x@a: can\u2019t start \u00e9t\u00e9\n" * 2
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
    tried = "    rig launch a pod.x --json\n\nIt failed with exit code 4. Its error output:\n\n\n\n"
    assert world.bodies[0] == (
        "idle-stop could not wake x@a, in two tries.\n"
        "\n"
        "The first try's command was:\n"
        "\n"
        f"{tried}"
        "The second try's command was:\n"
        "\n"
        f"{tried}"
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
        (
            lambda w: drop(w, "DROP TABLE queue_items;"),
            "queue_items lacks destination_session, qitem_id, state",
        ),
        (
            lambda w: drop(w, "DROP TABLE queue_transition_wakes;"),
            (
                "queue_transition_wakes lacks phase, qitem_id, transition_id, "
                "wake_kind, wake_ref"
            ),
        ),
        (
            lambda w: drop(
                w, "ALTER TABLE queue_transition_wakes DROP COLUMN wake_ref;"
            ),
            "queue_transition_wakes lacks wake_ref",
        ),
        (
            lambda w: drop(w, "DROP TABLE watchdog_jobs;"),
            "watchdog_jobs lacks job_id, state",
        ),
        (
            lambda w: drop(w, "DROP TABLE watchdog_history;"),
            "watchdog_history lacks evaluated_at, history_id, job_id, outcome",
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
        "no-queue-items",
        "no-wakes",
        "no-wake-ref",
        "no-jobs",
        "no-watchdog-history",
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
        "would wake y@a (2 active rows)\n"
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
        f"would stop x@a (idle {minutes} min)" for minutes in range(lowest, highest + 1)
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


# Slice 02, parked rows: cases P1-P16 of its SPEC. A parked row is a `blocked`
# queue row. It is owed a wake when its timer fired at the stopped seat and the
# daemon could not deliver the reminder: its newest wake entry is an armed
# timer, the timer's job is active and the job's newest evaluation failed.


def parked_seat(world, name="x", **changes):
    """A running, otherwise stoppable seat whose only row is parked."""
    fields = {"blockedWorkCount": 1, "assignedWorkCount": 1}
    fields.update(changes)
    seat = world.add("a", name, **fields)
    world.activity(seat, 40)
    return seat


def stopped_parked_seat(world, name="x", reason="idle-stop: idle 31 min", **changes):
    """A seat stopped 20 minutes ago whose only row is parked."""
    fields = {"blockedWorkCount": 1, "assignedWorkCount": 1}
    fields.update(changes)
    return world.add_stopped("a", name, reason, rows=0, **fields)


def wake_calls(seat, logical, text):
    return [["launch", "a", logical, "--json"], ["send", "--verify", seat, text]]


# P1: a parked row with nothing owed does not keep a seat running.


def test_p01_parked_row_with_an_armed_timer_is_stopped(world, capsys):
    seat = parked_seat(world)
    world.park(seat, "q1")
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]
    assert capsys.readouterr().out == "stopped x@a (idle 40 min)\n"


# P2: active rows keep a seat running, under their own reason.


@pytest.mark.parametrize(
    ("field", "state"),
    [("pendingWorkCount", "pending"), ("inProgressWorkCount", "in-progress")],
)
def test_p02_recheck_finds_an_active_row(world, capsys, field, state):
    seat = world.add("a", "x")

    def arrive():
        world.queue_row(seat, "q1", state)
        seat.update({field: 1, "assignedWorkCount": 1})

    world.on_reread["a"] = arrive
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: holds 1 active rows\n"


@pytest.mark.parametrize("field", ["pendingWorkCount", "inProgressWorkCount"])
def test_p02_active_row_prevents_the_stop(world, capsys, field):
    seat = parked_seat(world, **{field: 1, "blockedWorkCount": 0})
    world.queue_row(seat, "q1", "pending")
    assert world.main("pass") == 0
    assert world.stops() == []
    assert world.main("status") == 0
    assert "would stop" not in capsys.readouterr().out


# P3: an owed timer keeps a seat running.


def test_p03_recheck_finds_an_owed_timer(world, capsys):
    seat = world.add("a", "x")

    def park_and_fail():
        world.park(seat, "q1", history=[("failed", 5)])
        seat.update(blockedWorkCount=1, assignedWorkCount=1)

    world.on_reread["a"] = park_and_fail
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: owes a wake timer for q1\n"


def test_p03_owed_timer_prevents_the_stop(world, capsys):
    seat = parked_seat(world)
    world.park(seat, "q1", history=[("failed", 5)])
    assert world.main("pass") == 0
    assert world.stops() == []
    assert world.main("status") == 0
    assert "would stop" not in capsys.readouterr().out


def test_p03_reason_names_the_lowest_owed_row(world, capsys):
    seat = world.add("a", "x")

    def park_two():
        world.park(seat, "q2", history=[("failed", 5)])
        world.park(seat, "q1", history=[("failed", 5)])
        seat.update(blockedWorkCount=2, assignedWorkCount=2)

    world.on_reread["a"] = park_two
    assert world.main("pass") == 0
    assert capsys.readouterr().out == "left x@a: owes a wake timer for q1\n"


# P4: a timer that is delivered, finished, fired or replaced is not owed.


def sent_after_failed(world, seat):
    world.park(seat, "q1", history=[("failed", 10), ("sent", 5)])


def job_terminal(world, seat):
    world.park(seat, "q1", history=[("failed", 5)], job_state="terminal")


def timer_fired(world, seat):
    world.park(seat, "q1", history=[("failed", 5)])
    world.wake_entry("q1", "fired", "timer", "job-q1")


def blocker_wake_newest(world, seat):
    world.park(seat, "q1", history=[("failed", 5)])
    world.wake_entry("q1", "armed", "blocker", "q-blocker")


def sent_at_the_same_moment_with_a_higher_id(world, seat):
    job = world.park(seat, "q1")
    world.history(job, "failed", iso(5), "history-1")
    world.history(job, "sent", iso(5), "history-2")


def sent_later_with_a_lower_id(world, seat):
    job = world.park(seat, "q1")
    world.history(job, "sent", iso(5), "history-1")
    world.history(job, "failed", iso(10), "history-2")


def row_closed(world, seat):
    world.park(seat, "q1", history=[("failed", 5)])
    world.set_state("q1", "done")


def another_seats_row(world, seat):
    other = world.add("a", "y", sessionStatus="exited", intentionallyStopped=False)
    world.park(other, "q1", history=[("failed", 5)])


@pytest.mark.parametrize(
    "setup",
    [
        sent_after_failed,
        job_terminal,
        timer_fired,
        blocker_wake_newest,
        sent_at_the_same_moment_with_a_higher_id,
        sent_later_with_a_lower_id,
        row_closed,
        another_seats_row,
    ],
)
def test_p04_timer_not_owed_does_not_prevent_the_stop(world, capsys, setup):
    seat = parked_seat(world)
    setup(world, seat)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]
    assert capsys.readouterr().out == "stopped x@a (idle 40 min)\n"


# P5: an unreadable active count prevents the stop.


def no_pending_count(seat):
    del seat["pendingWorkCount"]


@pytest.mark.parametrize(
    "change",
    [
        no_pending_count,
        lambda seat: seat.update(pendingWorkCount=None),
        lambda seat: seat.update(inProgressWorkCount="1"),
        lambda seat: seat.update(inProgressWorkCount=True),
    ],
    ids=["no-pending", "pending-none", "in-progress-text", "in-progress-bool"],
)
def test_p05_unknown_active_count_prevents_the_stop(world, capsys, change):
    seat = world.add("a", "x")
    world.activity(seat, 40)
    change(seat)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert world.main("status") == 0
    assert "would stop" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "change",
    [
        no_pending_count,
        lambda seat: seat.update(pendingWorkCount=None),
        lambda seat: seat.update(inProgressWorkCount="1"),
        lambda seat: seat.update(inProgressWorkCount=True),
    ],
    ids=["no-pending", "pending-none", "in-progress-text", "in-progress-bool"],
)
def test_p05_recheck_says_the_work_count_is_unknown(world, capsys, change):
    seat = world.add("a", "x")
    world.on_reread["a"] = lambda: change(seat)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: work count unknown\n"


@pytest.mark.parametrize("value", [None, "1", 3])
def test_p05_blocked_and_assigned_counts_do_not_matter_off_pi(world, value):
    parked_seat(world, blockedWorkCount=value, assignedWorkCount=value)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]


# P6: a Pi seat keeps slice 01's rule for parked rows.


def test_p06_recheck_finds_a_pi_seat_with_a_parked_row(world, capsys):
    seat = world.add("a", "x", runtime="pi")

    def park():
        world.park(seat, "q1")
        seat.update(blockedWorkCount=1, assignedWorkCount=1)

    world.on_reread["a"] = park
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: pi seat holds 1 parked rows\n"


def test_p06_pi_seat_with_a_parked_row_is_not_stopped(world, capsys):
    seat = parked_seat(world, runtime="pi")
    world.park(seat, "q1")
    assert world.main("pass") == 0
    assert world.stops() == []
    assert world.main("status") == 0
    assert "would stop" not in capsys.readouterr().out


def test_p06_pi_seat_without_parked_rows_is_stopped(world):
    parked_seat(world, runtime="pi", blockedWorkCount=0, assignedWorkCount=0)
    assert world.main("pass") == 0
    assert world.stops() == [stop_call("x@a", 40)]


@pytest.mark.parametrize("value", [None, "1", True])
def test_p06_recheck_finds_a_pi_seat_parked_count_unknown(world, capsys, value):
    seat = world.add("a", "x", runtime="pi")
    world.on_reread["a"] = lambda: seat.update(blockedWorkCount=value)
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: work count unknown\n"


# P7: a stopped seat with only parked rows and nothing owed stays stopped.


def test_p07_parked_rows_alone_never_wake_a_stopped_seat(world, capsys):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1")
    for minute in range(3):
        later = NOW + timedelta(minutes=minute)
        assert idle_stop.main(["pass"], now=later) == 0
    assert world.actions() == []
    assert capsys.readouterr().out == ""


# P8: a timer that failed after the stop wakes the seat, naming the row.


def test_p08_timer_failed_after_the_stop_wakes_the_seat(world, capsys):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1", history=[("failed", 10)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))
    assert capsys.readouterr().out == "woke x@a\n"


def test_p08_newest_wake_entry_decides_over_an_older_one(world):
    seat = stopped_parked_seat(world)
    world.wake_entry("q1", "fired", "blocker", "q-blocker")
    world.park(seat, "q1", history=[("failed", 10)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))


def test_p08_later_wake_entry_of_another_row_does_not_hide_an_owed_timer(world):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1", history=[("failed", 10)])
    other = world.add("a", "y", sessionStatus="exited", intentionallyStopped=False)
    world.park(other, "q9")
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))


def test_p08_failed_watchdog_wake_is_not_an_owed_timer(world):
    seat = stopped_parked_seat(world)
    world.queue_row(seat, "q1")
    world.wake_entry("q1", "armed", "watchdog", "job-q1")
    world.job("job-q1", seat)
    world.history("job-q1", "failed", iso(10))
    assert world.main("pass") == 0
    assert world.actions() == []


def test_p08_failure_at_the_same_moment_with_a_higher_id_is_newest(world):
    seat = stopped_parked_seat(world)
    job = world.park(seat, "q1")
    world.history(job, "sent", iso(10), "history-1")
    world.history(job, "failed", iso(10), "history-2")
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))


def test_p08_later_failure_with_a_lower_id_is_newest(world):
    seat = stopped_parked_seat(world)
    job = world.park(seat, "q1")
    world.history(job, "failed", iso(5), "history-1")
    world.history(job, "sent", iso(10), "history-2")
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))


def test_p08_unknown_active_count_still_wakes_for_an_owed_timer(world):
    seat = stopped_parked_seat(world, pendingWorkCount=None)
    world.park(seat, "q1", history=[("failed", 10)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))


def test_p08_unknown_active_count_and_nothing_owed_is_not_woken(world):
    seat = stopped_parked_seat(world, pendingWorkCount=None)
    world.park(seat, "q1")
    assert world.main("pass") == 0
    assert world.actions() == []


# P9: a failure from before the stop never wakes the seat.


@pytest.mark.parametrize("minutes", [30, 20], ids=["before", "same-moment"])
def test_p09_failure_not_after_the_stop_does_not_wake(world, minutes):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1", history=[("failed", minutes)])
    assert world.main("pass") == 0
    assert world.actions() == []


def test_p09_unreadable_failure_time_does_not_wake(world):
    seat = stopped_parked_seat(world)
    job = world.park(seat, "q1")
    world.history(job, "failed", "garbage")
    assert world.main("pass") == 0
    assert world.actions() == []


def stopped_with_an_unreadable_stop_time(world, **changes):
    fields = {
        "sessionStatus": "exited",
        "intentionallyStopped": True,
        "activityState": None,
        "blockedWorkCount": 1,
        "assignedWorkCount": 1,
    }
    fields.update(changes)
    seat = world.add("a", "x", **fields)
    payload = json.dumps(
        {"type": "session.stopped", "reason": "idle-stop: idle 31 min"}
    )
    world.event(seat, "session.stopped", payload, 0, created_at="garbage")
    world.park(seat, "q1", history=[("failed", 10)])
    return seat


def test_p09_unreadable_stop_time_does_not_wake_for_a_timer(world):
    stopped_with_an_unreadable_stop_time(world)
    assert world.main("pass") == 0
    assert world.actions() == []


def test_p09_unreadable_stop_time_still_wakes_for_an_active_row(world):
    stopped_with_an_unreadable_stop_time(world, pendingWorkCount=1, assignedWorkCount=2)
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", WAKE_TEXT)


def test_p09_only_owed_rows_failed_after_the_stop_are_named(world):
    seat = stopped_parked_seat(world, blockedWorkCount=2, assignedWorkCount=2)
    world.park(seat, "q1", history=[("failed", 30)])
    world.park(seat, "q2", history=[("failed", 10)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q2"))


# P10: a parked row that unparks, or a new row, wakes the seat.


def unpark(world, seat):
    world.set_state("q1", "in-progress")
    world.wake_entry("q1", "fired", "blocker", "q-blocker")
    seat.update(inProgressWorkCount=1, blockedWorkCount=0)


def new_row(world, seat):
    world.queue_row(seat, "q2", "pending")
    seat.update(pendingWorkCount=1, assignedWorkCount=2)


@pytest.mark.parametrize("arrival", [unpark, new_row])
def test_p10_row_needing_the_seat_wakes_it_on_the_next_pass(world, capsys, arrival):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1")
    assert world.main("pass") == 0
    assert world.actions() == []
    arrival(world, seat)
    assert idle_stop.main(["pass"], now=NOW + timedelta(minutes=1)) == 0
    assert world.actions() == wake_calls("x@a", "pod.x", WAKE_TEXT)
    assert capsys.readouterr().out == "woke x@a\n"


def test_p10_active_rows_win_over_an_owed_timer(world, capsys):
    seat = stopped_parked_seat(world, pendingWorkCount=1, assignedWorkCount=2)
    world.park(seat, "q1", history=[("failed", 10)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", WAKE_TEXT)
    assert world.main("status") == 0
    assert "would wake x@a (1 active rows)\n" in capsys.readouterr().out


# P11: several owed timers make one wake, naming the lowest row.


def test_p11_two_owed_timers_make_one_wake_naming_the_lower_row(world):
    seat = stopped_parked_seat(world, blockedWorkCount=2, assignedWorkCount=2)
    world.park(seat, "q2", history=[("failed", 10)])
    world.park(seat, "q1", history=[("failed", 10)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))


# P12: an owed timer never wakes a seat another tool stopped.


def test_p12_owed_timer_wakes_only_a_seat_idle_stop_stopped(world):
    other = stopped_parked_seat(world, "x", reason="manual test")
    world.park(other, "q1", history=[("failed", 10)])
    ours = stopped_parked_seat(world, "y")
    world.park(ours, "q2", history=[("failed", 10)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("y@a", "pod.y", timer_text("q2"))


# A reboot between an idle-stop stop and a timer: the stop before rigs-up's
# decides who may wake the seat, and the newest stop, rigs-up's included,
# decides whether the timer is still owed.


def test_reboot_then_a_failed_timer_wakes_the_seat(world, capsys):
    seat = stopped_parked_seat(world)
    world.restore_stops(seat, 15, 10)
    world.park(seat, "q1", history=[("failed", 5)])
    assert world.main("pass") == 0
    assert world.actions() == wake_calls("x@a", "pod.x", timer_text("q1"))
    assert capsys.readouterr().out == "woke x@a\n"


@pytest.mark.parametrize("failed", [15, 10])
def test_timer_that_failed_by_the_newest_restore_stop_does_not_wake(world, failed):
    seat = stopped_parked_seat(world)
    world.restore_stops(seat, 10)
    world.park(seat, "q1", history=[("failed", failed)])
    assert world.main("pass") == 0
    assert world.actions() == []


def test_failed_timer_after_a_reboot_leaves_a_hand_stopped_seat_down(world):
    seat = stopped_parked_seat(world, reason=HAND_STOP)
    world.restore_stops(seat, 10)
    world.park(seat, "q1", history=[("failed", 5)])
    assert world.main("pass") == 0
    assert world.actions() == []


# P13: status names each cause and changes nothing.


def test_p13_status_names_the_cause_of_each_wake(world, capsys):
    running = parked_seat(world)
    world.park(running, "q1")
    owed = stopped_parked_seat(world, "w")
    world.park(owed, "q2", history=[("failed", 10)])
    world.add_stopped("a", "p", "idle-stop: idle 31 min")
    assert world.main("status") == 0
    assert capsys.readouterr().out == (
        "would wake w@a (wake timer for q2)\n"
        "would wake p@a (1 active rows)\n"
        "would stop x@a (idle 40 min)\n"
        "protected rig hq\n"
        "protected rig kernel\n"
    )
    assert world.actions() == []


# P14 is in case 16's breakages above: no-queue-items to no-watchdog-history.


# P15: a failed timer wake tells Operator what the wake was for.


def test_p15_failed_launch_on_a_timer_wake_names_the_timer(world, capsys):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1", history=[("failed", 10)])
    world.fail("launch", stderr="launch broke")
    assert world.main("pass") == 0
    assert capsys.readouterr().out == "wake failed x@a: launch broke\n" * 2
    assert world.sends() == []
    tried = "    rig launch a pod.x --json\n\nIt failed with exit code 1. Its error output:\n\nlaunch broke\n\n"
    assert world.bodies == [
        (
            "idle-stop could not wake x@a, in two tries.\n"
            "\n"
            "The first try's command was:\n"
            "\n"
            f"{tried}"
            "The second try's command was:\n"
            "\n"
            f"{tried}"
            "The wake was for the wake timer of q1, which fired while the seat was "
            "stopped, and OpenRig still owes the seat its reminder. If the seat is "
            "still stopped, Operator can start it by hand with "
            "`rig launch a pod.x --json`. "
            "OpenRig then delivers the reminder within 5 minutes.\n"
        )
    ]


def test_p15_failed_send_on_a_timer_wake_names_the_send(world, capsys):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1", history=[("failed", 10)])
    world.fail("send", stderr="unconfirmed")
    assert world.main("pass") == 0
    assert capsys.readouterr().out == "wake failed x@a: unconfirmed\n" * 2
    assert len(world.bodies) == 1
    assert (
        shlex.join(["rig", "send", "--verify", "x@a", timer_text("q1")])
        in world.bodies[0]
    )
    assert "The wake was for the wake timer of q1" in world.bodies[0]


# P16: the re-check before a stop sees a timer that has just failed.


def test_p16_recheck_finds_the_parked_row_now_owed(world, capsys):
    seat = parked_seat(world)
    job = world.park(seat, "q1")
    world.on_reread["a"] = lambda: world.history(job, "failed", iso(1))
    assert world.main("pass") == 0
    assert world.stops() == []
    assert capsys.readouterr().out == "left x@a: owes a wake timer for q1\n"


# The time limit on each call of rig (slice 08, cases l1-l4 and l8)


def hang(world, monkeypatch, *prefix):
    """The calls that start with ``prefix`` give no answer, with the limit lowered."""
    monkeypatch.setattr(idle_stop, "RIG_TIMEOUT_SECONDS", 0.3, raising=False)
    world.hangs.append(list(prefix))


def no_answer(word):
    return f"rig {word} gave no answer in 0.3 seconds; it may have worked all the same"


def test_l1_a_rig_that_hangs_is_ended_at_the_limit(tmp_path, monkeypatch):
    pid = hanging_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(idle_stop, "RIG_TIMEOUT_SECONDS", 0.5, raising=False)
    started = time.monotonic()

    result = idle_stop.rig("ps", "--nodes")

    assert time.monotonic() - started < 4
    assert result.args == ["rig", "ps", "--nodes"]
    assert (result.returncode, result.stdout, result.stderr) == (
        124,
        "",
        "rig ps gave no answer in 0.5 seconds; it may have worked all the same",
    )
    assert not Path(f"/proc/{pid.read_text().strip()}").exists()


def test_l2_a_launch_at_the_limit_raises_a_row_and_the_next_seat_is_woken(
    world, capsys, monkeypatch
):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    hang(world, monkeypatch, "launch", "a", "pod.x")

    assert world.main("pass") == 0

    out = capsys.readouterr().out
    assert f"wake failed x@a: {no_answer('launch')}\n" in out
    assert "woke y@a\n" in out
    [body] = world.bodies
    assert "It failed with exit code 124." in body
    assert no_answer("launch") in body
    # Once for each of the pass's two tries: rig() itself runs a call once.
    assert [call[:3] for call in world.calls].count(["launch", "a", "pod.x"]) == 2


def test_l3_a_stop_at_the_limit_is_reported_and_the_pass_goes_on(world, capsys, monkeypatch):
    for name in ("x", "y"):
        world.add("a", name)
    hang(world, monkeypatch, "seat", "stop", "x@a")

    assert world.main("pass") == 0

    out = capsys.readouterr().out
    assert f"stop failed x@a: {no_answer('seat')}\n" in out
    assert "stopped y@a" in out


def test_l4_a_config_read_at_the_limit_ends_the_pass(world, capsys, monkeypatch):
    world.add("a", "x")
    hang(world, monkeypatch, "config", "get", "daemon.host")

    assert world.main("pass") == 1

    assert capsys.readouterr().err == (
        f"daemon API unreadable: cannot read daemon.host: {no_answer('config')}\n"
    )
    assert world.actions() == []


def test_l8_every_call_of_rig_has_a_limit_of_180_seconds(world):
    world.add("a", "x")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")

    assert world.main("pass") == 0

    assert world.stops() and world.launches() and world.sends()
    assert world.limits == [180] * len(world.calls)


# A failed wake is tried again before anyone is told (slice 07, r1 to r8)


def now_running(world, seat):
    """The seat runs by the time its nodes are read again."""
    world.on_reread["a"] = lambda: seat.update(sessionStatus="running")


def woken(world):
    return [call for call in world.calls if call[0] in ("launch", "send")]


def launch_of(name):
    return ["launch", "a", f"pod.{name}", "--json"]


def send_of(name, message=WAKE_TEXT):
    return ["send", "--verify", f"{name}@a", message]


def test_r1_a_launch_that_fails_once_is_tried_again_after_20_seconds(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail_once("launch")

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x"), launch_of("x"), send_of("x")]
    first, second = world.times_of("launch")
    assert second - first == 20
    assert world.creates() == []
    assert capsys.readouterr().out == "wake failed x@a: refused\nwoke x@a\n"


def test_r2_a_seat_that_runs_at_the_second_look_is_only_sent_the_message(world, capsys):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail_once("launch", stderr="the outcome is UNKNOWN")
    now_running(world, seat)

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x"), send_of("x")]
    assert world.creates() == []
    assert "woke x@a\n" in capsys.readouterr().out


def test_r3_two_failed_tries_give_one_row_with_both_errors(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail_once("launch", stderr="the first error")
    world.fail_once("launch", rc=5, stderr="the second error")

    assert world.main("pass") == 0

    [body] = world.bodies
    assert body.index("the first error") < body.index("the second error")
    assert "exit code 1." in body and "exit code 5." in body
    assert len(world.creates()) == 1 and len(world.launches()) == 2


def test_r4_the_rest_of_the_pass_goes_before_the_second_try(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.add("a", "z")
    world.fail_once("launch", "a", "pod.x")

    assert world.main("pass") == 0

    assert [call[:3] for call in world.actions() if call[0] != "queue"] == [
        launch_of("x")[:3],
        launch_of("y")[:3],
        send_of("y")[:3],
        ["seat", "stop", "z@a"],
        launch_of("x")[:3],
        send_of("x")[:3],
    ]


def test_r5_a_message_that_fails_once_is_sent_again_without_a_launch(world):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail_once("send")
    now_running(world, seat)

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x"), send_of("x"), send_of("x")]
    assert world.creates() == []


def test_r6_a_state_that_cannot_be_read_ends_the_pass_without_a_row(world, capsys):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.fail("launch")
    world.node_error = urllib.error.URLError("connection refused")

    assert world.main("pass") == 1

    assert "daemon API unreadable: " in capsys.readouterr().err
    assert woken(world) == [launch_of("x"), launch_of("y")]
    assert world.creates() == []


@pytest.mark.parametrize("failures", [1, 2])
def test_r7_a_wake_for_a_timer_is_tried_again_with_the_timers_message(world, failures):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1", history=[("failed", 10)])
    for _ in range(failures):
        world.fail_once("send")
    now_running(world, seat)

    assert world.main("pass") == 0

    message = send_of("x", timer_text("q1"))
    assert woken(world) == [launch_of("x"), message, message]
    assert len(world.bodies) == failures - 1
    assert all("the wake timer of q1" in body for body in world.bodies)


def test_r8_a_launch_at_the_limit_whose_seat_runs_is_not_launched_again(world, monkeypatch):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    hang(world, monkeypatch, "launch")
    now_running(world, seat)

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x"), send_of("x")]
    assert world.creates() == []


def test_a_pass_already_20_seconds_on_does_not_wait(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.fail_once("launch", "a", "pod.x")
    world.takes["launch", "a", "pod.y"] = 30

    assert world.main("pass") == 0

    assert world.slept == [0]
    assert world.creates() == []


def test_a_seat_gone_at_the_second_look_is_left_without_a_row(world, capsys):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.fail("launch", "a", "pod.x")
    world.fail_once("launch", "a", "pod.y")
    world.on_reread["a"] = lambda: world.rigs["a"].remove(seat)

    assert world.main("pass") == 0

    assert "left x@a: no longer listed\n" in capsys.readouterr().out
    # The next failed wake still has its second try.
    assert [call[2] for call in world.launches()] == ["pod.x", "pod.y", "pod.y"]
    assert world.creates() == []


def test_the_second_try_comes_also_after_the_most_stops_of_a_pass(world):
    world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add("a", "y")
    world.add("a", "z")
    world.fail_once("launch")

    assert world.main("pass", "--max-stops", "1") == 0

    assert len(world.stops()) == 1 and len(world.launches()) == 2


# The second look at a seat that is stuck, or that somebody has stopped (r9 to r13)


def at_the_second_look(world, seat, **fields):
    world.on_reread["a"] = lambda: seat.update(fields)


LOOKED = "At the second look the seat was running, but its start had ended as {}, so it got no message."


@pytest.mark.parametrize("ended", ["attention_required", "failed"])
@pytest.mark.parametrize("word", ["launch", "send"])
def test_r9_a_seat_stuck_at_its_start_gets_no_message_and_a_row(world, capsys, word, ended):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail_once(word, stderr="attention_required: trust this folder?")
    at_the_second_look(world, seat, sessionStatus="running", startupStatus=ended)

    assert world.main("pass") == 0

    tried = [launch_of("x")] if word == "launch" else [launch_of("x"), send_of("x")]
    assert woken(world) == tried
    command = shlex.join(["rig", *tried[-1]])
    assert world.bodies == [
        "idle-stop could not wake x@a.\n"
        "\n"
        "The command was:\n"
        "\n"
        f"    {command}\n"
        "\n"
        "It failed with exit code 1. Its error output:\n"
        "\n"
        "attention_required: trust this folder?\n"
        "\n"
        f"{LOOKED.format(ended)}\n"
        "\n"
        "The seat holds queue rows. Operator can look at it with `rig capture x@a` first. "
        "Once it takes input, tell it to check its queue.\n"
    ]
    out = capsys.readouterr().out
    assert f"left x@a: its start ended as {ended}\n" in out and "woke" not in out


def test_r9_the_row_for_a_stuck_seat_names_the_timer(world):
    seat = stopped_parked_seat(world)
    world.park(seat, "q1", history=[("failed", 10)])
    world.fail_once("launch")
    at_the_second_look(world, seat, sessionStatus="running", startupStatus="failed")

    assert world.main("pass") == 0

    [body] = world.bodies
    assert body.endswith(
        "The wake was for the wake timer of q1, which fired while the seat was stopped, and OpenRig "
        "still owes the seat its reminder. Operator can look at it with `rig capture x@a` first.\n"
    )
    assert world.sends() == []


@pytest.mark.parametrize("fields", [{"startupStatus": "pending"}, {"startupStatus": "ready"}, {"startupStatus": None}, {}])
def test_r10_a_seat_that_runs_with_another_start_gets_the_message(world, fields):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    if not fields:
        del seat["startupStatus"]
    world.fail_once("launch")
    at_the_second_look(world, seat, sessionStatus="running", **fields)

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x"), send_of("x")]
    assert world.creates() == []


def test_r11_a_seat_somebody_else_stopped_since_is_left(world, capsys):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail("launch")
    world.on_reread["a"] = lambda: world.stopped(seat, "stopped by hand", 0)

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x")]
    assert world.creates() == []
    assert "left x@a: stopped since by someone else\n" in capsys.readouterr().out


def test_r12_a_seat_down_without_the_mark_of_a_stop_is_tried_again(world):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail_once("launch")
    at_the_second_look(world, seat, intentionallyStopped=False)

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x"), launch_of("x"), send_of("x")]


def test_r13_the_stop_rigs_up_records_at_boot_is_not_somebody_elses(world):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.fail_once("launch")
    world.on_reread["a"] = lambda: world.restore_stops(seat, 0)

    assert world.main("pass") == 0

    assert woken(world) == [launch_of("x"), launch_of("x"), send_of("x")]


@pytest.mark.parametrize("left_as", ["stuck", "stopped"])
def test_a_seat_left_at_the_second_look_does_not_end_the_second_tries(world, left_as):
    seat = world.add_stopped("a", "x", "idle-stop: idle 31 min")
    world.add_stopped("a", "y", "idle-stop: idle 31 min")
    world.fail("launch", "a", "pod.x")
    world.fail_once("launch", "a", "pod.y")

    def change():
        if left_as == "stuck":
            seat.update(sessionStatus="running", startupStatus="failed")
        else:
            world.stopped(seat, "stopped by hand", 0)

    world.on_reread["a"] = change

    assert world.main("pass") == 0

    assert [call[2] for call in world.launches()] == ["pod.x", "pod.y", "pod.y"]
