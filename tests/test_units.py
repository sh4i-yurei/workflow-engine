"""Boot container unit dependencies."""

from configparser import ConfigParser
from pathlib import Path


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


def test_dev_container_unit_starts_and_owns_the_container():
    config = unit("dev-container.service")
    assert dict(config["Service"]) == {
        "type": "oneshot",
        "remainafterexit": "yes",
        "timeoutstartsec": "20min",
        "execstart": "/usr/bin/distrobox enter dev -- true",
        "execstop": "/usr/bin/podman stop dev",
    }
    assert config["Install"]["WantedBy"] == "default.target"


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
