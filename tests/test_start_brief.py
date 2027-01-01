"""What start-brief prints for a seat, from a fake rig and a small vault."""

import json
import os
import re
import runpy
import sys
import time
from pathlib import Path

import pytest

from tools import start_brief


SEAT = "openrig-team-owner@workflow-engine"
POD = "openrig-team"
RIG = "workflow-engine"
NOW = 1_798_500_000.0  # 2026-12-28 23:20 UTC
PARTS = [
    "next-step",
    "rows",
    "cited",
    "project",
    "standing",
    "next-items",
    "charter",
    "decisions",
    "buildlogs",
    "slices",
]
WORKFLOWS = [
    f"workflow list --status {s} --limit 200 --json"
    for s in ("active", "waiting", "failed")
]
CONFIGS = ["config get topology.root", "config get workspace.root"]
WHOAMI = "whoami --json"

REAL_NOW = start_brief.__dict__.get("now")

FAKE = """#!{python} -IS
import json, os, sys, time
root = {root!r}
call = " ".join(sys.argv[1:])
with open(root + "/calls", "a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
answers = json.load(open(root + "/answers.json"))
answer = answers.get(call, {{"exit": 9, "err": "no such call: " + call}})
if "sleep" in answer:
    with open(root + "/pids", "a") as stream:
        stream.write(str(os.getpid()) + "\\n")
    time.sleep(answer["sleep"])
if "stdin" in answer:
    sys.stdin.read()
sys.stderr.write(answer.get("err", ""))
sys.stderr.flush()
sys.stderr.buffer.write(bytes(answer.get("err_bytes", [])))
sys.stdout.write(answer.get("out", ""))
sys.stdout.flush()
sys.stdout.buffer.write(bytes(answer.get("bytes", [])))
sys.exit(answer.get("exit", 0))
"""


def whoami(seat=SEAT, pod=POD, rig=RIG):
    identity = {"rigName": rig, "podNamespace": pod, "sessionName": seat}
    return {"out": json.dumps({"identity": identity})}


def row(qid, state="pending", item="item-a", summary="Do the thing", **more):
    return {
        "qitemId": qid,
        "state": state,
        "tags": [f"item:{item}", f"project:{POD}"],
        "blockedOn": None,
        "summary": summary,
        "body": "",
        **more,
    }


def build(instance, pod=POD, rig=RIG, scope=None, step="build", objective=""):
    return {
        "instanceId": instance,
        "currentStepId": step,
        "boundPod": pod,
        "boundRig": rig,
        "scope": scope,
        "rootObjective": objective,
    }


NOTE = """---
type: project
program: "[[Workflow engine]]"
---

## What it is

A team of agents.

It hands work on.

## Decisions

1. **Rows are the record.** More words
   that follow. `[decided 2026-11-01]`
2. A plain decision `[decided 2026-11-02]` and text.

## Where it stands

The build runs.

## Next

- [ ] Write the brief
- [x] Done already
"""

CHARTER = """---
type: project
---

## Decisions

1. **Charter rule one.**
2. **Charter rule two.**
"""

LOG = """---
project: "[[OpenRig team]]"
---

## 2026-12-01 Start

## 2026-12-02 Second entry
"""


