"""The seat handover notice hook and pass."""

from datetime import datetime, timezone
import fcntl
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading
import time

import pytest

from tools import seat_handover


NOW = 1_800_000_000.0
SEAT = "builder@demo"
SID = "session-old"
NEW_SID = "session-new"
GENERATION = "generation-1"
OPERATOR = "main-lead@hq"
OWNER = "openrig-team-owner@workflow-engine"

NOTICE = (
    "This session has reached 600K tokens, so OpenRig will hand the seat to a fresh "
    "session when this turn ends. Finish only the step you are on. OpenRig waits for a "
    "background task that is still running, so stop one that only waits or that can "
    "safely be started again, and say in the recap how to start it. Then write a recap "
    "for your successor: what is done, what is in progress, the exact next step, the "
    "decisions and why, open rows and limits still in force, every question still "
    "waiting for a person's answer, word for word, and any monitor, "
    "scheduled wakeup or cron you have set, with its full prompt, because those end "
    "with this session. For the exact next step only, name what your successor must "
    "read: each file with the heading or the lines it needs and one sentence on what "
    "is there. Write a fact that fits in one sentence into the recap itself, with its "
    "source. Your successor starts with an empty context, so don't pass on "
    "this limit. Save the recap in your scratch folder and run `rig context "
    "recap-write --file <path>`. Then end your turn. Do not start another step."
)
HOLD = (
    "The seat is over 600K tokens and has no recap written since the notice, or an old "
    "one. Write it with `rig context recap-write --file <path>`, then end your turn."
)
FOLLOW_UP = (
    "You took over this seat because its session reached 600K tokens. The rows your "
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

CARRY_ON = (
    "OpenRig isn't replacing this session after all, so the notice to stop at 600K "
    "tokens no longer applies. If you stopped only because of that notice, carry on "
    "with your next step now. Otherwise end your turn."
)

FAKE_SYSTEMCTL = """#!{python}
import json, sys, time
from pathlib import Path

root = Path({root!r})
with (root / "systemctl.jsonl").open("a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
answer = json.loads((root / "timer.json").read_text())
time.sleep(answer.get("sleep", 0))
sys.stdout.write(answer["out"] + "\\n")
sys.stderr.write(answer.get("err", ""))
sys.exit(answer["exit"])
"""

FAKE_RIG = """#!{python}
import json, sys, time
from pathlib import Path

root = Path({root!r})
args = sys.argv[1:]
world = json.loads((root / "world.json").read_text())


def key():
    if args[:1] == ["ps"]:
        return "ps"
    if args[:2] == ["seat", "runtime-home"]:
        return "runtime-home " + args[2]
    if args[:2] == ["seat", "status"]:
        return "status " + args[2]
    if args[:2] == ["seat", "handover"]:
        return ("recover " if "--recover" in args else "handover ") + args[2]
    if args[:1] == ["capture"]:
        return ("readable " if "--readable" in args else "capture ") + args[1]
    if args[:1] == ["send"]:
        return "send"
    if args[:2] == ["queue", "create"]:
        return "queue"
    return "unknown"


call = {{"args": args}}
if "--body-file" in args:
    call["body"] = Path(args[args.index("--body-file") + 1]).read_text()
if key().startswith("handover "):
    call["markers"] = [
        json.loads(p.read_text()) for p in sorted((root / "run/seat-handover").glob("*.json"))
    ]
with (root / "calls.jsonl").open("a") as stream:
    stream.write(json.dumps(call) + "\\n")
never_replaced = [{{"out": {{"handover_at": None}}}}]
missing = never_replaced if key().startswith("status ") else [{{"exit": 9}}]
queue = world["answers"].get(key(), missing)
answer = queue.pop(0) if len(queue) > 1 else queue[0]
world["answers"].update(answer.get("set", {{}}))
(root / "world.json").write_text(json.dumps(world))
time.sleep(answer.get("sleep", 0))
if call["args"][:1] == ["ps"]:
    with (root / "stdin").open("a") as stream:
        stream.write(sys.stdin.read())
out = answer.get("out", "")
sys.stdout.write(out if isinstance(out, str) else json.dumps(out))
sys.stderr.write(answer.get("err", ""))
sys.exit(answer.get("exit", 0))
"""


def stamp(when):
    moment = datetime.fromtimestamp(when, timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def assistant(total, *, side=False, model="claude-sonnet-5-6", when=NOW - 400):
    """An answer line whose four usage numbers differ and add up to ``total``."""
    parts = (0, 0, 0, 0)
    if total:
        parts = (2, total - 2 - 1000 - 175, 1000, 175)
    usage = dict(
        zip(
            (
                "input_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
                "output_tokens",
            ),
            parts,
        )
    )
    return {
        "parentUuid": "p",
        "isSidechain": side,
        "message": {
            "model": model,
            "id": "msg",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "text", "text": "é€"}],
            "usage": usage,
        },
        "type": "assistant",
        "uuid": "u",
        "timestamp": stamp(when),
    }


def user(text="x", *, side=False, when=NOW - 400):
    return {
        "parentUuid": "p",
        "isSidechain": side,
        "type": "user",
        "message": {"role": "user", "content": text},
        "uuid": "u",
        "timestamp": stamp(when),
    }


def encode(entry):
    return (json.dumps(entry, ensure_ascii=False) + "\n").encode()


class World:
    def __init__(self, tmp_path, monkeypatch, capsys):
        self.root = tmp_path
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        self.home = tmp_path / "home"
        self.runtime = tmp_path / "run"
        self.markers = self.runtime / "seat-handover"
        self.transcript = tmp_path / "transcript.jsonl"
        bin_dir = tmp_path / "bin"
        for folder in (self.home, self.runtime, bin_dir):
            folder.mkdir()
        fake = bin_dir / "rig"
        fake.write_text(FAKE_RIG.format(python=sys.executable, root=str(tmp_path)))
        fake.chmod(0o755)
        ctl = bin_dir / "systemctl"
        ctl.write_text(FAKE_SYSTEMCTL.format(python=sys.executable, root=str(tmp_path)))
        ctl.chmod(0o755)
        self.timer()
        for log in ("calls.jsonl", "systemctl.jsonl"):
            (tmp_path / log).touch()
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(self.runtime))
        monkeypatch.delenv("OPENRIG_HOME", raising=False)
        monkeypatch.setenv("OPENRIG_SESSION_NAME", SEAT)
        monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
        monkeypatch.setattr(seat_handover, "now", lambda: NOW)
        monkeypatch.setattr(seat_handover, "_inside_dev", lambda: True)
        self.answers = {}
        self.save()

    # the fake systemctl

    def timer(self, out="active", code=0, **more):
        (self.root / "timer.json").write_text(
            json.dumps({"out": out, "exit": code, **more})
        )

    def timer_calls(self):
        path = self.root / "systemctl.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    # the fake rig

    def save(self):
        (self.root / "world.json").write_text(json.dumps({"answers": self.answers}))

    def calls(self):
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def args(self, *prefix):
        return [
            c["args"] for c in self.calls() if c["args"][: len(prefix)] == list(prefix)
        ]

    def forget_calls(self):
        (self.root / "calls.jsonl").unlink(missing_ok=True)

    def handovers(self):
        return [a for a in self.args("seat", "handover") if "--recover" not in a]

    def recoveries(self):
        return [a for a in self.args("seat", "handover") if "--recover" in a]

    def sends(self):
        return self.args("send")

    def rows(self):
        return [c for c in self.calls() if c["args"][:2] == ["queue", "create"]]

    def during(self, prefix, action):
        """Run ``action`` once, inside the first rig call that starts ``prefix``."""
        real = seat_handover.rig
        ran = []

        def rig(*args):
            result = real(*args)
            if not ran and args[: len(prefix)] == prefix:
                ran.append(True)
                action()
            return result

        self.monkeypatch.setattr(seat_handover, "rig", rig)
        return ran

    # the notice

    def write_transcript(self, *entries):
        self.transcript.write_bytes(b"".join(encode(e) for e in entries))

    def hook(self, event="PostToolUse", size=None, sid=SID, **extra):
        if size is not None:
            self.write_transcript(user(), assistant(size))
        payload = {
            "session_id": sid,
            "transcript_path": str(self.transcript),
            "cwd": str(self.root),
            "hook_event_name": event,
            **extra,
        }
        return self.feed(json.dumps(payload))

    def stop(self, **extra):
        extra.setdefault("stop_hook_active", False)
        extra.setdefault("session_crons", [])
        return self.hook("Stop", **extra)

    def feed(self, text):
        self.monkeypatch.setattr(sys, "stdin", io.StringIO(text))
        self.capsys.readouterr()
        code = seat_handover.main(["notice"])
        out, err = self.capsys.readouterr()
        assert (code, err) == (0, "")
        return out

    # markers and recaps

    def marker_path(self, seat=SEAT, sid=SID):
        return self.markers / f"{seat}.{sid}.json"

    def marker(self, seat=SEAT, sid=SID):
        return json.loads(self.marker_path(seat, sid).read_text())

    def put_marker(self, seat=SEAT, sid=SID, **fields):
        self.markers.mkdir(mode=0o700, exist_ok=True)
        data = {
            "seat": seat,
            "session_id": sid,
            "transcript_path": str(self.transcript),
            "size": 601_000,
            "noticed_at": NOW - 300,
            "phase": "noticed",
            "held": False,
            **fields,
        }
        self.marker_path(seat, sid).write_text(json.dumps(data))

    def recap(self, when, seat=SEAT, home=None):
        name, _, rig = seat.partition("@")
        home = home or self.home / ".openrig"
        path = home / "topology" / "rigs" / rig / "seats" / name / "RECAP.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("recap")
        os.utime(path, (when, when))
        return path

    # the pass

    def session_file(self, status="idle", pid=None, sid=SID, home=None, text=None):
        folder = (home or self.home / ".claude") / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        pid = pid or os.getpid()
        path = folder / f"{pid}.json"
        path.write_text(
            text
            if text is not None
            else json.dumps({"pid": pid, "sessionId": sid, "status": status})
        )
        return path

    def node(self, seat=SEAT, **changes):
        node = {
            "canonicalSessionName": seat,
            "runtime": "claude-code",
            "sessionStatus": "running",
            "startupStatus": "ready",
            "resumeToken": SID,
            "activityState": {
                "activity": "idle-at-prompt",
                "display": "idle",
                "needsInput": {"count": 0, "reason": None},
            },
            "arbitratedNeedsInput": False,
            "handoverAt": None,
        }
        node.update(changes)
        return node

    def ps(self, *lists):
        self.answers["ps"] = [{"out": nodes} for nodes in lists]
        self.save()

    def good(self, seat=SEAT, sid=SID, after=None, **marker):
        """A marked seat that meets every condition for a handover."""
        self.write_transcript(user(when=NOW - 500), assistant(601_000, when=NOW - 60.1))
        self.put_marker(
            seat,
            sid,
            **{"turn_ended_at": NOW - 60, "session_crons": [], **marker},
        )
        self.recap(NOW - 120, seat=seat)
        if not (self.home / ".claude" / "sessions" / f"{os.getpid()}.json").exists():
            self.session_file(sid=sid)
        new = [self.node(seat, resumeToken=NEW_SID)]
        self.answers.update(
            {
                "ps": [{"out": [self.node(seat, resumeToken=sid)]}],
                f"runtime-home {seat}": [
                    {
                        "out": {
                            "ok": True,
                            "runtime": "claude-code",
                            "home": None,
                            "occupantGeneration": GENERATION,
                        }
                    }
                ],
                f"status {seat}": [
                    {"out": {"logical_id": "x", "handover_at": None}}
                ],
                f"capture {seat}": [
                    {"out": {"inputBox": {"status": "empty", "confidence": "high"}}}
                ],
                f"handover {seat}": [
                    {"out": {"ok": True}, "set": {"ps": after or [{"out": new}]}}
                ],
                "send": [{"out": "Sent.\nVerified: yes\n"}],
                "queue": [{"out": "qitem-1"}],
            }
        )
        self.save()

    def run(self, *extra):
        self.capsys.readouterr()
        code = seat_handover.main(["pass", *extra])
        out, _ = self.capsys.readouterr()
        return code, out

    def passes(self):
        code, out = self.run()
        assert code == 0
        return out


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    return World(tmp_path, monkeypatch, capsys)


def noticed(out):
    return json.loads(out) == {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": NOTICE,
        }
    }


def held(out, reason=HOLD):
    return json.loads(out) == {"decision": "block", "reason": reason}


# Notice


def test_the_notice_does_not_ask_for_whole_files():
    assert "the files to read" not in seat_handover.NOTICE


