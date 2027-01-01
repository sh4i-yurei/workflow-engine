#!/usr/bin/python3
"""Bring OpenRig teams back after a reboot."""

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time


PS = ["rig", "ps", "--nodes", "-A", "--json"]
FULL_PS = [*PS, "--full"]
DAEMON = ["rig", "daemon", "start", "--wait-for-kernel"]
START = ["rig", "start", "--last"]
KERNEL = ["rig", "up", "kernel", "--existing"]
FRESH_ABOVE = 100000
RESTORE_STOP_REASON = "rigs-up: stopped on purpose before the restart"
HOOK_LIST_SECONDS = 30


def positive_seconds(value):
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "must be a number of seconds above 0"
        ) from None
    if not seconds > 0:
        raise argparse.ArgumentTypeError("must be a number of seconds above 0")
    return seconds


def nonnegative_seconds(value):
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "must be a number of seconds, 0 or more"
        ) from None
    if not seconds >= 0:
        raise argparse.ArgumentTypeError("must be a number of seconds, 0 or more")
    return seconds


def read_seats():
    result = subprocess.run(
        PS, stdin=subprocess.DEVNULL, capture_output=True, text=True
    )
    if result.returncode:
        return None, result.returncode
    return json.loads(result.stdout), 0


def herdr_running():
    try:
        result = subprocess.run(
            ["herdr", "status", "server", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
    except (OSError, UnicodeError):
        return False
    if result.returncode:
        return False
    try:
        status = json.loads(result.stdout)
    except ValueError:
        return False
    return isinstance(status, dict) and status.get("running") is True


def down_seats(seats, rig=None):
    return [
        seat
        for seat in seats
        if seat["sessionStatus"] is not None
        and not seat["intentionallyStopped"]
        and (
            rig is None
            or (
                seat["rigName"] == rig
                if rig == "kernel"
                else seat["rigName"] != "kernel"
            )
        )
        and (seat["sessionStatus"] != "running" or seat["startupStatus"] != "ready")
    ]


def held_for_hook_review(seat):
    """Whether a down seat is a Codex seat waiting at the "Hooks need review" screen."""
    return (
        seat["runtime"] == "codex"
        and seat["sessionStatus"] == "running"
        and (seat.get("agentActivity") or {}).get("reason") == "hook_trust_gate"
    )


def end_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def ask_codex_for_hooks(home):
    """Codex's answer to hooks/list for the home folder, through its app server."""
    server = subprocess.Popen(
        ["codex", "app-server"],
        cwd=home,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        start_new_session=True,
    )
    limit = threading.Timer(HOOK_LIST_SECONDS, end_group, [server])
    limit.start()

    def send(**message):
        server.stdin.write(f"{json.dumps(message)}\n".encode())

    def answer(number):
        for line in server.stdout:
            message = json.loads(line)
            if message.get("id") == number:
                return message
        raise ValueError("codex app-server ended without answering")

    try:
        client = {"name": "rigs-up", "version": "1"}
        send(id=1, method="initialize", params={"clientInfo": client})
        answer(1)
        send(method="initialized")
        send(id=2, method="hooks/list", params={"cwds": [home]})
        listed = answer(2)["result"]
        # Codex drops an answer it still owes when its input closes, so close only now.
        server.stdin.close()
        server.wait()
        return listed
    finally:
        limit.cancel()
        end_group(server)
        server.wait()
        server.stdin.close()
        server.stdout.close()


def unreviewed_hooks():
    """One line for each hook a person hasn't reviewed; none when Codex can't tell."""
    try:
        listed = ask_codex_for_hooks(str(Path.home()))
        return [
            f"hook to review: {hook['eventName'][0].upper()}{hook['eventName'][1:]}, "
            f"{'new' if hook['trustStatus'] == 'untrusted' else 'changed'}, "
            f"{json.dumps(hook['command'])}, in {hook['sourcePath']}"
            for entry in listed["data"]
            for hook in entry["hooks"]
            if hook["trustStatus"] in ("untrusted", "modified")
        ]
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        return []


def start_container_unit():
    """Start the dev container through its unit, the only thing that may start it."""
    return subprocess.run(
        ["systemctl", "--user", "start", "dev-container.service"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    ).returncode


def daemon_error(code):
    return f"OpenRig's daemon isn't answering (rig ps --nodes -A --json exited {code})"


def fail(step, reason):
    print(f"rigs-up: failed at step {step}: {reason}", file=sys.stderr)
    return 1


def progress(message):
    print(f"rigs-up: {message}")


def _inside_dev():
    try:
        return 'name="dev"' in Path("/run/.containerenv").read_text()
    except OSError:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(prog="rigs-up")
    parser.add_argument(
        "--wait-seconds",
        type=positive_seconds,
        default=600,
        help="how long to wait for every seat, in seconds (default: %(default)g)",
    )
    parser.add_argument(
        "--poll-seconds",
        type=nonnegative_seconds,
        default=5,
        help="how often to check the seats, in seconds (default: %(default)g)",
    )
    options = parser.parse_args(argv)

    if not _inside_dev():
        try:
            code = start_container_unit()
            if code:
                print(
                    f"rigs-up: dev-container.service failed to start (exit {code}); "
                    "trying once more",
                    file=sys.stderr,
                )
                code = start_container_unit()
        except OSError as error:
            print(
                f"rigs-up: could not run systemctl: {error}; "
                "not entering the dev container",
                file=sys.stderr,
            )
            return 1
        if code:
            print(
                f"rigs-up: dev-container.service failed twice (exit {code}); "
                "not entering the dev container, because only that unit may "
                "start it. See: systemctl --user status dev-container.service",
                file=sys.stderr,
            )
            return 1
        progress("entering the dev container")
        sys.stdout.flush()
        path = str(Path(__file__).resolve())
        os.execvp(
            "distrobox",
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                path,
                *(argv if argv is not None else sys.argv[1:]),
            ],
        )
        return 0

    seats, code = read_seats()
    if seats is None:
        progress(
            "step 1 of 4: starting OpenRig's daemon (rig daemon start --wait-for-kernel)"
        )
        sys.stdout.flush()
        subprocess.run(DAEMON, stdin=subprocess.DEVNULL)
        seats, code = read_seats()
    if seats is None or down_seats(seats, "other"):
        if seats is not None:
            full_result = subprocess.run(
                FULL_PS, stdin=subprocess.DEVNULL, capture_output=True
            )
            full_seats = []
            if full_result.returncode:
                progress(
                    "step 1 of 4: couldn't read the seats' context sizes "
                    f"(rig ps --nodes -A --json --full exited {full_result.returncode}); "
                    "no seat is started fresh for its size"
                )
            else:
                try:
                    full_seats = json.loads(full_result.stdout)
                except ValueError:
                    full_seats = None
                if not isinstance(full_seats, list):
                    progress(
                        "step 1 of 4: couldn't read the seats' context sizes "
                        "(rig ps --nodes -A --json --full printed no seat list); "
                        "no seat is started fresh for its size"
                    )
                    full_seats = []
            first_records = {}
            for record in full_seats:
                if (
                    isinstance(record, dict)
                    and "rigName" in record
                    and "logicalId" in record
                ):
                    first_records.setdefault(
                        (record["rigName"], record["logicalId"]), record
                    )
            down = down_seats(seats, "other")
            for rig in sorted({seat["rigName"] for seat in down}):
                stopped = sorted(
                    (
                        seat
                        for seat in seats
                        if seat["rigName"] == rig
                        and seat["sessionStatus"] is not None
                        and seat["intentionallyStopped"]
                    ),
                    key=lambda seat: seat["canonicalSessionName"],
                )
                big = []
                for seat in down:
                    if (
                        seat["rigName"] != rig
                        or seat["sessionStatus"] == "running"
                        or seat["runtime"] != "claude-code"
                    ):
                        continue
                    record = first_records.get((rig, seat["logicalId"]), {})
                    usage = record.get("contextUsage")
                    tokens = (
                        usage.get("totalInputTokens")
                        if isinstance(usage, dict)
                        else None
                    )
                    if isinstance(tokens, int) and tokens > FRESH_ABOVE:
                        big.append(seat["logicalId"])
                fresh = sorted(set(big) | {seat["logicalId"] for seat in stopped})
                if not fresh:
                    continue
                progress(
                    f"step 1 of 4: restoring {rig} with {', '.join(fresh)} "
                    f"started fresh (rig up {rig} --existing --fresh)"
                )
                sys.stdout.flush()
                result = subprocess.run(
                    ["rig", "up", rig, "--existing", "--fresh", *fresh],
                    stdin=subprocess.DEVNULL,
                )
                if result.returncode:
                    progress(
                        f"step 1 of 4: rig up {rig} --existing --fresh exited "
                        f"{result.returncode}; carrying on"
                    )
                for seat in stopped:
                    name = seat["canonicalSessionName"]
                    result = subprocess.run(
                        [
                            "rig",
                            "seat",
                            "stop",
                            name,
                            "--reason",
                            RESTORE_STOP_REASON,
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                    )
                    if result.returncode:
                        progress(
                            f"step 1 of 4: couldn't stop {name} again "
                            f"(rig seat stop exited {result.returncode}); stop it by hand"
                        )
                    else:
                        progress(
                            f"step 1 of 4: stopped {name} again, as it was before the restart"
                        )
        progress("step 1 of 4: restoring the rigs that were running (rig start --last)")
        result = subprocess.run(START, stdin=subprocess.DEVNULL)
        if result.returncode:
            progress(
                f"rig start --last exited {result.returncode}; checking the seats anyway"
            )
        seats, code = read_seats()
        if seats is None:
            return fail(1, daemon_error(code))
    else:
        progress("step 1 of 4: every rig is already running")

    if down_seats(seats, "kernel"):
        progress("step 2 of 4: bringing the kernel back (rig up kernel --existing)")
        result = subprocess.run(KERNEL, stdin=subprocess.DEVNULL)
        if result.returncode:
            progress(
                f"rig up kernel --existing exited {result.returncode}; checking the seats anyway"
            )
    else:
        progress("step 2 of 4: the kernel is already running")

    deadline = time.monotonic() + options.wait_seconds
    waiting_announced = False
    codex_asked = False
    review = []
    while True:
        seats, code = read_seats()
        if seats is not None:
            down = down_seats(seats)
            if down and not codex_asked and all(map(held_for_hook_review, down)):
                codex_asked = True
                review = unreviewed_hooks()
            if not down or review:
                never_started = sorted(
                    f"{seat['logicalId']}@{seat['rigName']}"
                    for seat in seats
                    if seat["sessionStatus"] is None
                )
                stopped = sorted(
                    seat["canonicalSessionName"]
                    for seat in seats
                    if seat["sessionStatus"] is not None
                    and seat["intentionallyStopped"]
                )
                waiting = sorted(seat["canonicalSessionName"] for seat in down)
                running = len(seats) - len(stopped) - len(never_started) - len(waiting)
                if stopped:
                    summary = f"{running} seats running, {len(stopped)} stopped on purpose ({', '.join(stopped)})"
                else:
                    summary = f"{running} seats running, none stopped on purpose"
                if never_started:
                    summary += f", {len(never_started)} recorded and never started ({', '.join(never_started)})"
                if waiting:
                    summary += f", {len(waiting)} waiting for a hook review ({', '.join(waiting)})"
                    commands = "; ".join(
                        f"rig seat continue {name} || rig seat clear-attention {name}"
                        for name in waiting
                    )
                    review.append(
                        "a person reviews these on each seat's screen, not an agent. "
                        f"When no review screen is left, run: {commands}"
                    )
                progress(f"step 3 of 4: {summary}")
                for line in review:
                    progress(line)
                break
            if not waiting_announced:
                progress(f"step 3 of 4: waiting for {len(down)} seats to be running")
                waiting_announced = True
        if time.monotonic() >= deadline:
            if seats is None:
                return fail(3, daemon_error(code))
            names = ", ".join(sorted(seat["canonicalSessionName"] for seat in down))
            return fail(
                3,
                f"these seats aren't running after {options.wait_seconds:g} seconds: {names}",
            )
        time.sleep(options.poll_seconds)

    running = herdr_running()
    when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if running:
        body = (
            f"rigs-up finished at {when}: {summary}. "
            "herdr is already running, so it was left as it is."
        )
    else:
        body = (
            f"rigs-up finished at {when}: {summary}. herdr is starting now. "
            "Please rename the herdr agents and check them."
        )
    body = "\n".join([body, *review])
    title = "rigs-up: start done"
    if review:
        title += ", Codex seats wait for a hook review"
    config = subprocess.run(
        ["rig", "config", "get", "agents.operator_session"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    address = config.stdout.strip()
    if config.returncode or not address:
        reason = (
            f"exited {config.returncode}" if config.returncode else "printed nothing"
        )
        then = "herdr is already running" if running else "starting herdr anyway"
        progress(
            f"step 4 of 4: couldn't tell Operator (rig config get agents.operator_session {reason}); {then}"
        )
    else:
        queue = [
            "rig",
            "queue",
            "create",
            "--source",
            "rigs-up@host",
            "--destination",
            address,
            "--tags",
            "project:openrig-team,item:startup-command",
            "--summary",
            title,
            "--body",
            body,
        ]
        result = subprocess.run(queue, stdin=subprocess.DEVNULL, capture_output=True)
        if result.returncode:
            then = "herdr is already running" if running else "starting herdr anyway"
            progress(
                f"step 4 of 4: couldn't tell {address} (rig queue create exited {result.returncode}); {then}"
            )
        else:
            then = "herdr is already running" if running else "starting herdr"
            progress(f"step 4 of 4: told {address} the start is done; {then}")
    if running:
        return 0
    sys.stdout.flush()
    try:
        os.execvp("herdr", ["herdr"])
    except OSError as error:
        return fail(4, f"couldn't start herdr: {error.strerror}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
