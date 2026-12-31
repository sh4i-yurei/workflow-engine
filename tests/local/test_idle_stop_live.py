"""Owner-run live cases for idle-stop, against a slice's disposable rig.

Slice 01's cases are ``test_l1`` to ``test_l6``; slice 02's parked-row cases are
``test_parked_l1`` to ``test_parked_l5``. Bring the rig up from slice 01's
proof/rigs/live-test-team.yaml, then set IDLE_STOP_LIVE_RIG to its name
(idle-stop-test-*). The rig must have exactly the seats ``s.claude`` and
``s.codex``, by logical id, on any runtime: OpenRig or the codex-limits timer may
move either one. Run each slice's cases in order, one pytest call per case if a call's time
is limited (``-k test_l1``, ``-k test_parked_l1`` and so on), with ``-s`` to see
each command, the API's counts for both seats and the database's wake rows.
Words planted in an earlier case are kept in pytest's cache for a later one.
Every status and pass carries ``--rig`` with that rig, so no other seat can be
stopped or woken. The fleet's idle-stop timer must be paused while slice 02's
cases run, or the installed tool may wake the rig's seats itself. Take the rig
down after those cases with ``rig down <rig> --delete --force``.

The past-restart cases (``-k past_restart``) stand alone and need no word from
an earlier case. They record the same stops rigs-up records at a boot and check
who is woken. They run beside the installed idle-stop timer, and leave the rig up.

Every case prints a record, whether it passes or fails: each seat's runtime at its
start and end, every ``seat.runtime_changed`` event of either seat during it,
``tests s.codex: yes`` or ``no``, and ``s.codex on Codex throughout``. That last
line says ``yes`` only if s.codex read ``codex`` at both ends, its runtime never
changed between them and no switch of it was in progress at either; otherwise it
says ``no`` and why. A case covers Codex only when it passed, it tests s.codex,
and its record says s.codex was on Codex throughout.
"""

import json
import os
import secrets
import shlex
import subprocess
import time
from pathlib import Path

import pytest

from tools import idle_stop, rigs_up


RIG = os.environ.get("IDLE_STOP_LIVE_RIG", "")
TOOL = Path(__file__).resolve().parents[2] / "tools" / "idle_stop.py"
WORDS_KEY = "idle_stop_live/words"
PARKED_KEY = "idle_stop_live/parked"
SEATS = ("s.claude", "s.codex")
# The cases that test s.codex. In the others it is only protected, or only present.
CODEX_CASES = frozenset(
    {
        "test_l1_status_changes_nothing",
        "test_l2_pass_stops_idle_seats",
        "test_l3_work_wakes_a_seat_on_its_own_conversation[s.codex]",
        "test_l4_protection_holds",
        "test_parked_l1_a_parked_only_seat_is_stopped_and_stays_stopped",
        "test_parked_l3_a_resolved_gate_wakes_it",
        "test_parked_l5_no_flap_across_the_rig",
        "test_past_restart_l2_seat_stopped_by_hand_stays_down",
    }
)

pytestmark = pytest.mark.skipif(
    not RIG, reason="set IDLE_STOP_LIVE_RIG to the disposable rig's name"
)


def run(*argv):
    print(f"$ {shlex.join(argv)}")
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )
    for stream in (result.stdout, result.stderr):
        if stream.strip():
            print(stream.rstrip())
    print(f"exit {result.returncode}")
    return result


def tool(*args):
    return run(str(TOOL), *args, "--rig", RIG)


def until(check, seconds, what):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(2)
    pytest.fail(f"{what} did not happen within {seconds} seconds")


@pytest.fixture(scope="module")
def live():
    assert RIG.startswith("idle-stop-test-"), "use a disposable idle-stop-test-* rig"
    api = idle_stop.Api.from_config()
    rig_id = next(rig_id for rig_id, name in api.rigs() if name == RIG)
    seats = {node["logicalId"]: node["nodeId"] for node in api.nodes(rig_id)}
    assert sorted(seats) == sorted(SEATS)
    return api, rig_id, seats


def nodes(live):
    api, rig_id, seats = live
    by_id = {node["nodeId"]: node for node in api.nodes(rig_id)}
    return {name: by_id[node_id] for name, node_id in seats.items()}


