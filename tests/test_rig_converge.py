"""Observable seat-convergence behavior against recorded OpenRig shapes."""

import contextlib
import copy
import io
import json
import os
from pathlib import Path
import threading
import sys
import runpy
import signal
from types import SimpleNamespace

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import rig_converge as converge

FIXTURES = Path(__file__).parent / "fixtures" / "rig_converge"


@pytest.fixture(autouse=True)
def no_real_machine(monkeypatch, tmp_path):
    """Keep every test, and every mutant under test, off the real machine.

    A test that reaches main() unpatched would otherwise run real git, rig and
    distrobox commands against the real home: a mutant that drops the mode's
    choices once did, until its run timed out. Tests that check those calls
    patch subprocess.run again with their own recorder.
    """

    def refuse(args, *_, **__):
        raise AssertionError(f"real command attempted in a test: {args}")

    monkeypatch.setattr(converge.subprocess, "run", refuse)
    monkeypatch.setattr(converge.Path, "home", lambda: tmp_path / "home")


@contextlib.contextmanager
def ends_within(seconds):
    """Fail a call that is still running after the given number of seconds.

    A process walk that loses its cycle guard never returns. Without a limit,
    the test of a parent cycle would hang until mutmut's timeout, and how that
    long run ends depends on the machine's memory, so the verdict could differ
    between machines. With the limit it fails in about a second everywhere.
    """

    def stop(_signum, _frame):
        raise TimeoutError(f"still running after {seconds} seconds")

    previous = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def snapshot():
    return json.loads((FIXTURES / "live_snapshot.json").read_text())


def process_snapshot():
    return json.loads((FIXTURES / "process_snapshot.json").read_text())


def member(member_id="builder", runtime="claude-code", cwd="/repo", **changes):
    value = {
        "id": member_id,
        "runtime": runtime,
        "agent_ref": "local:../agents/builder",
        "cwd": cwd,
    }
    value.update(changes)
    return value


def declared(
    members=None, rig="workflow-engine", pod="work-system", policy="builtin:auto"
):
    return {
        "rigs/workflow-engine.yaml": {
            "name": rig,
            "permission_policy": policy,
            "pods": [
                {
                    "id": pod,
                    "members": members
                    if members is not None
                    else [member("owner"), member()],
                }
            ],
        }
    }


def row(member_id="owner", rig="workflow-engine", pod="work-system", **changes):
    value = {
        "rigId": "rig-id",
        "rigName": rig,
        "logicalId": f"{pod}.{member_id}",
        "podNamespace": pod,
        "canonicalSessionName": f"{pod}-{member_id}@{rig}",
        "runtime": "claude-code",
        "model": None,
        "agentRef": "local:../agents/builder",
        "sessionStatus": "running",
        "intentionallyStopped": False,
        "hasAssignedWork": False,
        "tmuxServerArgs": ["-S", "/tmp/tmux-test"],
    }
    value.update(changes)
    return value


def compact(*rows, activity="idle"):
    return [
        {"canonicalSessionName": r["canonicalSessionName"], "activity": activity}
        for r in rows
    ]


def plan(files=None, rows=None, compact_rows=None, markers=(), checker=None):
    files = declared() if files is None else files
    rows = [row()] if rows is None else rows
    compact_rows = compact(*rows) if compact_rows is None else compact_rows
    checker = checker or (lambda _: (True, ""))
    result = converge.make_plan(files, rows, compact_rows, set(markers), checker)
    assert result is not None, "stub returned no plan"
    return result


def kinds(entries):
    return [e["kind"] for e in entries]


def test_01_plan_add_without_mutation():
    files = declared()
    rows = [row()]
    before = copy.deepcopy((files, rows))
    result = plan(files, rows)
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("add", "work-system-builder@workflow-engine")
    ]
    assert result[0]["message"] == "rig add workflow-engine work-system <fragment>"
    assert (files, rows) == before


def test_03_second_pass_is_empty():
    owner, builder = row(), row("builder")
    assert plan(rows=[owner, builder]) == []


def test_04_unmerged_worktree_changes_do_not_enter_plan():
    assert plan(files=declared([member("owner")])) == []


def test_05_stopped_pod_reports_count():
    owner = row(intentionallyStopped=True, sessionStatus="exited", tmuxServerArgs=None)
    result = plan(
        files=declared([member("owner"), member(), member("reviewer")]), rows=[owner]
    )
    assert [(e["kind"], e["message"]) for e in result] == [
        ("pod stopped", "pod stopped: 2 declared seats not added")
    ]
    assert result[0]["seat"] == "work-system@workflow-engine"


def test_marker_for_seat_in_rig_not_running_is_not_stale():
    # The seat is still declared; its rig being down doesn't orphan its marker.
    result = plan(
        rows=[row(rig="hq")],
        markers={"work-system-builder@workflow-engine"},
    )
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("rig-not-running", "workflow-engine")
    ]


def test_member_without_posture_kind_does_not_hide_next_members_drift():
    # A Claude member with its own permission policy has no posture to check;
    # the member after it in the same pod still gets its check.
    files = declared([member("owner", permission_policy="builtin:default"), member()])
    checked = []

    def missing(info):
        checked.append(info["row"]["canonicalSessionName"])
        return False, ""

    result = plan(files=files, rows=[row(), row("builder")], checker=missing)
    assert checked == ["work-system-builder@workflow-engine"]
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("posture drift", "work-system-builder@workflow-engine")
    ]


def test_06_unstarted_pod_is_report_only():
    result = plan(files=declared([member("owner")]), rows=[row(pod="another")])
    assert (result[0]["kind"], result[0]["message"]) == (
        "add-pod",
        "rig expand workflow-engine work-system",
    )
    assert result[0]["seat"] == "work-system@workflow-engine"


def test_07_unstarted_rig_is_report_only():
    result = plan(rows=[])
    assert [(e["kind"], e["message"]) for e in result] == [
        ("rig-not-running", "rig up rigs/workflow-engine.yaml")
    ]
    assert result[0]["seat"] == "workflow-engine"


def test_08_runtime_drift_but_null_codex_model_ignored():
    seat = row("builder")
    result = plan(files=declared([member("builder", runtime="codex")]), rows=[seat])
    assert [(e["kind"], e["message"]) for e in result] == [
        ("drift", "rig seat set-runtime work-system-builder@workflow-engine codex")
    ]
    seat["runtime"] = "codex"
    assert (
        plan(
            files=declared([member("builder", runtime="codex", model="some-model")]),
            rows=[seat],
        )
        == []
    )


def test_08_runtime_drift_is_checked_on_the_runtime_the_seat_is_on():
    seat = row("builder")
    result = plan(
        files=declared(
            [member("builder", runtime="codex", codex_permissions={"seat": True})]
        ),
        rows=[seat],
        checker=lambda info: (False, info["kind"]),
    )
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("drift", seat["canonicalSessionName"]),
        ("posture drift", seat["canonicalSessionName"]),
    ]


def test_09_extra_seat_but_no_kernel_extra():
    owner, extra, kernel = row(), row("extra"), row("lead", rig="kernel", pod="advisor")
    result = plan(files=declared([member("owner")]), rows=[owner, extra, kernel])
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("extra", "work-system-extra@workflow-engine")
    ]
    assert result[0]["message"] == "recorded seat not declared"


# The report-only entries of the 13:51:41Z read, as PROOF.md lists them.
SNAPSHOT_REPORT_ONLY = [
    ("drift", "keepbreath-ing-builder@keepbreath-ing"),
    ("drift", "operations-builder@operations"),
    ("add-pod", "operations-project@operations"),
    ("drift", "ansible-configuration-management-builder@platform"),
    ("drift", "work-system-builder@workflow-engine"),
    ("drift", "token-baseline-and-quick-wins-builder@workflow-engine"),
]


def snapshot_without_iac_builder_and_reviewer():
    data = snapshot()
    pod = next(
        p
        for p in data["files"]["rigs/platform.yaml"]["pods"]
        if p["id"] == "infrastructure-as-code"
    )
    pod["members"] = [m for m in pod["members"] if m["id"] == "owner"]
    return data


def test_15a_live_snapshot_two_adds_and_report_only_set():
    data = snapshot()
    result = plan(data["files"], data["full"], data["compact"])
    needs_action = [e for e in result if e["kind"] in converge.NEEDS_ACTION]
    assert [(e["kind"], e["seat"]) for e in needs_action] == [
        ("add", "infrastructure-as-code-builder@platform"),
        ("add", "infrastructure-as-code-reviewer@platform"),
    ]
    report_only = [e for e in result if e["kind"] not in converge.NEEDS_ACTION]
    assert [(e["kind"], e["seat"]) for e in report_only] == SNAPSHOT_REPORT_ONLY
    assert all("kernel" not in e["seat"] for e in result)


def test_15a_live_snapshot_plan_exits_one(tmp_path):
    data = snapshot()
    world = World(files=data["files"], rows=data["full"])
    code, output, calls = run(world, tmp_path, mode="plan", processes=lambda _: [])
    assert code == 1
    assert "add: infrastructure-as-code-builder@platform" in output
    assert "add: infrastructure-as-code-reviewer@platform" in output
    assert state_calls(calls) == []