def test_notice_is_given_at_the_limit_with_the_marker(world):
    assert world.hook(size=599_999) == ""
    assert not world.markers.exists()

    assert noticed(world.hook(size=600_000))
    marker = world.marker()
    assert (marker["seat"], marker["session_id"]) == (SEAT, SID)
    assert (marker["size"], marker["noticed_at"]) == (600_000, NOW)
    assert marker["phase"] == "noticed"
    assert marker["transcript_path"] == str(world.transcript)
    assert world.markers.stat().st_mode & 0o777 == 0o700


def test_a_second_tool_call_is_silent_and_drops_the_recorded_turn_end(world):
    world.put_marker(turn_ended_at=NOW - 10, session_crons=[], held=True)
    before = world.marker()

    assert world.hook(size=605_000) == ""

    del before["turn_ended_at"]
    assert world.marker() == before


def test_a_smaller_context_removes_the_marker_for_a_later_notice(world):
    assert noticed(world.hook(size=600_000))
    assert world.hook(size=40_000) == ""
    assert not world.marker_path().exists()
    assert noticed(world.hook(size=600_000))


def test_a_busy_seat_crosses_600k_and_is_handed_over_once(world):
    world.good(turn_ended_at=None)
    world.marker_path().unlink()
    assert world.hook(size=599_999) == ""
    assert noticed(world.hook(size=601_000))
    world.recap(NOW + 10)
    at(world, NOW + 20)
    assert world.stop(size=602_000) == ""
    world.write_transcript(user(when=NOW - 500), assistant(602_000, when=NOW - 60))
    at(world, NOW + 30)

    world.passes()
    world.passes()

    (handover,) = world.handovers()
    assert handover[handover.index("--reason") + 1] == "context-600k"
    assert world.sends() == [["send", "--verify", SEAT, FOLLOW_UP]]


def test_a_130k_marker_left_by_the_old_copy_is_removed(world):
    world.put_marker(size=121_000)

    assert world.hook(size=130_000) == ""
    assert not world.marker_path().exists()


