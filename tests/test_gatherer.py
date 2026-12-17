"""Contract tests for the queue gatherer helper.

The command line runs in-process, so coverage and mutation see it. Only the fake
``rig`` on ``PATH`` runs as a separate process, as the real one does.
"""

import contextlib
import importlib
import io
import json
import os
import re
import runpy
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools/gatherer.py"
SOURCE_FIXTURES = Path(__file__).parent / "fixtures/gatherer"
DOCUMENTS = "/var/home/sh4i_yurei/Documents"
PI_FILES = (
    "settings.json",
    "models.json",
    "APPEND_SYSTEM.md",
    "extensions/gatherer.ts",
)


def run_cli(args, *, stdin="", getcwd=None, as_script=False):
    """Run ``gatherer.py <args>`` in this process and return what a shell would see.

    The module is imported under its own name, so mutation testing can tell which
    test reached which function: run as ``__main__``, every function would be
    recorded under that name and match no mutant. ``as_script`` runs it the way
    ``python tools/gatherer.py`` does, for the one test of the script guard.
    """
    if not SCRIPT.exists():
        return SimpleNamespace(
            returncode=2, stdout="", stderr=f"can't open file {SCRIPT}"
        )
    out = io.BytesIO()
    err = io.StringIO()
    stdout = io.TextIOWrapper(out, encoding="utf-8", write_through=True)
    saved = (sys.argv, sys.stdin, sys.stdout, sys.stderr, os.getcwd)
    sys.argv = [str(SCRIPT), *args]
    raw = stdin if isinstance(stdin, bytes) else stdin.encode()
    sys.stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
    sys.stdout, sys.stderr = stdout, err
    if getcwd is not None:
        os.getcwd = lambda: getcwd
    sys.modules.pop("tools.gatherer", None)
    try:
        if as_script:
            runpy.run_module("tools.gatherer", run_name="__main__")
        else:
            sys.exit(importlib.import_module("tools.gatherer").run())
        code = 0
    except SystemExit as exit_:
        code = exit_.code if isinstance(exit_.code, int) else 1
    finally:
        stdout.flush()
        sys.argv, sys.stdin, sys.stdout, sys.stderr, os.getcwd = saved
    return SimpleNamespace(
        returncode=code,
        stdout=out.getvalue().decode(errors="surrogateescape"),
        stderr=err.getvalue(),
    )


@pytest.fixture
def rig(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "rig"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json,os,sys\n"
        "from pathlib import Path\n"
        "root=Path(os.environ['FAKE_RIG_ROOT'])\n"
        "with (root/'calls').open('a') as out: out.write(json.dumps(sys.argv[1:])+'\\n')\n"
        "responses=json.loads((root/'responses').read_text())\n"
        "status,output,error=responses.pop(0)\n"
        "(root/'responses').write_text(json.dumps(responses))\n"
        "sys.stdout.write(output);sys.stderr.write(error);sys.exit(status)\n"
    )
    executable.chmod(0o755)

    def run(args, responses=(), *, stdin="", cwd=None, extra_env=None):
        (tmp_path / "responses").write_text(json.dumps(responses))
        (tmp_path / "calls").write_text("")
        with monkeypatch.context() as patch:
            patch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
            patch.setenv("FAKE_RIG_ROOT", str(tmp_path))
            for key, value in (extra_env or {}).items():
                patch.setenv(key, value)
            patch.chdir(cwd or tmp_path)
            result = run_cli(args, stdin=stdin)
        calls = [
            json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()
        ]
        return result, calls

    return run


def reply(value, status=0, error=""):
    return [status, json.dumps(value) if not isinstance(value, str) else value, error]


def row(name, state="pending", created="20:00", tags=()):
    value = json.loads((SOURCE_FIXTURES / "pending-fresh.json").read_text())
    value.update(
        qitemId=name,
        state=state,
        tsCreated=f"2026-12-16T{created}:00.000Z",
        tags=list(tags),
        sourceSession="caller@rig-x",
        body=f"Question for {name}",
    )
    return value


def task(result, expected_id):
    assert result.returncode == 0, result.stderr
    value = json.loads(result.stdout)
    assert value == {
        "action": "task",
        "id": expected_id,
        "source": "caller@rig-x",
        "body": f"Question for {expected_id}",
    }


def test_p1_oldest_pending_is_claimed_and_shown(rig):
    old, new = row("old", created="19:00"), row("new")
    result, calls = rig(
        ["take"],
        [reply([new, old]), reply(old), reply(old)],
        extra_env={"OPENRIG_SESSION_NAME": "test-gatherer@rig-x"},
    )
    task(result, "old")
    assert calls == [
        ["queue", "list", "--owned", "--state", "pending,in-progress", "--json"],
        ["queue", "claim", "old", "--json"],
        ["queue", "show", "old", "--full", "--json"],
    ]


def test_p2_sweep_rows_are_ignored(rig):
    result, calls = rig(
        ["take"], [reply([row("finding", tags=["stuck-sweep-finding"])])]
    )
    idle(result)
    assert len(calls) == 1


def test_p2_a_row_without_tags_is_still_taken(rig):
    # rig sends tags on every row; a row without the field is no sweep finding.
    untagged = row("A")
    del untagged["tags"]
    result, calls = rig(["take"], [reply([untagged]), reply(untagged), reply(untagged)])
    task(result, "A")
    assert [c[1] for c in calls] == ["list", "claim", "show"]


def idle(result):
    assert result.returncode == 0, result.stderr
    assert result.stdout == '{"action": "idle"}\n'


def test_p3_empty_and_attempted_recovery(rig):
    result, calls = rig(["take"], [reply([])])
    idle(result)
    assert len(calls) == 1
    recovered = row("X", state="in-progress")
    result, calls = rig(["take", "--attempted", "W,X"], [reply([recovered])])
    idle(result)
    assert len(calls) == 1
    result, calls = rig(["take"], [reply([recovered]), reply(recovered)])
    task(result, "X")
    assert all(call[1] != "claim" for call in calls)


def test_p3_take_without_attempted_resumes_any_in_progress_row(rig):
    # With no --attempted list no row counts as attempted, whatever its id.
    current = row("XXXX", state="in-progress")
    result, calls = rig(["take"], [reply([current]), reply(current)])
    task(result, "XXXX")
    assert [c[1] for c in calls] == ["list", "show"]


def test_p4_in_progress_precedes_pending(rig):
    current, pending = row("X", state="in-progress"), row("Y", created="19:00")
    result, calls = rig(["take"], [reply([pending, current]), reply(current)])
    task(result, "X")
    assert all(call[1] != "claim" for call in calls)


def test_p5_claim_refusals_continue_and_list_error(rig):
    first, second = row("A", created="19:00"), row("B")
    # The real refusal is JSON on stdout with an empty stderr (claim-refused.*).
    refusal = (SOURCE_FIXTURES / "claim-refused.json").read_text()
    changed = (SOURCE_FIXTURES / "update-expect-state-refused.json").read_text()
    result, calls = rig(
        ["take"],
        [reply([first, second]), reply(refusal, 1), reply(second), reply(second)],
    )
    task(result, "B")
    assert [c[2] for c in calls if c[1] == "claim"] == ["A", "B"]
    result, calls = rig(
        ["take"], [reply([first, second]), reply(refusal, 1), reply(changed, 1)]
    )
    idle(result)
    assert [c[1] for c in calls] == ["list", "claim", "claim"]
    result, calls = rig(["take"], [reply([first]), reply("", 1, "daemon down")])
    assert result.returncode == 1
    assert json.loads(result.stdout) == {"action": "error", "message": "daemon down"}
    assert [c[1] for c in calls] == ["list", "claim"]
    result, _ = rig(["take"], [reply("", 1, "list unavailable")])
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "action": "error",
        "message": "list unavailable",
    }
    # The extension always passes --attempted; its refusals are JSON too.
    result, _ = rig(["take", "--attempted", "W"], [reply("", 1, "list unavailable")])
    assert result.returncode == 1
    assert json.loads(result.stdout) == {
        "action": "error",
        "message": "list unavailable",
    }
    assert result.stderr == ""
    result, _ = rig(["take"], [reply("not json")])
    assert result.returncode == 1
    assert "invalid JSON" in json.loads(result.stdout)["message"]


