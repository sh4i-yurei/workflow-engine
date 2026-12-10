"""WHEN/THEN cases for the mutant core-dump limit."""

import resource
import site
import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
HARD = resource.getrlimit(resource.RLIMIT_CORE)[1]
MUTANT = "tools.job_pane.x__fail__mutmut_1"
needs_core_limit = pytest.mark.skipif(
    HARD == 0, reason="hard core limit is 0, so no core can be written"
)


def run_probe(tmp_path, node, mutant, start):
    # Keep the user site's packages, such as pytest, now that HOME is a temporary folder.
    env = {
        "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "PYTHONUSERBASE": site.getuserbase(),
    }
    if mutant is not None:
        env["MUTANT_UNDER_TEST"] = mutant
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider",
         f"{TESTS / 'core_limit_probe.py'}::{node}"],
        cwd=TESTS.parent, env=env, capture_output=True, text=True, timeout=60,
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_CORE, start),
    )


def core_line(result):
    return next(
        (line for line in result.stdout.splitlines() if line.startswith("CORE ")),
        "<no CORE line>",
    )


@needs_core_limit
def test_c1_mutant_run_gets_a_one_byte_core_limit(tmp_path):
    result = run_probe(tmp_path, "test_report", MUTANT, (0, HARD))
    assert core_line(result) == f"CORE 1 {HARD} CHILD 1 {HARD}"


def test_c2_ordinary_run_keeps_its_limits(tmp_path):
    result = run_probe(tmp_path, "test_report", None, (0, HARD))
    assert core_line(result) == f"CORE 0 {HARD} CHILD 0 {HARD}"


def test_c3_empty_mutant_name_keeps_its_limits(tmp_path):
    result = run_probe(tmp_path, "test_report", "", (0, HARD))
    assert core_line(result) == f"CORE 0 {HARD} CHILD 0 {HARD}"


def test_c4_zero_hard_limit_is_left_alone(tmp_path):
    result = run_probe(tmp_path, "test_report", MUTANT, (0, 0))
    assert (result.returncode, core_line(result)) == (0, "CORE 0 0 CHILD 0 0")


@needs_core_limit
def test_c5_timed_out_mutant_still_dies_by_sigxcpu(tmp_path):
    result = run_probe(tmp_path, "test_sigxcpu", MUTANT, (0, HARD))
    assert result.returncode == -24
