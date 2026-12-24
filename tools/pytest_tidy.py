#!/usr/bin/python3
"""Delete the pytest folders that killed test runs left behind."""

import argparse
import contextlib
import fcntl
import getpass
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

PROC = Path("/proc")
# The kernel gives the machine's first pid namespace this fixed inode number.
FIRST_PID_NAMESPACE = "pid:[4026531836]"
RUN_FOLDER = re.compile(r"pytest-[0-9]+|garbage-.+")


class CannotTell(Exception):
    """The running processes can't all be seen, so no lock can be judged."""


@contextlib.contextmanager
def one_at_a_time(root):
    """Wait until no other pytest-tidy is working in root, then hold others off.

    pytest reuses the number of a deleted folder. With two passes at once, the
    second could still have that number on its list and delete the new run.
    """
    handle = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def locks(root):
    """Map each run folder in root to the pid in its lock."""
    if root.is_symlink() or root.stat().st_uid != os.getuid():
        raise CannotTell(f"{root} is a link or belongs to someone else")
    found = {}
    for folder in root.iterdir():
        if folder.is_symlink() or not RUN_FOLDER.fullmatch(folder.name):
            continue
        try:
            found[folder] = int((folder / ".lock").read_text())
        except (OSError, ValueError):
            continue
    return found


def may_be_python(process):
    """Whether the process runs Python, as every pytest does, or won't say."""
    try:
        return os.readlink(process / "exe").rpartition("/")[2].startswith("python")
    except PermissionError:
        return True


def running_pids():
    """Every pid, in any pid namespace, that names one of my Python processes.

    A sandboxed run writes the pid it has inside the sandbox. Those are small
    numbers that browsers and other sandboxes use too, so only Python counts.
    """
    if os.readlink(PROC / "self/ns/pid") != FIRST_PID_NAMESPACE:
        raise CannotTell("inside a sandbox, where other processes are hidden")
    pids = set()
    for process in PROC.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            # A process can give itself a name that isn't valid UTF-8.
            text = (process / "status").read_text(errors="replace")
            status = dict(re.findall(r"^(\w+):(.*)$", text, re.MULTILINE))
            owner = int(status["Uid"].split()[0])
            if owner == os.getuid() and may_be_python(process):
                pids.update(int(pid) for pid in status["NSpid"].split())
        except (FileNotFoundError, ProcessLookupError):
            continue  # it ended while being read
    return pids


def abandoned(root):
    """The folders whose lock names a process that has ended."""
    before = locks(root)
    running = running_pids()
    after = locks(root)
    return sorted(
        folder
        for folder, pid in before.items()
        if after.get(folder) == pid and pid not in running
    )


def open_up(folder):
    folder.chmod(stat.S_IRWXU)
    for entry in folder.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            open_up(entry)


def delete(folder):
    try:
        try:
            shutil.rmtree(folder)
        except PermissionError:
            open_up(folder)
            shutil.rmtree(folder)
    except FileNotFoundError:
        pass  # pytest's own clean-up got there first


def tidy(root, delete_them):
    """Name or delete the abandoned folders; return the exit code."""
    failed = 0
    for folder in abandoned(root):
        if not delete_them:
            print(f"would delete {folder}")
            continue
        try:
            delete(folder)
        except OSError as error:
            failed = 1
            print(f"pytest-tidy: could not delete {folder}: {error}", file=sys.stderr)
        else:
            print(f"deleted {folder}")
    return failed


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pytest-tidy", description=__doc__)
    parser.add_argument("command", choices=("status", "pass"))
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(tempfile.gettempdir()) / f"pytest-of-{getpass.getuser()}",
    )
    args = parser.parse_args(argv)
    if not args.root.exists():
        return 0  # no tests have run yet
    try:
        with one_at_a_time(args.root):
            return tidy(args.root, args.command == "pass")
    except (CannotTell, OSError) as error:
        print(f"pytest-tidy: nothing deleted: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
