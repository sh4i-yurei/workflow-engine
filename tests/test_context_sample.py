"""Contract tests for the status line stage that samples a seat's context size.

``main()`` runs in this process, so coverage and mutation see it. Only the fake
``rig`` on ``PATH`` runs as a separate process, as the real one does. The cases
about pipes and process groups also run the file as the status line would.
"""

import importlib
import io
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/context_sample.py"
SEAT = "builder@team"
GENERATION = "c1339e18"
PAYLOAD = b'{"context_window": {"total_input_tokens": 64000}}'

FAKE_RIG = """
import json, os, signal, sys, time
from pathlib import Path

root = Path(os.environ["FAKE_RIG_ROOT"])

def record(kind, value):
    partial = root / f".{os.getpid()}"
    partial.write_text(json.dumps(value))
    partial.rename(root / f"{kind}-{os.getpid()}")

if os.environ.get("FAKE_IGNORE_TERM"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
links = [os.readlink(f"/proc/self/fd/{number}") for number in (0, 1, 2)]
record("started", {
    "args": sys.argv[1:],
    "seat": os.environ.get("OPENRIG_SESSION_NAME"),
    "generation": os.environ.get("OPENRIG_OCCUPANT_GENERATION"),
    "pid": os.getpid(),
    "session": os.getsid(0),
    "links": links,
})
time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
record("done", {"input": sys.stdin.buffer.read().hex()})
print("collector output")
print("collector error", file=sys.stderr)
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


def wait_for(found, limit=30):
    deadline = time.monotonic() + limit
    while not (value := found()):
        assert time.monotonic() < deadline, "timed out waiting"
        time.sleep(0.02)
    return value


class Seat:
    """One seat's environment: its own folders, a fake rig and the real timeout."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.patch = monkeypatch
        self.runs = 0
        self.records = tmp_path / "records"
        self.rig_bin = tmp_path / "rig-bin"
        self.timeout_bin = tmp_path / "timeout-bin"
        self.home = tmp_path / "home"
        self.runtime = tmp_path / "runtime"
        self.openrig = tmp_path / "open rig"
        for folder in (
            self.records,
            self.rig_bin,
            self.timeout_bin,
            self.home,
            self.runtime,
            self.openrig,
        ):
            folder.mkdir()
        rig = self.rig_bin / "rig"
        rig.write_text(f"#!{sys.executable}\n{FAKE_RIG}")
        rig.chmod(0o755)
        (self.timeout_bin / "timeout").symlink_to(shutil.which("timeout"))
        self.set(
            HOME=self.home,
            PATH=f"{self.rig_bin}{os.pathsep}{self.timeout_bin}",
            XDG_RUNTIME_DIR=self.runtime,
            OPENRIG_HOME=self.openrig,
            OPENRIG_SESSION_NAME=SEAT,
            OPENRIG_OCCUPANT_GENERATION=GENERATION,
            FAKE_RIG_ROOT=self.records,
            FAKE_SLEEP=None,
            FAKE_EXIT=None,
            FAKE_IGNORE_TERM=None,
        )

    def set(self, **values):
        for name, value in values.items():
            if value is None:
                self.patch.delenv(name, raising=False)
            else:
                self.patch.setenv(name, str(value))

    @property
    def stamps(self):
        return self.runtime / "openrig-context-sample"

    def module(self):
        return importlib.import_module("tools.context_sample")

    def call(self, data, stdout, entry=None):
        """Run the program in this process; return what it wrote to standard error."""
        entry = entry or self.module().main
        errors = io.StringIO()
        with self.patch.context() as patch:
            patch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
            patch.setattr(sys, "stdout", stdout)
            patch.setattr(sys, "stderr", errors)
            entry()
        return errors.getvalue()

    def run(self, data=PAYLOAD, entry=None):
        """Run once and assert what every case asserts: same bytes, silent, exit 0."""
        self.runs += 1
        out = self.tmp / f"out-{self.runs}"
        with out.open("w") as stdout:
            errors = self.call(data, stdout, entry)
        assert out.read_bytes() == data
        assert errors == ""

    def process(self, **kwargs):
        """Start the file as the status line does."""
        return subprocess.Popen(
            [sys.executable, "-I", str(SCRIPT)], stdin=subprocess.PIPE, **kwargs
        )

    def finish(self):
        """Wait for every collector that in-process runs started."""
        while True:
            try:
                os.wait()
            except ChildProcessError:
                return

    def found(self, kind):
        return [
            json.loads(path.read_text())
            for path in sorted(self.records.glob(f"{kind}-*"))
        ]

    def received(self):
        return [bytes.fromhex(record["input"]) for record in self.found("done")]

    def starts(self):
        self.finish()
        return len(self.found("started"))