def test_15b_same_running_state_without_two_declarations_is_steady():
    data = snapshot_without_iac_builder_and_reviewer()
    result = plan(data["files"], data["full"], data["compact"])
    assert all(e["kind"] not in converge.NEEDS_ACTION for e in result)
    assert [(e["kind"], e["seat"]) for e in result] == SNAPSHOT_REPORT_ONLY


def test_15b_steady_snapshot_plan_exits_zero(tmp_path):
    data = snapshot_without_iac_builder_and_reviewer()
    world = World(files=data["files"], rows=data["full"])
    code, output, calls = run(world, tmp_path, mode="plan", processes=lambda _: [])
    assert code == 0
    assert "add:" not in output
    assert state_calls(calls) == []


def test_16_marker_yields_posture_not_add_and_stale_marker():
    seat = row("builder")
    result = plan(
        rows=[row(), seat],
        markers=[seat["canonicalSessionName"], "old@workflow-engine"],
        checker=lambda _: (False, "missing mode"),
    )
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("posture drift", "work-system-owner@workflow-engine"),
        ("posture", "work-system-builder@workflow-engine"),
        ("stale marker", "old@workflow-engine"),
    ]
    assert result[1]["message"] == "missing mode"
    assert result[-1]["message"] == "marker has no declared seat"


@pytest.mark.parametrize("activity", ["working", "idle"])
def test_27_unmarked_posture_drift_reported_even_if_working(activity):
    seat = row("builder")
    result = plan(
        files=declared([member("builder")]),
        rows=[seat],
        compact_rows=compact(seat, activity=activity),
        checker=lambda _: (False, "missing mode"),
    )
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("posture drift", seat["canonicalSessionName"])
    ]
    assert "rig policy apply auto" in result[0]["message"]


def test_29_stopped_unmarked_seat_ignored():
    seat = row(
        "builder",
        intentionallyStopped=True,
        sessionStatus="exited",
        tmuxServerArgs=None,
    )
    assert (
        plan(
            files=declared([member("builder")]),
            rows=[seat],
            checker=lambda _: (False, "missing"),
        )
        == []
    )


@pytest.mark.parametrize(
    "field",
    [
        "rigId",
        "rigName",
        "logicalId",
        "podNamespace",
        "canonicalSessionName",
        "runtime",
        "model",
        "agentRef",
        "sessionStatus",
        "intentionallyStopped",
        "hasAssignedWork",
    ],
)
def test_25_missing_full_field_fails_loudly(field):
    seat = row()
    del seat[field]
    with pytest.raises(ValueError, match=f"rig ps full row missing {field}$"):
        plan(rows=[seat], compact_rows=compact(row()))


def without_stopped_server_args(rows):
    """Drop the key the way rig ps has since 2026-12-11 16:19Z (fact F13)."""
    result = copy.deepcopy(rows)
    for record in result:
        if record["tmuxServerArgs"] is None:
            del record["tmuxServerArgs"]
    return result


def test_33_absent_server_args_plans_like_null():
    data = snapshot()
    absent = without_stopped_server_args(data["full"])
    assert sum("tmuxServerArgs" not in r for r in absent) == 11
    assert plan(data["files"], absent, data["compact"]) == plan(
        data["files"], data["full"], data["compact"]
    )


def test_33_absent_server_args_plan_mode_matches_null(tmp_path):
    data = snapshot()
    null_world = World(files=data["files"], rows=data["full"])
    null_code, null_output, _ = run(
        null_world, tmp_path / "null", mode="plan", processes=lambda _: []
    )
    absent_world = World(
        files=data["files"], rows=without_stopped_server_args(data["full"])
    )
    code, output, calls = run(
        absent_world, tmp_path / "absent", mode="plan", processes=lambda _: []
    )
    assert "unreadable" not in output
    assert code == null_code == 1
    assert output == null_output
    assert state_calls(calls) == []


def test_22_claude_process_is_shallowest_even_with_hook():
    ps = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"]["processes"]
    hook = dict(ps[1], pid=999999, ppid=ps[1]["pid"], cmdline=["claude", "-p"])
    found = converge.find_seat_process(ps[0]["pid"], ps + [hook], "claude-code")
    assert found is not None
    assert (found["pid"], found["comm"]) == (ps[1]["pid"], "2.1.341")


def test_22_two_shallow_agents_are_ambiguous():
    ps = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"]["processes"]
    with pytest.raises(ValueError) as error:
        converge.find_seat_process(
            ps[0]["pid"], ps + [dict(ps[1], pid=999998)], "claude-code"
        )
    assert str(error.value) == "several seat processes"


def test_process_parent_cycle_does_not_end_the_walk_early():
    # A racy /proc read can record the shell as the child of its own child.
    # Revisiting the shell is skipped, and the walk goes on to find the agent
    # two levels under the shell's other child.
    ps = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"]["processes"]
    shell, agent = ps[0], ps[1]
    child = dict(shell, pid=900001, ppid=shell["pid"], cmdline=["bash"])
    looped = dict(shell, ppid=child["pid"])
    other = dict(shell, pid=900002, ppid=shell["pid"], cmdline=["bash"])
    middle = dict(shell, pid=900003, ppid=other["pid"], cmdline=["bash"])
    deep = dict(agent, pid=900004, ppid=middle["pid"])
    with ends_within(1):
        found = converge.find_seat_process(
            shell["pid"], [child, looped, other, middle, deep], "claude-code"
        )
    assert found["pid"] == deep["pid"]


def test_26_codex_process_ignores_sh_and_helper():
    ps = process_snapshot()["seats"]["openrig-team-builder@workflow-engine"][
        "processes"
    ]
    found = converge.find_seat_process(ps[0]["pid"], ps, "codex")
    assert found is not None
    assert (found["pid"], found["comm"]) == (ps[2]["pid"], "codex")


class World:
    def __init__(
        self,
        files=None,
        rows=None,
        *,
        add_ok=True,
        fetch_ok=True,
        operator_ok=True,
        after_row=True,
        after_tmux=True,
        repo_ok=True,
        add_response=None,
    ):
        self.add_response = add_response
        self.files = declared() if files is None else files
        self.rows = [row()] if rows is None else rows
        self.calls = []
        self.add_ok, self.fetch_ok, self.operator_ok = add_ok, fetch_ok, operator_ok
        self.after_row, self.after_tmux, self.repo_ok = after_row, after_tmux, repo_ok
        self.added = []
        self.fragments = []
        self.tmux_pid = 21947

    def __call__(self, args):
        args = list(map(str, args))
        self.calls.append(args)
        cwd = args[2] if args[:2] == ["git", "-C"] else None
        if args[:2] == ["git", "-C"]:
            args = ["git"] + args[3:]
        if args[:2] == ["git", "fetch"]:
            return (0, "", "") if self.fetch_ok else (1, "", "network failed")
        if args[:2] == ["git", "ls-tree"]:
            return 0, "\n".join(self.files) + "\n", ""
        if args[:2] == ["git", "show"]:
            path = args[2].split(":", 1)[1]
            if path not in self.files:
                return 128, "", f"fatal: path '{path}' does not exist in 'origin/main'"
            value = self.files[path]
            return 0, value if isinstance(value, str) else yaml.safe_dump(value), ""
        if args[:2] == ["git", "rev-parse"]:
            allowed = (
                self.repo_ok.get(cwd, True)
                if isinstance(self.repo_ok, dict)
                else self.repo_ok
            )
            return (0, "true\n", "") if allowed else (1, "", "not a git repository")
        if args[:3] == ["rig", "ps", "--nodes"]:
            if "--full" in args:
                rows = self.rows + (self.added if self.after_row else [])
                if self.after_tmux == "absent":
                    rows = [
                        {k: v for k, v in r.items() if k != "tmuxServerArgs"}
                        if r in self.added
                        else r
                        for r in rows
                    ]
                elif not self.after_tmux:
                    rows = [
                        dict(r, tmuxServerArgs=None) if r in self.added else r
                        for r in rows
                    ]
                return 0, json.dumps(rows), ""
            return (
                0,
                json.dumps(
                    compact(
                        *(self.rows + self.added),
                        activity=getattr(self, "activity", "idle"),
                    )
                ),
                "",
            )
        if args[:3] == ["rig", "config", "get"]:
            return (
                (0, "main-lead@hq\n", "")
                if self.operator_ok
                else (1, "", "unavailable")
            )
        if args[:2] == ["rig", "add"]:
            fragment = Path(args[4])
            name = yaml.safe_load(fragment.read_text())["id"]
            if not self.add_ok:
                # rig add --json on 0.7.30 prints the daemon's refusal and
                # exits 1 (dist/commands/add.js lines 117-122); a 409 body is
                # rigspec-instantiator.js line 1011's member_conflict outcome.
                qualified = f"{args[3]}.{name}"
                message = (
                    f'Member "{qualified}" already exists in rig "{args[2]}". Pick '
                    "a different member id, or remove the existing seat first."
                )
                return (
                    1,
                    json.dumps(
                        {"ok": False, "code": "member_conflict", "message": message},
                        indent=2,
                    ),
                    "",
                )
            if self.add_response is not None:
                code, payload = self.add_response
                if isinstance(payload, str):
                    return code, payload, ""
                if payload.get("ok") is not True:
                    return code, json.dumps(payload, indent=2), ""
            self.fragments.append(yaml.safe_load(fragment.read_text()))
            self.added.append(row(name, rig=args[2], pod=args[3]))
            if self.add_response is not None:
                return self.add_response[0], json.dumps(self.add_response[1]), ""
            return 0, json.dumps({"ok": True}), ""
        if args[0] == "tmux":
            return 0, f"{self.tmux_pid}\n", ""
        if args[:3] == ["rig", "policy", "apply"]:
            return 0, "ok\n", ""
        if args[:2] == ["rig", "seat"]:
            if args[2] == "launch":
                for record in self.rows:
                    if record["canonicalSessionName"] == args[3]:
                        record.update(
                            sessionStatus="running",
                            intentionallyStopped=False,
                            tmuxServerArgs=["-S", "/tmp/tmux-test"],
                        )
            return 0, "ok\n", ""
        raise AssertionError(f"unexpected command: {args}")