class World:
    def __init__(self, root, monkeypatch):
        self.root = root
        self.monkeypatch = monkeypatch
        self.vault = root / "vault"
        self.topology = root / "topology"
        self.workspace = root / "workspace"
        self.note = self.vault / "10_Projects/16_Tooling/OpenRig team.md"
        self.charter = self.vault / "10_Projects/16_Tooling/Workflow engine.md"
        self.log = self.vault / "20_Buildlogs/openrig-team/openrig-team-log.md"
        self.recap = self.topology / f"rigs/{RIG}/seats/openrig-team-owner/RECAP.md"
        self.write(self.note, NOTE)
        self.write(self.charter, CHARTER)
        self.write(self.log, LOG)
        self.write(
            self.recap, "## Done\n\nx\n\n## Exact next step\n\nReview the build.\n"
        )
        os.utime(self.recap, (NOW - 7200, NOW - 7200))
        self.workspace.mkdir()
        fake = root / "bin/rig"
        self.write(fake, FAKE.format(python=sys.executable, root=str(root)))
        fake.chmod(0o755)
        self.answers = {
            WHOAMI: whoami(),
            CONFIGS[0]: {"out": f"{self.topology}\n"},
            CONFIGS[1]: {"out": f"{self.workspace}\n"},
        }
        self.rows(row("qitem-1"))
        for call in WORKFLOWS:
            self.answers[call] = {"out": "[]"}
        monkeypatch.setenv("PATH", str(root / "bin"))
        monkeypatch.setattr(start_brief, "VAULT", str(self.vault), raising=False)
        monkeypatch.setattr(start_brief, "now", lambda: NOW, raising=False)

    def write(self, path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def queue(self, seat=SEAT):
        return f"queue list --destination {seat} --full --json --limit 200"

    def rows(self, *rows, seat=SEAT):
        self.answers[self.queue(seat)] = {"out": json.dumps(list(rows))}

    def builds(self, status, *builds):
        call = f"workflow list --status {status} --limit 200 --json"
        self.answers[call] = {"out": json.dumps(list(builds))}

    def calls(self):
        path = self.root / "calls"
        if not path.exists():
            return []
        return [" ".join(json.loads(line)) for line in path.read_text().splitlines()]

    def run(self, *argv):
        (self.root / "answers.json").write_text(json.dumps(self.answers))
        capsys = self.capsys
        capsys.readouterr()
        try:
            code = start_brief.main(list(argv))
        except SystemExit as error:
            code = error.code
        out, err = capsys.readouterr()
        return code, out, err

    def brief(self, *argv):
        code, out, err = self.run(*argv)
        assert (code, err) == (0, "")
        assert out, "nothing was printed"
        return out


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    made = World(tmp_path, monkeypatch)
    made.capsys = capsys
    return made


def sections(out):
    """The header and each part of a brief, by part name."""
    head, *rest = ("\n\n" + out).rstrip("\n").split("\n\n## ")
    head = head.strip("\n")
    found = {"header": head}
    for text in rest:
        name = re.match(r"[a-z-]+", text)[0]
        found[name] = "## " + text
    return found


def part(out, name):
    found = sections(out)
    assert name in found, f"no part {name} in:\n{out}"
    return found[name]


def body(out, name):
    return part(out, name).split("\n")[1:]


def header_line(out, start):
    lines = [x for x in sections(out)["header"].split("\n") if x.startswith(start)]
    return lines[0][len(start) :] if lines else None


def names(out, start):
    line = header_line(out, start)
    return line.split(", ") if line else []


def note_with(world, **sections_):
    """The project note with some sections replaced or removed (None)."""
    text = {
        "What it is": "A team of agents.",
        "Decisions": "1. **Rows are the record.**",
        "Where it stands": "The build runs.",
        "Next": "- [ ] Write the brief",
    }
    for key, value in sections_.items():
        text[key.replace("_", " ")] = value
    world.write(
        world.note,
        '---\nprogram: "[[Workflow engine]]"\n---\n'
        + "".join(f"\n## {k}\n\n{v}\n" for k, v in text.items() if v is not None),
    )


def decisions_note(count, title="A rule that binds the work and says a good deal"):
    return "\n".join(f"{n}. **{title} number {n}.**" for n in range(1, count + 1))


# --- The command ---


def test_small_sources_give_every_part_in_full(world):
    out = world.brief()

    assert out == (
        f"Start brief for {SEAT}, 2026-12-28 23:20 UTC\n"
        f"Project note: {world.note}\n"
        "This is an index, not the record. A decision's title can hide a rule that binds your work.\n"
        "A text that ends in … was shortened. start-brief --part <name> prints it whole.\n"
        "\n"
        f"## next-step: {world.recap}:5, written 2 h ago: Exact next step\n"
        "Review the build.\n"
        "\n"
        "## rows: 1 open\n"
        "qitem-1 pending [item-a]: Do the thing\n"
        "\n"
        "## cited: decisions the open rows name\n"
        "None.\n"
        "\n"
        "## project: What it is (lines 6-10)\n"
        "A team of agents.\n"
        "It hands work on.\n"
        "\n"
        "## standing: Where it stands (lines 18-20)\n"
        "The build runs.\n"
        "\n"
        "## next-items: 1 open\n"
        "24: Write the brief\n"
        "\n"
        f"## charter: {world.charter}\n"
        "2 decisions. Their titles: start-brief --part charter\n"
        "\n"
        "## decisions: 2, highest number first\n"
        "2 (lines 16-16): A plain decision\n"
        "1 (lines 14-15): Rows are the record.\n"
        "\n"
        "## buildlogs: the latest entry of each\n"
        "20_Buildlogs/openrig-team/openrig-team-log.md:7 2026-12-02 Second entry\n"
        "\n"
        "## slices: builds and slice folders\n"
        "None.\n"
    )
    assert sorted(world.calls()) == sorted(
        [WHOAMI, world.queue(), *WORKFLOWS, *CONFIGS]
    )
    assert world.calls()[0] == WHOAMI


def test_another_seat_is_asked_for_by_name_and_named_in_every_command(world):
    other = "other-owner@workflow-engine"
    world.answers[f"whoami --session {other} --json"] = whoami(other)
    world.rows(*[row(f"qitem-{n}", summary="s" * 200) for n in range(100)], seat=other)

    out = world.brief("--seat", other)

    assert out.startswith(f"Start brief for {other}, ")
    assert f"whoami --session {other} --json" in world.calls()
    assert world.queue(other) in world.calls()
    assert f"All of it: start-brief --part rows --seat {other}]" in part(out, "rows")
    assert f"Their titles: start-brief --part charter --seat {other}" in part(
        out, "charter"
    )


@pytest.mark.parametrize(
    "answer, reason",
    [
        ({"exit": 1, "err": "no seat\nmore\n"}, "rig whoami exited 1: no seat"),
        ({"sleep": 30}, "rig whoami gave no answer in 2 seconds"),
        ({"out": "nothing useful"}, "rig whoami gave no JSON"),
        (
            {"out": json.dumps({"identity": {"rigName": RIG, "sessionName": SEAT}})},
            "rig whoami gave JSON of another shape",
        ),
        ({"out": "[]"}, "rig whoami gave JSON of another shape"),
        (whoami(pod=""), "rig whoami gave JSON of another shape"),
        (whoami(rig=7), "rig whoami gave JSON of another shape"),
    ],
)
def test_an_unidentified_seat_gets_one_line_and_exit_1(world, answer, reason):
    world.monkeypatch.setattr(start_brief, "CALL_SECONDS", 2, raising=False)
    world.answers[WHOAMI] = answer

    code, out, err = world.run()

    assert (code, out) == (1, "")
    assert err == (
        f"start-brief: can't identify this seat: {reason}. "
        'Read the sources named under "On start" instead.\n'
    )


def test_a_missing_rig_can_not_identify_the_seat(world):
    world.monkeypatch.setenv("PATH", str(world.root / "nothing"))

    code, out, err = world.run()

    assert (code, out) == (1, "")
    assert "rig whoami can't be started" in err


def test_an_unknown_part_is_refused_with_the_names(world):
    code, out, err = world.run("--part", "nonsense")

    assert (code, out) == (2, "")
    assert all(name in err for name in PARTS)
    assert world.calls() == []


def test_the_program_runs_as_a_script(world):
    (world.root / "answers.json").write_text(json.dumps(world.answers))
    world.monkeypatch.setattr(sys, "argv", ["start-brief", "--part", "nonsense"])

    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(start_brief.__file__, run_name="__main__")

    assert stopped.value.code == 2


def test_nothing_is_changed(world):
    def state():
        return {
            str(path): (path.stat().st_mtime_ns, path.stat().st_size)
            for folder in (world.vault, world.topology, world.workspace)
            for path in folder.rglob("*")
        }

    before = state()

    world.brief()

    assert state() == before


# --- Size and cuts ---


def crowded(world):
    note_with(
        world,
        Decisions=decisions_note(173, "A rule with a long title " * 5),
        Where_it_stands="\n".join("s" * 129 for _ in range(100)),
        Next="\n".join(f"- [ ] Open item number {n}" for n in range(120)),
    )
    world.rows(*[row(f"qitem-{n}", summary="x" * 1135) for n in range(200)])
    world.write(
        world.recap, "## Next step\n" + "".join(f"{n} {'r' * 88}\n" for n in range(100))
    )


CUT = re.compile(
    r"^\[CUT: (\d+) of (\d+) lines left out\. All of it: start-brief --part ([a-z-]+)\]$"
)


def test_a_crowded_project_stays_in_12000_characters_and_says_what_it_cut(world):
    crowded(world)

    out = world.brief()

    assert len(out) <= 12_000
    assert len(out) > 11_000
    cut = []
    for name in PARTS:
        lines = [x for x in body(out, name) if not x.startswith("There may be")]
        match = CUT.match(lines[-1])
        if not match:
            continue
        cut.append(name)
        left, total, named = int(match[1]), int(match[2]), match[3]
        assert named == name
        whole = body(world.brief("--part", name), name)
        whole = [x for x in whole if not x.startswith("There may be")]
        assert len(whole) == total
        shown = lines[:-1]
        assert len(shown) + left == total
        for line, full in zip(shown, whole):
            assert full.startswith(line.removesuffix("…"))
    assert names(out, "CUT: ") == cut
    assert cut == ["next-step", "rows", "standing", "next-items", "decisions"]


def test_the_room_left_goes_to_the_part_that_was_cut(world):
    note_with(world, Decisions=decisions_note(173))

    out = world.brief()

    assert names(out, "CUT: ") == ["decisions"]
    assert len(part(out, "decisions")) > 9_000
    assert 11_800 < len(out) <= 12_000


def test_next_step_is_given_room_before_decisions(world):
    note_with(world, Decisions=decisions_note(173))
    world.write(
        world.recap, "## Next step\n" + "".join(f"{n} {'r' * 88}\n" for n in range(100))
    )

    out = world.brief()

    assert len(part(out, "next-step")) > 9_000
    assert "[CUT:" not in part(out, "next-step")
    assert len(part(out, "decisions")) < 3_000


@pytest.mark.parametrize("extra, cut", [(0, False), (1, True)])
def test_a_part_of_exactly_its_limit_is_whole(world, extra, cut):
    # The project part is the last to be given room, and next-step takes all of it.
    world.write(
        world.recap, "## Next step\n" + "".join(f"{n} {'r' * 88}\n" for n in range(200))
    )
    heading = "## project: What it is (lines 5-7)"
    # Its limit covers the heading, one line, two newlines and the blank line.
    size = 500 - len(heading) - 3 + extra
    note_with(world, What_it_is="p" * size)
    world.monkeypatch.setattr(start_brief, "TOTAL", 8_000, raising=False)

    out = world.brief()

    assert part(out, "project").startswith(heading)
    assert ("[CUT:" in part(out, "project")) is cut
    assert ("project" in names(out, "CUT: ")) is cut
    if not cut:
        assert len(part(out, "project")) + 2 == 500


def test_one_line_too_long_is_shortened_and_the_cut_line_says_so(world):
    world.write(world.recap, "## Next step\n" + "r" * 9_000 + "\n")
    world.monkeypatch.setattr(start_brief, "TOTAL", 3_000, raising=False)

    out = world.brief()

    lines = body(out, "next-step")
    assert lines[0].startswith("rrrr") and lines[0].endswith("r…")
    assert lines[1] == (
        "[CUT: 0 of 1 lines left out, 1 line shortened. "
        "All of it: start-brief --part next-step]"
    )
    assert len(part(out, "next-step")) + 2 <= 2_200
    assert "next-step" in names(out, "CUT: ")


def test_the_lines_under_a_heading_are_never_cut(world):
    rows = [row(f"qitem-{n}", summary="x" * 200) for n in range(199)]
    world.rows({"state": "pending"}, *rows)

    out = world.brief()

    assert body(out, "rows")[:2] == [
        "There may be more: the list was full at 200 rows.",
        "[COULD NOT READ: 1 entry has no qitemId]",
    ]
    assert CUT.match(body(out, "rows")[-1])
    assert "rows" in names(out, "CUT: ")
    assert "rows" in names(out, "COULD NOT READ: ")


@pytest.mark.parametrize("failure", ["rig", "buildlogs", "both"])
def test_unreadable_lines_count_toward_the_whole_brief_limit(world, failure):
    crowded(world)
    if failure in ("rig", "both"):
        for call in [world.queue(), *WORKFLOWS, CONFIGS[1]]:
            world.answers[call] = {"exit": 1, "err": "source unavailable: " + "x" * 270}
    if failure in ("buildlogs", "both"):
        for number in range(8):
            path = world.log.parent / f"openrig-team-{number}-log.md"
            path.write_bytes(b"\xff")

    out = world.brief()

    assert len(out) <= 12_000
    assert "COULD NOT READ:" in out
    assert "COULD NOT READ: " in sections(out)["header"]


@pytest.mark.parametrize("log_count", [28, 100])
def test_source_notices_and_new_cuts_share_the_whole_limit(world, log_count):
    line = "word word word word word end"
    note_with(
        world,
        What_it_is="\n".join([line] * 14),
        Where_it_stands="\n".join([line] * 47),
        Decisions=decisions_note(35, "Rule"),
        Next="\n".join(f"- [ ] item number {n} of the list" for n in range(31)),
    )
    world.write(world.recap, "## Next step\n" + "\n".join([line] * 65))
    world.rows(*(row(f"qitem-{n}") for n in range(43)))
    for number in range(log_count):
        (world.log.parent / f"openrig-team-{number:02}-log.md").write_bytes(b"\xff")

    out = world.brief()
    whole_logs = world.brief("--part", "buildlogs")

    assert len(out) <= 12_000
    assert whole_logs.count("[COULD NOT READ:") == log_count
    assert "buildlogs" in names(out, "COULD NOT READ: ")
    if log_count == 100:
        assert "buildlogs" in names(out, "CUT: ")


def test_the_header_counts_parts_cut_only_after_notices_take_room(world):
    world.monkeypatch.setattr(start_brief, "TOTAL", 650)
    world.monkeypatch.setattr(
        start_brief,
        "LIMITS",
        {"project": 200, "standing": 200, "buildlogs": 100},
    )
    project = start_brief.Part("project")
    project.body = ["x" * 5] * 30
    standing = start_brief.Part("standing")
    standing.body = ["y" * 5] * 30
    buildlogs = start_brief.Part("buildlogs")
    buildlogs.top = ["[COULD NOT READ: " + "z" * 110 + "]"]
    buildlogs.unreadable = True

    out = start_brief.assemble(
        "s", "note", [project, standing, buildlogs], lambda _: "CMD"
    )

    assert len(out) <= 650
    assert names(out, "CUT: ") == ["project", "standing"]


def test_a_missing_charter_decisions_heading_is_named(world):
    world.write(world.charter, "## What it is\n\nA charter.\n")

    out = world.brief()
    whole = world.brief("--part", "charter")

    assert "No ## Decisions heading." in part(out, "charter")
    assert "No ## Decisions heading." in whole


def test_a_build_with_a_list_mission_does_not_break_the_brief(world):
    world.builds(
        "active", build("A1", scope={"project": POD, "mission": ["m"], "slice": "s"})
    )

    out = world.brief()

    assert "build active A1" in part(out, "slices")
    assert not any(line.startswith("slice ") for line in body(out, "slices"))


def test_a_build_with_a_list_project_uses_its_pod_for_a_named_slice(world):
    world.builds(
        "active", build("A1", scope={"project": ["x"], "mission": "m", "slice": "s"})
    )

    out = world.brief()

    assert f"slice {POD}/m/s: folder missing" in body(out, "slices")


def test_a_bad_row_does_not_make_cited_or_slices_say_none(world):
    world.rows({"state": "pending"})

    out = world.brief()

    assert "None." not in part(out, "cited")
    assert "None." not in part(out, "slices")
    assert "COULD NOT READ:" in part(out, "cited")
    assert "COULD NOT READ:" in part(out, "slices")


def test_a_named_part_is_whole(world):
    crowded(world)

    counts = {
        "next-step": 100,
        "rows": 201,
        "next-items": 120,
        "decisions": 173,
        "standing": 100,
    }
    for name in PARTS:
        out = world.brief("--part", name)
        assert out.startswith(f"## {name}")
        assert out.count("\n## ") == 0
        assert "[CUT:" not in out
        assert not any(x.endswith("…") for x in out.split("\n"))
        if name in counts:
            assert len(out.rstrip("\n").split("\n")) - 1 == counts[name]
    assert "x" * 1135 in world.brief("--part", "rows")


def test_a_long_path_is_shortened_and_the_lists_are_kept(world):
    crowded(world)
    deep = world.vault
    for n in range(5):
        deep = deep / (f"d{n}" * 100)
    world.write(deep / "10_Projects/16_Tooling/OpenRig team.md", world.note.read_text())
    (deep / "20_Buildlogs").mkdir()
    world.monkeypatch.setattr(start_brief, "VAULT", str(deep), raising=False)
    for call in WORKFLOWS:
        world.answers[call] = {"exit": 1}

    out = world.brief()

    header = sections(out)["header"]
    assert len(header) + 2 <= 900
    assert header_line(out, "Project note: ").endswith("…")
    assert "slices" in names(out, "COULD NOT READ: ")
    assert {"next-step", "rows", "decisions"} <= set(names(out, "CUT: "))
    assert len(out) <= 12_000


# --- Unreadable sources ---


UNREADABLE = [
    (lambda w: {"exit": 1, "err": "boom\nrest\n"}, "exited 1: boom"),
    (lambda w: {"exit": 3}, "exited 3"),
    (lambda w: {"sleep": 30}, "gave no answer in 2 seconds"),
    (lambda w: {"out": ""}, "gave no JSON"),
    (lambda w: {"out": "some text"}, "gave no JSON"),
    (lambda w: {"out": '{"a": 1}'}, "gave JSON of another shape"),
]
SOURCES = [
    (None, "rig queue list", ["rows", "cited", "slices"]),
    (WORKFLOWS[0], "rig workflow list --status active", ["slices"]),
    (WORKFLOWS[1], "rig workflow list --status waiting", ["slices"]),
    (WORKFLOWS[2], "rig workflow list --status failed", ["slices"]),
    (CONFIGS[0], "rig config get topology.root", ["next-step"]),
    (CONFIGS[1], "rig config get workspace.root", ["slices"]),
]


@pytest.mark.parametrize("answer, reason", UNREADABLE)
@pytest.mark.parametrize("call, command, parts", SOURCES)
def test_a_source_that_gives_no_usable_answer_is_named(
    world, call, command, parts, answer, reason
):
    world.rows(row("qitem-1", summary="see decision 1"))
    good = sections(world.brief())
    world.monkeypatch.setattr(start_brief, "CALL_SECONDS", 2, raising=False)
    world.answers[call or world.queue()] = answer(world)

    out = world.brief()

    assert names(out, "COULD NOT READ: ") == parts
    found = sections(out)
    assert f"[COULD NOT READ: {command} {reason}]" in found[parts[0]]
    assert "None." not in found[parts[0]]
    for name in PARTS:
        if name not in parts:
            assert found[name] == good[name]


def test_the_active_and_waiting_builds_are_shown_when_the_failed_ones_are_not(world):
    world.builds("active", build("A1"))
    world.builds("waiting", build("W1"))
    world.answers[WORKFLOWS[2]] = {"exit": 1}

    out = world.brief()

    assert body(out, "slices") == [
        "[COULD NOT READ: rig workflow list --status failed exited 1]",
        "build active A1 step build -/-",
        "build waiting W1 step build -/-",
    ]


def spoil(path, how):
    if how == "permission":
        path.chmod(0)
    else:
        path.write_bytes(b"\xff\xfe broken")


@pytest.mark.parametrize(
    "how, reason", [("permission", "can't be read"), ("bytes", "isn't UTF-8")]
)
@pytest.mark.parametrize(
    "which, parts",
    [
        (
            "note",
            ["project", "standing", "next-items", "charter", "decisions"],
        ),
        ("charter", ["charter"]),
        ("recap", ["next-step"]),
        ("log", ["buildlogs"]),
    ],
)
def test_a_file_that_can_not_be_read_is_named(world, which, parts, how, reason):
    path = getattr(world, which)
    spoil(path, how)
    try:
        out = world.brief()
    finally:
        path.chmod(0o644)

    assert names(out, "COULD NOT READ: ") == parts
    for name in parts:
        assert f"[COULD NOT READ: {path} {reason}]" in part(out, name)
        assert "None." not in part(out, name)


def test_a_cited_note_that_can_not_be_read_is_named(world):
    other = world.vault / "10_Projects/16_Tooling/Work system.md"
    world.write(other, "## Decisions\n\n1. **One.**\n")
    other.chmod(0)
    world.rows(row("qitem-1", summary="Work system decision 1"))
    try:
        out = world.brief()
    finally:
        other.chmod(0o644)

    assert body(out, "cited") == [f"[COULD NOT READ: {other} can't be read]"]
    assert names(out, "COULD NOT READ: ") == ["cited"]


def test_without_rows_cited_and_slices_say_what_is_missing(world):
    world.answers[world.queue()] = {"exit": 1}
    world.builds("active", build("A1"))

    out = world.brief()

    reason = "[COULD NOT READ: rig queue list exited 1]"
    assert body(out, "rows") == [reason]
    assert part(out, "rows").startswith("## rows\n")
    assert body(out, "cited") == [reason]
    assert body(out, "slices") == [
        reason,
        "Folders that only rows name are missing from this part.",
        "build active A1 step build -/-",
    ]


@pytest.mark.parametrize("bad", [{"state": "pending"}, "text", {"qitemId": 7}])
def test_a_bad_row_is_counted_and_the_rest_shown(world, bad):
    world.rows(row("q1"), row("q2"), bad, row("q3"), row("q4"))

    out = world.brief()

    assert part(out, "rows").startswith("## rows: 4 open\n")
    assert body(out, "rows")[0] == "[COULD NOT READ: 1 entry has no qitemId]"
    assert [x.split()[0] for x in body(out, "rows")[1:]] == ["q1", "q2", "q3", "q4"]
    assert names(out, "COULD NOT READ: ") == ["rows", "cited", "slices"]


def test_only_bad_rows_are_not_none(world):
    world.rows("a", "b")

    out = world.brief()

    assert body(out, "rows") == ["[COULD NOT READ: 2 entries have no qitemId]"]


def test_a_bad_build_is_counted(world):
    world.builds("active", {"currentStepId": "x"}, build("A1"), "text")

    out = world.brief()

    assert body(out, "slices") == [
        "[COULD NOT READ: 2 entries of rig workflow list --status active have no instanceId]",
        "build active A1 step build -/-",
    ]
    assert names(out, "COULD NOT READ: ") == ["slices"]


def alive(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != "Z"


def test_calls_that_hang_are_killed_and_run_at_the_same_time(world):
    world.monkeypatch.setattr(start_brief, "CALL_SECONDS", 2, raising=False)
    for call in [world.queue(), *WORKFLOWS, *CONFIGS]:
        world.answers[call] = {"sleep": 30}

    began = time.monotonic()
    out = world.brief()
    took = time.monotonic() - began

    assert took < 5
    pids = [int(x) for x in (world.root / "pids").read_text().split()]
    assert len(pids) == 6
    assert not any(alive(pid) for pid in pids)
    assert "gave no answer in 2 seconds" in part(out, "rows")


def test_a_call_gets_10_seconds():
    assert getattr(start_brief, "CALL_SECONDS", None) == 10


@pytest.mark.parametrize("as_file", [False, True])
@pytest.mark.parametrize(
    "which, parts",
    [
        (
            "10_Projects",
            [
                "cited",
                "project",
                "standing",
                "next-items",
                "charter",
                "decisions",
                "buildlogs",
            ],
        ),
        ("20_Buildlogs", ["buildlogs"]),
        ("topology", ["next-step"]),
        ("workspace", ["slices"]),
    ],
)
def test_a_missing_place_is_not_read_as_empty(world, which, parts, as_file):
    path = {"topology": world.topology, "workspace": world.workspace}.get(
        which, world.vault / which
    )
    path.rename(world.root / "moved")
    if as_file:
        path.write_text("not a folder")
    world.rows(row("qitem-1", body="seat-handover/slices/01-a and decision 1"))

    out = world.brief()

    assert names(out, "COULD NOT READ: ") == parts
    for name in parts:
        text = part(out, name)
        assert f"[COULD NOT READ: {path} is missing]" in text
        for wrong in (
            "No project note",
            "None.",
            "no recap",
            "not found",
            "folder missing",
        ):
            assert wrong not in text


def test_a_seat_without_a_recap_is_not_unreadable(world):
    world.recap.unlink()
    world.recap.parent.rmdir()

    out = world.brief()

    assert part(out, "next-step") == "## next-step\nThis seat has no recap."
    assert names(out, "COULD NOT READ: ") == []


def test_empty_sources_say_none(world):
    world.rows()
    world.log.unlink()

    out = world.brief()

    assert body(out, "rows") == ["None."]
    assert part(out, "rows").startswith("## rows: 0 open\n")
    assert body(out, "cited") == ["None."]
    assert body(out, "buildlogs") == ["None."]
    assert body(out, "slices") == ["None."]
    assert names(out, "COULD NOT READ: ") == []
    assert header_line(out, "CUT: ") is None


# --- next-step ---


@pytest.mark.parametrize(
    "headings, chosen",
    [
        (["Done", "Next step", "Exact next step: carry on"], 2),
        (["Done", "Next steps", "Next"], 1),
        (["Next", "The NEXT STEP"], 1),
        (["Done", "Next"], 1),
    ],
)
def test_the_recaps_next_step_heading(world, headings, chosen):
    world.write(
        world.recap,
        "".join(f"## {h}\n\nbody of {n}\n\n" for n, h in enumerate(headings)),
    )

    out = world.brief()

    assert part(out, "next-step").split("\n")[0].endswith(f": {headings[chosen]}")
    assert body(out, "next-step") == [f"body of {chosen}"]


@pytest.mark.parametrize(
    "headings", [["In progress / next exact step"], ["What comes next", "Done"]]
)
def test_a_recap_without_such_a_heading_lists_its_headings(world, headings):
    world.write(world.recap, "".join(f"## {h}\n\ntext\n\n" for h in headings))

    out = world.brief()

    assert body(out, "next-step") == [
        "No next-step section. Its headings:",
        *headings,
    ]


def test_a_recap_with_no_heading_says_so(world):
    world.write(world.recap, "just text\n")

    out = world.brief()

    assert body(out, "next-step") == ["No next-step section, and no headings."]


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_a_heading_in_a_fence_is_only_text(world, fence):
    world.write(
        world.recap,
        f"{fence}\n## Next step\n{fence}\n## Next step\nfirst\n  {fence}sh\n"
        f"## Not a heading\n  {fence}\nlast\n# Title\nafter\n",
    )

    out = world.brief()

    assert part(out, "next-step").startswith(f"## next-step: {world.recap}:4, ")
    assert body(out, "next-step") == [
        "first",
        f"  {fence}sh",
        "## Not a heading",
        f"  {fence}",
        "last",
    ]


@pytest.mark.parametrize(
    "age, said",
    [
        (30, "0 min"),
        (59 * 60, "59 min"),
        (3600, "1 h"),
        (47 * 3600, "47 h"),
        (48 * 3600, "2 days"),
    ],
)
def test_the_recaps_age(world, age, said):
    os.utime(world.recap, (NOW - age, NOW - age))

    out = world.brief()

    assert f", written {said} ago: " in part(out, "next-step")


# --- rows ---


def test_rows_that_are_ready_come_first_and_keep_their_order(world):
    world.rows(
        row("q1", "blocked", blockedOn="qitem-x"),
        row("q2", "pending"),
        row("q3", "blocked"),
        row("q4", "in-progress", item="x", summary="two\nlines\t here"),
        row("q5", summary=None, displayText="shown instead"),
        row("q6", summary=None, tags=None, state=None),
    )

    out = world.brief()

    assert body(out, "rows") == [
        "q2 pending [item-a]: Do the thing",
        "q4 in-progress [x]: two lines here",
        "q5 pending [item-a]: shown instead",
        "q1 blocked [item-a] on qitem-x: Do the thing",
        "q3 blocked [item-a]: Do the thing",
        "q6 ? [-]: (no summary)",
    ]


@pytest.mark.parametrize("length, whole", [(140, True), (141, False)])
def test_a_long_summary_is_shortened(world, length, whole):
    world.rows(row("q1", summary="y" * length))

    out = world.brief()

    shown = body(out, "rows")[0].split(": ")[1]
    assert shown == ("y" * 140 if whole else "y" * 139 + "…")


@pytest.mark.parametrize("count, full", [(199, False), (200, True)])
def test_a_full_list_of_rows_says_there_may_be_more(world, count, full):
    world.rows(*[row(f"q{n}") for n in range(count)])

    out = world.brief()

    assert ("There may be more" in part(out, "rows")) is full
    assert ("Built from the first 200 rows." in part(out, "cited")) is full
    assert ("Built from the first 200 rows." in part(out, "slices")) is full
    if full:
        assert "rows" in names(out, "CUT: ")
    assert header_line(out, "COULD NOT READ: ") is None


def test_a_full_list_that_fits_still_counts_as_cut(world):
    world.rows(*[row(f"q{n}", summary="s") for n in range(200)])

    out = world.brief()

    assert "[CUT:" not in part(out, "rows")
    assert names(out, "CUT: ") == ["rows"]


# --- cited ---


def numbered(world, name, *numbers, folder="16_Tooling"):
    path = world.vault / "10_Projects" / folder / f"{name}.md"
    world.write(
        path,
        "## Decisions\n\n" + "".join(f"{n}. **Rule {n}.**\n" for n in numbers),
    )
    return path


@pytest.mark.parametrize(
    "text, expected",
    [
        ("decision 5", [5]),
        ("Decisions 90 and 93", [90, 93]),
        ("decisions 1, 4 and 57", [1, 4, 57]),
        ("DECISIONS 5 to 8", [5, 6, 7, 8]),
        ("decisions 5-8 hold", [5, 6, 7, 8]),
        ("decisions 5–6, and 9.", [5, 6, 9]),
        ("decisions 8 or 3", [8, 3]),
        ("decisions 9 to 4", [9, 4]),
        ("decision 4, 2026-11-20 was the day", [4]),
        ("decision 4 and 12:30", [4]),
        ("indecision 5, decisions, decision five", []),
    ],
)
def test_the_forms_of_a_citation(world, text, expected):
    numbered(world, "Work system", *range(1, 100))
    world.rows(row("q1", summary=f"Work system {text}"))

    out = world.brief()

    lines = body(out, "cited")
    if not expected:
        assert lines == ["None."]
        return
    assert [int(re.match(r"Work system (\d+) ", x)[1]) for x in lines] == expected


def test_a_wide_range_shows_its_two_ends(world):
    numbered(world, "Work system", 1, 2, 400)
    world.rows(row("q1", summary="Work system decisions 1 to 400"))

    out = world.brief()

    assert body(out, "cited") == [
        "Work system decisions 1 to 400: only its two ends are shown",
        "Work system 1 (lines 3-3): Rule 1.",
        "Work system 400 (lines 5-5): Rule 400.",
    ]


@pytest.mark.parametrize("width, both", [(20, False), (21, True)])
def test_a_range_of_over_20_numbers_is_wide(world, width, both):
    numbered(world, "Work system", *range(1, 40))
    world.rows(row("q1", summary=f"Work system decisions 1 to {width}"))

    out = world.brief()

    assert ("only its two ends are shown" in part(out, "cited")) is both
    assert len(body(out, "cited")) == (3 if both else 20)


def test_a_named_note_is_found_whatever_the_rows_project(world):
    numbered(world, "Work system", 13)
    numbered(world, "system", 13, folder="11_Infrastructure")
    numbered(world, "Operating model", 16, folder=".")
    numbered(world, "Old thing", 3, folder="19_Archive")
    world.rows(
        row(
            "q1",
            summary="Work system decision 13, [[Operating model]] decision 16",
            body="Old thing's decision 3.\nWork system decision 999",
        )
    )

    out = world.brief()

    assert body(out, "cited") == [
        "Work system 13 (lines 3-3): Rule 13.",
        "Operating model 16 (lines 3-3): Rule 16.",
        "Old thing 3 (lines 3-3): Rule 3.",
        "Work system 999: not found",
    ]


def test_a_live_note_wins_over_an_archived_one_of_the_same_name(world):
    numbered(world, "Work system", 7, folder="19_Archive")
    numbered(world, "Work system", 1, 7)
    world.rows(row("q1", summary="Work system decision 7"))

    out = world.brief()

    assert body(out, "cited") == ["Work system 7 (lines 4-4): Rule 7."]


def test_an_unnamed_number_is_looked_up_in_the_rows_and_the_seats_project(world):
    numbered(world, "Jev decision layer", 9, folder="14_Security")
    note_with(world, Decisions="9. **Ours nine.**")
    world.rows(
        row(
            "q1",
            summary="the shorter round in decision 9",
            tags=["project:jev-decision-layer"],
        )
    )

    out = world.brief()

    assert body(out, "cited") == [
        '"shorter round in decision 9" names no note: Jev decision layer 9 (lines 3-3): Rule 9.',
        '"shorter round in decision 9" names no note: OpenRig team 9 (lines 11-11): Ours nine.',
    ]


def test_a_half_name_is_not_guessed(world):
    numbered(world, "Workflow upkeep", 60)
    numbered(world, "Workstation model service", 1)
    world.rows(
        row(
            "q1",
            summary="upkeep decision 60",
            tags=["project:workstation-model-service"],
        )
    )

    out = world.brief()

    assert body(out, "cited") == [
        '"upkeep decision 60" names no note; tried Workstation model service: not found',
        '"upkeep decision 60" names no note; tried OpenRig team: not found',
    ]


def test_a_row_without_a_project_is_looked_up_in_the_seats_note(world):
    world.rows(row("q1", summary="decision 1", tags=[]))

    out = world.brief()

    assert body(out, "cited") == [
        '"decision 1" names no note: OpenRig team 1 (lines 14-15): Rows are the record.'
    ]


def test_an_unnamed_number_with_no_note_to_look_in(world):
    world.note.unlink()
    world.rows(row("q1", summary="see decision 4"))

    out = world.brief()

    assert body(out, "cited") == [
        '"see decision 4" names no note, and there is no project note to look in'
    ]


def test_one_decision_is_listed_once(world):
    world.rows(
        row("q1", summary="decision 1"),
        row("q2", summary="OpenRig team decision 1"),
        row("q3", body="and decision 1 again", summary="x"),
    )

    out = world.brief()

    assert len(body(out, "cited")) == 1


# --- project, standing, charter ---


def test_roadmap_stands_in_for_where_it_stands(world):
    note_with(world, Where_it_stands=None, Roadmap="step one")

    out = world.brief()

    assert part(out, "standing").startswith("## standing: Roadmap (lines ")
    assert body(out, "standing") == ["step one"]


def test_a_missing_section_is_named(world):
    note_with(world, Where_it_stands=None, What_it_is=None, Decisions=None, Next=None)

    out = world.brief()

    assert body(out, "standing") == ["No ## Where it stands or ## Roadmap heading."]
    assert body(out, "project") == ["No ## What it is heading."]
    assert body(out, "decisions") == ["No ## Decisions heading."]
    assert body(out, "next-items") == ["No heading that starts with Next."]
    assert names(out, "COULD NOT READ: ") == []


def test_empty_sections_say_none(world):
    note_with(world, What_it_is="", Where_it_stands="", Decisions="", Next="- [x] a")

    out = world.brief()

    for name in ("project", "standing", "decisions", "next-items"):
        assert body(out, name) == ["None."]


@pytest.mark.parametrize(
    "pod, rig, note",
    [
        ("program", "platform", "11_Infrastructure/Platform.md"),
        ("keepbreath-ing", "services", "12_Web/keepbreath.ing.md"),
    ],
)
def test_the_note_of_a_pod(world, pod, rig, note):
    world.write(world.vault / "10_Projects" / note, "## What it is\n\nfound\n")
    world.answers[WHOAMI] = whoami(SEAT, pod, rig)

    out = world.brief()

    assert header_line(out, "Project note: ") == str(world.vault / "10_Projects" / note)
    assert body(out, "project") == ["found"]


@pytest.mark.parametrize(
    "where", [None, "19_Archive/Gone.md", "16_Tooling/README.md", "Gone.md"]
)
def test_a_seat_with_no_project_note_gets_one_line(world, where):
    if where:
        world.write(world.vault / "10_Projects" / where, "## What it is\n\nx\n")
    pod = "readme" if where and "README" in where else "gone"
    world.answers[WHOAMI] = whoami(SEAT, pod)

    out = world.brief()

    line = (
        f"## project: none for pod {pod}\n"
        "No project note, so there is no project, standing, next-items, charter or decisions."
    )
    assert part(out, "project") == line
    found = sections(out)
    assert not {"standing", "next-items", "charter", "decisions"} & set(found)
    assert header_line(out, "Project note: ") == f"none for pod {pod}"
    assert body(out, "buildlogs") == ["None."]
    assert names(out, "COULD NOT READ: ") == []
    assert world.brief("--part", "decisions") == line + "\n"


def test_two_notes_for_a_pod_are_both_named(world):
    second = world.vault / "10_Projects/11_Infrastructure/openrig-team.md"
    world.write(second, "## What it is\n")

    out = world.brief()

    parts = ["project", "standing", "next-items", "charter", "decisions", "buildlogs"]
    assert names(out, "COULD NOT READ: ") == parts
    for name in parts:
        # The brief shortens a part to its limit, and both paths grow with the
        # temporary folder's, so read each part whole.
        whole = world.brief("--part", name)
        assert f"{second} and {world.note} both match pod {POD}" in whole


def test_the_charters_titles(world):
    out = world.brief("--part", "charter")

    assert out == (
        f"## charter: {world.charter}\n"
        "2 decisions. Their titles: start-brief --part charter\n"
        "2 (lines 8-8): Charter rule two.\n"
        "1 (lines 7-7): Charter rule one.\n"
    )


def test_a_charter_that_does_not_exist_is_unreadable(world):
    world.charter.unlink()

    out = world.brief()

    assert body(out, "charter") == [
        f"[COULD NOT READ: {world.vault}/10_Projects/*/Workflow engine.md is missing]"
    ]
    assert names(out, "COULD NOT READ: ") == ["charter"]


@pytest.mark.parametrize(
    "front", ["", "---\ntype: project\n---\n", "---\nprogram: later\n"]
)
def test_a_note_without_a_program_has_no_charter(world, front):
    world.write(world.note, front + "## What it is\n\nx\n")

    out = world.brief()

    assert part(out, "charter") == "## charter\nThis note has no charter."


# --- decisions ---


def titles(world, text):
    note_with(world, Decisions=text)
    return body(world.brief(), "decisions")


def test_decisions_are_listed_by_number_with_their_lines(world):
    lines = titles(
        world,
        "2. **Second.**\n\n1. **First.** and\n   more\n\n   a second paragraph\n\n"
        "10. **Tenth.**\n\n",
    )

    assert lines == [
        "10 (lines 18-18): Tenth.",
        "2 (lines 11-11): Second.",
        "1 (lines 13-16): First.",
    ]


@pytest.mark.parametrize(
    "text, title",
    [
        ("1. **A title over\n   two lines.** Then more.", "A title over two lines."),
        ("1. A title up to a tag `[decided 2026]` and after.", "A title up to a tag"),
        (
            "1. A paragraph with neither\n   of them.\n\n   Not this.",
            "A paragraph with neither of them.",
        ),
        ("1. See `[[A note]]` for it.\n\n   Not this.", "See `[[A note]]` for it."),
        ("1. **An unclosed bold title.\n\n   Not this.", "An unclosed bold title."),
        ("1. Stops at a fence\n```\ncode\n```", "Stops at a fence"),
        ("1. Has **one bold** word.", "Has one bold word."),
    ],
)
def test_the_title_of_a_decision(world, text, title):
    (line,) = titles(world, text)

    assert line.split(": ", 1)[1] == title


def test_only_numbered_lines_at_the_left_edge_of_decisions_are_decisions(world):
    lines = titles(
        world,
        "1. **One.**\n```\n2. **In a fence.**\n```\n   3. **Indented.**\n"
        "4.5 is a number\n\n### A part of it\n\n5. **Five.**",
    )

    assert [x.split()[0] for x in lines] == ["5", "1"]


@pytest.mark.parametrize(
    "text, mark",
    [
        (
            "1. **T.** `[decided 2026-11-18; amends 55 and 117; settles finding 3 of "
            "[[A note]]; superseded by 169]`",
            "superseded by 169",
        ),
        (
            "1. **T.** `[decided; `tag:house-test` kept; replaced by 2]`",
            "replaced by 2",
        ),
        ("1. **T.** `[decided]` text `[amended by 3]`", "amended by 3"),
        ("1. **T.** `[decided;\n   superseded\n   by 4]`", "superseded by 4"),
        ("1. **T.** `[decided; superseded by 5", "superseded by 5"),
        (
            "1. **T.** `[amended by 6; superseded by 7]`",
            "amended by 6; superseded by 7",
        ),
        ("1. **T.** `[WITHDRAWN]`", "WITHDRAWN"),
        ("1. **T.** `[x; amended by 8]`\n\n2. **U.** `[y]`", "amended by 8"),
        ("1. **T.** `[supersedes 71; irreplaced]`", None),
        ("1. **T.** `[[superseded by 1]]`", None),
        ("1. **T.** superseded by 2 in prose", None),
        ("1. **T.**\n```\n`[superseded by 9]`\n```", None),
    ],
)
def test_the_mark_of_a_decision(world, text, mark):
    line = titles(world, text)[-1]

    head = line.split(": ", 1)[0]
    number_and_lines = re.match(r"1 \(lines \d+-\d+\)", head)[0]
    assert head == number_and_lines + (f" [{mark}]" if mark else "")


@pytest.mark.parametrize("place", ["end", "start", "middle"])
def test_a_long_clause_keeps_its_word(world, place):
    filler = "word " * 60
    clause = {
        "end": filler + "superseded",
        "start": "superseded " + filler,
        "middle": filler + "superseded " + filler,
    }[place].strip()
    note_with(world, Decisions=f"1. **T.** `[{clause}]`")

    line = body(world.brief(), "decisions")[0]
    mark = line.split(" [", 1)[1].split("]: ")[0]

    assert len(mark) <= 200
    assert "superseded" in mark
    assert mark.endswith("…") is (place != "end")
    assert mark.startswith("…") is (place != "start")
    whole = world.brief("--part", "decisions")
    assert f"[{clause}]" in whole


def test_a_long_title_is_shortened(world):
    note_with(world, Decisions="1. **" + "t" * 141 + "**")

    out = world.brief()

    assert body(out, "decisions") == ["1 (lines 11-11): " + "t" * 139 + "…"]


# --- next-items ---


def items(world, text, heading="Next", *argv):
    sections_ = {"Next": None}
    sections_[heading.replace(" ", "_")] = text
    note_with(world, **sections_)
    return body(world.brief(*argv), "next-items")


def test_the_open_items(world):
    lines = items(
        world,
        "- [ ] open top\n- [x] done\n- ~~struck~~\n- plain top\n  - nested plain\n"
        "1. numbered\n2) also\n* star\n+ plus\n- [ ] ~~struck open~~\n"
        "- [x] done parent\n  - [ ] open nested\n\n```\n- [ ] in a fence\n```\n"
        "### Under a heading\n\n- [ ] still listed\n- [[A link]] item",
        "Next, in build order",
    )

    assert [x.split(": ", 1)[1] for x in lines] == [
        "open top",
        "plain top - nested plain",
        "numbered",
        "also",
        "star",
        "plus",
        "~~struck open~~",
        "open nested",
        "still listed",
        "[[A link]] item",
    ]


def test_every_next_section_counts(world):
    note_with(world, Next="- [ ] a", Next_steps="- [ ] b", Nope="- [ ] c")

    out = world.brief()

    assert part(out, "next-items").startswith("## next-items: 2 open\n")


def test_an_item_is_all_of_its_lines(world):
    text = (
        "- [ ] first line\n  second line\nlazy third\n\n  fourth after a blank\n"
        "  - sub words\n\n    deeper\n```\nfenced\n```\n\nnot part of it\n\n"
        "- [ ] second item\n### Heading\ntext below"
    )

    lines = items(world, text)

    assert [x.split(": ", 1)[1] for x in lines] == [
        "first line second line lazy third fourth after a blank - sub words deeper ``` fenced ```",
        "second item",
    ]
    assert lines[0].startswith("19: ")


@pytest.mark.parametrize("length, whole", [(140, True), (141, False)])
def test_a_long_item_is_shortened(world, length, whole):
    lines = items(world, "- [ ] " + "z" * 100 + "\n  " + "z" * (length - 101))

    assert lines[0].endswith("…") is not whole
    assert len(lines[0].split(": ")[1]) == 140
    assert "…" not in world.brief("--part", "next-items")


def test_sub_items_with_a_box_are_not_part_of_their_parent(world):
    lines = items(
        world,
        "- Three questions for me:\n  - one\n  - [ ] open sub\n    its words\n"
        "  - [x] done sub\n\n    done words\n\n  - two\n  - three",
    )

    assert [x.split(": ", 1)[1] for x in lines] == [
        "Three questions for me: - one - two - three",
        "open sub its words",
    ]


# --- buildlogs ---


def test_every_log_of_the_project_is_listed(world):
    logs = world.vault / "20_Buildlogs"
    world.write(
        logs / "b/b-log.md",
        '---\nproject: "[[OpenRig team|the team]]"\n---\n## One\n```\n## Example\n```\n',
    )
    world.write(logs / "c/c-log.md", '---\nproject: "[[OpenRig team]]"\n---\ntext\n')
    world.write(logs / "d/d-log.md", '---\nproject: "[[Other]]"\n---\n## No\n')
    world.write(logs / "e/e-outline.md", LOG)
    world.write(logs / "f/f-log.md", "no frontmatter\n## No\n")

    out = world.brief()

    assert body(out, "buildlogs") == [
        "20_Buildlogs/b/b-log.md:4 One",
        "20_Buildlogs/c/c-log.md (no ## heading)",
        "20_Buildlogs/openrig-team/openrig-team-log.md:7 2026-12-02 Second entry",
    ]


def test_a_buildlog_folder_that_can_not_be_listed_is_named(world):
    folder = world.log.parent
    folder.chmod(0)
    try:
        out = world.brief()
    finally:
        folder.chmod(0o755)

    assert body(out, "buildlogs") == [f"[COULD NOT READ: {folder} can't be read]"]


def test_a_notes_folder_that_can_not_be_listed_is_named(world):
    folder = world.vault / "10_Projects"
    folder.chmod(0)
    try:
        out = world.brief()
    finally:
        folder.chmod(0o755)

    assert f"[COULD NOT READ: {folder} can't be read]" in part(out, "project")


# --- slices ---


def test_the_builds_of_the_pod_and_of_the_project(world):
    scope = {"project": POD, "mission": "m", "slice": "s"}
    world.builds("active", build("A1", pod="other", scope=scope, step="review"))
    world.builds("waiting", build("W1"), build("W2", pod="x"), build("W3", rig="y"))
    world.builds("failed", build("F1", pod="x", scope={"project": "other"}))
    (world.workspace / "projects" / POD / "missions/m/slices/s").mkdir(parents=True)

    out = world.brief()

    assert body(out, "slices") == [
        "build active A1 step review m/s",
        "build waiting W1 step build -/-",
        f"slice {POD}/m/s: ok",
    ]


def test_the_folders_that_rows_and_builds_name(world):
    world.rows(
        row("q1", tags=["mission:tagged", "slice:01-a"]),
        row("q2", body="see /home/x/projects/far/missions/full/slices/02-b."),
        row("q3", body="and short/slices/03-c, then ../slices/x and a/slices/.."),
        row("q4", tags=["project:own", "mission:t", "slice:04"], body="m/slices/04-d"),
        row("q5", tags=["mission:..", "slice:x"]),
        row("q6", body="short/slices/03-c"),
    )
    world.builds("active", build("A1", objective="read `obj/slices/05-e`"))
    (world.workspace / "projects" / POD / "missions/tagged/slices/01-a").mkdir(
        parents=True
    )

    out = world.brief()

    assert body(out, "slices")[1:] == [
        f"slice {POD}/tagged/01-a: ok",
        "slice far/full/02-b: folder missing",
        f"slice {POD}/short/03-c: folder missing",
        "slice own/t/04: folder missing",
        "slice own/m/04-d: folder missing",
        f"slice {POD}/obj/05-e: folder missing",
    ]


def test_a_folder_that_can_not_be_looked_at_is_named(world):
    locked = world.workspace / "projects"
    locked.mkdir()
    locked.chmod(0)
    world.rows(row("q1", tags=["mission:m", "slice:s"]))
    try:
        out = world.brief()
    finally:
        locked.chmod(0o755)

    path = locked / POD / "missions/m/slices/s"
    assert body(out, "slices") == [f"[COULD NOT READ: {path} can't be read]"]


@pytest.mark.parametrize("count, full", [(199, False), (200, True)])
def test_a_full_list_of_builds_says_there_may_be_more(world, count, full):
    world.builds("waiting", *[build(f"W{n}") for n in range(count)])

    out = world.brief()

    said = "There may be more: rig workflow list --status waiting was full at 200."
    assert (said in part(out, "slices")) is full
    assert ("slices" in names(out, "CUT: ")) is full


def test_a_full_list_of_builds_counts_as_cut_when_it_fits(world):
    world.builds("waiting", *[build(f"W{n}", pod="x") for n in range(200)])

    out = world.brief()

    assert names(out, "CUT: ") == ["slices"]
    assert "None." not in part(out, "slices")


def test_the_clock_is_the_systems():
    before = time.time()

    assert REAL_NOW is not None
    assert before <= REAL_NOW() <= time.time()


def test_output_that_is_not_text_is_named(world):
    world.answers[world.queue()] = {"bytes": [255, 254]}

    out = world.brief()

    assert body(out, "rows") == ["[COULD NOT READ: rig queue list gave no JSON]"]


def test_one_reason_is_said_once(world):
    other = numbered(world, "Work system", 1, 2)
    other.chmod(0)
    world.rows(row("q1", summary="Work system decisions 1 and 2"))
    try:
        out = world.brief()
    finally:
        other.chmod(0o644)

    assert body(out, "cited") == [f"[COULD NOT READ: {other} can't be read]"]


def test_one_wide_range_is_said_once(world):
    numbered(world, "Work system", 1, 400)
    world.rows(
        row("q1", summary="Work system decisions 1 to 400"),
        row("q2", summary="Work system decisions 1 to 400"),
    )

    out = world.brief()

    assert len(body(out, "cited")) == 3


def test_only_notes_in_numbered_folders_and_at_the_top_are_read(world):
    projects = world.vault / "10_Projects"
    numbered(world, "Elsewhere", 1, folder="Drafts")
    numbered(world, "Deeper", 1, folder="16_Tooling/More")
    numbered(world, "README", 1, folder=".")
    world.write(projects / "Loose.txt", "## Decisions\n\n1. **x**\n")
    world.write(projects / "16_Tooling/Text.txt", "## Decisions\n\n1. **x**\n")
    world.rows(
        row(
            "q1",
            summary="Elsewhere decision 1, Deeper decision 1, README decision 1, "
            "Loose decision 1, Text decision 1",
            tags=[],
        )
    )

    out = world.brief()

    assert all("names no note" in line for line in body(out, "cited"))


def test_a_recap_that_can_not_be_looked_at_is_named(world):
    world.recap.parent.chmod(0)
    try:
        out = world.brief()
    finally:
        world.recap.parent.chmod(0o755)

    assert body(out, "next-step") == [f"[COULD NOT READ: {world.recap} can't be read]"]


def test_a_tag_without_a_colon_is_ignored(world):
    world.rows(row("q1", tags=["workflow", "item:x"]))

    out = world.brief()

    assert body(out, "rows") == ["q1 pending [x]: Do the thing"]


def test_a_file_among_the_buildlog_folders_is_not_a_folder(world):
    world.write(world.vault / "20_Buildlogs/README.md", "text")

    out = world.brief()

    assert len(body(out, "buildlogs")) == 1
    assert names(out, "COULD NOT READ: ") == []


def test_a_build_with_no_current_step_shows_a_dash(world):
    world.builds("failed", build("F1", step=None))

    out = world.brief()

    assert body(out, "slices") == ["build failed F1 step - -/-"]


def test_a_parent_ends_at_the_left_edge_after_a_sub_item_with_a_box(world):
    lines = items(world, "- [ ] parent\n  - [ ] sub\n\nnot part of either")

    assert [x.split(": ", 1)[1] for x in lines] == ["parent", "sub"]


@pytest.mark.parametrize("length", [200, 201])
def test_a_clause_of_200_characters_is_whole(world, length):
    clause = "superseded " + "x" * (length - 11)
    note_with(world, Decisions=f"1. **T.** `[{clause}]`")

    out = world.brief()

    shown = clause if length == 200 else clause[:199] + "…"
    assert body(out, "decisions") == [f"1 (lines 11-11) [{shown}]: T."]


@pytest.mark.parametrize(
    "before, after, start, end",
    [(300, 300, 201, 399), (400, 0, 211, None), (0, 400, 0, 199), (150, 300, 51, 249)],
)
def test_where_a_long_clause_is_shortened(world, before, after, start, end):
    # "replaced" starts at ``before``; half the limit of 200 stands in front of it.
    clause = "a" * before + " replaced " + "b" * after
    clause = clause.strip()
    note_with(world, Decisions=f"1. **T.** `[{clause}]`")

    line = body(world.brief(), "decisions")[0]

    mark = line.split(" [")[1].split("]: ")[0]
    at = clause.index("replaced")
    first = max(0, min(at - 100, len(clause) - 200))
    expected = clause[first : first + 200]
    if first:
        expected = "…" + expected[1:]
    if first + 200 < len(clause):
        expected = expected[:-1] + "…"
    assert mark == expected


def test_a_bold_title_ends_at_its_first_close(world):
    assert titles(world, "1. **A.** and **more**") == ["1 (lines 11-11): A."]


def test_an_unnamed_wide_range(world):
    world.rows(row("q1", summary="decisions 1 to 400", tags=[]))

    out = world.brief()

    assert body(out, "cited")[0] == "Decisions 1 to 400: only its two ends are shown"


def test_a_tag_value_may_hold_a_colon(world):
    world.rows(row("q1", tags=["item:a:b"]))

    out = world.brief()

    assert body(out, "rows") == ["q1 pending [a:b]: Do the thing"]


def test_an_empty_section_gives_its_heading_line_twice(world):
    note_with(world, What_it_is="")

    out = world.brief()

    assert part(out, "project") == "## project: What it is (lines 5-5)\nNone."


@pytest.mark.parametrize(
    "text, expected",
    [
        ("- [ ] a\nlazy at once", ["a lazy at once"]),
        ("- [ ] a\n  - [ ] b\n  still b\n  - c", ["a - c", "b still b"]),
        ("- [ ] a\n  - [x] b\n\n  back in a", ["a back in a"]),
        ("- [ ] a\n  - [x] b\n    - [ ] c\n  - d", ["a - d", "c"]),
    ],
)
def test_where_a_sub_item_with_a_box_ends(world, text, expected):
    lines = items(world, text)

    assert [x.split(": ", 1)[1] for x in lines] == expected


def test_an_opening_inside_a_tag_is_not_a_second_tag(world):
    lines = titles(world, "1. **T.** `[a `[b; superseded by 3]`")

    assert lines == ["1 (lines 11-11) [superseded by 3]: T."]


def rows_of(*lengths, name="rows"):
    made = start_brief.Part(name)
    made.body = [chr(ord("a") + n) * length for n, length in enumerate(lengths)]
    return made


def cut_text(shown, left, total, note=""):
    line = f"[CUT: {left} of {total} lines left out{note}. All of it: CMD]"
    return "\n".join(["## rows", *shown, line])


@pytest.mark.parametrize("count", [1, 2, 3])
def test_as_many_lines_are_shown_as_fit(count):
    made = rows_of(60, 60, 60, 60)
    expected = cut_text(made.body[:count], 4 - count, 4)

    # The blank line after a part and its newline are two characters.
    assert start_brief.cut(made, len(expected) + 2, "CMD") == (expected, True)
    fewer = start_brief.cut(made, len(expected) + 1, "CMD")[0]
    assert len(fewer) + 2 <= len(expected) + 1
    assert made.body[count - 1] not in fewer


@pytest.mark.parametrize("kept", [0, 1, 10])
def test_a_first_line_is_shortened_to_the_room(kept):
    made = rows_of(300)
    note = ", 1 line shortened"
    expected = cut_text(["a" * kept + "…"], 0, 1, note)

    assert start_brief.cut(made, len(expected) + 2, "CMD") == (expected, True)


def test_no_room_at_all_still_leaves_a_mark_of_the_first_line():
    expected = cut_text(["…"], 0, 1, ", 1 line shortened")

    assert start_brief.cut(rows_of(300), 0, "CMD") == (expected, True)


def test_the_header_keeps_a_path_that_just_fits(world):
    short = start_brief.header("s", "p", [], [])
    fits = 900 - len(short) - 2 + 1

    whole = start_brief.header("s", "p" * fits, [], [])
    over = start_brief.header("s", "p" * (fits + 1), [], [])

    assert len(whole) + 2 == 900
    assert "…" not in whole.split("\n")[1]
    assert len(over) + 2 == 900
    assert over.split("\n")[1].endswith("p…")


def test_a_long_seat_name_is_shortened(world):
    head = start_brief.header("s" * 200, "p", [], [])

    assert head.startswith("Start brief for " + "s" * 139 + "…, ")


@pytest.mark.parametrize("whole_part", [False, True])
def test_the_brief_uses_all_the_room_and_no_more(world, whole_part):
    def parts():
        made = [rows_of(*[1] * 4000), rows_of(*[1] * 4000, name="decisions")]
        for one in made:
            one.body = ["x"] * len(one.body)
        if whole_part:
            exact = start_brief.Part("project")
            exact.body = ["p" * (500 - len("## project") - 3)]
            made.append(exact)
        return made

    slack = []
    for total in range(5000, 5060):
        world.monkeypatch.setattr(start_brief, "TOTAL", total)
        out = start_brief.assemble("s", "note", parts(), lambda name: "CMD")
        slack.append(total - len(out) - 1)

    # One character is the blank line that the last part doesn't print, and one is
    # what the second part can't fill with lines of two characters.
    assert min(slack) == 2


def test_a_tag_that_opens_a_decision_is_read(world):
    (line,) = titles(world, "1. `[superseded by 2]` T")

    assert line.startswith("1 (lines 11-11) [superseded by 2]: ")


def test_a_later_tag_is_read_after_an_opening_inside_one(world):
    (line,) = titles(world, "1. **T.** `[a `[b]` c `[amended by 4]`")

    assert line == "1 (lines 11-11) [amended by 4]: T."


def test_a_tag_that_never_closes_keeps_its_last_character(world):
    world.write(world.note, "## Decisions\n\n1. **T.** `[superseded by 5")

    out = world.brief()

    assert body(out, "decisions") == ["1 (lines 3-3) [superseded by 5]: T."]


def test_a_list_line_in_a_fence_does_not_end_an_item(world):
    lines = items(world, "- [ ] a\n```\n- in code\n```")

    assert [x.split(": ", 1)[1] for x in lines] == ["a ``` - in code ```"]


def test_two_folders_printed_for_one_setting_are_not_a_folder(world):
    world.answers[CONFIGS[0]] = {"out": f"{world.topology}\n{world.topology}\n"}

    out = world.brief()

    assert body(out, "next-step") == [
        "[COULD NOT READ: rig config get topology.root gave no JSON]"
    ]


@pytest.mark.parametrize(
    "front",
    [
        # Spaces after a fence line don't stop it being one.
        '---  \nprogram: "[[Workflow engine]]"\n---  \n',
        # The line before the closing fence is still frontmatter.
        '---\nprogram: "[[Workflow engine]]"\n## What it is\n---\n',
    ],
)
def test_frontmatter_is_read_and_is_not_the_note(world, front):
    world.write(world.note, front + "## What it is\n\nreal\n")

    out = world.brief()

    assert body(out, "project") == ["real"]
    assert part(out, "charter").startswith(f"## charter: {world.charter}\n")


def test_empty_frontmatter_ends_at_its_second_line(world):
    world.write(world.note, "---\n---\n## What it is\n\nx\n\n---\n")

    out = world.brief()

    assert body(out, "project") == ["x", "---"]


def test_a_program_that_is_not_a_link_is_no_charter(world):
    world.write(world.note, "---\nprogram: later\n---\n## What it is\n\nx\n")

    out = world.brief()

    assert part(out, "charter") == "## charter\nThis note has no charter."


def test_punctuation_around_a_notes_name_does_not_count(world):
    path = world.vault / "10_Projects/11_Infrastructure/(Side work).md"
    world.write(path, "## What it is\n\nfound\n")
    world.answers[WHOAMI] = whoami(SEAT, "side-work")

    out = world.brief()

    assert body(out, "project") == ["found"]


# --- The command line and the rig calls ---


def test_the_help_says_what_the_program_and_its_options_do(world):
    world.monkeypatch.setenv("COLUMNS", "200")

    code, out, err = world.run("--help")

    said = " ".join(out.split())
    assert (code, err) == (0, "")
    assert said.startswith("usage: start-brief [-h] [--seat SEAT] [--part {")
    assert "] Print the start brief of an OpenRig seat. options:" in said
    assert "--seat SEAT another seat's address --part {" in said
    assert said.endswith("} print one part whole")


def test_rig_gets_no_input_from_whoever_starts_the_brief(world):
    """A rig that reads its input would else wait on the seat's terminal."""
    world.monkeypatch.setattr(start_brief, "CALL_SECONDS", 2)
    world.answers[WHOAMI] = {**whoami(), "stdin": True}
    read, write = os.pipe()  # open, and nothing is ever written
    kept = os.dup(0)
    os.dup2(read, 0)
    try:
        code, _, err = world.run()
    finally:
        os.dup2(kept, 0)
        for descriptor in (kept, read, write):
            os.close(descriptor)

    assert (code, err) == (0, "")


def test_an_error_that_is_not_utf8_is_still_named(world):
    world.answers[world.queue()] = {"exit": 1, "err_bytes": list(b"no \xff here\n")}

    out = world.brief()

    assert body(out, "rows") == [
        "[COULD NOT READ: rig queue list exited 1: no \ufffd here]"
    ]


# --- Room ---


def assembled(parts, total, monkeypatch):
    monkeypatch.setattr(start_brief, "TOTAL", total)
    return start_brief.assemble("s", "note", parts, lambda name: f"see --part {name}")


def made(name, *lines, notices=()):
    part = start_brief.Part(name)
    part.body = list(lines)
    for notice in notices:
        part.cannot(notice, start_brief.IN_BRIEF)
    return part


def test_a_part_over_its_limit_is_whole_when_the_brief_has_room_for_it(monkeypatch):
    monkeypatch.setattr(start_brief, "LIMITS", {"project": 20})
    lines = ["a line of the project"] * 5
    whole = assembled([made("project", *lines)], 10_000, monkeypatch)

    # The blank line after the last part is allowed for, and isn't printed.
    out = assembled([made("project", *lines)], len(whole) + 2, monkeypatch)

    assert out == whole
    assert "CUT" not in out


def test_room_is_taken_from_the_last_in_the_order_and_no_more_than_needed(monkeypatch):
    def parts():
        return [made("rows", *["r" * 9] * 5), made("charter", *["c" * 9] * 20)]

    whole = assembled(parts(), 10_000, monkeypatch)

    out = assembled(parts(), len(whole), monkeypatch)

    assert part(out, "rows") == "\n".join(["## rows", *["r" * 9] * 5])
    # 15 characters short: the header's CUT line and the last blank line. Eight lines
    # of 10 make that up, with the charter's own cut line of 61.
    assert body(out, "charter") == [
        *["c" * 9] * 12,
        "[CUT: 8 of 20 lines left out. All of it: see --part charter]",
    ]


@pytest.mark.parametrize("spare", [0, 1, 7, 60])
def test_a_brief_short_of_room_fills_it_exactly(monkeypatch, spare):
    def parts():
        return [
            made("rows", "r" * 500),
            made("buildlogs", "b" * 500),
            made("project", "p" * 500),
            made("standing", notices=["n" * 250, "m" * 250]),
        ]

    shortest = assembled(parts(), 0, monkeypatch)
    # Each part is counted with a blank line after it, and the last has none.
    total = len(shortest) + 2 + spare

    out = assembled(parts(), total, monkeypatch)

    assert len(out) + 2 == total
    assert names(out, "CUT: ") == ["rows", "buildlogs", "project", "standing"]


def test_a_brief_with_no_room_keeps_only_a_mark_of_each_long_line(monkeypatch):
    long = [made("rows", "r" * 500), made("project", "p" * 500)]

    out = assembled(long, 0, monkeypatch)

    for name in ("rows", "project"):
        assert body(out, name) == [
            "…",
            "[CUT: 0 of 1 lines left out, 1 line shortened. "
            f"All of it: see --part {name}]",
        ]


def test_only_the_part_last_in_the_room_order_is_cut_when_it_can_give_enough(
    monkeypatch,
):
    # The room order is cited, rows, decisions, which is not the alphabet's.
    parts = [
        made("rows", *["r" * 99] * 5),
        made("decisions", *["d" * 99] * 5),
        made("cited", *["c" * 99] * 5),
    ]
    whole = assembled(parts, 10_000, monkeypatch)

    out = assembled(parts, len(whole), monkeypatch)

    assert names(out, "CUT: ") == ["decisions"]
    assert part(out, "rows") == part(whole, "rows")
    assert part(out, "cited") == part(whole, "cited")


# --- Bad entries, and going on after one ---


@pytest.mark.parametrize(
    "bad, said", [(1, "1 entry has"), (2, "2 entries have")], ids=["one", "two"]
)
def test_every_part_that_reads_rows_counts_the_bad_ones(world, bad, said):
    world.rows(*["not a row"] * bad)

    out = world.brief()

    for name in ("rows", "cited", "slices"):
        assert body(out, name) == [f"[COULD NOT READ: {said} no qitemId]"]


def test_one_bad_build_is_counted_in_the_singular(world):
    world.builds("active", "text")

    out = world.brief()

    assert body(out, "slices") == [
        "[COULD NOT READ: 1 entry of rig workflow list --status active has no instanceId]"
    ]


def test_builds_are_listed_after_a_list_that_fails_and_a_build_of_another(world):
    world.answers[WORKFLOWS[0]] = {"exit": 1}
    world.builds("waiting", build("X1", pod="other"), build("W1"))
    world.builds("failed", build("F1"))

    out = world.brief()

    assert body(out, "slices") == [
        "[COULD NOT READ: rig workflow list --status active exited 1]",
        "build waiting W1 step build -/-",
        "build failed F1 step build -/-",
    ]


@pytest.mark.parametrize(
    "scope, shown",
    [
        ({"project": POD, "mission": ["m"], "slice": "s"}, "-/s"),
        ({"project": POD, "mission": "m", "slice": {"s": 1}}, "m/-"),
    ],
)
def test_a_mission_or_slice_that_is_not_text_is_left_blank(world, scope, shown):
    world.builds("active", build("A1", scope=scope))

    out = world.brief()

    assert body(out, "slices")[0] == f"build active A1 step build {shown}"


def test_a_folder_that_can_not_be_read_does_not_hide_the_next(world):
    locked = world.workspace / f"projects/{POD}/missions/locked"
    locked.mkdir(parents=True)
    world.rows(row("q1", body="locked/slices/a and open/slices/b"))
    locked.chmod(0)
    try:
        out = world.brief()
    finally:
        locked.chmod(0o755)

    assert body(out, "slices") == [
        f"[COULD NOT READ: {locked}/slices/a can't be read]",
        f"slice {POD}/open/b: folder missing",
    ]


def test_slice_names_keep_their_letters_and_a_single_dot_is_no_folder(world):
    world.rows(row("q1", body="m/slices/APEX and ./slices/x"))

    out = world.brief()

    assert body(out, "slices") == [f"slice {POD}/m/APEX: folder missing"]


def test_other_files_and_an_unreadable_folder_do_not_hide_a_log(world):
    logs = world.vault / "20_Buildlogs"
    world.write(logs / "README.md", "not a folder\n")
    world.write(world.log.parent / "aaa-outline.md", "not a log\n")
    locked = logs / "aaa"
    locked.mkdir()
    locked.chmod(0)
    try:
        out = world.brief()
    finally:
        locked.chmod(0o755)

    assert body(out, "buildlogs") == [
        f"[COULD NOT READ: {locked} can't be read]",
        "20_Buildlogs/openrig-team/openrig-team-log.md:7 2026-12-02 Second entry",
    ]


def test_the_header_says_when_the_project_note_was_not_read(world):
    (world.vault / "10_Projects").rename(world.root / "moved")

    out = world.brief()

    assert header_line(out, "Project note: ") == "not read"


def test_a_charter_without_decisions_says_only_that(world):
    world.write(world.charter, "## What it is\n\nA charter.\n")

    out = world.brief()

    assert body(out, "charter") == ["No ## Decisions heading."]


def test_the_heading_of_a_recap_with_no_next_step(world):
    world.write(world.recap, "## Done\n\nx\n")
    os.utime(world.recap, (NOW - 7200, NOW - 7200))

    out = world.brief()

    assert part(out, "next-step").split("\n")[0] == (
        f"## next-step: {world.recap}, written 2 h ago"
    )
