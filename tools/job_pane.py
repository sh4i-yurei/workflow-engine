#!/usr/bin/python3
"""Open, run, wait for, and close a job in a herdr pane."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import unicodedata


class JobPaneError(Exception):
    def __init__(self, message, code=1, herdr_code=None):
        super().__init__(message)
        self.code = code
        self.herdr_code = herdr_code


def _fail(message, code=1):
    raise JobPaneError(message, code)


def _herdr(*args, answer=False):
    words = " ".join(args[:2])
    try:
        result = subprocess.run(
            ["herdr", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        _fail("herdr not found on PATH")
    if result.returncode:
        stderr = result.stderr.strip()
        code = None
        message = stderr
        try:
            error = json.loads(stderr)["error"]
            code = error["code"]
            message = error["message"]
        except (ValueError, KeyError, TypeError):
            pass
        raise JobPaneError(f"herdr {words} failed: {message}", herdr_code=code)
    if not answer:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        _fail(f"herdr {words} answered in a shape job-pane doesn't know")


def _field(reply, path, words):
    try:
        value = reply
        for key in path:
            value = value[key]
        return value
    except (KeyError, IndexError, TypeError):
        _fail(f"herdr {words} answered in a shape job-pane doesn't know")


def _seat(value):
    value = value or os.environ.get("OPENRIG_SESSION_NAME")
    if not value:
        _fail("no seat: set OPENRIG_SESSION_NAME or pass --seat <name>@<rig>", 2)
    if value.count("@") != 1 or not all(value.split("@")):
        _fail(f'bad seat "{value}": expected <name>@<rig>', 2)
    return value.split("@")


def _identity(args):
    """The OPENRIG_ variables a plain job gets: its seat's, when the seat is job-pane's own."""
    own = os.environ.get("OPENRIG_SESSION_NAME")
    if args.agent or not own or (args.seat or own) != own:
        return []
    identity = [("OPENRIG_SESSION_NAME", own)]
    node = os.environ.get("OPENRIG_NODE_ID")
    if node:
        identity.append(("OPENRIG_NODE_ID", node))
    for name, value in identity:
        if any(unicodedata.category(char) == "Cc" for char in value):
            _fail(
                f"{name} holds a control character; refusing to type it into a pane", 2
            )
    return identity


def _slug(label):
    label = re.sub(r"\s*\[[^\[\]]*\]$|\s*\([^()]*\)$", "", label)
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")


def _workspace(rig):
    reply = _herdr("workspace", "list", answer=True)
    workspaces = _field(reply, ("result", "workspaces"), "workspace list")
    if not isinstance(workspaces, list):
        _fail("herdr workspace list answered in a shape job-pane doesn't know")
    matches = []
    for workspace in workspaces:
        label = _field(workspace, ("label",), "workspace list")
        wid = _field(workspace, ("workspace_id",), "workspace list")
        if not isinstance(label, str) or not isinstance(wid, str):
            _fail("herdr workspace list answered in a shape job-pane doesn't know")
        if _slug(label) == rig:
            matches.append(wid)
    if not matches:
        _fail(f"no herdr workspace matches rig {rig}", 2)
    if len(matches) > 1:
        _fail(f"{len(matches)} herdr workspaces match rig {rig}", 2)
    return matches[0]


@contextmanager
def _placement_lock():
    with open(__file__, "rb") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _place(workspace, cwd, label):
    reply = _herdr("tab", "list", "--workspace", workspace, answer=True)
    tabs = _field(reply, ("result", "tabs"), "tab list")
    if not isinstance(tabs, list):
        _fail("herdr tab list answered in a shape job-pane doesn't know")
    jobs = []
    for tab in tabs:
        text = _field(tab, ("label",), "tab list")
        tab_id = _field(tab, ("tab_id",), "tab list")
        count = _field(tab, ("pane_count",), "tab list")
        if (
            not isinstance(text, str)
            or not isinstance(tab_id, str)
            or not isinstance(count, int)
        ):
            _fail("herdr tab list answered in a shape job-pane doesn't know")
        match = re.fullmatch(r"jobs(?: ([0-9]+))?", text, re.IGNORECASE)
        if match:
            jobs.append((int(match.group(1) or 1), tab_id, count))
    available = sorted((job for job in jobs if job[2] < 4), key=lambda job: job[0])
    choice = None
    if available:
        reply = _herdr("pane", "list", "--workspace", workspace, answer=True)
        panes = _field(reply, ("result", "panes"), "pane list")
        if not isinstance(panes, list):
            _fail("herdr pane list answered in a shape job-pane doesn't know")
        for _, tab_id, _ in available:
            in_tab = [
                pane
                for pane in panes
                if _field(pane, ("tab_id",), "pane list") == tab_id
            ]
            if not in_tab:
                _fail(f"tab {tab_id} has no panes to split")
            # herdr restores a pane whose saved directory is gone without a scroll
            # field and with restore_error. It counts toward the tab's four panes,
            # but it is never split and never closed here.
            live = []
            for pane in in_tab:
                if "scroll" in pane:
                    live.append(pane)
                elif "restore_error" not in pane:
                    _fail("herdr pane list answered in a shape job-pane doesn't know")
            if live:
                source = max(
                    live,
                    key=lambda pane: _field(
                        pane, ("scroll", "viewport_rows"), "pane list"
                    ),
                )
                choice = (source, "right" if len(in_tab) == 1 else "down")
                break
    if choice is not None:
        source, direction = choice
        pane_id = _field(source, ("pane_id",), "pane list")
        reply = _herdr(
            "pane",
            "split",
            pane_id,
            "--direction",
            direction,
            "--ratio",
            "0.5",
            "--cwd",
            cwd,
            "--no-focus",
            answer=True,
        )
        new_pane = _field(reply, ("result", "pane", "pane_id"), "pane split")
    else:
        tab_label = "Jobs" if not jobs else f"Jobs {max(job[0] for job in jobs) + 1}"
        reply = _herdr(
            "tab",
            "create",
            "--workspace",
            workspace,
            "--label",
            tab_label,
            "--cwd",
            cwd,
            "--no-focus",
            answer=True,
        )
        new_pane = _field(reply, ("result", "root_pane", "pane_id"), "tab create")
    try:
        _herdr("pane", "rename", new_pane, label)
    except JobPaneError:
        try:
            _herdr("pane", "close", new_pane)
        except JobPaneError:
            pass
        raise
    return new_pane


def _copy_script(script, expected):
    folder = tempfile.mkdtemp(prefix="job-pane-", dir="/tmp")
    try:
        copy = os.path.join(folder, os.path.basename(script))
        shutil.copyfile(script, copy)
        os.chmod(copy, 0o400)
        with open(copy, "rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        if digest != expected.lower():
            _fail(
                f"refused: {script} has sha256 {digest}, expected {expected.lower()}; "
                "no pane opened",
                3,
            )
        return folder, copy
    except BaseException:
        shutil.rmtree(folder)
        raise


def _start(args, command):
    name, rig = _seat(args.seat)
    cwd = os.path.abspath(args.cwd or os.getcwd())
    if not os.path.isdir(cwd):
        _fail(f"no folder {cwd}", 2)
    log = os.path.abspath(args.log)
    if not os.path.isdir(os.path.dirname(log)):
        _fail(f"no folder {os.path.dirname(log)} for the log {log}", 2)
    if not command:
        _fail("no command: put it after --", 2)
    identity = _identity(args)
    token = secrets.token_hex(6)
    folder = None
    if args.expect_sha256 is not None:
        expected = args.expect_sha256
        if re.fullmatch(r"[0-9a-fA-F]{64}", expected) is None:
            _fail(f'bad sha256 "{expected}": expected 64 hex digits', 2)
        if len(command) != 1:
            _fail("--expect-sha256 takes exactly one script after --", 2)
        script = os.path.abspath(command[0])
        if not os.path.isfile(script):
            _fail(f"no script {script}", 2)
        folder, copy = _copy_script(script, expected)
        body = f"/bin/bash {shlex.quote(copy)}"
    else:
        body = shlex.join(command)
    body = "".join(f"{name}={shlex.quote(value)} " for name, value in identity) + body
    quoted_log = shlex.quote(log)
    if folder:
        typed = (
            f"{{ {body}; }} 2>&1 | tee {quoted_log}; "
            "job_pane_rc=${PIPESTATUS[0]}; "
            f"rm -rf -- {shlex.quote(folder)}; "
            f'echo "AGENT-EXIT-{token} rc=$job_pane_rc" | tee -a {quoted_log}'
        )
    else:
        typed = (
            f"{{ {body}; }} 2>&1 | tee {quoted_log}; "
            f'echo "AGENT-EXIT-{token} rc=${{PIPESTATUS[0]}}" | tee -a {quoted_log}'
        )
    # The shell ends, so herdr closes the pane whether or not anyone is waiting. A log that
    # didn't take the end line keeps it: the screen then holds the only copy.
    typed += " && exit"
    pane = None
    try:
        workspace = _workspace(rig)
        label = f"{name}: {args.item} {args.job}"
        with _placement_lock():
            pane = _place(workspace, cwd, label)
        try:
            _herdr(
                "pane",
                "wait-output",
                pane,
                "--regex",
                r"@dev [^]]*\]\$",
                "--timeout",
                "30000",
                answer=True,
            )
        except JobPaneError as error:
            if error.herdr_code == "timeout":
                _fail(f"no shell prompt in pane {pane} after 30 seconds; pane closed")
            raise
        if args.agent:
            _herdr(
                "pane",
                "report-agent",
                pane,
                "--source",
                name,
                "--agent",
                args.agent,
                "--state",
                "working",
            )
        started_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _herdr("pane", "run", pane, typed)
        handle = dict(
            pane_id=pane,
            token=token,
            label=label,
            log=log,
            started_at=started_at,
            agent=args.agent,
        )
        print(json.dumps(handle))
        return handle
    except JobPaneError:
        if pane:
            try:
                _herdr("pane", "close", pane)
            except JobPaneError:
                pass
        if folder:
            shutil.rmtree(folder)
        raise


def _handle(value):
    try:
        handle = json.loads(value)
        if not isinstance(handle, dict):
            raise ValueError
        if any(
            not isinstance(handle.get(key), str) or not handle[key]
            for key in ("pane_id", "token", "label", "log", "started_at")
        ):
            raise ValueError
        if "agent" not in handle or handle["agent"] not in (None, "claude", "codex"):
            raise ValueError
        return handle
    except (ValueError, TypeError):
        _fail("bad handle; expected the JSON line job-pane start printed", 2)


def _end_line(handle):
    """Match this job's end line, which may follow the job's last words on one line."""
    return rf"AGENT-EXIT-{re.escape(handle['token'])} rc=([0-9]+)"


def _log_rc(handle):
    pattern = re.compile(_end_line(handle) + "$")
    try:
        # A job's output can be any bytes.
        with open(handle["log"], encoding="utf-8", errors="replace") as file:
            for line in file:
                match = pattern.search(line.rstrip("\n"))
                if match:
                    return int(match.group(1))
    except (OSError, ValueError):
        pass
    return None


def _wait(handle, timeout):
    args = [
        "pane",
        "wait-output",
        handle["pane_id"],
        "--regex",
        f"AGENT-EXIT-{handle['token']} rc=[0-9]+",
        "--source",
        "recent-unwrapped",
    ]
    if timeout is not None:
        args += ["--timeout", str(timeout * 1000)]
    try:
        reply = _herdr(*args, answer=True)
        line = _field(reply, ("result", "matched_line"), "pane wait-output")
        match = re.search(_end_line(handle), line)
        if not match:
            _fail("herdr pane wait-output answered in a shape job-pane doesn't know")
        outcome = {"outcome": "finished", "rc": int(match.group(1))}
    except JobPaneError as error:
        if error.herdr_code == "timeout":
            outcome = {"outcome": "timed_out"}
        elif error.herdr_code == "pane_not_found":
            rc = _log_rc(handle)
            outcome = (
                {"outcome": "pane_gone"}
                if rc is None
                else {"outcome": "finished", "rc": rc}
            )
        else:
            raise
    print(json.dumps(outcome))
    return outcome


def _close(handle, seat):
    name, _ = _seat(seat)
    pane = handle["pane_id"]
    try:
        reply = _herdr("pane", "get", pane, answer=True)
    except JobPaneError as error:
        if error.herdr_code == "pane_not_found":
            return
        raise
    label = _field(reply, ("result", "pane"), "pane get").get("label")
    if not isinstance(label, str) or not label.startswith(f"{name}: "):
        _fail(
            f'refused: pane {pane} is labelled "{label or ""}", not one of {name}\'s', 2
        )
    actions = []
    if handle["agent"]:
        actions = [
            (
                "pane",
                "report-agent",
                pane,
                "--source",
                name,
                "--agent",
                handle["agent"],
                "--state",
                "idle",
            ),
            (
                "pane",
                "release-agent",
                pane,
                "--source",
                name,
                "--agent",
                handle["agent"],
            ),
        ]
    actions.append(("pane", "close", pane))
    for action in actions:
        try:
            _herdr(*action)
        except JobPaneError as error:
            if error.herdr_code == "pane_not_found":
                return
            raise


def _positive(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            "must be a whole number of 1 or more"
        ) from None
    if number < 1:
        raise argparse.ArgumentTypeError("must be a whole number of 1 or more")
    return number


def _parser():
    parser = argparse.ArgumentParser(prog="job-pane")
    sub = parser.add_subparsers(dest="verb", required=True)
    for verb in ("start", "run"):
        p = sub.add_parser(verb)
        p.add_argument("--agent", choices=("claude", "codex"))
        p.add_argument("--cwd")
        p.add_argument("--seat")
        p.add_argument("--expect-sha256")
        p.add_argument("item")
        p.add_argument("job")
        p.add_argument("log")
    p = sub.add_parser("wait")
    p.add_argument("--timeout-seconds", type=_positive)
    p.add_argument("handle")
    p = sub.add_parser("close")
    p.add_argument("--seat")
    p.add_argument("handle")
    return parser


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in argv:
        before, command = argv[: argv.index("--")], argv[argv.index("--") + 1 :]
        if before and before[0] in ("wait", "close"):
            print(f"job-pane: {before[0]} takes no command", file=sys.stderr)
            return 2
        argv = before
    try:
        args = _parser().parse_args(argv)
        if args.verb in ("start", "run"):
            handle = _start(args, command)
            if args.verb == "start":
                return 0
            outcome = _wait(handle, None)
            if outcome["outcome"] == "pane_gone":
                _fail(
                    f"pane {handle['pane_id']} closed before the job ended; no end line in {handle['log']}"
                )
            _close(handle, args.seat)
            return outcome["rc"]
        handle = _handle(args.handle)
        if args.verb == "wait":
            _wait(handle, args.timeout_seconds)
        else:
            _close(handle, args.seat)
        return 0
    except JobPaneError as error:
        print(f"job-pane: {error}", file=sys.stderr)
        return error.code


if __name__ == "__main__":
    sys.exit(main())