def run(world, tmp_path, mode="apply", processes=None):
    output = io.StringIO()

    def default_processes(_):
        tree = copy.deepcopy(
            process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
                "processes"
            ]
        )
        if not any(c[:3] == ["rig", "seat", "launch"] for c in world.calls):
            tree[1]["cmdline"] = [
                v for v in tree[1]["cmdline"] if v not in ("--permission-mode", "auto")
            ]
        return tree

    ps = processes or default_processes
    result = converge.run_mode(mode, world, Path("/repo"), tmp_path, ps, output)
    assert result is not None, "stub returned no exit code"
    return result, output.getvalue(), world.calls


def state_calls(calls):
    return [
        c
        for c in calls
        if c[:2] in (["rig", "add"], ["rig", "policy"], ["rig", "seat"])
    ]


def test_02_add_sequence_and_marker_removed(tmp_path):
    world = World()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    actions = state_calls(calls)
    assert actions[0][:4] == ["rig", "add", "workflow-engine", "work-system"]
    assert actions[0][5:] == ["--rig-root", "/repo/rigs", "--json"]
    assert actions[1:] == [
        [
            "rig",
            "policy",
            "apply",
            "auto",
            "--seat",
            "work-system-builder@workflow-engine",
            "--operator",
            "main-lead@hq",
            "--reason",
            "rig-converge: declared posture",
        ],
        [
            "rig",
            "seat",
            "stop",
            "work-system-builder@workflow-engine",
            "--reason",
            "rig-converge: declared posture",
        ],
        [
            "rig",
            "seat",
            "launch",
            "work-system-builder@workflow-engine",
            "--fresh",
            "--reason",
            "rig-converge: declared posture",
        ],
    ]
    assert [c for c in calls if c[:3] == ["rig", "config", "get"]] == [
        ["rig", "config", "get", "agents.operator_session"]
    ]
    assert [
        c
        for c in calls
        if c[0] == "tmux" and "work-system-builder@workflow-engine" in c
    ] == [
        [
            "tmux",
            "-S",
            "/tmp/tmux-test",
            "list-panes",
            "-t",
            "work-system-builder@workflow-engine",
            "-F",
            "#{pane_pid}",
        ]
    ]
    assert world.fragments == [member()]
    assert not list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))
    assert "posture repaired: work-system-builder@workflow-engine" in output


def test_01_plan_mode_reports_add_and_changes_nothing(tmp_path):
    world = World()
    code, output, calls = run(world, tmp_path, mode="plan")
    assert code == 1
    assert "add: work-system-builder@workflow-engine" in output
    assert state_calls(calls) == []
    assert not list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))
    assert calls[:5] == [
        ["git", "-C", "/repo", "fetch", "origin", "main"],
        ["git", "-C", "/repo", "ls-tree", "-r", "--name-only", "origin/main", "rigs"],
        ["git", "-C", "/repo", "show", "origin/main:rigs/workflow-engine.yaml"],
        ["rig", "ps", "--nodes", "-A", "--full", "--json"],
        ["rig", "ps", "--nodes", "-A", "--json"],
    ]


def test_03_plan_mode_steady_state_exits_zero(tmp_path):
    world = World(files=declared([member("owner")]))
    code, output, calls = run(world, tmp_path, mode="plan")
    assert code == 0
    assert state_calls(calls) == []


@pytest.mark.parametrize(
    ("case", "files", "rows", "reported"),
    [
        (
            "5: stopped pod",
            declared([member("owner"), member(), member("reviewer")]),
            [
                row(
                    intentionallyStopped=True,
                    sessionStatus="exited",
                    tmuxServerArgs=None,
                )
            ],
            "pod stopped: 2 declared seats not added",
        ),
        (
            "8: runtime drift",
            {
                **declared([member("owner"), member("builder", runtime="codex")]),
                "rigs/claude-rules/builder.json": '{"deny": []}',
            },
            [row(), row("builder")],
            "rig seat set-runtime work-system-builder@workflow-engine codex",
        ),
        (
            "9 and 21: extra seat beside a kernel seat",
            declared([member("owner")]),
            [row(), row("extra"), row("lead", rig="kernel", pod="advisor")],
            "recorded seat not declared",
        ),
    ],
)
def test_report_only_states_exit_zero_in_plan_mode(
    tmp_path, case, files, rows, reported
):
    good = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
        "processes"
    ]
    world = World(files=files, rows=rows)
    code, output, calls = run(world, tmp_path, mode="plan", processes=lambda _: good)
    assert code == 0, case
    assert reported in output
    assert "kernel" not in output
    assert state_calls(calls) == []


def test_03_second_apply_makes_no_mutation(tmp_path):
    world = World()
    assert run(world, tmp_path)[0] == 0
    world.calls.clear()
    assert run(world, tmp_path)[0] == 0
    assert state_calls(world.calls) == []


def test_06_07_apply_never_expands_or_starts_a_rig(tmp_path):
    world = World(files=declared([member("owner")]), rows=[row(pod="another")])
    code, output, calls = run(world, tmp_path)
    assert (code, state_calls(calls)) == (0, [])
    world = World(rows=[])
    code, output, calls = run(world, tmp_path)
    assert (code, state_calls(calls)) == (0, [])


def test_10_nonrepo_add_skipped_and_other_add_runs(tmp_path):
    world = World(
        files=declared([member("owner"), member(cwd="/bad"), member("reviewer")]),
        repo_ok={"/bad": False},
    )
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "seat folder is not a repository" in output
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 1


def test_11_four_working_seats_do_not_defer_two_adds(tmp_path):
    world = World(
        files=declared([member("owner"), member(), member("reviewer")]),
        rows=[row()] + [row(str(i), rig="services", pod="security") for i in range(4)],
    )
    world.activity = "working"
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 2
    assert (
        len(
            [
                c
                for c in calls
                if c[:3] == ["rig", "ps", "--nodes"] and "--full" not in c
            ]
        )
        == 1
    )
    assert "deferred" not in output


def test_13_failed_add_keeps_other_adds_moving(tmp_path):
    world = World(
        files=declared([member("owner"), member(), member("reviewer")]), add_ok=False
    )
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert (
        "add failed: work-system-builder@workflow-engine: Member "
        '"work-system.builder" already exists in rig "workflow-engine". Pick a '
        "different member id, or remove the existing seat first.\n"
    ) in output
    assert (
        "add failed: work-system-reviewer@workflow-engine: Member "
        '"work-system.reviewer" already exists in rig "workflow-engine". Pick a '
        "different member id, or remove the existing seat first.\n"
    ) in output
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 2
    assert all(c[:2] != ["rig", "seat"] for c in calls)
    assert not list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        # routes/rigs.js line 683: a validation refusal carries errors, not message.
        (
            {
                "ok": False,
                "code": "validation_failed",
                "errors": ["edges: must be an array of { from, to, kind }", "id: bad"],
            },
            "edges: must be an array of { from, to, kind }; id: bad",
        ),
        # routes/rigs.js line 673: a body refusal carries error as a string, no ok.
        (
            {
                "error": "member is required (a member fragment with id, runtime, agent_ref)"
            },
            "member is required (a member fragment with id, runtime, agent_ref)",
        ),
    ],
)
def test_13_each_openrig_refusal_shape_reports_its_message(tmp_path, payload, message):
    world = World(
        files=declared([member("owner"), member(), member("reviewer")]),
        add_response=(1, payload),
    )
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert f"add failed: work-system-builder@workflow-engine: {message}\n" in output
    assert f"add failed: work-system-reviewer@workflow-engine: {message}\n" in output
    assert all(c[:2] != ["rig", "seat"] for c in calls)
    assert not list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))


@pytest.mark.parametrize("printed", ["null", "[]", '"refused"'])
def test_13_add_printing_json_that_is_not_an_object_is_a_failed_add(tmp_path, printed):
    world = World(
        files=declared([member("owner"), member(), member("reviewer")]),
        add_response=(1, printed),
    )
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert f"add failed: work-system-builder@workflow-engine: {printed}\n" in output
    assert f"add failed: work-system-reviewer@workflow-engine: {printed}\n" in output
    assert all(c[:2] != ["rig", "seat"] for c in calls)
    assert not list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))


