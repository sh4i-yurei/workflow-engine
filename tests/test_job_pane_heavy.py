"""Heavy jobs of all seats wait until the laptop has room."""

import io
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import warnings
from contextlib import contextmanager
from pathlib import Path

import pytest

from tests import test_job_pane as plain
from tests.test_job_pane import calls, fake, handle, wait_limited  # noqa: F401

GB = 1024**3


def main(*args):
    """job-pane's exit code, also where the arguments are refused."""
    from tools import job_pane

    try:
        return job_pane.main([*args])
    except SystemExit as stop:
        return stop.code


def start(extra=(), command=("sleep", "30")):
    try:
        return plain.start(extra, command)
    except SystemExit as stop:
        return stop.code


class Laptop:
    """A made-up clock, load and memory. ``at`` holds what happens at a second."""

    def __init__(self, folder):
        self.now, self.load, self.at, self.ran = 1000.0, 1.0, {}, None
        self.memory = folder / "meminfo"
        self.free(20)

    def free(self, gb):
        self.memory.write_text(
            f"MemTotal: 32000000 kB\nMemAvailable: {int(gb * GB / 1024)} kB\n"
        )

    def time(self):
        return self.now

    def time_ns(self):
        return int(self.now * 10**9)

    def sleep(self, seconds):
        self.now += seconds
        assert self.now < 20000, "the job never started"
        for second in [s for s in self.at if 1000 + s <= self.now]:
            self.at.pop(second)()


@pytest.fixture
def laptop(tmp_path, monkeypatch):
    from tools import job_pane

    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGPIPE, signal.SIGXFSZ)}
    made = Laptop(tmp_path)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(job_pane, "time", made, raising=False)
    monkeypatch.setattr(job_pane, "MEMORY", str(made.memory), raising=False)
    monkeypatch.setattr(os, "getloadavg", lambda: (made.load, 99.0, 99.0))
    monkeypatch.setattr(os, "cpu_count", lambda: 12)
    made.cpus = None
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0: set(range(12))}[pid])
    monkeypatch.setattr(
        os,
        "sched_setaffinity",
        lambda pid, cpus: setattr(made, "cpus", (pid, set(cpus))),
    )
    made.others = []
    yield made
    for sig, handler in handlers.items():
        signal.signal(sig, handler)
    for process in made.others:
        process.kill()
        process.wait()


def born(pid):
    return int(Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19])


def other(laptop, label, asked, started=None):
    """Another seat's heavy job: a real process with a ticket."""
    process = subprocess.Popen(["sleep", "300"])
    laptop.others.append(process)
    ticket = {
        "label": label,
        "pid": process.pid,
        "born": born(process.pid),
        "asked": asked,
        "started": started,
    }
    folder = Path(os.environ["XDG_RUNTIME_DIR"]) / "job-pane"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{int(asked * 10**9):020d}-{process.pid}.json").write_text(
        json.dumps(ticket)
    )

    def end():
        process.kill()
        process.wait()

    return end


def turn(laptop, monkeypatch, command=("true",), at_start=lambda: None):
    """Wait for a turn as the pane does. Returns the second the job started at."""

    class Became(Exception):
        pass

    def execvp(file, words):
        laptop.ran = words
        at_start()
        raise Became

    monkeypatch.setattr(os, "execvp", execvp)
    try:
        main(
            "turn",
            "--label",
            "me: 1 tests",
            "--token",
            "abc",
            "--why",
            "the flag",
            "--",
            *command,
        )
    except Became:
        pass
    assert laptop.ran == [*command], "the job never ran"
    return laptop.now - 1000


def log(laptop):
    (file,) = (Path(os.environ["HOME"]) / ".openrig/state/heavy-jobs").glob("*.jsonl")
    return [json.loads(line) for line in file.read_text().splitlines()]


def test_a_job_starts_at_once_when_there_is_room(laptop, monkeypatch, capsys):
    laptop.load = 12.0
    laptop.free(6)
    assert turn(laptop, monkeypatch, ["a", "--", "b c"]) == 0
    assert laptop.ran == ["a", "--", "b c"]
    assert capsys.readouterr().out == "job-pane: starts after 0 seconds (abc)\n"
    assert laptop.cpus == (0, set(range(8)))
    (line,) = log(laptop)
    assert line.pop("time").endswith("+00:00")
    assert line == {
        "label": "me: 1 tests",
        "waited": 0,
        "forced": False,
        "why": "the flag",
    }


@pytest.mark.parametrize(
    "load,free,why",
    [(12.1, 20, "the load is over 12"), (1, 5.9, "less than 6 GB of memory is free")],
)
def test_a_job_waits_for_room(laptop, monkeypatch, capsys, load, free, why):
    laptop.load = load
    laptop.free(free)

    def room():
        laptop.load = 3
        laptop.free(9)

    laptop.at[100] = room
    assert turn(laptop, monkeypatch) == 100
    assert (
        capsys.readouterr().out
        == f"job-pane: waits: {why}\njob-pane: starts after 100 seconds (abc)\n"
    )


