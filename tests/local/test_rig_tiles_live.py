"""Owner-run herdr checks for the tile reconciler.

Run only against an existing throwaway rig with at least one running agent seat
(claude-code or codex) and one running terminal seat, and an isolated herdr
server. Set RIG_TILES_LIVE=1, RIG_TILES_LIVE_RIG=<throwaway rig name>, and
RIG_TILES_LIVE_HERDR_SESSION=<isolated session name>. These tests stop and
relaunch the agent seat and restart that herdr session. Never use a production
rig or the default herdr session.
"""

import json
import os
import queue
import signal
import subprocess
import threading
import time

import pytest

from tools import rig_tiles


pytestmark = pytest.mark.skipif(
    os.environ.get("RIG_TILES_LIVE") != "1", reason="set RIG_TILES_LIVE=1 to run"
)


def _call(*argv):
    result = subprocess.run(argv, check=True, capture_output=True, text=True)
    return result.stdout


def _herdr(session, *argv):
    return json.loads(_call("herdr", "--session", session, *argv))["result"]


def _until(check, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.2)
    pytest.fail(f"condition did not become true within {seconds} seconds")


@pytest.fixture(scope="module")
def live():
    rig = os.environ["RIG_TILES_LIVE_RIG"]
    session = os.environ["RIG_TILES_LIVE_HERDR_SESSION"]
    assert rig.startswith("tile-test-"), "use a throwaway rig named tile-test-*"
    assert session.startswith("rig-tiles-"), (
        "use an isolated herdr session named rig-tiles-*"
    )
    assert session != "default"
    rows = [
        row
        for row in json.loads(_call("rig", "ps", "--nodes", "-A", "--json"))
        if row["rigName"] == rig
    ]
    assert len(rows) >= 2 and all(row["sessionStatus"] == "running" for row in rows)
    agent = next(row for row in rows if row["runtime"] in ("claude-code", "codex"))
    terminal = next(row for row in rows if row["runtime"] == "terminal")
    assert rig_tiles._slug(rig) == rig
    workspaces = _herdr(session, "workspace", "list")["workspaces"]
    matches = [
        w
        for w in workspaces
        if rig_tiles._slug(rig_tiles._label(w, "workspace")) == rig
    ]
    if not matches:
        workspace = _herdr(session, "workspace", "create", "--label", rig)["workspace"]
    else:
        assert len(matches) == 1
        workspace = matches[0]
    seat_labels = {row["logicalId"] for row in rows}
    adapter = rig_tiles.CLIAdapter(session)
    panes = [
        pane
        for pane in adapter.read_herdr()["panes"]
        if pane["workspace_id"] == workspace["workspace_id"]
    ]
    assert not any(
        pane.get("label") in seat_labels
        or any(rig_tiles._attached(pane, row["canonicalSessionName"]) for row in rows)
        for pane in panes
    ), "isolated workspace must start without seat tiles"
    return {
        "rig": rig,
        "session": session,
        "workspace": workspace["workspace_id"],
        "agent": agent,
        "terminal": terminal,
        "adapter": adapter,
    }


def _pane(live, logical):
    panes = [
        pane
        for pane in live["adapter"].read_herdr()["panes"]
        if pane["workspace_id"] == live["workspace"]
    ]
    found = [pane for pane in panes if pane.get("label") == logical]
    assert len(found) == 1, (logical, found)
    return found[0]


def _attached(live, logical, session_name):
    return rig_tiles._attached(_pane(live, logical), session_name)


def test_01_creates_one_tile_per_running_seat(live):
    result = rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    tabs = [
        tab
        for tab in live["adapter"].read_herdr()["tabs"]
        if tab["workspace_id"] == live["workspace"]
    ]
    expected_tabs = [
        spec["label"] for spec in result["desired"][live["agent"]["rigId"]]
    ]
    assert [
        tab.get("label") for tab in tabs if tab.get("label") in expected_tabs
    ] == expected_tabs
    for row in (live["agent"], live["terminal"]):
        logical, name = row["logicalId"], row["canonicalSessionName"]
        pane = _pane(live, logical)
        assert pane["pane_id"]
        _until(lambda: _attached(live, logical, name))
    print(json.dumps({"case": 1, "tabs": [tab.get("label") for tab in tabs]}))


