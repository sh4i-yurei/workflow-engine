"""Run by test_mutant_core_limit.py in its own pytest process; never collected on its own."""

import os
import resource
import signal
import subprocess
import sys


def test_report():
    soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    child = subprocess.run(
        [sys.executable, "-c", "import resource; print(*resource.getrlimit(resource.RLIMIT_CORE))"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    print(f"CORE {soft} {hard} CHILD {child[0]} {child[1]}")


def test_sigxcpu():
    # Signal only once the dump is known to be skipped, so the failing run of
    # this case before the change never leaves a core dump on the machine.
    if resource.getrlimit(resource.RLIMIT_CORE)[0] != 1:
        os._exit(3)
    os.kill(os.getpid(), signal.SIGXCPU)