def test_the_oldest_goes_first(laptop, monkeypatch, capsys):
    laptop.load = 40
    end = other(laptop, "them: 2 tests", 900)
    other(laptop, "late: 3 tests", 1001)
    laptop.at[50] = end
    laptop.at[200] = lambda: setattr(laptop, "load", 2)
    assert turn(laptop, monkeypatch) == 200
    assert capsys.readouterr().out.splitlines()[:2] == [
        "job-pane: waits: 1 before it",
        "job-pane: waits: the load is over 12",
    ]


def test_two_minutes_between_two_starts(laptop, monkeypatch, capsys):
    other(laptop, "them: 2 tests", 900, started=990)
    assert turn(laptop, monkeypatch) == 110
    assert (
        "job-pane: waits: them: 2 tests has just started\n" in capsys.readouterr().out
    )


def test_a_job_that_ended_leaves_no_gap(laptop, monkeypatch):
    laptop.at[30] = other(laptop, "them: 2 tests", 900, started=990)
    assert turn(laptop, monkeypatch) == 30


def test_it_starts_without_room_after_twenty_minutes(laptop, monkeypatch, capsys):
    laptop.load = 27
    laptop.at[300] = other(laptop, "them: 2 tests", 900)
    assert turn(laptop, monkeypatch) == 1500
    out = capsys.readouterr().out
    assert out.endswith("job-pane: starts after 1500 seconds, without room (abc)\n")
    assert out.count("the load is over 12") == 2  # said again after ten minutes
    assert log(laptop)[0]["forced"] is True


def test_beside_another_heavy_job_it_waits_an_hour(laptop, monkeypatch, capsys):
    laptop.load = 27
    other(laptop, "them: 2 tests", 800, started=900)
    assert turn(laptop, monkeypatch) == 3600
    assert ", without room (abc)" in capsys.readouterr().out


def test_when_the_other_ends_twenty_minutes_are_enough(laptop, monkeypatch):
    laptop.load = 27
    laptop.at[2000] = other(laptop, "them: 2 tests", 800, started=900)
    assert turn(laptop, monkeypatch) == 2000


@pytest.mark.parametrize("free,second", [(3, 1200), (2.9, 5000)])
def test_without_room_it_still_needs_some_memory(
    laptop, monkeypatch, capsys, free, second
):
    laptop.free(free)
    laptop.at[5000] = lambda: laptop.free(4)
    laptop.load = 13
    assert turn(laptop, monkeypatch) == second
    assert ("less than 3 GB of memory is free" in capsys.readouterr().out) is (free < 3)


@pytest.mark.parametrize(
    "has,gets",
    [
        ({0}, {0}),
        ({2, 5}, {2}),
        ({1, 3, 5, 7}, {1, 3}),
        (set(range(4, 12)), set(range(4, 9))),
    ],
)
def test_a_third_of_the_processors_stays_free(laptop, monkeypatch, has, gets):
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0: has}[pid])
    turn(laptop, monkeypatch)
    assert laptop.cpus == (0, gets)


def test_a_stopped_waiting_job_holds_up_nobody(laptop, monkeypatch):
    other(laptop, "them: 2 tests", 900)
    os.kill(laptop.others[0].pid, signal.SIGSTOP)
    os.waitpid(laptop.others[0].pid, os.WUNTRACED)
    assert turn(laptop, monkeypatch) == 0


def test_a_number_that_is_used_again_counts_for_nothing(laptop, monkeypatch):
    other(laptop, "them: 2 tests", 900)
    folder = Path(os.environ["XDG_RUNTIME_DIR"]) / "job-pane"
    (ticket,) = folder.glob("*.json")
    ticket.write_text(json.dumps({**json.loads(ticket.read_text()), "born": 1}))
    assert turn(laptop, monkeypatch) == 0
    assert not ticket.exists()


GOOD = {
    "label": "them",
    "pid": os.getpid(),
    "born": born(os.getpid()),
    "asked": 1.0,
    "started": None,
}


@pytest.mark.parametrize(
    "bad",
    [
        "{",
        "[]",
        "1",
        {"pid": GOOD["pid"], "born": GOOD["born"]},
        {**GOOD, "label": None},
        {**GOOD, "pid": "x", "born": None},
        {**GOOD, "pid": "x"},
        {**GOOD, "born": None},
        {**GOOD, "asked": "1"},
        {**GOOD, "started": "1"},
        "folder",
        "pipe",
        "unreadable",
    ],
)
def test_a_file_that_is_no_ticket_holds_up_nobody(laptop, monkeypatch, capsys, bad):
    file = Path(os.environ["XDG_RUNTIME_DIR"]) / "job-pane/0.json"
    file.parent.mkdir(parents=True)
    if bad == "folder":
        file.mkdir()
    elif bad == "pipe":
        os.mkfifo(file)
    else:
        file.write_text(bad if isinstance(bad, str) else json.dumps(bad))
    if bad == "unreadable":
        file.chmod(0)
    assert turn(laptop, monkeypatch) == 0
    assert main("queue") == 0
    assert capsys.readouterr().out.splitlines()[1:] == ["runs 0 min  me: 1 tests"]
    assert file.exists()  # it may be a later version's


