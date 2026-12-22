#!/usr/bin/env python3
"""Stop OpenRig agent seats left idle, and wake the ones it stopped when work arrives.

One pass reads every rig from the daemon's API and the daemon database's
activity history. A seat idle at its prompt for ``--idle-minutes`` with no
queue rows is stopped with ``rig seat stop`` and a reason starting
``idle-stop:``. A seat stopped with that reason that now holds rows is started
again with ``rig launch``, which resumes its own conversation, and told to
check its queue. OpenRig never wakes a seat another tool stopped, so the wake
belongs here as much as the stop does.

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
API_TIMEOUT_SECONDS = 10
NEEDED_COLUMNS = {
    "events": {"seq", "node_id", "type", "payload", "created_at"},
    "seat_runtime_switches": {"canonical_session", "phase"},
}


def rig(*args):
    return subprocess.run(
        ["rig", *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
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
    """The daemon database, read-only: activity events, stops and runtime switches."""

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
    count = node.get("assignedWorkCount")
    if count != 0:
        if isinstance(count, int):
            return f"holds {count} rows", None
        return "work count unknown", None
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


def should_wake(node, history):
    count = node.get("assignedWorkCount")
    if node.get("intentionallyStopped") is not True:
        return False
    if not isinstance(count, int) or count <= 0:
        return False
    reason = history.deciding_stop_reason(node["nodeId"])
    return reason is not None and reason.startswith(REASON_PREFIX)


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
            if should_wake(node, history):
                wakes.append((rig_name, node))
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


def wake_one(rig_name, node):
    seat = node["canonicalSessionName"]
    launch = ["launch", rig_name, node["logicalId"], "--json"]
    for command in (launch, ["send", "--verify", seat, WAKE_MESSAGE]):
        result = rig(*command)
        if result.returncode != 0:
            print(f"wake failed {seat}: {_one_line(result)}")
            raise_row(seat, ["rig", *command], ["rig", *launch], result)
            return
    print(f"woke {seat}")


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


def raise_row(seat, command, launch, result):
    """Tell Operator a wake failed, once while an earlier row about it is open."""
    if _open_row_exists(seat):
        return
    body = (
        f"idle-stop could not wake {seat}.\n\n"
        f"The command was:\n\n    {shlex.join(command)}\n\n"
        f"It failed with exit code {result.returncode}. Its error output:\n\n"
        f"{(result.stderr or result.stdout or '').strip()}\n\n"
        "The seat holds queue rows. If it is still stopped, Operator can start it by "
        f"hand with `{shlex.join(launch)}`. Either way, tell it to check its queue.\n"
    )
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
            act(api, rigs, history, options, now)
        history.connection.close()
    if options.action == "status":
        for name in options.protected_rigs:
            print(f"protected rig {name}")
    return 0


def act(api, rigs, history, options, now):
    wakes, stops = plan(rigs, history, options, now)
    if options.action == "status":
        for _, node in wakes:
            print(
                f"would wake {node['canonicalSessionName']} "
                f"({node['assignedWorkCount']} rows)"
            )
        for since, _, node in stops[: options.max_stops]:
            print(
                f"would stop {node['canonicalSessionName']} "
                f"(idle {_minutes(since, now)} min)"
            )
        return
    for rig_name, node in wakes:
        wake_one(rig_name, node)
    stopped = 0
    for _, rig_id, node in stops:
        if stopped >= options.max_stops:
            break
        if stop_one(api, history, options, now, rig_id, node):
            stopped += 1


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