def test_02_busy_pane_keeps_its_foreground_and_screen(live):
    row = live["terminal"]
    pane_id = _pane(live, row["logicalId"])["pane_id"]
    _call(
        "rig",
        "seat",
        "stop",
        row["canonicalSessionName"],
        "--reason",
        "isolated tile test",
    )
    _until(lambda: not _attached(live, row["logicalId"], row["canonicalSessionName"]))
    _call("herdr", "--session", live["session"], "pane", "run", pane_id, "sleep 600")

    def foreground_sleep():
        info = _herdr(live["session"], "pane", "process-info", "--pane", pane_id)[
            "process_info"
        ]
        return next(
            (
                process["pid"]
                for process in info["foreground_processes"]
                if process.get("argv", [None])[0] == "sleep"
            ),
            None,
        )

    sleep_pid = _until(foreground_sleep)
    before_screen = _call(
        "herdr",
        "--session",
        live["session"],
        "pane",
        "read",
        pane_id,
        "--format",
        "text",
    )
    try:
        _call("rig", "launch", live["rig"], row["logicalId"])
        _until(
            lambda: any(
                r["canonicalSessionName"] == row["canonicalSessionName"]
                and r["sessionStatus"] == "running"
                for r in live["adapter"].read_rig_ps()
            )
        )
        for now in (100, 200, 300):
            result = rig_tiles.reconcile(
                live["adapter"], now=now, launched=(row["canonicalSessionName"],)
            )
            assert {"seat": row["logicalId"], "reason": "pane busy"} in result["issues"]
            assert foreground_sleep() == sleep_pid
        screen = _call(
            "herdr",
            "--session",
            live["session"],
            "pane",
            "read",
            pane_id,
            "--format",
            "text",
        )
        assert screen == before_screen
        print(json.dumps({"case": "L1", "pane_id": pane_id, "sleep_pid": sleep_pid}))
    finally:
        os.kill(sleep_pid, signal.SIGTERM)
        _until(lambda: not foreground_sleep())
        rig_tiles.reconcile(
            live["adapter"],
            now=time.monotonic(),
            launched=(row["canonicalSessionName"],),
        )
        _until(lambda: _attached(live, row["logicalId"], row["canonicalSessionName"]))


def test_03_plain_relaunch_repairs_same_pane(live):
    row = live["agent"]
    logical, name = row["logicalId"], row["canonicalSessionName"]
    before = _pane(live, logical)["pane_id"]
    _call("rig", "seat", "stop", name, "--reason", "isolated tile test")
    _until(lambda: not _attached(live, logical, name))
    _call("rig", "launch", live["rig"], logical)
    _until(
        lambda: any(
            r["canonicalSessionName"] == name and r["sessionStatus"] == "running"
            for r in live["adapter"].read_rig_ps()
        )
    )
    rig_tiles.reconcile(live["adapter"], now=time.monotonic(), launched=(name,))
    assert _pane(live, logical)["pane_id"] == before
    _until(lambda: _attached(live, logical, name))
    print(json.dumps({"case": 3, "pane_id": before, "reattached": True}))


def test_04_herdr_events_hold_one_subscription(live):
    wakes = queue.Queue()
    started = time.monotonic()
    threading.Thread(
        target=rig_tiles._herdr_events, args=(wakes, live["adapter"]), daemon=True
    ).start()
    pane_id = _herdr(
        live["session"],
        "tab",
        "create",
        "--workspace",
        live["workspace"],
        "--label",
        "L1 events",
        "--no-focus",
    )["root_pane"]["pane_id"]
    _call("herdr", "--session", live["session"], "pane", "rename", pane_id, "l1 events")
    time.sleep(1)
    _call("herdr", "--session", live["session"], "pane", "run", pane_id, "exit")
    time.sleep(max(0, started + 12 - time.monotonic()))
    seen = [wakes.get_nowait()[0] for _ in range(wakes.qsize())]
    assert seen[:1] == ["herdr-reconnect"], seen
    assert seen.count("herdr-reconnect") == 1, seen
    assert "herdr" in seen[1:], seen
    print(json.dumps({"case": "L1", "pane_id": pane_id, "wakes": seen}))


def test_10_restart_restores_agent_and_repairs_terminal(live):
    agent, terminal = live["agent"], live["terminal"]
    agent_logical, terminal_logical = agent["logicalId"], terminal["logicalId"]
    agent_id = _pane(live, agent_logical)["pane_id"]
    terminal_id = _pane(live, terminal_logical)["pane_id"]
    expected_agent = "codex" if agent["runtime"] == "codex" else "claude"
    _until(lambda: _pane(live, agent_logical).get("agent") == expected_agent)
    rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    assert agent_id in live["adapter"].reported, "agent resume command must be reported"
    assert _pane(live, agent_logical)["report_source"] == "rig-tiles", (
        "the report must belong to the agent process running now"
    )
    _call("herdr", "session", "stop", live["session"])
    server = subprocess.Popen(
        ["herdr", "--session", live["session"], "server"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:

        def server_ready():
            if server.poll() is not None:
                pytest.fail(f"isolated herdr server exited {server.returncode}")
            try:
                return _herdr(live["session"], "workspace", "list")
            except subprocess.CalledProcessError:
                return None

        _until(server_ready)

        def panes_restored():
            panes = live["adapter"].read_herdr()["panes"]
            return all(
                any(
                    pane.get("workspace_id") == live["workspace"]
                    and pane.get("label") == logical
                    and pane.get("pane_id") == pane_id
                    for pane in panes
                )
                for logical, pane_id in (
                    (agent_logical, agent_id),
                    (terminal_logical, terminal_id),
                )
            )

        _until(panes_restored)
        assert _pane(live, agent_logical)["pane_id"] == agent_id
        assert _pane(live, terminal_logical)["pane_id"] == terminal_id
        _until(lambda: _attached(live, agent_logical, agent["canonicalSessionName"]))
        assert not _attached(live, terminal_logical, terminal["canonicalSessionName"])
        rig_tiles.reconcile(
            live["adapter"],
            now=time.monotonic(),
            launched=(terminal["canonicalSessionName"],),
        )
        _until(
            lambda: _attached(live, terminal_logical, terminal["canonicalSessionName"])
        )
        print(
            json.dumps(
                {"case": 10, "agent_pane_id": agent_id, "terminal_pane_id": terminal_id}
            )
        )
    finally:
        server.terminate()
        server.wait(timeout=10)
