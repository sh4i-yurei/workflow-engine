"""Deleting the pytest folders that killed test runs left behind."""

import fcntl
import getpass
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import time

import pytest

from tools import pytest_tidy

ENDED = 4001
RUNNING = 4002
NESTED = 7
BROWSER = 8
HIDDEN = 9
FIRST = "pid:[4026531836]"


@pytest.fixture
def proc(tmp_path, monkeypatch):
    """A /proc with my processes, sandboxed ones included, and one of root's."""
    folder = tmp_path / "proc"
    (folder / "self/ns").mkdir(parents=True)
    (folder / "self/ns/pid").symlink_to(FIRST)
    (folder / "uptime").write_text("1 1\n")
    me = os.getuid()
    process(folder, RUNNING, me, f"{RUNNING}")
    process(folder, 4003, me, f"4003\t{NESTED}")
    process(folder, 4004, me, f"4004\t5\t{BROWSER}", "/opt/python3/chrome")
    process(folder, HIDDEN, me, f"{HIDDEN}", None)
    process(folder, 2, me + 1, "2")
    readlink = os.readlink

    def guarded(path):
        if path == folder / str(HIDDEN) / "exe":
            raise PermissionError
        return readlink(path)

    monkeypatch.setattr(os, "readlink", guarded)
    monkeypatch.setattr(pytest_tidy, "PROC", folder)
    return folder


def process(proc, pid, uid, pids, exe="/usr/bin/python3.14"):
    (proc / str(pid)).mkdir()
    if exe:
        (proc / str(pid) / "exe").symlink_to(exe)
    (proc / str(pid) / "status").write_text(
        f"Name:\ta:b\nPid:\t{pid}\nUid:\t{uid}\t99\t99\t99\nNSpid:\t{pids}\n"
    )


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "pytest-of-me"
    folder.mkdir()
    yield folder
    # A failed test must not leave folders that pytest can't delete either.
    subprocess.run(["chmod", "-R", "u+rwx", folder], check=True)


def run_folder(root, name, lock):
    folder = root / name
    (folder / "test_x0").mkdir(parents=True)
    (folder / "test_x0/file").write_text("kept?")
    if lock is not None:
        (folder / ".lock").write_text(str(lock))
    return folder


def names(root):
    return sorted(path.name for path in root.iterdir())


def tidy(root, command="pass"):
    return pytest_tidy.main([command, "--root", str(root)])


def test_pass_deletes_only_folders_whose_process_has_ended(proc, root, capsys):
    run_folder(root, "pytest-1", RUNNING)
    run_folder(root, "pytest-20", ENDED)
    run_folder(root, "pytest-3", NESTED)
    run_folder(root, "pytest-4", None)
    run_folder(root, "pytest-5", "")
    run_folder(root, "pytest-6", 2)
    run_folder(root, "pytest-9", BROWSER)
    run_folder(root, "pytest-10", HIDDEN)
    run_folder(root, "garbage-ab12", ENDED)
    run_folder(root, "garbage-cd34", RUNNING)
    run_folder(root, "pytest-7-notes", ENDED)
    run_folder(root, "my-pytest-8", ENDED)
    assert tidy(root) == 0
    assert names(root) == [
        "garbage-cd34",
        "my-pytest-8",
        "pytest-1",
        "pytest-10",
        "pytest-3",
        "pytest-4",
        "pytest-5",
        "pytest-7-notes",
    ]
    assert capsys.readouterr() == (
        f"deleted {root}/garbage-ab12\n"
        f"deleted {root}/pytest-20\n"
        f"deleted {root}/pytest-6\n"
        f"deleted {root}/pytest-9\n",
        "",
    )


def test_status_names_the_folders_and_deletes_nothing(proc, root, capsys):
    run_folder(root, "pytest-1", ENDED)
    run_folder(root, "pytest-2", RUNNING)
    run_folder(root, "pytest-3", ENDED)
    assert tidy(root, "status") == 0
    assert names(root) == ["pytest-1", "pytest-2", "pytest-3"]
    assert capsys.readouterr() == (
        f"would delete {root}/pytest-1\nwould delete {root}/pytest-3\n",
        "",
    )


@pytest.mark.parametrize("command", ["status", "pass"])
def test_nothing_abandoned_prints_nothing(proc, root, capsys, command):
    run_folder(root, "pytest-1", RUNNING)
    assert tidy(root, command) == 0
    assert tidy(root / "missing", command) == 0
    assert names(root) == ["pytest-1"]
    assert capsys.readouterr() == ("", "")


def test_links_are_never_followed(proc, root, tmp_path):
    outside = run_folder(tmp_path, "outside", ENDED)
    (root / "pytest-9").symlink_to(outside)
    folder = run_folder(root, "pytest-1", ENDED)
    (folder / "test_x0/link").symlink_to(outside)
    (folder / "test_x0").chmod(0o500)
    outside.chmod(0o755)
    assert tidy(root) == 0
    assert names(root) == ["pytest-9"]
    assert (outside / "test_x0/file").read_text() == "kept?"
    assert outside.stat().st_mode & 0o777 == 0o755