NO_ROOM = (
    "[no room left for more reading: call answer_row now with what you found, "
    "or with no citations and an answer starting NOT FOUND:]\n"
)


def note(line, offset):
    return (
        f"[cut at line {line} of this result; "
        f"read again with offset {offset} to continue]\n"
    )


def test_p6_cap_room_and_line_boundary(rig):
    full = "a" * 99 + "\n"
    result, _ = rig(["cap", "--used-tokens", "4400"], stdin=full * 120)
    assert result.returncode == 0
    assert result.stdout == full * 120
    # 8,400 used leaves 1,840 tokens, 5,520 bytes: 55 whole lines.
    result, _ = rig(["cap", "--used-tokens", "8400"], stdin=full * 120)
    assert result.stdout == full * 55 + note(56, 56)
    # 9,000 used leaves 1,240 tokens, 3,720 bytes: 37 whole lines.
    result, _ = rig(["cap", "--used-tokens", "9000"], stdin=full * 120)
    assert result.stdout == full * 37 + note(38, 38)
    # A read that started at file line 41 continues at offset 38 + 40.
    result, _ = rig(["cap", "--used-tokens", "9000", "--start", "40"], stdin=full * 120)
    assert result.stdout == full * 37 + note(38, 78)
    result, _ = rig(["cap", "--used-tokens", "0"], stdin=full * 400)
    assert result.stdout == full * 120 + note(121, 121)
    result, _ = rig(["cap", "--used-tokens", "0"], stdin=full * 120 + "b")
    assert result.stdout == full * 120 + note(121, 121)
    # 9,740 used leaves exactly 500 tokens, which is still room.
    result, _ = rig(["cap", "--used-tokens", "9740"], stdin=full * 120)
    assert result.stdout == full * 15 + note(16, 16)
    for used in ("9741", "10300"):
        result, _ = rig(["cap", "--used-tokens", used], stdin=full * 120)
        assert result.stdout == NO_ROOM
    result, _ = rig(["cap", "--used-tokens", "10300"], stdin="tiny\n")
    assert result.stdout == NO_ROOM


def test_p6_cap_never_keeps_more_than_the_limit(rig):
    # 119 lines of 100 bytes, then a line whose newline is byte 12,000: one past
    # the 12,000-byte limit, so that line must not be kept.
    full = "a" * 99 + "\n"
    data = full * 119 + "b" * 100 + "\n" + full
    result, _ = rig(["cap", "--used-tokens", "0"], stdin=data)
    assert result.stdout == full * 119 + note(120, 120)
    assert len(result.stdout.removesuffix(note(120, 120)).encode()) <= 12000


def test_p6_cap_keeps_a_first_line_that_is_only_a_newline(rig):
    # The only newline inside the 12,000-byte limit is the first byte, so the
    # kept part is that one empty line and the read continues at line 2.
    result, _ = rig(["cap", "--used-tokens", "0"], stdin="\n" + "a" * 13000 + "\n")
    assert result.returncode == 0
    assert result.stdout == "\n" + note(2, 2)


def test_p7_cap_keeps_utf8_lines_whole(rig):
    line = "ø漢" * 30 + "\n"  # 151 bytes: two- and three-byte characters
    result, _ = rig(["cap", "--used-tokens", "8400"], stdin=line * 200)
    assert result.returncode == 0
    kept = result.stdout.removesuffix(note(37, 37))
    assert kept == line * 36
    assert len(kept.encode()) == 5436 <= 5520


def test_p12_fail_closes_honestly(rig):
    result, calls = rig(["fail", "row-a", "tool limit"], [reply({})])
    assert result.returncode == 0
    assert calls == [
        [
            "queue",
            "update",
            "row-a",
            "--state",
            "done",
            "--closure-reason",
            "no-follow-on",
            "--expect-state",
            "in-progress",
            "--resolution=NOT ANSWERED: tool limit",
        ]
    ]
    # Each word after the row id is part of the reason.
    result, calls = rig(["fail", "row-a", "tool", "limit"], [reply({})])
    assert result.returncode == 0
    assert calls[0][-1] == "--resolution=NOT ANSWERED: tool limit"


def test_p16_config_is_bounded_and_read_only():
    folder = ROOT / "agents/gatherer/pi"
    assert (folder / "models.json").exists()
    models = json.loads((folder / "models.json").read_text())
    settings = json.loads((folder / "settings.json").read_text())
    provider = models["providers"]["llamaswap"]
    assert provider["baseUrl"] == "https://wsopticon1.tail4cf2f3.ts.net/v1"
    assert len(provider["models"]) == 1
    model = provider["models"][0]
    assert model["id"] == "gen"
    assert model["contextWindow"] == 16384
    assert model["input"] == ["text"]
    assert model["reasoning"] is True
    assert model["compat"]["thinkingFormat"] == "qwen-chat-template"
    assert settings["defaultTools"] == ["read", "grep", "find", "ls"]
    assert settings["defaultThinkingLevel"] == "off"
    assert settings["compaction"]["enabled"] is False
    assert settings["retry"]["provider"]["maxRetries"] >= 100000


def test_p16_instructions_say_why_searches_start_narrow():
    text = (ROOT / "agents/gatherer/pi/APPEND_SYSTEM.md").read_text()
    # The reason is what lets the model apply the rule to cases it does not name.
    assert "never from Documents itself, because the worktrees and the vault" in text
    assert "copies of the same files" in text
    # Configuration text kept under 300 tokens, at 3 bytes per token.
    assert len(text.encode()) < 900


def test_p17_room_arithmetic(rig):
    result, _ = rig(["cap", "--used-tokens", "4400", "--room"], stdin="")
    assert result.returncode == 0
    assert json.loads(result.stdout) == {"tokens": 5840, "bytes": 17520}
    result, _ = rig(["cap", "--used-tokens", "10300", "--room"])
    assert json.loads(result.stdout) == {"tokens": -60, "bytes": 0}


def test_p17_cap_requires_used_tokens(rig):
    result, calls = rig(["cap"], stdin="data\n")
    assert result.returncode == 2
    assert "the following arguments are required: --used-tokens" in result.stderr
    assert result.stdout == ""
    assert calls == []


def committed_helper(tmp_path, *, omit=None):
    """A repository holding gatherer.py and the Pi files, as committed."""
    assert SCRIPT.exists(), "tools/gatherer.py is missing"
    source = tmp_path / "repo"
    (source / "tools").mkdir(parents=True)
    (source / "tools/gatherer.py").write_bytes(SCRIPT.read_bytes())
    pi_source = ROOT / "agents/gatherer/pi"
    for relative in PI_FILES:
        if relative == omit:
            continue
        destination = source / "agents/gatherer/pi" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((pi_source / relative).read_bytes())
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
        check=True,
    )
    return source