def test_add_recorded_but_not_launched_keeps_marker_and_runs_sequence(tmp_path):
    # add.js lines 117-122: ok true with a node that didn't launch still exits 1.
    # The member is recorded, so it is not a failed add: its marker stays and
    # the posture sequence's fresh launch starts it.
    payload = {
        "ok": True,
        "result": {
            "podNamespace": "work-system",
            "node": {
                "logicalId": "work-system.builder",
                "status": "failed",
                "error": "launch failed",
            },
        },
    }
    world = World(add_response=(1, payload))
    code, output, calls = run(world, tmp_path)
    assert "add failed" not in output
    assert [c[2] for c in state_calls(calls) if c[:2] != ["rig", "add"]] == [
        "apply",
        "stop",
        "launch",
    ]
    assert "posture repaired: work-system-builder@workflow-engine" in output
    assert code == 0


def test_14_concurrent_apply_adds_missing_seat_once(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    world = World()
    original = world.__call__

    def blocking_runner(args):
        if list(args)[:2] == ["rig", "add"]:
            entered.set()
            assert release.wait(5)
        return original(args)

    results = []

    def one_run():
        output = io.StringIO()
        result = converge.run_mode(
            "apply",
            blocking_runner,
            Path("/repo"),
            tmp_path,
            lambda _: process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
                "processes"
            ],
            output,
        )
        results.append(result)

    first = threading.Thread(target=one_run)
    second = threading.Thread(target=one_run)
    first.start()
    assert entered.wait(5)
    second.start()
    release.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    assert results == [0, 0]
    assert len([c for c in world.calls if c[:2] == ["rig", "add"]]) == 1


@pytest.mark.parametrize("stopped", [False, True])
def test_16_18_resume_marked_seat_sequence(tmp_path, stopped):
    seat = row(
        "builder",
        intentionallyStopped=stopped,
        sessionStatus="exited" if stopped else "running",
        tmuxServerArgs=None if stopped else ["-S", "/tmp/tmux-test"],
    )
    world = World(rows=[row(), seat])
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert [c[2] for c in state_calls(calls)] == (
        ["apply", "launch"] if stopped else ["apply", "stop", "launch"]
    )
    assert not list(pending.iterdir())


def test_19_unreadable_file_does_not_block_other_files(tmp_path):
    world = World()
    world.files["rigs/broken.yaml"] = "[bad"
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "team file unreadable: rigs/broken.yaml" in output
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 1


def test_20_fetch_failure_applies_nothing(tmp_path):
    world = World(fetch_ok=False)
    code, output, calls = run(world, tmp_path)
    assert (code, output.strip()) == (1, "fetch failed: network failed")
    assert len(calls) == 1


def test_23_codex_marker_reported_without_repair(tmp_path):
    seat = row("builder", runtime="codex")
    world = World(
        files=declared(
            [member("builder", runtime="codex", codex_permissions={"mode": "seat"})]
        ),
        rows=[seat],
    )
    world.tmux_pid = 3059106
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()

    def missing_posture(_):
        tree = copy.deepcopy(
            process_snapshot()["seats"]["openrig-team-builder@workflow-engine"][
                "processes"
            ]
        )
        args = tree[2]["cmdline"]
        index = args.index('default_permissions="openrig-seat"')
        del args[index - 1 : index + 1]
        return tree

    code, output, calls = run(world, tmp_path, processes=missing_posture)
    assert code == 1
    assert "posture" in output
    assert state_calls(calls) == []
    assert (pending / seat["canonicalSessionName"]).exists()


def test_codex_process_with_both_declared_flags_has_no_posture_entry(tmp_path):
    seat = row("builder", runtime="codex")
    world = World(
        files=declared(
            [member("builder", runtime="codex", codex_permissions={"mode": "seat"})]
        ),
        rows=[seat],
    )
    world.tmux_pid = 3059106
    tree = process_snapshot()["seats"]["openrig-team-builder@workflow-engine"][
        "processes"
    ]
    code, output, calls = run(world, tmp_path, mode="plan", processes=lambda _: tree)
    assert (code, output) == (0, "")
    assert state_calls(calls) == []


def test_codex_without_permissions_has_no_posture_requirement(tmp_path):
    seat = row("builder", runtime="codex")
    world = World(files=declared([member("builder", runtime="codex")]), rows=[seat])
    world.tmux_pid = 3059106
    code, output, calls = run(world, tmp_path, mode="plan", processes=lambda _: [])
    assert (code, output) == (0, "")
    assert state_calls(calls) == []


def test_24_missing_operator_blocks_marked_sequence(tmp_path):
    seat = row("builder")
    world = World(rows=[row(), seat], operator_ok=False)
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "operator address unknown" in output
    assert state_calls(calls) == []


def test_28_working_marked_seat_deferred(tmp_path):
    seat = row("builder")
    world = World(rows=[row(), seat])
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()
    world.activity = "working"
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "deferred" in output
    assert state_calls(calls) == []


def test_31_post_add_read_uses_new_terminal(tmp_path):
    world = World()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert (
        len([c for c in calls if c[:3] == ["rig", "ps", "--nodes"] and "--full" in c])
        == 2
    )
    assert any(
        c[0] == "tmux"
        and "work-system-builder@workflow-engine" in c
        and c[-2:] == ["-F", "#{pane_pid}"]
        for c in calls
    )


@pytest.mark.parametrize(
    "after_row,after_tmux", [(False, True), (True, False), (True, "absent")]
)
def test_32_missing_post_add_terminal_keeps_marker(tmp_path, after_row, after_tmux):
    world = World(after_row=after_row, after_tmux=after_tmux)
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert (
        "posture check failed: work-system-builder@workflow-engine: seat process not found\n"
        in output
    )
    assert not any(
        c[0] == "tmux" and "work-system-builder@workflow-engine" in c for c in calls
    )
    assert list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))


def test_08_timer_runs_apply_after_boot_and_every_fifteen_minutes():
    root = Path(__file__).resolve().parents[1]
    if root.name == "mutants":
        root = root.parent
    assert (root / "systemd/rig-converge.service").exists()
    assert (root / "systemd/rig-converge.timer").exists()
    service = (root / "systemd/rig-converge.service").read_text()
    timer = (root / "systemd/rig-converge.timer").read_text()
    assert "Type=oneshot" in service
    assert "ExecStart=%h/.local/bin/rig-converge apply" in service
    assert "OnBootSec=2min" in timer
    assert "OnUnitActiveSec=15min" in timer
    assert "Persistent=true" in timer


def test_compact_row_missing_activity_is_rejected():
    with pytest.raises(ValueError, match="activity"):
        plan(
            compact_rows=[{"canonicalSessionName": "work-system-owner@workflow-engine"}]
        )


def test_agent_ref_and_model_drift_are_reported():
    seat = row("builder", agentRef="local:wrong", model="old")
    result = plan(files=declared([member("builder", model="new")]), rows=[seat])
    assert result[0]["kind"] == "drift"
    assert result[0]["message"] == (
        "remove-and-add work-system-builder@workflow-engine for agent ref local:../agents/builder; "
        "model differs for work-system-builder@workflow-engine"
    )


def test_no_agent_under_pane_is_reported():
    tree = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
        "processes"
    ]
    with pytest.raises(ValueError) as error:
        converge.find_seat_process(tree[0]["pid"], tree[:1], "claude-code")
    assert str(error.value) == "seat process not found"


def test_proc_reader_uses_stat_parent_exe_and_cmdline(tmp_path):
    source = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
        "processes"
    ]
    (tmp_path / "not-a-pid").mkdir()
    for item in source:
        folder = tmp_path / str(item["pid"])
        folder.mkdir()
        (folder / "stat").write_text(item["stat"])
        (folder / "comm").write_text(item["comm"] + "\n")
        (folder / "cmdline").write_bytes(("\0".join(item["cmdline"]) + "\0").encode())
        (folder / "exe").symlink_to(item["exe"])
    broken = tmp_path / "999999"
    broken.mkdir()
    found = converge.read_processes(tmp_path)
    assert sorted(
        (p["pid"], p["ppid"], p["exe"], p["cmdline"]) for p in found
    ) == sorted((p["pid"], p["ppid"], p["exe"], p["cmdline"]) for p in source)
    assert {p["pid"]: p["comm"] for p in found} == {p["pid"]: p["comm"] for p in source}


def test_proc_reader_skips_nonnumeric_before_real_process(tmp_path, monkeypatch):
    source = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
        "processes"
    ][0]
    ignored = tmp_path / "not-a-pid"
    ignored.mkdir()
    folder = tmp_path / str(source["pid"])
    folder.mkdir()
    (folder / "stat").write_text(source["stat"].replace("(bash)", "(ba)sh)"))
    (folder / "comm").write_text(source["comm"])
    (folder / "cmdline").write_bytes(b"invalid-\xff\0")
    (folder / "exe").symlink_to(source["exe"])
    original = Path.iterdir
    monkeypatch.setattr(
        Path,
        "iterdir",
        lambda self: iter([ignored, folder]) if self == tmp_path else original(self),
    )
    result = converge.read_processes(tmp_path)
    assert [(p["pid"], p["ppid"], p["cmdline"]) for p in result] == [
        (source["pid"], source["ppid"], ["invalid-�"])
    ]


