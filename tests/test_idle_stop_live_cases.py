"""The helpers of idle-stop's live cases (slice 04).

The live file is loaded as the owner's run would load it, then driven with a
faked daemon API, faked ``rig`` and tool calls and a faked clock. The history is
a temporary SQLite database with the daemon's real columns of the tables the
tool reads.
"""

from contextlib import closing
import inspect
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from test_idle_stop import (
    EVENTS_TABLE,
    HISTORY_TABLE,
    JOBS_TABLE,
    QUEUE_TABLE,
    SWITCHES_TABLE,
    WAKES_TABLE,
)
from tools import idle_stop


pytest_plugins = ["pytester"]

LIVE = Path(__file__).parent / "local" / "test_idle_stop_live.py"
RIG = "idle-stop-test-a"
SEATS = ("s.claude", "s.codex")
CLAUDE = f"s-claude@{RIG}"
CODEX = f"s-codex@{RIG}"
NAMES = {"s.claude": CLAUDE, "s.codex": CODEX}
LIMITED = "Codex limited until 2026-12-23T15:44:21Z UTC"
L3 = "test_l3_work_wakes_a_seat_on_its_own_conversation"

# Every case in the live file, and whether it tests s.codex.
CASES = {
    "test_l1_status_changes_nothing": True,
    "test_l2_pass_stops_idle_seats": True,
    f"{L3}[s.claude]": False,
    f"{L3}[s.codex]": True,
    "test_l4_protection_holds": True,
    "test_l5_a_stop_made_by_someone_else_is_left_alone": False,
    "test_l6_the_units_path_works_from_the_host": False,
    "test_parked_l1_a_parked_only_seat_is_stopped_and_stays_stopped": True,
    "test_parked_l2_its_timer_wakes_it": False,
    "test_parked_l3_a_resolved_gate_wakes_it": True,
    "test_parked_l4_a_new_row_still_wakes_a_stopped_seat": False,
    "test_parked_l5_no_flap_across_the_rig": True,
    "test_past_restart_l1_seat_idle_stop_stopped_is_woken": False,
    "test_past_restart_l2_seat_stopped_by_hand_stays_down": True,
}


