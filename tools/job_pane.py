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
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata


# The folders a job may write in, one list for all seats, and the log of the jobs that got more.
LIST = "~/.config/openrig-seats/write-folders"
OFF = "limits: off"
LIMITS_LOG = "~/.openrig/state/job-limits"

# A heavy job can fill the laptop, so it waits in its pane until there is room (_turn). Each has a
# ticket in one folder for all seats, and the log tells what the waiting costs.
HEAVY_LOG = "~/.openrig/state/heavy-jobs"
MEMORY = "/proc/meminfo"
ROOM = 6 * 1024**3  # the available memory a heavy job needs
FLOOR = 3 * 1024**3  # and what it still needs when it starts without that
GAP = 120  # seconds after a start, until the load shows what that job takes
PATIENCE = 20 * 60  # seconds the first in line waits for room while no heavy job runs
CEILING = 60 * 60  # and while one does, which may be one that hangs
LOOK = 5  # seconds between two looks
SAY = 10 * 60  # seconds until a waiting job says the same again

# How a command says that it is heavy (_why_heavy).
SHELLS = {"sh", "bash"}
TESTS = {"pytest", "vitest"}  # heavy without a file to test
MUTATION = {"mutmut", "stryker"}  # heavy when they run
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{"}
# The programs that only start another: their options that take a value, and how many words
# stand between those and the command.
WRAPPERS = {
    "command": (set(), 0),
    "env": ({"-u", "--unset", "-C", "--chdir"}, 0),
    "exec": ({"-a"}, 0),
    "flock": ({"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"}, 1),
    "nice": ({"-n", "--adjustment"}, 0),
    "npx": ({"-p", "--package"}, 0),
    "time": ({"-f", "--format", "-o", "--output"}, 0),
    "timeout": ({"-s", "--signal", "-k", "--kill-after"}, 1),
    "vault-run": ({"--env", "--stdin"}, 0),
}
UV_VALUES = {
    "--cache-dir",
    "--config-file",
    "--directory",
    "--env-file",
    "--extra",
    "--from",
    "--group",
    "--index",
    "--index-url",
    "--only-group",
    "--package",
    "--project",
    "--python",
    "-p",
    "--with",
    "--with-editable",
    "--with-requirements",
}
CONFIGURES = {
    "--ignore",
    "--ignore-glob",
    "--deselect",
    "--exclude",
    "-c",
    "--config",
}  # a file after these isn't one to test
TEST_FILE = re.compile(r"\.(py|[cm]?[jt]sx?)$")
# One line of shell. A word is a row of quoted, escaped and plain parts.
TOKEN = re.compile(
    r"""(?P<blank>\s+)|(?P<comment>\#.*)|(?P<redirect>&?[<>]+[&|]?)|(?P<split>[;&|()`]+)"""
    r"""|(?P<word>(?:'[^']*+'|"(?:\\.|[^"\\])*+"|\\.|[^\s'"\\;&|()<>`])++)"""
)
QUOTED = re.compile(r"""'([^']*+)'|"((?:\\.|[^"\\])*+)"|\\(.)""")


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


def _read_list(text, home):
    """The list's folders, and its files that stay read-only: each with ``~`` filled in, as
    written, and with its line. None when the first line turns the limits off."""
    lines = text.split("\n")
    if lines[0] == OFF:
        return None
    folders, kept = [], []
    for number, line in enumerate(lines, 1):
        if not line or line.startswith("#"):
            continue
        written = line.removeprefix("!")
        path = home + written[1:] if written.startswith("~/") else written
        if not path.startswith("/"):
            _fail(f"line {number}: {line}: not a full path")
        path = path.rstrip("/") or "/"
        (kept if written != line else folders).append((path, f"line {number}: {line}"))
    listed = {path for path, _ in folders}
    for path, line in kept:
        if os.path.dirname(path) not in listed:
            _fail(f"{line}: its folder has no line of its own")
    return folders, kept


def _too_wide(path, home):
    """Whether writing here would be no limit at all: the home folder, or a folder above it."""
    return os.path.commonpath([path, home]) == path


def _listed(home):
    """The list as it stands, or None when it turns the limits off."""
    path = os.path.expanduser(LIST)
    try:
        with open(path, encoding="utf-8") as file:
            text = file.read()
    except (OSError, UnicodeError) as error:
        _fail(f"can't read the list {path}: {error}")
    try:
        listed = _read_list(text, home)
        if listed is not None:
            for folder, line in listed[0]:
                if _too_wide(os.path.realpath(folder), os.path.realpath(home)):
                    _fail(f"{line}: the home folder or above it would be no limit at all")
    except JobPaneError as error:
        _fail(f"fault in the list {path}, {error}")
    return listed


def _more_folders(values, cwd):
    """The folders of --write, each as given and at its real place. A relative one counts
    from cwd."""
    home = os.path.realpath(os.path.expanduser("~"))
    found = []
    for value in values:
        path = os.path.realpath(os.path.join(cwd, os.path.expanduser(value)))
        if _too_wide(path, home):
            _fail(f"--write {value}: the home folder or above it would be no limit at all", 2)
        found.append((value, path))
    return found


def _check_more(more, kept):
    """Refuse a --write that is a kept file, or no folder that exists."""
    files = [os.path.realpath(file) for file in kept]
    for value, path in more:
        if path in files:
            _fail(f"--write {value}: {path} is kept read-only", 2)
        if not os.path.isdir(path):
            _fail(f"--write {path}: no such folder", 2)


def _bwrap(folders, kept):
    """The command that runs a job with only these folders writable, up to its ``--``.

    Everything can be read. The kept files are mounted last, so that nothing lifts them.
    """
    program = shutil.which("bwrap")
    if program is None:
        _fail("bwrap not found on PATH")
    run = f"/run/user/{os.getuid()}"
    words = [program, "--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc"]
    words += ["--bind", "/tmp", "/tmp", "--bind-try", run, run]
    for option, paths in (("--bind", folders), ("--ro-bind", kept)):
        for path in paths:
            real = os.path.realpath(path)
            if os.path.exists(real):
                words += [option, real, real]
    return [*words, "--die-with-parent", "--"]


def _try(box, cwd):
    """Run ``true`` with the job's own mounts, so that a mount that fails opens no pane."""
    try:
        result = subprocess.run(
            [*box, "true"], cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", check=False
        )
    except OSError as error:
        _fail(f"bwrap can't be started: {error}")
    if result.returncode:
        _fail(f"bwrap can't set the job's folders up: {result.stderr.strip()}")


def _limits(args, cwd):
    """What the job runs in, and how its label and the log of limits tell of it.

    Returns the words before the command, and the log's fields, or None for an ordinary job.
    """
    if args.no_limits is not None:
        if args.write:
            _fail("--write and --no-limits can't go together", 2)
        if not args.no_limits.strip():
            _fail("--no-limits needs a reason", 2)
        return [], {"limits": "none", "folders": [], "reason": args.no_limits}
    more = _more_folders(args.write, cwd)
    folders_more = [path for _, path in more]
    box = []
    try:
        listed = _listed(os.path.expanduser("~"))
        folders, kept = ([path for path, _ in part] for part in listed or ([], []))
        _check_more(more, kept)
        if listed is not None:
            box = _bwrap([*folders, *folders_more], kept)
            _try(box, cwd)
    except JobPaneError as error:
        if error.code == 2:
            raise
        _fail(f'{error}; no pane opened. Fix it, or run the job with --no-limits "reason"')
    limits = "off" if listed is None else "more" if more else None
    return box, {"limits": limits, "folders": folders_more, "reason": None} if limits else None


def _mark(told):
    """The end of the label of a job with other than the usual limits."""
    if told is None:
        return ""
    if told["limits"] == "none":
        return " [no limits]"
    if told["limits"] == "off":
        return " [limits off]"
    count = len(told["folders"])
    return f" [+{count} folder{'' if count == 1 else 's'}]"


def _record(seat, item, job, told):
    """Add the job to the log of limits: job-pane writes it itself, outside them."""
    now = datetime.now(timezone.utc)
    line = {"time": now.isoformat(timespec="seconds"), "seat": seat, "item": item, "job": job, **told}
    folder = os.path.expanduser(LIMITS_LOG)
    try:
        os.makedirs(folder, exist_ok=True)
        # One write at the end of the file: lines of two jobs can't mix.
        with open(os.path.join(folder, f"{now:%Y-%m}.jsonl"), "ab", buffering=0) as file:
            file.write((json.dumps(line) + "\n").encode())
    except OSError as error:
        print(
            f"job-pane: warning: couldn't write the log of jobs with more than the usual limits: {error}",
            file=sys.stderr,
        )


def _unquoted(word):
    def plain(found):
        single, double, escaped = found.groups()
        if double is not None:
            return re.sub(r'\\([$`"\\])', r"\1", double)
        return escaped if single is None else single

    return QUOTED.sub(plain, word)


def _commands(line):
    """The commands of one line of shell, each as its words. None of them when the line can't be
    read alone, as with a quote that ends on a later line."""
    commands, words, target, at = [], [], False, 0
    while at < len(line):
        token = TOKEN.match(line, at)
        if token is None:
            return []
        at = token.end()
        if token.lastgroup == "word":
            if not target:
                words.append(_unquoted(token[0]))
            target = False
        elif token.lastgroup == "redirect":
            target = True  # the next word names a file or ends a here-document
        elif token.lastgroup == "split":
            commands.append(words)
            words, target = [], False
    return [*commands, words]


def _past_options(words, values):
    """The words after a program's options. ``values`` are the options that take the next word."""
    while words and words[0].startswith("-"):
        if words[0] == "--":
            return words[1:]
        words = words[2 if words[0] in values else 1 :]
    return words


def _shell_args(words):
    """A shell's words after its options, and whether the first of them is a text to run."""
    text = False
    while words and words[0][:1] in ("-", "+") and words[0] != "--":
        option = words[0]
        short = not option.startswith("--")
        text = text or (short and "c" in option)
        takes = option in ("--rcfile", "--init-file") or (short and option[-1] in "oO")
        words = words[2 if takes else 1 :]
    return text, words[1:] if words[:1] == ["--"] else words


def _program(words):
    """The words from the program on that a command really runs: past assignments, the shell's
    own words and the programs that only start another."""
    while words and (words[0] in KEYWORDS or re.match(r"[A-Za-z_]\w*=", words[0])):
        words = words[1:]
    if not words:
        return []
    name = os.path.basename(words[0])
    if re.fullmatch(r"python[0-9.]*", name):
        rest = words[1:]
        while rest and rest[0].startswith("-") and rest[0] != "-c":
            option, rest = rest[0], rest[1:]
            if option in ("-W", "-X"):
                rest = rest[1:]
            elif option.startswith("-m") and option != "-m":
                rest = [option[2:], *rest]  # the module may be joined to its -m
        # The module, or the file of a tool, as a virtual environment's scripts are run.
        return rest
    if name == "uv":
        rest = _past_options(words[1:], UV_VALUES)
        return (
            _program(_past_options(rest[1:], UV_VALUES))
            if rest[:1] == ["run"]
            else words
        )
    if name not in WRAPPERS or (name == "command" and words[1:2] in (["-v"], ["-V"])):
        return words  # ``command -v`` only looks a program up
    values, before = WRAPPERS[name]
    rest = _past_options(words[1:], values)[before:]
    if name == "flock" and rest[:1] in (["-c"], ["--command"]):
        return ["sh", "-c", *rest[1:]]
    return _program(rest)


def _words_why(words):
    """What makes a command heavy by its own words, or None."""
    words = _program(words)
    if not words:
        return None
    name, rest = os.path.basename(words[0]), words[1:]
    if name in SHELLS:
        text, rest = _shell_args(rest)
        if text:
            return _text_why(rest[0]) if rest else None
        return _words_why(rest)  # a script may be heavy by its name
    if name in MUTATION and _past_options(rest, set())[:1] == ["run"]:
        return f"{name} run"
    if name == "rehearse":
        return "the CI rehearsal"
    if name in TESTS and not any(
        TEST_FILE.search(word.partition("::")[0])
        for before, word in zip(words, rest)
        if not word.startswith("-") and before not in CONFIGURES
    ):
        return f"{name} without a file"
    return None


def _text_why(text):
    """What makes a shell text heavy, or None. Each line is read once and by itself."""
    for line in dict.fromkeys(text.replace("\\\n", "").split("\n")):
        for words in _commands(line):
            why = _words_why(words)
            if why:
                return why
    return None


def _why_heavy(command, cwd):
    """What makes a job heavy, or None: its own words, or those of the shell script it runs."""
    why = _words_why(command)
    words = _program(command)
    if why or not words:
        return why
    if os.path.basename(words[0]) in SHELLS:
        text, rest = _shell_args(words[1:])
        if text or not rest:
            return None
        script, first_line = rest[0], ""
    elif "/" in words[0]:
        script, first_line = (
            words[0],
            r"#!.*\b(ba)?sh\b",
        )  # only a shell's script is read as one
    else:
        return None
    script = os.path.join(cwd, script)
    if not os.path.isfile(
        script
    ):  # opening a pipe would wait, or take what the job is to read
        return None
    try:
        with open(script, encoding="utf-8", errors="replace") as file:
            text = file.read(1024**2)
    except OSError:
        return None
    return _text_why(text) if re.match(first_line, text) else None


def _tickets_folder():
    """In the user's runtime folder: a job with limits may write there, and a reboot empties it."""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return os.path.join(runtime, "job-pane")


def _process(pid):
    """A process's state, parent and start time, or None when it has ended. A process number is
    used again; the number with its start time isn't."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as file:
            fields = (
                file.read().rpartition(")")[2].split()
            )  # the name before may hold anything
    except OSError:
        return None
    state, parent, born = fields[0], int(fields[1]), int(fields[19])
    return None if state == "Z" else (state, parent, born)


def _ticket(path):
    """The ticket in a file, or None for anything else, such as one of a later job-pane."""
    if not os.path.isfile(path):  # opening a pipe would hold up everyone
        return None
    try:
        with open(path, encoding="utf-8") as file:
            ticket = json.load(file)
        whole = (
            isinstance(ticket["label"], str)
            and isinstance(ticket["pid"], int)
            and isinstance(ticket["born"], int)
            and isinstance(ticket["asked"], (int, float))
            and isinstance(ticket["started"], (int, float, type(None)))
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return ticket if whole else None


@contextmanager
def _tickets():
    """The tickets of the jobs that still live, by file name and so in the order they asked,
    while no other job-pane changes them."""
    folder = _tickets_folder()
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        lock = open(os.path.join(folder, "lock"), "ab")  # noqa: SIM115
    except OSError as error:
        _fail(f"can't keep the turns of heavy jobs: {error}")
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        found = {}
        for name in sorted(os.listdir(folder)):
            path = os.path.join(folder, name)
            ticket = _ticket(path) if name.endswith(".json") else None
            if ticket is None:
                continue
            process = _process(ticket["pid"])
            if process and process[2] == ticket["born"]:
                found[name] = ticket
            else:
                os.unlink(path)
        yield found


def _save(name, ticket):
    """Write a ticket in one step, so that a job-pane that is killed leaves no half of one."""
    path = os.path.join(_tickets_folder(), name)
    with open(f"{path}.new", "w", encoding="utf-8") as file:
        json.dump(ticket, file)
    os.replace(f"{path}.new", path)


def _inside_heavy():
    """Whether a heavy job that runs started this job-pane."""
    with _tickets() as tickets:
        heavy = {ticket["pid"] for ticket in tickets.values()}
    pid = os.getpid()
    while pid > 1:
        if pid in heavy:
            return True
        process = _process(pid)
        pid = process[1] if process else 0
    return False


def _stopped(ticket):
    """Whether a job is halted, as by Ctrl-Z."""
    process = _process(ticket["pid"])
    return process is not None and process[0] in ("T", "t")


def _available():
    """The memory a new job could take, in bytes."""
    with open(MEMORY, encoding="ascii") as file:
        return next(
            int(line.split()[1]) * 1024
            for line in file
            if line.startswith("MemAvailable:")
        )


def _hold(running, first_for, now):
    """Why the first job in line can't start yet, and None; or None, and whether it starts
    without room."""
    fresh = [ticket for ticket in running if now - ticket["started"] < GAP]
    if fresh:
        return (
            f"{max(fresh, key=lambda ticket: ticket['started'])['label']} has just started",
            None,
        )
    load, processors, free = os.getloadavg()[0], os.cpu_count(), _available()
    if load <= processors and free >= ROOM:
        return None, False
    late = first_for >= (CEILING if running else PATIENCE)
    if late and free >= FLOOR:
        return None, True
    if load > processors and not late:
        return f"the load is over {processors}", None
    return (
        f"less than {(FLOOR if late else ROOM) // 1024**3} GB of memory is free",
        None,
    )


def _turn(label, token, why, command):
    """Wait in the pane until the laptop has room, then become the job."""
    asked = time.time()
    pid = os.getpid()
    name = f"{time.time_ns():020d}-{pid}.json"
    ticket = {
        "label": label,
        "pid": pid,
        "born": _process(pid)[2],
        "asked": asked,
        "started": None,
    }
    with _tickets():
        _save(name, ticket)
    first_since, said, said_at = None, None, 0
    while True:
        with _tickets() as tickets:
            now = time.time()
            # A halted job holds up nobody behind it.
            ahead = sum(
                other < name and earlier["started"] is None and not _stopped(earlier)
                for other, earlier in tickets.items()
            )
            if ahead:
                first_since, reason = None, f"{ahead} before it"
            else:
                first_since = first_since or now
                running = [
                    job for job in tickets.values() if job["started"] is not None
                ]
                reason, forced = _hold(running, now - first_since, now)
            if reason is None:
                ticket["started"] = now
                _save(name, ticket)
                break
        if reason != said or now - said_at >= SAY:
            print(f"job-pane: waits: {reason}", flush=True)
            said, said_at = reason, now
        time.sleep(LOOK)
    waited = round(now - asked)
    without = ", without room" if forced else ""
    print(f"job-pane: starts after {waited} seconds{without} ({token})", flush=True)
    _note_heavy({"label": label, "waited": waited, "forced": forced, "why": why})
    _become(command)


def _become(command):
    """Run the heavy job in place of this process, so that the ticket is its own, on two thirds
    of the processors, so that the rest of the laptop keeps some whatever the job starts."""
    processors = sorted(os.sched_getaffinity(0))
    os.sched_setaffinity(0, processors[: max(1, len(processors) * 2 // 3)])
    # Python ignores these signals, and the program would inherit that.
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
    try:
        os.execvp(command[0], command)
    except OSError as error:
        # The exit codes a shell gives for these.
        raise JobPaneError(
            f"can't run {command[0]}: {error.strerror}",
            127 if isinstance(error, FileNotFoundError) else 126,
        ) from None


def _note_heavy(line):
    """Add to the log of heavy jobs."""
    now = datetime.now(timezone.utc)
    folder = os.path.expanduser(HEAVY_LOG)
    try:
        os.makedirs(folder, exist_ok=True)
        # One write at the end of the file: lines of two jobs can't mix.
        with open(
            os.path.join(folder, f"{now:%Y-%m}.jsonl"), "ab", buffering=0
        ) as file:
            file.write(
                (
                    json.dumps({"time": now.isoformat(timespec="seconds"), **line})
                    + "\n"
                ).encode()
            )
    except OSError as error:
        print(
            f"job-pane: warning: couldn't write the log of heavy jobs: {error}",
            file=sys.stderr,
        )


def _queue():
    """Print the heavy jobs, the running ones first, each with its minutes so far."""
    with _tickets() as tickets:
        jobs = sorted(tickets.values(), key=lambda ticket: ticket["started"] is None)
    now = time.time()
    for ticket in jobs:
        state, since = (
            ("waits", ticket["asked"])
            if ticket["started"] is None
            else ("runs", ticket["started"])
        )
        print(f"{state} {int((now - since) // 60)} min  {ticket['label']}")
    if not jobs:
        print("no heavy jobs")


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
    script = None
    if args.expect_sha256 is not None:
        expected = args.expect_sha256
        if re.fullmatch(r"[0-9a-fA-F]{64}", expected) is None:
            _fail(f'bad sha256 "{expected}": expected 64 hex digits', 2)
        if len(command) != 1:
            _fail("--expect-sha256 takes exactly one script after --", 2)
        script = os.path.abspath(command[0])
        if not os.path.isfile(script):
            _fail(f"no script {script}", 2)
    if args.light is not None and not args.light.strip():
        _fail("--light needs a reason", 2)
    # A script with a hash is run by bash.
    known = _why_heavy(command if script is None else ["bash", script], cwd)
    heavy = "the flag" if args.heavy else known if args.light is None else None
    inside = heavy is not None and _inside_heavy()
    # Before the private copy is made, so that a refusal leaves nothing in /tmp.
    box, told = _limits(args, cwd)
    if script is not None:
        folder, copy = _copy_script(script, expected)
        command = ["/bin/bash", copy]
    label = f"{name}: {args.item} {args.job}{_mark(told)}"
    turn = []
    if heavy:
        # Before the limits, and so outside them and the job's own time.
        turn = [
            sys.executable,
            os.path.abspath(__file__),
            "turn",
            "--label",
            label,
            "--token",
            token,
            "--why",
            heavy,
        ]
        turn += ["--now", "--"] if inside else ["--"]
    body = shlex.join([*turn, *box, *command])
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
        if told is not None:
            _record(f"{name}@{rig}", args.item, args.job, told)
        if known and args.light is not None:
            _note_heavy({"label": label, "light": args.light, "why": known})
        handle = dict(
            pane_id=pane,
            token=token,
            label=label,
            log=log,
            started_at=started_at,
            agent=args.agent,
        )
        if heavy and not inside:
            handle["heavy"] = True  # wait's time limit counts from the start of the job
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
                match = pattern.search(line)
                if match:
                    return int(match.group(1))
    except (OSError, ValueError):
        pass
    return None


def _started(handle):
    """Whether a heavy job has had its turn, by the line in its log."""
    end = f" ({handle['token']})\n"
    try:
        with open(handle["log"], encoding="utf-8", errors="replace") as file:
            return any(
                line.startswith("job-pane: starts after ") and line.endswith(end)
                for line in file
            )
    except OSError:
        return False


def _wait_for_turn(handle):
    """Wait until a heavy job starts or ends, with no time limit."""
    token = handle["token"]
    try:
        _herdr(
            "pane",
            "wait-output",
            handle["pane_id"],
            "--regex",
            rf"job-pane: starts after .*\({token}\)|AGENT-EXIT-{token} rc=[0-9]+",
            "--source",
            "recent-unwrapped",
            answer=True,
        )
    except JobPaneError as error:
        if error.herdr_code != "pane_not_found":
            raise  # a pane that is gone is the caller's to report


def _wait(handle, timeout):
    if timeout is not None and handle.get("heavy") and not _started(handle):
        _wait_for_turn(handle)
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
        p.add_argument("--write", action="append", default=[], metavar="FOLDER")
        p.add_argument("--no-limits", metavar="REASON")
        weight = p.add_mutually_exclusive_group()
        weight.add_argument("--heavy", action="store_true")
        weight.add_argument("--light", metavar="REASON")
        p.add_argument("item")
        p.add_argument("job")
        p.add_argument("log")
    p = sub.add_parser("turn")  # start types it into a heavy job's pane
    p.add_argument("--label", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--why", required=True)
    p.add_argument("--now", action="store_true")  # inside another heavy job
    sub.add_parser("queue")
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
        if before and before[0] in ("wait", "close", "queue"):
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
        if args.verb == "turn":
            if args.now:
                _become(command)
            _turn(args.label, args.token, args.why, command)
        if args.verb == "queue":
            _queue()
            return 0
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