def head(repo):
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Everything launch reads, faked: the environment, PATH, cwd and execv."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bwrap = bin_dir / "bwrap"
    bwrap.write_text("#!/bin/sh\nexit 99\n")
    bwrap.chmod(0o755)
    state = tmp_path / "state/pi/s"
    agent = state / "agent"
    agent.mkdir(parents=True)
    for key in list(os.environ):
        if key.startswith("OPENRIG_") or key.startswith("PI_"):
            monkeypatch.delenv(key)
    environment = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "HOME": "/var/home/sh4i_yurei",
        "USER": "sh4i_yurei",
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
        "OPENRIG_SESSION_NAME": "local-helpers-gatherer@workflow-engine",
        "OPENRIG_URL": "http://127.0.0.1:7433",
        "PI_CODING_AGENT_DIR": str(agent),
        "PI_CODING_AGENT_SESSION_DIR": str(state / "sessions"),
        "SSH_AUTH_SOCK": "/run/user/1000/ssh-agent.socket",
        "GH_TOKEN": "secret-token",
        "ANTHROPIC_API_KEY": "secret-key",
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    execs = []
    monkeypatch.setattr(os, "execv", lambda path, args: execs.append((path, args)))
    return SimpleNamespace(
        tmp=tmp_path,
        bin=bin_dir,
        bwrap=str(bwrap),
        state=state,
        agent=agent,
        execs=execs,
        environment=environment,
    )


def launch_in(
    sandbox,
    monkeypatch,
    repo,
    *,
    cwd=DOCUMENTS,
    acceptance=False,
    args=("--", "/path/pi", "--mode", "rpc"),
):
    """Run launch as the gatherer.py inside ``repo``, from ``cwd``."""
    from tools import gatherer

    real_exists = Path.exists
    target = Path(DOCUMENTS) / "worktrees/gatherer-acceptance"

    def exists(path, *args, **kwargs):
        if path == target:
            return acceptance
        return real_exists(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(gatherer, "__file__", str(repo / "tools/gatherer.py"))
        patch.setattr(Path, "exists", exists)
        patch.setattr(os, "getcwd", lambda: cwd)
        return gatherer.main(["launch", *args])


def binds(argv, flag="--ro-bind"):
    return [argv[i + 1] for i, item in enumerate(argv) if item == flag]


CODE = (
    "workflow-engine",
    "workflow-engine-backend",
    "workflow-engine-wt-pods",
    "claude-config",
    "claude-config-wt",
    "codex-config",
    "keepbreathing-infra",
    "keepbreathing",
    "keepbreath-contact-api",
    "jev-decision-layer",
    "ci-workflows",
    "dot-github",
    "engine-verify",
    "pong_project",
)
VAULT = (
    "05_Agents",
    "07_Issues",
    "10_Projects",
    "20_Buildlogs",
    "30_Posts",
    "40_Reference",
    "60_Operational_Manual",
    "70_Research",
    "INDEX.md",
)


@pytest.mark.parametrize("acceptance", [False, True])
def test_p13_launch_copies_committed_files_and_builds_sandbox(
    sandbox, monkeypatch, capsys, acceptance
):
    repo = committed_helper(sandbox.tmp)
    committed = {
        name: (repo / "agents/gatherer/pi" / name).read_bytes() for name in PI_FILES
    }
    (repo / "agents/gatherer/pi/APPEND_SYSTEM.md").write_text("edited, not committed\n")
    (sandbox.agent / "settings.json").write_text("an older copy\n")
    (sandbox.agent / "AGENTS.md").write_text("written by OpenRig\n")
    assert launch_in(sandbox, monkeypatch, repo, acceptance=acceptance) == 0
    for name in PI_FILES:
        assert (sandbox.agent / name).read_bytes() == committed[name]
    assert (sandbox.agent / "AGENTS.md").read_text() == "written by OpenRig\n"
    assert capsys.readouterr().err == f"gatherer Pi files from {head(repo)}\n"

    [(path, argv)] = sandbox.execs
    assert path == sandbox.bwrap
    assert argv[:2] == [sandbox.bwrap, "--clearenv"]
    position = 2
    env = {}
    while argv[position] == "--setenv":
        env[argv[position + 1]] = argv[position + 2]
        position += 3
    assert env == {
        "PATH": "/var/home/sh4i_yurei/.npm-global/bin:/usr/bin:/bin",
        "HOME": "/var/home/sh4i_yurei",
        "USER": "sh4i_yurei",
        "LANG": "C.UTF-8",
        "TERM": "xterm-256color",
        "OPENRIG_SESSION_NAME": "local-helpers-gatherer@workflow-engine",
        "OPENRIG_URL": "http://127.0.0.1:7433",
        "PI_CODING_AGENT_DIR": str(sandbox.agent),
        "PI_CODING_AGENT_SESSION_DIR": str(sandbox.state / "sessions"),
        "PI_SKIP_VERSION_CHECK": "1",
    }
    rest = argv[position:]
    system = [
        "--ro-bind",
        "/usr",
        "/usr",
        "--symlink",
        "usr/bin",
        "/bin",
        "--symlink",
        "usr/sbin",
        "/sbin",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64",
        "/lib64",
        "--ro-bind",
        "/etc",
        "/etc",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
    ]
    assert rest[: len(system)] == system
    rest = rest[len(system) :]
    allowed = [f"{DOCUMENTS}/{name}" for name in CODE]
    allowed += [f"{DOCUMENTS}/Second_Brain/{name}" for name in VAULT]
    if acceptance:
        allowed.append(f"{DOCUMENTS}/worktrees/gatherer-acceptance")
    allowed += [
        "/var/home/sh4i_yurei/.openrig/workspace",
        "/var/home/sh4i_yurei/.npm-global",
    ]
    bound = rest[: 3 * len(allowed)]
    assert bound[0::3] == ["--ro-bind"] * len(allowed)
    assert bound[1::3] == bound[2::3]
    assert sorted(bound[1::3]) == sorted(allowed)
    assert rest[3 * len(allowed) :] == [
        "--bind",
        str(sandbox.state),
        str(sandbox.state),
        "--chdir",
        DOCUMENTS,
        "--unshare-pid",
        "--die-with-parent",
        "--new-session",
        "/path/pi",
        "--mode",
        "rpc",
    ]


def test_p13_session_dir_is_passed_only_when_set(sandbox, monkeypatch):
    monkeypatch.delenv("PI_CODING_AGENT_SESSION_DIR")
    repo = committed_helper(sandbox.tmp)
    assert launch_in(sandbox, monkeypatch, repo, args=("/path/pi",)) == 0
    [(_, argv)] = sandbox.execs
    assert "PI_CODING_AGENT_SESSION_DIR" not in argv
    assert argv[-1] == "/path/pi"
    assert argv[-2] == "--new-session"


def test_p13_launch_creates_a_missing_agent_folder(sandbox, monkeypatch):
    # On a fresh machine the agent folder and its parents do not exist yet.
    agent = sandbox.tmp / "fresh/pi/s/agent"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    repo = committed_helper(sandbox.tmp)
    assert launch_in(sandbox, monkeypatch, repo) == 0
    for name in PI_FILES:
        committed = (repo / "agents/gatherer/pi" / name).read_bytes()
        assert (agent / name).read_bytes() == committed
    [(_, argv)] = sandbox.execs
    assert argv[argv.index("--bind") + 1] == str(agent.parent)


def test_p14_no_secret_or_parent_binds(sandbox, monkeypatch):
    repo = committed_helper(sandbox.tmp)
    assert launch_in(sandbox, monkeypatch, repo, acceptance=True) == 0
    [(_, argv)] = sandbox.execs
    mounted = binds(argv) + binds(argv, "--bind")
    assert mounted
    forbidden = [
        "",
        "/Documents",
        "/Documents/lockbox",
        "/Documents/school_stuff",
        "/Documents/transcripts",
        "/Documents/Second_Brain",
        "/Documents/Second_Brain/00_Inbox",
        "/Documents/Second_Brain/50_Personal",
        "/Documents/Second_Brain/80_School",
        "/Documents/worktrees",
        "/.ssh",
        "/.config",
        "/.claude",
        "/.codex",
        "/.openrig/openrig.sqlite",
    ]
    for home in ("/var/home/sh4i_yurei", "/home/sh4i_yurei"):
        for suffix in forbidden:
            secret = home + suffix
            for path in mounted:
                assert path != secret
                assert not secret.startswith(path.rstrip("/") + "/"), (path, secret)


@pytest.mark.parametrize(
    "missing,expected",
    [
        ("unset", "PI_CODING_AGENT_DIR is missing"),
        ("nobwrap", "bwrap is missing from PATH"),
        (
            "lockbox",
            f"working folder {DOCUMENTS}/lockbox is outside the sandbox allowlist",
        ),
    ],
)
def test_p15_launch_fails_closed(sandbox, monkeypatch, missing, expected):
    cwd = DOCUMENTS
    if missing == "unset":
        monkeypatch.delenv("PI_CODING_AGENT_DIR")
    elif missing == "nobwrap":
        sandbox_path = sandbox.tmp / "empty-bin"
        sandbox_path.mkdir()
        monkeypatch.setenv("PATH", str(sandbox_path))
    else:
        cwd = f"{DOCUMENTS}/lockbox"
    result = run_cli(["launch", "--", "/path/pi", "--mode", "rpc"], getcwd=cwd)
    assert result.returncode == 1
    assert result.stderr == expected + "\n"
    assert sandbox.execs == []
    assert list(sandbox.agent.iterdir()) == []


@pytest.mark.parametrize(
    "cwd",
    [
        DOCUMENTS,
        f"{DOCUMENTS}/workflow-engine",
        f"{DOCUMENTS}/Second_Brain/10_Projects/x",
    ],
)
def test_p15_working_folders_inside_the_binds_launch(sandbox, monkeypatch, cwd):
    repo = committed_helper(sandbox.tmp)
    assert launch_in(sandbox, monkeypatch, repo, cwd=cwd) == 0
    [(_, argv)] = sandbox.execs
    assert argv[argv.index("--chdir") + 1] == cwd


@pytest.mark.parametrize(
    "cwd", [f"{DOCUMENTS}/Second_Brain", f"{DOCUMENTS}/workflow-engine-x", "/tmp"]
)
def test_p15_working_folders_outside_the_binds_refuse(sandbox, monkeypatch, cwd):
    from tools import gatherer

    repo = committed_helper(sandbox.tmp)
    with pytest.raises(gatherer.GathererError, match="outside the sandbox"):
        launch_in(sandbox, monkeypatch, repo, cwd=cwd)
    assert sandbox.execs == []


def test_p13b_missing_committed_pi_file_fails_closed(sandbox, monkeypatch):
    from tools import gatherer

    repo = committed_helper(sandbox.tmp, omit="settings.json")
    (repo / "agents/gatherer/pi/settings.json").write_text("{}\n")  # on disk only
    with pytest.raises(
        gatherer.GathererError, match="agents/gatherer/pi/settings.json"
    ):
        launch_in(sandbox, monkeypatch, repo)
    assert sandbox.execs == []


def test_p13b_launch_outside_a_repository_fails_closed(sandbox, monkeypatch):
    from tools import gatherer

    loose = sandbox.tmp / "loose"
    (loose / "tools").mkdir(parents=True)
    with pytest.raises(gatherer.GathererError, match="cannot identify repository"):
        launch_in(sandbox, monkeypatch, loose)
    assert sandbox.execs == []


def test_p13b_git_errors_that_are_not_utf8_still_fail_closed(sandbox, monkeypatch):
    from tools import gatherer

    repo = committed_helper(sandbox.tmp)
    real_git = shutil.which("git")
    fake = sandbox.bin / "git"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os,sys\n"
        "if 'show' in sys.argv:\n"
        "    sys.stderr.buffer.write(b'fatal: bad path \\xff\\n')\n"
        "    sys.exit(128)\n"
        f"os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n"
    )
    fake.chmod(0o755)
    with pytest.raises(gatherer.GathererError) as raised:
        launch_in(sandbox, monkeypatch, repo)
    assert str(raised.value) == (
        "HEAD lacks agents/gatherer/pi/settings.json: fatal: bad path \ufffd"
    )
    assert sandbox.execs == []