class World:
    """One disposable rig: its nodes, its history and the tool's next passes."""

    def __init__(self, folder, runtimes):
        self.db = folder / "openrig.sqlite"
        with closing(sqlite3.connect(self.db)) as connection, connection:
            for table in (
                EVENTS_TABLE,
                SWITCHES_TABLE,
                QUEUE_TABLE,
                WAKES_TABLE,
                JOBS_TABLE,
                HISTORY_TABLE,
            ):
                connection.execute(table)
        self.seats = {
            logical: {
                "nodeId": f"node-{logical}",
                "logicalId": logical,
                "canonicalSessionName": NAMES[logical],
                "runtime": runtime,
                "sessionStatus": "running",
                "intentionallyStopped": False,
                "activityState": {"activity": "idle-at-prompt"},
                "pendingWorkCount": 0,
                "inProgressWorkCount": 0,
                "resumeToken": f"token-{logical}",
                "sessionStartedAt": "2026-12-23T14:00:00Z",
            }
            for logical, runtime in runtimes.items()
        }
        self.passes = []
        self.broken = False
        self.clock = 0.0
        self.sleeps = 0
        self.after_sleep = {}
        self.switches = 0

    # The daemon API.
    def rigs(self):
        return [("rig-1", RIG)]

    def nodes(self, rig_id):
        if self.broken:
            raise idle_stop.ApiError("the daemon is gone")
        return [dict(node) for node in self.seats.values()]

    # The clock.
    def monotonic(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += seconds
        self.sleeps += 1
        action = self.after_sleep.pop(self.sleeps, None)
        if action:
            action()

    # The history.
    def sql(self, statement, values=()):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(statement, values)

    def event(self, logical, kind, payload, created="2026-12-23 14:13:23"):
        self.sql(
            "INSERT INTO events (node_id, type, payload, created_at) "
            "VALUES (?, ?, ?, ?)",
            (f"node-{logical}", kind, json.dumps(payload), created),
        )

    def start_switch(self, logical, to="claude-code"):
        self.switches += 1
        switch = f"switch-{self.switches}"
        self.sql(
            "INSERT INTO seat_runtime_switches (id, node_id, canonical_session, "
            "staging_session, predecessor_pane, predecessor_generation, "
            "successor_generation, from_runtime, to_runtime, reason, plan_json, "
            "deadline_at) VALUES (?, ?, ?, ?, 'p', 'g', ?, ?, ?, ?, '{}', 'soon')",
            (
                switch,
                f"node-{logical}",
                NAMES[logical],
                switch,
                switch,
                self.seats[logical]["runtime"],
                to,
                LIMITED,
            ),
        )
        return switch

    def abandon_switch(self, switch):
        self.sql(
            "UPDATE seat_runtime_switches SET phase = 'abandoned' WHERE id = ?",
            (switch,),
        )

    def finish_switch(self, switch):
        self.sql(
            "UPDATE seat_runtime_switches SET phase = 'finished', "
            "committed_at = 'now' WHERE id = ?",
            (switch,),
        )

    def switch(self, logical, to, reason=LIMITED, created="2026-12-23 14:13:23"):
        """A switch that starts and commits at once."""
        self.finish_switch(self.start_switch(logical, to))
        before = self.seats[logical]["runtime"]
        self.seats[logical]["runtime"] = to
        self.event(
            logical,
            "seat.runtime_changed",
            {"from": before, "to": to, "reason": reason},
            created,
        )

    def in_progress(self):
        with closing(sqlite3.connect(self.db)) as connection:
            return connection.execute(
                "SELECT count(*) FROM seat_runtime_switches "
                "WHERE phase NOT IN ('finished', 'abandoned')"
            ).fetchone()[0]

    # What a pass does.
    def down(self, logical):
        self.seats[logical].update(sessionStatus="exited", intentionallyStopped=True)

    def stops(self, logical):
        def step():
            self.down(logical)
            self.event(logical, "session.stopped", {"reason": "idle-stop: idle 0 min"})
            return f"stopped {NAMES[logical]} (idle 0 min)\n"

        return step

    def run(self, argv, **kwargs):
        if list(argv[:3]) == ["rig", "config", "get"]:
            assert argv[3] == "db.path"
            return subprocess.CompletedProcess(argv, 0, f"{self.db}\n", "")
        assert argv[0].endswith("idle_stop.py") and argv[1] == "pass", argv
        return subprocess.CompletedProcess(argv, 0, self.passes.pop(0)(), "")


@pytest.fixture
def make(monkeypatch, tmp_path):
    """Load the live file against a World, returning both."""

    def build(claude="claude-code", codex="codex", seats=SEATS):
        world = World(tmp_path, dict(zip(seats, (claude, codex))))
        monkeypatch.setenv("IDLE_STOP_LIVE_RIG", RIG)
        monkeypatch.setattr(idle_stop.Api, "from_config", lambda: world)
        monkeypatch.setattr(subprocess, "run", world.run)
        ns = runpy.run_path(str(LIVE))
        monkeypatch.setitem(
            ns["until"].__globals__,
            "time",
            SimpleNamespace(monotonic=world.monotonic, sleep=world.sleep),
        )
        return ns, world

    return build


def rig_of(world):
    """The live value for the two named seats."""
    return world, "rig-1", {name: world.seats[name]["nodeId"] for name in SEATS}


@pytest.mark.parametrize("logical", SEATS)
def test_stop_uses_the_session_for_rig_and_logical_id_for_checks(
    make, monkeypatch, logical
):
    ns, world = make()
    reason = "live case: stopped by hand"

    def stop_seat(argv, **kwargs):
        if list(argv[:3]) == ["rig", "seat", "stop"]:
            assert list(argv) == [
                "rig",
                "seat",
                "stop",
                NAMES[logical],
                "--reason",
                reason,
            ]
            world.down(logical)
            world.event(logical, "session.stopped", {"reason": reason})
            return subprocess.CompletedProcess(argv, 0, "", "")
        return world.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", stop_seat)

    ns["stop"](rig_of(world), logical, reason)

    assert world.seats[logical]["intentionallyStopped"]


@pytest.mark.parametrize("logical", SEATS)
def test_launch_uses_the_logical_id_and_waits_until_idle(make, monkeypatch, logical):
    ns, world = make()
    world.down(logical)

    def launch_seat(argv, **kwargs):
        if list(argv[:2]) == ["rig", "launch"]:
            assert list(argv) == ["rig", "launch", RIG, logical, "--json"]
            world.seats[logical].update(
                sessionStatus="running", intentionallyStopped=False
            )
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        return world.run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", launch_seat)

    ns["launch"](rig_of(world), logical)

    assert ns["running"](world.seats[logical])
    assert world.sleeps == 2


def recorder(ns, world, name="test_l1_status_changes_nothing"):
    assert "runtime_record" in ns, "the live cases record no runtimes"
    request = SimpleNamespace(node=SimpleNamespace(name=name))
    return inspect.unwrap(ns["runtime_record"])(request, rig_of(world))


def end(record):
    with pytest.raises(StopIteration):
        next(record)


def recorded(ns, world, capsys, during=lambda: None, name=None):
    record = recorder(ns, world, *([name] if name else []))
    next(record)
    during()
    end(record)
    return capsys.readouterr().out


def verdict(output):
    lines = [
        line for line in output.splitlines() if "s.codex on Codex throughout:" in line
    ]
    assert len(lines) == 1, output
    return lines[0].split("throughout: ", 1)[1]


@pytest.mark.parametrize("codex", ["claude-code", "codex"])
def test_01_live_finds_the_seats_by_name_on_any_runtime(make, codex):
    ns, _world = make(codex=codex)

    _, rig_id, seats = inspect.unwrap(ns["live"])()

    assert rig_id == "rig-1"
    assert seats == {"s.claude": "node-s.claude", "s.codex": "node-s.codex"}


def test_01_live_refuses_a_rig_without_s_codex(make):
    ns, _ = make(seats=("s.claude",))

    with pytest.raises(AssertionError):
        inspect.unwrap(ns["live"])()


def test_02_codex_from_start_to_end_is_yes(make, capsys):
    ns, world = make()

    output = recorded(ns, world, capsys)

    assert verdict(output) == "yes"
    for moment in ("start", "end"):
        assert f"at the {moment}: s.claude claude-code, s.codex codex\n" in output


def test_03_a_switch_during_the_case_is_printed(make, capsys):
    ns, world = make()

    output = recorded(ns, world, capsys, lambda: world.switch("s.codex", "claude-code"))

    assert f"2026-12-23 14:13:23 s.codex codex -> claude-code: {LIMITED}\n" in output
    assert verdict(output).startswith("no")


def test_04_a_move_to_claude_and_back_is_no(make, capsys):
    ns, world = make()

    def there_and_back():
        world.switch("s.codex", "claude-code")
        world.switch("s.codex", "codex", "Codex is no longer limited")

    output = recorded(ns, world, capsys, there_and_back)

    assert "s.codex claude-code -> codex: Codex is no longer limited\n" in output
    assert "at the end: s.claude claude-code, s.codex codex\n" in output
    assert verdict(output).startswith("no")


def test_05_claude_from_start_to_end_is_no(make, capsys):
    ns, world = make(codex="claude-code")

    assert verdict(recorded(ns, world, capsys)).startswith("no")


def test_06_earlier_and_foreign_changes_are_not_listed(make, capsys):
    ns, world = make()
    world.switch("s.codex", "claude-code", "before the case")
    world.switch("s.codex", "codex", "also before the case")

    output = recorded(
        ns,
        world,
        capsys,
        lambda: world.event(
            "s.other",
            "seat.runtime_changed",
            {"from": "codex", "to": "claude-code", "reason": "another seat"},
        ),
    )

    assert "before the case" not in output
    assert "another seat" not in output
    assert verdict(output) == "yes"


def test_06_a_change_of_s_claude_is_listed_and_leaves_s_codex_yes(make, capsys):
    ns, world = make()

    output = recorded(ns, world, capsys, lambda: world.switch("s.claude", "codex"))

    assert f"s.claude claude-code -> codex: {LIMITED}\n" in output
    assert verdict(output) == "yes"


def test_07_a_switch_in_progress_at_the_start_is_no(make, capsys):
    ns, world = make()
    switch = world.start_switch("s.codex")

    output = recorded(ns, world, capsys, lambda: world.abandon_switch(switch))

    assert verdict(output).startswith("no")
    assert "in progress at the start" in output


def test_07_a_switch_in_progress_at_the_end_is_no(make, capsys):
    ns, world = make()

    output = recorded(ns, world, capsys, lambda: world.start_switch("s.codex"))

    assert verdict(output).startswith("no")
    assert "in progress at the end" in output


def test_08_a_failed_case_still_prints_its_record(make, pytester):
    ns, _ = make()
    assert "runtime_record" in ns, "the live cases record no runtimes"
    pytester.makepyfile(
        f"""
        import runpy

        ns = runpy.run_path({str(LIVE)!r})
        live = ns["live"]
        runtime_record = ns["runtime_record"]

        def test_l4_protection_holds():
            raise AssertionError("the case failed")
        """
    )

    result = pytester.runpytest_inprocess("-s", "-p", "no:cacheprovider")

    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        ["*-- tests s.codex: yes", "-- s.codex on Codex throughout: yes*"]
    )


