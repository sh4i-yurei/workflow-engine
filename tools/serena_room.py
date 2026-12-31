"""Limits how many Serenas run at once on the laptop, over every agent's front, with nothing but locked files.

A lock goes with the process that holds it, so a front that is killed leaves nothing to clear up.
"""

import contextlib
import fcntl
import os
import time
from pathlib import Path

FOLDER = Path(f"/run/user/{os.getuid()}/serena-front")  # in memory, this user's own, and the same inside the dev container
LARGE = 500  # TypeScript and JavaScript files: OpenRig has about 5,700, and the largest of the other checkouts has 67
PLACES = {"large": 1, "ordinary": 4}
MEMORY = {"large": 6144, "ordinary": 1024}  # MB for the TypeScript server
WAIT = 180  # seconds for a place. A turn on OpenRig takes about 75, and KEEP comes on top.
KEEP = 30  # seconds after an answer in which a Serena doesn't make room, because an agent thinks between two calls
LOOK = 0.2  # seconds between two looks


class Full(Exception):
    """Every place is taken by a Serena that is answering; its text goes to the agent."""


def kind(count):
    return "large" if count >= LARGE else "ordinary"


def lock(name, how=fcntl.LOCK_EX):
    """An open file with a lock on it, or None when somebody has it."""
    FOLDER.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(FOLDER / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, how | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def take(size, given_up):
    """A place for one Serena of this size, as an open file: closing it gives the place back. None when GIVEN_UP says so."""
    ends, asking = time.monotonic() + WAIT, None
    try:
        while not given_up():
            for n in range(PLACES[size]):
                if (place := lock(f"{size}-{n}")) is not None:
                    return place
            if time.monotonic() > ends:
                many = "the one" if PLACES[size] == 1 else f"all {PLACES[size]}"
                raise Full(f"{many} of the laptop's places for a Serena on a checkout of this size stayed in use for {WAIT} seconds. Try again later, or search the text instead")
            if asking is None:
                asking = lock(f"{size}-wanted")  # an idle Serena sees this and stops
            time.sleep(LOOK)
        return None
    finally:
        if asking is not None:
            os.close(asking)


def wanted(size):
    """Whether somebody waits for a place. A shared lock, so that two that look at once don't see each other."""
    if (fd := lock(f"{size}-wanted", fcntl.LOCK_SH)) is None:
        return True
    os.close(fd)
    return False


@contextlib.contextmanager
def leaving(size):
    """Gives True to one idle Serena at a time, and holds the others back until the one that waited has its place."""
    turn = lock(f"{size}-leaving")
    try:
        yield turn is not None
        ends = time.monotonic() + 5 * LOOK
        while turn is not None and wanted(size) and time.monotonic() < ends:
            time.sleep(LOOK / 4)
    finally:
        if turn is not None:
            os.close(turn)