def test_queue(laptop, capsys):
    assert main("queue") == 0
    assert capsys.readouterr().out == "no heavy jobs\n"
    other(laptop, "them: 2 tests", 400)
    other(laptop, "her: 3 mutation", 300, started=700)
    assert main("queue") == 0
    assert (
        capsys.readouterr().out
        == "runs 5 min  her: 3 mutation\nwaits 10 min  them: 2 tests\n"
    )


@pytest.fixture
def pane(fake, monkeypatch, tmp_path):  # noqa: F811
    """A pane whose job-pane sees a laptop with the load in the file ``load``."""
    from tools import job_pane

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    (tmp_path / "load").write_text("1")
    (tmp_path / "meminfo").write_text(f"MemAvailable: {20 * 1024**2} kB\n")
    root = Path(__file__).parent.parent
    Path(job_pane.__file__).write_text(
        f"import os, sys\nsys.path.insert(0, {str(root)!r})\nos.chdir({str(root)!r})\n"
        "from tools import job_pane\n"
        "job_pane._positive('1')\n"  # in a mutation run, mutmut reads its settings here, at the first call
        f"os.chdir({str(Path.cwd())!r})\n"
        f"os.getloadavg = lambda: (float(open({str(tmp_path / 'load')!r}).read()), 0, 0)\n"
        f"os.cpu_count = lambda: 12\njob_pane.MEMORY = {str(tmp_path / 'meminfo')!r}\njob_pane.LOOK = 0.1\n"
        "sys.exit(job_pane.main())\n"
    )
    return tmp_path


def typed(folder):
    return next(
        call["args"][3] for call in calls(folder) if call["args"][:2] == ["pane", "run"]
    )


def test_the_job_keeps_its_output_code_and_signals(pane, capsys):
    script = "yes | head -1; grep SigIgn /proc/self/status; exit 3"
    assert start(["--heavy"], ("bash", "-c", script)) == 0
    got = handle(capsys)
    assert got["heavy"] is True
    assert wait_limited(got) == {"outcome": "finished", "rc": 3}
    lines = Path("job.log").read_text().splitlines()
    assert lines[0].startswith("job-pane: starts after ") and lines[0].endswith(
        f"({got['token']})"
    )
    assert lines[1] == "y"
    ignored = int(lines[2].split()[1], 16)
    assert not ignored & (1 << signal.SIGPIPE - 1 | 1 << signal.SIGXFSZ - 1)
    assert typed(pane).index(" turn ") < typed(pane).index(
        "--ro-bind"
    )  # it waits outside the limits
    assert "Broken pipe" not in Path("job.log").read_text()


def test_the_ticket_is_the_jobs_own(pane, capsys):
    assert start(["--heavy"], ("bash", "-c", "echo up; exec sleep 30")) == 0
    got = handle(capsys)
    until = time.monotonic() + 8
    while True:
        files = list((pane / "run/job-pane").glob("*.json"))
        pid = json.loads(files[0].read_text())["pid"] if files else os.getpid()
        if Path(f"/proc/{pid}/comm").read_text() == "sleep\n":
            break
        assert time.monotonic() < until, "the ticket never named the job"
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    assert wait_limited(got) == {"outcome": "finished", "rc": 137}


def test_the_time_limit_counts_from_the_start(pane, capsys):
    (pane / "load").write_text("40")
    assert start(["--heavy"]) == 0
    got = handle(capsys)
    waiter = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tools.job_pane",
            "wait",
            "--timeout-seconds",
            "1",
            json.dumps(got),
        ],
        stdout=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).parent.parent,
    )
    with pytest.raises(subprocess.TimeoutExpired):
        waiter.wait(2.5)
    (pane / "load").write_text("1")
    assert json.loads(waiter.communicate(timeout=8)[0]) == {"outcome": "timed_out"}


def test_a_heavy_job_inside_a_heavy_job_starts_at_once(pane, capsys):
    """The ticket of this test's own process stands for the outer job."""
    folder = pane / "run/job-pane"
    folder.mkdir(parents=True)
    mine = {
        "label": "outer",
        "pid": os.getpid(),
        "born": born(os.getpid()),
        "asked": 1,
        "started": 2,
    }
    (folder / "1.json").write_text(json.dumps(mine))
    (pane / "load").write_text("40")
    assert (
        start(["--heavy"], ("bash", "-c", "grep Cpus_allowed_list /proc/self/status"))
        == 0
    )
    got = handle(capsys)
    assert "heavy" not in got
    assert wait_limited(got)["rc"] == 0
    said = Path("job.log").read_text()
    assert "job-pane:" not in said
    if (
        len(os.sched_getaffinity(0)) > 1
    ):  # it gets no more processors than the outer one
        assert (
            said.split()[1]
            != Path("/proc/self/status")
            .read_text()
            .partition("Cpus_allowed_list:")[2]
            .split()[0]
        )
    assert len(list(folder.glob("*.json"))) == 1