def test_08_an_unreadable_end_is_no_and_raises(make, capsys):
    ns, world = make()
    record = recorder(ns, world)
    next(record)
    world.broken = True

    with pytest.raises(idle_stop.ApiError, match="the daemon is gone"):
        next(record)

    assert verdict(capsys.readouterr().out) == (
        "no, the end could not be read: the daemon is gone"
    )


def test_09_every_case_says_whether_it_tests_s_codex(make, capsys):
    ns, world = make()
    assert "runtime_record" in ns, "the live cases record no runtimes"
    assert {name.split("[")[0] for name in CASES} == {
        name for name in ns if name.startswith("test_")
    }
    assert ns[L3].pytestmark[0].args[1] == list(SEATS)

    for name, tests_codex in CASES.items():
        output = recorded(ns, world, capsys, name=name)

        answer = "yes" if tests_codex else "no"
        assert f"-- tests s.codex: {answer}\n" in output, name


def test_10_wait_idle_waits_out_a_switch(make):
    ns, world = make()
    switch = world.start_switch("s.codex")
    world.after_sleep[5] = lambda: world.finish_switch(switch)

    ns["wait_idle"](rig_of(world), *SEATS)

    # Read five ended with the switch finishing; reads six to eight are idle.
    assert world.sleeps == 7


