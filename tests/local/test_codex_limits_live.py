"""L1-L3 and the Claude side of L8 against a disposable codex-limits-test-* rig.

Set CODEX_LIMITS_LIVE=1, CODEX_LIMITS_LIVE_CASE=L1|L2|L3|L8,
CODEX_LIMITS_LIVE_RIG, CODEX_LIMITS_LIVE_SEAT, and CODEX_LIMITS_LIVE_RIGS_DIR.
For L1, set CODEX_LIMITS_LIVE_ROW to a claimed in-progress row. Before L2,
close that row and wait for the seat to be idle. Before L3, stop the seat.
For L8, set CODEX_LIMITS_LIVE_ROW to a claimed in-progress hold row and
save the Claude process line before closing it and running the return pass.
Each test changes only the named disposable seat and temporary rollout home.
"""

import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone

import pytest

from tools import codex_limits


pytestmark = pytest.mark.skipif(
    os.environ.get("CODEX_LIMITS_LIVE") != "1",
    reason="set CODEX_LIMITS_LIVE=1 for an owner-run disposable rig check",
)


def command(*args):
    result = subprocess.run(
        args, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True
    )
    return result.stdout


def live_setup(case):
    if os.environ.get("CODEX_LIMITS_LIVE_CASE") != case:
        pytest.skip(f"select {case} with CODEX_LIMITS_LIVE_CASE")
    rig_name = os.environ["CODEX_LIMITS_LIVE_RIG"]
    seat_name = os.environ["CODEX_LIMITS_LIVE_SEAT"]
    rigs_dir = os.environ["CODEX_LIMITS_LIVE_RIGS_DIR"]
    assert rig_name.startswith("codex-limits-test-"), "use a disposable rig"
    assert seat_name.endswith(f"@{rig_name}")
    entries = codex_limits.seats()
    seat = next(item for item in entries if item["canonicalSessionName"] == seat_name)
    assert seat["rigName"] == rig_name
    assert any(
        item["rigName"] == rig_name and item["logicalId"].endswith(".owner")
        for item in entries
    )
    return seat, rigs_dir


def rollout(tmp_path, used, reset):
    home = tmp_path / "codex"
    sessions = home / "sessions" / "2026" / "12" / "11"
    sessions.mkdir(parents=True)
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "limit_id": "codex",
                "primary": {
                    "used_percent": used,
                    "resets_at": int(reset.timestamp()),
                    "window_minutes": 300,
                },
                "secondary": None,
            },
        },
    }
    (sessions / "rollout-live.jsonl").write_text(
        json.dumps(entry) + "\n", encoding="utf-8"
    )
    return home


def wait_runtime(seat_name, runtime):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        entries = codex_limits.seats()
        row = next(
            item for item in entries if item["canonicalSessionName"] == seat_name
        )
        if row["runtime"] == runtime:
            return row
        time.sleep(0.5)
    pytest.fail(f"{seat_name} did not reach {runtime}")


def test_l1_limited_seat_moves_to_claude_and_notes_row(tmp_path):
    seat, rigs_dir = live_setup("L1")
    assert seat["runtime"] == "codex" and seat["sessionStatus"] == "running"
    row_id = os.environ["CODEX_LIMITS_LIVE_ROW"]
    row = json.loads(command("rig", "queue", "show", row_id, "--full", "--json"))
    assert (
        row["state"] == "in-progress"
        and row["destinationSession"] == seat["canonicalSessionName"]
    )
    home = rollout(tmp_path, 100, datetime.now(timezone.utc) + timedelta(minutes=10))
    assert (
        codex_limits.main(
            [
                "pass",
                "--codex-home",
                str(home),
                "--rigs-dir",
                rigs_dir,
                "--rig",
                seat["rigName"],
            ]
        )
        == 0
    )
    wait_runtime(seat["canonicalSessionName"], "claude-code")
    transitions = json.loads(
        command("rig", "queue", "transitions", row_id, "--full", "--json")
    )
    assert any(
        item.get("actorSession") == "codex-limits@external"
        and "claude-code" in item.get("transitionNote", "")
        for item in transitions
    )


def test_l2_clear_usage_moves_idle_seat_back_to_codex(tmp_path):
    seat, rigs_dir = live_setup("L2")
    assert seat["runtime"] == "claude-code" and seat["sessionStatus"] == "running"
    assert seat["activity"] == "idle" and seat["assignedWorkCount"] == 0
    home = rollout(tmp_path, 0, datetime.now(timezone.utc) + timedelta(hours=5))
    assert (
        codex_limits.main(
            [
                "pass",
                "--codex-home",
                str(home),
                "--rigs-dir",
                rigs_dir,
                "--rig",
                seat["rigName"],
            ]
        )
        == 0
    )
    wait_runtime(seat["canonicalSessionName"], "codex")


def test_l3_stopped_seat_remains_stopped(tmp_path):
    seat, rigs_dir = live_setup("L3")
    assert seat["sessionStatus"] != "running" and seat["intentionallyStopped"] is True
    before_runtime = seat["runtime"]
    home = rollout(tmp_path, 100, datetime.now(timezone.utc) + timedelta(minutes=10))
    assert (
        codex_limits.main(
            [
                "pass",
                "--codex-home",
                str(home),
                "--rigs-dir",
                rigs_dir,
                "--rig",
                seat["rigName"],
            ]
        )
        == 0
    )
    entries = codex_limits.seats()
    after = next(
        item
        for item in entries
        if item["canonicalSessionName"] == seat["canonicalSessionName"]
    )
    assert after["sessionStatus"] == seat["sessionStatus"]
    assert after["runtime"] == before_runtime
    assert after["intentionallyStopped"] is True


def test_l8_claude_tier_on_move(tmp_path, capsys):
    seat, rigs_dir = live_setup("L8")
    assert seat["runtime"] == "codex" and seat["sessionStatus"] == "running"
    row_id = os.environ["CODEX_LIMITS_LIVE_ROW"]
    row = json.loads(command("rig", "queue", "show", row_id, "--full", "--json"))
    assert row["state"] == "in-progress"
    assert row["destinationSession"] == seat["canonicalSessionName"]
    home = rollout(tmp_path, 100, datetime.now(timezone.utc) + timedelta(minutes=10))
    assert (
        codex_limits.main(
            [
                "pass",
                "--codex-home",
                str(home),
                "--rigs-dir",
                rigs_dir,
                "--rig",
                seat["rigName"],
                "--claude-model",
                "claude-sonnet-5-6",
                "--claude-effort",
                "medium",
            ]
        )
        == 0
    )
    after = wait_runtime(seat["canonicalSessionName"], "claude-code")
    assert after["model"] == "claude-sonnet-5-6"
    output = capsys.readouterr().out
    assert (
        f"Moved {seat['canonicalSessionName']} to claude-code (claude-sonnet-5-6):"
        in output
    )
    held = json.loads(command("rig", "queue", "show", row_id, "--full", "--json"))
    assert held["state"] == "in-progress"