@pytest.mark.parametrize(
    "environment, extra, event",
    [
        ({"OPENRIG_SESSION_NAME": None}, {}, "PostToolUse"),
        ({"OPENRIG_SESSION_NAME": ""}, {}, "PostToolUse"),
        ({}, {"agent_id": "a1"}, "PostToolUse"),
        ({"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}, {}, "PostToolUse"),
        ({}, {}, "PreToolUse"),
    ],
)
def test_sessions_and_events_that_get_no_notice(world, environment, extra, event):
    for name, value in environment.items():
        if value is None:
            world.monkeypatch.delenv(name)
        else:
            world.monkeypatch.setenv(name, value)

    assert world.hook(event, size=610_000, **extra) == ""
    assert not world.markers.exists()

    world.monkeypatch.setenv("OPENRIG_SESSION_NAME", SEAT)
    world.monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    assert noticed(world.hook(size=610_000))


def test_the_terminal_entrypoint_gets_the_notice(world):
    world.monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    assert noticed(world.hook(size=610_000))


@pytest.mark.parametrize("event", ["PostToolUse", "Stop"])
@pytest.mark.parametrize(
    "fault",
    ["not json", "not an object", "no transcript", "empty", "folder", "no markers"],
)
def test_the_hook_says_nothing_when_something_is_wrong(world, event, fault):
    world.write_transcript(assistant(610_000))
    good = world.transcript.read_bytes()
    payload = {
        "session_id": SID,
        "transcript_path": str(world.transcript),
        "hook_event_name": event,
    }
    text = json.dumps(payload)
    if fault == "not json":
        text = "{"
    elif fault == "not an object":
        text = "[1]"
    elif fault == "no transcript":
        world.transcript.unlink()
    elif fault == "empty":
        world.transcript.write_bytes(b"")
    elif fault == "folder":
        payload["transcript_path"] = str(world.root)
        text = json.dumps(payload)
    else:
        world.markers.write_text("a file where the folder belongs")

    assert world.feed(text) == ""
    assert not world.marker_path().exists()

    world.markers.unlink(missing_ok=True)
    world.transcript.write_bytes(good)
    assert world.hook(event) != ""


@pytest.mark.parametrize("size, expected", [(601_000, True), (90_000, False)])
def test_the_size_is_the_last_main_answer(world, size, expected):
    world.write_transcript(
        assistant(size),
        assistant(630_000, side=True),
        assistant(0, model="<synthetic>"),
        user("tool result"),
    )

    assert bool(world.hook()) is expected


def test_the_last_answer_is_found_behind_a_large_tool_result(world):
    world.write_transcript(assistant(601_000), user("x" * 1_000_000))
    assert noticed(world.hook())


def test_an_answer_too_far_back_is_not_looked_for(world):
    world.write_transcript(assistant(601_000), user("x" * 9_000_000))
    assert world.hook() == ""


def bytes_read():
    for line in Path("/proc/self/io").read_text().splitlines():
        if line.startswith("rchar:"):
            return int(line.split()[1])
    raise AssertionError("no rchar")


def test_a_large_transcript_is_never_read_whole(world):
    line = encode(user("x" * 100_000))
    with world.transcript.open("wb") as stream:
        for _ in range(500):
            stream.write(line)
    before = bytes_read()

    assert world.hook() == ""

    assert bytes_read() - before < 8 * 1024 * 1024 + 256 * 1024


def test_a_cut_off_last_line_is_skipped(world):
    world.write_transcript(assistant(601_000))
    with world.transcript.open("ab") as stream:
        stream.write(encode(assistant(30_000))[:80])
    assert noticed(world.hook())


@pytest.mark.parametrize("offset", [0, 1, 2, 3, 4])
def test_a_piece_may_begin_inside_a_line_or_a_character(world, offset):
    world.monkeypatch.setattr(seat_handover, "FIRST_PIECE", 1000 + offset)
    world.write_transcript(assistant(601_000), user("€" * 900))
    assert noticed(world.hook())


def test_a_turn_that_ends_over_the_limit_is_held_with_the_notice(world):
    world.write_transcript(assistant(601_000))

    assert held(world.stop(), NOTICE)

    assert world.marker()["held"] is True


@pytest.mark.parametrize("age", [None, 301, 16 * 60])
def test_a_turn_without_a_fresh_recap_is_held(world, age):
    world.write_transcript(assistant(601_000))
    world.put_marker(
        noticed_at=NOW - (300 if age != 16 * 60 else 3600), turn_ended_at=NOW - 30
    )
    if age:
        world.recap(NOW - age)

    assert held(world.stop())
    assert "turn_ended_at" not in world.marker()


def test_a_turn_with_a_fresh_recap_ends(world):
    world.write_transcript(assistant(601_000))
    world.put_marker(noticed_at=NOW - 3600)
    world.recap(NOW - 14 * 60)
    crons = [{"id": "c1", "schedule": "* * * * *", "prompt": "check"}]

    assert world.stop(session_crons=crons) == ""

    marker = world.marker()
    assert marker["turn_ended_at"] == NOW
    assert marker["session_crons"] == crons


@pytest.mark.parametrize(
    "noticed_at, recap, ends",
    [(NOW - 120, NOW - 120, False), (NOW - 3600, NOW - 15 * 60, True)],
)
def test_the_hook_takes_a_recap_up_to_its_limits(world, noticed_at, recap, ends):
    """Written after the notice, and 15 minutes old at most."""
    world.write_transcript(assistant(601_000))
    world.put_marker(noticed_at=noticed_at)
    world.recap(recap)

    out = world.stop()

    assert (out == "") is ends


def test_a_notice_given_after_a_tool_call_still_holds_a_continued_turn(world):
    assert noticed(world.hook(size=601_000))

    assert held(world.stop(stop_hook_active=True))
    assert world.stop(stop_hook_active=True) == ""


def test_a_turn_is_held_once_per_stop_and_again_later(world):
    world.write_transcript(assistant(601_000))
    world.put_marker()

    assert held(world.stop(stop_hook_active=True))
    assert world.stop(stop_hook_active=True) == ""
    assert world.marker()["turn_ended_at"] == NOW
    assert held(world.stop())


def test_a_turn_is_not_held_when_the_hold_cannot_be_recorded(world):
    world.write_transcript(assistant(601_000))
    world.put_marker()
    world.markers.chmod(0o500)
    try:
        assert world.stop() == ""
    finally:
        world.markers.chmod(0o700)
    assert held(world.stop())


@pytest.mark.parametrize("phase", ["noticed", "started", "given_up"])
def test_another_sessions_marker_is_left_alone(world, phase):
    world.put_marker(sid="someone-else", phase=phase)
    other = world.marker_path(sid="someone-else")
    before = other.read_bytes()

    assert noticed(world.hook(size=601_000))
    world.stop()

    assert world.marker()["session_id"] == SID
    assert other.read_bytes() == before


@pytest.mark.parametrize("size", [601_000, 40_000])
def test_a_started_handover_keeps_its_marker(world, size):
    world.put_marker(phase="started")
    before = world.marker_path().read_bytes()
    world.write_transcript(assistant(size))

    assert world.hook() == ""
    assert world.stop() == ""

    assert world.marker_path().read_bytes() == before


def test_a_given_up_marker_is_silent_until_the_context_shrinks(world):
    world.put_marker(phase="given_up")
    world.write_transcript(assistant(601_000))
    assert world.hook() == ""
    assert world.stop() == ""
    assert world.marker()["phase"] == "given_up"

    world.write_transcript(assistant(40_000))
    assert world.hook() == ""
    assert not world.marker_path().exists()


@pytest.mark.parametrize("openrig_home", [None, "", "elsewhere"])
def test_the_recap_is_looked_for_under_openrigs_home(world, openrig_home):
    home = world.home / ".openrig"
    if openrig_home:
        home = world.root / openrig_home
        world.monkeypatch.setenv("OPENRIG_HOME", str(home))
    elif openrig_home == "":
        world.monkeypatch.setenv("OPENRIG_HOME", "")
    world.write_transcript(assistant(601_000))
    world.put_marker()
    world.recap(NOW - 60, home=home)

    assert world.stop() == ""


def test_a_seat_name_cannot_leave_the_marker_folder(world):
    world.monkeypatch.setenv("OPENRIG_SESSION_NAME", "../x@y")
    world.write_transcript(assistant(601_000))
    before = set(world.root.rglob("*"))

    assert noticed(world.hook())

    created = set(world.root.rglob("*")) - before
    name = f".._x@y.{SID}.json"
    assert created == {
        world.markers,
        world.markers / name,
        world.markers / f"{name}.lock",
    }


def test_the_marker_folder_is_found_without_a_runtime_dir(world):
    world.monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert seat_handover.marker_dir() == f"/run/user/{os.getuid()}/seat-handover"
    world.monkeypatch.setenv("XDG_RUNTIME_DIR", "")
    assert seat_handover.marker_dir() == f"/run/user/{os.getuid()}/seat-handover"


# Pass


def test_nothing_marked_means_rig_is_never_called(world):
    assert world.run() == (0, "")
    world.markers.mkdir()
    assert world.run() == (0, "")
    assert world.calls() == []

    world.good()
    world.passes()
    assert world.calls()


def test_a_ready_seat_is_handed_over_and_told_to_carry_on(world):
    world.good()

    world.passes()

    assert [c["args"] for c in world.calls()] == [
        ["ps", "--nodes", "-A", "--json", "--full"],
        ["seat", "runtime-home", SEAT, "--json"],
        ["seat", "status", SEAT, "--json"],
        ["ps", "--nodes", "-A", "--json", "--full"],
        ["capture", SEAT, "--json"],
        [
            "seat",
            "handover",
            SEAT,
            "--source",
            "rebuild",
            "--reason",
            "context-600k",
            "--operator",
            "seat-handover",
            "--expect-occupant",
            GENERATION,
            "--json",
        ],
        ["ps", "--nodes", "-A", "--json", "--full"],
        ["send", "--verify", SEAT, FOLLOW_UP],
    ]
    assert not world.marker_path().exists()
    handover = [c for c in world.calls() if "markers" in c]
    assert [m["phase"] for m in handover[0]["markers"]] == ["started"]


@pytest.mark.parametrize("long", [True, False])
def test_the_follow_up_names_the_scheduled_prompts(world, long):
    first = "watch\nthe build " + "a" * (400 - 16 if long else 100)
    crons = [
        {"id": "1", "schedule": "*/5 * * * *", "prompt": first, "recurring": True},
        {"id": "2", "schedule": "0 9 * * *", "prompt": "b" * 300},
    ]
    world.good(session_crons=crons)

    world.passes()

    shown = first[:300] + "[cut]" if long else first
    line = world.sends()[0][3]
    assert "\n" not in line
    assert line.startswith(FOLLOW_UP + SCHEDULED)
    listed = line.removeprefix(FOLLOW_UP + SCHEDULED).removesuffix(CUT_SENTENCE)
    assert json.loads(listed) == [
        {"schedule": "*/5 * * * *", "prompt": shown},
        {"schedule": "0 9 * * *", "prompt": "b" * 300},
    ]
    assert line.endswith(CUT_SENTENCE) is long


def activity(activity="idle-at-prompt", needs={"count": 0}):
    return {"activity": activity, "needsInput": needs}


def on_node(**changes):
    def change(world):
        world.ps([world.node(**changes)])

    return change


def without_node_field(name):
    def change(world):
        node = world.node()
        del node[name]
        world.ps([node])

    return change


def answer(key, out, exit=0):
    def change(world):
        world.answers[f"{key} {SEAT}"] = [{"out": out, "exit": exit}]
        world.save()

    return change


def runtime_home(**changes):
    out = {
        "ok": True,
        "runtime": "claude-code",
        "home": None,
        "occupantGeneration": GENERATION,
    }
    out.update(changes)
    return answer("runtime-home", {k: v for k, v in out.items() if v != "absent"})


def switch(**fields):
    return answer("status", {"logical_id": "x", "runtimeSwitch": fields})


def session(**fields):
    def change(world):
        world.session_file(**fields)

    return change


def dead_pid():
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def no_session_file(world):
    (world.home / ".claude" / "sessions" / f"{os.getpid()}.json").unlink()


def dead_session_only(world):
    no_session_file(world)
    world.session_file(pid=dead_pid())


def two_session_files(world):
    world.session_file(pid=os.getppid())


def session_without_status(world):
    world.session_file(text=json.dumps({"pid": os.getpid(), "sessionId": SID}))


FALSE_CONDITIONS = {
    "codex runtime": on_node(runtime="codex"),
    "no runtime": without_node_field("runtime"),
    "no token": without_node_field("resumeToken"),
    "stopped": on_node(sessionStatus="exited"),
    "no session status": without_node_field("sessionStatus"),
    "not ready": on_node(startupStatus="pending"),
    "no startup status": without_node_field("startupStatus"),
    "working": on_node(activityState=activity("working")),
    "no activity": without_node_field("activityState"),
    "needs input": on_node(activityState=activity(needs={"count": 1})),
    "needs input unknown": on_node(activityState=activity(needs=None)),
    "no count": on_node(activityState=activity(needs={})),
    "arbitrated": on_node(arbitratedNeedsInput=True),
    "no arbitration": without_node_field("arbitratedNeedsInput"),
    "no runtime home": answer("runtime-home", {"ok": False}, 1),
    "home not json": answer("runtime-home", "oops"),
    "no home field": runtime_home(home="absent"),
    "no generation": runtime_home(occupantGeneration="absent"),
    "no status": answer("status", "", 1),
    "status not json": answer("status", "oops"),
    "switch preparing": switch(phase="preparing", attention=None),
    "switch confirmed": switch(phase="confirmed", attention=None),
    "switch committed": switch(phase="committed", attention=None),
    "switch attention": switch(phase="finished", attention="look"),
    "switch without attention": switch(phase="finished"),
    "switch without phase": switch(attention=None),
    "shell": session(status="shell"),
    "busy": session(status="busy"),
    "waiting": session(status="waiting"),
    "new status": session(status="thinking"),
    "no session status in file": session_without_status,
    "no session file": no_session_file,
    "dead pid": dead_session_only,
    "two session files": two_session_files,
}


RUNTIME = "its runtime isn't claude-code"
NOT_RUNNING = "it isn't running"
NOT_STARTED = "its startup isn't ready"
NOT_IDLE = "it isn't idle at its prompt"
NEEDS_INPUT = "it needs input"
NO_HOME = "its runtime home can't be read"
NO_STATUS = "its status can't be read"
SWITCHING = "a runtime switch is open"
NO_LIVE_FILE = "it has 0 live session files, not one"
NO_RECAP = "it has no recap written since the notice"
LATER_TURN = "its transcript shows a later turn, or can't be read"
UNSENT = "unsent text in its input box"
UNREADABLE_BOX = "its input box can't be read"

REASONS = {
    "codex runtime": RUNTIME,
    "no runtime": RUNTIME,
    "no token": "it runs another session",
    "stopped": NOT_RUNNING,
    "no session status": NOT_RUNNING,
    "not ready": NOT_STARTED,
    "no startup status": NOT_STARTED,
    "working": NOT_IDLE,
    "no activity": NOT_IDLE,
    "needs input": NEEDS_INPUT,
    "needs input unknown": NEEDS_INPUT,
    "no count": NEEDS_INPUT,
    "arbitrated": NEEDS_INPUT,
    "no arbitration": NEEDS_INPUT,
    "no runtime home": NO_HOME,
    "home not json": NO_HOME,
    "no home field": NO_HOME,
    "no generation": NO_HOME,
    "no status": NO_STATUS,
    "status not json": NO_STATUS,
    "switch preparing": SWITCHING,
    "switch confirmed": SWITCHING,
    "switch committed": SWITCHING,
    "switch attention": SWITCHING,
    "switch without attention": SWITCHING,
    "switch without phase": SWITCHING,
    "shell": "its session file says shell, not idle",
    "busy": "its session file says busy, not idle",
    "waiting": "its session file says waiting, not idle",
    "new status": "its session file says thinking, not idle",
    "no session status in file": "its session file says None, not idle",
    "no session file": NO_LIVE_FILE,
    "dead pid": NO_LIVE_FILE,
    "two session files": "it has 2 live session files, not one",
}


def assert_left(world, out, reason, seat=SEAT):
    """The pass says why it left the seat, and keeps the reason for its row."""
    assert out == f"left {seat}: {reason}\n"
    assert world.marker(seat)["reason"] == reason


@pytest.mark.parametrize("condition", FALSE_CONDITIONS)
def test_one_false_condition_prevents_the_handover(world, condition):
    world.good()
    FALSE_CONDITIONS[condition](world)

    out = world.passes()

    assert world.handovers() == []
    assert world.sends() == []
    assert world.marker()["phase"] == "noticed"
    assert_left(world, out, REASONS[condition])


def extra_broken_file(world):
    world.session_file(pid=1234567, text="{")


def extra_dead_file(world):
    world.session_file(pid=dead_pid(), status="busy")


def home_with_its_own_sessions(world):
    other = world.root / "other-claude"
    world.session_file(status="busy")
    world.session_file(home=other)
    runtime_home(home=str(other))(world)


@pytest.mark.parametrize(
    "change",
    [
        extra_broken_file,
        extra_dead_file,
        switch(phase="finished", attention=None),
        switch(phase="abandoned", attention=None),
        home_with_its_own_sessions,
        on_node(arbitratedNeedsInput=None),
    ],
)
def test_things_that_do_not_prevent_the_handover(world, change):
    world.good()
    change(world)

    world.passes()

    assert len(world.handovers()) == 1


def test_only_the_configured_homes_session_files_count(world):
    world.good()
    runtime_home(home=str(world.root / "empty-claude"))(world)

    world.passes()

    assert world.handovers() == []


@pytest.mark.parametrize(
    "recap, reason",
    [
        (None, NO_RECAP),
        (NOW - 301, NO_RECAP),
        (NOW - 60 - 15 * 60 - 1, "its recap was old when its turn ended"),
        (NOW - 59, "its recap is newer than its turn's end"),
    ],
)
def test_the_recap_must_be_fresh_at_the_turns_end(world, recap, reason):
    world.good(noticed_at=NOW - (300 if recap == NOW - 301 else 3600))
    path = world.recap(recap or NOW)
    if recap is None:
        path.unlink()

    out = world.passes()

    assert world.handovers() == []
    assert_left(world, out, reason)


@pytest.mark.parametrize(
    "noticed_at, recap, runs",
    [
        (NOW - 120, NOW - 120, False),
        (NOW - 3600, NOW - 60, True),
        (NOW - 3600, NOW - 60 - 15 * 60, True),
    ],
)
def test_the_pass_takes_a_recap_up_to_its_limits(world, noticed_at, recap, runs):
    """Written after the notice, no later than the turn's end, 15 minutes at most."""
    world.good(noticed_at=noticed_at)
    world.recap(recap)

    world.passes()

    assert bool(world.handovers()) is runs


def test_a_turn_that_has_not_ended_prevents_the_handover(world):
    world.good()
    marker = world.marker()
    del marker["turn_ended_at"]
    world.marker_path().write_text(json.dumps(marker))

    out = world.passes()

    assert world.handovers() == []
    assert_left(world, out, "its turn hasn't ended since the notice")


def later(entry_type, side=False):
    return {
        "type": entry_type,
        "isSidechain": side,
        "timestamp": stamp(NOW - 30),
        "content": "x",
    }


@pytest.mark.parametrize(
    "entry, runs",
    [
        (user(when=NOW - 30), False),
        (assistant(601_000, when=NOW - 30), False),
        (user(when=NOW - 60), True),
        (later("system"), True),
        (later("queue-operation"), True),
        (user(side=True, when=NOW - 30), True),
    ],
)
def test_a_later_message_means_another_turn(world, entry, runs):
    world.good()
    with world.transcript.open("ab") as stream:
        stream.write(encode(entry))

    out = world.passes()

    assert bool(world.handovers()) is runs
    if not runs:
        assert_left(world, out, LATER_TURN)


@pytest.mark.parametrize("content", [None, b"", encode(later("system"))])
def test_a_transcript_that_shows_no_message_prevents_the_handover(world, content):
    world.good()
    if content is None:
        world.transcript.unlink()
    else:
        world.transcript.write_bytes(content)

    out = world.passes()

    assert world.handovers() == []
    assert_left(world, out, LATER_TURN)


@pytest.mark.parametrize("phase", ["noticed", "given_up"])
def test_a_marker_of_a_replaced_session_is_removed(world, phase):
    world.good(phase=phase)
    world.ps([world.node(resumeToken=NEW_SID)])

    world.passes()

    assert not world.marker_path().exists()
    assert world.handovers() == world.sends() == []


@pytest.mark.parametrize("phase", ["noticed", "started", "given_up"])
def test_a_marker_of_a_removed_seat_is_removed(world, phase):
    world.good(phase=phase)
    world.ps([world.node("other@demo")])

    world.passes()

    assert not world.marker_path().exists()
    assert world.handovers() == world.sends() == []


@pytest.mark.parametrize("phase", ["noticed", "given_up"])
def test_an_unknown_session_keeps_the_marker(world, phase):
    world.good(phase=phase, row_sent=True)
    world.ps([world.node(resumeToken=None)])

    world.passes()

    assert world.marker()["phase"] == phase


def test_a_seat_that_starts_working_is_not_handed_over(world):
    world.good()
    world.ps([world.node()], [world.node(activityState=activity("working"))])

    world.passes()

    assert world.handovers() == []


def test_a_replaced_occupant_is_protected_by_the_generation_read_first(world):
    world.good()
    world.answers[f"runtime-home {SEAT}"][0]["set"] = {
        f"runtime-home {SEAT}": [{"out": {"occupantGeneration": "generation-2"}}]
    }
    world.save()

    world.passes()

    assert [a[a.index("--expect-occupant") + 1] for a in world.handovers()] == [
        GENERATION
    ]


def refused(code, **extra):
    return [{"out": {"ok": False, "code": code, **extra}, "exit": 1}]


def test_a_refusal_without_effect_is_tried_again(world):
    world.good()
    success = world.answers[f"handover {SEAT}"]
    world.answers[f"handover {SEAT}"] = [
        {**refused("occupant_changed", noEffect=True)[0]},
        *success,
    ]
    world.save()

    world.passes()

    marker = world.marker()
    assert (marker["phase"], marker.get("starts", 0)) == ("noticed", 0)
    assert world.sends() == world.rows() == []

    world.passes()
    assert len(world.handovers()) == 2
    assert not world.marker_path().exists()


@pytest.mark.parametrize("answered", [None, {"ok": False, "code": "x"}, {"ok": True}])
def test_a_new_session_is_told_once(world, answered):
    world.good(phase="started", started_at=NOW - 60, starts=1, answer=answered)
    world.ps([world.node(resumeToken=NEW_SID)])

    world.passes()
    world.passes()

    assert len(world.sends()) == 1
    assert world.handovers() == world.recoveries() == []
    assert not world.marker_path().exists()


@pytest.mark.parametrize(
    "changes",
    [{"resumeToken": None}, {"resumeToken": NEW_SID, "startupStatus": "pending"}],
)
def test_a_successor_that_is_not_there_yet_is_waited_for(world, changes):
    world.good(
        phase="started",
        started_at=NOW - 3600,
        starts=1,
        answer={"ok": False, "code": "x"},
        row_sent=True,
    )
    world.ps([world.node(**changes)])

    world.passes()

    assert world.sends() == world.args("seat", "handover") == []
    assert world.marker()["phase"] == "started"


@pytest.mark.parametrize(
    "code",
    [
        "successor_not_ready",
        "successor_attention_required",
        "context_delivery_failed",
        "handover_commit_failed",
        "something_else",
    ],
)
def test_a_failed_handover_is_recovered(world, code):
    world.good(after=[{"out": [world.node()]}])
    world.answers[f"handover {SEAT}"][0].update(out={"ok": False, "code": code}, exit=1)
    new = [world.node(resumeToken=NEW_SID)]
    world.answers[f"recover {SEAT}"] = [
        {"out": {"ok": True}, "set": {"ps": [{"out": new}]}}
    ]
    world.save()

    world.passes()
    assert world.recoveries() == world.sends() == []

    world.passes()
    assert world.recoveries() == [
        ["seat", "handover", SEAT, "--recover", "--reason", "context-600k", "--json"]
    ]
    assert len(world.sends()) == 1
    assert not world.marker_path().exists()


def test_recovery_is_tried_four_times_then_operator_is_told(world):
    world.good(after=[{"out": [world.node()]}])
    world.answers[f"handover {SEAT}"][0].update(out={"ok": False, "code": "x"}, exit=1)
    world.answers[f"recover {SEAT}"] = refused("still_broken")
    world.save()

    for _ in range(4):
        world.passes()
    assert world.rows() == []
    for _ in range(4):
        world.passes()

    assert len(world.recoveries()) == 4
    assert len(world.handovers()) == 1
    assert world.marker()["phase"] == "given_up"
    (row,) = world.rows()
    assert row["args"][row["args"].index("--destination") + 1] == OPERATOR
    assert "still_broken" in row["body"]


def test_a_handover_with_no_answer_is_recovered_after_five_minutes(world):
    world.monkeypatch.setattr(seat_handover, "LIMIT_SECONDS", 1)
    world.good(after=[{"out": [world.node()]}])
    world.answers[f"handover {SEAT}"][0]["sleep"] = 3
    world.answers[f"recover {SEAT}"] = refused("x")
    world.save()

    world.passes()
    assert world.marker()["answer"] is None

    world.monkeypatch.setattr(seat_handover, "now", lambda: NOW + 4 * 60)
    world.passes()
    assert world.recoveries() == []

    world.monkeypatch.setattr(seat_handover, "now", lambda: NOW + 5 * 60)
    world.passes()
    assert len(world.recoveries()) == 1


def test_a_recovery_with_no_answer_counts_as_a_try(world):
    world.monkeypatch.setattr(seat_handover, "LIMIT_SECONDS", 1)
    world.good(
        phase="started",
        started_at=NOW - 3600,
        starts=1,
        answer={"ok": False, "code": "x"},
        recover_tries=3,
    )
    world.answers[f"recover {SEAT}"] = [{"sleep": 3}]
    world.save()

    world.passes()

    assert world.marker()["phase"] == "given_up"


def test_a_try_is_on_record_when_the_recovery_never_answers(world):
    world.monkeypatch.setattr(seat_handover, "LIMIT_SECONDS", 1)
    world.good(
        phase="started",
        started_at=NOW - 3600,
        starts=1,
        answer={"ok": False, "code": "x"},
    )
    world.answers[f"recover {SEAT}"] = [{"sleep": 3}]
    world.save()

    world.passes()

    marker = world.marker()
    assert (marker["phase"], marker["recover_tries"]) == ("started", 1)


def test_nothing_to_recover_with_the_old_session_alive_starts_once_more(world):
    world.good(after=[{"out": [world.node()]}])
    world.answers[f"handover {SEAT}"][0].update(out={"ok": False, "code": "x"}, exit=1)
    world.answers[f"recover {SEAT}"] = refused("no_handover_to_recover")
    world.save()

    world.passes()
    world.passes()
    assert world.marker()["phase"] == "noticed"

    for _ in range(4):
        world.passes()

    assert len(world.handovers()) == 2
    assert world.marker()["phase"] == "given_up"
    assert len(world.rows()) == 1


def test_nothing_to_recover_with_the_old_session_gone_gives_up(world):
    world.good(after=[{"out": [world.node()]}])
    world.answers[f"handover {SEAT}"][0].update(out={"ok": False, "code": "x"}, exit=1)
    world.answers[f"recover {SEAT}"] = refused("no_handover_to_recover")
    world.save()
    world.passes()
    dead_session_only(world)

    world.passes()

    assert world.marker()["phase"] == "given_up"
    assert len(world.rows()) == 1


@pytest.mark.parametrize("exit", [0, 1])
def test_a_line_that_was_typed_is_not_sent_again(world, exit):
    world.good()
    world.answers["send"] = [{"out": "Verified: no\n", "exit": exit}]
    world.save()

    world.passes()
    world.passes()

    assert len(world.sends()) == 1
    assert not world.marker_path().exists()


def test_a_line_that_cannot_be_sent_is_tried_four_times(world):
    world.good()
    world.answers["send"] = [{"out": "Error: no pane\n", "exit": 1}]
    world.save()

    for _ in range(4):
        world.passes()
    assert world.marker()["phase"] == "given_up"
    assert len(world.rows()) == 1
    for _ in range(2):
        world.passes()

    assert len(world.sends()) == 4
    assert len(world.handovers()) == 1
    assert len(world.rows()) == 1


def busy_nodes(world, seat=SEAT, **changes):
    world.ps(
        [world.node(seat, activityState=activity("working"), **changes)],
    )


def test_one_row_goes_to_operator_after_thirty_minutes(world):
    world.good(noticed_at=NOW - 29 * 60)
    busy_nodes(world)
    world.passes()
    assert world.rows() == []

    world.good(noticed_at=NOW - 30 * 60)
    busy_nodes(world)
    world.passes()
    world.passes()

    (row,) = world.rows()
    args = row["args"]
    assert args[args.index("--destination") + 1] == OPERATOR
    assert args[args.index("--source") + 1] == "seat-handover"
    assert SEAT in row["body"]
    assert "601000" in row["body"]
    assert "30 minutes" in row["body"]
    assert "idle" in row["body"]


def test_a_running_background_task_keeps_the_seat_and_gives_one_row(world):
    world.good(noticed_at=NOW - 31 * 60)
    world.session_file(status="busy")

    world.passes()
    world.passes()

    assert world.handovers() == []
    (row,) = world.rows()
    assert "its session file says busy, not idle" in row["body"]


@pytest.mark.parametrize(
    "marker",
    [{"noticed_at": NOW - 1800}, {"phase": "given_up", "noticed_at": NOW - 60}],
)
def test_a_row_about_the_operator_seat_goes_to_the_owner(world, marker):
    world.good(seat=OPERATOR, **marker)
    busy_nodes(world, OPERATOR)

    world.passes()

    (row,) = world.rows()
    assert row["args"][row["args"].index("--destination") + 1] == OWNER


@pytest.mark.parametrize("phase, rows", [("noticed", 0), ("started", 1)])
def test_a_stopped_seat_is_reported_only_in_a_handover(world, phase, rows):
    world.good(phase=phase, noticed_at=NOW - 1800, started_at=NOW - 60)
    world.ps([world.node(sessionStatus="exited")])

    world.passes()

    assert len(world.rows()) == rows


def test_a_started_handover_with_no_session_is_reported(world):
    world.good(phase="started", noticed_at=NOW - 1800, started_at=NOW - 1700)
    world.ps([world.node(resumeToken=None)])

    world.passes()

    assert len(world.rows()) == 1


def test_a_row_that_fails_is_tried_again(world):
    world.good(noticed_at=NOW - 1800)
    busy_nodes(world)
    world.answers["queue"] = [{"exit": 1}, {"out": "qitem-1"}]
    world.save()

    for _ in range(3):
        world.passes()

    assert len(world.rows()) == 2


def test_no_handover_without_recording_it_first(world):
    world.good()
    world.markers.joinpath("lock").touch()
    world.markers.chmod(0o500)
    try:
        _code, out = world.run()
    finally:
        world.markers.chmod(0o700)

    assert world.handovers() == []
    assert SEAT in out


def test_one_seats_failure_does_not_stop_the_others(world):
    world.good()
    world.good(seat="second@demo", sid="second-old")
    world.session_file(sid="second-old", pid=os.getppid())
    world.session_file(sid=SID)
    both = [world.node(), world.node("second@demo", resumeToken="second-old")]
    world.ps(both)
    world.answers[f"handover {SEAT}"] = [{"out": "Traceback", "exit": 1}]
    world.answers["handover second@demo"] = [{"out": {"ok": True}}]
    world.markers.joinpath("broken.json").write_text("{")
    world.markers.joinpath("short.json").write_text('{"seat": "a@b"}')
    world.save()

    out = world.passes()

    assert [a[2] for a in world.handovers()] == [SEAT, "second@demo"]
    assert "broken.json" in out
    assert "short.json" in out
    assert not world.markers.joinpath("broken.json").exists()
    assert not world.markers.joinpath("short.json").exists()


def test_an_unexpected_error_for_one_seat_is_printed(world):
    world.good(noticed_at="yesterday")
    world.good(seat="second@demo", sid="second-old")
    world.session_file(sid="second-old", pid=os.getppid())
    world.session_file(sid=SID)
    world.ps([world.node(), world.node("second@demo", resumeToken="second-old")])

    out = world.passes()

    assert f"{SEAT}.{SID}.json: TypeError: " in out
    assert [a[2] for a in world.handovers()] == ["second@demo"]


def test_a_second_pass_leaves_at_once(world):
    world.good()
    with world.markers.joinpath("lock").open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)

        assert world.run() == (0, "")

    assert world.calls() == []
    world.passes()
    assert world.calls()


@pytest.mark.parametrize(
    "ps", [{"exit": 1}, {"out": "oops"}, {"out": {"not": "a list"}}]
)
def test_a_pass_without_the_seat_list_changes_nothing(world, ps):
    world.good()
    world.answers["ps"] = [ps]
    world.save()
    before = world.marker_path().read_bytes()

    world.capsys.readouterr()
    code = seat_handover.main(["pass"])
    said = world.capsys.readouterr()

    assert (code, said.out) == (1, "")
    assert said.err == "rig ps failed; nothing changed\n"
    assert world.marker_path().read_bytes() == before
    assert len(world.calls()) == 1


@pytest.mark.parametrize(
    "marker, changes, says",
    [
        ({}, {}, "would hand over"),
        ({}, {"runtime": "codex"}, "left"),
        ({}, {"resumeToken": "other"}, "would remove"),
        ({"phase": "started", "started_at": NOW}, {}, "would wait"),
        (
            {"phase": "started", "started_at": NOW - 301},
            {},
            "would recover",
        ),
        (
            {"phase": "started", "started_at": NOW},
            {"resumeToken": NEW_SID},
            "would send",
        ),
        ({"phase": "given_up"}, {}, "given up"),
    ],
)
def test_a_dry_run_only_looks(world, marker, changes, says):
    world.good(noticed_at=NOW - 3600, **marker)
    world.recap(NOW - 120)
    world.ps([world.node(**changes)])
    before = {p.name: p.read_bytes() for p in world.markers.iterdir()}

    code, out = world.run("--dry-run")

    assert code == 0
    assert SEAT in out and says in out
    assert {p.name: p.read_bytes() for p in world.markers.iterdir()} == before
    assert world.args("seat", "handover") == world.sends() == world.rows() == []


def test_a_dry_run_leaves_a_broken_marker(world):
    world.good()
    broken = world.markers / "broken.json"
    broken.write_text("{")

    _, out = world.run("--dry-run")

    assert "broken.json" in out
    assert broken.exists()


def test_outside_dev_the_pass_runs_itself_inside(world):
    calls = []
    real = subprocess.run

    def run(command, check=False, **options):
        if command[0] != "distrobox":
            return real(command, check=check, **options)
        calls.append(command)
        if check:
            raise subprocess.CalledProcessError(7, command)
        return subprocess.CompletedProcess(command, 7)

    world.monkeypatch.setattr(seat_handover, "_inside_dev", lambda: False)
    world.monkeypatch.setattr(subprocess, "run", run)

    assert seat_handover.main(["pass", "--dry-run"]) == 7
    assert noticed(world.hook(size=601_000))

    assert calls == [
        [
            "distrobox",
            "enter",
            "dev",
            "--",
            "env",
            f"PATH={os.environ['PATH']}",
            os.path.realpath(seat_handover.__file__),
            "pass",
            "--dry-run",
        ]
    ]


def test_the_operator_seat_keeps_its_questions_and_typed_text(world):
    world.monkeypatch.setenv("OPENRIG_SESSION_NAME", OPERATOR)
    world.write_transcript(assistant(601_000))
    assert "every question still waiting for a person's answer" in world.hook()

    world.good(seat=OPERATOR)
    world.ps([world.node(OPERATOR, activityState=activity("working"))])
    world.passes()
    assert world.handovers() == []

    world.good(seat=OPERATOR)
    with world.transcript.open("ab") as stream:
        stream.write(encode(user(when=NOW - 10)))
    world.passes()
    assert world.handovers() == []

    world.good(seat=OPERATOR, noticed_at=NOW - 1800)
    typed = {"status": "typed", "confidence": "high", "input": {"text": "SECRET-DRAFT"}}
    world.answers[f"capture {OPERATOR}"] = [
        {"out": {"inputBox": typed, "content": "SECRET-DRAFT"}}
    ]
    world.save()
    out = world.passes()
    assert world.handovers() == []
    assert "unsent text in its input box" in out
    stored = world.marker_path(OPERATOR).read_text()
    for text in (out, stored, json.dumps(world.calls())):
        assert "SECRET-DRAFT" not in text

    world.answers[f"capture {OPERATOR}"] = [
        {"out": {"inputBox": {"status": "empty", "confidence": "high"}}}
    ]
    world.save()
    world.passes()
    assert len(world.handovers()) == 1
    assert len(world.sends()) == 1


def box(status, confidence="high"):
    return {"inputBox": {"status": status, "confidence": confidence}}


@pytest.mark.parametrize(
    "out, reason",
    [
        (box("typed"), UNSENT),
        (box("typed-with-suggestion"), UNSENT),
        (box("text"), UNSENT),
        (box("something-new"), UNREADABLE_BOX),
        (box("likely-suggestion", "medium"), UNSENT),
        (box("likely-suggestion"), None),
        (box("empty"), None),
        ({"ok": True}, UNREADABLE_BOX),
        ("oops", UNREADABLE_BOX),
    ],
)
def test_only_a_clear_input_box_allows_the_handover(world, out, reason):
    world.good()
    answer("capture", out)(world)

    said = world.passes()

    assert bool(world.handovers()) is (reason is None)
    assert world.args("capture", SEAT, "--readable") == []
    if reason:
        assert_left(world, said, reason)


def test_a_failed_capture_prevents_the_handover(world):
    world.good()
    answer("capture", box("empty"), 1)(world)

    out = world.passes()

    assert world.handovers() == []
    assert "its input box can't be read" in out


@pytest.mark.parametrize("first", ["unknown", "no-input-box"])
@pytest.mark.parametrize(
    "second, runs",
    [("empty", True), ("typed", False), ("unknown", False), ("no-input-box", False)],
)
def test_an_unreadable_box_is_read_once_more(world, first, second, runs):
    world.good()
    answer("capture", box(first))(world)
    answer("readable", box(second))(world)

    world.passes()

    assert bool(world.handovers()) is runs
    assert world.args("capture", SEAT, "--readable") == [
        ["capture", SEAT, "--readable", "--json"]
    ]


# The program


def test_the_program_runs_as_a_script(world):
    world.monkeypatch.setattr(sys, "argv", ["seat-handover", "notice"])
    world.monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(seat_handover.__file__, run_name="__main__")
    assert stopped.value.code == 0


real_now = seat_handover.now
real_inside_dev = seat_handover._inside_dev


def test_the_clock_is_the_system_clock():
    before = time.time()

    assert before <= real_now() <= time.time()


def test_a_replaced_marker_folder_is_used(world, monkeypatch):
    folder = world.root / "elsewhere"
    monkeypatch.setattr(seat_handover, "MARKER_DIR", str(folder))

    out = world.hook(size=601_000)

    assert noticed(out)
    assert (folder / f"{SEAT}.{SID}.json").exists()
    assert not world.markers.exists()


def test_a_second_process_of_another_user_counts_as_alive(world):
    """Signalling it is refused, which still means it is there."""
    world.good()
    world.session_file(pid=1, status="busy")

    out = world.passes()

    assert f"left {SEAT}" in out
    assert world.handovers() == []


def test_other_files_beside_the_session_files_are_ignored(world):
    world.good()
    (world.home / ".claude" / "sessions" / "notes.txt").write_text("{")

    world.passes()

    assert len(world.handovers()) == 1


@pytest.mark.parametrize(
    "name, content",
    [("!notes.txt", "{"), ("0.json", "{")],
    ids=["not a session file", "unreadable session file"],
)
def test_a_file_listed_first_does_not_hide_the_session(world, name, content):
    world.good()
    (world.home / ".claude" / "sessions" / name).write_text(content)
    listdir = os.listdir
    world.monkeypatch.setattr(os, "listdir", lambda path: sorted(listdir(path)))

    world.passes()

    assert len(world.handovers()) == 1


def test_a_second_seat_list_that_fails_prevents_the_handover(world):
    world.good()
    world.answers["ps"] = [{"out": [world.node()]}, {"exit": 1}]
    world.save()

    out = world.passes()

    assert f"left {SEAT}: the seat list can't be read again" in out
    assert world.handovers() == []


def test_a_marker_with_every_recovery_used_is_given_up(world):
    world.good(
        phase="started",
        started_at=NOW - 600,
        starts=1,
        recover_tries=4,
        answer={"ok": False, "code": "boom", "noEffect": False},
    )

    world.passes()

    assert world.marker()["phase"] == "given_up"
    assert world.recoveries() == []


def test_nothing_to_recover_waits_while_the_runtime_home_cannot_be_read(world):
    world.good(
        phase="started",
        started_at=NOW - 600,
        starts=1,
        answer={"ok": False, "code": "boom", "noEffect": False},
    )
    world.answers[f"recover {SEAT}"] = [
        {"out": {"ok": False, "code": "no_handover_to_recover"}, "exit": 1}
    ]
    world.answers[f"runtime-home {SEAT}"] = [{"exit": 1}]
    world.save()

    out = world.passes()

    assert f"{SEAT}: its runtime home can't be read" in out
    assert world.marker()["phase"] == "started"


def test_a_marker_in_an_unknown_phase_is_removed(world):
    world.good(phase="later")

    out = world.passes()

    assert "not a marker" in out
    assert not world.marker_path().exists()


@pytest.mark.parametrize(
    ("content", "expected"),
    [('name="dev"\n', True), ('name="other"\n', False), (None, False)],
)
def test_dev_is_known_by_the_container_file(monkeypatch, content, expected):
    def fake_open(path, **kwargs):
        assert path == "/run/.containerenv"
        if content is None:
            raise OSError("unreadable")
        return io.TextIOWrapper(io.BytesIO(content.encode()), **kwargs)

    monkeypatch.setattr(seat_handover, "open", fake_open, raising=False)

    assert real_inside_dev() is expected


def test_a_line_that_is_json_but_not_an_entry_is_skipped(world):
    world.write_transcript(user(), assistant(601_000))
    with world.transcript.open("ab") as stream:
        stream.write(b"[1, 2]\n")

    assert noticed(world.hook())


def test_a_later_tool_call_with_nothing_to_drop_leaves_the_marker_alone(world):
    world.hook(size=601_000)
    before = world.marker_path().stat().st_ino

    assert world.hook(size=602_000) == ""
    assert world.marker_path().stat().st_ino == before


# Reading the transcript


def test_a_last_line_without_its_newline_is_still_read(world):
    world.transcript.write_bytes(
        encode(user()) + encode(assistant(601_000)).rstrip(b"\n")
    )

    assert noticed(world.hook())


def test_a_line_that_starts_at_the_read_limit_is_found(world):
    wanted, after = encode(assistant(601_000)), encode(user("x" * 500))
    world.transcript.write_bytes(encode(user()) + wanted + after)
    # The newline before the wanted line is the first byte inside the limit.
    world.monkeypatch.setattr(seat_handover, "MAX_READ", len(wanted + after) + 1)

    assert noticed(world.hook())


def test_an_answer_at_the_end_is_found_without_reading_the_whole_window(world):
    world.write_transcript(*[user("x" * 100_000)] * 40, assistant(601_000))
    # What the fake programs read as they start would be counted with the tool's.
    world.monkeypatch.setattr(seat_handover, "timer_running", lambda: True)
    world.monkeypatch.setattr(seat_handover, "last_replaced", lambda seat: (True, None))
    before = bytes_read()

    assert noticed(world.hook())

    assert bytes_read() - before < 1024 * 1024


# What the pass says and records


def test_a_recap_is_found_for_the_rig_after_the_last_at_sign(world):
    seat = "a@b@demo"
    world.monkeypatch.setenv("OPENRIG_SESSION_NAME", seat)
    world.write_transcript(assistant(601_000))
    world.put_marker(seat)
    path = world.home / ".openrig/topology/rigs/demo/seats/a@b/RECAP.md"
    path.parent.mkdir(parents=True)
    path.write_text("recap")
    os.utime(path, (NOW - 60, NOW - 60))

    assert world.stop() == ""


def test_a_seat_busy_in_the_first_list_is_left_even_if_it_is_idle_in_the_next(world):
    world.good()
    world.ps([world.node(activityState=activity("working"))], [world.node()])

    out = world.passes()

    assert world.handovers() == []
    assert_left(world, out, NOT_IDLE)


def test_a_handover_that_starts_is_said(world):
    world.good()

    assert world.passes() == f"{SEAT}: handover started\n"


def test_a_refusal_is_said_and_recorded(world):
    world.good()
    world.answers[f"handover {SEAT}"] = refused("occupant_changed", noEffect=True)
    world.save()

    out = world.passes()

    assert_left(world, out, "the handover was refused: occupant_changed")


def test_the_row_says_what_a_refusal_answered(world):
    world.good(noticed_at=NOW - 1800)
    world.answers[f"handover {SEAT}"] = refused("occupant_changed", noEffect=True)
    world.save()

    world.passes()
    world.passes()

    (row,) = world.rows()
    assert 'Last answer: {"ok": false, "code": "occupant_changed"' in row["body"]


def test_a_handover_still_running_carries_no_earlier_answer(world):
    """A pass that dies here must not leave a failure behind to recover from."""
    world.good(answer={"ok": False, "code": "occupant_changed", "noEffect": True})

    world.passes()

    (call,) = [c for c in world.calls() if "markers" in c]
    assert call["markers"][0]["answer"] is None


@pytest.mark.parametrize(
    "out, exit, recovers",
    [
        ({"ok": True}, 0, False),
        ({"ok": True}, 1, True),
        ({"ok": True}, 2, True),
        ({"ok": False, "code": "x"}, 0, True),
        ({"ok": "yes"}, 0, True),
        ("Traceback", 1, True),
        ("[1]", 0, True),
    ],
)
def test_only_a_clean_success_is_waited_on(world, out, exit, recovers):
    world.good(after=[{"out": [world.node()]}])
    world.answers[f"handover {SEAT}"][0].update(out=out, exit=exit)
    world.answers[f"recover {SEAT}"] = refused("still_broken")
    world.save()

    world.passes()
    world.passes()

    assert bool(world.recoveries()) is recovers


def test_an_answer_that_cannot_be_read_is_reported_as_that(world):
    world.good(after=[{"out": [world.node()]}], noticed_at=NOW - 1800)
    world.answers[f"handover {SEAT}"][0].update(out="Traceback", exit=1)
    world.save()

    world.passes()

    (row,) = world.rows()
    assert (
        'Last answer: {"ok": false, "code": "unreadable_answer", "noEffect": false}\n'
        in row["body"]
    )


def stuck(world, **marker):
    """A started handover whose old session is still the seat's."""
    world.good(
        phase="started",
        started_at=NOW - 600,
        starts=1,
        answer={"ok": False, "code": "boom", "noEffect": False},
        **marker,
    )


def test_a_failed_recovery_keeps_the_marker(world):
    stuck(world)
    world.answers[f"recover {SEAT}"] = refused("still_broken")
    world.save()

    assert world.passes() == ""

    marker = world.marker()
    assert (marker["phase"], marker["recover_tries"]) == ("started", 1)
    assert marker["answer"]["code"] == "still_broken"


@pytest.mark.parametrize("tries", [3, 4])
def test_the_fourth_failed_recovery_gives_up_and_says_why(world, tries):
    stuck(world, recover_tries=tries)
    world.answers[f"recover {SEAT}"] = refused("still_broken")
    world.save()

    out = world.passes()

    assert out == f"{SEAT}: given up, every recovery try failed\n"
    marker = world.marker()
    assert marker["phase"] == "given_up"
    assert marker["reason"] == "every recovery try failed"


def test_a_fourth_recovery_that_succeeds_is_waited_on(world):
    stuck(world, recover_tries=3)
    world.answers[f"recover {SEAT}"] = [{"out": {"ok": True}}]
    world.save()

    world.passes()

    assert world.marker()["phase"] == "started"


def nothing_to_recover(world):
    world.answers[f"recover {SEAT}"] = refused("no_handover_to_recover")
    world.save()


def test_nothing_to_recover_and_no_old_session_is_said(world):
    stuck(world)
    nothing_to_recover(world)
    no_session_file(world)

    out = world.passes()

    assert out == f"{SEAT}: given up, the handover left nothing to recover\n"
    assert world.marker()["reason"] == "the handover left nothing to recover"


def test_the_old_session_is_looked_for_in_the_seats_runtime_home(world):
    stuck(world)
    nothing_to_recover(world)
    no_session_file(world)
    other = world.root / "other-claude"
    world.session_file(home=other)
    runtime_home(home=str(other))(world)

    world.passes()

    assert world.marker()["phase"] == "noticed"
    assert world.args("seat", "runtime-home") == [
        ["seat", "runtime-home", SEAT, "--json"]
    ]


def test_a_line_that_cannot_be_sent_is_said_and_then_given_up(world):
    world.good()
    world.answers["send"] = [{"out": "Error: no pane\n", "exit": 1}]
    world.save()

    assert world.passes() == (
        f"{SEAT}: handover started\n{SEAT}: the follow-up line wasn't sent\n"
    )
    for _ in range(2):
        assert world.passes() == f"{SEAT}: the follow-up line wasn't sent\n"

    assert world.passes() == (
        f"{SEAT}: the follow-up line wasn't sent\n"
        f"{SEAT}: given up, the follow-up line couldn't be sent\n"
    )
    assert world.marker()["reason"] == "the follow-up line couldn't be sent"


def test_the_follow_up_keeps_a_prompt_as_written(world):
    crons = [{"schedule": "0 9 * * *", "prompt": "café"}, {"schedule": "1 * * * *"}]
    world.good(session_crons=crons)

    world.passes()

    listed = world.sends()[0][3].removeprefix(FOLLOW_UP + SCHEDULED)
    assert "café" in listed
    assert json.loads(listed)[1] == {"schedule": "1 * * * *", "prompt": ""}


@pytest.mark.parametrize(
    "changes",
    [{"resumeToken": None}, {"resumeToken": NEW_SID, "startupStatus": "pending"}],
)
def test_a_dry_run_says_it_would_wait_for_the_successor(world, changes):
    world.good(phase="started", started_at=NOW - 3600, starts=1)
    world.ps([world.node(**changes)])

    _, out = world.run("--dry-run")

    assert out == f"{SEAT}: handover started, would wait\n"


def test_the_row_is_addressed_titled_and_tagged(world):
    world.good(phase="started", noticed_at=NOW - 1800, started_at=NOW - 60)
    world.ps([world.node(resumeToken=None)])

    world.passes()

    (row,) = world.rows()
    args = row["args"]
    assert args[: args.index("--body-file")] == [
        "queue",
        "create",
        "--source",
        "seat-handover",
        "--destination",
        OPERATOR,
        "--summary",
        f"{SEAT} is over its context limit and wasn't handed over",
        "--tags",
        "seat-handover",
    ]
    assert "Last reason: none recorded\n" in row["body"]


def test_a_row_that_cannot_be_created_is_said(world):
    world.good(noticed_at=NOW - 1800)
    busy_nodes(world)
    world.answers["queue"] = [{"exit": 1}]
    world.save()

    out = world.passes()

    assert out.endswith(f"{SEAT}: the row couldn't be created\n")


@pytest.mark.parametrize(
    "ps, says",
    [
        ({"canonicalSessionName": "other@demo"}, "the seat is gone"),
        ({"resumeToken": NEW_SID}, "its session was replaced"),
    ],
)
def test_a_dry_run_says_why_a_marker_would_go(world, ps, says):
    world.good()
    world.ps([world.node(**ps)])

    _, out = world.run("--dry-run")

    assert out == f"{SEAT}: would remove its marker, {says}\n"


def test_a_marker_missing_a_field_is_removed(world):
    world.good()
    marker = world.marker()
    del marker["size"]
    world.marker_path().write_text(json.dumps(marker))

    out = world.passes()

    assert out == f"{SEAT}.{SID}.json: not a marker\n"
    assert not world.marker_path().exists()


def test_rig_is_given_no_input(world):
    world.good()
    typed = world.root / "typed"
    typed.write_text("yes\n")
    kept = os.dup(0)
    try:
        with typed.open() as stream:
            os.dup2(stream.fileno(), 0)
            world.passes()
    finally:
        os.dup2(kept, 0)
        os.close(kept)

    assert (world.root / "stdin").read_text() == ""


def test_the_command_line_is_read_from_the_process(world):
    world.write_transcript(assistant(601_000))
    event = {
        "session_id": SID,
        "transcript_path": str(world.transcript),
        "hook_event_name": "PostToolUse",
    }
    world.monkeypatch.setattr(sys, "argv", ["seat-handover", "notice"])
    world.monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(event)))
    world.capsys.readouterr()

    assert seat_handover.main() == 0

    assert noticed(world.capsys.readouterr().out)