@pytest.mark.parametrize(
    "command,heavy",
    [
        (["mutmut", "run"], True),
        (["mutmut", "results"], False),
        (["npx", "stryker", "run"], True),
        (["pytest", "-q"], True),
        (["pytest", "tests"], True),
        (["pytest", "tests/test_a.py::test_b"], False),
        (["python3", "-m", "pytest", "-x"], True),
        ([".venv/bin/python", "-m", "pytest", "test_a.py"], False),
        (["python3", "/v/bin/mutmut", "run"], True),
        (
            [
                "env",
                "-u",
                "A",
                "B=1",
                "nice",
                "-n",
                "5",
                "timeout",
                "60",
                "vitest",
                "run",
            ],
            True,
        ),
        (["vitest", "run", "src/a.test.ts"], False),
        (["uv", "run", "--with", "pytest", "python", "-m", "http.server"], False),
        (["uv", "run", "--with", "pytest", "pytest"], True),
        (["pytest", "tests", "--ignore", "tests/test_a.py"], True),
        (["pytest", "--ignore", "tests/test_a.py", "tests/test_b.py"], False),
        (["bash", "/c/scripts/rehearse", "--caller", "x"], True),
        (["/c/scripts/rehearse", "--caller", "x"], True),
        (["vault-commit", "-m", "run pytest and mutmut run"], False),
        (["grep", "pytest", "x"], False),
        (["bash", "-c", "cd x && pytest -q"], True),
        (["bash", "-ec", "cd x; pytest a.py"], False),
        (["bash", "gone.sh"], False),
        (["sleep", "1"], False),
    ],
)
def test_what_counts_as_heavy(pane, capsys, command, heavy):
    (pane / "load").write_text("40")
    assert start(command=command) == 0
    assert (handle(capsys).get("heavy") is True) is heavy
    assert (" turn " in typed(pane)) is heavy


@pytest.mark.parametrize(
    "text,heavy",
    [
        ("set -e\ncd x\nA=1 timeout 9 pytest -q 2>&1 | tail -3\n", True),
        ("git commit -m 'two\nlines: pytest'\n", False),
        ("# pytest\necho pytest\n", False),
        ("cat <<X\ndon't\nX\necho it\n", False),
        ("cat <<X\ndon't\nX\npytest -q\n", True),
        ("pytest \\\n  -q tests\n", True),
        ("x=$(mutmut run)\n", True),
    ],
)
def test_a_scripts_own_commands_count(pane, capsys, text, heavy):
    (pane / "load").write_text("40")
    Path("do.sh").write_text(text)
    assert start(command=["bash", "do.sh"]) == 0
    assert (handle(capsys).get("heavy") is True) is heavy


def test_a_long_script_with_an_open_quote_holds_nothing_up(pane, capsys):
    Path("do.sh").write_text(
        "cat <<X\ndon't\n" + "echo a pytest line of it\n" * 8000 + "X\n"
    )
    began = time.monotonic()
    assert start(command=["bash", "do.sh"]) == 0
    assert time.monotonic() - began < 5
    assert "heavy" not in handle(capsys)


def test_a_pipe_is_not_read_as_a_script(pane, capsys):
    os.mkfifo("pipe.sh")
    assert start(command=["bash", "pipe.sh"]) == 0
    assert "heavy" not in handle(capsys)


def test_light_overrides_and_is_logged(pane, capsys):
    (pane / "load").write_text("40")
    assert start(["--light", "one small test"], ("pytest", "--version")) == 0
    got = handle(capsys)
    assert "heavy" not in got
    (line,) = log(pane)
    line.pop("time")
    assert line == {
        "label": "work-system-owner: oq8 checks",
        "light": "one small test",
        "why": "pytest without a file",
    }


@pytest.mark.parametrize("extra", [["--light", " "], ["--light", "x", "--heavy"]])
def test_light_needs_a_reason_and_no_heavy(pane, capsys, extra):
    assert start(extra) == 2
    assert calls(pane) == []
    assert "reason" in (err := capsys.readouterr().err) or "not allowed with" in err


def test_limits_and_turn_together(pane, capsys):
    assert start(["--heavy", "--no-limits", "a reason"], ("echo", "hi")) == 0
    got = handle(capsys)
    assert got["label"].endswith(" [no limits]")
    assert wait_limited(got)["rc"] == 0
    assert "bwrap" not in typed(pane)


TESTS_ALONE = "pytest without a file"


