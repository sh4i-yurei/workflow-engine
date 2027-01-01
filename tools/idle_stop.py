#!/usr/bin/env python3
"""Stop OpenRig agent seats left idle, and wake the ones it stopped when work arrives.

One pass reads every rig from the daemon's API and the daemon database's
activity, queue and wake-timer history. A seat idle at its prompt for
``--idle-minutes`` with no rows that need it now is stopped with ``rig seat
stop`` and a reason starting ``idle-stop:``. Parked rows do not keep a seat
running unless a parked row's wake timer has fired and its reminder could not
be delivered.

A seat stopped with that reason is started again with ``rig launch``, which
resumes its own conversation, when work needs it: a new row arrives, a parked
row unparks, or a parked row's wake timer fires while it is stopped. In the
last case OpenRig retries the timer's reminder and delivers it within about
five minutes of the wake. OpenRig never wakes a seat another tool stopped, so
the wake belongs here as much as the stop does.

A wake that fails is tried once more at the end of the pass, and Operator gets
a row only when that fails too: a busy daemon often misses once. The second look
writes the row at once for a seat stuck at its start, and leaves a seat that
somebody else has stopped since.

A Pi seat with parked rows is never stopped, because Pi can take its
reminders on the queue instead of its pane, so a timer that fires at a stopped
Pi seat may never show as a failed delivery that would wake it.

A seat this tool stopped is still woken after a reboot. rigs-up stops such a
seat again when it restores the rigs, so the wake looks past the stops rigs-up
records there to the stop before them. A seat stopped by hand stays down.
"""

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


AGENT_RUNTIMES = frozenset({"claude-code", "codex", "pi"})
DEFAULT_PROTECTED_RIGS = ("hq", "kernel")
REASON_PREFIX = "idle-stop:"
RESTORE_STOP_REASON = "rigs-up: stopped on purpose before the restart"
OPERATOR_SEAT = "main-lead@hq"
OPEN_ROW_STATES = frozenset({"pending", "in-progress", "blocked"})
SETTLED_SWITCH_PHASES = ("finished", "abandoned")
WAKE_MESSAGE = "idle-stop started you again: check your queue."
TIMER_WAKE_MESSAGE = (
    "idle-stop started you again: the wake timer for {qitem} fired while you were "
    "stopped, and OpenRig will deliver it within 5 minutes."
)
API_TIMEOUT_SECONDS = 10
# How long after a failed wake the second try comes, at the earliest.
RETRY_SECONDS = 20
# How a start that a running seat never finished is recorded.
STUCK_STARTS = ("attention_required", "failed")
RIG_TIMEOUT_SECONDS = 180
NEEDED_COLUMNS = {
    "events": {"seq", "node_id", "type", "payload", "created_at"},
    "seat_runtime_switches": {"canonical_session", "phase"},
    "queue_items": {"qitem_id", "destination_session", "state"},
    "queue_transition_wakes": {
        "transition_id",
        "qitem_id",
        "phase",
        "wake_kind",
        "wake_ref",
    },
    "watchdog_jobs": {"job_id", "state"},
    "watchdog_history": {"history_id", "job_id", "evaluated_at", "outcome"},
}
OWED_TIMERS_QUERY = """
SELECT q.qitem_id, h.evaluated_at
FROM queue_items q
JOIN queue_transition_wakes w
  ON w.qitem_id = q.qitem_id
 AND w.transition_id = (
     SELECT max(transition_id) FROM queue_transition_wakes WHERE qitem_id = q.qitem_id
 )
JOIN watchdog_jobs j ON j.job_id = w.wake_ref
JOIN watchdog_history h
  ON h.history_id = (
     SELECT history_id FROM watchdog_history WHERE job_id = j.job_id
     ORDER BY evaluated_at DESC, history_id DESC LIMIT 1
 )
WHERE q.destination_session = ?
  AND q.state = 'blocked'
  AND w.phase = 'armed'
  AND w.wake_kind = 'timer'
  AND j.state = 'active'
  AND h.outcome = 'failed'
ORDER BY q.qitem_id
"""