@pytest.mark.parametrize(
    "bad,reason",
    [
        (None, "missing name or pods"),
        ({"pods": []}, "missing name or pods"),
        ({"name": "x", "pods": [{}]}, "pod missing id or members"),
        ({"name": "x", "pods": [{"id": "p"}]}, "pod missing id or members"),
        ({"name": "x", "pods": [{"members": []}]}, "pod missing id or members"),
        ({"name": "x", "pods": [{"id": "p", "members": [{}]}]}, "member missing id"),
        (
            {"name": "x", "pods": [{"id": "p", "members": [{"id": "m"}]}]},
            "member missing runtime",
        ),
        (
            {
                "name": "x",
                "pods": [{"id": "p", "members": [{"id": "m", "runtime": "codex"}]}],
            },
            "member missing agent_ref",
        ),
    ],
)
def test_unreadable_team_shapes_are_named(bad, reason):
    with pytest.raises(ValueError) as error:
        converge._validate_team(bad)
    assert str(error.value) == reason


class FaultWorld(World):
    def __init__(self, fault_prefix, fault_result, **kwargs):
        super().__init__(**kwargs)
        self.fault_prefix = fault_prefix
        self.fault_result = fault_result
        self.fault_occurrence = 1
        self.seen_fault = 0

    def __call__(self, args):
        args = list(map(str, args))
        if args[: len(self.fault_prefix)] == self.fault_prefix:
            self.seen_fault += 1
            if self.seen_fault == self.fault_occurrence:
                self.calls.append(args)
                return self.fault_result
        return super().__call__(args)


@pytest.mark.parametrize(
    "prefix,result,message",
    [
        (
            ["git", "-C", "/repo", "ls-tree"],
            (1, "", "list failed"),
            "team file unreadable: rigs: list failed",
        ),
        (
            ["git", "-C", "/repo", "show"],
            (1, "", "show failed"),
            "team file unreadable: rigs/workflow-engine.yaml: show failed",
        ),
        (
            ["rig", "ps", "--nodes", "-A", "--full"],
            (1, "", "daemon failed"),
            "rig ps full failed: daemon failed",
        ),
        (
            ["rig", "ps", "--nodes", "-A", "--json"],
            (1, "", "daemon failed"),
            "rig ps compact failed: daemon failed",
        ),
        (
            ["rig", "ps", "--nodes", "-A", "--full"],
            (0, "{}", ""),
            "running state unreadable: rig ps payload must be a list",
        ),
    ],
)
def test_command_read_failures_exit_before_mutation(tmp_path, prefix, result, message):
    world = FaultWorld(prefix, result)
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert output == message + "\n"
    assert state_calls(calls) == []


def test_posture_drift_when_tmux_pane_is_missing(tmp_path):
    world = FaultWorld(
        ["tmux"], (1, "", "pane missing"), files=declared([member("owner")])
    )
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert "posture drift: work-system-owner@workflow-engine" in output
    assert state_calls(calls) == []


def test_bad_pane_pid_is_process_not_found(tmp_path):
    world = FaultWorld(
        ["tmux"], (0, "not-a-pid", ""), files=declared([member("owner")])
    )
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert "posture drift: work-system-owner@workflow-engine" in output


def test_add_non_json_error_removes_marker(tmp_path):
    world = FaultWorld(["rig", "add"], (1, "not-json", "add command failed"))
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "add command failed" in output
    assert not list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))


def test_add_without_declared_posture_needs_no_sequence(tmp_path):
    world = World(
        files=declared([member("owner"), member(permission_policy="builtin:default")])
    )
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert [c[:2] for c in state_calls(calls)] == [["rig", "add"]]
    assert not list((tmp_path / ".openrig/state/rig-converge/pending").glob("*"))


@pytest.mark.parametrize("step", ["apply", "stop", "launch"])
def test_failed_posture_step_keeps_marker(tmp_path, step):
    prefix = ["rig", "policy" if step == "apply" else "seat", step]
    world = FaultWorld(prefix, (1, "", "step failed"))
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert (
        "posture step failed: work-system-builder@workflow-engine: step failed"
        in output
    )
    assert (
        tmp_path
        / ".openrig/state/rig-converge/pending/work-system-builder@workflow-engine"
    ).exists()


def test_post_launch_ps_failure_keeps_marker(tmp_path):
    world = FaultWorld(
        ["rig", "ps", "--nodes", "-A", "--full"], (1, "", "after launch failed")
    )
    world.fault_occurrence = 2
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "after launch failed" in output
    assert (
        tmp_path
        / ".openrig/state/rig-converge/pending/work-system-builder@workflow-engine"
    ).exists()


def test_run_log_records_plan_commands_and_exit(tmp_path):
    world = World()
    code, output, calls = run(world, tmp_path, mode="plan")
    log = (tmp_path / ".openrig/logs/rig-converge.log").read_text()
    assert "add: work-system-builder@workflow-engine" in log
    assert "command: ['git', '-C', '/repo', 'fetch', 'origin', 'main'] => 0" in log
    assert (
        "command: ['git', '-C', '/repo', 'ls-tree', '-r', '--name-only', 'origin/main', 'rigs'] => 0: rigs/workflow-engine.yaml\n"
        in log
    )
    assert (
        "add: work-system-builder@workflow-engine: rig add workflow-engine work-system <fragment>\n"
        in log
    )
    assert log.endswith("exit: 1\n")


def test_process_walk_handles_a_broken_parent_cycle():
    ps = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"]["processes"]
    cycle = dict(ps[0], pid=999991, ppid=ps[0]["pid"])
    back = dict(ps[0], pid=ps[0]["pid"], ppid=999991)
    agent = dict(ps[1], ppid=999991)
    with ends_within(1):
        found = converge.find_seat_process(
            ps[0]["pid"], [cycle, back, agent], "claude-code"
        )
    assert found["pid"] == ps[1]["pid"]


def test_default_runner_returns_command_status_and_output(monkeypatch):
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=3, stdout="out", stderr="err")

    monkeypatch.setattr(converge.subprocess, "run", fake_run)
    assert converge.default_runner(["x"]) == (3, "out", "err")
    assert calls == [(["x"], {"text": True, "capture_output": True, "check": False})]


def test_git_tree_listing_ignores_non_team_paths(tmp_path):
    world = World(files=declared([member("owner")]))
    world.files["rigs/subdir/not-a-team.yaml"] = {"name": "wrong", "pods": []}
    world.files["rigs/other.yml"] = {"name": "wrong", "pods": []}
    code, output, calls = run(world, tmp_path, mode="plan")
    assert code == 0
    assert [c[-1] for c in calls if c[:4] == ["git", "-C", "/repo", "show"]] == [
        "origin/main:rigs/workflow-engine.yaml"
    ]


def test_invalid_tmux_server_args_fail_loudly(tmp_path):
    world = World(files=declared([member("owner")]), rows=[row(tmuxServerArgs="bad")])
    code, output, calls = run(world, tmp_path, mode="plan")
    assert code == 1
    assert "running state unreadable: tmuxServerArgs" in output
    assert state_calls(calls) == []


def test_post_launch_malformed_json_keeps_marker(tmp_path):
    world = FaultWorld(["rig", "ps", "--nodes", "-A", "--full"], (0, "broken-json", ""))
    world.fault_occurrence = 2
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "posture check failed: work-system-builder@workflow-engine" in output
    assert (
        tmp_path
        / ".openrig/state/rig-converge/pending/work-system-builder@workflow-engine"
    ).exists()


def test_main_reenters_dev_like_rig_tiles(monkeypatch):
    calls = []
    reads = []

    def container_read(path):
        reads.append(str(path))
        return 'name="host"'

    monkeypatch.setattr(
        converge.Path,
        "read_text",
        container_read,
    )
    monkeypatch.setattr(
        converge.subprocess,
        "run",
        lambda args, **kw: calls.append((args, kw)) or SimpleNamespace(returncode=3),
    )
    monkeypatch.setenv("PATH", "/usr/bin")
    assert converge.main(["plan"]) == 3
    assert reads == ["/run/.containerenv"]
    assert calls == [
        (
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                "env",
                "PATH=/usr/bin",
                str(Path(converge.__file__).resolve()),
                "plan",
            ],
            {"check": False},
        )
    ]


def test_apply_clears_marker_if_process_already_has_declared_posture(tmp_path):
    builder = row("builder")
    world = World(rows=[row(), builder])
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / builder["canonicalSessionName"]).touch()
    tree = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
        "processes"
    ]
    code, output, calls = run(world, tmp_path, processes=lambda _: tree)
    assert code == 0
    assert not (pending / builder["canonicalSessionName"]).exists()
    assert state_calls(calls) == []


def test_main_runs_inside_dev(monkeypatch):
    monkeypatch.setattr(converge.Path, "read_text", lambda self: 'name="dev"')
    monkeypatch.setattr(converge, "read_processes", lambda: ["recorded-process"])
    received = []

    def fake_mode(*args):
        received.append(args)
        return 7

    monkeypatch.setattr(converge, "run_mode", fake_mode)
    assert converge.main(["apply"]) == 7
    assert len(received) == 1
    mode, runner, repo, home, processes, output = received[0]
    assert (mode, runner, repo, home, output) == (
        "apply",
        converge.default_runner,
        Path.home() / "Documents/workflow-engine",
        Path.home(),
        sys.stdout,
    )
    assert callable(processes)
    assert processes(42) == ["recorded-process"]