def test_a_linked_root_is_refused(proc, root, tmp_path, capsys):
    run_folder(root, "pytest-1", ENDED)
    link = tmp_path / "link"
    link.symlink_to(root)
    assert tidy(link) == 1
    assert names(root) == ["pytest-1"]
    assert capsys.readouterr() == (
        "",
        f"pytest-tidy: nothing deleted: {link} is a link or belongs to someone else\n",
    )


def test_a_root_of_another_user_is_refused(proc, root, monkeypatch, capsys):
    run_folder(root, "pytest-1", ENDED)
    monkeypatch.setattr(os, "getuid", lambda: root.stat().st_uid + 1)
    assert tidy(root) == 1
    assert names(root) == ["pytest-1"]
    assert "belongs to someone else" in capsys.readouterr().err


def test_a_sandbox_deletes_nothing(proc, root, capsys):
    run_folder(root, "pytest-1", ENDED)
    (proc / "self/ns/pid").unlink()
    (proc / "self/ns/pid").symlink_to("pid:[4026533057]")
    assert tidy(root) == 1
    assert names(root) == ["pytest-1"]
    assert capsys.readouterr() == (
        "",
        "pytest-tidy: nothing deleted: inside a sandbox, where other processes are hidden\n",
    )


def test_an_unreadable_process_deletes_nothing(proc, root, capsys):
    run_folder(root, "pytest-1", ENDED)
    (proc / "4006/status").mkdir(parents=True)
    assert tidy(root) == 1
    assert names(root) == ["pytest-1"]
    assert capsys.readouterr().err.startswith("pytest-tidy: nothing deleted: ")


@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError])
def test_a_process_that_ends_while_being_read_is_skipped(
    proc, root, monkeypatch, error
):
    run_folder(root, "pytest-1", ENDED)
    run_folder(root, "pytest-2", RUNNING)
    run_folder(root, "pytest-3", NESTED)
    process(proc, 1, os.getuid(), "1")
    process(proc, 3, os.getuid(), f"3\t{ENDED}", None)
    read_text = Path.read_text

    def vanish(path, *args, **kwargs):
        if path == proc / "1/status":
            raise error
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", vanish)
    assert tidy(root) == 0
    assert names(root) == ["pytest-2", "pytest-3"]


def test_runs_that_start_or_finish_during_the_look_are_left(proc, root, monkeypatch):
    finished = run_folder(root, "pytest-1", ENDED)
    running_pids = pytest_tidy.running_pids

    def look():
        pids = running_pids()
        (finished / ".lock").unlink()
        run_folder(root, "pytest-2", 4005)
        return pids

    monkeypatch.setattr(pytest_tidy, "running_pids", look)
    assert tidy(root) == 0
    assert names(root) == ["pytest-1", "pytest-2"]


def test_a_folder_reused_during_the_look_is_left(proc, root, monkeypatch):
    reused = run_folder(root, "pytest-1", ENDED)
    running_pids = pytest_tidy.running_pids

    def look():
        pids = running_pids()
        (reused / ".lock").write_text("4005")
        return pids

    monkeypatch.setattr(pytest_tidy, "running_pids", look)
    assert tidy(root) == 0
    assert names(root) == ["pytest-1"]


@pytest.mark.parametrize(
    "name", [b"aaaaaaaaaaaaaa\xc3", "a\u2028b".encode(), b"a\x1cb", b"", b"Uid:\t0"]
)
def test_a_process_with_an_odd_name_is_read_like_any_other(proc, root, name):
    run_folder(root, "pytest-1", ENDED)
    run_folder(root, "pytest-2", RUNNING)
    status = proc / str(RUNNING) / "status"
    status.write_bytes(status.read_bytes().replace(b"a:b", name))
    assert tidy(root) == 0
    assert names(root) == ["pytest-2"]


def test_a_second_pass_waits_and_then_looks_afresh(proc, root):
    folder = run_folder(root, "pytest-1", ENDED)
    first = os.open(root, os.O_RDONLY)
    fcntl.flock(first, fcntl.LOCK_EX)
    second = threading.Thread(target=tidy, args=(root,))
    second.start()
    second.join(0.5)
    waited = second.is_alive()
    # The first pass deleted the folder, and a new run took its number.
    (folder / ".lock").write_text(str(RUNNING))
    os.close(first)
    second.join(30)
    assert waited
    assert not second.is_alive()
    assert names(root) == ["pytest-1"]


