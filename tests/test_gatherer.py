"""Contract tests for the queue gatherer helper.

The command line runs in-process, so coverage and mutation see it. Only the fake
``rig`` on ``PATH`` runs as a separate process, as the real one does.
"""

import importlib
import io
import json
import os
import runpy
import shutil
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
    sys.stdin = io.TextIOWrapper(io.BytesIO(stdin.encode()), encoding="utf-8")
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
        returncode=code, stdout=out.getvalue().decode(), stderr=err.getvalue()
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
    result, calls = rig(
        ["take"], [reply([untagged]), reply(untagged), reply(untagged)]
    )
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
    "[no room left for more reading: call answer_row now with what you have, "
    "or start with NOT FOUND:]\n"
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


def answer_text(tmp_path, name="src/a.py"):
    source = tmp_path / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("first\nsecond\n    third\n  fourth\nfifth\n")
    return f"{name}:3-4\nthird\nfourth\n\nThe requested lines."


def test_p8_checked_citation_closes_with_exact_resolution(rig, tmp_path):
    answer = answer_text(tmp_path)
    result, calls = rig(["answer", "row-a"], [reply({})], stdin=answer, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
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
            f"--resolution={answer}",
        ]
    ]


def test_p8_absolute_path_and_block_only_answer(rig, tmp_path):
    answer_text(tmp_path)
    answer = f"{tmp_path}/src/a.py:5\nfifth"
    result, calls = rig(["answer", "row-a"], [reply({})], stdin=answer)
    assert result.returncode == 0, result.stderr
    assert calls[0][-1] == f"--resolution={answer}"


