#!/usr/bin/env python3
"""Follow the shared Codex usage limit for OpenRig seats."""

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

RIG_TIMEOUT_SECONDS = 180


def utc(value):
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def parse_time(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None


def reverse_lines(path):
    """Yield nonempty lines from the end without loading an entire rollout."""
    with path.open("rb") as handle:
        handle.seek(0, 2)
        position = handle.tell()
        remainder = b""
        while position:
            size = min(position, 65536)
            position -= size
            handle.seek(position)
            data = handle.read(size) + remainder
            lines = data.split(b"\n")
            remainder = lines.pop(0)
            for line in reversed(lines):
                if line:
                    yield line
        if remainder:
            yield remainder


def latest_records(home):
    sessions = home / "sessions"
    if not sessions.exists():
        return None, None
    files = sorted(
        sessions.glob("**/rollout-*.jsonl"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    rate = error = None
    for path in files:
        if rate and path.stat().st_mtime <= rate[0].timestamp():
            break
        for line in reverse_lines(path):
            try:
                entry = json.loads(line)
                if not isinstance(entry, dict) or entry.get("type") != "event_msg":
                    continue
                when = parse_time(entry.get("timestamp"))
                payload = entry.get("payload")
                if when is None or not isinstance(payload, dict):
                    continue
                if payload.get("type") == "token_count":
                    limits = payload.get("rate_limits")
                    primary = (
                        limits.get("primary") if isinstance(limits, dict) else None
                    )
                    if (
                        isinstance(limits, dict)
                        and limits.get("limit_id") == "codex"
                        and isinstance(primary, dict)
                        and isinstance(primary.get("used_percent"), (int, float))
                    ):
                        if rate is None or when > rate[0]:
                            rate = when, limits
                elif payload.get("type") == "task_complete":
                    fault = payload.get("error")
                    if (
                        isinstance(fault, dict)
                        and fault.get("codex_error_info") == "usage_limit_exceeded"
                    ):
                        if error is None or when > error:
                            error = when
            except (UnicodeDecodeError, ValueError):
                continue
    return rate, error


def reset_at(window):
    if not isinstance(window, dict):
        return None
    value = window.get("resets_at")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def limit_until(rate, error):
    if rate:
        _, limits = rate
        full = []
        for name in ("primary", "secondary"):
            window = limits.get(name)
            reset = reset_at(window)
            if (
                reset
                and isinstance(window.get("used_percent"), (int, float))
                and window["used_percent"] >= 100
            ):
                full.append(reset)
        if full:
            return max(full)
    if error and rate and error > rate[0]:
        primary = rate[1].get("primary")
        reset = reset_at(primary)
        if reset and reset > error:
            return reset
        minutes = primary.get("window_minutes") if isinstance(primary, dict) else None
        if isinstance(minutes, (int, float)):
            return error + timedelta(minutes=minutes)
    if error and not rate:
        return error + timedelta(minutes=300)
    return None


def declared_codex(rigs_dir):
    managed = set()
    for path in sorted(rigs_dir.glob("*.yaml")):
        try:
            spec = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(spec, dict):
                continue
            rig = spec.get("name")
            for pod in spec.get("pods") or []:
                for member in pod.get("members") or []:
                    if member.get("runtime") == "codex":
                        managed.add((rig, f"{pod['id']}.{member['id']}"))
        except (OSError, yaml.YAMLError, KeyError, TypeError, AttributeError):
            print(f"Skipping invalid team file {path}", file=sys.stderr)
    return managed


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


def seats():
    result = rig("ps", "--nodes", "-A", "--json")
    if result.returncode:
        raise RuntimeError("could not read rig seat list")
    try:
        payload = json.loads(result.stdout)
        entries = payload.get("entries") if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            raise ValueError("missing entries")
        return entries
    except (ValueError, TypeError) as exc:
        raise RuntimeError("could not read rig seat list") from exc


def switch_history():
    result = rig("config", "get", "db.path")
    if result.returncode or not result.stdout.strip():
        print(
            f"switch history unavailable: {(result.stderr or result.stdout).strip() or 'database path missing'}",
            file=sys.stderr,
        )
        return []
    path = result.stdout.strip()
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return connection.execute(
                "SELECT canonical_session, from_runtime, to_runtime, phase, created_at "
                "FROM seat_runtime_switches"
            ).fetchall()
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        print(f"switch history unavailable: {exc}", file=sys.stderr)
        return []


def history_state(rows):
    by_seat = {}
    for session, source, target, phase, created in rows:
        when = parse_time(created)
        if when is not None:
            by_seat.setdefault(session, []).append((when, source, target, phase))
    return {
        seat: sorted(items, key=lambda item: item[0]) for seat, items in by_seat.items()
    }


def return_sessions(history):
    return {
        seat
        for seat, items in history.items()
        if (
            finished := next(
                (item for item in reversed(items) if item[3] == "finished"), None
            )
        )
        and finished[1:3] == ("codex", "claude-code")
    }


def backoff_until(history, seat, target, now):
    items = history.get(seat, ())
    latest_finished = next(
        (item[0] for item in reversed(items) if item[3] == "finished"), None
    )
    failures = [
        item[0]
        for item in items
        if item[3] == "abandoned"
        and item[2] == target
        and (latest_finished is None or item[0] > latest_finished)
    ]
    if not failures:
        return None
    minutes = min(5 * 2 ** min(len(failures) - 1, 7), 360)
    until = failures[-1] + timedelta(minutes=minutes)
    return until if now < until else None


def nudge_hidden(home):
    try:
        config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
        return config.get("notice", {}).get("hide_rate_limit_model_nudge") is True
    except (OSError, UnicodeError, tomllib.TOMLDecodeError, AttributeError):
        return False


def candidates(entries, managed, limited, returning=(), rigs=()):
    for entry in entries:
        if not isinstance(entry, dict) or (rigs and entry.get("rigName") not in rigs):
            continue
        if (
            entry.get("sessionStatus") != "running"
            or entry.get("intentionallyStopped") is True
        ):
            continue
        if limited:
            if entry.get("runtime") == "codex" and entry.get("activity") != "working":
                yield entry, "claude-code"
        elif (
            entry.get("runtime") == "claude-code"
            and entry.get("activity") == "idle"
            and entry.get("assignedWorkCount") == 0
            and (
                (entry.get("rigName"), entry.get("logicalId")) in managed
                or entry.get("canonicalSessionName") in returning
            )
        ):
            yield entry, "codex"


def claimed_rows():
    result = rig("queue", "list", "--state", "in-progress", "--full", "-A", "--json")
    if result.returncode:
        return {}
    try:
        rows = json.loads(result.stdout)
        return {
            row["destinationSession"]: row["qitemId"]
            for row in rows
            if row.get("state") == "in-progress" and row.get("claimedAt")
        }
    except (ValueError, TypeError, KeyError):
        return {}


def basis_for(target, until, rate, error):
    if target == "claude-code":
        return f"Codex limited until {utc(until)} UTC"
    if rate and (error is None or rate[0] >= error):
        used = rate[1]["primary"]["used_percent"]
        return f"Codex usage {used:g}% at {utc(rate[0])} UTC"
    if error:
        return f"Codex limit hit at {utc(error)} UTC ended at {utc(until)} UTC"
    return "no Codex usage records found"


def note(row, message):
    rig("queue", "update", row, "--source", "codex-limits@external", "--note", message)


def failure_already_noted(row, target):
    result = rig("queue", "transitions", row, "--full", "--json")
    if result.returncode:
        return False
    try:
        transitions = json.loads(result.stdout)
        latest = next(
            (
                item.get("transitionNote", "")
                for item in reversed(transitions)
                if item.get("actorSession") == "codex-limits@external"
            ),
            "",
        )
        return latest.startswith(f"Failed to move to {target}:")
    except (ValueError, TypeError, AttributeError):
        return False


def run_pass(
    entries,
    managed,
    until,
    rate,
    error,
    now,
    history=None,
    rigs=(),
    claude_model=None,
    claude_effort=None,
):
    history = history or {}
    limited = until is not None and until > now
    rows = claimed_rows()
    owners = {
        (item.get("rigName"), item.get("logicalId")): item.get("canonicalSessionName")
        for item in entries
        if isinstance(item, dict)
    }
    for entry, target in candidates(
        entries, managed, limited, return_sessions(history), rigs
    ):
        seat = entry["canonicalSessionName"]
        waiting = backoff_until(history, seat, target, now)
        if waiting:
            print(f"backing off {seat} to {target} until {utc(waiting)}")
            continue
        row = rows.get(seat)
        basis = basis_for(target, until, rate, error)
        switch_args = [
            "seat",
            "set-runtime",
            seat,
            "--runtime",
            target,
            "--reason",
            basis,
        ]
        if target == "claude-code":
            if claude_model is not None:
                switch_args.extend(("--model", claude_model))
            if claude_effort is not None:
                switch_args.extend(("--effort", claude_effort))
        result = rig(*switch_args)
        if result.returncode:
            print(
                f"Refused {seat} to {target}: {(result.stderr or result.stdout).strip()}",
                file=sys.stderr,
            )
            print(f"refused {seat} to {target}")
            if row and not failure_already_noted(row, target):
                note(
                    row,
                    f"Failed to move to {target}: {basis}; {(result.stderr or result.stdout).strip()}",
                )
            continue
        match = re.search(r"switch ([A-Za-z0-9]+)", result.stdout)
        switch_id = match.group(1) if match else "unknown"
        message = f"Moved {seat} to {target}: {basis}; switch {switch_id}."
        if target == "claude-code" and claude_model is not None:
            message = (
                f"Moved {seat} to claude-code ({claude_model}): {basis}; "
                f"switch {switch_id}."
            )
        print(message)
        if row:
            note(row, message)
            if target == "claude-code":
                rig(
                    "send",
                    "--verify",
                    seat,
                    f"Codex hit its usage limit and this seat is now on Claude. Resume {row}.",
                )
        else:
            owner_logical = f"{entry['logicalId'].rsplit('.', 1)[0]}.owner"
            owner = owners.get((entry["rigName"], owner_logical))
            if owner:
                rig("send", "--verify", owner, message)


def _inside_dev():
    try:
        return 'name="dev"' in Path("/run/.containerenv").read_text()
    except OSError:
        return False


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
    parser = argparse.ArgumentParser(prog="codex-limits")
    parser.add_argument("action", choices=("pass", "status"))
    parser.add_argument("--codex-home", type=Path, default=Path.home() / ".codex")
    parser.add_argument("--rig", action="append", default=[])
    parser.add_argument("--claude-model")
    parser.add_argument("--claude-effort")
    parser.add_argument(
        "--rigs-dir", type=Path, default=Path.home() / "Documents/workflow-engine/rigs"
    )
    args = parser.parse_args(argv)
    if args.claude_model == "":
        parser.error("--claude-model value is empty")
    if args.claude_effort == "":
        parser.error("--claude-effort value is empty")
    now = now or datetime.now(timezone.utc)
    rate, error = latest_records(args.codex_home)
    until = limit_until(rate, error)
    limited = until is not None and until > now
    managed = declared_codex(args.rigs_dir)
    try:
        entries = seats()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    history = history_state(switch_history())
    hidden = nudge_hidden(args.codex_home)
    if args.action == "status":
        print(f"limited until {utc(until)}" if limited else "not limited")
        print(
            f"claude tier: {args.claude_model or 'default'}, "
            f"{args.claude_effort or 'default'}"
        )
        for entry, target in candidates(
            entries, managed, limited, return_sessions(history), args.rig
        ):
            seat = entry["canonicalSessionName"]
            waiting = backoff_until(history, seat, target, now)
            print(
                f"backing off {seat} to {target} until {utc(waiting)}"
                if waiting
                else f"would move {seat} to {target}"
            )
        print("model nudge hidden" if hidden else "model nudge shown")
        return 0
    if not hidden:
        print(
            "warning: Codex may stop seats at its switch-model menu; "
            "set [notice] hide_rate_limit_model_nudge = true",
            file=sys.stderr,
        )
    run_pass(
        entries,
        managed,
        until,
        rate,
        error,
        now,
        history,
        args.rig,
        args.claude_model,
        args.claude_effort,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
