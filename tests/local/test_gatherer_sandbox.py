"""Real bubblewrap boundary for the gatherer, run on the laptop."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_gatherer import committed_helper, global_project, global_reads


@pytest.mark.skipif(os.environ.get("GATHERER_BWRAP") != "1", reason="real bubblewrap gate")
def test_s1_real_sandbox_masks_files_and_lists_only_bound_projects(tmp_path):
    home = tmp_path / "home"
    documents = home / "Documents"
    documents.mkdir(parents=True)
    alpha = global_project(documents, "alpha")
    beta = global_project(documents, "beta")
    (alpha / ".env").write_text("hidden\n")
    (beta / "10_Projects").mkdir()
    (beta / "10_Projects/.env").write_text("hidden\n")
    (beta / "50_Personal").mkdir()
    (documents / "zeta").mkdir()
    (documents / "zeta/x").write_text("private\n")
    extra = home / "extra"
    extra.mkdir()
    (extra / ".env").write_text("hidden\n")
    work = home / ".openrig/workspace/workflow-engine/local-helpers"
    work.mkdir(parents=True)
    (home / ".npm-global").mkdir()
    repo = committed_helper(tmp_path, reads=global_reads(extras=("~/extra",), only={"beta": ["10_Projects"]}))
    state = tmp_path / "state/pi/s"
    agent = state / "agent"
    agent.mkdir(parents=True)
    env = dict(os.environ, HOME=str(home), PI_CODING_AGENT_DIR=str(agent), PI_CODING_AGENT_SESSION_DIR=str(state))
    checks = """
set -eu
test "$(pwd)" = "$HOME/.openrig/workspace/workflow-engine/local-helpers"
test "$(ls "$HOME/Documents" | sort | tr '\\n' ' ')" = 'alpha beta '
test ! -e "$HOME/Documents/beta/50_Personal"
test ! -s "$HOME/Documents/alpha/.env"
test ! -s "$HOME/Documents/beta/10_Projects/.env"
test ! -s "$HOME/extra/.env"
! cat "$HOME/Documents/zeta/x" >/dev/null 2>&1
"""
    result = subprocess.run(
        [sys.executable, str(repo / "tools/gatherer.py"), "launch", "--", "sh", "-c", checks],
        cwd=work, env=env, text=True, capture_output=True, check=False, timeout=60,
    )
    assert result.returncode == 0, result.stderr