def test_p8_relative_path_resolves_against_working_folder(rig, tmp_path):
    answer = answer_text(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result, calls = rig(["answer", "row-a"], stdin=answer, cwd=elsewhere)
    assert result.returncode == 1
    assert "src/a.py:3-4: file does not exist" in result.stderr
    assert calls == []


def test_p9_leading_dash_path_is_one_resolution_token(rig, tmp_path):
    (tmp_path / "--state.md").write_text("line\n")
    answer = "--state.md:1\nline\n\nThe line."
    result, calls = rig(["answer", "row-a"], [reply({})], stdin=answer, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls[0][-1] == f"--resolution={answer}"
    assert "--state.md:1" not in calls[0]


@pytest.mark.parametrize(
    "invalid,rule",
    [
        ("src/a.py:99\nline\n\ntext", "src/a.py:99"),
        ("missing.py:1\nline\n\ntext", "missing.py:1"),
        ("src/a.py:3\nwrong\n\ntext", "src/a.py:3"),
        ("src/a.py:1-13\nline\n\ntext", "src/a.py:1-13"),
        ("src/a.py:3\nthird\nfourth\n\ntext", "src/a.py:3"),
        ("plain text", "block"),
        ("z" * 6001, "6000"),
    ],
)
def test_p10_bad_answers_never_close(rig, tmp_path, invalid, rule):
    answer_text(tmp_path)
    result, calls = rig(["answer", "row-a"], stdin=invalid, cwd=tmp_path)
    assert result.returncode != 0
    assert rule in result.stderr
    assert calls == []


def test_p10_not_found_is_valid(rig):
    text = "NOT FOUND: searched tools/ and rigs/"
    result, calls = rig(["answer", "row-a"], [reply({})], stdin=text)
    assert result.returncode == 0
    assert calls[0][-1] == f"--resolution={text}"


@pytest.mark.parametrize(
    "invalid,message",
    [
        ("z" * 6001, "answer exceeds 6000 bytes"),
        ("plain text", "answer needs a citation block or NOT FOUND:"),
        (
            "NOT FOUND searched tools/ and rigs/",
            "answer needs a citation block or NOT FOUND:",
        ),
    ],
)
def test_p10_whole_answer_refusals_say_what_to_fix(rig, invalid, message):
    result, calls = rig(["answer", "row-a"], stdin=invalid)
    assert result.returncode == 1
    assert result.stderr == message + "\n"
    assert calls == []


def test_p10_an_answer_of_exactly_6000_bytes_is_allowed(rig):
    text = "NOT FOUND: " + "z" * 5989
    assert len(text.encode()) == 6000
    result, calls = rig(["answer", "row-a"], [reply({})], stdin=text)
    assert result.returncode == 0, result.stderr
    assert calls[0][-1] == f"--resolution={text}"


LONG = [f"line {number}" for number in range(1, 21)]


def long_file(tmp_path):
    """A 20-line file, long enough that the 12-line limit is what refuses 13 lines."""
    source = tmp_path / "src/long.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("\n".join(LONG) + "\n")


def block(reference, lines):
    return f"{reference}\n" + "\n".join(lines) + "\n\nThe lines."


@pytest.mark.parametrize(
    "invalid,rule",
    [
        # Thirteen lines that all exist and match: only the limit refuses them.
        (
            block("src/long.py:1-13", LONG[:13]),
            "src/long.py:1-13: invalid range or more than 12",
        ),
        # One line past the end of a 20-line file.
        (
            block("src/long.py:20-21", [*LONG[19:], "extra"]),
            "src/long.py:20-21: line past end",
        ),
        (block("src/long.py:21", ["extra"]), "src/long.py:21: line past end"),
        # Line numbers start at 1, and a range runs forwards.
        (block("src/long.py:0", ["line 1"]), "src/long.py:0: invalid range"),
        (
            block("src/long.py:0-1", ["line 1", "line 1"]),
            "src/long.py:0-1: invalid range",
        ),
        (block("src/long.py:5-3", ["line 5"]), "src/long.py:5-3: invalid range"),
        # The marker needs its colon, or an unmarked prose answer could close a row.
        ("NOT FOUND searched tools/ and rigs/", "block or NOT FOUND:"),
        # A folder is not a file that can be quoted.
        (block("src:1", ["x"]), "src:1: not a readable file"),
        # The second block is checked too, not taken as prose.
        (
            "src/long.py:1\nline 1\n\nsrc/long.py:2\nwrong\n\nThe lines.",
            "src/long.py:2: quoted line differs",
        ),
    ],
)
def test_p10_each_rule_refuses_on_its_own(rig, tmp_path, invalid, rule):
    long_file(tmp_path)
    result, calls = rig(["answer", "row-a"], stdin=invalid, cwd=tmp_path)
    assert result.returncode == 1
    assert rule in result.stderr
    assert calls == []


@pytest.mark.parametrize(
    "content,answer",
    [
        # Twelve lines is the limit, and it is allowed.
        ("\n".join(LONG) + "\n", block("src/f.py:1-12", LONG[:12])),
        ("\n".join(LONG) + "\n", block("src/f.py:20", LONG[19:])),
        # A blank line inside the cited range is quoted as a blank line.
        ("alpha\n\nbeta\ngamma\n", block("src/f.py:1-3", ["alpha", "", "beta"])),
        # Lines are counted by newline, as Pi's read counts them, so a form feed
        # does not start a new line.
        ("one\x0ctwo\nthree\n", block("src/f.py:2", ["three"])),
        # The answer is split the same way, so a quoted line may hold them too.
        ("one\x0ctwo\nthree\n", block("src/f.py:1", ["one\x0ctwo"])),
        ("one\u2028two\nthree\n", block("src/f.py:1-2", ["one\u2028two", "three"])),
        # A file holding one newline has one blank line.
        ("\n", block("src/f.py:1", [""])),
        # A last line with no newline still counts.
        ("one\ntwo", block("src/f.py:2", ["two"])),
        # A block may end the answer with its newline and no prose after it.
        ("one\ntwo\n", "src/f.py:1-2\none\ntwo\n"),
        # A second block starts after the first block's blank line.
        ("A\nB\nC\nD\nE\n", "src/f.py:1-2\nA\nB\n\nsrc/f.py:5\nE\n\nThe lines."),
    ],
)
def test_p10_lines_are_counted_as_pi_counts_them(rig, tmp_path, content, answer):
    source = tmp_path / "src/f.py"
    source.parent.mkdir(parents=True)
    source.write_text(content, encoding="utf-8")
    result, calls = rig(["answer", "row-a"], [reply({})], stdin=answer, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls[0][-1] == f"--resolution={answer}"


@pytest.mark.parametrize(
    "content,answer,rule",
    [
        # With a trailing newline the file has two lines, not three.
        ("one\ntwo\n", block("src/f.py:3", [""]), "src/f.py:3: line past end"),
        # An empty file has no lines, so even line 1 is past its end.
        ("", block("src/f.py:1", [""]), "src/f.py:1: line past end"),
        # The block ends at its blank line: a short quote is caught, not padded
        # out with the prose after it.
        (
            "one\ntwo\nthree\n",
            "src/f.py:1-2\none\n\ntwo",
            "src/f.py:1-2: quoted line count differs",
        ),
        ("one\ntwo\n", "src/f.py:1-2\none", "src/f.py:1-2: quoted line count differs"),
        # A quote must be followed by its blank line or the end of the answer.
        (
            "one\ntwo\n",
            "src/f.py:1\none\ntwo\n\nThe lines.",
            "src/f.py:1: quoted line count differs",
        ),
    ],
)
def test_p10_block_boundaries(rig, tmp_path, content, answer, rule):
    source = tmp_path / "src/f.py"
    source.parent.mkdir(parents=True)
    source.write_text(content)
    result, calls = rig(["answer", "row-a"], stdin=answer, cwd=tmp_path)
    assert result.returncode == 1
    assert rule in result.stderr
    assert calls == []


def test_p10_unreadable_file_is_refused_not_raised(rig, tmp_path):
    source = tmp_path / "src/bin.dat"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"\xff\xfe\x00\n")
    result, calls = rig(
        ["answer", "row-a"], stdin=block("src/bin.dat:1", ["x"]), cwd=tmp_path
    )
    assert result.returncode == 1
    assert "src/bin.dat:1: file is not UTF-8 text" in result.stderr
    assert calls == []


def test_p11_state_change_has_distinct_exit(rig, tmp_path):
    answer = answer_text(tmp_path)
    changed = (SOURCE_FIXTURES / "update-expect-state-refused.json").read_text()
    result, _ = rig(
        ["answer", "row-a"], [reply(changed, 1)], stdin=answer, cwd=tmp_path
    )
    assert result.returncode == 3
    assert result.stderr == changed.strip() + "\n"
    result, _ = rig(
        ["answer", "row-a"],
        [reply("", 1, "daemon unavailable")],
        stdin=answer,
        cwd=tmp_path,
    )
    assert result.returncode not in (0, 3)
    assert "daemon unavailable" in result.stderr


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
    "args,message", [([], "expected take, cap, answer, fail or launch"), (["x"], "unknown command x")]
)
def test_unknown_command_exits_nonzero(args, message):
    result = run_cli(args)
    assert result.returncode == 1
    assert result.stderr == message + "\n"
    assert result.stdout == ""
