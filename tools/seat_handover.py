#!/usr/bin/env python3
"""Hand a Claude seat to a fresh session when its context reaches 120K tokens.

``seat-handover notice`` is the seat's PostToolUse and Stop hook. It tells the
seat once that it has reached the limit, holds the end of the turn until a
recap is written, and records that in a marker file. ``seat-handover pass``
runs from a timer outside the seat. It hands a marked seat over only when the
seat is idle, its recap is fresh, nothing runs in the background and its input
box is clear, then tells the successor to carry on.

Both change a marker only under that marker's lock, after reading it again.

The hook runs after every tool call, so it imports only what it needs and says
nothing when anything goes wrong.
"""

import json
import os
import sys
import time


TOKEN_LIMIT = 120_000
FIRST_PIECE = 256 * 1024
MAX_READ = 8 * 1024 * 1024
RECAP_AGE_SECONDS = 15 * 60
RECOVER_AFTER_SECONDS = 5 * 60
ROW_AFTER_SECONDS = 30 * 60
LIMIT_SECONDS = 180
LOCK_WAIT_SECONDS = 1
MAX_TRIES = 4
MAX_STARTS = 2
PROMPT_CUT = 300
OPERATOR_SEAT = "main-lead@hq"
OWNER_SEAT = "openrig-team-owner@workflow-engine"
MARKER_DIR = None
REASON = "context-120k"
SOURCE = "seat-handover"
SIZE_FIELDS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)

NOTICE = (
    "This session has reached 120K tokens, so OpenRig will hand the seat to a fresh "
    "session when this turn ends. Finish only the step you are on. Then write a recap "
    "for your successor: what is done, what is in progress, the exact next step, the "
    "decisions and why, open rows and limits still in force, every question still "
    "waiting for a person's answer, word for word, the files to read, and any monitor, "
    "scheduled wakeup or cron you have set, with its full prompt, because those end "
    "with this session. Your successor starts with an empty context, so don't pass on "
    "this limit. Save the recap in your scratch folder and run `rig context "
    "recap-write --file <path>`. Then end your turn. Do not start another step."
)
HOLD = (
    "The seat is over 120K tokens and has no recap written since the notice, or an old "
    "one. Write it with `rig context recap-write --file <path>`, then end your turn."
)
FOLLOW_UP = (
    "You took over this seat because its session reached 120K tokens. The rows your "
    "predecessor had claimed went back to pending, so claim them again. Then carry on "
    "with the next step in your recap now, without waiting to be asked."
)
SCHEDULED = (
    " These scheduled prompts ended with your predecessor's session. Create again the "
    "ones still needed: "
)
CUT_SENTENCE = (
    " A prompt ending in [cut] is shortened here. Take its full text from the recap, "
    "and don't create it again from the shortened text."
)


def now():
    return time.time()


# Shared by the hook and the pass


def marker_dir():
    if MARKER_DIR:
        return MARKER_DIR
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, SOURCE)


def marker_path(seat, session_id):
    kept = "@._-"
    name = "".join(
        char if (char.isascii() and char.isalnum()) or char in kept else "_"
        for char in f"{seat}.{session_id}"
    )
    return os.path.join(marker_dir(), name + ".json")


def read_marker(path):
    """The marker at ``path``, or None when there is no file."""
    try:
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)
    except FileNotFoundError:
        return None