def helped(world, *argv):
    """The help text, and the exit code that goes with it."""
    world.monkeypatch.setenv("COLUMNS", "200")
    world.capsys.readouterr()
    with pytest.raises(SystemExit) as stopped:
        seat_handover.main([*argv])
    out, err = world.capsys.readouterr()
    lines = [" ".join(line.split()) for line in (out + err).splitlines()]
    return stopped.value.code, lines


def test_the_help_names_the_commands(world):
    code, lines = helped(world, "--help")

    assert code == 0
    assert lines[0].startswith("usage: seat-handover ")
    for line in (
        "Hand full seats over.",
        "notice answer a Claude Code hook",
        "pass hand over the seats that are ready",
    ):
        assert line in lines
    assert "--dry-run change nothing" in helped(world, "pass", "--help")[1]


def test_a_command_is_required(world):
    code, lines = helped(world)

    assert code == 2
    assert "the following arguments are required: command" in lines[-1]


# The hook and the pass share the marker


def end_a_turn(world, prompt="new"):
    """A turn that writes its recap and ends, through the real Stop hook."""
    world.write_transcript(user(when=NOW - 9), assistant(601_000, when=NOW - 5))
    world.recap(NOW - 2)
    assert world.stop(session_crons=[{"schedule": "* * * * *", "prompt": prompt}]) == ""