def test_script_entry_point_runs_the_command_line():
    result = run_cli(["x"], as_script=True)
    assert result.returncode == 1
    assert result.stderr == "unknown command x\n"
    assert result.stdout == ""


@pytest.mark.parametrize(
    "args,message",
    [([], "expected take, cap, answer, fail or launch"), (["x"], "unknown command x")],
)
def test_unknown_command_exits_nonzero(args, message):
    result = run_cli(args)
    assert result.returncode == 1
    assert result.stderr == message + "\n"
    assert result.stdout == ""


# Slice 02: reads carry line numbers, searches carry citable paths, and
# answer_row takes structured citations that the code quotes from the file.
FIVE = "l1\nl2\nl3\nl4\nl5\n"
ANSWER_EXAMPLE = (
    '{"citations":[{"path":"workflow-engine/tools/gatherer.py",'
    '"line":16,"last_line":17,"contains":"WINDOW = 16384"}],'
    '"answer":"The window is 16,384 tokens and 2,048 are kept for the reply."}'
)
CLOSE = [
    "queue",
    "update",
    "row-a",
    "--state",
    "done",
    "--closure-reason",
    "no-follow-on",
    "--expect-state",
    "in-progress",
]


@contextlib.contextmanager
def hang_guard(seconds=5):
    """Fail a test that blocks, such as one opening a FIFO nobody writes to."""

    def stop(signum, frame):
        raise RuntimeError("blocked")

    previous = signal.signal(signal.SIGALRM, stop)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def cap_out(rig, stdin, *args, cwd, extra_env=None):
    result, calls = rig(
        ["cap", "--used-tokens", "0", *args], stdin=stdin, cwd=cwd, extra_env=extra_env
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert calls == []
    return result.stdout


def read_out(rig, text, *, cwd, path="f.txt", start=0, extra=(), extra_env=None):
    return cap_out(
        rig,
        text,
        "--start",
        str(start),
        "--tool",
        "read",
        "--path",
        path,
        *extra,
        cwd=cwd,
        extra_env=extra_env,
    )


def search_out(rig, text, *, cwd, tool="grep", path="sub", extra_env=None):
    return cap_out(
        rig, text, "--tool", tool, "--path", path, cwd=cwd, extra_env=extra_env
    )


def answer_call(rig, value, *, cwd, responses=((0, "{}", ""),)):
    stdin = value if isinstance(value, str) else json.dumps(value)
    return rig(["answer", "row-a"], [list(r) for r in responses], stdin=stdin, cwd=cwd)


def refused(rig, value, cwd):
    result, calls = answer_call(rig, value, cwd=cwd)
    assert result.returncode == 1
    assert result.stdout == ""
    assert calls == []
    assert len(result.stderr.encode()) <= 2000
    return result.stderr


def accepted(rig, value, cwd):
    result, calls = answer_call(rig, value, cwd=cwd)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "" and result.stderr == ""
    assert len(calls) == 1 and calls[0][:-1] == CLOSE
    assert calls[0][-1].startswith("--resolution=")
    return calls[0][-1].removeprefix("--resolution=")


def test_tuning_p1_whole_file_reads_are_numbered_without_the_empty_piece(rig, tmp_path):
    (tmp_path / "f.txt").write_text(FIVE)
    (tmp_path / "g.txt").write_text(FIVE.removesuffix("\n"))
    numbered = "1: l1\n2: l2\n3: l3\n4: l4\n5: l5"
    assert read_out(rig, FIVE, cwd=tmp_path) == numbered + "\n"
    assert (
        read_out(rig, FIVE.removesuffix("\n"), cwd=tmp_path, path="g.txt") == numbered
    )


def test_tuning_p1_offset_and_limit_keep_pis_notice(rig, tmp_path):
    (tmp_path / "f.txt").write_text(FIVE)
    (tmp_path / "g.txt").write_text(FIVE + "l6\n")
    notice = "\n\n[1 more lines in file. Use offset=6 to continue.]"
    out = read_out(
        rig,
        "l4\nl5" + notice,
        cwd=tmp_path,
        path="g.txt",
        start=3,
        extra=("--limit", "2"),
    )
    assert out == "4: l4\n5: l5" + notice
    assert read_out(rig, "l4\nl5\n", cwd=tmp_path, start=3) == "4: l4\n5: l5\n"
    out = read_out(rig, "l2\nl3", cwd=tmp_path, start=1, extra=("--limit", "2"))
    assert out == "2: l2\n3: l3"


def big_file(path):
    """100,000 lines: l1 to l6, then a line that is not UTF-8, then x lines."""
    path.write_bytes(
        b"".join(b"l%d\n" % n for n in range(1, 7))
        + b"\xff\xfe\n"
        + b"x\n" * (100_000 - 7)
    )


def test_tuning_p1_an_unlimited_read_that_is_not_the_rest_passes_unchanged(
    rig, tmp_path
):
    # Three lines at offset 3 with no limit cannot be the rest of a 100,000-line
    # file. Reading only start + 3 lines would wrongly number them.
    big_file(tmp_path / "f.txt")
    assert read_out(rig, "l3\nl4\nl5", cwd=tmp_path, start=2) == "l3\nl4\nl5"


def test_tuning_p1_cap_reads_only_the_lines_the_result_can_show(rig, tmp_path):
    # The result has five pieces, so cap reads six lines and never reaches the
    # bytes on line 7 that are not UTF-8; reading one more would fail.
    big_file(tmp_path / "f.txt")
    notice = "\n\n[99997 more lines in file. Use offset=4 to continue.]"
    out = read_out(rig, "l1\nl2\nl3" + notice, cwd=tmp_path, extra=("--limit", "3"))
    assert out == "1: l1\n2: l2\n3: l3" + notice


def test_tuning_p2_shown_counts_the_lines_pi_showed(rig, tmp_path):
    (tmp_path / "f.txt").write_text(FIVE)
    notice = "\n\n[Showing lines 1-3 of 5. Use offset=4 to continue.]"
    text = "l1\nl2\nl3" + notice
    assert (
        read_out(rig, text, cwd=tmp_path, extra=("--shown", "3"))
        == "1: l1\n2: l2\n3: l3" + notice
    )
    assert read_out(rig, text, cwd=tmp_path, extra=("--shown", "2")) == text
    long_line = (
        "[Line 1 is 60000 bytes, exceeds 50KB limit. Use bash: sed -n '1p' f.txt]"
    )
    assert read_out(rig, long_line, cwd=tmp_path, extra=("--shown", "0")) == long_line


@pytest.mark.parametrize(
    "path,content,text,start,extra",
    [
        ("f.txt", "l1\nchanged\nl3\nl4\nl5\n", FIVE, 0, ()),
        ("f.txt", FIVE, "\n", 0, ()),
        ("f.txt", FIVE, FIVE + "extra", 0, ()),
        ("f.txt", FIVE, FIVE + "\nx", 0, ()),
        ("f.txt", "l1\nl2\nl3\n", "l1\nl2\nl3\n", 0, ("--shown", "5")),
        ("gone.txt", None, FIVE, 0, ()),
        (".", None, FIVE, 0, ()),
        ("f.txt", FIVE, "l1\nl2", -5, ()),
        ("f.txt", b"l1\n\xff\n", "l1\nx", 0, ()),
        ("f.txt", FIVE, "", 5, ()),
        ("f.txt", FIVE, "", 7, ()),
    ],
)
def test_tuning_p3_results_that_are_not_the_files_lines_pass_unchanged(
    rig, tmp_path, path, content, text, start, extra
):
    if isinstance(content, bytes):
        (tmp_path / path).write_bytes(content)
    elif content is not None:
        (tmp_path / path).write_text(content)
    assert (
        read_out(rig, text, cwd=tmp_path, path=path, start=start, extra=extra) == text
    )


def test_tuning_p3_reads_without_a_path_or_tool_are_not_numbered(rig, tmp_path):
    (tmp_path / "f.txt").write_text(FIVE)
    assert cap_out(rig, FIVE, "--tool", "read", cwd=tmp_path) == FIVE
    assert cap_out(rig, FIVE, "--path", "f.txt", cwd=tmp_path) == FIVE


def test_tuning_p3_unreadable_files_and_results_pass_unchanged(rig, tmp_path):
    os.mkfifo(tmp_path / "pipe")
    with hang_guard():
        assert read_out(rig, FIVE, cwd=tmp_path, path="pipe") == FIVE
    (tmp_path / "f.txt").write_text(FIVE)
    assert read_out(rig, b"l1\n\xff", cwd=tmp_path) == "l1\n\udcff"
    locked = tmp_path / "locked.txt"
    locked.write_text(FIVE)
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as a user that can read a mode 000 file")
        assert read_out(rig, FIVE, cwd=tmp_path, path="locked.txt") == FIVE
    finally:
        locked.chmod(0o644)


def test_tuning_p3_carriage_returns_and_paths_resolve_as_pi_does(rig, tmp_path):
    (tmp_path / "f.txt").write_bytes(b"first\r\nsecond\n")
    assert read_out(rig, "first\r\nsecond\n", cwd=tmp_path) == "1: first\r\n2: second\n"
    (tmp_path / "f.txt").write_text(FIVE)
    numbered = "1: l1\n2: l2\n3: l3\n4: l4\n5: l5\n"
    assert read_out(rig, FIVE, cwd=tmp_path, path="@f.txt") == numbered
    work = tmp_path / "work"
    work.mkdir()
    assert (
        read_out(rig, FIVE, cwd=work, path="~/f.txt", extra_env={"HOME": str(tmp_path)})
        == numbered
    )
    assert read_out(rig, FIVE, cwd=work, path="../f.txt") == numbered


def test_tuning_p4_numbering_comes_before_the_cut(rig, tmp_path):
    row = "x" * 96
    (tmp_path / "f.txt").write_text(f"{row}\n" * 200)
    out = read_out(rig, f"{row}\n" * 190, cwd=tmp_path, start=10)
    # Numbered lines are 101 bytes up to line 99 and 102 after, so 118 fit in
    # 12,000 bytes; unnumbered they would be 97 bytes and 123 would fit.
    kept = "".join(f"{n}: {row}\n" for n in range(11, 129))
    assert out == kept + (
        "[cut at line 119 of this result; read again with offset 129 to continue]\n"
    )


@pytest.fixture
def tree(tmp_path):
    """sub/a/b.py with four lines, and an empty working folder beside it."""
    (tmp_path / "sub/a").mkdir(parents=True)
    (tmp_path / "sub/a/b.py").write_text("one\ntwo\nx\ny\n")
    (tmp_path / "work").mkdir()
    return tmp_path


def test_tuning_p5_grep_paths_become_relative_to_the_working_folder(rig, tree):
    text = "a/b.py:3: x\na/b.py-4- y\na/b.py:1: one"
    expected = "sub/a/b.py:3: x\nsub/a/b.py-4- y\nsub/a/b.py:1: one"
    assert search_out(rig, text, cwd=tree) == expected
    assert search_out(rig, text, cwd=tree, path="@sub") == expected
    home = {"HOME": str(tree)}
    assert search_out(rig, text, cwd=tree, path="~/sub", extra_env=home) == expected
    assert (
        search_out(rig, "b.py:3: x", cwd=tree, path="sub/a/b.py") == "sub/a/b.py:3: x"
    )


def test_tuning_p5_grep_paths_outside_the_working_folder_are_absolute(rig, tree):
    expected = f"{tree}/sub/a/b.py:3: x"
    assert search_out(rig, "a/b.py:3: x", cwd=tree / "work", path="../sub") == expected
    assert (
        search_out(rig, "a/b.py:3: x", cwd=tree / "work", path=str(tree / "sub"))
        == expected
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "a/b.py:3: x\n\n[100 matches limit reached. Use limit=200 for more, "
            "or refine pattern. 50KB limit reached]",
            "sub/a/b.py:3: x\n\n[100 matches limit reached. Use limit=200 for more, "
            "or refine pattern. 50KB limit reached]",
        ),
        ("No matches found", "No matches found"),
        ("", ""),
    ],
)
def test_tuning_p5_grep_notices_pass_unchanged(rig, tree, text, expected):
    assert search_out(rig, text, cwd=tree) == expected


