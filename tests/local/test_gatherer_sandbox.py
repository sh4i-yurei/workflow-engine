"""P18: the real bubblewrap launch boundary, run on the laptop."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_gatherer import committed_helper


@pytest.mark.skipif(
    os.environ.get("GATHERER_BWRAP") != "1", reason="real bubblewrap gate"
)
def test_p18_real_sandbox(tmp_path):
    repo = committed_helper(tmp_path)
    state = tmp_path / "state/pi/s"
    agent = state / "agent"
    agent.mkdir(parents=True)
    env = dict(os.environ)
    env.update(
        PI_CODING_AGENT_DIR=str(agent),
        PI_CODING_AGENT_SESSION_DIR=str(state),
        SSH_AUTH_SOCK="secret-socket",
        GH_TOKEN="secret-token",
    )
    checks = """
set -eu
test "$(pwd)" = /var/home/sh4i_yurei/Documents
test -z "${SSH_AUTH_SOCK:-}" && test -z "${GH_TOKEN:-}"
! ls /var/home/sh4i_yurei/Documents/lockbox >/dev/null 2>&1
! ls /var/home/sh4i_yurei/.ssh >/dev/null 2>&1
test ! -e /var/home/sh4i_yurei/Documents/Second_Brain/50_Personal
test ! -e /var/home/sh4i_yurei/Documents/Second_Brain/00_Inbox
test -r /var/home/sh4i_yurei/Documents/Second_Brain/10_Projects
! touch /var/home/sh4i_yurei/Documents/workflow-engine/gatherer-write-check 2>/dev/null
touch "$PI_CODING_AGENT_SESSION_DIR/write-check"
getent hosts wsopticon1.tail4cf2f3.ts.net >/dev/null
"""
    result = subprocess.run(
        [
            sys.executable,
            str(repo / "tools/gatherer.py"),
            "launch",
            "--",
            "sh",
            "-c",
            checks,
        ],
        cwd=Path("/var/home/sh4i_yurei/Documents"),
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert (state / "write-check").exists()
