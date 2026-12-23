"""Owner-run live cases for idle-stop, against a slice's disposable rig.

Slice 01's cases are ``test_l1`` to ``test_l6``; slice 02's parked-row cases are
``test_parked_l1`` to ``test_parked_l5``. Bring the rig up from slice 01's
proof/rigs/live-test-team.yaml, then set IDLE_STOP_LIVE_RIG to its name
(idle-stop-test-*). The rig must have exactly one claude-code seat and one codex
seat. Run each slice's cases in order, one pytest call per case if a call's time
is limited (``-k test_l1``, ``-k test_parked_l1`` and so on), with ``-s`` to see
each command, the API's counts for both seats and the database's wake rows.
Words planted in an earlier case are kept in pytest's cache for a later one.
Every status and pass carries ``--rig`` with that rig, so no other seat can be
stopped or woken. The fleet's idle-stop timer must be paused while slice 02's
cases run, or the installed tool may wake the rig's seats itself. Take the rig
down after those cases with ``rig down <rig> --delete --force``.

The past-restart cases (``-k past_restart``) stand alone and need no word from
an earlier case. They record the same stops rigs-up records at a boot and check
who is woken. They name the seats by logical id, since the wake rule doesn't
depend on the runtime and OpenRig may have moved s.codex off Codex. They run
beside the installed idle-stop timer, and leave the rig up.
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
    seats = {node["runtime"]: node["nodeId"] for node in api.nodes(rig_id)}
    assert sorted(seats) == ["claude-code", "codex"]
    return api, rig_id, seats


def nodes(live):
    api, rig_id, seats = live
    by_id = {node["nodeId"]: node for node in api.nodes(rig_id)}
    return {runtime: by_id[node_id] for runtime, node_id in seats.items()}


def view(live, label):
    print(f"-- API view {label}")
    for node in nodes(live).values():
        activity = (node.get("activityState") or {}).get("activity")
        print(
            f"   {node['canonicalSessionName']}: sessionStatus={node['sessionStatus']}"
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


def wait_idle(live, *runtimes):
    """Wait until the seats read idle at their prompt three times in a row."""
    streak = []

    def settled():
        current = nodes(live)
        streak.append(all(is_idle(current[runtime]) for runtime in runtimes))
        return streak[-3:] == [True, True, True]

    until(settled, 300, f"{', '.join(runtimes)} idle at the prompt")


def seat(live, runtime):
    return nodes(live)[runtime]["canonicalSessionName"]


def stops(live, runtime):
    """The seat's session.stopped events, newest first, as (seq, time, payload)."""
    history = idle_stop.History.open()
    try:
        rows = history.connection.execute(
            "SELECT seq, created_at, payload FROM events "
            "WHERE node_id = ? AND type = 'session.stopped' ORDER BY seq DESC",
            (live[2][runtime],),
        ).fetchall()
    finally:
        history.connection.close()
    return [(seq, created, json.loads(payload)) for seq, created, payload in rows]


def stop_reason(live, runtime):
    return stops(live, runtime)[0][2]["reason"]


def show_stops(live, runtime, label):
    print(f"-- session.stopped events {label}, newest first")
    for seq, created, payload in stops(live, runtime):
        print(
            f"   {seq} {created} reason={payload['reason']!r}"
            f" operator={payload['operator']!r}"
        )


def ask_for_word(live, runtime, tmp_path, item="idle-stop-live"):
    body = tmp_path / f"{runtime}.md"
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
        seat(live, runtime),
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
        if item["state"] in ("pending", "in-progress"):
            return None
        return item

    item = until(check, 600, f"row {row} closed")
    note = (item.get("closingTransition") or {}).get("transitionNote")
    print(f"row {row}: state={item['state']} note={note!r}")
    assert item["state"] == "done"
    assert note == word


def test_l1_status_changes_nothing(live):
    wait_idle(live, "claude-code", "codex")
    view(live, "before")
    result = tool("status", "--idle-minutes", "0")
    view(live, "after")
    assert result.returncode == 0
    lines = result.stdout.splitlines()
    for runtime in ("claude-code", "codex"):
        assert any(
            line.startswith(f"would stop {seat(live, runtime)} (idle ")
            for line in lines
        )
    assert all(running(node) for node in nodes(live).values())