def test_a_turn_that_ends_during_a_pass_is_kept_and_handed_over_later(world):
    world.good(turn_ended_at=None, held=True)
    ran = world.during(("seat", "status"), lambda: end_a_turn(world))

    world.passes()

    assert ran
    marker = world.marker()
    assert marker["turn_ended_at"] == NOW
    assert marker["session_crons"] == [{"schedule": "* * * * *", "prompt": "new"}]
    assert marker["held"] is True
    assert marker["reason"] == "its turn hasn't ended since the notice"
    assert world.handovers() == []

    world.passes()

    assert len(world.handovers()) == 1
    assert '"prompt": "new"' in world.sends()[0][-1]


def test_a_turn_that_starts_during_the_last_check_stops_the_handover(world):
    world.good()
    ran = world.during(("capture",), lambda: world.hook())

    out = world.passes()

    assert ran
    assert world.handovers() == []
    assert "turn_ended_at" not in world.marker()
    assert "starts" not in world.marker()
    assert f"left {SEAT}: its marker changed during the checks\n" in out


@pytest.mark.parametrize(
    "call, marker",
    [
        (("seat", "status"), {"turn_ended_at": None}),
        (("capture",), {}),
        (("queue",), {"turn_ended_at": None, "noticed_at": NOW - 31 * 60}),
    ],
)
def test_a_marker_the_hook_removes_during_a_pass_stays_gone(world, call, marker):
    world.good(**marker)
    ran = world.during(call, lambda: world.hook(size=40_000))

    out = world.passes()

    assert ran
    assert not world.marker_path().exists()
    assert world.handovers() == []
    assert "Error" not in out