@pytest.mark.parametrize(
    "text,why",
    [
        # Past the programs that only start another, with their options.
        ("env -C x -u A B=1 pytest", TESTS_ALONE),
        ("nice -n 5 pytest", TESTS_ALONE),
        ("timeout -s KILL -k 5 60 pytest", TESTS_ALONE),
        ("flock --verbose -w 5 /run/x.lock pytest", TESTS_ALONE),
        ("flock -- -my.lock pytest", TESTS_ALONE),  # a lock file with a dash
        ("flock /run/x.lock -c 'cd a && mutmut run'", "mutmut run"),
        ("flock /run/x.lock --command 'mutmut run'", "mutmut run"),
        ("vault-run --env TOKEN --stdin item -- pytest", TESTS_ALONE),
        ("time -f %e pytest", TESTS_ALONE),
        ("exec -a name pytest", TESTS_ALONE),
        ("command pytest", TESTS_ALONE),
        ("npx -p stryker --yes stryker run", "stryker run"),
        ("uv --directory d run -p 3.12 pytest", TESTS_ALONE),
        ("uv run -m pytest", TESTS_ALONE),
        ("python3.12 -W ignore -I -m pytest", TESTS_ALONE),
        ("ci-workflows/scripts/rehearse --caller x", "the CI rehearsal"),
        ("mutmut --debug run", "mutmut run"),
        ("x=1 pytest", TESTS_ALONE),
        ("python -u /v/bin/mutmut run", "mutmut run"),
        ("python -W error /v/bin/mutmut run", "mutmut run"),
        ("python -X dev -m pytest", TESTS_ALONE),
        ("python3 -mpytest", TESTS_ALONE),
        ("python3 -mpytest tests/test_a.py", None),
        ('mutmut run "tools.x*"', "mutmut run"),
        ("mutmut \\\nrun", "mutmut run"),
        (
            'bash -c "\\"pytest\\" -q"',
            TESTS_ALONE,
        ),  # the escaped quotes of a quoted text
        # What a program behind one of them is given is no program.
        ("nice grep pytest x", None),
        ("timeout 5 grep pytest x", None),
        ("env grep pytest x", None),
        ("command -v pytest", None),
        ("command -V vitest", None),
        ("uv pip install pytest", None),
        ("python3 -W pytest script.py", None),
        ("python3 -c pytest", None),
        ("uv add pytest", None),
        ("uv -q", None),
        ("python3", None),
        ("env", None),
        # The shell's own words.
        ("if pytest; then echo; fi", TESTS_ALONE),
        ("while ! pytest; do sleep 1; done", TESTS_ALONE),
        ("if a; then b; elif pytest; then c; fi", TESTS_ALONE),
        ("until a; do pytest; done", TESTS_ALONE),
        ("if a; then b; else pytest; fi", TESTS_ALONE),
        ("{ pytest; }", TESTS_ALONE),
        # Quotes, comments, redirections and substitutions, as the shell reads them.
        ('"py"test -q', TESTS_ALONE),
        ("py\\test -q", TESTS_ALONE),
        ('echo "a\\"; pytest; \\""', None),
        ("echo a#b; pytest", TESTS_ALONE),
        ("echo # ; pytest", None),
        ("echo x=`mutmut run`", "mutmut run"),
        ("(pytest)", TESTS_ALONE),
        ("pytest 2>/dev/null tests/test_a.py", None),
        ("pytest >out.py", TESTS_ALONE),
        ("pytest &>out.py", TESTS_ALONE),
        ("echo >pytest", None),
        ("cat <(pytest)", TESTS_ALONE),
        # A file to test, and one that only configures.
        ("vitest run -c vitest.config.ts", "vitest without a file"),
        ("vitest run --config vite.config.mjs", "vitest without a file"),
        ("pytest --deselect tests/test_a.py", TESTS_ALONE),
        ("vitest run src/a.spec.tsx", None),
        ("pytest --ignore-glob 'tests/slow_*.py'", TESTS_ALONE),
        ("vitest run --exclude src/slow.test.ts", "vitest without a file"),
        ("pytest --ignore=tests/test_a.py", TESTS_ALONE),
        # Shells.
        ("bash -o pipefail -c pytest", TESTS_ALONE),
        ("bash -eo pipefail -c pytest", TESTS_ALONE),
        ("bash +o history -c pytest", TESTS_ALONE),
        ("bash --rcfile pytest -c true", None),
        ("bash --norc scripts/rehearse", "the CI rehearsal"),
        ("sh -- scripts/rehearse", "the CI rehearsal"),
        ("bash -c", None),
    ],
)
def test_the_words_as_the_shell_reads_them(tmp_path, text, why):
    from tools import job_pane

    assert job_pane._why_heavy(["bash", "-c", text], str(tmp_path)) == why