def test_l2_pass_stops_idle_seats(live, request):
    words = {runtime: secrets.token_hex(5) for runtime in ("claude-code", "codex")}
    request.config.cache.set(WORDS_KEY, words)
    for runtime, word in words.items():
        sent = run(
            "rig",
            "send",
            "--verify",
            seat(live, runtime),
            f"Remember the word {word}. Reply only ok.",
        )
        assert sent.returncode == 0
    wait_idle(live, "claude-code", "codex")
    view(live, "before")
    result = tool("pass", "--idle-minutes", "0")
    view(live, "after")
    assert result.returncode == 0
    for runtime in ("claude-code", "codex"):
        name = seat(live, runtime)
        assert f"stopped {name} (idle " in result.stdout
        assert not running(nodes(live)[runtime])
        reason = stop_reason(live, runtime)
        print(f"newest session.stopped for {name}: {reason!r}")
        assert reason.startswith("idle-stop:")


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
def test_l3_work_wakes_a_seat_on_its_own_conversation(live, request, tmp_path, runtime):
    words = request.config.cache.get(WORDS_KEY, None)
    assert words, "run L2 first: it plants the words"
    assert not running(nodes(live)[runtime])
    assert stop_reason(live, runtime).startswith("idle-stop:")
    token = nodes(live)[runtime]["resumeToken"]
    row = ask_for_word(live, runtime, tmp_path)
    view(live, "before")
    result = tool("pass")
    view(live, "after")
    assert result.returncode == 0
    assert f"woke {seat(live, runtime)}" in result.stdout
    closed_with(row, words[runtime])
    assert nodes(live)[runtime]["resumeToken"] == token


def test_l4_protection_holds(live):
    wait_idle(live, "claude-code", "codex")
    claude = seat(live, "claude-code")
    codex = seat(live, "codex")
    view(live, "before")
    # A Codex seat's activity is sampled from its window and reads "working"
    # now and then while it sits at its prompt, so a pass may leave it, as the
    # timer's next pass would retry it. Up to three passes, as three minutes.
    for _ in range(3):
        result = tool("pass", "--idle-minutes", "0", "--protect-seat", claude)
        view(live, "after")
        assert result.returncode == 0
        assert claude not in result.stdout
        if f"stopped {codex} (idle " in result.stdout:
            break
        assert result.stdout == f"left {codex}: activity working\n"
    else:
        pytest.fail(f"{codex} was not stopped in three passes")
    assert running(nodes(live)["claude-code"])
    assert not running(nodes(live)["codex"])


def test_l5_a_stop_made_by_someone_else_is_left_alone(live, request, tmp_path):
    words = request.config.cache.get(WORDS_KEY, None)
    assert words, "run L2 first: it plants the words"
    wait_idle(live, "claude-code")
    claude = seat(live, "claude-code")
    stopped = run("rig", "seat", "stop", claude, "--reason", "manual test")
    assert stopped.returncode == 0
    assert stop_reason(live, "claude-code") == "manual test"
    row = ask_for_word(live, "claude-code", tmp_path)
    until(
        lambda: nodes(live)["claude-code"]["assignedWorkCount"] == 1,
        30,
        "the row counted against the seat",
    )
    view(live, "before")
    result = tool("pass")
    view(live, "after")
    assert result.returncode == 0
    assert claude not in result.stdout
    assert not running(nodes(live)["claude-code"])
    logical = nodes(live)["claude-code"]["logicalId"]
    launched = run("rig", "launch", RIG, logical, "--json")
    assert launched.returncode == 0
    closed_with(row, words["claude-code"])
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
        for runtime in ("claude-code", "codex"):
            owed = history.owed_timers(seat(live, runtime))
            print(f"   owed timers {seat(live, runtime)}: {owed}")
    finally:
        history.connection.close()


def park(live, runtime, tmp_path, wake_after, continuation):
    """Ask the seat to park a new row on a timer, and wait until it is parked."""
    body = tmp_path / f"park-{runtime}.md"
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
        seat(live, runtime),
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


