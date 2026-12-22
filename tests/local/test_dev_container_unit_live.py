"""Builder-run live cases L1-L5 for dev-container.service, against a throwaway container.

The cases never touch the real ``dev`` container or ``dev-container.service``, because
every seat runs inside ``dev``. They create a distrobox container named ``we-unit-live``,
install a copy of the unit with ``dev`` replaced by ``we-unit-live`` in its three exec
lines as the runtime unit ``we-unit-live.service``, and remove both afterwards, even when
a case fails. Inside a container, host commands go through ``distrobox-host-exec``, which
needs the session bus. Run on the host, or from a seat whose bus is disabled, with:

    DEV_CONTAINER_UNIT_LIVE=1 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \\
        python -m pytest -p no:cacheprovider tests/local/test_dev_container_unit_live.py -s

The cases share one container and run in order.
"""

import os
import shlex
import subprocess
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
CONTAINER = "we-unit-live"
UNIT = f"{CONTAINER}.service"
IMAGE = "registry.fedoraproject.org/fedora-toolbox:44"
REAL_UNIT = "dev-container.service"
IN_CONTAINER = Path("/run/.containerenv").exists()

pytestmark = pytest.mark.skipif(
    os.environ.get("DEV_CONTAINER_UNIT_LIVE") != "1",
    reason="set DEV_CONTAINER_UNIT_LIVE=1 to run against a throwaway container",
)


def host(*argv):
    command = ["distrobox-host-exec", *argv] if IN_CONTAINER else list(argv)
    print(f"$ {shlex.join(argv)}")
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )
    for stream in (result.stdout, result.stderr):
        if stream.strip():
            print(stream.rstrip())
    print(f"exit {result.returncode}")
    return result


def systemctl(*args):
    assert REAL_UNIT not in args and "dev" not in args, args
    return host("systemctl", "--user", *args)


def container_state():
    result = host(
        "podman", "container", "inspect", "--format", "{{.State.Status}}", CONTAINER
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def unit_state():
    result = systemctl(
        "show",
        UNIT,
        "-p",
        "ActiveState",
        "-p",
        "SubState",
        "-p",
        "MainPID",
        "-p",
        "Result",
    )
    assert result.returncode == 0, result.stderr
    return dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )


def until(check, seconds, what):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(1)
    pytest.fail(f"{what} did not happen within {seconds} seconds")


def live_unit_text():
    text = (ROOT / "systemd" / REAL_UNIT).read_text()
    for line in (
        "ExecStartPre=/usr/bin/distrobox enter dev -- true",
        "ExecStart=/usr/bin/podman wait dev",
        "ExecStop=/usr/bin/podman stop dev",
    ):
        assert text.count(line + "\n") == 1, line
        text = text.replace(line + "\n", line.replace(" dev", f" {CONTAINER}") + "\n")
    exec_lines = [line for line in text.splitlines() if line.startswith("Exec")]
    assert all(CONTAINER in line.split() for line in exec_lines), exec_lines
    assert not any("dev" in line.split() for line in exec_lines), exec_lines
    return text


@pytest.fixture(scope="module")
def live():
    unit_file = Path(os.environ["XDG_RUNTIME_DIR"]) / "systemd" / "user" / UNIT
    text = live_unit_text()
    exists = host("podman", "container", "exists", CONTAINER)
    assert exists.returncode == 1, f"{CONTAINER} already exists; remove it first"
    assert not unit_file.exists(), f"{unit_file} already exists; remove it first"
    try:
        created = host(
            "distrobox",
            "create",
            "--yes",
            "--no-entry",
            "--name",
            CONTAINER,
            "--image",
            IMAGE,
        )
        assert created.returncode == 0, created.stderr
        unit_file.parent.mkdir(parents=True, exist_ok=True)
        unit_file.write_text(text)
        print(f"-- wrote {unit_file}:\n{text}")
        assert systemctl("daemon-reload").returncode == 0
        yield
    finally:
        print("-- teardown")
        systemctl("stop", UNIT)
        unit_file.unlink(missing_ok=True)
        systemctl("daemon-reload")
        host("distrobox", "rm", "--force", CONTAINER)
        print("-- teardown check")
        host(
            "podman",
            "ps",
            "-a",
            "--filter",
            f"name=^{CONTAINER}$",
            "--format",
            "{{.Names}} {{.State}}",
        )
        systemctl("list-unit-files", UNIT)
        assert host("podman", "container", "exists", CONTAINER).returncode == 1
        assert not unit_file.exists()


def test_l1_start_runs_the_container_and_waits_on_it(live):
    assert container_state() != "running"
    assert systemctl("start", UNIT).returncode == 0
    assert container_state() == "running"
    state = unit_state()
    assert (state["ActiveState"], state["SubState"]) == ("active", "running"), state
    args = host("ps", "-o", "args=", "-p", state["MainPID"]).stdout.split()
    assert Path(args[0]).name == "podman" and args[1:] == ["wait", CONTAINER], args


def test_l2_a_container_stopped_outside_systemd_leaves_the_unit_inactive(live):
    assert host("podman", "stop", CONTAINER).returncode == 0
    # After the main process exits, the unit runs ExecStop= and shows deactivating.
    until(
        lambda: unit_state()["ActiveState"] not in ("active", "deactivating"),
        15,
        "the unit settling after active",
    )
    state = unit_state()
    assert state["ActiveState"] == "inactive", state
    assert container_state() == "exited"


def test_l3_a_dependent_unit_starts_the_container_through_the_unit(live):
    assert unit_state()["ActiveState"] == "inactive"
    assert container_state() == "exited"
    result = host(
        "systemd-run",
        "--user",
        "--wait",
        "--collect",
        "--pipe",
        "--quiet",
        "-p",
        f"Requires={UNIT}",
        "-p",
        f"After={UNIT}",
        "podman",
        "container",
        "inspect",
        "--format",
        "{{.State.Status}}",
        CONTAINER,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "running"
    state = unit_state()
    assert (state["ActiveState"], state["SubState"]) == ("active", "running"), state


def test_l4_stopping_the_unit_stops_the_container(live):
    assert systemctl("stop", UNIT).returncode == 0
    assert container_state() == "exited"
    state = unit_state()
    assert (state["ActiveState"], state["Result"]) == ("inactive", "success"), state
    assert systemctl("start", UNIT).returncode == 0
    assert container_state() == "running"
    # L5 starts from a stopped unit and a stopped container.
    assert systemctl("stop", UNIT).returncode == 0
    assert container_state() == "exited"
    state = unit_state()
    assert (state["ActiveState"], state["Result"]) == ("inactive", "success"), state


def test_l5_the_unit_starts_over_an_already_running_container(live):
    assert unit_state()["ActiveState"] == "inactive"
    assert host("podman", "start", CONTAINER).returncode == 0
    assert host("distrobox", "enter", CONTAINER, "--", "true").returncode == 0
    assert container_state() == "running"
    assert systemctl("start", UNIT).returncode == 0
    state = unit_state()
    assert (state["ActiveState"], state["SubState"]) == ("active", "running"), state
    assert container_state() == "running"