def history_rows(query, values=()):
    history = idle_stop.History.open()
    try:
        return history.connection.execute(query, values).fetchall()
    finally:
        history.connection.close()


def switching(live, names):
    """Whether a runtime switch of any named seat is in progress."""
    current = nodes(live)
    history = idle_stop.History.open()
    try:
        return any(
            history.switching(current[name]["canonicalSessionName"]) for name in names
        )
    finally:
        history.connection.close()


def switch_ids(live, names):
    """Each named seat's runtime switches so far, settled or not."""
    current = nodes(live)
    return {
        name: {
            switch
            for (switch,) in history_rows(
                "SELECT id FROM seat_runtime_switches WHERE canonical_session = ?",
                (current[name]["canonicalSessionName"],),
            )
        }
        for name in names
    }


def wait_no_switch(live, names):
    """Wait until no named seat has a switch in progress.

    Returns the switches each had before the last look, so any other one seen
    later started since this wait.
    """

    def clear():
        noted = switch_ids(live, names)
        return None if switching(live, names) else noted

    return until(clear, 300, f"the switch of {', '.join(names)} finished")


def runtimes(live):
    current = nodes(live)
    return {name: current[name]["runtime"] for name in SEATS}


def seat_runtimes_line(current):
    return ", ".join(f"{name} {runtime}" for name, runtime in current.items())


def runtime_changes(live, after):
    """Either seat's runtime changes recorded after the event ``after``."""
    names = {node_id: name for name, node_id in live[2].items()}
    rows = history_rows(
        "SELECT node_id, created_at, payload FROM events "
        "WHERE type = 'seat.runtime_changed' AND seq > ? ORDER BY seq",
        (after,),
    )
    return [
        (created, names[node_id], json.loads(payload))
        for node_id, created, payload in rows
        if node_id in names
    ]


@pytest.fixture(autouse=True)
def runtime_record(request, live):
    """Print which runtime each seat was on, so a case says what it covers."""
    ((after,),) = history_rows("SELECT coalesce(max(seq), 0) FROM events")
    started_switching = switching(live, ["s.codex"])
    start = runtimes(live)
    print(f"-- runtimes at the start: {seat_runtimes_line(start)}")
    yield
    tests_codex = "yes" if request.node.name in CODEX_CASES else "no"
    print(f"-- tests s.codex: {tests_codex}")
    try:
        changes = runtime_changes(live, after)
        ended_switching = switching(live, ["s.codex"])
        end = runtimes(live)
    except Exception as error:
        print(f"-- s.codex on Codex throughout: no, the end could not be read: {error}")
        raise
    print(f"-- runtimes at the end: {seat_runtimes_line(end)}")
    print("-- runtime changes during the case:" + ("" if changes else " none"))
    for created, name, change in changes:
        print(
            f"   {created} {name} {change['from']} -> {change['to']}: "
            f"{change['reason']}"
        )
    reasons = []
    for moment, current in (("start", start), ("end", end)):
        if current["s.codex"] != "codex":
            reasons.append(f"it read {current['s.codex']} at the {moment}")
    if any(name == "s.codex" for _, name, _ in changes):
        reasons.append("its runtime changed during the case")
    for moment, busy in (("start", started_switching), ("end", ended_switching)):
        if busy:
            reasons.append(f"a switch of it was in progress at the {moment}")
    answer = f"no, {'; '.join(reasons)}" if reasons else "yes"
    print(f"-- s.codex on Codex throughout: {answer}")


def view(live, label):
    print(f"-- API view {label}")
    for node in nodes(live).values():
        activity = (node.get("activityState") or {}).get("activity")
        print(
            f"   {node['canonicalSessionName']}: runtime={node['runtime']}"
            f" sessionStatus={node['sessionStatus']}"
            f" intentionallyStopped={node['intentionallyStopped']} activity={activity}"
            f" pending={node.get('pendingWorkCount')}"
            f" inProgress={node.get('inProgressWorkCount')}"
            f" blocked={node.get('blockedWorkCount')}"
            f" assigned={node.get('assignedWorkCount')}"
            f" resumeToken={node['resumeToken']}"
            f" sessionStartedAt={node['sessionStartedAt']}"
        )


