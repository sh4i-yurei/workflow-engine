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
import subprocess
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
    matches = [w for w in workspaces if rig_tiles._slug(w["label"]) == rig]
    if not matches:
        workspace = _herdr(session, "workspace", "create", "--label", rig)["workspace"]
    else:
        assert len(matches) == 1
        workspace = matches[0]
    seat_labels = {row["logicalId"] for row in rows}
    panes = _herdr(session, "pane", "list", "--workspace", workspace["workspace_id"])[
        "panes"
    ]
    assert not any(
        pane.get("label") in seat_labels
        or any(
            rig_tiles._attached(
                {
                    "processes": rig_tiles._processes(
                        _herdr(
                            session, "pane", "process-info", "--pane", pane["pane_id"]
                        )
                    )
                },
                row["canonicalSessionName"],
            )
            for row in rows
        )
        for pane in panes
    ), "isolated workspace must start without seat tiles"
    return {
        "rig": rig,
        "session": session,
        "workspace": workspace["workspace_id"],
        "agent": agent,
        "terminal": terminal,
        "adapter": rig_tiles.CLIAdapter(session),
    }


def _pane(live, logical):
    panes = _herdr(live["session"], "pane", "list", "--workspace", live["workspace"])[
        "panes"
    ]
    found = [pane for pane in panes if pane.get("label") == logical]
    assert len(found) == 1, (logical, found)
    return found[0]


def _attached(live, logical, session_name):
    pane = _pane(live, logical)
    info = _herdr(live["session"], "pane", "process-info", "--pane", pane["pane_id"])
    return any(
        "terminal" in process["argv"]
        and "attach" in process["argv"]
        and session_name in process["argv"]
        for process in info["process_info"]["foreground_processes"]
    )


def test_01_creates_one_tile_per_running_seat(live):
    result = rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    tabs = _herdr(live["session"], "tab", "list", "--workspace", live["workspace"])[
        "tabs"
    ]
    expected_tabs = [
        spec["label"] for spec in result["desired"][live["agent"]["rigId"]]
    ]
    assert [
        tab["label"] for tab in tabs if tab["label"] in expected_tabs
    ] == expected_tabs
    for row in (live["agent"], live["terminal"]):
        logical, name = row["logicalId"], row["canonicalSessionName"]
        pane = _pane(live, logical)
        assert pane["pane_id"]
        _until(lambda: _attached(live, logical, name))
    print(json.dumps({"case": 1, "tabs": [tab["label"] for tab in tabs]}))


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


def test_10_restart_restores_agent_and_repairs_terminal(live):
    agent, terminal = live["agent"], live["terminal"]
    agent_logical, terminal_logical = agent["logicalId"], terminal["logicalId"]
    agent_id = _pane(live, agent_logical)["pane_id"]
    terminal_id = _pane(live, terminal_logical)["pane_id"]
    expected_agent = "codex" if agent["runtime"] == "codex" else "claude"
    _until(lambda: _pane(live, agent_logical)["agent"] == expected_agent)
    rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    assert agent_id in live["adapter"].reported, "agent resume command must be reported"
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
