#!/usr/bin/python3
"""Delete the pytest folders that killed test runs left behind."""

import argparse
from pathlib import Path
import shutil
import tempfile

PROC = Path("/proc")
FIRST_PID_NAMESPACE = "pid:[4026531836]"


def running_pids():
    return set()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pytest-tidy", description=__doc__)
    parser.add_argument("command", choices=("status", "pass"))
    parser.add_argument("--root", type=Path)
    parser.parse_args(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