def test_main_rejects_invalid_mode_before_commands(capsys):
    with pytest.raises(SystemExit) as error:
        converge.main(["no-such-mode"])
    assert error.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_main_help_names_the_program_purpose(capsys):
    with pytest.raises(SystemExit) as error:
        converge.main(["--help"])
    assert error.value.code == 0
    assert "Converge merged OpenRig team declarations" in capsys.readouterr().out


def test_script_entry_returns_host_reentry_status(monkeypatch):
    path = Path(converge.__file__).resolve()
    original = Path.read_text

    def host_only(self, *args, **kwargs):
        if str(self) == "/run/.containerenv":
            raise OSError("not in a container")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", host_only)
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=4)

    monkeypatch.setattr(converge.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", [str(path), "plan"])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(path), run_name="__main__")
    assert result.value.code == 4
    assert calls == [
        (
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                "env",
                f"PATH={os.environ['PATH']}",
                str(path),
                "plan",
            ],
            {"check": False},
        )
    ]


def test_unstarted_rig_does_not_hide_another_rigs_add():
    sleeping = declared([member("owner")], rig="sleeping")["rigs/workflow-engine.yaml"]
    files = {"rigs/sleeping.yaml": sleeping, **declared()}
    result = plan(files=files, rows=[row()])
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("rig-not-running", "sleeping"),
        ("add", "work-system-builder@workflow-engine"),
    ]


def test_runtime_drift_on_first_member_does_not_hide_second_member():
    first = row("builder", runtime="codex")
    result = plan(files=declared([member("builder"), member("reviewer")]), rows=[first])
    assert [(e["kind"], e["seat"]) for e in result] == [
        ("drift", "work-system-builder@workflow-engine"),
        ("add", "work-system-reviewer@workflow-engine"),
    ]


def test_posture_reports_exact_operator_sequence():
    seat = row("builder")
    result = plan(
        files=declared([member("builder")]), rows=[seat], checker=lambda _: (False, "")
    )
    assert result[0]["message"] == (
        "rig policy apply auto --seat work-system-builder@workflow-engine --reason 'rig-converge: declared posture'; "
        "rig seat stop work-system-builder@workflow-engine --reason 'rig-converge: declared posture'; "
        "rig launch workflow-engine work-system.builder"
    )


def test_marked_posture_report_uses_seat_in_commands():
    seat = row("builder")
    result = plan(
        files=declared([member("builder")]),
        rows=[seat],
        markers=[seat["canonicalSessionName"]],
        checker=lambda _: (False, ""),
    )
    assert result[0]["kind"] == "posture"
    assert (
        "rig policy apply auto --seat work-system-builder@workflow-engine"
        in result[0]["message"]
    )


def test_merged_files_after_an_ignored_tree_path_are_still_read(tmp_path):
    world = World(
        files={"rigs/subdir/ignored.yaml": {"name": "wrong", "pods": []}, **declared()}
    )
    code, output, calls = run(world, tmp_path, mode="plan")
    assert code == 1
    assert [c[-1] for c in calls if c[:4] == ["git", "-C", "/repo", "show"]] == [
        "origin/main:rigs/workflow-engine.yaml"
    ]


def test_missing_cwd_is_not_treated_as_repository(tmp_path):
    world = World(
        files=declared([member("owner"), member(cwd=None)]), repo_ok={"": False}
    )
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert (
        "seat folder is not a repository: work-system-builder@workflow-engine\n"
        in output
    )
    assert [c for c in calls if c[:4] == ["git", "-C", "", "rev-parse"]] == [
        ["git", "-C", "", "rev-parse", "--is-inside-work-tree"]
    ]
    assert state_calls(calls) == []


def test_git_repo_probe_stdout_false_skips_add(tmp_path):
    world = FaultWorld(["git", "-C", "/repo", "rev-parse"], (0, "false\n", ""))
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "seat folder is not a repository" in output
    assert state_calls(calls) == []


def test_empty_operator_address_blocks_posture(tmp_path):
    world = FaultWorld(["rig", "config", "get"], (0, "\n", ""))
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "operator address unknown: work-system-builder@workflow-engine" in output
    assert [c[:3] for c in state_calls(calls)] == [["rig", "add", "workflow-engine"]]


def test_ambiguous_process_keeps_marker_and_names_ambiguity(tmp_path):
    owner_tree = process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
        "processes"
    ]
    twin = dict(owner_tree[1], pid=999998)
    world = World()
    code, output, calls = run(world, tmp_path, processes=lambda _: owner_tree + [twin])
    assert code == 1
    assert (
        "posture check failed: work-system-builder@workflow-engine: several seat processes\n"
        in output
    )
    assert (
        tmp_path
        / ".openrig/state/rig-converge/pending/work-system-builder@workflow-engine"
    ).exists()


def test_unmarked_floor_process_reports_exact_posture_drift(tmp_path):
    world = World(files=declared([member("owner")]))
    code, output, calls = run(world, tmp_path, mode="plan")
    assert code == 0
    assert output == (
        "posture drift: work-system-owner@workflow-engine: "
        "rig policy apply auto --seat work-system-owner@workflow-engine --reason 'rig-converge: declared posture'; "
        "rig seat stop work-system-owner@workflow-engine --reason 'rig-converge: declared posture'; "
        "rig launch workflow-engine work-system.owner\n"
    )


def test_first_add_without_posture_does_not_hide_next_add(tmp_path):
    world = World(
        files=declared(
            [
                member("owner"),
                member(permission_policy="builtin:default"),
                member("reviewer"),
            ]
        )
    )
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 2
    assert any(
        c[:3] == ["rig", "policy", "apply"]
        and "work-system-reviewer@workflow-engine" in c
        for c in calls
    )


def test_failed_first_posture_step_does_not_hide_second_add(tmp_path):
    world = FaultWorld(
        ["rig", "policy", "apply"],
        (1, "", "permission failed"),
        files=declared([member("owner"), member(), member("reviewer")]),
    )
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 2
    assert "posture repaired: work-system-reviewer@workflow-engine" in output


def test_operator_failure_reports_each_marked_seat(tmp_path):
    builder, reviewer = row("builder"), row("reviewer")
    world = World(
        files=declared([member("owner"), member(), member("reviewer")]),
        rows=[row(), builder, reviewer],
        operator_ok=False,
    )
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / builder["canonicalSessionName"]).touch()
    (pending / reviewer["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "operator address unknown: work-system-builder@workflow-engine" in output
    assert "operator address unknown: work-system-reviewer@workflow-engine" in output
    assert state_calls(calls) == []


@pytest.mark.parametrize("server_args", ["null", "absent"])
def test_stopped_marked_seat_reports_missing_process_before_relaunch(
    tmp_path, server_args
):
    seat = row(
        "builder",
        sessionStatus="exited",
        intentionallyStopped=True,
        tmuxServerArgs=None,
    )
    if server_args == "absent":
        del seat["tmuxServerArgs"]
    world = World(rows=[row(), seat])
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert (
        "posture: work-system-builder@workflow-engine: seat process not found\n"
        in output
    )


def test_marked_pane_failure_reports_missing_process(tmp_path):
    seat = row("builder")
    world = FaultWorld(["tmux"], (1, "", "pane missing"), rows=[row(), seat])
    world.fault_occurrence = 2
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert (
        "posture: work-system-builder@workflow-engine: seat process not found\n"
        in output
    )


def test_marked_bad_pane_pid_reports_missing_process(tmp_path):
    seat = row("builder")
    world = FaultWorld(["tmux"], (0, "bad-pid", ""), rows=[row(), seat])
    world.fault_occurrence = 2
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert (
        "posture: work-system-builder@workflow-engine: seat process not found\n"
        in output
    )


def test_marked_floor_process_reports_missing_posture(tmp_path):
    seat = row("builder")
    world = World(rows=[row(), seat])
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / seat["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert (
        "posture: work-system-builder@workflow-engine: posture missing from seat process\n"
        in output
    )


def test_codex_posture_report_does_not_hide_next_add(tmp_path):
    codex = row("builder", runtime="codex")
    world = World(
        files=declared(
            [
                member("owner"),
                member("builder", runtime="codex", codex_permissions={"mode": "seat"}),
                member("reviewer"),
            ]
        ),
        rows=[row(), codex],
    )
    world.tmux_pid = 3059106
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / codex["canonicalSessionName"]).touch()

    def process_for_pid(pid):
        if pid == 3059106:
            tree = copy.deepcopy(
                process_snapshot()["seats"]["openrig-team-builder@workflow-engine"][
                    "processes"
                ]
            )
            args = tree[2]["cmdline"]
            index = args.index('default_permissions="openrig-seat"')
            del args[index - 1 : index + 1]
            return tree
        return process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
            "processes"
        ]

    code, output, calls = run(world, tmp_path, processes=process_for_pid)
    assert code == 1
    assert (
        "posture: work-system-builder@workflow-engine: Codex posture repair unproven"
        in output
    )
    assert any(c[:4] == ["rig", "add", "workflow-engine", "work-system"] for c in calls)


def test_deferred_marked_seat_does_not_hide_next_add(tmp_path):
    builder = row("builder")
    world = World(
        files=declared([member("owner"), member(), member("reviewer")]),
        rows=[row(), builder],
    )
    world.activity = "working"
    pending = tmp_path / ".openrig/state/rig-converge/pending"
    pending.mkdir(parents=True)
    (pending / builder["canonicalSessionName"]).touch()
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert "posture deferred: work-system-builder@workflow-engine" in output
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 1