@pytest.fixture
def seat(tmp_path, monkeypatch):
    value = Seat(tmp_path, monkeypatch)
    yield value
    value.finish()


@pytest.mark.parametrize("name", [SEAT, None], ids=["seat", "no-seat"])
@pytest.mark.parametrize(
    "data",
    [b"\xff\xfe not UTF-8, no final newline", os.urandom(1024 * 1024)],
    ids=["not-utf8", "1MB"],
)
def test_case_1_input_passes_through_untouched(seat, name, data):
    seat.set(OPENRIG_SESSION_NAME=name)
    seat.run(data)
    seat.finish()
    assert seat.received() == ([data] if name else [])


@pytest.mark.parametrize(
    "name,data",
    [(None, PAYLOAD), ("", PAYLOAD), (SEAT, b"")],
    ids=["unset", "empty", "no-input"],
)
def test_case_2_nothing_starts_outside_a_seat(seat, name, data):
    seat.set(OPENRIG_SESSION_NAME=name)
    seat.run(data)
    assert seat.starts() == 0
    assert not seat.stamps.exists()


def test_case_3_runs_the_documented_collector(seat, monkeypatch):
    elsewhere = seat.tmp / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    seat.run()
    seat.finish()
    [record] = seat.found("started")
    assert record["args"] == [
        "claude-context-collector",
        str(seat.openrig / "state/context-usage"),
        str(seat.openrig / "state/provider-usage"),
    ]
    assert record["seat"] == SEAT
    assert record["generation"] == GENERATION
    assert seat.received() == [PAYLOAD]
    assert record["links"][0].startswith("/memfd:")
    assert record["links"][1:] == ["/dev/null", "/dev/null"]
    assert record["session"] != os.getsid(0)


@pytest.mark.parametrize("openrig_home", [None, ""], ids=["unset", "empty"])
def test_case_3_the_default_openrig_folder(seat, openrig_home):
    seat.set(OPENRIG_HOME=openrig_home)
    seat.run()
    seat.finish()
    [record] = seat.found("started")
    assert record["args"][1:] == [
        str(seat.home / ".openrig/state/context-usage"),
        str(seat.home / ".openrig/state/provider-usage"),
    ]