@pytest.fixture
def split_tree(tmp_path):
    """Files whose names or lines hold ":<n>: " or "-<n>- " inside sub/."""
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "a").write_text("wrong\n")
    (sub / "a:1: b.md").write_text("first\ntext\n")
    (sub / "x-3- y.md").write_text("1\n2\n3\nz\n")
    (sub / "c.py").write_text("other\nq:5: r\n")
    (sub / "dir:1: e").mkdir()
    (sub / "e").write_text("dir-line\n")
    (sub / "long.py").write_text("y" * 600 + "\n" + "w" * 500 + "\n" + "v" * 501 + "\n")
    (sub / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    (sub / "bad.txt").write_bytes(b"\xff\n")
    (sub / "big.txt").write_bytes(b"one\ntwo\n\xff\n")
    os.mkfifo(sub / "pipe")
    return tmp_path


@pytest.mark.parametrize(
    "line,expected",
    [
        ("a:1: b.md:2: text", "sub/a:1: b.md:2: text"),
        ("x-3- y.md-4- z", "sub/x-3- y.md-4- z"),
        ("c.py:2: q:5: r", "sub/c.py:2: q:5: r"),
        ("long.py:1: " + "y" * 500 + "... [truncated]", None),
        ("long.py:2: " + "w" * 500, None),
        ("long.py:3: " + "v" * 500 + "... [truncated]", None),
        ("crlf.txt:2: two", "sub/crlf.txt:2: two"),
        ("big.txt:2: two", "sub/big.txt:2: two"),
        ("big.txt:1: one\nbig.txt:2: two", "sub/big.txt:1: one\nsub/big.txt:2: two"),
        # Unchanged: no candidate holds the text, a line 0, a line past the end,
        # a file that is not UTF-8, a folder, a FIFO, a truncation that differs.
        ("c.py:2: wrong", "c.py:2: wrong"),
        ("c.py:0: q:5: r", "c.py:0: q:5: r"),
        ("c.py:3: q", "c.py:3: q"),
        ("bad.txt:1: x", "bad.txt:1: x"),
        ("dir:1: e:1: dir-line", "dir:1: e:1: dir-line"),
        ("pipe:1: x", "pipe:1: x"),
        ("long.py:1: " + "y" * 600, "long.py:1: " + "y" * 600),
    ],
)
def test_tuning_p5b_a_grep_line_is_rewritten_only_for_one_checked_split(
    rig, split_tree, line, expected
):
    if expected is None:
        expected = "sub/" + line
    with hang_guard():
        assert search_out(rig, line, cwd=split_tree) == expected


def test_tuning_p5b_two_matching_candidates_leave_the_line_unchanged(rig, split_tree):
    (split_tree / "sub/a").write_text("b.md:2: text\n")
    line = "a:1: b.md:2: text"
    assert search_out(rig, line, cwd=split_tree) == line


def test_tuning_p5b_a_file_root_uses_only_its_own_name(rig, split_tree):
    assert (
        search_out(rig, "c.py:2: q:5: r", cwd=split_tree, path="sub/c.py")
        == "sub/c.py:2: q:5: r"
    )
    assert (
        search_out(rig, "d.py:2: q:5: r", cwd=split_tree, path="sub/c.py")
        == "d.py:2: q:5: r"
    )


def test_tuning_p5b_a_result_that_is_not_utf8_passes_unchanged(rig, split_tree):
    assert search_out(rig, b"c.py:2: \xff", cwd=split_tree) == "c.py:2: \udcff"


def test_tuning_p6_find_paths_are_joined_and_kept_when_they_exist(rig, tree):
    notice = (
        "\n\n[100 results limit reached. Use limit=200 for more, or refine pattern]"
    )
    text = "a/b.py\na/\nmissing.py" + notice
    assert (
        search_out(rig, text, cwd=tree, tool="find")
        == "sub/a/b.py\nsub/a/\nmissing.py" + notice
    )
    none = "No files found matching pattern"
    assert search_out(rig, none, cwd=tree, tool="find") == none
    assert (
        search_out(rig, "a/b.py\na/", cwd=tree / "work", tool="find", path="../sub")
        == f"{tree}/sub/a/b.py\n{tree}/sub/a/"
    )


@pytest.fixture
def source(tmp_path):
    """src/a.py: lines 3 and 4 are the cited function; line 2 is 200 bytes."""
    path = tmp_path / "src/a.py"
    path.parent.mkdir()
    path.write_text(
        "first\n"
        + "s" * 200
        + "\ndef run(x):\n    return x\nfifth\nsixth\nseventh\neighth\nninth\n"
    )
    (tmp_path / "src/b.py").write_text("def run(x):\n")
    return path


def cite(contains, path="src/a.py", line=3, last_line=4, answer="It runs."):
    citation = {"path": path, "line": line, "contains": contains}
    if last_line is not None:
        citation["last_line"] = last_line
    return {"citations": [citation], "answer": answer}


def test_tuning_p7_the_resolution_is_quoted_from_the_file(rig, tmp_path, source):
    result, calls = answer_call(rig, cite("def  run("), cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls == [
        [*CLOSE, f"--resolution={source}:3-4\ndef run(x):\n    return x\n\nIt runs."]
    ]


def test_tuning_p7_citations_keep_their_order(rig, tmp_path, source):
    value = {
        "citations": [
            {"path": "src/a.py", "line": 8, "contains": "eighth"},
            {"path": "src/a.py", "line": 7, "contains": "seventh"},
        ],
        "answer": " Two places. ",
    }
    assert accepted(rig, value, tmp_path) == (
        f"{source}:8\neighth\n\n{source}:7\nseventh\n\nTwo places."
    )


@pytest.mark.parametrize(
    "contains",
    [
        "3: def run(x)",
        "src/a.py:3: def run(x)",
        "{abs}:3: def run(x)",
        "./src/a.py:3: def run(x)",
        "src/a.py-4-     return x",
        "def run(x... [truncated]",
        "def run",
    ],
)
def test_tuning_p8_contains_is_accepted_as_results_show_it(
    rig, tmp_path, source, contains
):
    contains = contains.replace("{abs}", str(source))
    assert accepted(rig, cite(contains), tmp_path) == (
        f"{source}:3-4\ndef run(x):\n    return x\n\nIt runs."
    )


def test_tuning_p8_a_line_that_really_starts_with_a_number(rig, tmp_path):
    (tmp_path / "t.py").write_text("a\nb\n3: total = 0\n")
    value = cite("3: total = 0", path="t.py", last_line=None, answer="Zero.")
    assert accepted(rig, value, tmp_path) == f"{tmp_path}/t.py:3\n3: total = 0\n\nZero."


WINDOW_LINES = (
    "\n1: first\n2: "
    + "s" * 160
    + "\n3: def run(x):\n4:     return x\n5: fifth\n6: sixth\n7: seventh\n"
)


@pytest.mark.parametrize(
    "contains,rule",
    [
        ("src/b.py:3: def run(x)", "contains is not in these lines"),
        ("src/a.py:3: ", "contains is not in these lines"),
        ("... [truncated]", "contains is not in these lines"),
        ("nowhere text", "contains is not in these lines"),
        ("def", "contains needs at least 6 characters that are not spaces"),
        ("def ru", "contains needs at least 6 characters that are not spaces"),
        (
            "          ",
            "contains needs at least 6 characters that are not spaces",
        ),
    ],
)
def test_tuning_p8_contains_that_is_not_in_the_lines_is_refused(
    rig, tmp_path, source, contains, rule
):
    assert refused(rig, cite(contains), tmp_path) == (
        f"answer refused: citation 1 src/a.py:3-4: {rule}" + WINDOW_LINES
    )


@pytest.fixture
def twenty(tmp_path):
    (tmp_path / "f.txt").write_text("".join(f"row number {n}\n" for n in range(1, 21)))
    return tmp_path


def window(first, last):
    return "".join(f"\n{n}: row number {n}" for n in range(first, last + 1))


@pytest.mark.parametrize(
    "line,last_line,message",
    [
        (0, None, "f.txt:0: line must be at least 1"),
        (-2, 3, "f.txt:-2-3: line must be at least 1"),
        (5, 3, "f.txt:5-3: last_line is below line"),
        (1, 13, "f.txt:1-13: a range is at most 12 lines"),
        (
            21,
            None,
            "f.txt:21: past the end of the file, which has 20 lines" + window(18, 20),
        ),
        (
            15,
            21,
            "f.txt:15-21: past the end of the file, which has 20 lines"
            + window(12, 20),
        ),
    ],
)
def test_tuning_p9_ranges_outside_the_file_are_refused(
    rig, twenty, line, last_line, message
):
    value = cite("row number", path="f.txt", line=line, last_line=last_line)
    assert refused(rig, value, twenty) == f"answer refused: citation 1 {message}\n"


@pytest.mark.parametrize(
    "line,last_line,span,lines",
    [
        (1, 12, "1-12", range(1, 13)),
        (20, None, "20", [20]),
        (16.0, None, "16", [16]),
        (16, 16.0, "16", [16]),
    ],
)
def test_tuning_p9_ranges_at_the_boundaries_are_accepted(
    rig, twenty, line, last_line, span, lines
):
    value = cite("row number", path="f.txt", line=line, last_line=last_line)
    quoted = "\n".join(f"row number {n}" for n in lines)
    assert (
        accepted(rig, value, twenty) == f"{twenty}/f.txt:{span}\n{quoted}\n\nIt runs."
    )


def test_tuning_p9_files_that_cannot_be_cited_are_refused(rig, twenty):
    (twenty / "folder").mkdir()
    (twenty / "bad.txt").write_bytes(b"row number \xff\n")
    for path, rule in (
        ("folder", "not a regular file"),
        ("gone.txt", "file does not exist"),
        ("bad.txt", "file is not UTF-8 text"),
    ):
        value = cite("row number", path=path, line=1, last_line=None)
        assert refused(rig, value, twenty) == (
            f"answer refused: citation 1 {path}:1: {rule}\n"
        )
    (twenty / "empty.txt").write_text("")
    value = cite("row number", path="empty.txt", line=1, last_line=None)
    assert refused(rig, value, twenty) == (
        "answer refused: citation 1 empty.txt:1: "
        "past the end of the file, which has 0 lines\n"
    )


def test_tuning_p9_an_unreadable_file_is_refused(rig, twenty):
    locked = twenty / "f.txt"
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as a user that can read a mode 000 file")
        value = cite("row number", path="f.txt", line=1, last_line=None)
        assert refused(rig, value, twenty) == (
            "answer refused: citation 1 f.txt:1: "
            "not a readable file (Permission denied)\n"
        )
    finally:
        locked.chmod(0o644)


@pytest.mark.parametrize(
    "value,rule",
    [
        ("not json", "input is not JSON"),
        ("[1]", "input is not a JSON object"),
        ({"citations": []}, "answer must be a non-empty string"),
        ({"answer": "   "}, "answer must be a non-empty string"),
        ({"answer": 5}, "answer must be a non-empty string"),
        ({"citations": "f.txt:1", "answer": "ok"}, "citations must be a list"),
        ({"citations": None, "answer": "NOT FOUND: x"}, "citations must be a list"),
        (
            {"citations": [5], "answer": "ok"},
            "citation 1 must be an object with path, line and contains",
        ),
        (
            {
                "citations": [{"path": 5, "line": 1, "contains": "row number"}],
                "answer": "ok",
            },
            "citation 1 path must be a string",
        ),
        (
            {"citations": [{"path": "f.txt", "line": 1}], "answer": "ok"},
            "citation 1 contains must be a string",
        ),
        (
            cite("row number", path="f.txt", line="16"),
            "citation 1 line must be an integer",
        ),
        (
            cite("row number", path="f.txt", line=16.5),
            "citation 1 line must be an integer",
        ),
        (
            cite("row number", path="f.txt", line=True),
            "citation 1 line must be an integer",
        ),
        (
            cite("row number", path="f.txt", line=1, last_line=1.5),
            "citation 1 last_line must be an integer",
        ),
        (
            {"citations": [], "answer": "NOT FOUND searched tools/"},
            "with no citations, the answer must start NOT FOUND:",
        ),
        (
            {"answer": "The window is large."},
            "with no citations, the answer must start NOT FOUND:",
        ),
    ],
)
def test_tuning_p9_the_wrong_shape_is_refused_with_the_example(
    rig, twenty, value, rule
):
    assert refused(rig, value, twenty) == (
        f"answer refused: {rule}. Call answer_row like this: {ANSWER_EXAMPLE}\n"
    )


def test_tuning_p9_the_shown_lines_stop_before_2000_bytes(rig, tmp_path):
    # Fifteen lines shown 160 bytes each: lines 1 to 9 add 164 bytes and later
    # ones 165. With a 130-byte name, line 11 would make the message exactly
    # 2,000 bytes, which leaves no room for the newline, so it stops at line 10.
    name = "n" * 126 + ".txt"
    (tmp_path / name).write_text(("z" * 200 + "\n") * 20)
    value = cite("absent text", path=name, line=1, last_line=12)
    expected = f"answer refused: citation 1 {name}:1-12: contains is not in these lines"
    expected += "".join(f"\n{n}: " + "z" * 160 for n in range(1, 11))
    assert len(expected.encode()) == 2000 - 165
    assert refused(rig, value, tmp_path) == expected + "\n"


def test_tuning_p9_a_long_refusal_is_cut_on_a_character_boundary(rig, tmp_path):
    # The path is echoed in the refusal; 28 ASCII bytes and 985 two-byte
    # characters fill 1,998 bytes, and the half character that follows is dropped.
    value = cite("row number", path="x" + "é" * 1500, line=0, last_line=None)
    assert refused(rig, value, tmp_path) == (
        "answer refused: citation 1 x" + "é" * 985 + "\n"
    )


def test_tuning_p10_not_found_answers(rig, twenty):
    text = "NOT FOUND: searched tools/"
    assert accepted(rig, {"citations": [], "answer": text}, twenty) == text
    assert accepted(rig, {"answer": f"  {text}  "}, twenty) == text
    value = cite("row number 3", path="f.txt", line=3, last_line=None, answer=text)
    assert accepted(rig, value, twenty) == f"{text}\n\n{twenty}/f.txt:3\nrow number 3"


def test_tuning_p10_the_resolution_is_at_most_6000_bytes(rig, twenty):
    text = "NOT FOUND: " + "z" * (6000 - 11)
    assert accepted(rig, {"answer": text}, twenty) == text
    assert refused(rig, {"answer": text + "z"}, twenty) == (
        "answer refused: the resolution is 6001 bytes, over the 6000-byte limit; "
        "cite fewer lines\n"
    )
    block = f"{twenty}/f.txt:1\nrow number 1\n\n"
    answer = "a" * (6000 - len(block.encode()))
    value = cite("row number 1", path="f.txt", line=1, last_line=None, answer=answer)
    assert accepted(rig, value, twenty) == block + answer
    value["answer"] += "a"
    assert "6001 bytes" in refused(rig, value, twenty)


def test_tuning_p5b_a_grep_match_keeps_the_spaces_around_its_text(rig, tmp_path):
    # Pi strips only the line terminator, so indentation and trailing spaces are
    # part of the shown text and must match the file's line as they are.
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/c.py").write_text("def f():\n    return 1\nx = 2  \n")
    text = "c.py:2:     return 1\nc.py-3- x = 2  "
    assert search_out(rig, text, cwd=tmp_path) == (
        "sub/c.py:2:     return 1\nsub/c.py-3- x = 2  "
    )


def test_tuning_p8_whitespace_runs_in_the_cited_lines_collapse(rig, tmp_path):
    (tmp_path / "w.py").write_text("xx =    111\n")
    value = cite("xx = 111", path="w.py", line=1, last_line=None)
    assert (
        accepted(rig, value, tmp_path) == f"{tmp_path}/w.py:1\nxx =    111\n\nIt runs."
    )


def test_tuning_p8_contains_needs_six_characters_that_are_not_spaces(rig, tmp_path):
    (tmp_path / "g.txt").write_text("abcdefg\n")
    value = cite("abcde", path="g.txt", line=1, last_line=None)
    assert refused(rig, value, tmp_path) == (
        "answer refused: citation 1 g.txt:1: "
        "contains needs at least 6 characters that are not spaces\n1: abcdefg\n"
    )
    value = cite("abcdef", path="g.txt", line=1, last_line=None)
    assert accepted(rig, value, tmp_path) == f"{tmp_path}/g.txt:1\nabcdefg\n\nIt runs."


def test_tuning_p8_a_number_prefix_without_its_space_is_not_stripped(
    rig, tmp_path, source
):
    assert refused(rig, cite("3:def run(x)"), tmp_path) == (
        "answer refused: citation 1 src/a.py:3-4: contains is not in these lines"
        + WINDOW_LINES
    )


def test_tuning_p10_the_answer_is_stripped_before_the_not_found_test(rig, twenty):
    assert accepted(rig, {"answer": "  NOT FOUND: x"}, twenty) == "NOT FOUND: x"


def test_tuning_p10_only_not_found_with_its_colon_goes_first(rig, twenty):
    value = cite("row number 3", path="f.txt", line=3, last_line=None)
    value["answer"] = "NOT FOUND x"
    assert (
        accepted(rig, value, twenty) == f"{twenty}/f.txt:3\nrow number 3\n\nNOT FOUND x"
    )


def test_tuning_p11_a_path_like_an_option_stays_inside_one_token(rig, tmp_path):
    source = tmp_path / "--state.md"
    source.write_text("meaningful line\n")
    value = cite("meaningful", path=str(source), line=1, last_line=None)
    result, calls = answer_call(rig, value, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls == [[*CLOSE, f"--resolution={source}:1\nmeaningful line\n\nIt runs."]]


def test_tuning_p11_rig_failures_reach_the_caller(rig, tmp_path, source):
    changed = (SOURCE_FIXTURES / "update-expect-state-refused.json").read_text()
    result, calls = answer_call(
        rig, cite("def run"), cwd=tmp_path, responses=[(1, changed, "")]
    )
    assert result.returncode == 3
    assert result.stderr == changed.strip() + "\n"
    assert len(calls) == 1
    result, calls = answer_call(
        rig, cite("def run"), cwd=tmp_path, responses=[(1, "", "queue is down")]
    )
    assert result.returncode == 1
    assert result.stderr == "queue is down\n"


def test_tuning_p12_instructions_and_example_are_current():
    text = (ROOT / "agents/gatherer/pi/APPEND_SYSTEM.md").read_text()
    assert len(text.encode()) < 1200
    assert "never from Documents itself, because the worktrees and the vault" in text
    assert "If the question names a file, read it first" in text
    assert "answer_row" in text and ANSWER_EXAMPLE in text
    assert "start with NOT FOUND:" not in text
    assert "start with NOT FOUND:" not in NO_ROOM
    # The worked call must be true of this repository's own file.
    lines = SCRIPT.read_text().split("\n")
    assert lines[15:17] == ["WINDOW = 16384", "REPLY = 2048"]


# Behaviour that CI's mutation run showed no test held (run 50006998584).
def test_tuning_p8_contains_may_run_across_the_cited_line_break(rig, tmp_path, source):
    # Two cited lines are quoted as one text, joined by a single space.
    assert accepted(rig, cite("run(x): return x"), tmp_path) == (
        f"{source}:3-4\ndef run(x):\n    return x\n\nIt runs."
    )


def test_tuning_p8_contains_must_end_where_the_file_text_ends(rig, tmp_path):
    # "def runXX" is not in "def run x": only spaces join the words, so nothing
    # may be matched across the gap between "run" and "x".
    (tmp_path / "w.py").write_text("def run x\n")
    value = cite("def runXX", path="w.py", line=1, last_line=None)
    assert refused(rig, value, tmp_path) == (
        "answer refused: citation 1 w.py:1: contains is not in these lines"
        "\n1: def run x\n"
    )


def test_tuning_p9_a_cite_far_past_the_end_shows_the_last_three_lines(rig, twenty):
    value = cite("row number", path="f.txt", line=23, last_line=None)
    assert refused(rig, value, twenty) == (
        "answer refused: citation 1 f.txt:23: "
        "past the end of the file, which has 20 lines" + window(18, 20) + "\n"
    )


def test_tuning_p9_a_long_ascii_refusal_is_cut_to_1999_bytes(rig, tmp_path):
    # With the newline it is printed with, the refusal is exactly 2,000 bytes.
    value = cite("row number", path="x" * 3000, line=0, last_line=None)
    expected = ("answer refused: citation 1 " + "x" * 3000)[:1999]
    assert refused(rig, value, tmp_path) == expected + "\n"


def test_tuning_p3_cap_refuses_a_tool_it_does_not_know(rig, tmp_path):
    (tmp_path / "f.txt").write_text(FIVE)
    result, calls = rig(
        ["cap", "--used-tokens", "0", "--tool", "edit", "--path", "f.txt"],
        stdin=FIVE,
        cwd=tmp_path,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "argument --tool: invalid choice: 'edit'" in result.stderr
    assert calls == []


def test_tuning_p5b_a_file_root_skips_an_earlier_split_inside_its_name(rig, split_tree):
    # The file's own name holds ":1: ", so the first split is not the file's
    # and the one after its whole name is.
    assert (
        search_out(rig, "a:1: b.md:2: text", cwd=split_tree, path="sub/a:1: b.md")
        == "sub/a:1: b.md:2: text"
    )