def test_post_launch_read_failure_does_not_hide_next_add(tmp_path):
    world = FaultWorld(
        ["rig", "ps", "--nodes", "-A", "--full"],
        (1, "", "read failed"),
        files=declared([member("owner"), member(), member("reviewer")]),
    )
    world.fault_occurrence = 2
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert (
        "seat process not found: work-system-builder@workflow-engine: read failed"
        in output
    )
    assert len([c for c in calls if c[:2] == ["rig", "add"]]) == 2


def test_post_launch_read_uses_full_json_args(tmp_path):
    world = World()
    code, output, calls = run(world, tmp_path)
    assert code == 0
    assert [
        c for c in calls if c[:3] == ["rig", "ps", "--nodes"] and "--full" in c
    ] == [
        ["rig", "ps", "--nodes", "-A", "--full", "--json"],
        ["rig", "ps", "--nodes", "-A", "--full", "--json"],
    ]


def test_malformed_post_launch_json_reports_parse_error(tmp_path):
    world = FaultWorld(["rig", "ps", "--nodes", "-A", "--full"], (0, "broken-json", ""))
    world.fault_occurrence = 2
    code, output, calls = run(world, tmp_path)
    assert code == 1
    assert (
        "posture check failed: work-system-builder@workflow-engine: Expecting value:"
        in output
    )


def test_main_host_path_without_container_file_forwards_sys_argv(monkeypatch):
    calls = []

    def missing_container_file(path):
        assert str(path) == "/run/.containerenv"
        raise OSError("missing")

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(converge.Path, "read_text", missing_container_file)
    monkeypatch.setattr(converge.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["rig-converge", "plan"])
    assert converge.main() == 5
    assert calls == [
        (
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                "env",
                f"PATH={os.environ['PATH']}",
                str(Path(converge.__file__).resolve()),
                "plan",
            ],
            {"check": False},
        )
    ]


SEAT = "work-system-owner@workflow-engine"
BUILDER = "work-system-builder@workflow-engine"
RULES = "rigs/claude-rules/builder.json"
WHY = "'rig-converge: declared posture'"


def posture_line(seat, logical):
    return (
        f"posture drift: {seat}: "
        f"rig policy apply auto --seat {seat} --reason {WHY}; "
        f"rig seat stop {seat} --reason {WHY}; "
        f"rig launch workflow-engine {logical}\n"
    )


def rules_line(seat, logical, missing, shared=False):
    first = (
        ""
        if shared
        else ", after saving the member's claude_permissions as JSON in claude-rules.json"
    )
    path = f"~/Documents/workflow-engine/{RULES}" if shared else "claude-rules.json"
    return (
        f"rules drift: {seat}: missing deny rules: {', '.join(missing)}; "
        f"for openrig-team-owner@workflow-engine to run{first}: "
        f"rig seat set-permissions {seat} --rules {path} --reason {WHY}; "
        f"rig seat stop {seat} --reason {WHY}; "
        f"rig launch workflow-engine {logical}\n"
    )


def claude_processes(mode="auto", *settings):
    def read(_):
        tree = copy.deepcopy(
            process_snapshot()["seats"]["openrig-team-owner@workflow-engine"][
                "processes"
            ]
        )
        line = [tree[1]["cmdline"][0], "--permission-mode", mode]
        for value in settings:
            line += [
                "--settings",
                value if isinstance(value, str) else json.dumps(value),
            ]
        tree[1]["cmdline"] = line
        return tree

    return read


def deny(*rules):
    return {"permissions": {"allow": ["Bash(rig *)"], "deny": list(rules)}}


def plan_mode(tmp_path, files, rows, ps):
    code, output, _ = run(World(files, rows), tmp_path, mode="plan", processes=ps)
    return code, output


def test_a1_member_policy_is_checked_without_a_rig_policy(tmp_path):
    files = declared([member("owner", permission_policy="builtin:auto")], policy=None)
    assert plan_mode(tmp_path, files, [row()], claude_processes("acceptEdits")) == (
        0,
        posture_line(SEAT, "work-system.owner"),
    )


def test_a2_member_policy_is_checked_beside_the_same_rig_policy(tmp_path):
    files = declared([member("owner", permission_policy="builtin:auto")])
    assert plan_mode(tmp_path, files, [row()], claude_processes("acceptEdits")) == (
        0,
        posture_line(SEAT, "work-system.owner"),
    )


def test_a3_guard_another_member_policy_is_not_checked(tmp_path):
    files = declared([member("owner", permission_policy="builtin:default")])
    assert plan_mode(tmp_path, files, [row()], claude_processes("acceptEdits")) == (
        0,
        "",
    )


def test_a4_codex_builder_running_on_claude_is_checked(tmp_path):
    files = {**declared([member(runtime="codex")]), RULES: '{"deny": ["Agent"]}'}
    code, output = plan_mode(
        tmp_path,
        files,
        [row("builder")],
        claude_processes("acceptEdits", deny("Agent")),
    )
    assert (code, output) == (
        0,
        f"drift: {BUILDER}: rig seat set-runtime {BUILDER} codex\n"
        + posture_line(BUILDER, "work-system.builder"),
    )


def test_a5_guard_claude_member_running_on_codex_has_only_its_drift(tmp_path):
    files = declared([member("owner", claude_permissions={"deny": ["Agent"]})])
    code, output = plan_mode(
        tmp_path, files, [row(runtime="codex")], claude_processes("acceptEdits")
    )
    assert (code, output) == (
        0,
        f"drift: {SEAT}: rig seat set-runtime {SEAT} claude-code\n",
    )


def test_b1_missing_declared_rule_is_reported(tmp_path):
    files = declared(
        [
            member(
                "owner", claude_permissions={"deny": ["Workflow", "Agent", "WebFetch"]}
            )
        ]
    )
    assert plan_mode(
        tmp_path, files, [row()], claude_processes("auto", deny("Agent"))
    ) == (
        0,
        rules_line(
            SEAT,
            "work-system.owner",
            ["Workflow", "WebFetch"],
        ),
    )


def test_b2_guard_other_order_and_extra_rules_are_not_reported(tmp_path):
    files = declared(
        [member("owner", claude_permissions={"deny": ["Agent", "WebFetch"]})]
    )
    ps = claude_processes("auto", deny("WebFetch", "Bash(gh *)", "Agent"))
    assert plan_mode(tmp_path, files, [row()], ps) == (0, "")


def test_b3_the_last_settings_argument_counts(tmp_path):
    files = declared([member("owner", claude_permissions={"deny": ["Agent"]})])
    code, output = plan_mode(
        tmp_path,
        files,
        [row()],
        claude_processes("auto", deny("Agent"), deny("WebFetch")),
    )
    assert (
        code == 0 and "rules drift" in output and "missing deny rules: Agent;" in output
    )


def test_b4_codex_builder_on_claude_uses_the_shared_file(tmp_path):
    files = {
        **declared([member(runtime="codex")]),
        RULES: '{"deny": ["Agent", "Bash(git push *)"]}',
    }
    assert plan_mode(tmp_path, files, [row("builder")], claude_processes("auto")) == (
        0,
        f"drift: {BUILDER}: rig seat set-runtime {BUILDER} codex\n"
        + rules_line(
            BUILDER, "work-system.builder", ["Agent", "Bash(git push *)"], shared=True
        ),
    )


def test_b5_an_unreadable_shared_file_is_an_error_and_other_seats_are_still_checked(
    tmp_path,
):
    files = {
        **declared(
            [member(runtime="codex"), member("owner", permission_policy="builtin:auto")]
        ),
        RULES: "not json",
    }
    code, output = plan_mode(
        tmp_path, files, [row("builder"), row()], claude_processes("acceptEdits")
    )
    assert code == 1
    assert output.count(f"rules file unreadable: {RULES}: ") == 1
    assert posture_line(SEAT, "work-system.owner") in output
    assert "rules drift" not in output


def test_b6_guard_the_shared_file_is_not_needed_when_no_builder_is_on_claude(tmp_path):
    files = {**declared([member(runtime="codex")]), RULES: "not json"}
    code, output = plan_mode(
        tmp_path, files, [row("builder", runtime="codex")], claude_processes()
    )
    assert (code, output) == (0, "")


def test_b7_guard_a_stopped_seat_has_no_rules_line(tmp_path):
    files = declared([member("owner", claude_permissions={"deny": ["Agent"]})])
    rows = [row(intentionallyStopped=True, sessionStatus="exited")]
    assert (
        "rules drift"
        not in plan_mode(tmp_path, files, rows, claude_processes("acceptEdits"))[1]
    )


def test_b8_settings_that_are_not_an_object_count_as_no_rules(tmp_path):
    files = declared([member("owner", claude_permissions={"deny": ["Agent"]})])
    output = plan_mode(
        tmp_path, files, [row()], claude_processes("auto", "/some/settings.json")
    )[1]
    assert "missing deny rules: Agent;" in output