def test_a_pass_holds_others_off_until_it_has_deleted(proc, root, monkeypatch):
    run_folder(root, "pytest-1", ENDED)
    rmtree = pytest_tidy.shutil.rmtree
    started, release = threading.Event(), threading.Event()
    deleted = []

    def slow(folder):
        deleted.append(folder)
        started.set()
        release.wait(30)
        rmtree(folder)

    monkeypatch.setattr(pytest_tidy.shutil, "rmtree", slow)
    first = threading.Thread(target=tidy, args=(root,))
    second = threading.Thread(target=tidy, args=(root,))
    first.start()
    try:
        assert started.wait(30)
        second.start()
        second.join(0.5)
        waited = second.is_alive()
    finally:
        release.set()
    first.join(30)
    second.join(30)
    assert deleted == [root / "pytest-1"]
    assert waited
    assert not first.is_alive()
    assert not second.is_alive()


def test_folders_a_test_locked_down_are_deleted(proc, root):
    folder = run_folder(root, "pytest-1", ENDED)
    deep = folder / "test_x0/deep"
    deep.mkdir()
    (deep / "file").write_text("")
    deep.chmod(0)
    (folder / "test_x0").chmod(0o500)
    assert tidy(root) == 0
    assert names(root) == []


def test_one_folder_that_fails_does_not_stop_the_rest(proc, root, monkeypatch, capsys):
    for number in (1, 2, 3):
        run_folder(root, f"pytest-{number}", ENDED)
    rmtree = pytest_tidy.shutil.rmtree

    def refuse(folder):
        if folder.name == "pytest-2":
            raise OSError("disk trouble")
        rmtree(folder)

    monkeypatch.setattr(pytest_tidy.shutil, "rmtree", refuse)
    assert tidy(root) == 1
    assert names(root) == ["pytest-2"]
    assert capsys.readouterr() == (
        f"deleted {root}/pytest-1\ndeleted {root}/pytest-3\n",
        f"pytest-tidy: could not delete {root}/pytest-2: disk trouble\n",
    )


def test_a_folder_pytest_deleted_first_is_not_a_failure(proc, root, monkeypatch):
    run_folder(root, "pytest-1", ENDED)
    rmtree = pytest_tidy.shutil.rmtree

    def beaten(folder):
        rmtree(folder)
        rmtree(folder)

    monkeypatch.setattr(pytest_tidy.shutil, "rmtree", beaten)
    assert tidy(root) == 0
    assert names(root) == []


def test_the_default_root_is_where_pytest_puts_its_folders(
    proc, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(pytest_tidy.tempfile, "tempdir", str(tmp_path))
    root = tmp_path / f"pytest-of-{getpass.getuser()}"
    run_folder(root, "pytest-1", ENDED)
    monkeypatch.setattr(sys, "argv", ["pytest-tidy", "pass"])
    assert pytest_tidy.main() == 0
    assert names(root) == []


def test_a_real_run_is_left_while_it_runs_and_deleted_once_killed(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        pytest_tidy, "FIRST_PID_NAMESPACE", os.readlink("/proc/self/ns/pid")
    )
    case = tmp_path / "test_slow.py"
    case.write_text(
        "import time\n"
        "def test_slow(tmp_path):\n"
        "    (tmp_path / 'ready').write_text('')\n"
        "    time.sleep(60)\n"
    )
    root = tmp_path / f"pytest-of-{getpass.getuser()}"
    run = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(case)],
        cwd=tmp_path,
        env={**os.environ, "PYTEST_DEBUG_TEMPROOT": str(tmp_path)},
        stdout=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while not list(root.glob("pytest-0/test_slow0/ready")):
            assert time.monotonic() < deadline, "the run never started"
            time.sleep(0.05)
        assert tidy(root) == 0
        assert (root / "pytest-0/.lock").read_text() == str(run.pid)
    finally:
        run.send_signal(signal.SIGKILL)
        run.wait()
    assert (root / "pytest-0/.lock").exists()
    assert tidy(root) == 0
    assert not (root / "pytest-0").exists()


def test_an_unknown_command_is_refused(proc, root, capsys):
    run_folder(root, "pytest-1", ENDED)
    with pytest.raises(SystemExit) as ended:
        tidy(root, "sweep")
    assert ended.value.code == 2
    assert names(root) == ["pytest-1"]
    error = capsys.readouterr().err
    assert error.startswith("usage: pytest-tidy ")
    assert "invalid choice: 'sweep'" in error


def test_the_file_runs_as_a_program_and_says_what_it_does(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["pytest-tidy", "--help"])
    with pytest.raises(SystemExit) as ended:
        runpy.run_path(pytest_tidy.__file__, run_name="__main__")
    assert ended.value.code == 0
    assert "that killed test runs left behind" in capsys.readouterr().out


def test_help_says_what_the_program_does(capsys):
    with pytest.raises(SystemExit):
        pytest_tidy.main(["--help"])
    assert pytest_tidy.__doc__ in capsys.readouterr().out