def lock_marker(path):
    """Take one marker's lock. Closing what this returns releases it.

    Raises BlockingIOError when another process has held it for
    LOCK_WAIT_SECONDS. The lock is a file of its own that is never removed, so
    replacing or removing the marker can't leave two processes holding
    different locks.
    """
    import fcntl

    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        os.makedirs(folder, mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
    lock = open(f"{path}.lock", "a")
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            if time.monotonic() >= deadline:
                lock.close()
                raise
            time.sleep(0.01)


def write_marker(path, marker):
    """Replace the marker in one step. The caller holds its lock."""
    temporary = f"{path}.{os.getpid()}.tmp"
    with open(temporary, "w", encoding="utf-8") as stream:
        json.dump(marker, stream)
    os.replace(temporary, path)


def recap_time(seat):
    """When the seat's recap was written, or None when it has none."""
    home = os.environ.get("OPENRIG_HOME") or os.path.expanduser("~/.openrig")
    name, _, rig = seat.rpartition("@")
    path = os.path.join(home, "topology", "rigs", rig, "seats", name, "RECAP.md")
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def entries_from_end(path):
    """The transcript's lines, newest first, reading no more than MAX_READ bytes.

    A line that is cut off, or isn't a JSON object, is skipped.
    """
    with open(path, "rb", buffering=0) as stream:
        size = stream.seek(0, os.SEEK_END)
        done = 0
        piece = FIRST_PIECE
        tail = b""
        while done < min(size, MAX_READ):
            length = min(piece, size - done, MAX_READ - done)
            done += length
            stream.seek(size - done)
            lines = (stream.read(length) + tail).split(b"\n")
            # The first line of a piece may have begun before it.
            tail = lines.pop(0) if done < size else b""
            for line in reversed(lines):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    yield entry
            piece *= 2


# The hook


def context_size(path):
    """The tokens in the last main answer that used any, or None."""
    for entry in entries_from_end(path):
        if entry.get("type") != "assistant" or entry.get("isSidechain"):
            continue
        usage = (entry.get("message") or {}).get("usage") or {}
        size = sum(usage.get(field) or 0 for field in SIZE_FIELDS)
        if size:
            return size
    return None


def answer_hook(seat, event):
    """What the hook prints for one event, or None."""
    name = event["hook_event_name"]
    if name not in ("PostToolUse", "Stop") or "agent_id" in event:
        return None
    size = context_size(event["transcript_path"])
    if size is None:
        return None
    path = marker_path(seat, event["session_id"])
    if size < TOKEN_LIMIT and not os.path.exists(path):
        return None
    # The recap is looked at before the lock is taken, so that nothing slow
    # happens while it is held.
    written = recap_time(seat) if name == "Stop" else None
    with lock_marker(path):
        return change_marker(path, seat, event, size, written)


def change_marker(path, seat, event, size, written):
    """The hook's part under the marker's lock: what it prints, or None."""
    marker = read_marker(path)
    if marker is not None and marker["phase"] == "started":
        return None
    if size < TOKEN_LIMIT:
        if marker is not None:
            os.remove(path)
        return None
    fresh_marker = marker is None
    if fresh_marker:
        marker = {
            "seat": seat,
            "session_id": event["session_id"],
            "transcript_path": event["transcript_path"],
            "size": size,
            "noticed_at": now(),
            "phase": "noticed",
            "held": False,
        }
    elif marker["phase"] == "given_up":
        return None

    if event["hook_event_name"] == "PostToolUse":
        if fresh_marker:
            write_marker(path, marker)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": NOTICE,
                }
            }
        if marker.pop("turn_ended_at", None) is not None:
            write_marker(path, marker)
        return None

    ended = now()
    if fresh_marker:
        reason = NOTICE
    else:
        fresh = (
            written is not None
            and written > marker["noticed_at"]
            and ended - written <= RECAP_AGE_SECONDS
        )
        # A turn already continued by a hold is held again only if this
        # marker has never held it.
        again = event.get("stop_hook_active") and marker["held"]
        reason = None if fresh or again else HOLD
    if reason:
        marker["held"] = True
        marker.pop("turn_ended_at", None)
        write_marker(path, marker)
        return {"decision": "block", "reason": reason}
    marker["turn_ended_at"] = ended
    marker["session_crons"] = event.get("session_crons") or []
    write_marker(path, marker)
    return None


def notice():
    try:
        seat = os.environ.get("OPENRIG_SESSION_NAME")
        if seat and os.environ.get("CLAUDE_CODE_ENTRYPOINT", "cli") == "cli":
            output = answer_hook(seat, json.load(sys.stdin))
            if output:
                print(json.dumps(output))
    except Exception:
        # A fault here must never block the seat.
        pass
    return 0


# The pass