def test_what_the_hook_writes_while_the_row_is_created_is_kept(world):
    world.good(turn_ended_at=None, noticed_at=NOW - 31 * 60)
    ran = world.during(("queue",), lambda: end_a_turn(world))

    world.passes()

    assert ran
    marker = world.marker()
    assert marker["row_sent"] is True
    assert marker["turn_ended_at"] == NOW
    assert marker["session_crons"] == [{"schedule": "* * * * *", "prompt": "new"}]

    world.passes()

    assert len(world.rows()) == 1


def test_a_new_notice_given_while_the_row_is_created_has_no_row_yet(world):
    world.good(turn_ended_at=None, noticed_at=NOW - 31 * 60)

    def compact_and_fill_again():
        world.hook(size=40_000)
        assert noticed(world.hook(size=601_000))

    ran = world.during(("queue",), compact_and_fill_again)

    world.passes()

    assert ran
    assert world.marker()["noticed_at"] == NOW
    assert "row_sent" not in world.marker()


def marker_lock(world):
    world.markers.mkdir(mode=0o700, exist_ok=True)
    return open(f"{world.marker_path()}.lock", "a")


@pytest.mark.parametrize(
    "event, size, marked",
    [
        ("PostToolUse", 601_000, False),
        ("PostToolUse", 40_000, True),
        ("PostToolUse", 601_000, True),
        ("Stop", 601_000, False),
        ("Stop", 601_000, True),
    ],
)
def test_a_hook_that_cannot_lock_within_a_second_does_nothing(
    world, event, size, marked
):
    if marked:
        world.put_marker(turn_ended_at=NOW - 10)
    before = world.marker() if marked else None

    with marker_lock(world) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        began = time.monotonic()
        out = world.stop(size=size) if event == "Stop" else world.hook(size=size)
        took = time.monotonic() - began

    assert out == ""
    assert 1 <= took < 3
    assert world.marker_path().exists() is marked
    if marked:
        assert world.marker() == before


def test_a_hook_waits_for_a_lock_that_is_soon_released(world):
    lock = marker_lock(world)
    fcntl.flock(lock, fcntl.LOCK_EX)
    release = threading.Timer(0.3, lock.close)
    release.start()

    began = time.monotonic()
    out = world.hook(size=601_000)
    took = time.monotonic() - began

    release.join()
    assert noticed(out)
    # Soon after the release, not a whole wait later.
    assert took < 0.8


def test_a_hook_marks_when_another_made_the_folder_first(world, monkeypatch):
    real = os.makedirs

    def beaten_to_it(path, *args, **kwargs):
        real(path, mode=0o700)
        real(path, *args, **kwargs)

    monkeypatch.setattr(seat_handover.os, "makedirs", beaten_to_it)

    out = world.hook(size=601_000)

    assert noticed(out)
    assert world.marker_path().exists()


@pytest.mark.parametrize(
    "marker, ps",
    [
        ({}, None),
        ({"turn_ended_at": None}, None),
        ({}, []),
    ],
)
def test_a_pass_changes_no_marker_it_cannot_lock(world, marker, ps):
    world.good(**marker)
    if ps is not None:
        world.ps(ps)
    before = world.marker()

    with marker_lock(world) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        out = world.passes()

    assert world.handovers() == []
    assert world.marker() == before
    assert f"{world.marker_path().name}: BlockingIOError" in out


def test_removing_a_marker_keeps_its_lock_file(world):
    world.hook(size=601_000)
    lock = world.markers / f"{SEAT}.{SID}.json.lock"
    first = lock.stat().st_ino

    world.hook(size=40_000)

    assert not world.marker_path().exists()
    assert lock.stat().st_ino == first


def remove_while_the_lock_is_wanted(world):
    """Hold the marker's lock, then take the marker away before releasing it."""
    lock = marker_lock(world)
    fcntl.flock(lock, fcntl.LOCK_EX)

    def remove():
        world.marker_path().unlink()
        lock.close()

    timer = threading.Timer(0.3, remove)
    timer.start()
    return timer


def test_a_hook_finds_the_marker_removed_while_it_waited(world):
    world.put_marker()
    timer = remove_while_the_lock_is_wanted(world)

    assert world.hook(size=40_000) == ""

    timer.join()
    assert not world.marker_path().exists()


STARTED = {"phase": "started", "started_at": NOW - 3600, "starts": 1}