def rig(*args):
    """Run ``rig``. A call with no answer in time is ended and comes back as failed."""
    try:
        return subprocess.run(
            ["rig", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=RIG_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as expired:
        return subprocess.CompletedProcess(
            expired.cmd,
            124,
            "",
            f"rig {args[0]} gave no answer in {RIG_TIMEOUT_SECONDS} seconds; "
            "it may have worked all the same",
        )


def _inside_dev():
    try:
        return 'name="dev"' in Path("/run/.containerenv").read_text()
    except OSError:
        return False


def _one_line(result):
    """A failed command's output as one log line, or its exit code when silent."""
    text = " ".join((result.stderr or result.stdout or "").split())
    return text or f"exit code {result.returncode}"


def _parse_time(text):
    """A timestamp from the API or the database, as an aware UTC time, or None."""
    if not isinstance(text, str) or not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


class ApiError(Exception):
    """The daemon's API could not be read, or did not return what it should."""


class HistoryError(Exception):
    """The daemon database's activity history could not be read."""


class Api:
    def __init__(self, base):
        self.base = base

    @classmethod
    def from_config(cls):
        values = []
        for key in ("daemon.host", "daemon.port"):
            result = rig("config", "get", key)
            value = result.stdout.strip()
            if result.returncode != 0 or not value:
                raise ApiError(f"cannot read {key}: {_one_line(result)}")
            values.append(value)
        return cls(f"http://{values[0]}:{values[1]}")

    def _get(self, path):
        url = f"{self.base}{path}"
        try:
            with urllib.request.urlopen(url, timeout=API_TIMEOUT_SECONDS) as response:
                return json.load(response)
        except (OSError, ValueError) as error:
            raise ApiError(f"{url}: {error}") from error

    def rigs(self):
        payload = self._get("/api/rigs")
        if not isinstance(payload, list) or not all(
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and isinstance(entry.get("name"), str)
            for entry in payload
        ):
            raise ApiError("/api/rigs: unexpected answer")
        return [(entry["id"], entry["name"]) for entry in payload]

    def nodes(self, rig_id):
        path = f"/api/rigs/{rig_id}/nodes"
        payload = self._get(path)
        if not isinstance(payload, list) or not all(
            isinstance(entry, dict) for entry in payload
        ):
            raise ApiError(f"{path}: unexpected answer")
        seats = [entry for entry in payload if _is_agent(entry)]
        for entry in seats:
            if not all(
                isinstance(entry.get(key), str)
                for key in ("nodeId", "canonicalSessionName", "logicalId")
            ):
                raise ApiError(f"{path}: agent node without its names")
        return seats


def _is_agent(node):
    return node.get("nodeKind") == "agent" and node.get("runtime") in AGENT_RUNTIMES


def _stop_reason(text):
    """The reason in a session.stopped payload, or None when it has none."""
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    reason = payload.get("reason") if isinstance(payload, dict) else None
    return reason if isinstance(reason, str) else None


class History:
    """The daemon database, read-only: activity, stops, switches and wake timers."""

    def __init__(self, connection):
        self.connection = connection

    @classmethod
    def open(cls):
        result = rig("config", "get", "db.path")
        path = result.stdout.strip()
        if result.returncode != 0 or not path:
            raise HistoryError(f"cannot read db.path: {_one_line(result)}")
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            for table, needed in NEEDED_COLUMNS.items():
                columns = {
                    row[1] for row in connection.execute(f"PRAGMA table_info({table})")
                }
                missing = needed - columns
                if missing:
                    connection.close()
                    raise HistoryError(f"{table} lacks {', '.join(sorted(missing))}")
        except sqlite3.Error as error:
            raise HistoryError(f"{path}: {error}") from error
        return cls(connection)

    def last_activity(self, node_id):
        (created,) = self.connection.execute(
            "SELECT max(created_at) FROM events "
            "WHERE node_id = ? AND type = 'agent.activity'",
            (node_id,),
        ).fetchone()
        return _parse_time(created)

    def deciding_stop_reason(self, node_id):
        """The reason of the newest stop that isn't one rigs-up records at boot.

        A stop whose reason can't be read ends the search with None, since it
        can't be told apart from a stop by someone else.
        """
        stops = self.connection.execute(
            "SELECT payload FROM events WHERE node_id = ? AND type = 'session.stopped' "
            "ORDER BY seq DESC",
            (node_id,),
        )
        for (payload,) in stops:
            reason = _stop_reason(payload)
            if reason != RESTORE_STOP_REASON:
                return reason
        return None

    def last_stopped_at(self, node_id):
        """When the seat's newest stop was recorded, whoever stopped it."""
        row = self.connection.execute(
            "SELECT created_at FROM events "
            "WHERE node_id = ? AND type = 'session.stopped' "
            "ORDER BY seq DESC LIMIT 1",
            (node_id,),
        ).fetchone()
        return _parse_time(row[0]) if row is not None else None

    def owed_timers(self, canonical_session):
        """Parked rows whose timer failed to deliver, as (qitem, failed at)."""
        return [
            (qitem, _parse_time(evaluated))
            for qitem, evaluated in self.connection.execute(
                OWED_TIMERS_QUERY, (canonical_session,)
            )
        ]

    def switching(self, canonical_session):
        row = self.connection.execute(
            "SELECT 1 FROM seat_runtime_switches "
            "WHERE canonical_session = ? AND phase NOT IN (?, ?) LIMIT 1",
            (canonical_session, *SETTLED_SWITCH_PHASES),
        ).fetchone()
        return row is not None


def idle_since(node, history):
    """When the seat went idle: the later of its newest activity event and its start."""
    started = _parse_time(node.get("startupCompletedAt")) or _parse_time(
        node.get("sessionStartedAt")
    )
    moments = [
        moment
        for moment in (history.last_activity(node["nodeId"]), started)
        if moment is not None
    ]
    return max(moments) if moments else None


def _count_of(node, key):
    value = node.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def active_count(node):
    """Pending plus in-progress rows, or None when either count is unreadable."""
    pending = _count_of(node, "pendingWorkCount")
    in_progress = _count_of(node, "inProgressWorkCount")
    if pending is None or in_progress is None:
        return None
    return pending + in_progress


def why_not_stop(node, history, options, now):
    """Return (reason the seat is not stopped or None, its idle start)."""
    seat = node["canonicalSessionName"]
    if node.get("rigName") in options.protected_rigs or seat in options.protect_seat:
        return "protected", None
    if node.get("sessionStatus") != "running" or node.get("startupStatus") != "ready":
        return "not running and ready", None
    activity = node.get("activityState") or {}
    if activity.get("activity") != "idle-at-prompt":
        return f"activity {activity.get('activity')}", None
    if (activity.get("needsInput") or {}).get("count") != 0:
        return "needs input", None
    if node.get("arbitratedNeedsInput") is True:
        return "needs input", None
    if activity.get("backgroundWork"):
        return "background work", None
    active = active_count(node)
    if active is None:
        return "work count unknown", None
    if active > 0:
        return f"holds {active} active rows", None
    if node.get("runtime") == "pi":
        parked = _count_of(node, "blockedWorkCount")
        if parked is None:
            return "work count unknown", None
        if parked > 0:
            return f"pi seat holds {parked} parked rows", None
    owed = history.owed_timers(seat)
    if owed:
        return f"owes a wake timer for {owed[0][0]}", None
    if not node.get("resumeToken") or node.get("restorePolicy") != "resume_if_possible":
        return "cannot resume", None
    if history.switching(seat):
        return "runtime switch in progress", None
    since = idle_since(node, history)
    if since is None:
        return "no idle clock", None
    minutes = _minutes(since, now)
    if minutes < options.idle_minutes:
        return f"idle {minutes} min", since
    return None, since


def _minutes(since, now):
    return int((now - since).total_seconds() // 60)


def wake_cause(node, history):
    """Why to start a seat idle-stop stopped.

    ("active", n) for active rows, ("timer", qitem) for a wake timer that failed
    after the stop, or None.
    """
    if node.get("intentionallyStopped") is not True:
        return None
    reason = history.deciding_stop_reason(node["nodeId"])
    if reason is None or not reason.startswith(REASON_PREFIX):
        return None
    active = active_count(node)
    if active is not None and active > 0:
        return "active", active
    stopped_at = history.last_stopped_at(node["nodeId"])
    if stopped_at is None:
        return None
    for qitem, failed_at in history.owed_timers(node["canonicalSessionName"]):
        if failed_at is not None and failed_at > stopped_at:
            return "timer", qitem
    return None


def read_rigs(api, names):
    """Every considered rig with its agent seats, read before anything is acted on."""
    return [
        (rig_id, rig_name, api.nodes(rig_id))
        for rig_id, rig_name in api.rigs()
        if not names or rig_name in names
    ]


def plan(rigs, history, options, now):
    """The seats to wake and the seats to stop, longest idle first, up to the cap."""
    wakes = []
    stops = []
    for rig_id, rig_name, nodes in rigs:
        for node in nodes:
            cause = wake_cause(node, history)
            if cause is not None:
                wakes.append((rig_id, rig_name, node, cause))
                continue
            reason, since = why_not_stop(node, history, options, now)
            if reason is None:
                stops.append((since, rig_id, node))
    stops.sort(key=lambda entry: entry[0])
    return wakes, stops


def stop_one(api, history, options, now, rig_id, node):
    """Re-check one seat and stop it. True when it was stopped."""
    seat = node["canonicalSessionName"]
    try:
        fresh = api.nodes(rig_id)
    except ApiError as error:
        print(f"left {seat}: nodes unreadable: {error}")
        return False
    current = next(
        (entry for entry in fresh if entry["nodeId"] == node["nodeId"]), None
    )
    if current is None:
        print(f"left {seat}: no longer listed")
        return False
    reason, since = why_not_stop(current, history, options, now)
    if reason is not None:
        print(f"left {seat}: {reason}")
        return False
    minutes = _minutes(since, now)
    result = rig(
        "seat",
        "stop",
        seat,
        "--reason",
        f"{REASON_PREFIX} idle {minutes} min",
        "--operator",
        "idle-stop",
    )
    if result.returncode != 0:
        print(f"stop failed {seat}: {_one_line(result)}")
        return False
    print(f"stopped {seat} (idle {minutes} min)")
    return True


def _launch(rig_name, node):
    return ["launch", rig_name, node["logicalId"], "--json"]


def try_wake(rig_name, node, cause, running=False):
    """One try at waking a seat: launch it unless it runs, then tell it why.

    Returns None, or the command that failed and what it came back with.
    """
    seat = node["canonicalSessionName"]
    kind, detail = cause
    message = (
        TIMER_WAKE_MESSAGE.format(qitem=detail) if kind == "timer" else WAKE_MESSAGE
    )
    commands = [] if running else [_launch(rig_name, node)]
    commands.append(["send", "--verify", seat, message])
    for command in commands:
        result = rig(*command)
        if result.returncode != 0:
            print(f"wake failed {seat}: {_one_line(result)}")
            return command, result
    print(f"woke {seat}")
    return None


def wake_again(api, history, failed):
    """A second try for each failed wake, and a row for Operator when that fails too.

    The seat is read again first, since a launch that reported a failure may have worked.
    A seat that runs but is stuck at its start gets its row at once, and one that somebody
    else has stopped since is left alone. An ``ApiError`` from that read ends the pass: the
    next one tries again.
    """
    for rig_id, rig_name, node, cause, failed_at, first in failed:
        time.sleep(max(0, failed_at + RETRY_SECONDS - time.monotonic()))
        seat = node["canonicalSessionName"]
        launch = _launch(rig_name, node)
        current = next(
            (entry for entry in api.nodes(rig_id) if entry["nodeId"] == node["nodeId"]),
            None,
        )
        if current is None:
            print(f"left {seat}: no longer listed")
            continue
        running = current.get("sessionStatus") == "running"
        ended = current.get("startupStatus")
        if running and ended in STUCK_STARTS:
            # A message would go to whatever holds the seat up, and could look delivered.
            print(f"left {seat}: its start ended as {ended}")
            raise_row(seat, launch, (first,), cause, ended)
            continue
        if not running:
            # Not wake_cause: a failed launch can leave a seat without the mark of a stop.
            reason = history.deciding_stop_reason(node["nodeId"])
            if reason is not None and not reason.startswith(REASON_PREFIX):
                print(f"left {seat}: stopped since by someone else")
                continue
        second = try_wake(rig_name, node, cause, running)
        if second is not None:
            raise_row(seat, launch, (first, second), cause)


def _open_row_exists(seat):
    result = rig(
        "queue",
        "list",
        "--destination",
        OPERATOR_SEAT,
        "--tag",
        f"idle-stop-seat:{seat}",
        "--json",
    )
    if result.returncode != 0:
        return False
    try:
        rows = json.loads(result.stdout)
    except ValueError:
        return False
    if not isinstance(rows, list):
        return False
    return any(
        isinstance(row, dict) and row.get("state") in OPEN_ROW_STATES for row in rows
    )


def raise_row(seat, launch, tries, cause, stuck_as=None):
    """Tell Operator a wake failed, once while an earlier row about it is open.

    ``tries`` holds each failed command with its result. ``stuck_as`` is how the start of
    a seat ended that runs all the same, so that no second try was made.
    """
    if _open_row_exists(seat):
        return
    kind, detail = cause
    by_hand = f"`{shlex.join(['rig', *launch])}`"
    look = f"Operator can look at it with `rig capture {seat}` first."
    if kind == "timer":
        then = (
            look
            if stuck_as
            else "If the seat is still stopped, Operator can start it by hand with "
            f"{by_hand}. OpenRig then delivers the reminder within 5 minutes."
        )
        advice = (
            f"The wake was for the wake timer of {detail}, which fired while the seat "
            f"was stopped, and OpenRig still owes the seat its reminder. {then}\n"
        )
    else:
        then = (
            f"{look} Once it takes input, tell it to check its queue."
            if stuck_as
            else f"If it is still stopped, Operator can start it by hand with {by_hand}. "
            "Either way, tell it to check its queue."
        )
        advice = f"The seat holds queue rows. {then}\n"
    if stuck_as:
        headline = f"idle-stop could not wake {seat}."
        labels = ("The command was:",)
        looked = (
            "At the second look the seat was running, but its start had ended as "
            f"{stuck_as}, so it got no message.\n\n"
        )
    else:
        headline = f"idle-stop could not wake {seat}, in two tries."
        labels = ("The first try's command was:", "The second try's command was:")
        looked = ""
    told = "".join(
        f"{label}\n\n    {shlex.join(['rig', *command])}\n\n"
        f"It failed with exit code {result.returncode}. Its error output:\n\n"
        f"{(result.stderr or result.stdout or '').strip()}\n\n"
        for label, (command, result) in zip(labels, tries)
    )
    body = f"{headline}\n\n{told}{looked}{advice}"
    with tempfile.TemporaryDirectory(prefix="idle-stop-") as folder:
        path = Path(folder) / "body.md"
        path.write_text(body, encoding="utf-8")
        created = rig(
            "queue",
            "create",
            "--source",
            "idle-stop",
            "--destination",
            OPERATOR_SEAT,
            "--tags",
            f"project:openrig-team,item:idle-stop,idle-stop-seat:{seat}",
            "--body-file",
            str(path),
        )
    if created.returncode != 0:
        print(f"row failed {seat}: {_one_line(created)}", file=sys.stderr)


def run(options, now):
    try:
        api = Api.from_config()
        rigs = read_rigs(api, options.rig)
    except ApiError as error:
        print(f"daemon API unreadable: {error}", file=sys.stderr)
        return 1
    try:
        history = History.open()
    except HistoryError as error:
        print(f"activity history unavailable: {error}", file=sys.stderr)
        history = None
    if history is not None:
        with history.connection:
            try:
                act(api, rigs, history, options, now)
            except ApiError as error:
                print(f"daemon API unreadable: {error}", file=sys.stderr)
                return 1
        history.connection.close()
    if options.action == "status":
        for name in options.protected_rigs:
            print(f"protected rig {name}")
    return 0


def act(api, rigs, history, options, now):
    wakes, stops = plan(rigs, history, options, now)
    if options.action == "status":
        for _, _, node, (kind, detail) in wakes:
            what = (
                f"wake timer for {detail}"
                if kind == "timer"
                else f"{detail} active rows"
            )
            print(f"would wake {node['canonicalSessionName']} ({what})")
        for since, _, node in stops[: options.max_stops]:
            print(
                f"would stop {node['canonicalSessionName']} "
                f"(idle {_minutes(since, now)} min)"
            )
        return
    failed = []
    for rig_id, rig_name, node, cause in wakes:
        first = try_wake(rig_name, node, cause)
        if first is not None:
            failed.append((rig_id, rig_name, node, cause, time.monotonic(), first))
    stopped = 0
    for _, rig_id, node in stops:
        if stopped >= options.max_stops:
            break
        if stop_one(api, history, options, now, rig_id, node):
            stopped += 1
    wake_again(api, history, failed)


def _count(text):
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text}") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"negative: {text}")
    return value


def parse(argv):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--rig", action="append", default=[], metavar="NAME")
    common.add_argument("--protect-rig", action="append", default=[], metavar="NAME")
    common.add_argument("--protect-seat", action="append", default=[], metavar="SEAT")
    common.add_argument("--idle-minutes", type=_count, default=30)
    common.add_argument("--max-stops", type=_count, default=5)
    parser = argparse.ArgumentParser(
        prog="idle-stop", description="Stop idle OpenRig seats and wake them for work."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status", parents=[common], help="say what a pass would do")
    actions.add_parser(
        "pass", parents=[common], help="stop idle seats and wake stopped ones"
    )
    options = parser.parse_args(argv)
    options.protected_rigs = list(
        dict.fromkeys(options.protect_rig or DEFAULT_PROTECTED_RIGS)
    )
    return options


def main(argv=None, now=None):
    if not _inside_dev():
        command = [
            "distrobox",
            "enter",
            "dev",
            "--",
            "env",
            f"PATH={os.environ['PATH']}",
            os.path.realpath(__file__),
            *(argv if argv is not None else sys.argv[1:]),
        ]
        return subprocess.run(command, check=False).returncode
    options = parse(argv)
    return run(options, now or datetime.now(timezone.utc))


if __name__ == "__main__":
    raise SystemExit(main())