def rig(*args):
    """Run one rig command. None means it didn't finish within the limit."""
    import subprocess

    try:
        return subprocess.run(
            ["rig", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=LIMIT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None


def rig_json(*args):
    """A read command's JSON answer, or None when it failed."""
    result = rig(*args)
    if result is None or result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def seat_list():
    """Every seat OpenRig knows, by session name, or None when it can't say."""
    nodes = rig_json("ps", "--nodes", "-A", "--json", "--full")
    if not isinstance(nodes, list):
        return None
    return {node.get("canonicalSessionName"): node for node in nodes}


def not_ready(node, session_id):
    """Why the seat list rules a handover out, or None."""
    if node.get("runtime") != "claude-code":
        return "its runtime isn't claude-code"
    if node.get("resumeToken") != session_id:
        return "it runs another session"
    if node.get("sessionStatus") != "running":
        return "it isn't running"
    if node.get("startupStatus") != "ready":
        return "its startup isn't ready"
    activity = node.get("activityState") or {}
    if activity.get("activity") != "idle-at-prompt":
        return "it isn't idle at its prompt"
    needs = activity.get("needsInput") or {}
    if needs.get("count") != 0:
        return "it needs input"
    if "arbitratedNeedsInput" not in node or node["arbitratedNeedsInput"] is True:
        return "it needs input"
    return None


def switch_open(status):
    switch = status.get("runtimeSwitch")
    if switch is None:
        return False
    return not (
        switch.get("phase") in ("finished", "abandoned")
        and "attention" in switch
        and switch["attention"] is None
    )


def alive(pid):
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def session_statuses(home, session_id):
    """The status in each session file of this session with a live process."""
    folder = os.path.join(home or os.path.expanduser("~/.claude"), "sessions")
    statuses = []
    try:
        names = os.listdir(folder)
    except OSError:
        return statuses
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as stream:
                data = json.load(stream)
            if data["sessionId"] != session_id or not alive(int(data["pid"])):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        statuses.append(data.get("status"))
    return statuses


def message_after(path, ended):
    """True when the transcript shows a later message, or shows none at all."""
    from datetime import datetime

    try:
        for entry in entries_from_end(path):
            if entry.get("type") in ("user", "assistant") and not entry.get(
                "isSidechain"
            ):
                written = datetime.fromisoformat(entry["timestamp"]).timestamp()
                return written > ended
    except OSError:
        return True
    return True


def input_box_reason(seat):
    """Why the seat's input box rules a handover out, or None.

    The text in the box is never returned, printed or stored.
    """
    unreadable = "its input box can't be read"
    for extra in ((), ("--readable",)):
        answer = rig_json("capture", seat, *extra, "--json")
        box = answer.get("inputBox") if isinstance(answer, dict) else None
        if not isinstance(box, dict):
            return unreadable
        status = box.get("status")
        if status == "empty" or (
            status == "likely-suggestion" and box.get("confidence") == "high"
        ):
            return None
        if status in ("typed", "typed-with-suggestion", "text", "likely-suggestion"):
            return "unsent text in its input box"
        if status not in ("unknown", "no-input-box"):
            break
    return unreadable


def check(marker, node):
    """Whether a marked seat may be handed over: (reason it may not, generation)."""
    seat, session_id = marker["seat"], marker["session_id"]
    reason = not_ready(node, session_id)
    if reason:
        return reason, None
    home = rig_json("seat", "runtime-home", seat, "--json")
    if (
        not isinstance(home, dict)
        or "home" not in home
        or not home.get("occupantGeneration")
    ):
        return "its runtime home can't be read", None
    status = rig_json("seat", "status", seat, "--json")
    if not isinstance(status, dict):
        return "its status can't be read", None
    if switch_open(status):
        return "a runtime switch is open", None
    nodes = seat_list()
    if nodes is None or seat not in nodes:
        return "the seat list can't be read again", None
    reason = not_ready(nodes[seat], session_id)
    if reason:
        return reason, None
    statuses = session_statuses(home["home"], session_id)
    if len(statuses) != 1:
        return f"it has {len(statuses)} live session files, not one", None
    if statuses[0] != "idle":
        return f"its session file says {statuses[0]}, not idle", None
    ended = marker.get("turn_ended_at")
    if ended is None:
        return "its turn hasn't ended since the notice", None
    written = recap_time(seat)
    if written is None or written <= marker["noticed_at"]:
        return "it has no recap written since the notice", None
    if written > ended:
        return "its recap is newer than its turn's end", None
    if ended - written > RECAP_AGE_SECONDS:
        return "its recap was old when its turn ended", None
    if message_after(marker["transcript_path"], ended):
        return "its transcript shows a later turn, or can't be read", None
    return input_box_reason(seat), home["occupantGeneration"]


def rig_answer(result):
    """What a handover or a recovery answered, or None when it didn't finish."""
    if result is None:
        return None
    try:
        data = json.loads(result.stdout)
        return {
            "ok": result.returncode == 0 and data.get("ok") is True,
            "code": data.get("code"),
            "noEffect": data.get("noEffect") is True,
        }
    except (ValueError, AttributeError):
        return {"ok": False, "code": "unreadable_answer", "noEffect": False}


def follow_up(marker):
    crons = marker.get("session_crons") or []
    if not crons:
        return FOLLOW_UP
    listed = []
    cut = False
    for cron in crons:
        prompt = str(cron.get("prompt", ""))
        if len(prompt) > PROMPT_CUT:
            prompt = prompt[:PROMPT_CUT] + "[cut]"
            cut = True
        listed.append({"schedule": cron.get("schedule"), "prompt": prompt})
    line = FOLLOW_UP + SCHEDULED + json.dumps(listed, ensure_ascii=False)
    return line + CUT_SENTENCE if cut else line


def update_marker(path, seen, **changes):
    """Set the pass's own fields on the marker as it is now.

    None means the marker ``seen`` was read from is gone, and nothing is
    written.
    """
    with lock_marker(path):
        marker = load(path)
        if marker is None or marker["noticed_at"] != seen["noticed_at"]:
            return None
        marker.update(changes)
        write_marker(path, marker)
    return marker


def remove_marker(path):
    with lock_marker(path):
        if os.path.exists(path):
            os.remove(path)


def send_follow_up(path, marker):
    marker = update_marker(path, marker, line_tries=marker.get("line_tries", 0) + 1)
    if marker is None:
        return
    result = rig("send", "--verify", marker["seat"], follow_up(marker))
    # A printed verification line means the text reached the pane.
    if result is not None and "Verified:" in result.stdout + result.stderr:
        remove_marker(path)
        return
    print(f"{marker['seat']}: the follow-up line wasn't sent")
    if marker["line_tries"] >= MAX_TRIES:
        give_up(path, marker, "the follow-up line couldn't be sent")


def give_up(path, marker, reason):
    update_marker(path, marker, phase="given_up", reason=reason)
    print(f"{marker['seat']}: given up, {reason}")


def next_step(marker, node):
    """What a started handover needs now: wait, send or recover."""
    token = node.get("resumeToken")
    if not token:
        return "wait"
    if token != marker["session_id"]:
        return "send" if node.get("startupStatus") == "ready" else "wait"
    answer = marker.get("answer")
    failed = answer is not None and not answer["ok"]
    if failed or now() - marker["started_at"] >= RECOVER_AFTER_SECONDS:
        return "recover"
    return "wait"


def recover(path, marker):
    seat = marker["seat"]
    if marker.get("recover_tries", 0) >= MAX_TRIES:
        give_up(path, marker, "every recovery try failed")
        return
    marker = update_marker(
        path, marker, recover_tries=marker.get("recover_tries", 0) + 1
    )
    if marker is None:
        return
    answer = rig_answer(
        rig("seat", "handover", seat, "--recover", "--reason", REASON, "--json")
    )
    if answer is not None:
        marker = update_marker(path, marker, answer=answer)
        if marker is None:
            return
    if answer is not None and answer["code"] == "no_handover_to_recover":
        home = rig_json("seat", "runtime-home", seat, "--json")
        if not isinstance(home, dict) or "home" not in home:
            print(f"{seat}: its runtime home can't be read")
        elif (
            session_statuses(home["home"], marker["session_id"])
            and marker["starts"] < MAX_STARTS
        ):
            update_marker(path, marker, phase="noticed")
        else:
            give_up(path, marker, "the handover left nothing to recover")
        return
    nodes = seat_list()
    node = (nodes or {}).get(seat)
    if node is not None and next_step(marker, node) == "send":
        send_follow_up(path, marker)
    elif (answer is None or not answer["ok"]) and marker["recover_tries"] >= MAX_TRIES:
        give_up(path, marker, "every recovery try failed")


def hand_over(path, checked, generation):
    seat = checked["seat"]
    with lock_marker(path):
        # A handover starts only from the state that was checked.
        if load(path) != checked:
            print(f"left {seat}: its marker changed during the checks")
            return
        marker = dict(
            checked,
            phase="started",
            started_at=now(),
            starts=checked.get("starts", 0) + 1,
            answer=None,
        )
        # An unrecorded handover is never started: this write raises instead.
        write_marker(path, marker)
    answer = rig_answer(
        rig(
            "seat",
            "handover",
            seat,
            "--source",
            "rebuild",
            "--reason",
            REASON,
            "--operator",
            SOURCE,
            "--expect-occupant",
            generation,
            "--json",
        )
    )
    if answer is not None and answer["noEffect"]:
        reason = f"the handover was refused: {answer['code']}"
        update_marker(
            path,
            marker,
            answer=answer,
            phase="noticed",
            starts=marker["starts"] - 1,
            reason=reason,
        )
        print(f"left {seat}: {reason}")
        return
    marker = update_marker(path, marker, answer=answer)
    if marker is None:
        return
    print(f"{seat}: handover started")
    nodes = seat_list()
    node = (nodes or {}).get(seat)
    if node is not None and next_step(marker, node) == "send":
        send_follow_up(path, marker)


def report(path, marker, node):
    """Put one row on the queue about a seat that has been waiting too long."""
    import tempfile

    if marker.get("row_sent"):
        return
    age = now() - marker["noticed_at"]
    if marker["phase"] != "given_up":
        if age < ROW_AFTER_SECONDS:
            return
        if marker["phase"] == "noticed" and node.get("sessionStatus") != "running":
            return
    seat = marker["seat"]
    reason = marker.get("reason") or "none recorded"
    body = (
        f"The seat {seat} reached {marker['size']} tokens and was told to hand over "
        f"{int(age // 60)} minutes ago, and it hasn't finished.\n\n"
        f"State: {marker['phase']}\n"
        f"Last reason: {reason}\n"
        f"Last answer: {json.dumps(marker.get('answer'))}\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as stream:
        stream.write(body)
        stream.flush()
        result = rig(
            "queue",
            "create",
            "--source",
            SOURCE,
            "--destination",
            OWNER_SEAT if seat == OPERATOR_SEAT else OPERATOR_SEAT,
            "--summary",
            f"{seat} is over its context limit and wasn't handed over",
            "--tags",
            SOURCE,
            "--body-file",
            stream.name,
        )
    if result is None or result.returncode != 0:
        print(f"{seat}: the row couldn't be created")
        return
    update_marker(path, marker, row_sent=True)


def stale(marker, node):
    """Why the marker no longer describes anything, or None."""
    if node is None:
        return "the seat is gone"
    token = node.get("resumeToken")
    if marker["phase"] != "started" and token and token != marker["session_id"]:
        return "its session was replaced"
    return None


def load(path):
    """A marker the pass can use, or None when the file isn't one."""
    try:
        marker = read_marker(path)
    except ValueError:
        return None
    needed = ("seat", "session_id", "transcript_path", "size", "noticed_at")
    if not isinstance(marker, dict) or not all(key in marker for key in needed):
        return None
    if marker.get("phase") not in ("noticed", "started", "given_up"):
        return None
    return marker


def tend(path, nodes, dry_run):
    """Do, or in a dry run say, what one marker needs."""
    marker = load(path)
    if marker is None:
        print(f"{os.path.basename(path)}: not a marker")
        if not dry_run:
            remove_marker(path)
        return
    seat = marker["seat"]
    node = nodes.get(seat)
    gone = stale(marker, node)
    if gone:
        if dry_run:
            print(f"{seat}: would remove its marker, {gone}")
        else:
            remove_marker(path)
        return
    phase = marker["phase"]
    if phase == "started":
        step = next_step(marker, node)
        if dry_run:
            print(f"{seat}: handover started, would {step}")
            return
        if step == "send":
            send_follow_up(path, marker)
        elif step == "recover":
            recover(path, marker)
    elif phase == "noticed":
        reason, generation = check(marker, node)
        if dry_run:
            print(f"left {seat}: {reason}" if reason else f"would hand over {seat}")
            return
        if reason:
            print(f"left {seat}: {reason}")
            update_marker(path, marker, reason=reason)
        else:
            hand_over(path, marker, generation)
    elif dry_run:
        print(f"{seat}: given up")
    if dry_run:
        return
    marker = load(path)
    if marker is not None:
        report(path, marker, node)


def run_pass(dry_run):
    import fcntl

    folder = marker_dir()
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".json"))
    except FileNotFoundError:
        return 0
    if not names:
        return 0
    if dry_run:
        # A dry run changes nothing, so it takes no lock file.
        return tend_all(folder, names, dry_run)
    with open(os.path.join(folder, "lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        return tend_all(folder, names, dry_run)


def tend_all(folder, names, dry_run):
    nodes = seat_list()
    if nodes is None:
        print("rig ps failed; nothing changed", file=sys.stderr)
        return 1
    for name in names:
        try:
            tend(os.path.join(folder, name), nodes, dry_run)
        except Exception as error:
            print(f"{name}: {type(error).__name__}: {error}")
    return 0


def _inside_dev():
    try:
        with open("/run/.containerenv", encoding="utf-8") as stream:
            return 'name="dev"' in stream.read()
    except OSError:
        return False


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["notice"]:
        return notice()
    import argparse

    parser = argparse.ArgumentParser(prog=SOURCE, description="Hand full seats over.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("notice", help="answer a Claude Code hook")
    one_pass = commands.add_parser("pass", help="hand over the seats that are ready")
    one_pass.add_argument("--dry-run", action="store_true", help="change nothing")
    options = parser.parse_args(argv)
    if not _inside_dev():
        import subprocess

        command = [
            "distrobox",
            "enter",
            "dev",
            "--",
            "env",
            f"PATH={os.environ['PATH']}",
            os.path.realpath(__file__),
            *argv,
        ]
        return subprocess.run(command, check=False).returncode
    return run_pass(options.dry_run)


if __name__ == "__main__":
    sys.exit(main())