@pytest.mark.parametrize(
    "token, answer",
    [(NEW_SID, None), (SID, {"ok": False, "code": "x"})],
    ids=["send", "recover"],
)
def test_a_marker_removed_while_the_pass_waits_stays_gone(world, token, answer):
    world.good(**STARTED, answer=answer)
    world.ps([world.node(resumeToken=token)])
    timer = remove_while_the_lock_is_wanted(world)

    out = world.passes()

    timer.join()
    assert not world.marker_path().exists()
    assert world.sends() == world.recoveries() == []
    assert "Error" not in out


@pytest.mark.parametrize(
    "call, marker",
    [
        (("seat", "handover"), {}),
        (("seat", "handover"), {**STARTED, "answer": {"ok": False, "code": "x"}}),
        (("send",), {}),
    ],
    ids=["handover", "recovery", "follow-up line"],
)
def test_a_marker_removed_during_a_handover_stays_gone(world, call, marker):
    world.good(**marker)
    world.answers[f"recover {SEAT}"] = [{"out": {"ok": True}}]
    world.save()
    ran = world.during(call, lambda: world.marker_path().unlink())

    out = world.passes()

    assert ran
    assert not world.marker_path().exists()
    assert len(world.sends()) == (call == ("send",))
    assert "Error" not in out


# The guard: a seat is not replaced twice within an hour, and is told to stop
# only when a replacement will follow

HOUR = 3600
TIMER_ASKED = ["--user", "is-active", "seat-handover.timer"]
EVENTS = ["PostToolUse", "Stop"]


def at(world, when):
    world.monkeypatch.setattr(seat_handover, "now", lambda: when)


def replaced(world, when, seat=SEAT):
    value = stamp(when) if when is not None else None
    status_answers(world, {"out": {"handover_at": value}}, seat=seat)


def status_answers(world, *answers, seat=SEAT):
    world.answers[f"status {seat}"] = list(answers)
    world.save()


def forget(world):
    world.forget_calls()
    (world.root / "systemctl.jsonl").unlink(missing_ok=True)


def asked_nothing(world):
    return world.timer_calls() == [] and world.calls() == []


def waiting(seat=SEAT, sid=SID, **fields):
    return {
        "seat": seat,
        "session_id": sid,
        "size": 601_000,
        "noticed_at": NOW,
        "phase": "waiting",
        "held": False,
        **fields,
    }


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize(
    "state", [("inactive", 3), ("inactive", 4), ("failed", 3), ("", 1), "gone", "slow"]
)
def test_a_timer_that_is_not_running_means_no_notice(world, event, state):
    if state == "gone":
        (world.root / "bin" / "systemctl").unlink()
    elif state == "slow":
        world.monkeypatch.setattr(seat_handover, "TIMER_LIMIT_SECONDS", 0.5)
        world.timer(sleep=5)
    else:
        world.timer(*state)

    began = time.monotonic()
    assert world.hook(event, size=601_000) == ""

    assert time.monotonic() - began < 3
    assert not world.marker_path().exists()
    assert world.calls() == []


@pytest.mark.parametrize("ago", [None, HOUR, HOUR + 1])
def test_a_seat_not_replaced_in_the_last_hour_gets_the_notice(world, ago):
    replaced(world, None if ago is None else NOW - ago)

    assert world.hook(size=119_999) == ""
    assert asked_nothing(world)
    assert noticed(world.hook(size=601_000))

    assert world.timer_calls() == [TIMER_ASKED]
    assert [c["args"] for c in world.calls()] == [["seat", "status", SEAT, "--json"]]
    assert world.marker()["phase"] == "noticed"


def test_the_timer_that_is_asked_about_can_be_named(world):
    world.monkeypatch.setattr(seat_handover, "TIMER_NAME", "other.timer")

    world.hook(size=601_000)

    assert world.timer_calls() == [["--user", "is-active", "other.timer"]]


@pytest.mark.parametrize("seat", [SEAT, OPERATOR])
@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("ago", [1, HOUR - 1, -300])
def test_a_seat_replaced_within_the_hour_is_not_told(world, seat, event, ago):
    world.monkeypatch.setenv("OPENRIG_SESSION_NAME", seat)
    replaced(world, NOW - ago, seat=seat)

    assert world.hook(event, size=601_000) == ""

    assert world.marker(seat) == waiting(
        seat,
        transcript_path=str(world.transcript),
        replaced_at=NOW - ago,
        until=NOW - ago + HOUR,
    )


@pytest.mark.parametrize("event", EVENTS)
def test_a_waiting_seat_is_left_alone_until_the_window_ends(world, event):
    replaced(world, NOW - 600)
    world.hook(size=601_000)
    until = world.marker()["until"]
    before = world.marker_path().read_bytes()
    forget(world)

    at(world, until - 60)
    assert world.hook(event, size=610_000) == ""
    assert asked_nothing(world)
    assert world.marker_path().read_bytes() == before

    at(world, until)
    out = world.hook(event, size=610_000)

    assert noticed(out) if event == "PostToolUse" else held(out, NOTICE)
    assert len(world.timer_calls()) == len(world.calls()) == 1
    marker = world.marker()
    assert (marker["phase"], marker["noticed_at"]) == ("noticed", until)
    assert "until" not in marker and "replaced_at" not in marker


@pytest.mark.parametrize(
    "answer",
    [
        {"exit": 1},
        {"sleep": 5},
        {"out": "not json"},
        {"out": ""},
        {"out": []},
        {"out": {"logical_id": "x"}},
        {"out": {"handover_at": "soon"}},
        {"out": {"handover_at": 5}},
        {"out": {"handover_at": "2027-01-01T00:00:00"}},
        "gone",
    ],
)
def test_no_usable_answer_means_waiting_five_minutes(world, answer):
    rig_program = world.root / "bin" / "rig"
    kept = rig_program.read_text()
    if answer == "gone":
        rig_program.unlink()
    else:
        world.monkeypatch.setattr(seat_handover, "STATUS_LIMIT_SECONDS", 0.5)
        status_answers(world, answer)

    began = time.monotonic()
    assert world.hook(size=601_000) == ""

    assert time.monotonic() - began < 3
    assert world.marker() == waiting(
        transcript_path=str(world.transcript), until=NOW + 300
    )
    rig_program.write_text(kept)
    rig_program.chmod(0o755)
    replaced(world, None)
    forget(world)
    at(world, NOW + 240)
    assert world.hook(size=601_000) == ""
    assert asked_nothing(world)
    at(world, NOW + 300)
    assert noticed(world.hook(size=601_000))


def test_a_compaction_inside_the_window_keeps_the_waiting_marker(world):
    replaced(world, NOW - 600)
    world.hook(size=601_000)
    until = world.marker()["until"]
    before = world.marker_path().read_bytes()
    forget(world)

    assert world.hook(size=40_000) == ""
    assert world.marker_path().read_bytes() == before

    at(world, until)
    assert world.hook(size=40_000) == ""
    assert not world.marker_path().exists()
    assert asked_nothing(world)


@pytest.mark.parametrize(
    "recap, extra, size",
    [
        (None, {}, 601_000),
        (NOW - 120, {}, 601_000),
        (None, {"stop_hook_active": True}, 601_000),
        (None, {}, 40_000),
    ],
    ids=["no recap", "fresh recap", "after a hold", "under the limit"],
)
def test_a_told_seat_is_let_go_when_the_timer_has_stopped(world, recap, extra, size):
    world.put_marker(held=True)
    if recap:
        world.recap(recap)
    world.timer("inactive", 3)

    assert held(world.stop(size=size, **extra), CARRY_ON)

    assert not world.marker_path().exists()
    assert world.calls() == []
    forget(world)
    out = world.stop(size=40_000)
    assert out == ""


def test_a_told_seat_is_not_held_when_its_marker_cannot_be_removed(world):
    world.put_marker()
    marker_lock(world).close()
    before = world.marker()
    world.timer("inactive", 3)
    world.markers.chmod(0o500)
    try:
        assert world.stop(size=601_000) == ""
    finally:
        world.markers.chmod(0o700)

    assert world.marker() == before


def test_a_turn_ends_as_before_while_the_timer_runs(world):
    world.put_marker()
    world.recap(NOW - 120)

    assert world.stop(size=601_000) == ""

    assert world.marker()["turn_ended_at"] == NOW
    assert world.timer_calls() == [TIMER_ASKED]
    assert world.calls() == []


OLD_FIELDS = {
    "noticed_at": NOW - HOUR - 1,
    "row_sent": True,
    "turn_ended_at": NOW - HOUR,
    "reason": "it isn't running",
    "held": True,
}


@pytest.mark.parametrize("event", EVENTS)
def test_an_old_notice_is_given_again_in_a_new_marker(world, event):
    world.put_marker(**OLD_FIELDS)

    out = world.hook(event, size=601_000)

    assert noticed(out) if event == "PostToolUse" else held(out, NOTICE)
    marker = world.marker()
    assert marker["noticed_at"] == NOW
    assert marker["held"] is (event == "Stop")
    assert not {"row_sent", "turn_ended_at", "reason"} & set(marker)


def test_a_notice_an_hour_old_exactly_is_not_old(world):
    world.put_marker(noticed_at=NOW - HOUR)

    assert world.hook(size=601_000) == ""
    assert asked_nothing(world)


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("phase", ["noticed", "waiting"])
def test_an_old_marker_stays_as_it_is_while_the_timer_is_off(world, event, phase):
    world.put_marker(**OLD_FIELDS, phase=phase, until=NOW - 1)
    before = world.marker_path().read_bytes()
    world.timer("inactive", 3)

    assert world.hook(event, size=601_000) == ""

    assert world.marker_path().read_bytes() == before
    assert world.calls() == []


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("phase", ["started", "given_up"])
@pytest.mark.parametrize("age", [300, 10_000])
def test_a_started_or_given_up_marker_is_never_asked_about(world, event, phase, age):
    world.put_marker(phase=phase, noticed_at=NOW - age)
    world.timer("inactive", 3)

    assert world.hook(event, size=601_000) == ""
    assert asked_nothing(world)


def around_programs(world, action):
    """Run ``action`` with the command inside each run of either program."""
    real = subprocess.run
    ran = []

    def run(command, **options):
        result = real(command, **options)
        ran.append(command[0])
        action(command[0])
        return result

    world.monkeypatch.setattr(subprocess, "run", run)
    return ran


@pytest.mark.parametrize("event", EVENTS)
@pytest.mark.parametrize("during", ["systemctl", "rig"])
def test_a_marker_written_while_the_hook_asks_is_left_alone(world, event, during):
    written = []

    def parallel_call(program):
        if program == during:
            world.put_marker(noticed_at=NOW - 1)
            written.append(world.marker_path().read_bytes())

    around_programs(world, parallel_call)

    assert world.hook(event, size=601_000) == ""

    assert [world.marker_path().read_bytes()] == written


def test_what_the_pass_writes_while_a_turns_end_is_asked_about_stays(world):
    world.put_marker()
    world.recap(NOW - 120)
    around_programs(
        world, lambda program: world.put_marker(reason="busy", row_sent=True)
    )

    assert world.stop(size=601_000) == ""

    marker = world.marker()
    assert marker["turn_ended_at"] == NOW
    assert (marker["reason"], marker["row_sent"]) == ("busy", True)


def test_a_handover_that_starts_while_the_timer_is_asked_about_is_left(world):
    world.put_marker()
    world.timer("inactive", 3)
    around_programs(world, lambda program: world.put_marker(phase="started"))

    assert world.stop(size=601_000) == ""

    assert world.marker()["phase"] == "started"


def test_neither_program_runs_under_the_markers_lock(world):
    def free(program):
        with marker_lock(world) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    ran = around_programs(world, free)

    assert noticed(world.hook(size=601_000))
    assert world.stop(size=601_000)

    assert ran == ["systemctl", "rig", "systemctl"]


@pytest.mark.parametrize("code", [0, 3])
def test_nothing_the_programs_print_comes_out(tmp_path, monkeypatch, capfd, code):
    world = World(tmp_path, monkeypatch, capfd)
    world.timer("noise", code, err="noise")
    status_answers(
        world, {"out": {"handover_at": None}, "err": "noise"}, {"out": "noise"}
    )

    out = world.hook(size=601_000)

    assert noticed(out) if code == 0 else out == ""


def test_the_hooks_programs_are_given_no_input(world):
    real = subprocess.run
    typed = world.root / "typed"
    typed.write_text("yes\n")
    ctl = world.root / "bin" / "systemctl"
    ctl.write_text(
        ctl.read_text().replace(
            "answer = json",
            '(root / "typed-ctl").write_text(sys.stdin.read())\nanswer = json',
        )
    )
    kept = os.dup(0)
    try:
        with typed.open() as stream:
            os.dup2(stream.fileno(), 0)
            world.hook(size=601_000)
    finally:
        os.dup2(kept, 0)
        os.close(kept)

    assert real is subprocess.run
    assert (world.root / "typed-ctl").read_text() == ""