def stop_by_pass(ns, world):
    ns["stop_by_pass"](rig_of(world), ["s.codex"], protect=[CLAUDE])


def old_or_new_test_l4(ns, world):
    ns["test_l4_protection_holds"](rig_of(world))


CALLERS = [stop_by_pass, old_or_new_test_l4]


@pytest.mark.parametrize("caller", CALLERS)
def test_10_a_switch_is_waited_out_before_each_pass(make, caller):
    ns, world = make()
    seen = []

    def first():
        switch = world.start_switch("s.codex")
        world.after_sleep[world.sleeps + 40] = lambda: world.finish_switch(switch)
        return f"left {CODEX}: runtime switch in progress\n"

    def second():
        seen.append(world.in_progress())
        return world.stops("s.codex")()

    world.passes = [first, second]

    caller(ns, world)

    assert seen == [0]


def overlapped(world, line):
    """A pass that a whole switch of s.codex overlapped, printing ``line``."""

    def step():
        world.switch("s.codex", "codex", "moved during the pass")
        return line

    return step


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize(
    "line",
    [
        f"left {CODEX}: runtime switch in progress\n",
        f"left {CODEX}: cannot resume\n",
        "",
    ],
)
def test_11_a_pass_that_overlapped_a_switch_is_retried(make, caller, line):
    ns, world = make()
    world.passes = [overlapped(world, line), world.stops("s.codex")]

    caller(ns, world)

    assert world.passes == []


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("reason", ["runtime switch in progress", "cannot resume"])
def test_11_without_a_new_switch_the_line_alone_fails(make, caller, reason):
    ns, world = make()
    world.switch("s.codex", "codex", "a switch from before the case")
    world.passes = [
        lambda: f"left {CODEX}: {reason}\n",
        world.stops("s.codex"),
    ]

    with pytest.raises(AssertionError):
        caller(ns, world)


