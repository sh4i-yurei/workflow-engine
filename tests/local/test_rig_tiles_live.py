"""Owner-run herdr checks for the tile reconciler.

Run only against an existing throwaway rig with at least one running agent seat
(claude-code or codex) and one running terminal seat, and an isolated herdr
server. Set RIG_TILES_LIVE=1, RIG_TILES_LIVE_RIG=<throwaway rig name>, and
RIG_TILES_LIVE_HERDR_SESSION=<isolated session name>. These tests stop and
relaunch the agent seat and restart that herdr session. Never use a production
rig or the default herdr session.
"""

import base64
import json
import os
from pathlib import Path
import queue
import shlex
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


def _serve(session):
    """Start the isolated herdr server and wait until it answers."""
    server = subprocess.Popen(
        ["herdr", "--session", session, "server"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    def server_ready():
        if server.poll() is not None:
            pytest.fail(f"isolated herdr server exited {server.returncode}")
        try:
            return _herdr(session, "workspace", "list")
        except subprocess.CalledProcessError:
            return None

    try:
        _until(server_ready)
    except BaseException:
        _stop(server)
        raise
    return server


def _stop(server):
    server.terminate()
    server.wait(timeout=10)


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


def test_05_idle_tile_is_reported_and_wrong_agent_is_replaced(live):
    row = live["agent"]
    assert row["runtime"] == "claude-code", "use a throwaway Claude agent seat"
    logical, name = row["logicalId"], row["canonicalSessionName"]
    pane_id = _pane(live, logical)["pane_id"]
    terminal = json.loads(_call("rig", "terminal", "status", "--json"))
    socket_path = terminal["tmux"]["socketPath"]

    def session_id():
        return _call(
            "tmux",
            "-S",
            socket_path,
            "display-message",
            "-p",
            "-t",
            name,
            "#{session_id}",
        ).strip()

    before = session_id()
    first = _pane(live, logical)
    assert rig_tiles._attached(first, name)
    group = first["foreground_process_group_id"]
    assert type(group) is int and group > 1 and group != first["shell_pid"]
    os.kill(-group, signal.SIGTERM)
    _until(lambda: rig_tiles._idle_shell(_pane(live, logical)))
    assert {"seat": logical, "reason": "tile not attached"} in rig_tiles.status(
        live["adapter"]
    )
    print(json.dumps({"case": "L1", "pane_id": pane_id, "issue": "tile not attached"}))

    try:
        _call(
            "herdr",
            "--session",
            live["session"],
            "pane",
            "run",
            pane_id,
            f"env HERDR_AGENT=codex rig terminal attach {name}",
        )
        _until(
            lambda: (
                _pane(live, logical).get("agent") == "codex"
                and _attached(live, logical, name)
            )
        )
        retries = {}
        ended = rig_tiles.reconcile(live["adapter"], retries, now=time.monotonic())
        assert {"kind": "end_attach", "pane_id": pane_id, "session": name} in ended[
            "actions"
        ]
        _until(lambda: rig_tiles._idle_shell(_pane(live, logical)))
        attached = rig_tiles.reconcile(live["adapter"], retries, now=time.monotonic())
        assert any(
            action["kind"] == "run" and action["pane_id"] == pane_id
            for action in attached["actions"]
        )
        _until(
            lambda: (
                _pane(live, logical).get("agent") == "claude"
                and _attached(live, logical, name)
            )
        )
        rig_tiles.reconcile(live["adapter"], now=time.monotonic())
        assert _pane(live, logical)["report_source"] == "rig-tiles"
        assert session_id() == before
        assert any(
            r["canonicalSessionName"] == name and r["sessionStatus"] == "running"
            for r in live["adapter"].read_rig_ps()
        )
        print(
            json.dumps(
                {
                    "case": "L2",
                    "pane_id": pane_id,
                    "agent": "claude",
                    "report": "rig-tiles",
                    "session_id": before,
                }
            )
        )
    finally:
        current = _pane(live, logical)
        if current.get("agent") != "claude" or not _attached(live, logical, name):
            if rig_tiles._attached(current, name):
                live["adapter"].apply(
                    {"kind": "end_attach", "pane_id": pane_id, "session": name}
                )
            rig_tiles.reconcile(live["adapter"], now=time.monotonic(), launched=(name,))


def test_06_throwaway_container_unit_serializes_starts():
    root = Path(__file__).resolve().parents[2]
    box = "tile-test-box"
    assert box != "dev"
    unit = "tile-test-dev-container.service"
    dependent = "tile-test-dependent.service"
    log = root / ".tile-test-box-starts.log"
    source = (root / "systemd/dev-container.service").read_text()
    service = (
        source.replace("enter dev -- true", f"enter {box} -- true")
        .replace("stop dev", f"stop {box}")
        .replace(
            "[Service]", f"[Service]\nExecStartPre=/usr/bin/sh -c 'echo start >> {log}'"
        )
    )
    assert service != source and "enter dev -- true" not in service
    dependency = (
        f"[Unit]\nRequires={unit}\nAfter={unit}\n"
        f"[Service]\nType=oneshot\nExecStart=/usr/bin/distrobox enter {box} -- true\n"
    )
    encoded_service = base64.b64encode(service.encode()).decode()
    encoded_dependency = base64.b64encode(dependency.encode()).decode()
    script = f"""
set -euo pipefail
box={shlex.quote(box)}
unit={shlex.quote(unit)}
dependent={shlex.quote(dependent)}
log={shlex.quote(str(log))}
folder="$HOME/.config/systemd/user"
if podman container exists "$box" || test -e "$folder/$unit" || test -e "$folder/$dependent" || test -e "$log"; then
  echo 'throwaway names are already in use' >&2
  exit 1
fi
cleanup() {{
  systemctl --user stop "$dependent" "$unit" >/dev/null 2>&1 || true
  rm -f "$folder/$dependent" "$folder/$unit" "$log"
  systemctl --user daemon-reload
  podman rm -f "$box" >/dev/null 2>&1 || true
}}
trap cleanup EXIT
distrobox create --name "$box" --image registry.fedoraproject.org/fedora-toolbox:44 --yes
distrobox enter "$box" -- true
podman stop "$box" >/dev/null
test "$(podman inspect --format '{{{{.State.Running}}}}' "$box")" = false
mkdir -p "$folder"
printf '%s' {shlex.quote(encoded_service)} | base64 -d > "$folder/$unit"
printf '%s' {shlex.quote(encoded_dependency)} | base64 -d > "$folder/$dependent"
systemctl --user daemon-reload
systemctl --user start "$unit" & first=$!
systemctl --user start "$unit" & second=$!
wait "$first"
wait "$second"
test "$(wc -l < "$log")" -eq 1
echo 'callers=0,0 execstart=1'
test "$(podman inspect --format '{{{{.State.Running}}}}' "$box")" = true
conmon=$(podman inspect --format '{{{{.State.ConmonPid}}}}' "$box")
group=$(cat "/proc/$conmon/cgroup")
case "$group" in *"$unit"*) ;; *) echo "conmon in wrong cgroup: $group" >&2; exit 1;; esac
echo "conmon_cgroup=$group"
systemctl --user start "$dependent"
systemctl --user stop "$dependent"
test "$(podman inspect --format '{{{{.State.Running}}}}' "$box")" = true
echo 'dependent_stopped_box_running=true'
systemctl --user stop "$unit"
test "$(podman inspect --format '{{{{.State.Running}}}}' "$box")" = false
echo 'unit_stopped_box_running=false'
cleanup
trap - EXIT
test ! -e "$folder/$unit" && test ! -e "$folder/$dependent" && test ! -e "$log"
if podman container exists "$box"; then exit 1; fi
echo 'box_and_units_removed=true'
"""
    result = subprocess.run(
        [
            "systemd-run",
            "--user",
            "--wait",
            "--pipe",
            "--collect",
            "--quiet",
            "/usr/bin/bash",
            "-c",
            script,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    print(result.stdout)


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
    server = _serve(live["session"])
    try:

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
        _stop(server)


# --- Slice 04: pod workspaces (L1 to L3) ---
# These run after case 10, with the rig's tiles in the rig workspace, and point
# rig-tiles at a temporary map through RIG_TILES_WORKSPACES. The home label is
# chosen so its slug names no rig. Case 10 stops the server it restarted, so
# pod_server starts one and attaches both seats again before L1.

POD_HOME = "Tile test home"


@pytest.fixture(scope="module")
def pod_server(live):
    """Make sure the isolated herdr server is up, with both seats attached.

    A server that is already running is left as it is and not stopped here. A
    server this fixture starts restores the saved layout; it is stopped after L3.
    """
    try:
        _herdr(live["session"], "workspace", "list")
    except subprocess.CalledProcessError:
        pass
    else:
        yield
        return
    server = _serve(live["session"])
    try:
        agent, terminal = live["agent"], live["terminal"]
        _until(
            lambda: (
                set(_seat_tiles(live)) == {agent["logicalId"], terminal["logicalId"]}
            )
        )
        _until(
            lambda: _attached(live, agent["logicalId"], agent["canonicalSessionName"])
        )
        rig_tiles.reconcile(
            live["adapter"],
            now=time.monotonic(),
            launched=(terminal["canonicalSessionName"],),
        )
        _until(
            lambda: _attached(
                live, terminal["logicalId"], terminal["canonicalSessionName"]
            )
        )
        yield
    finally:
        _stop(server)


@pytest.fixture(scope="module")
def pod_map(tmp_path_factory):
    return tmp_path_factory.mktemp("pod-map") / "workspaces.toml"


def _declare(monkeypatch, path, text):
    path.write_text(text)
    monkeypatch.setenv("RIG_TILES_WORKSPACES", str(path))


def _pods(live):
    desired, _ = rig_tiles._read(live["adapter"])
    return sorted({spec["pod"] for spec in desired[live["agent"]["rigId"]]})


def _pod_map_text(live):
    lines = [f"[{live['rig']}]"]
    lines += [f'{pod} = "{POD_HOME}"' for pod in _pods(live)]
    return "\n".join(lines) + "\n"


def _home(live):
    return [
        w
        for w in live["adapter"].read_herdr()["workspaces"]
        if rig_tiles._slug(rig_tiles._label(w, "workspace"))
        == rig_tiles._slug(POD_HOME)
    ]


def _seat_tiles(live):
    """Each seat's tile, wherever it is: (workspace_id, terminal_id, shell_pid)."""
    found = {}
    for pane in live["adapter"].read_herdr()["panes"]:
        for row in (live["agent"], live["terminal"]):
            if pane.get("label") == row["logicalId"]:
                assert row["logicalId"] not in found, ("duplicate tile", pane)
                found[row["logicalId"]] = (
                    pane["workspace_id"],
                    pane.get("terminal_id"),
                    pane.get("shell_pid"),
                )
    return found


def _still_running(live):
    names = {
        live["agent"]["canonicalSessionName"],
        live["terminal"]["canonicalSessionName"],
    }
    return {
        r["canonicalSessionName"]: r["sessionStatus"]
        for r in live["adapter"].read_rig_ps()
        if r["canonicalSessionName"] in names
    }


def test_11_declared_pod_moves_to_its_own_workspace(
    live, pod_server, pod_map, monkeypatch
):
    assert not _home(live), f"{POD_HOME!r} must not exist before L1"
    before = _seat_tiles(live)
    assert {w for w, _, _ in before.values()} == {live["workspace"]}
    _declare(monkeypatch, pod_map, _pod_map_text(live))
    rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    (home,) = _home(live)
    after = _seat_tiles(live)
    assert {w for w, _, _ in after.values()} == {home["workspace_id"]}
    for logical, (_, terminal_id, shell_pid) in before.items():
        assert after[logical][1:] == (terminal_id, shell_pid), logical
    assert set(_still_running(live).values()) == {"running"}
    # The move gives each pane a new id, so the next pass renews the agent's
    # session report on its new pane (slice 03's rule, unchanged); after that a
    # pass plans nothing.
    agent_pane = next(
        p["pane_id"]
        for p in live["adapter"].read_herdr()["panes"]
        if p.get("label") == live["agent"]["logicalId"]
    )
    second = rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    assert all(
        a["kind"] == "report" and a["pane_id"] == agent_pane for a in second["actions"]
    ), second["actions"]
    third = rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    assert third["actions"] == [], third["actions"]
    print(
        json.dumps(
            {
                "case": "L1",
                "home": home["workspace_id"],
                "tiles": after,
                "second": second["actions"],
            }
        )
    )


def test_12_undeclared_pod_moves_back(live, pod_server, pod_map, monkeypatch):
    (home,) = _home(live)
    before = _seat_tiles(live)
    assert {w for w, _, _ in before.values()} == {home["workspace_id"]}
    _declare(monkeypatch, pod_map, "")
    rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    after = _seat_tiles(live)
    assert {w for w, _, _ in after.values()} == {live["workspace"]}
    for logical, (_, terminal_id, shell_pid) in before.items():
        assert after[logical][1:] == (terminal_id, shell_pid), logical
    _until(lambda: not _home(live))
    assert set(_still_running(live).values()) == {"running"}
    print(json.dumps({"case": "L2", "tiles": after}))


def test_13_missing_home_is_created_with_new_tiles(
    live, pod_server, pod_map, monkeypatch
):
    assert not _home(live)
    # A placeholder tab keeps the rig workspace open once its seat tiles close.
    _herdr(
        live["session"],
        "tab",
        "create",
        "--workspace",
        live["workspace"],
        "--label",
        "L3 keep",
        "--no-focus",
    )
    for logical in (live["agent"]["logicalId"], live["terminal"]["logicalId"]):
        pane_id = _pane(live, logical)["pane_id"]
        _call("herdr", "--session", live["session"], "pane", "close", pane_id)
    _until(lambda: not _seat_tiles(live))
    _declare(monkeypatch, pod_map, _pod_map_text(live))
    result = rig_tiles.reconcile(live["adapter"], now=time.monotonic())
    (home,) = _home(live)
    tabs = [
        tab
        for tab in live["adapter"].read_herdr()["tabs"]
        if tab["workspace_id"] == home["workspace_id"]
    ]
    expected = [spec["label"] for spec in result["desired"][live["agent"]["rigId"]]]
    assert [tab.get("label") for tab in tabs] == expected
    tiles = _seat_tiles(live)
    assert {w for w, _, _ in tiles.values()} == {home["workspace_id"]}
    for row in (live["agent"], live["terminal"]):
        logical, name = row["logicalId"], row["canonicalSessionName"]
        _until(
            lambda logical=logical, name=name: any(
                p.get("label") == logical and rig_tiles._attached(p, name)
                for p in live["adapter"].read_herdr()["panes"]
            )
        )
    print(json.dumps({"case": "L3", "home": home["workspace_id"], "tabs": expected}))