@pytest.mark.parametrize(
    "command,why",
    [
        (["./do.sh"], TESTS_ALONE),
        (["flock", "/run/x.lock", "./do.sh"], TESTS_ALONE),
        (["do.sh"], None),  # looked up on the PATH, so not the file in this folder
        (["bash", "do.sh"], TESTS_ALONE),
        (["bash", "--", "do.sh"], TESTS_ALONE),
        (["bash", "--init-file", "x", "do.sh"], TESTS_ALONE),
        (["./env.sh"], TESTS_ALONE),
        (["./do.py"], None),
        (["./zsh.sh"], None),
        (["./bare.sh"], None),
        (["./gone.sh"], None),
        (["bash", "late.sh"], None),
        (["bash", "bytes.sh"], TESTS_ALONE),
        (["bash"], None),
        ([], None),
        (["bash", "--norc", "do.sh"], TESTS_ALONE),
        (["bash", "-e", "do.sh"], TESTS_ALONE),
        (["bash", "-o", "pipefail", "do.sh"], TESTS_ALONE),
        (["bash", "-O", "extglob", "do.sh"], TESTS_ALONE),
        (["bash", "far.sh"], TESTS_ALONE),
        (["bash", "--", "-e.sh"], TESTS_ALONE),  # a script's name, not an option
    ],
)
def test_the_script_that_is_run(tmp_path, command, why):
    from tools import job_pane

    for name, text in [
        ("do.sh", "#!/bin/sh\npytest\n"),
        ("env.sh", "#!/usr/bin/env bash\npytest\n"),
        ("do.py", "#!/usr/bin/python3\npytest\n"),
        ("zsh.sh", "#!/usr/bin/zsh\npytest\n"),
        ("bare.sh", "pytest\n"),
        ("late.sh", "#" * 1024**2 + "\npytest\n"),
        ("far.sh", "#" * 3000 + "\npytest\n"),
        ("-e.sh", "#!/bin/sh\npytest\n"),
    ]:
        (tmp_path / name).write_text(text)
    (tmp_path / "bytes.sh").write_bytes(b"echo \xff\npytest\n")
    assert job_pane._why_heavy(command, str(tmp_path)) == why


def test_a_script_that_cannot_be_read(tmp_path):
    from tools import job_pane

    (tmp_path / "do.sh").write_text("pytest\n")
    (tmp_path / "do.sh").chmod(0)
    assert job_pane._why_heavy(["bash", "do.sh"], str(tmp_path)) is None


def test_a_script_with_a_hash_counts_too(pane, capsys):
    import hashlib

    (pane / "load").write_text("40")
    Path("do.sh").write_text("pytest\n")
    digest = hashlib.sha256(Path("do.sh").read_bytes()).hexdigest()
    assert start(["--expect-sha256", digest], ["do.sh"]) == 0
    assert handle(capsys)["heavy"] is True
    assert "--why 'pytest without a file' -- " in typed(pane)


def test_the_flag_is_named_as_why(pane, capsys):
    (pane / "load").write_text("40")
    assert start(["--heavy"]) == 0
    assert "--why 'the flag' -- " in typed(pane)


def test_light_for_a_light_job_is_not_logged(pane, capsys):
    assert start(["--light", "it is small"]) == 0
    assert not (pane / "home/.openrig/state/heavy-jobs").exists()


def test_light_needs_a_reason_says_so(pane, capsys):
    assert start(["--light", ""]) == 2
    assert capsys.readouterr().err == "job-pane: --light needs a reason\n"


def test_the_newest_start_is_named(laptop, monkeypatch, capsys):
    other(laptop, "them: 2 tests", 800, started=990)
    other(laptop, "her: 3 mutation", 900, started=950)
    assert turn(laptop, monkeypatch) == 110
    assert capsys.readouterr().out.startswith(
        "job-pane: waits: them: 2 tests has just started\n"
    )


def test_two_minutes_after_a_start_there_is_no_gap(laptop, monkeypatch):
    other(laptop, "them: 2 tests", 800, started=880)
    assert turn(laptop, monkeypatch) == 0


def test_a_job_that_has_ended_but_not_been_collected_counts_for_nothing(
    laptop, monkeypatch
):
    other(laptop, "them: 2 tests", 900)
    laptop.others[0].kill()
    os.waitid(os.P_PID, laptop.others[0].pid, os.WEXITED | os.WNOWAIT)
    assert turn(laptop, monkeypatch) == 0


def test_the_tickets_are_the_users_own(laptop, monkeypatch):
    from tools import job_pane

    assert turn(laptop, monkeypatch) == 0
    folder = Path(os.environ["XDG_RUNTIME_DIR"]) / "job-pane"
    assert folder.stat().st_mode & 0o777 == 0o700
    (ticket,) = folder.glob("*.json*")
    assert ticket.name == f"{1000 * 10**9:020d}-{os.getpid()}.json"
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert job_pane._tickets_folder() == f"/run/user/{os.getuid()}/job-pane"


def test_tickets_that_cannot_be_kept(laptop, capsys):
    Path(os.environ["XDG_RUNTIME_DIR"]).write_text("a file")
    assert main("queue") == 1
    assert capsys.readouterr().err.startswith(
        "job-pane: can't keep the turns of heavy jobs: "
    )


def test_a_log_that_cannot_be_written_holds_nothing_up(laptop, monkeypatch, capsys):
    Path(os.environ["HOME"]).write_text("a file")
    assert turn(laptop, monkeypatch) == 0
    assert capsys.readouterr().err.startswith(
        "job-pane: warning: couldn't write the log of heavy jobs: "
    )