@pytest.mark.parametrize("held, missing", [(["Agent"], []), (["WebFetch"], ["Agent"])])
def test_b9_settings_given_as_one_argument_are_read(tmp_path, held, missing):
    files = declared([member("owner", claude_permissions={"deny": ["Agent"]})])

    def ps(_):
        tree = claude_processes("auto")(_)
        tree[1]["cmdline"].append("--settings=" + json.dumps(deny(*held)))
        return tree

    expected = rules_line(SEAT, "work-system.owner", missing) if missing else ""
    # A seat with no rules at all is reported too, so the second input proves the check ran.
    assert plan_mode(tmp_path, files, [row()], ps) == (0, expected)


def test_settings_as_one_argument_keep_equals_signs_inside_a_rule(tmp_path):
    rule = "Bash(NAME=value *)"

    def ps(pid):
        tree = claude_processes("auto")(pid)
        tree[1]["cmdline"].append("--settings=" + json.dumps(deny(rule)))
        return tree

    assert plan_mode(tmp_path, own_rules_files(rule), [row()], ps) == (0, "")


def test_b10_a_seat_with_no_mode_check_still_has_its_rules_checked(tmp_path):
    files = declared(
        [
            member(
                "owner",
                permission_policy="builtin:default",
                claude_permissions={"deny": ["Agent"]},
            )
        ]
    )
    assert plan_mode(tmp_path, files, [row()], claude_processes("acceptEdits")) == (
        0,
        rules_line(SEAT, "work-system.owner", ["Agent"]),
    )


def test_b11_the_mode_line_comes_before_the_rules_line(tmp_path):
    files = declared(
        [
            member(
                "owner",
                permission_policy="builtin:auto",
                claude_permissions={"deny": ["Agent"]},
            )
        ]
    )
    assert plan_mode(tmp_path, files, [row()], claude_processes("acceptEdits")) == (
        0,
        posture_line(SEAT, "work-system.owner")
        + rules_line(SEAT, "work-system.owner", ["Agent"]),
    )


def seed_marker(tmp_path, seat):
    path = tmp_path / ".openrig/state/rig-converge/pending" / seat
    path.parent.mkdir(parents=True)
    path.touch()


def test_c1_the_repair_records_the_lasting_policy(tmp_path):
    seed_marker(tmp_path, SEAT)
    world = World(
        declared([member("owner", permission_policy="builtin:auto")]), [row()]
    )
    _, _, calls = run(world, tmp_path, processes=claude_processes("acceptEdits"))
    why = "rig-converge: declared posture"
    assert [c for c in calls if c[:2] in (["rig", "policy"], ["rig", "seat"])] == [
        [
            "rig",
            "policy",
            "apply",
            "auto",
            "--seat",
            SEAT,
            "--operator",
            "main-lead@hq",
            "--reason",
            why,
        ],
        ["rig", "seat", "stop", SEAT, "--reason", why],
        ["rig", "seat", "launch", SEAT, "--fresh", "--reason", why],
    ]


def test_c2_a_marked_builder_that_moved_is_reported_and_never_relaunched_fresh(
    tmp_path,
):
    seed_marker(tmp_path, BUILDER)
    files = {**declared([member(runtime="codex")]), RULES: '{"deny": []}'}
    _, output, calls = run(
        World(files, [row("builder")]),
        tmp_path,
        processes=claude_processes("acceptEdits"),
    )
    assert posture_line(BUILDER, "work-system.builder") in output
    assert not [c for c in calls if c[:2] in (["rig", "policy"], ["rig", "seat"])]


def test_d1_the_shared_file_covers_every_member_declared_as_codex():
    root = Path(__file__).resolve().parents[1]
    path = root / RULES
    assert path.is_file(), "no shared rules file"
    rules = json.loads(path.read_text())
    assert set(rules) == {"deny"} and rules["deny"]
    assert all(isinstance(r, str) and r for r in rules["deny"])
    assert len(set(rules["deny"])) == len(rules["deny"])
    ids = [
        m["id"]
        for f in (root / "rigs").glob("*.yaml")
        for p in yaml.safe_load(f.read_text())["pods"]
        for m in p["members"]
        if m["runtime"] == "codex"
    ]
    assert ids and set(ids) == {"builder"}


def own_rules_files(*rules):
    return declared([member("owner", claude_permissions={"deny": list(rules)})])


def error_line(seat, cause):
    return f"error: {seat}: rules file unreadable: {RULES}: {cause}"


def test_rules_check_keeps_the_pods_missing_members(tmp_path):
    files = declared(
        [member("owner", claude_permissions={"deny": ["Agent"]}), member()]
    )
    code, output = plan_mode(tmp_path, files, [row()], claude_processes("auto", deny()))
    assert code == 1
    assert f"add: {BUILDER}: " in output
    assert f"rules drift: {SEAT}: " in output


@pytest.mark.parametrize(
    "settings",
    [
        ["--settings"],
        ["--settings", "[1]"],
        ["--settings", '{"permissions": []}'],
        ["--settings", '{"permissions": {"deny": "Agent"}}'],
    ],
)
def test_settings_without_a_deny_list_count_as_no_rules(tmp_path, settings):
    def ps(pid):
        tree = claude_processes("auto")(pid)
        tree[1]["cmdline"] += settings
        return tree

    assert plan_mode(tmp_path, own_rules_files("Agent"), [row()], ps) == (
        0,
        rules_line(SEAT, "work-system.owner", ["Agent"]),
    )


@pytest.mark.parametrize(
    ("shared", "cause"),
    [
        (None, f"fatal: path '{RULES}' does not exist in 'origin/main'"),
        ("[]", "expected an object with a deny list"),
        ('{"deny": "Agent"}', "expected an object with a deny list"),
    ],
)
def test_unusable_shared_list_names_its_cause(tmp_path, shared, cause):
    files = declared([member(runtime="codex")])
    if shared is not None:
        files[RULES] = shared
    code, output = plan_mode(tmp_path, files, [row("builder")], claude_processes())
    assert code == 1
    assert error_line(BUILDER, cause) in output
    assert "rules drift" not in output


def test_unusable_shared_list_is_reported_once_for_two_builders(tmp_path):
    files = {
        **declared([member(runtime="codex"), member("second", runtime="codex")]),
        RULES: "[]",
    }
    rows = [row("builder"), row("second")]
    code, output = plan_mode(tmp_path, files, rows, claude_processes())
    assert code == 1
    assert output.count("rules file unreadable") == 1


def test_unusable_shared_list_does_not_hide_a_missing_seat_on_apply(tmp_path):
    files = {
        **declared(
            [
                member(runtime="codex"),
                member("owner", permission_policy="builtin:default"),
            ]
        ),
        RULES: "[]",
    }
    world = World(files, [row("builder")])
    code, output, calls = run(world, tmp_path, processes=claude_processes("auto"))
    assert code == 1
    assert output.count("rules file unreadable") == 1
    assert f"add: {SEAT}: " in output
    assert [c[:4] for c in calls if c[:2] == ["rig", "add"]] == [
        ["rig", "add", "workflow-engine", "work-system"]
    ]


def test_shared_rules_are_read_from_the_supplied_repository(tmp_path):
    class RepositoryWorld(World):
        def __call__(self, args):
            if args[:2] == ["git", "-C"] and args[3:5] == [
                "show",
                f"origin/main:{RULES}",
            ]:
                if args[2] != "/repo":
                    return 128, "", "rules belong to a different repository"
            return super().__call__(args)

    files = {**declared([member(runtime="codex")]), RULES: '{"deny": ["Agent"]}'}
    world = RepositoryWorld(files, [row("builder")])
    code, output, _ = run(
        world, tmp_path, mode="plan", processes=claude_processes("auto", deny("Agent"))
    )
    assert (code, output) == (
        0,
        f"drift: {BUILDER}: rig seat set-runtime {BUILDER} codex\n",
    )


def test_apply_with_an_unusable_shared_list_exits_one_and_changes_nothing(tmp_path):
    files = {**declared([member(runtime="codex")]), RULES: "[]"}
    code, output, calls = run(
        World(files, [row("builder")]), tmp_path, processes=claude_processes()
    )
    assert code == 1
    assert state_calls(calls) == []


def test_apply_only_reports_missing_rules(tmp_path):
    code, output, calls = run(
        World(own_rules_files("Agent"), [row()]),
        tmp_path,
        processes=claude_processes(),
    )
    assert (code, state_calls(calls)) == (0, [])
    assert output == rules_line(SEAT, "work-system.owner", ["Agent"])


def test_seat_with_no_claude_process_has_no_rules_line_and_needs_no_list(tmp_path):
    files = {**declared([member(runtime="codex")]), RULES: "not json"}
    code, output = plan_mode(tmp_path, files, [row("builder")], lambda _: [])
    assert code == 0
    assert "rules" not in output


def test_marked_builder_on_claude_keeps_its_marker(tmp_path):
    seed_marker(tmp_path, BUILDER)
    files = {**declared([member(runtime="codex")]), RULES: '{"deny": []}'}
    code, output, calls = run(
        World(files, [row("builder")]), tmp_path, processes=claude_processes("auto")
    )
    assert "posture verified" not in output
    assert (tmp_path / ".openrig/state/rig-converge/pending" / BUILDER).exists()


def test_a_deny_value_that_is_not_a_list_declares_no_rules(tmp_path):
    files = declared([member("owner", claude_permissions={"deny": "Agent"})])
    assert plan_mode(tmp_path, files, [row()], claude_processes("auto")) == (0, "")
