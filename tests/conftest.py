"""Keep a mutant that mutmut stops for running too long from leaving a core dump.

mutmut stops such a mutant with SIGXCPU, whose default action dumps core. A soft
RLIMIT_CORE of exactly 1 byte makes the kernel skip the dump, including a dump
piped to systemd-coredump, and the process still dies by SIGXCPU, so mutmut's
verdict stays "timeout". mutmut runs pytest once per mutant inside a process it
forked, after setting MUTANT_UNDER_TEST, so ordinary test runs are untouched.
"""

import os
import resource


def pytest_configure(config):
    if not os.environ.get("MUTANT_UNDER_TEST"):
        return
    _soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    if hard != 0:
        resource.setrlimit(resource.RLIMIT_CORE, (1, hard))