def test_case_4_the_reader_gets_the_end_of_input_while_the_collector_runs(seat):
    seat.set(FAKE_SLEEP=5)
    process = seat.process(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    output, errors = process.communicate(PAYLOAD, timeout=60)
    assert (output, errors, process.returncode) == (PAYLOAD, b"", 0)
    assert seat.found("done") == []
    wait_for(seat.received)
    assert seat.received() == [PAYLOAD]


def test_case_4_the_input_is_written_before_any_collecting(seat, monkeypatch):
    read_end, write_end = os.pipe()
    os.set_blocking(read_end, False)
    seen = []

    def blocked(*_args, **_kwargs):
        seen.append(os.read(read_end, 65536))
        raise OSError("starting the collector never returned")

    monkeypatch.setattr(subprocess, "Popen", blocked)
    with open(write_end, "w") as stdout:
        errors = seat.call(PAYLOAD, stdout)
    os.close(read_end)
    assert seen == [PAYLOAD]
    assert errors == ""


def test_case_5_a_kill_of_the_status_line_group_leaves_the_collector(seat):
    seat.set(FAKE_SLEEP=2)
    process = seat.process(
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True
    )
    output, errors = process.communicate(PAYLOAD, timeout=60)
    assert (output, errors, process.returncode) == (PAYLOAD, b"", 0)
    wait_for(lambda: seat.found("started"))
    assert seat.found("done") == []
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # nothing is left in the status line's group
    wait_for(seat.received)
    assert seat.received() == [PAYLOAD]


@pytest.mark.parametrize("age,starts", [(0, 0), (59, 0), (61, 1), (-3600, 1)], ids=str)
def test_case_6_one_start_a_minute(seat, age, starts):
    seat.run()
    assert seat.starts() == 1
    stamp = seat.stamps / f"{SEAT}.stamp"
    then = time.time() - age
    os.utime(stamp, (then, then))
    seat.run()
    assert seat.starts() == 1 + starts
    if starts:
        assert abs(time.time() - stamp.stat().st_mtime) < 30


@pytest.mark.parametrize("age,starts", [(0, 0), (60, 1)], ids=str)
def test_case_6_the_minute_starts_at_the_stamp_and_ends_at_60s(
    seat, monkeypatch, age, starts
):
    seat.run()
    seat.finish()
    stamped = 1_700_000_000
    os.utime(seat.stamps / f"{SEAT}.stamp", (stamped, stamped))
    monkeypatch.setattr(time, "time", lambda: float(stamped + age))
    seat.run()
    assert seat.starts() == 1 + starts


def test_case_6_the_stamp_folder_is_private(seat):
    previous = os.umask(0)
    try:
        seat.run()
    finally:
        os.umask(previous)
    assert seat.stamps.stat().st_mode & 0o777 == 0o700


def test_case_6_each_seat_has_its_own_minute(seat):
    seat.run()
    seat.run()
    assert seat.starts() == 1
    seat.set(OPENRIG_SESSION_NAME="reviewer@team")
    seat.run()
    assert seat.starts() == 2


def test_case_7_a_failing_collector_is_silent_and_rate_limited(seat):
    seat.set(FAKE_EXIT=1)
    seat.run()
    seat.run()
    assert seat.starts() == 1


@pytest.mark.parametrize("missing", ["rig", "timeout"])
def test_case_8_a_missing_command_is_silent(seat, missing):
    present = seat.timeout_bin if missing == "rig" else seat.rig_bin
    seat.set(PATH=present)
    seat.run()
    assert seat.starts() == 0


def test_case_8_an_unusable_runtime_folder_starts_nothing(seat):
    blocker = seat.tmp / "a-file"
    blocker.write_text("")
    seat.set(XDG_RUNTIME_DIR=blocker)
    seat.run()
    assert seat.starts() == 0


@pytest.mark.parametrize("runtime", [None, ""], ids=["unset", "empty"])
def test_case_9_the_default_runtime_folder(seat, monkeypatch, runtime):
    seat.set(XDG_RUNTIME_DIR=runtime)
    chosen = []

    def refuse(path, *_args, **_kwargs):
        chosen.append(path)
        raise OSError("the real folder is not touched")

    monkeypatch.setattr(os, "makedirs", refuse)
    seat.run()
    assert chosen == [f"/run/user/{os.getuid()}/openrig-context-sample"]
    assert seat.starts() == 0


def test_case_10_a_stuck_collector_is_killed(seat, monkeypatch):
    module = seat.module()
    monkeypatch.setattr(module, "COLLECTOR_SECONDS", 2)
    monkeypatch.setattr(module, "KILL_SECONDS", 1)
    seat.set(FAKE_IGNORE_TERM=1, FAKE_SLEEP=60)
    began = time.monotonic()
    seat.run()
    seat.finish()
    assert 2.5 < time.monotonic() - began < 30
    [record] = seat.found("started")
    assert seat.found("done") == []

    def gone():
        try:
            os.kill(record["pid"], 0)
        except ProcessLookupError:
            return True

    wait_for(gone, limit=10)


def closed_pipe():
    read_end, write_end = os.pipe()
    os.close(read_end)
    return write_end


def test_case_11_a_closed_reader_still_collects(seat):
    write_end = closed_pipe()
    process = seat.process(stdout=write_end, stderr=subprocess.PIPE)
    os.close(write_end)
    _, errors = process.communicate(PAYLOAD, timeout=60)
    assert (errors, process.returncode) == (b"", 0)
    wait_for(seat.received)
    assert seat.received() == [PAYLOAD]


def test_case_11_a_closed_reader_in_process(seat):
    stdout = open(closed_pipe(), "w")
    with stdout:
        assert seat.call(PAYLOAD, stdout) == ""
    seat.finish()
    assert seat.received() == [PAYLOAD]


def test_case_12_the_seat_name_cannot_leave_the_stamp_folder(seat):
    seat.set(OPENRIG_SESSION_NAME="../x/y@z")
    before = set(seat.tmp.rglob("*"))
    seat.run()
    seat.finish()
    assert [path.name for path in seat.stamps.iterdir()] == [".._x_y@z.stamp"]
    made = {
        path.relative_to(seat.tmp).parts[0]
        for path in set(seat.tmp.rglob("*")) - before
    }
    assert made == {"runtime", "records", "out-1"}


def test_case_12_an_ordinary_seat_name_is_kept(seat):
    seat.set(OPENRIG_SESSION_NAME="QA-Lead_2.b@Team")
    seat.run()
    assert [path.name for path in seat.stamps.iterdir()] == ["QA-Lead_2.b@Team.stamp"]


def test_case_13_input_that_is_not_json(seat):
    seat.run(b"{ not json\n")
    seat.finish()
    assert seat.received() == [b"{ not json\n"]


def test_the_script_runs_main_when_executed(seat):
    seat.module()
    seat.patch.delitem(sys.modules, "tools.context_sample")
    seat.run(
        entry=lambda: runpy.run_module("tools.context_sample", run_name="__main__")
    )
    seat.finish()
    assert seat.received() == [PAYLOAD]
