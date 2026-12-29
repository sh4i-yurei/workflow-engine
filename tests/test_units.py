"""Boot container unit dependencies."""

from configparser import ConfigParser
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
if ROOT.name == "mutants":
    ROOT = ROOT.parent


def unit(name):
    config = ConfigParser(interpolation=None, strict=False)
    path = ROOT / "systemd" / name
    assert path.exists(), name
    with path.open() as stream:
        config.read_file(stream)
    return config


def test_dev_container_unit_runs_while_the_container_runs():
    config = unit("dev-container.service")
    assert dict(config["Service"]) == {
        "type": "simple",
        "timeoutstartsec": "20min",
        "execstartpre": "/usr/bin/distrobox enter dev -- true",
        "execstart": "/usr/bin/podman wait dev",
        "execstop": "/usr/bin/podman stop dev",
        "successexitstatus": "1",
    }
    assert config["Install"]["WantedBy"] == "default.target"


def test_dev_container_unit_neither_lingers_nor_restarts():
    service = unit("dev-container.service")["Service"]
    assert "RemainAfterExit" not in service, service.get("RemainAfterExit")
    assert "Restart" not in service, service.get("Restart")


@pytest.mark.skipif(
    shutil.which("systemd-analyze") is None, reason="systemd-analyze is not on the PATH"
)
def test_dev_container_unit_passes_systemd_verify(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    text = (ROOT / "systemd" / "dev-container.service").read_text()
    for name in ("distrobox", "podman"):
        stand_in = tools / name
        stand_in.write_text("#!/bin/sh\n")
        stand_in.chmod(0o755)
        text = text.replace(f"/usr/bin/{name} ", f"{stand_in} ")
    assert "/usr/bin/" not in text
    copy = tmp_path / "dev-container.service"
    copy.write_text(text)
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "DBUS_SESSION_BUS_ADDRESS"
    }
    env["XDG_RUNTIME_DIR"] = str(runtime)
    result = subprocess.run(
        ["systemd-analyze", "--user", "verify", str(copy)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    report = result.stdout + result.stderr
    assert result.returncode == 0, report
    assert [line for line in report.splitlines() if copy.name in line] == []


def test_host_entrants_require_the_container_unit():
    for name in (
        "rig-tiles.service",
        "codex-limits.service",
        "rig-converge.service",
        "idle-stop.service",
    ):
        config = unit(name)
        assert config["Unit"]["Requires"] == "dev-container.service", name
        assert config["Unit"]["After"] == "dev-container.service", name


def test_idle_stop_unit_runs_one_pass_with_the_protected_rigs():
    config = unit("idle-stop.service")
    assert config["Service"]["Type"] == "oneshot"
    assert (
        config["Service"]["Environment"]
        == unit("codex-limits.service")["Service"]["Environment"]
    )
    assert (
        config["Service"]["ExecStart"]
        == "%h/.local/bin/idle-stop pass --protect-rig hq --protect-rig kernel"
    )


def test_idle_stop_timer_runs_every_minute_and_catches_up():
    config = unit("idle-stop.timer")
    assert config["Timer"]["OnCalendar"] == "*-*-* *:*:00"
    assert config["Timer"]["Persistent"] == "true"
    assert config["Install"]["WantedBy"] == "timers.target"


def test_seat_handover_unit_runs_one_pass_in_the_dev_container():
    config = unit("seat-handover.service")
    assert "600K" in config["Unit"]["Description"]
    assert config["Unit"]["Requires"] == "dev-container.service"
    assert config["Unit"]["After"] == "dev-container.service"
    assert dict(config["Service"]) == {
        "type": "oneshot",
        "environment": "PATH=%h/.npm-global/bin:%h/.local/bin:/usr/local/bin:/usr/bin",
        "execstart": "%h/.local/bin/seat-handover pass",
    }


def test_seat_handover_timer_runs_thirty_seconds_after_each_pass_and_at_boot():
    config = unit("seat-handover.timer")
    assert dict(config["Timer"]) == {
        "onbootsec": "2min",
        "onunitinactivesec": "30s",
        "accuracysec": "5s",
    }
    assert config["Install"]["WantedBy"] == "timers.target"


def test_pytest_tidy_unit_runs_one_pass_with_the_hosts_python():
    config = unit("pytest-tidy.service")
    assert "Requires" not in config["Unit"]
    assert dict(config["Service"]) == {
        "type": "oneshot",
        "execstart": "/usr/bin/python3 %h/.local/bin/pytest-tidy pass",
    }


def test_pytest_tidy_timer_runs_five_minutes_after_each_pass_and_at_boot():
    config = unit("pytest-tidy.timer")
    assert dict(config["Timer"]) == {
        "onbootsec": "5min",
        "onunitinactivesec": "5min",
        "accuracysec": "5s",
    }
    assert config["Install"]["WantedBy"] == "timers.target"
