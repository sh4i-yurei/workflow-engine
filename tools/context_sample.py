#!/usr/bin/python3
"""Pass a status line's input on, then hand a copy to OpenRig's context collector.

It runs as a pipe stage in front of the status line command, so it writes its input
out before it does anything else, and nothing it does afterwards may be seen.
"""

# Only what passing the input on needs; collecting imports the rest itself.
import os
import sys

STAMP_SECONDS = 60
COLLECTOR_SECONDS = 30
KILL_SECONDS = 5


def stamp_folder():
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "openrig-context-sample")


def state_folder():
    home = os.environ.get("OPENRIG_HOME") or os.path.expanduser("~/.openrig")
    return os.path.join(home, "state")


def due(seat):
    """Claim this minute's start for the seat; False if it has been claimed."""
    import re
    import time

    folder = stamp_folder()
    os.makedirs(folder, mode=0o700, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9@._-]", "_", seat)
    stamp = os.path.join(folder, f"{name}.stamp")
    try:
        age = time.time() - os.stat(stamp).st_mtime
    except FileNotFoundError:
        pass
    else:
        if 0 <= age < STAMP_SECONDS:
            return False
    with open(stamp, "ab"):
        os.utime(stamp)
    return True


def start_collector(data):
    """Start the collector on its own, in a new session, and don't wait for it."""
    import subprocess

    state = state_folder()
    with open(os.memfd_create("openrig-context-sample"), "w+b") as payload:
        payload.write(data)
        payload.seek(0)
        subprocess.Popen(
            [
                "timeout",
                f"--kill-after={KILL_SECONDS}",
                str(COLLECTOR_SECONDS),
                "rig",
                "claude-context-collector",
                os.path.join(state, "context-usage"),
                os.path.join(state, "provider-usage"),
            ],
            stdin=payload,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )


def main():
    data = sys.stdin.buffer.read()
    try:
        # A writer of its own, so a closed reader leaves nothing for Python to
        # flush, and complain about, at exit.
        with open(sys.stdout.fileno(), "wb", closefd=False) as output:
            output.write(data)
    except OSError:
        pass
    seat = os.environ.get("OPENRIG_SESSION_NAME")
    if not seat or not data:
        return
    try:
        if due(seat):
            start_collector(data)
    except Exception:
        # A sample that stops arriving shows up in OpenRig as stale.
        pass


if __name__ == "__main__":
    main()