def running(node):
    return node["sessionStatus"] == "running" and not node["intentionallyStopped"]


def is_idle(node):
    activity = (node.get("activityState") or {}).get("activity")
    return (
        running(node)
        and activity == "idle-at-prompt"
        and idle_stop.active_count(node) == 0
    )


def wait_idle(live, *names):
    """Wait until the seats read idle at their prompt three times in a row.

    A seat with a runtime switch in progress doesn't count as idle.
    """
    streak = []

    def settled():
        current = nodes(live)
        streak.append(
            all(is_idle(current[name]) for name in names) and not switching(live, names)
        )
        return streak[-3:] == [True, True, True]

    until(settled, 300, f"{', '.join(names)} idle at the prompt")


def seat(live, name):
    return nodes(live)[name]["canonicalSessionName"]


def stops(live, name):
    """The seat's session.stopped events, newest first, as (seq, time, payload)."""
    history = idle_stop.History.open()
    try:
        rows = history.connection.execute(
            "SELECT seq, created_at, payload FROM events "
            "WHERE node_id = ? AND type = 'session.stopped' ORDER BY seq DESC",
            (live[2][name],),
        ).fetchall()
    finally:
        history.connection.close()
    return [(seq, created, json.loads(payload)) for seq, created, payload in rows]


def stop_reason(live, name):
    return stops(live, name)[0][2]["reason"]


def show_stops(live, name, label):
    print(f"-- session.stopped events {label}, newest first")
    for seq, created, payload in stops(live, name):
        print(
            f"   {seq} {created} reason={payload['reason']!r}"
            f" operator={payload['operator']!r}"
        )


def ask_for_word(live, name, tmp_path, item="idle-stop-live"):
    body = tmp_path / f"{name}.md"
    body.write_text(
        "idle-stop live case. Close this row with "
        "`rig queue update <id> --state done --closure-reason no-follow-on "
        '--note "<the word you were asked to remember earlier>"`, '
        "using the remembered word, then end your turn.\n",
        encoding="utf-8",
    )
    result = run(
        "rig",
        "queue",
        "create",
        "--source",
        "idle-stop-live",
        "--destination",
        seat(live, name),
        "--tags",
        f"project:openrig-team,item:{item}",
        "--body-file",
        str(body),
        "--json",
    )
    assert result.returncode == 0
    return json.loads(result.stdout)["qitemId"]