@pytest.mark.parametrize("command,code", [("./gone", 127), ("./plain", 126)])
def test_a_job_that_cannot_be_run(laptop, capsys, tmp_path, monkeypatch, command, code):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(signal, "signal", lambda *args: None)
    Path("plain").write_text("no program")
    assert (
        main(
            "turn",
            "--label",
            "x",
            "--token",
            "abc",
            "--why",
            "the flag",
            "--now",
            "--",
            command,
        )
        == code
    )
    assert capsys.readouterr().err.startswith(f"job-pane: can't run {command}: ")


def test_queue_takes_no_command(capsys):
    assert main("queue", "--", "true") == 2
    assert capsys.readouterr().err == "job-pane: queue takes no command\n"


def started_handle(folder, **changes):
    return {
        "pane_id": "wK:p9",
        "token": "abc",
        "label": "x",
        "log": str(folder / "job.log"),
        "started_at": "2027-01-01T00:00:00Z",
        "agent": None,
        "heavy": True,
        **changes,
    }


@pytest.mark.parametrize(
    "said,waits",
    [
        (None, True),
        ("job-pane: waits: the load is over 12\n", True),
        ("job-pane: starts after 5 seconds (other)\n", True),
        ("echo (abc)\n", True),
        ("\udcff\njob-pane: starts after 5 seconds (abc)\n", False),
        ("job-pane: starts after 5 seconds, without room (abc)\n", False),
    ],
)
def test_a_time_limit_waits_for_the_start_first(monkeypatch, tmp_path, said, waits):
    from tools import job_pane

    asked = []

    def herdr(*args, **kwargs):
        asked.append((args, kwargs))
        return {"result": {"matched_line": "AGENT-EXIT-abc rc=0"}}

    monkeypatch.setattr(job_pane, "_herdr", herdr)
    if said is not None:
        (tmp_path / "job.log").write_bytes(said.encode(errors="surrogateescape"))
    job_pane._wait(started_handle(tmp_path), 7)
    start_line = (
        (
            "pane",
            "wait-output",
            "wK:p9",
            "--regex",
            r"job-pane: starts after .*\(abc\)|AGENT-EXIT-abc rc=[0-9]+",
            "--source",
            "recent-unwrapped",
        ),
        {"answer": True},
    )
    assert asked[:-1] == ([start_line] if waits else [])
    assert asked[-1][0][-2:] == ("--timeout", "7000")


@pytest.mark.parametrize("changes,timeout", [({"heavy": False}, 7), ({}, None)])
def test_other_waits_are_as_before(monkeypatch, tmp_path, changes, timeout):
    from tools import job_pane

    asked = []

    def herdr(*args, **kwargs):
        asked.append(args)
        return {"result": {"matched_line": "AGENT-EXIT-abc rc=0"}}

    monkeypatch.setattr(job_pane, "_herdr", herdr)
    job_pane._wait(started_handle(tmp_path, **changes), timeout)
    assert len(asked) == 1


@pytest.mark.parametrize(
    "code,outcome", [("pane_not_found", "pane_gone"), ("server_gone", None)]
)
def test_a_pane_that_goes_while_its_job_waits(
    monkeypatch, tmp_path, capsys, code, outcome
):
    from tools import job_pane

    def herdr(*args, **kwargs):
        raise job_pane.JobPaneError("herdr failed", herdr_code=code)

    monkeypatch.setattr(job_pane, "_herdr", herdr)
    assert main(
        "wait", "--timeout-seconds", "7", json.dumps(started_handle(tmp_path))
    ) == (0 if outcome else 1)
    if outcome:
        assert json.loads(capsys.readouterr().out) == {"outcome": outcome}


@pytest.mark.parametrize(
    "load,free,why",
    [
        (12.0, 5, "less than 6 GB of memory is free"),  # a load of 12 is not over 12
        (1, 6 - 1024 / GB, "less than 6 GB of memory is free"),  # one kilobyte short
    ],
)
def test_the_edges_of_the_room(laptop, monkeypatch, capsys, load, free, why):
    laptop.load = load
    laptop.free(free)
    laptop.at[100] = lambda: laptop.free(9)
    assert turn(laptop, monkeypatch) == 100
    assert capsys.readouterr().out.startswith(f"job-pane: waits: {why}\n")


def test_the_reason_is_said_again_at_ten_minutes(laptop, monkeypatch, capsys):
    laptop.load = 27
    laptop.at[601] = lambda: setattr(laptop, "load", 1)
    assert turn(laptop, monkeypatch) == 605
    assert capsys.readouterr().out.count("the load is over 12") == 2


def test_each_line_is_out_before_the_job_waits_or_starts(laptop, monkeypatch):
    """The pane's output goes through a pipe, and exec throws away what Python holds."""
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out))
    seen = []
    laptop.load = 40

    def room():
        seen.append(out.getvalue())
        laptop.load = 1

    laptop.at[50] = room
    turn(laptop, monkeypatch, at_start=lambda: seen.append(out.getvalue()))
    waits = b"job-pane: waits: the load is over 12\n"
    assert seen == [waits, waits + b"job-pane: starts after 50 seconds (abc)\n"]