def stop_by_pass(live, runtimes, protect=()):
    """Stop the seats with ``pass --idle-minutes 0``, in up to three passes.

    A Codex seat's activity is sampled from its window and reads "working" now
    and then at its prompt, so a pass may leave it for the next pass.
    """
    names = [seat(live, runtime) for runtime in runtimes]
    extra = [arg for name in protect for arg in ("--protect-seat", name)]
    stopped = set()
    for _ in range(3):
        result = tool("pass", "--idle-minutes", "0", *extra)
        assert result.returncode == 0
        assert "woke" not in result.stdout
        for name in protect:
            assert name not in result.stdout
        for line in result.stdout.splitlines():
            if line.startswith("left "):
                assert line.endswith(": activity working"), line
            if line.startswith("stopped "):
                stopped.add(line.split()[1])
        if all(not running(nodes(live)[runtime]) for runtime in runtimes):
            assert stopped == set(names)
            for runtime in runtimes:
                assert stop_reason(live, runtime).startswith("idle-stop:")
            return
        time.sleep(20)
    pytest.fail(f"{', '.join(names)} not stopped in three passes")


def no_launch(live, runtimes, passes, protect=()):
    """Passes a minute apart leave the stopped seats stopped and unlaunched."""
    started = {
        runtime: nodes(live)[runtime]["sessionStartedAt"] for runtime in runtimes
    }
    extra = [arg for name in protect for arg in ("--protect-seat", name)]
    for _ in range(passes):
        time.sleep(60)
        result = tool("pass", *extra)
        view(live, "after a pass")
        assert result.returncode == 0
        assert "woke" not in result.stdout
        for runtime in runtimes:
            node = nodes(live)[runtime]
            assert seat(live, runtime) not in result.stdout
            assert not running(node)
            assert node["sessionStartedAt"] == started[runtime]


def test_parked_l1_a_parked_only_seat_is_stopped_and_stays_stopped(
    live, request, tmp_path
):
    claude = seat(live, "claude-code")
    wait_idle(live, "claude-code", "codex")
    row = park(
        live,
        "codex",
        tmp_path,
        "30m",
        "When this wakes you, do what the decision on this row says.",
    )
    request.config.cache.set(PARKED_KEY, {"codex": row})
    wait_idle(live, "codex")
    view(live, "before")
    records(live, "before", row)
    assert nodes(live)["codex"]["blockedWorkCount"] == 1
    stop_by_pass(live, ["codex"], protect=[claude])
    view(live, "after the stop")
    no_launch(live, ["codex"], 3, protect=[claude])
    records(live, "after", row)
    assert queue_item(row)["state"] == "blocked"


def test_parked_l2_its_timer_wakes_it(live, request, tmp_path):
    parked = request.config.cache.get(PARKED_KEY, None)
    assert parked, "run parked L1 first"
    claude = seat(live, "claude-code")
    codex = seat(live, "codex")
    word = secrets.token_hex(5)
    parked["word"] = word
    request.config.cache.set(PARKED_KEY, parked)
    run("rig", "send", "--verify", claude, f"Remember the word {word}. Reply only ok.")
    wait_idle(live, "claude-code")
    assert word in run("rig", "capture", claude).stdout
    row = park(
        live,
        "claude-code",
        tmp_path,
        "4m",
        "When this wakes you, close the row with rig queue update <id> --state "
        "done --closure-reason no-follow-on --note <the word you were asked to "
        "remember earlier>",
    )
    wait_idle(live, "claude-code")
    view(live, "before")
    records(live, "before", row)
    stop_by_pass(live, ["claude-code"], protect=[codex])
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
    row = parked["codex"]
    claude = seat(live, "claude-code")
    codex = seat(live, "codex")
    word = secrets.token_hex(5)
    assert not running(nodes(live)["codex"])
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
        lambda: idle_stop.active_count(nodes(live)["codex"]) == 1,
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
    codex = seat(live, "codex")
    claude = seat(live, "claude-code")
    wait_idle(live, "claude-code", "codex")
    stop_by_pass(live, ["claude-code"], protect=[codex])
    token = nodes(live)["claude-code"]["resumeToken"]
    row = ask_for_word(live, "claude-code", tmp_path)
    view(live, "before")
    result = tool("pass", "--protect-seat", codex)
    view(live, "after")
    assert result.returncode == 0
    assert f"woke {claude}" in result.stdout
    closed_with(row, parked["word"])
    assert nodes(live)["claude-code"]["resumeToken"] == token