# The pass and the window


@pytest.mark.parametrize("ago", [1, HOUR - 1, -300])
@pytest.mark.parametrize("which", [0, 1])
def test_a_seat_replaced_within_the_hour_is_not_replaced(world, which, ago):
    world.good()
    lists = [[world.node()], [world.node()]]
    lists[which] = [world.node(handoverAt=stamp(NOW - ago))]
    world.ps(*lists)

    out = world.passes()

    assert_left(world, out, "it was replaced within the last 60 minutes")


@pytest.mark.parametrize("at_", [None, NOW - HOUR])
def test_a_seat_replaced_an_hour_ago_or_never_is_replaced(world, at_):
    world.good()
    world.ps([world.node(handoverAt=at_ and stamp(at_))])

    world.passes()

    assert len(world.handovers()) == 1


@pytest.mark.parametrize("value", ["missing", "soon", 5, "2027-01-01T00:00:00"])
def test_an_unreadable_replacement_time_prevents_the_handover(world, value):
    world.good()
    node = world.node(handoverAt=value)
    if value == "missing":
        del node["handoverAt"]
    world.ps([node])

    out = world.passes()

    assert_left(world, out, "when it was last replaced can't be read")


OLD_NOTICE = {"noticed_at": NOW - HOUR - 1}


@pytest.mark.parametrize(
    "marker, recap, node",
    [
        ({}, True, {}),
        ({}, False, {}),
        ({"turn_ended_at": None}, True, {}),
        ({}, True, {"handoverAt": stamp(NOW - 600)}),
    ],
    ids=["ready", "no recap", "turn not ended", "replaced lately"],
)
def test_an_old_notice_replaces_nothing_and_the_seat_is_told(
    world, marker, recap, node
):
    world.good(**OLD_NOTICE, **marker)
    if not recap:
        world.recap(NOW - 2 * HOUR)
    world.ps([world.node(**node)])

    out = world.passes()

    assert world.sends() == [["send", "--verify", SEAT, CARRY_ON]]
    assert world.handovers() == world.recoveries() == world.rows() == []
    assert not world.marker_path().exists()
    assert out == f"{SEAT}: old marker, told to carry on\n"


def not_tellable(world, why):
    if why == "typed":
        text = {"status": "typed", "confidence": "high"}
        world.answers[f"capture {SEAT}"] = [{"out": {"inputBox": text}}]
    elif why == "busy":
        world.session_file(status="busy")
    elif why == "stopped":
        world.ps([world.node(sessionStatus="exited")])
    elif why == "unverified":
        world.answers["send"] = [{"out": "Sent.\n"}]
    elif why == "slow":
        world.monkeypatch.setattr(seat_handover, "LIMIT_SECONDS", 1)
        world.answers["send"] = [{"sleep": 5}]
    elif why == "home":
        world.answers[f"runtime-home {SEAT}"] = [{"exit": 1}]
    world.save()


WINDOW_REASONS = {
    "typed": "unsent text in its input box",
    "busy": "its session file says busy, not idle",
    "stopped": "it isn't running",
    "unverified": "the carry-on text wasn't confirmed",
    "slow": "the carry-on text wasn't confirmed",
    "home": "its runtime home can't be read",
}


@pytest.mark.parametrize("row_sent", [False, True])
@pytest.mark.parametrize("why", WINDOW_REASONS)
def test_a_seat_that_cannot_be_told_keeps_its_marker(world, why, row_sent):
    world.good(**OLD_NOTICE, **({"row_sent": True} if row_sent else {}))
    not_tellable(world, why)

    out = world.passes()
    world.passes()

    assert f"left {SEAT}: old marker, {WINDOW_REASONS[why]}\n" in out
    assert world.marker()["reason"] == WINDOW_REASONS[why]
    assert world.handovers() == world.recoveries() == []
    assert len(world.rows()) == (0 if row_sent or why == "stopped" else 1)
    if why not in ("unverified", "slow"):
        assert world.sends() == []

    world.monkeypatch.setattr(seat_handover, "LIMIT_SECONDS", 180)
    world.good(**OLD_NOTICE)
    world.session_file()
    forget(world)
    world.passes()

    assert world.sends() == [["send", "--verify", SEAT, CARRY_ON]]
    assert not world.marker_path().exists()


def test_a_marker_written_while_the_text_is_sent_stays(world):
    world.good(**OLD_NOTICE)
    ran = world.during(("send",), lambda: world.put_marker(noticed_at=NOW))

    world.passes()

    assert ran
    assert world.marker()["noticed_at"] == NOW
    assert world.rows() == []


def test_the_carry_on_asks_for_the_runtime_home_as_json(world):
    world.good(**OLD_NOTICE)

    world.passes()

    assert world.args("seat", "runtime-home") == [
        ["seat", "runtime-home", SEAT, "--json"]
    ]


def test_the_carry_on_reads_the_seats_own_runtime_home(world):
    world.good(**OLD_NOTICE)
    other = world.root / "other-claude"
    world.session_file(status="busy", home=other)
    runtime_home(home=str(other))(world)

    out = world.passes()

    assert f"left {SEAT}: old marker, its session file says busy, not idle\n" in out
    assert world.sends() == []


def test_a_notice_an_hour_old_exactly_is_still_acted_on(world):
    world.good(noticed_at=NOW - HOUR)

    world.passes()

    assert len(world.handovers()) == 1


def test_an_old_given_up_marker_still_gets_its_row_and_stays(world):
    world.good(phase="given_up", noticed_at=NOW - 2 * HOUR)

    world.passes()

    assert len(world.rows()) == 1
    assert world.sends() == []
    assert world.marker()["phase"] == "given_up"


@pytest.mark.parametrize("ago", [10, 2 * HOUR])
def test_a_started_handover_is_told_inside_the_window(world, ago):
    world.good(phase="started", started_at=NOW - ago, noticed_at=NOW - ago, starts=1)
    lately = stamp(NOW - 10)
    world.ps([world.node(resumeToken=NEW_SID, handoverAt=lately)])

    world.passes()

    assert [send[:3] for send in world.sends()] == [["send", "--verify", SEAT]]
    assert world.sends()[0][3] != CARRY_ON


@pytest.mark.parametrize("status", ["running", "exited"])
@pytest.mark.parametrize("ago", [10, 2 * HOUR])
def test_a_failed_handover_is_recovered_at_any_age(world, ago, status):
    world.good(
        phase="started",
        started_at=NOW - ago,
        noticed_at=NOW - ago - 60,
        starts=1,
        answer={"ok": False, "code": "x", "noEffect": False},
    )
    world.ps([world.node(handoverAt=stamp(NOW - 10), sessionStatus=status)])

    world.passes()

    assert len(world.recoveries()) == 1


def full_again(world, seat=SEAT, **fields):
    """A seat that filled again ten minutes after it was replaced."""
    world.good(seat=seat)
    fields = {
        "phase": "waiting",
        "noticed_at": NOW,
        "replaced_at": NOW - 600,
        "until": NOW + 3000,
        **fields,
    }
    world.put_marker(seat, **{k: v for k, v in fields.items() if v is not None})


@pytest.mark.parametrize("seat, to", [(SEAT, OPERATOR), (OPERATOR, OWNER)])
def test_a_seat_that_fills_again_gives_one_row(world, seat, to):
    full_again(world, seat)

    world.passes()
    world.passes()

    (row,) = world.rows()
    args = row["args"]
    assert args[:-1] == [
        "queue",
        "create",
        "--source",
        "seat-handover",
        "--destination",
        to,
        "--summary",
        f"{seat} filled its context again within an hour of being replaced",
        "--tags",
        "seat-handover",
        "--body-file",
    ]
    assert row["body"] == (
        f"The seat {seat} reached 601000 tokens again. It was replaced at "
        "2027-01-15 07:50 UTC and filled 10 minutes later.\n\n"
        "It wasn't told to stop. It carries on, and nothing else stops it before its context is full.\n"
        "The window ends at 2027-01-15 08:50 UTC.\n"
    )
    assert world.handovers() == world.sends() == []
    assert world.marker(seat)["row_sent"] is True


def test_a_row_about_a_seat_that_filled_again_is_tried_again(world):
    full_again(world)
    world.answers["queue"] = [{"exit": 1}, {"out": "qitem-1"}]
    world.save()

    for _ in range(3):
        world.passes()

    assert len(world.rows()) == 2


def test_a_waiting_marker_with_no_replacement_time_gives_no_row(world):
    full_again(world, replaced_at=None, noticed_at=NOW - 1800, until=NOW + 60)

    world.passes()

    assert world.calls()[1:] == []
    assert world.marker()["phase"] == "waiting"


def test_an_old_waiting_marker_is_removed_with_no_row(world):
    full_again(world, until=NOW)

    out = world.passes()

    assert out == f"{SEAT}: its wait is over, marker removed\n"
    assert not world.marker_path().exists()
    assert world.rows() == world.sends() == world.handovers() == []


def test_a_notice_written_while_a_wait_is_removed_stays(world):
    full_again(world, until=NOW)
    lock = marker_lock(world)
    fcntl.flock(lock, fcntl.LOCK_EX)

    def write_a_notice():
        world.put_marker(noticed_at=NOW)
        lock.close()

    timer = threading.Timer(0.3, write_a_notice)
    timer.start()

    world.passes()

    timer.join()
    assert world.marker()["phase"] == "noticed"


@pytest.mark.parametrize("nodes", [[{"resumeToken": NEW_SID}], []])
def test_a_waiting_marker_goes_with_its_session(world, nodes):
    full_again(world)
    world.ps([world.node(**changes) for changes in nodes])

    world.passes()

    assert not world.marker_path().exists()
    assert world.rows() == world.sends() == []


@pytest.mark.parametrize(
    "marker, why, says",
    [
        (
            {"phase": "noticed", "noticed_at": NOW - HOUR - 1},
            None,
            "old marker, would send the carry-on text",
        ),
        (
            {"phase": "noticed", "noticed_at": NOW - HOUR - 1},
            "busy",
            "old marker, would not send the carry-on text yet: "
            "its session file says busy, not idle",
        ),
        (
            {"phase": "waiting", "until": NOW},
            None,
            "would remove its marker, its wait is over",
        ),
        (
            {"phase": "waiting", "until": NOW + 60, "replaced_at": NOW - 3540},
            None,
            "waiting, would create its row",
        ),
        (
            {"phase": "waiting", "until": NOW + 60},
            None,
            "waiting, nothing to do",
        ),
        (
            {
                "phase": "waiting",
                "until": NOW + 60,
                "replaced_at": NOW - 3540,
                "row_sent": True,
            },
            None,
            "waiting, nothing to do",
        ),
    ],
)
def test_a_dry_run_says_what_the_guard_would_do(world, marker, why, says):
    world.good(**marker)
    if why:
        not_tellable(world, why)
    before = world.marker_path().read_bytes()

    _, out = world.run("--dry-run")

    assert out == f"{SEAT}: {says}\n"
    assert world.marker_path().read_bytes() == before
    assert world.sends() == world.rows() == world.handovers() == []


def test_a_dry_run_names_the_window_for_a_ready_seat(world):
    world.good()
    world.ps([world.node(handoverAt=stamp(NOW - 600))])

    _, out = world.run("--dry-run")

    assert out == f"left {SEAT}: it was replaced within the last 60 minutes\n"


def test_the_successor_of_a_replaced_seat_carries_on_for_an_hour(world):
    world.good(turn_ended_at=None)
    world.marker_path().unlink()
    assert noticed(world.hook(size=601_000))
    world.recap(NOW + 10)
    at(world, NOW + 20)
    assert world.stop(size=601_000) == ""
    world.write_transcript(user(when=NOW - 500), assistant(601_000, when=NOW - 60))
    at(world, NOW + 30)
    world.passes()
    assert len(world.handovers()) == 1

    lately = NOW + 30
    later = NOW + 630
    at(world, later)
    replaced(world, lately)
    successor = world.node(resumeToken=NEW_SID, handoverAt=stamp(lately))
    world.ps([successor])
    assert world.hook(size=601_000, sid=NEW_SID) == ""
    world.passes()
    world.passes()
    assert len(world.handovers()) == 1
    assert len(world.rows()) == 1

    at(world, lately + HOUR)
    assert noticed(world.hook(size=601_000, sid=NEW_SID))
    world.recap(lately + HOUR + 10)
    at(world, lately + HOUR + 20)
    assert world.stop(size=601_000, sid=NEW_SID) == ""
    world.write_transcript(user(when=NOW - 500), assistant(601_000, when=NOW - 60))
    world.session_file(sid=NEW_SID)
    world.passes()
    assert len(world.handovers()) == 2