def test_11_without_a_switch_test_l4_fails_on_empty_output(make):
    ns, world = make()
    world.passes = [lambda: "", world.stops("s.codex")]

    with pytest.raises(AssertionError):
        old_or_new_test_l4(ns, world)


def test_11_stop_by_pass_passes_again_on_empty_output(make):
    ns, world = make()
    world.passes = [lambda: "", world.stops("s.codex")]

    stop_by_pass(ns, world)

    assert world.passes == []


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("switched", [False, True])
def test_11_a_failed_stop_always_fails(make, caller, switched):
    ns, world = make()

    def failed():
        if switched:
            world.switch("s.codex", "codex")
        return f"stop failed {CODEX}: daemon said no\n"

    world.passes = [failed, world.stops("s.codex")]

    with pytest.raises(AssertionError):
        caller(ns, world)


@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize(
    "extra", [f"woke {CODEX}\n", f"left {CLAUDE}: activity working\n"]
)
def test_11_a_retried_pass_keeps_its_other_checks(make, caller, extra):
    ns, world = make()
    world.passes = [overlapped(world, extra), world.stops("s.codex")]

    with pytest.raises(AssertionError):
        caller(ns, world)


def test_12_a_seat_down_only_for_a_switch_is_not_stopped(make):
    ns, world = make()

    def switching():
        switch = world.start_switch("s.codex")
        world.seats["s.codex"]["sessionStatus"] = "exited"

        def back():
            world.finish_switch(switch)
            world.seats["s.codex"]["sessionStatus"] = "running"

        world.after_sleep[world.sleeps + 2] = back
        return ""

    world.passes = [switching, world.stops("s.codex")]

    stop_by_pass(ns, world)

    assert world.passes == []


def test_13_view_shows_each_seats_runtime(make, capsys):
    ns, world = make(codex="claude-code")

    ns["view"](rig_of(world), "now")

    lines = capsys.readouterr().out.splitlines()
    for name in (CLAUDE, CODEX):
        (line,) = [line for line in lines if name in line]
        assert " runtime=claude-code " in line


def shown(states):
    """A `rig queue show` that gives the row's next state at each call, and then the last one."""
    calls = []

    def show(argv, **kwargs):
        assert list(argv) == ["rig", "queue", "show", "row-1", "--full", "--json"]
        state = states[min(len(calls), len(states) - 1)]
        calls.append(state)
        item = {"state": state, "closingTransition": {"transitionNote": "word-1"}}
        return subprocess.CompletedProcess(argv, 0, json.dumps(item), "")

    return show, calls


@pytest.mark.parametrize("open_state", ["pending", "in-progress", "blocked"])
def test_closed_with_waits_while_the_row_is_open(make, monkeypatch, open_state):
    ns, world = make()
    show, calls = shown([open_state, open_state, "done"])
    monkeypatch.setattr(subprocess, "run", show)

    ns["closed_with"]("row-1", "word-1")

    assert calls == [open_state, open_state, "done"]
    assert world.sleeps == 2


def test_closed_with_fails_on_a_row_that_stays_parked(make, monkeypatch):
    ns, world = make()
    show, _ = shown(["blocked"])
    monkeypatch.setattr(subprocess, "run", show)

    with pytest.raises(pytest.fail.Exception, match="row row-1 closed did not happen"):
        ns["closed_with"]("row-1", "word-1")

    assert world.clock >= 600