def test_queue_shows_a_job_while_it_waits(laptop, monkeypatch, capsys):
    laptop.load = 40

    def look():
        capsys.readouterr()
        assert main("queue") == 0
        assert capsys.readouterr().out == "waits 0 min  me: 1 tests\n"
        laptop.load = 1

    laptop.at[50] = look
    assert turn(laptop, monkeypatch) == 50


def test_every_heavy_start_of_a_month_is_logged(laptop, monkeypatch):
    turn(laptop, monkeypatch)
    turn(laptop, monkeypatch)
    assert len(log(laptop)) == 2


@pytest.mark.parametrize("last,inside", [(600, True), (700, False)])
def test_the_outer_job_may_be_any_ancestor(monkeypatch, last, inside):
    """700 has ended by the time its parent is asked for."""
    from tools import job_pane

    parents = {os.getpid(): 500, 500: last}
    if last == 600:
        parents[600] = 1

    @contextmanager
    def tickets():
        yield {"1.json": {"pid": 600}}

    monkeypatch.setattr(job_pane, "_tickets", tickets)
    monkeypatch.setattr(
        job_pane,
        "_process",
        lambda pid: ("S", parents[pid], 7) if pid in parents else None,
    )
    assert job_pane._inside_heavy() is inside


def test_the_real_chain_of_parents_is_read(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    (tmp_path / "job-pane").mkdir()
    mine = {**GOOD, "label": "outer", "pid": os.getpid(), "started": 2}
    mine["born"] = born(os.getpid())
    (tmp_path / "job-pane/1.json").write_text(json.dumps(mine))
    ask = "from tools import job_pane; print(job_pane._inside_heavy())"
    said = subprocess.run(
        # The ``:`` keeps the shell, so the ticket is two parents up.
        ["sh", "-c", f"{shlex.quote(sys.executable)} -c {shlex.quote(ask)}; :"],
        capture_output=True,
        text=True,
        check=True,
        cwd=Path(__file__).parent.parent,
    )
    assert said.stdout == "True\n"


def test_a_process_may_have_any_name():
    from tools import job_pane

    code = (
        "import time; open('/proc/self/comm', 'wb').write(b') 7 \\xff');"
        "print(flush=True); time.sleep(30)"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE
    ) as child:
        try:
            child.stdout.readline()
            stat = Path(f"/proc/{child.pid}/stat").read_bytes()
            started = int(stat.rpartition(b")")[2].split()[19])
            assert job_pane._process(child.pid)[1:] == (os.getpid(), started)
        finally:
            child.kill()


@pytest.mark.parametrize("missing", ["--label", "--token", "--why"])
def test_turn_needs_all_it_is_told(laptop, monkeypatch, missing):
    def execvp(file, words):
        raise AssertionError("the job ran")

    monkeypatch.setattr(os, "execvp", execvp)
    told = {"--label": "x", "--token": "abc", "--why": "the flag"}
    del told[missing]
    words = [word for pair in told.items() for word in pair]
    assert main("turn", *words, "--now", "--", "true") == 2


def test_the_help_names_the_reason(capsys):
    assert main("start", "--help") == 0
    assert "--light REASON" in capsys.readouterr().out


TRACED = """
import ctypes, os, signal, sys
libc = ctypes.CDLL(None, use_errno=True)
if libc.ptrace(0, 0, None, None):  # PTRACE_TRACEME: the parent traces this process
    sys.exit(os.strerror(ctypes.get_errno()))
os.kill(os.getpid(), signal.SIGSTOP)
"""


def test_a_traced_waiting_job_holds_up_nobody(laptop, monkeypatch):
    """A job that a debugger has halted is halted as much as one after Ctrl-Z."""
    child = subprocess.Popen(
        [sys.executable, "-c", TRACED], stderr=subprocess.PIPE, text=True
    )
    laptop.others.append(child)  # the fixture ends it and waits for it
    status = os.waitpid(child.pid, os.WUNTRACED)[1]
    if not os.WIFSTOPPED(status):
        pytest.skip(f"ptrace isn't allowed here: {child.stderr.read().strip()}")
    child.stderr.close()
    stat = Path(f"/proc/{child.pid}/stat").read_text()
    assert stat.rpartition(")")[2].split()[0] == "t"
    folder = Path(os.environ["XDG_RUNTIME_DIR"]) / "job-pane"
    folder.mkdir(parents=True)
    ticket = {**GOOD, "pid": child.pid, "born": born(child.pid), "asked": 900}
    (folder / f"{900 * 10**9:020d}-{child.pid}.json").write_text(json.dumps(ticket))
    assert turn(laptop, monkeypatch) == 0


def test_a_heavy_start_warns_of_nothing(laptop, monkeypatch):
    """A warning would stand in the job's log, among the job's own lines."""
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        turn(laptop, monkeypatch)
    assert [str(w.message) for w in seen if w.category is RuntimeWarning] == []