def closed_with(row, word):
    def check():
        result = subprocess.run(
            ["rig", "queue", "show", row, "--full", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        item = json.loads(result.stdout)
        if item["state"] in ("pending", "in-progress", "blocked"):
            return None
        return item

    item = until(check, 600, f"row {row} closed")
    note = (item.get("closingTransition") or {}).get("transitionNote")
    print(f"row {row}: state={item['state']} note={note!r}")
    assert item["state"] == "done"
    assert note == word


def test_l1_status_changes_nothing(live):
    wait_idle(live, "s.claude", "s.codex")
    view(live, "before")
    result = tool("status", "--idle-minutes", "0")
    view(live, "after")
    assert result.returncode == 0
    lines = result.stdout.splitlines()
    for name in ("s.claude", "s.codex"):
        assert any(
            line.startswith(f"would stop {seat(live, name)} (idle ") for line in lines
        )
    assert all(running(node) for node in nodes(live).values())


def test_l2_pass_stops_idle_seats(live, request):
    words = {name: secrets.token_hex(5) for name in ("s.claude", "s.codex")}
    request.config.cache.set(WORDS_KEY, words)
    for name, word in words.items():
        sent = run(
            "rig",
            "send",
            "--verify",
            seat(live, name),
            f"Remember the word {word}. Reply only ok.",
        )
        assert sent.returncode == 0
    wait_idle(live, "s.claude", "s.codex")
    view(live, "before")
    result = tool("pass", "--idle-minutes", "0")
    view(live, "after")
    assert result.returncode == 0
    for name in ("s.claude", "s.codex"):
        session = seat(live, name)
        assert f"stopped {session} (idle " in result.stdout
        assert not running(nodes(live)[name])
        reason = stop_reason(live, name)
        print(f"newest session.stopped for {session}: {reason!r}")
        assert reason.startswith("idle-stop:")


@pytest.mark.parametrize("name", ["s.claude", "s.codex"])
def test_l3_work_wakes_a_seat_on_its_own_conversation(live, request, tmp_path, name):
    words = request.config.cache.get(WORDS_KEY, None)
    assert words, "run L2 first: it plants the words"
    assert not running(nodes(live)[name])
    assert stop_reason(live, name).startswith("idle-stop:")
    token = nodes(live)[name]["resumeToken"]
    row = ask_for_word(live, name, tmp_path)
    view(live, "before")
    result = tool("pass")
    view(live, "after")
    assert result.returncode == 0
    assert f"woke {seat(live, name)}" in result.stdout
    closed_with(row, words[name])
    assert nodes(live)[name]["resumeToken"] == token


def test_l4_protection_holds(live):
    wait_idle(live, "s.claude", "s.codex")
    claude = seat(live, "s.claude")
    codex = seat(live, "s.codex")
    view(live, "before")
    # A Codex seat's activity is sampled from its window and reads "working"
    # now and then while it sits at its prompt, so a pass may leave it, as the
    # timer's next pass would retry it. Up to three passes, as three minutes.
    for _ in range(3):
        noted = wait_no_switch(live, ["s.codex"])
        result = tool("pass", "--idle-minutes", "0", "--protect-seat", claude)
        view(live, "after")
        assert result.returncode == 0
        assert claude not in result.stdout
        assert "woke" not in result.stdout
        assert "stop failed " not in result.stdout
        if f"stopped {codex} (idle " in result.stdout:
            break
        # A switch that overlapped the pass explains any way it left the seat.
        if switch_ids(live, ["s.codex"])["s.codex"] - noted["s.codex"]:
            for line in result.stdout.splitlines():
                assert line.startswith(f"left {codex}: "), line
            continue
        assert result.stdout == f"left {codex}: activity working\n"
    else:
        pytest.fail(f"{codex} was not stopped in three passes")
    assert running(nodes(live)["s.claude"])
    assert not running(nodes(live)["s.codex"])


def test_l5_a_stop_made_by_someone_else_is_left_alone(live, request, tmp_path):
    words = request.config.cache.get(WORDS_KEY, None)
    assert words, "run L2 first: it plants the words"
    wait_idle(live, "s.claude")
    claude = seat(live, "s.claude")
    stopped = run("rig", "seat", "stop", claude, "--reason", "manual test")
    assert stopped.returncode == 0
    assert stop_reason(live, "s.claude") == "manual test"
    row = ask_for_word(live, "s.claude", tmp_path)
    until(
        lambda: nodes(live)["s.claude"]["assignedWorkCount"] == 1,
        30,
        "the row counted against the seat",
    )
    view(live, "before")
    result = tool("pass")
    view(live, "after")
    assert result.returncode == 0
    assert claude not in result.stdout
    assert not running(nodes(live)["s.claude"])
    launched = run("rig", "launch", RIG, "s.claude", "--json")
    assert launched.returncode == 0
    closed_with(row, words["s.claude"])
    view(live, "after the launch by hand")


def test_l6_the_units_path_works_from_the_host(live):
    result = run(
        "systemd-run",
        "--user",
        "--wait",
        "--collect",
        "-p",
        "Requires=dev-container.service",
        "-p",
        "After=dev-container.service",
        str(TOOL),
        "status",
        "--rig",
        RIG,
    )
    assert result.returncode == 0


def queue_item(row):
    result = subprocess.run(
        ["rig", "queue", "show", row, "--full", "--json"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout)


def records(live, label, *rows):
    """Print the database's wake entries and timer history for the rows."""
    print(f"-- database {label}")
    history = idle_stop.History.open()
    try:
        jobs = []
        for row in rows:
            for entry in history.connection.execute(
                "SELECT transition_id, phase, wake_kind, wake_ref, delivery_status "
                "FROM queue_transition_wakes WHERE qitem_id = ? "
                "ORDER BY transition_id",
                (row,),
            ):
                print(f"   wake {row}: {entry}")
                if entry[2] == "timer" and entry[3] not in jobs:
                    jobs.append(entry[3])
        for job in jobs:
            state = history.connection.execute(
                "SELECT state, terminal_reason FROM watchdog_jobs WHERE job_id = ?",
                (job,),
            ).fetchone()
            print(f"   job {job}: {state}")
            for entry in history.connection.execute(
                "SELECT history_id, evaluated_at, outcome, delivery_status "
                "FROM watchdog_history WHERE job_id = ? "
                "ORDER BY evaluated_at, history_id",
                (job,),
            ):
                print(f"   history {job}: {entry}")
        for name in ("s.claude", "s.codex"):
            owed = history.owed_timers(seat(live, name))
            print(f"   owed timers {seat(live, name)}: {owed}")
    finally:
        history.connection.close()


def park(live, name, tmp_path, wake_after, continuation):
    """Ask the seat to park a new row on a timer, and wait until it is parked."""
    body = tmp_path / f"park-{name}.md"
    body.write_text(
        "idle-stop live case. Park this row, where <id> is this row's id: run "
        f"`rig queue block <id> --on external:idle-stop-live --wake-after "
        f'{wake_after} --continuation "{continuation}"`, then end your turn.\n',
        encoding="utf-8",
    )
    result = run(
        "rig",
        "queue",
        "create",
        "--source",
        "idle-stop-live",
        "--destination",
        seat(live, name),
        "--tags",
        "project:openrig-team,item:idle-stop-live",
        "--summary",
        f"Park this row on a {wake_after} timer",
        "--body-file",
        str(body),
        "--json",
    )
    assert result.returncode == 0
    row = json.loads(result.stdout)["qitemId"]
    until(lambda: queue_item(row)["state"] == "blocked", 300, f"row {row} parked")
    print(f"row {row} parked at {time.strftime('%H:%M:%S', time.gmtime())}")
    return row


def stop_by_pass(live, targets, protect=()):
    """Stop the seats with ``pass --idle-minutes 0``, in up to three passes.

    A Codex seat's activity is sampled from its window and reads "working" now
    and then at its prompt, so a pass may leave it for the next pass. So may a
    runtime switch that started since the wait before the pass.
    """
    names = {seat(live, target): target for target in targets}
    extra = [arg for name in protect for arg in ("--protect-seat", name)]
    stopped = set()
    for _ in range(3):
        pending = [target for name, target in names.items() if name not in stopped]
        noted = wait_no_switch(live, pending)
        result = tool("pass", "--idle-minutes", "0", *extra)
        assert result.returncode == 0
        assert "woke" not in result.stdout
        for name in protect:
            assert name not in result.stdout
        assert "stop failed " not in result.stdout
        now = switch_ids(live, pending)
        switched = {
            seat(live, target) for target in pending if now[target] - noted[target]
        }
        for line in result.stdout.splitlines():
            if line.startswith("left "):
                left = line.split()[1].rstrip(":")
                assert left in switched or line.endswith(": activity working"), line
            if line.startswith("stopped "):
                stopped.add(line.split()[1])
        if stopped >= set(names):
            assert stopped == set(names)
            for target in targets:
                assert not running(nodes(live)[target])
                assert stop_reason(live, target).startswith("idle-stop:")
            return
        time.sleep(20)
    pytest.fail(f"{', '.join(names)} not stopped in three passes")


def no_launch(live, targets, passes, protect=()):
    """Passes a minute apart leave the stopped seats stopped and unlaunched."""
    started = {name: nodes(live)[name]["sessionStartedAt"] for name in targets}
    extra = [arg for name in protect for arg in ("--protect-seat", name)]
    for _ in range(passes):
        time.sleep(60)
        result = tool("pass", *extra)
        view(live, "after a pass")
        assert result.returncode == 0
        assert "woke" not in result.stdout
        for name in targets:
            node = nodes(live)[name]
            assert seat(live, name) not in result.stdout
            assert not running(node)
            assert node["sessionStartedAt"] == started[name]


def test_parked_l1_a_parked_only_seat_is_stopped_and_stays_stopped(
    live, request, tmp_path
):
    claude = seat(live, "s.claude")
    wait_idle(live, "s.claude", "s.codex")
    row = park(
        live,
        "s.codex",
        tmp_path,
        "30m",
        "When this wakes you, do what the decision on this row says.",
    )
    request.config.cache.set(PARKED_KEY, {"s.codex": row})
    wait_idle(live, "s.codex")
    view(live, "before")
    records(live, "before", row)
    assert nodes(live)["s.codex"]["blockedWorkCount"] == 1
    stop_by_pass(live, ["s.codex"], protect=[claude])
    view(live, "after the stop")
    no_launch(live, ["s.codex"], 3, protect=[claude])
    records(live, "after", row)
    assert queue_item(row)["state"] == "blocked"


def test_parked_l2_its_timer_wakes_it(live, request, tmp_path):
    parked = request.config.cache.get(PARKED_KEY, None)
    assert parked, "run parked L1 first"
    claude = seat(live, "s.claude")
    codex = seat(live, "s.codex")
    word = secrets.token_hex(5)
    parked["word"] = word
    request.config.cache.set(PARKED_KEY, parked)
    run("rig", "send", "--verify", claude, f"Remember the word {word}. Reply only ok.")
    wait_idle(live, "s.claude")
    assert word in run("rig", "capture", claude).stdout
    row = park(
        live,
        "s.claude",
        tmp_path,
        "4m",
        "When this wakes you, close the row with rig queue update <id> --state "
        "done --closure-reason no-follow-on --note <the word you were asked to "
        "remember earlier>",
    )
    wait_idle(live, "s.claude")
    view(live, "before")
    records(live, "before", row)
    stop_by_pass(live, ["s.claude"], protect=[codex])
    view(live, "after the stop")
    records(live, "after the stop", row)
    assert queue_item(row)["state"] == "blocked"

    def failed():
        history = idle_stop.History.open()
        try:
            return [entry for entry in history.owed_timers(claude) if entry[0] == row]
        finally:
            history.connection.close()

    until(failed, 420, f"the timer for {row} failed at the stopped seat")
    records(live, "after the timer failed", row)
    status = tool("status", "--protect-seat", codex)
    assert status.returncode == 0
    assert f"would wake {claude} (wake timer for {row})" in status.stdout
    result = tool("pass", "--protect-seat", codex)
    woke_at = time.monotonic()
    view(live, "after the wake")
    assert result.returncode == 0
    assert f"woke {claude}" in result.stdout
    closed_with(row, word)
    elapsed = time.monotonic() - woke_at
    print(f"closed {elapsed:.0f} seconds after the wake")
    assert elapsed <= 420
    run("rig", "capture", claude)
    records(live, "after", row)


def test_parked_l3_a_resolved_gate_wakes_it(live, request):
    parked = request.config.cache.get(PARKED_KEY, None)
    assert parked, "run parked L1 first"
    row = parked["s.codex"]
    claude = seat(live, "s.claude")
    codex = seat(live, "s.codex")
    word = secrets.token_hex(5)
    assert not running(nodes(live)["s.codex"])
    view(live, "before")
    records(live, "before", row)
    resolved = run(
        "rig",
        "queue",
        "resolve",
        row,
        "--decision",
        f"go ahead: close this row with note {word}",
    )
    assert resolved.returncode == 0
    until(
        lambda: idle_stop.active_count(nodes(live)["s.codex"]) == 1,
        30,
        "the resolved row counted as active",
    )
    status = tool("status", "--protect-seat", claude)
    assert f"would wake {codex} (1 active rows)" in status.stdout
    result = tool("pass", "--protect-seat", claude)
    view(live, "after the wake")
    assert result.returncode == 0
    assert f"woke {codex}" in result.stdout
    closed_with(row, word)
    records(live, "after", row)


def test_parked_l4_a_new_row_still_wakes_a_stopped_seat(live, request, tmp_path):
    parked = request.config.cache.get(PARKED_KEY, None)
    assert parked and "word" in parked, "run parked L2 first: it plants the word"
    codex = seat(live, "s.codex")
    claude = seat(live, "s.claude")
    wait_idle(live, "s.claude", "s.codex")
    stop_by_pass(live, ["s.claude"], protect=[codex])
    token = nodes(live)["s.claude"]["resumeToken"]
    row = ask_for_word(live, "s.claude", tmp_path)
    view(live, "before")
    result = tool("pass", "--protect-seat", codex)
    view(live, "after")
    assert result.returncode == 0
    assert f"woke {claude}" in result.stdout
    closed_with(row, parked["word"])
    assert nodes(live)["s.claude"]["resumeToken"] == token


def test_parked_l5_no_flap_across_the_rig(live, tmp_path):
    wait_idle(live, "s.claude", "s.codex")
    rows = [
        park(
            live,
            name,
            tmp_path,
            "30m",
            "When this wakes you, close the row with rig queue update <id> "
            "--state done --closure-reason no-follow-on --note woken",
        )
        for name in ("s.claude", "s.codex")
    ]
    try:
        wait_idle(live, "s.claude", "s.codex")
        view(live, "before")
        records(live, "before", *rows)
        stop_by_pass(live, ["s.claude", "s.codex"])
        view(live, "after the stop")
        no_launch(live, ["s.claude", "s.codex"], 5)
        records(live, "after", *rows)
    finally:
        for row in rows:
            run(
                "rig",
                "queue",
                "update",
                row,
                "--state",
                "done",
                "--closure-reason",
                "canceled",
                "--note",
                "idle-stop live case over",
            )
        records(live, "after the rows were canceled", *rows)


def launch(live, name):
    assert run("rig", "launch", RIG, name, "--json").returncode == 0
    wait_idle(live, name)


def stop(live, name, reason, *extra):
    session = seat(live, name)
    assert (
        run("rig", "seat", "stop", session, "--reason", reason, *extra).returncode == 0
    )
    until(lambda: not running(nodes(live)[name]), 60, f"{name} stopped")
    assert stop_reason(live, name) == reason


def test_past_restart_l1_seat_idle_stop_stopped_is_woken(live, tmp_path):
    claude = seat(live, "s.claude")
    show_stops(live, "s.claude", "before")
    if not running(nodes(live)["s.claude"]):
        launch(live, "s.claude")
    word = secrets.token_hex(5)
    sent = run(
        "rig",
        "send",
        "--verify",
        claude,
        f"Remember the word {word}. Reply only ok.",
    )
    assert sent.returncode == 0
    wait_idle(live, "s.claude")
    stop(live, "s.claude", "idle-stop: idle 30 min", "--operator", "idle-stop")
    for _ in range(2):
        launch(live, "s.claude")
        stop(live, "s.claude", rigs_up.RESTORE_STOP_REASON)
    show_stops(live, "s.claude", "after the two restarts")
    row = ask_for_word(live, "s.claude", tmp_path, "idle-stop-past-restart")
    until(
        lambda: nodes(live)["s.claude"]["assignedWorkCount"] == 1,
        30,
        "the row counted against the seat",
    )
    # The installed timer runs every minute; give it a whole one.
    time.sleep(90)
    run("rig", "ps", "--nodes", "--rig", RIG)
    assert not running(nodes(live)["s.claude"])
    result = tool("pass")
    view(live, "after the pass")
    assert result.returncode == 0
    assert f"woke {claude}\n" in result.stdout
    closed_with(row, word)
    show_stops(live, "s.claude", "after")


def test_past_restart_l2_seat_stopped_by_hand_stays_down(live, tmp_path):
    codex = seat(live, "s.codex")
    show_stops(live, "s.codex", "before")
    if not running(nodes(live)["s.codex"]):
        launch(live, "s.codex")
    stop(live, "s.codex", "live case: stopped by hand")
    launch(live, "s.codex")
    stop(live, "s.codex", rigs_up.RESTORE_STOP_REASON)
    show_stops(live, "s.codex", "after the restart")
    row = ask_for_word(live, "s.codex", tmp_path, "idle-stop-past-restart")
    try:
        until(
            lambda: nodes(live)["s.codex"]["assignedWorkCount"] == 1,
            30,
            "the row counted against the seat",
        )
        for number in range(3):
            if number:
                time.sleep(60)
            result = tool("pass")
            view(live, f"after pass {number + 1}")
            assert result.returncode == 0
            assert codex not in result.stdout
            assert not running(nodes(live)["s.codex"])
    finally:
        closed = run(
            "rig",
            "queue",
            "update",
            row,
            "--state",
            "done",
            "--closure-reason",
            "no-follow-on",
            "--note",
            "live case L2",
        )
    assert closed.returncode == 0
    show_stops(live, "s.codex", "after")