def test_parked_l5_no_flap_across_the_rig(live, tmp_path):
    wait_idle(live, "claude-code", "codex")
    rows = [
        park(
            live,
            runtime,
            tmp_path,
            "30m",
            "When this wakes you, close the row with rig queue update <id> "
            "--state done --closure-reason no-follow-on --note woken",
        )
        for runtime in ("claude-code", "codex")
    ]
    try:
        wait_idle(live, "claude-code", "codex")
        view(live, "before")
        records(live, "before", *rows)
        stop_by_pass(live, ["claude-code", "codex"])
        view(live, "after the stop")
        no_launch(live, ["claude-code", "codex"], 5)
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


@pytest.fixture(scope="module")
def by_name():
    """Like live, but keyed by logical id: a runtime switch may have moved a seat."""
    assert RIG.startswith("idle-stop-test-"), "use a disposable idle-stop-test-* rig"
    api = idle_stop.Api.from_config()
    rig_id = next(rig_id for rig_id, name in api.rigs() if name == RIG)
    seats = {node["logicalId"]: node["nodeId"] for node in api.nodes(rig_id)}
    assert sorted(seats) == ["s.claude", "s.codex"]
    return api, rig_id, seats


def launch(live, runtime):
    logical = nodes(live)[runtime]["logicalId"]
    assert run("rig", "launch", RIG, logical, "--json").returncode == 0
    wait_idle(live, runtime)


def stop(live, runtime, reason, *extra):
    name = seat(live, runtime)
    assert run("rig", "seat", "stop", name, "--reason", reason, *extra).returncode == 0
    until(lambda: not running(nodes(live)[runtime]), 60, f"{name} stopped")
    assert stop_reason(live, runtime) == reason


def test_past_restart_l1_seat_idle_stop_stopped_is_woken(by_name, tmp_path):
    claude = seat(by_name, "s.claude")
    show_stops(by_name, "s.claude", "before")
    if not running(nodes(by_name)["s.claude"]):
        launch(by_name, "s.claude")
    word = secrets.token_hex(5)
    sent = run(
        "rig",
        "send",
        "--verify",
        claude,
        f"Remember the word {word}. Reply only ok.",
    )
    assert sent.returncode == 0
    wait_idle(by_name, "s.claude")
    stop(by_name, "s.claude", "idle-stop: idle 30 min", "--operator", "idle-stop")
    for _ in range(2):
        launch(by_name, "s.claude")
        stop(by_name, "s.claude", rigs_up.RESTORE_STOP_REASON)
    show_stops(by_name, "s.claude", "after the two restarts")
    row = ask_for_word(by_name, "s.claude", tmp_path, "idle-stop-past-restart")
    until(
        lambda: nodes(by_name)["s.claude"]["assignedWorkCount"] == 1,
        30,
        "the row counted against the seat",
    )
    # The installed timer runs every minute; give it a whole one.
    time.sleep(90)
    run("rig", "ps", "--nodes", "--rig", RIG)
    assert not running(nodes(by_name)["s.claude"])
    result = tool("pass")
    view(by_name, "after the pass")
    assert result.returncode == 0
    assert f"woke {claude}\n" in result.stdout
    closed_with(row, word)
    show_stops(by_name, "s.claude", "after")


def test_past_restart_l2_seat_stopped_by_hand_stays_down(by_name, tmp_path):
    codex = seat(by_name, "s.codex")
    show_stops(by_name, "s.codex", "before")
    if not running(nodes(by_name)["s.codex"]):
        launch(by_name, "s.codex")
    stop(by_name, "s.codex", "live case: stopped by hand")
    launch(by_name, "s.codex")
    stop(by_name, "s.codex", rigs_up.RESTORE_STOP_REASON)
    show_stops(by_name, "s.codex", "after the restart")
    row = ask_for_word(by_name, "s.codex", tmp_path, "idle-stop-past-restart")
    try:
        until(
            lambda: nodes(by_name)["s.codex"]["assignedWorkCount"] == 1,
            30,
            "the row counted against the seat",
        )
        for number in range(3):
            if number:
                time.sleep(60)
            result = tool("pass")
            view(by_name, f"after pass {number + 1}")
            assert result.returncode == 0
            assert codex not in result.stdout
            assert not running(nodes(by_name)["s.codex"])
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
    show_stops(by_name, "s.codex", "after")
