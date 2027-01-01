"""The tile reconciler's observable plan and adapter effects."""

from copy import deepcopy
import json
from pathlib import Path
import queue
import runpy
from types import SimpleNamespace

import pytest
import yaml

from tools import rig_tiles


RIG = "tile-test"
RID = "rig-1"
WORKSPACE = "w1"
STARTED = b'{"id":"rig-tiles","result":{"type":"subscription_started"}}\n'
REFUSED = (
    b'{"id":"rig-tiles","error":{"code":"invalid_request",'
    b'"message":"invalid request: unknown variant `pane_exited`"}}\n'
)


@pytest.fixture(autouse=True)
def no_pod_workspaces(monkeypatch, tmp_path):
    # Every test reads a map path of its own, so none sees the real ~/.config file.
    monkeypatch.setenv("RIG_TILES_WORKSPACES", str(tmp_path / "absent-workspaces.toml"))


def seat(role, pod="p", running=True, runtime="claude-code"):
    logical = f"{pod}.{role}"
    return {
        "rigId": RID,
        "rigName": RIG,
        "logicalId": logical,
        "canonicalSessionName": f"{pod}-{role}@{RIG}",
        "runtime": runtime,
        "sessionStatus": "running" if running else "exited",
    }


def source(rows=None, labels=None):
    rows = rows if rows is not None else [seat("owner"), seat("builder")]
    labels = labels if labels is not None else {"p": "P"}
    nodes = [
        {
            "rigId": RID,
            "logicalId": row["logicalId"],
            "podId": f"id-{row['logicalId'].split('.')[0]}",
            "podNamespace": row["logicalId"].split(".")[0],
        }
        for row in rows
    ]
    graph = {
        "nodes": [
            {"type": "podGroup", "data": {"podId": f"id-{pod}", "podLabel": label}}
            for pod, label in labels.items()
        ],
        "edges": [],
    }
    return rows, nodes, graph


def pane(logical, tab="t1", running=True, pane_id=None, reported=True):
    return {
        "pane_id": pane_id or f"pane-{logical}",
        "tab_id": tab,
        "workspace_id": WORKSPACE,
        "label": logical,
        "processes": (
            [
                {
                    "args": [
                        "rig",
                        "terminal",
                        "attach",
                        f"{logical.replace('.', '-')}@{RIG}",
                    ]
                }
            ]
            if running
            else [{"args": ["bash"]}]
        ),
        "shell_pid": 101,
        "foreground_process_group_id": 202 if running else 101,
        "agent": "claude" if running else None,
        "agent_status": "working" if running else "unknown",
        "report_source": "rig-tiles" if reported else None,
    }


def actual(panes=None, tabs=None, workspaces=None):
    return {
        "workspaces": workspaces
        if workspaces is not None
        else [{"workspace_id": WORKSPACE, "label": RIG}],
        "tabs": tabs if tabs is not None else [],
        "panes": panes if panes is not None else [],
        "unrestored": [],
    }


class FakeAdapter:
    def __init__(self, rows=None, nodes=None, graph=None, state=None):
        defaults = source()
        self.rows = deepcopy(rows if rows is not None else defaults[0])
        self.nodes = deepcopy(nodes if nodes is not None else defaults[1])
        self.graph = deepcopy(graph if graph is not None else defaults[2])
        self.state = deepcopy(state if state is not None else actual())
        self.mutations = []
        self.fail_daemon = False

    def read_rig_ps(self):
        if self.fail_daemon:
            raise ConnectionError("127.0.0.1:7433 refused")
        return deepcopy(self.rows)

    def read_rig_nodes(self, rig_id):
        assert rig_id == RID
        return deepcopy(self.nodes)

    def read_rig_graph(self, rig_id):
        assert rig_id == RID
        return deepcopy(self.graph)

    def read_herdr(self):
        return deepcopy(self.state)

    def apply(self, action):
        self.mutations.append(action)
        kind = action["kind"]
        if kind == "create_tab":
            tab_id = f"t{len(self.state['tabs']) + 1}"
            self.state["tabs"].append(
                {"tab_id": tab_id, "workspace_id": WORKSPACE, "label": action["label"]}
            )
            self.state["panes"].append(pane("", tab_id, False, f"root-{tab_id}", False))
            return {"tab_id": tab_id, "pane_id": f"root-{tab_id}"}
        if kind == "split":
            new_id = f"split-{len(self.state['panes']) + 1}"
            self.state["panes"].append(pane("", action["tab_id"], False, new_id, False))
            return {"pane_id": new_id}
        if kind in ("rename_pane", "run", "report", "end_attach"):
            target = next(
                p for p in self.state["panes"] if p["pane_id"] == action["pane_id"]
            )
            if kind == "rename_pane":
                target["label"] = action["label"]
            elif kind == "run":
                target["processes"] = [{"args": action["argv"]}]
                target["agent"] = (
                    "codex"
                    if "HERDR_AGENT=codex" in action["argv"]
                    else "claude"
                    if "HERDR_AGENT=claude" in action["argv"]
                    else None
                )
            elif kind == "end_attach":
                target["processes"] = [{"args": ["bash"]}]
                target["foreground_process_group_id"] = target["shell_pid"]
                target["agent"] = None
                target["report_source"] = None
            else:
                target["report_source"] = "rig-tiles"
        return {}


def run(fake, **kwargs):
    result = rig_tiles.reconcile(fake, **kwargs)
    assert result is not None, "reconcile must return its actions and issues"
    return result


def test_01_builds_two_tiles_in_one_tab():
    fake = FakeAdapter()
    result = run(fake)
    assert [(t["label"], t["seats"]) for t in result["desired"][RID]] == [
        ("P: owner, builder", ["p.owner", "p.builder"])
    ]
    assert [p["label"] for p in fake.state["panes"]] == ["p.owner", "p.builder"]
    assert len([x for x in fake.mutations if x["kind"] == "run"]) == 2


def test_02_second_pass_is_noop():
    fake = FakeAdapter()
    run(fake)
    fake.mutations.clear()
    assert run(fake)["actions"] == []
    assert fake.mutations == []


def test_03_relaunch_repairs_same_pane_without_layout_change():
    fake = FakeAdapter(
        state=actual(
            [pane("p.owner", running=False), pane("p.builder")],
            [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        )
    )
    before = [p["pane_id"] for p in fake.state["panes"]]
    result = run(fake, launched=("p-owner@tile-test",), now=10)
    assert [p["pane_id"] for p in fake.state["panes"]] == before
    assert [a["kind"] for a in result["actions"]] == ["run"]


def test_04_later_reviewer_gets_second_tab():
    rows, nodes, graph = source([seat("owner"), seat("builder"), seat("reviewer")])
    fake = FakeAdapter(rows, nodes, graph)
    run(fake)
    assert [t["label"] for t in fake.state["tabs"]] == [
        "P: owner, builder",
        "P: reviewer",
    ]


def test_05_new_pod_gets_its_own_tab():
    rows, nodes, graph = source(
        [seat("owner"), seat("builder"), seat("owner", "q")], {"p": "P", "q": "Q"}
    )
    fake = FakeAdapter(rows, nodes, graph)
    run(fake)
    assert [t["label"] for t in fake.state["tabs"]] == ["P: owner, builder", "Q: owner"]


def test_06_stopped_seat_is_left_and_reported():
    rows, nodes, graph = source([seat("owner", running=False), seat("builder")])
    fake = FakeAdapter(
        rows,
        nodes,
        graph,
        actual(
            [pane("p.owner", running=False), pane("p.builder")],
            [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        ),
    )
    assert run(fake)["issues"] == [{"seat": "p.owner", "reason": "seat stopped"}]
    assert fake.mutations == []


def test_07_jobs_tabs_are_untouched():
    jobs = [
        pane("p-owner: item run", "jobs", True, "job-1"),
        pane("p-owner: item old", "jobs", False, "job-2"),
    ]
    fake = FakeAdapter(
        state=actual(
            jobs, [{"tab_id": "jobs", "workspace_id": WORKSPACE, "label": "Jobs"}]
        )
    )
    run(fake)
    assert fake.state["panes"][:2] == jobs
    assert not any(a.get("pane_id") in {"job-1", "job-2"} for a in fake.mutations)


def test_08_plain_shell_in_seat_tab_is_reported_and_untouched():
    shell = pane("scratch", "t1", False, "shell-1")
    fake = FakeAdapter(
        state=actual(
            [pane("p.owner"), shell],
            [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        )
    )
    result = run(fake)
    assert shell in fake.state["panes"]
    assert {"pane": "shell-1", "reason": "non-seat pane"} in result["issues"]


def test_09_ambiguous_workspaces_skip_rig():
    fake = FakeAdapter(
        state=actual(
            workspaces=[
                {"workspace_id": "w1", "label": RIG},
                {"workspace_id": "w2", "label": "Tile Test (laptop)"},
            ]
        )
    )
    assert {"rig": RIG, "reason": "two workspaces match"} in run(fake)["issues"]
    assert fake.mutations == []


def test_10_agent_report_has_resume_command():
    fake = FakeAdapter()
    run(fake)
    reports = [x for x in fake.mutations if x["kind"] == "report"]
    assert len(reports) == 2
    assert all(x["argv"][-3:-1] == ["terminal", "attach"] for x in reports)


def test_11_poll_repairs_after_missed_event_and_reconnect_is_noop():
    fake = FakeAdapter(
        state=actual(
            [pane("p.owner", running=False), pane("p.builder")],
            [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        )
    )
    retries = {}
    run(fake, retries=retries, now=0)
    run(fake, retries=retries, now=60)
    assert [x["kind"] for x in fake.mutations] == ["run"]
    fake.mutations.clear()
    assert run(fake, now=61)["actions"] == []


def test_12_two_passes_do_not_duplicate_tiles():
    fake = FakeAdapter()
    run(fake)
    run(fake)
    assert sorted(p["label"] for p in fake.state["panes"]) == ["p.builder", "p.owner"]


def test_13_stopping_owner_does_not_relayout():
    rows, nodes, graph = source(
        [seat("owner", running=False), seat("builder"), seat("reviewer")]
    )
    fake = FakeAdapter(
        rows,
        nodes,
        graph,
        actual(
            [
                pane("p.owner", "t1", False),
                pane("p.builder", "t1"),
                pane("p.reviewer", "t2"),
            ],
            [
                {
                    "tab_id": "t1",
                    "workspace_id": WORKSPACE,
                    "label": "P: owner, builder",
                },
                {"tab_id": "t2", "workspace_id": WORKSPACE, "label": "P: reviewer"},
            ],
        ),
    )
    assert run(fake)["actions"] == []
    assert fake.mutations == []


def test_14_repair_limit_and_launch_reset():
    fake = FakeAdapter(
        state=actual(
            [pane("p.owner", running=False), pane("p.builder")],
            [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        )
    )
    retries = {}
    runs = []
    for instant in (0, 10, 11, 40, 41, 130, 131, 600):
        run(fake, retries=retries, now=instant)
        runs.extend(x for x in fake.mutations if x["kind"] == "run")
        fake.mutations.clear()
        fake.state["panes"][0]["processes"] = [{"args": ["bash"]}]
    assert len(runs) == 3
    assert {"seat": "p.owner", "reason": "attach keeps exiting"} in run(
        fake, retries=retries, now=601
    )["issues"]
    run(fake, retries=retries, now=602, launched=("p-owner@tile-test",))
    assert [x["kind"] for x in fake.mutations] == ["run"]


def test_15_terminal_runtime_has_no_agent_report():
    rows, nodes, graph = source([seat("owner", runtime="terminal")])
    fake = FakeAdapter(rows, nodes, graph)
    run(fake)
    assert [x["argv"] for x in fake.mutations if x["kind"] == "run"] == [
        ["rig", "terminal", "attach", "p-owner@tile-test"]
    ]
    assert not [x for x in fake.mutations if x["kind"] == "report"]


def test_16_no_workspace_skips_rig():
    fake = FakeAdapter(state=actual(workspaces=[]))
    assert {"rig": RIG, "reason": "no workspace"} in run(fake)["issues"]
    assert fake.mutations == []


def test_17_interleaved_pods_keep_first_appearance_order():
    rows, nodes, graph = source(
        [
            seat("manager", "program"),
            seat("reviewer", "p"),
            seat("owner", "q"),
            seat("owner", "p"),
        ],
        {"program": "Program", "p": "OpenRig team", "q": "Q"},
    )
    desired = rig_tiles.desired_state(rows, nodes, graph)
    assert desired is not None, "desired state must include declared pods"
    assert [x["label"] for x in desired[RID]] == [
        "Program: manager",
        "OpenRig team: owner, reviewer",
        "Q: owner",
    ]


def test_18_missing_label_falls_back_and_missing_namespace_fails():
    rows, nodes, graph = source(labels={})
    desired = rig_tiles.desired_state(rows, nodes, graph)
    assert desired is not None, "missing pod label must have a fallback"
    assert desired[RID][0]["label"] == "P: owner, builder"
    del nodes[0]["podNamespace"]
    with pytest.raises(ValueError, match="podNamespace"):
        rig_tiles.desired_state(rows, nodes, graph)


def test_19_late_owner_uses_reserved_shell():
    rows, nodes, graph = source(
        [seat("owner", running=False), seat("builder"), seat("reviewer", running=False)]
    )
    fake = FakeAdapter(rows, nodes, graph)
    first = run(fake)
    assert [t["label"] for t in fake.state["tabs"]] == ["P: owner, builder"]
    assert [p["label"] for p in fake.state["panes"]] == ["p.owner", "p.builder"]
    assert fake.state["panes"][0]["processes"] == [{"args": ["bash"]}]
    assert first["issues"] == [{"seat": "p.owner", "reason": "seat stopped"}]
    old_ids = [p["pane_id"] for p in fake.state["panes"]]
    fake.mutations.clear()
    fake.rows[0]["sessionStatus"] = "running"
    run(fake, launched=("p-owner@tile-test",))
    assert [p["pane_id"] for p in fake.state["panes"]] == old_ids
    assert [a["kind"] for a in fake.mutations] == ["run", "report"]


def test_20_codex_report_includes_complete_argv():
    rows, nodes, graph = source([seat("owner", runtime="codex")])
    fake = FakeAdapter(rows, nodes, graph)
    run(fake)
    assert [x["argv"] for x in fake.mutations if x["kind"] == "report"] == [
        ["env", "HERDR_AGENT=codex", "rig", "terminal", "attach", "p-owner@tile-test"]
    ]


def test_21_herdr_reconnect_wakes_one_noop_pass():
    fake = FakeAdapter()
    run(fake)
    fake.mutations.clear()
    result = rig_tiles.watch(fake, clock=lambda: 1, stop=lambda: True)
    assert result is not None, "watch must return the reconnect pass"
    assert result["wake"] == "herdr-reconnect"
    assert fake.mutations == []


def test_22_duplicate_labels_are_reported_without_third_tile():
    fake = FakeAdapter(
        state=actual(
            [pane("p.owner", pane_id="a"), pane("p.owner", pane_id="b")],
            [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        )
    )
    result = run(fake)
    assert {
        "seat": "p.owner",
        "reason": "duplicate tiles",
        "panes": ["a", "b"],
    } in result["issues"]
    assert len([p for p in fake.state["panes"] if p["label"] == "p.owner"]) == 2


def test_23_moved_tile_is_not_duplicated():
    fake = FakeAdapter(
        state=actual(
            [pane("p.owner", "other")],
            [{"tab_id": "other", "workspace_id": WORKSPACE, "label": "Other"}],
        )
    )
    run(fake)
    assert len([p for p in fake.state["panes"] if p["label"] == "p.owner"]) == 1


def test_24_all_stopped_leaves_every_tile():
    rows, nodes, graph = source(
        [seat("owner", running=False), seat("builder", running=False)]
    )
    fake = FakeAdapter(
        rows,
        nodes,
        graph,
        actual(
            [pane("p.owner", running=False), pane("p.builder", running=False)],
            [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        ),
    )
    result = run(fake)
    assert fake.mutations == []
    assert result["issues"] == [
        {"seat": "p.owner", "reason": "seat stopped"},
        {"seat": "p.builder", "reason": "seat stopped"},
    ]


def test_25_daemon_refusal_prevents_mutation():
    fake = FakeAdapter()
    fake.fail_daemon = True
    with pytest.raises(ConnectionError, match="127.0.0.1:7433"):
        rig_tiles.reconcile(fake)
    assert fake.mutations == []


def test_26_workspace_slug_discards_suffix():
    fake = FakeAdapter(
        state=actual(
            workspaces=[{"workspace_id": WORKSPACE, "label": "Tile Test (laptop)"}]
        )
    )
    run(fake)
    assert len(fake.state["tabs"]) == 1


def test_recorded_openrig_snapshot_preserves_pod_order():
    fixture = json.loads(
        (
            Path(__file__).parent / "fixtures/rig_tiles/openrig-workflow-engine.json"
        ).read_text()
    )
    desired = rig_tiles.desired_state(fixture["ps"], fixture["nodes"], fixture["graph"])
    rig_id = fixture["ps"][0]["rigId"]
    assert [tab["pod"] for tab in desired[rig_id]] == [
        "program",
        "openrig-team",
        "openrig-team",
        "token-baseline-and-quick-wins",
        "work-system",
    ]
    assert desired[rig_id][1]["label"] == "OpenRig team: owner, builder"


def test_plan_is_pure_and_issues_no_action_for_matching_tiles():
    rows, nodes, graph = source()
    desired = rig_tiles.desired_state(rows, nodes, graph)
    state = actual(
        [pane("p.owner"), pane("p.builder")],
        [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
    )
    before = deepcopy(state)
    assert rig_tiles.plan(desired, state) == {"actions": [], "issues": []}
    assert state == before


def test_initial_herdr_connection_schedules_pass(monkeypatch):
    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def connect(self, _):
            pass

        def sendall(self, _):
            pass

        def makefile(self, _):
            return [STARTED]

    wakes = queue.Queue()
    monkeypatch.setattr(rig_tiles.socket, "socket", lambda *_: Socket())
    monkeypatch.setattr(
        rig_tiles.time, "sleep", lambda _: (_ for _ in ()).throw(StopIteration())
    )
    with pytest.raises(StopIteration):
        rig_tiles._herdr_events(wakes, SimpleNamespace(herdr_session=None))
    assert wakes.get_nowait() == ("herdr-reconnect", ())


def test_plan_reports_detected_agent_with_complete_command():
    rows, nodes, graph = source([seat("owner", runtime="codex")])
    desired = rig_tiles.desired_state(rows, nodes, graph)
    state = actual(
        [pane("p.owner", reported=False)],
        [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner"}],
    )
    state["panes"][0]["agent"] = "codex"
    assert rig_tiles.plan(desired, state) == {
        "actions": [
            {
                "kind": "report",
                "pane_id": "pane-p.owner",
                "agent": "codex",
                "argv": [
                    "env",
                    "HERDR_AGENT=codex",
                    "rig",
                    "terminal",
                    "attach",
                    "p-owner@tile-test",
                ],
            }
        ],
        "issues": [],
    }


def test_herdr_exit_and_agent_events_schedule_pass(monkeypatch):
    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def connect(self, _):
            pass

        def sendall(self, _):
            pass

        def makefile(self, _):
            return [
                STARTED,
                b'{"event":"pane_exited"}\n',
                b'{"event":"pane_agent_detected","released":true}\n',
            ]

    wakes = queue.Queue()
    monkeypatch.setattr(rig_tiles.socket, "socket", lambda *_: Socket())
    monkeypatch.setattr(
        rig_tiles.time, "sleep", lambda _: (_ for _ in ()).throw(StopIteration())
    )
    with pytest.raises(StopIteration):
        rig_tiles._herdr_events(wakes, SimpleNamespace(herdr_session=None))
    assert [wakes.get_nowait() for _ in range(wakes.qsize())] == [
        ("herdr-reconnect", ()),
        ("herdr", ()),
        ("herdr", ()),
    ]


def test_watch_pass_is_woken_by_herdr_event(monkeypatch, capsys):
    class Wakes:
        def __init__(self):
            self.items = []
            self.gets = 0

        def put(self, item):
            self.items.append(item)

        def get(self, **_):
            self.gets += 1
            if self.gets > 1:
                raise StopIteration
            return self.items.pop(0)

        def get_nowait(self):
            if not self.items:
                raise queue.Empty
            return self.items.pop(0)

    class Thread:
        def __init__(self, target, args, **_):
            self.target = target
            self.args = args

        def start(self):
            if self.target is not None:
                self.target(*self.args)

    monkeypatch.setattr(rig_tiles.queue, "Queue", Wakes)
    monkeypatch.setattr(rig_tiles.threading, "Thread", Thread)
    monkeypatch.setattr(rig_tiles, "_openrig_events", lambda wakes: None)
    monkeypatch.setattr(
        rig_tiles, "_herdr_events", lambda wakes, adapter: wakes.put(("herdr", ()))
    )
    monkeypatch.setattr(rig_tiles.time, "sleep", lambda _: None)
    with pytest.raises(StopIteration):
        rig_tiles.watch(FakeAdapter(), clock=lambda: 0)
    logged = json.loads(capsys.readouterr().out.strip())
    assert logged["wake"] == ["herdr", "startup"]


def test_desired_state_keeps_stopped_seat_and_full_layout_metadata():
    rows, nodes, graph = source(
        [seat("reviewer"), seat("builder"), seat("owner", running=False)]
    )
    assert rig_tiles.desired_state(rows, nodes, graph) == {
        RID: [
            {
                "label": "P: owner, builder",
                "seats": ["p.owner", "p.builder"],
                "rows": [rows[2], rows[1]],
                "running": ["p.builder"],
                "pod": "p",
                "label_fallback": False,
            },
            {
                "label": "P: reviewer",
                "seats": ["p.reviewer"],
                "rows": [rows[0]],
                "running": ["p.reviewer"],
                "pod": "p",
                "label_fallback": False,
            },
        ]
    }


def test_plan_exact_actions_for_new_tab_with_reserved_shell():
    rows, nodes, graph = source([seat("owner", running=False), seat("builder")])
    desired = rig_tiles.desired_state(rows, nodes, graph)
    assert rig_tiles.plan(desired, actual()) == {
        "actions": [
            {
                "kind": "create_tab",
                "workspace_id": WORKSPACE,
                "label": "P: owner, builder",
                "seat": "p.owner",
            },
            {
                "kind": "split",
                "seat": "p.builder",
                "tab_label": "P: owner, builder",
                "beside": "p.owner",
            },
        ],
        "issues": [{"seat": "p.owner", "reason": "seat stopped"}],
    }


def test_existing_seat_panes_are_not_duplicated_when_tab_label_differs():
    state = actual(
        [pane("p.owner"), pane("p.builder")],
        [{**TAB, "label": "Older label"}],
    )
    assert rig_tiles.plan(desired_of(), state)["actions"] == []


def test_split_stopped_seat_keeps_shell_without_running_attach():
    rows, nodes, graph = source([seat("owner"), seat("builder", running=False)])
    fake = FakeAdapter(rows=rows, nodes=nodes, graph=graph)
    result = run(fake)
    builder = next(p for p in fake.state["panes"] if p["label"] == "p.builder")
    assert builder["processes"] == [{"args": ["bash"]}]
    assert not any(
        action["kind"] == "run" and action["pane_id"] == builder["pane_id"]
        for action in result["actions"]
    )


def test_plan_reports_duplicate_tabs_and_orphaned_job_pane():
    rows, nodes, graph = source()
    desired = rig_tiles.desired_state(rows, nodes, graph)
    state = actual(
        [pane("p-owner: orphan", "t1", False, "orphan")],
        [
            {"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"},
            {"tab_id": "t2", "workspace_id": WORKSPACE, "label": "P: owner, builder"},
        ],
    )
    assert rig_tiles.plan(desired, state) == {
        "actions": [],
        "issues": [
            {"pane": "orphan", "reason": "orphaned job pane"},
            {"tab": "P: owner, builder", "reason": "duplicate tabs"},
        ],
    }


def test_plan_reports_missing_tile_without_splitting_existing_tab():
    rows, nodes, graph = source()
    desired = rig_tiles.desired_state(rows, nodes, graph)
    state = actual(
        [pane("p.owner")],
        [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
    )
    assert rig_tiles.plan(desired, state) == {
        "actions": [],
        "issues": [{"seat": "p.builder", "reason": "missing tile"}],
    }


def test_process_info_preserves_foreground_argv():
    assert rig_tiles._processes(
        {
            "process_info": {
                "foreground_processes": [
                    {
                        "argv": [
                            "node",
                            "/bin/rig",
                            "terminal",
                            "attach",
                            "p-owner@tile-test",
                        ]
                    },
                    {"argv": ["tmux", "attach-session"]},
                ]
            }
        }
    ) == [
        {"args": ["node", "/bin/rig", "terminal", "attach", "p-owner@tile-test"]},
        {"args": ["tmux", "attach-session"]},
    ]


def test_process_info_defers_pane_with_omitted_argv():
    assert rig_tiles._processes(
        {"process_info": {"foreground_processes": [{"pid": 12}, {"argv": ["bash"]}]}}
    ) == [{"args": [], "unknown": True}, {"args": ["bash"]}]


def test_plan_defers_repair_when_process_argv_is_unknown():
    state = planned_state()
    state["panes"][0]["processes"] = [{"args": [], "unknown": True}]
    result = rig_tiles.plan(
        desired_of(), state, now=30, launched=("p-owner@tile-test",)
    )
    assert {"seat": "p.owner", "reason": "pane process unknown"} in result["issues"]
    assert not any(
        action.get("pane_id") == "pane-p.owner" and action["kind"] == "run"
        for action in result["actions"]
    )
    assert any(
        action.get("pane_id") == "pane-p.builder" and action["kind"] == "run"
        for action in rig_tiles.plan(
            desired_of(),
            {
                **state,
                "panes": [
                    state["panes"][0],
                    {
                        **state["panes"][1],
                        "processes": [{"args": ["bash"]}],
                        "foreground_process_group_id": state["panes"][1]["shell_pid"],
                    },
                ],
            },
            now=30,
            launched=("p-builder@tile-test",),
        )["actions"]
    )


def test_plan_repairs_pane_when_process_list_is_absent():
    state = planned_state()
    state["panes"][0].pop("processes")
    state["panes"][0]["foreground_process_group_id"] = state["panes"][0]["shell_pid"]
    result = rig_tiles.plan(
        desired_of(), state, now=30, launched=("p-owner@tile-test",)
    )
    assert any(
        action.get("pane_id") == "pane-p.owner" and action["kind"] == "run"
        for action in result["actions"]
    )


def test_cli_adapter_reads_herdr_snapshot_and_reports_agent(monkeypatch):
    calls = []
    replies = {
        ("workspace", "list"): {
            "workspaces": [{"workspace_id": WORKSPACE, "label": RIG}]
        },
        ("tab", "list", "--workspace", WORKSPACE): {
            "tabs": [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner"}]
        },
        ("pane", "list", "--workspace", WORKSPACE): {"panes": [{"pane_id": "p1"}]},
        ("pane", "get", "p1"): {
            "pane": {
                "pane_id": "p1",
                "tab_id": "t1",
                "workspace_id": WORKSPACE,
                "label": "p.owner",
                "agent": "codex",
            }
        },
        ("pane", "process-info", "--pane", "p1"): {
            "process_info": {
                "foreground_process_group_id": 303,
                "foreground_processes": [
                    {
                        "argv": [
                            "node",
                            "/bin/rig",
                            "terminal",
                            "attach",
                            "p-owner@tile-test",
                        ]
                    }
                ],
            }
        },
    }

    def fake_run(command, **kwargs):
        assert kwargs["stdin"] is rig_tiles.subprocess.DEVNULL
        calls.append(command)
        args = tuple(command[3:])
        payload = {"result": replies[args]} if args in replies else {}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    adapter = rig_tiles.CLIAdapter("rig-tiles-test")
    expected = {
        "workspaces": [{"workspace_id": WORKSPACE, "label": RIG}],
        "tabs": [{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner"}],
        "unrestored": [],
        "panes": [
            {
                "pane_id": "p1",
                "tab_id": "t1",
                "workspace_id": WORKSPACE,
                "label": "p.owner",
                "agent": "codex",
                "processes": [
                    {
                        "args": [
                            "node",
                            "/bin/rig",
                            "terminal",
                            "attach",
                            "p-owner@tile-test",
                        ]
                    }
                ],
                "shell_pid": None,
                "foreground_process_group_id": 303,
                "report_source": None,
            }
        ],
    }
    assert adapter.read_herdr() == expected
    action = {
        "kind": "report",
        "pane_id": "p1",
        "agent": "codex",
        "argv": [
            "env",
            "HERDR_AGENT=codex",
            "rig",
            "terminal",
            "attach",
            "p-owner@tile-test",
        ],
    }
    adapter.apply(action)
    assert calls[-1] == [
        "herdr",
        "--session",
        "rig-tiles-test",
        "pane",
        "report-agent-session",
        "--source",
        "rig-tiles",
        "--agent",
        "codex",
        "p1",
        "--",
        *action["argv"],
    ]
    expected["panes"][0]["report_source"] = "rig-tiles"
    assert adapter.read_herdr() == expected


@pytest.mark.parametrize("missing_call", [("pane", "get"), ("pane", "process-info")])
def test_adapter_omits_pane_gone_after_list(monkeypatch, missing_call):
    replies = herdr_replies()
    replies[("pane", "list")]["result"]["panes"] = [
        {"pane_id": "gone"},
        {"pane_id": "kept"},
    ]

    def fake_run(command, **_):
        args = command[1:]
        key = tuple(args[:2])
        if key == missing_call and "gone" in args:
            return SimpleNamespace(
                returncode=1,
                stderr=json.dumps(
                    {"error": {"code": "pane_not_found", "message": "pane not found"}}
                ),
                stdout="",
            )
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(replies[key]))

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    panes = rig_tiles.CLIAdapter().read_herdr()["panes"]
    assert [pane["pane_id"] for pane in panes] == ["p1"]


@pytest.mark.parametrize("failing_call", [("pane", "get"), ("pane", "process-info")])
def test_adapter_propagates_other_process_info_error(monkeypatch, failing_call):
    replies = herdr_replies()

    def fake_run(command, **_):
        key = tuple(command[1:3])
        if key == failing_call:
            return SimpleNamespace(
                returncode=1,
                stderr=json.dumps({"error": {"code": "permission_denied"}}),
                stdout="",
            )
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(replies[key]))

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="permission_denied"):
        rig_tiles.CLIAdapter().read_herdr()


def test_cli_adapter_apply_uses_safe_herdr_commands(monkeypatch):
    calls = []

    def fake_run(command, **_):
        calls.append(command)
        if command[3:5] == ["tab", "create"]:
            result = {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "p1"}}
        elif command[3:5] == ["pane", "split"]:
            result = {"pane": {"pane_id": "p2"}}
        elif command[3:5] == ["pane", "process-info"]:
            result = {
                "process_info": {
                    "shell_pid": 101,
                    "foreground_process_group_id": 101,
                    "foreground_processes": [{"argv": ["bash"]}],
                }
            }
        else:
            result = {}
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"result": result}), stderr=""
        )

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    adapter = rig_tiles.CLIAdapter("rig-tiles-test")
    assert adapter.apply(
        {"kind": "create_tab", "workspace_id": WORKSPACE, "label": "P: owner"}
    ) == {"tab_id": "t1", "pane_id": "p1"}
    assert adapter.apply({"kind": "split", "beside": "p1"}) == {"pane_id": "p2"}
    adapter.apply({"kind": "rename_pane", "pane_id": "p2", "label": "p.owner"})
    adapter.apply(
        {
            "kind": "run",
            "pane_id": "p2",
            "argv": ["rig", "terminal", "attach", "p-owner@tile-test"],
        }
    )
    assert calls == [
        [
            "herdr",
            "--session",
            "rig-tiles-test",
            "tab",
            "create",
            "--workspace",
            WORKSPACE,
            "--label",
            "P: owner",
            "--cwd",
            rig_tiles.os.getcwd(),
            "--no-focus",
        ],
        [
            "herdr",
            "--session",
            "rig-tiles-test",
            "pane",
            "split",
            "p1",
            "--direction",
            "right",
            "--ratio",
            "0.5",
            "--cwd",
            rig_tiles.os.getcwd(),
            "--no-focus",
        ],
        ["herdr", "--session", "rig-tiles-test", "pane", "rename", "p2", "p.owner"],
        [
            "herdr",
            "--session",
            "rig-tiles-test",
            "pane",
            "process-info",
            "--pane",
            "p2",
        ],
        [
            "herdr",
            "--session",
            "rig-tiles-test",
            "pane",
            "run",
            "p2",
            "rig terminal attach p-owner@tile-test",
        ],
    ]


def test_openrig_event_stream_resumes_after_last_id(monkeypatch):
    requests = []
    wakes = queue.Queue()

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def __iter__(self):
            return iter(
                [
                    b"id: 42\n",
                    b'data: {"type":"node.launched","canonicalSessionName":"p-owner@tile-test"}\n',
                    b"\n",
                ]
            )

    def urlopen(request, **_):
        requests.append(request)
        if len(requests) == 1:
            return Stream()
        raise StopIteration

    monkeypatch.setattr(rig_tiles.urllib.request, "urlopen", urlopen)
    with pytest.raises(StopIteration):
        rig_tiles._openrig_events(wakes)
    assert wakes.get_nowait() == ("openrig", ("p-owner@tile-test",))
    assert requests[0].full_url == "http://127.0.0.1:7433/api/events?replay=0"
    assert requests[0].headers == {}
    assert requests[1].full_url == "http://127.0.0.1:7433/api/events"
    assert requests[1].headers == {"Last-event-id": "42"}


def test_main_reports_daemon_failure_without_mutation(monkeypatch, capsys):
    fake = FakeAdapter()
    fake.fail_daemon = True
    monkeypatch.setattr(rig_tiles, "_inside_dev", lambda: True)
    monkeypatch.setattr(
        rig_tiles,
        "watch",
        lambda *_: pytest.fail("reconcile started watch"),
    )
    assert rig_tiles.main(["reconcile"], adapter=fake) == 1
    assert capsys.readouterr().err.startswith("rig-tiles: 127.0.0.1:7433 refused")
    assert fake.mutations == []


def test_main_status_does_not_start_watch(monkeypatch, capsys):
    monkeypatch.setattr(
        rig_tiles,
        "watch",
        lambda *_: pytest.fail("status started watch"),
    )
    assert rig_tiles.main(["status"], adapter=FakeAdapter()) == 0
    assert isinstance(json.loads(capsys.readouterr().out), list)


def test_script_help_exits_successfully(monkeypatch, capsys):
    monkeypatch.setattr(rig_tiles.sys, "argv", ["rig-tiles", "--help"])
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(Path(rig_tiles.__file__)), run_name="__main__")
    assert stopped.value.code == 0
    assert "reconcile" in capsys.readouterr().out


# --- Behaviour pinned by mutation review: messages, ordering, and loop control ---

TAB = {"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}


def desired_of(rows=None, labels=None):
    return rig_tiles.desired_state(*source(rows, labels))


def message(call, *args):
    with pytest.raises(ValueError) as caught:
        call(*args)
    return str(caught.value)


@pytest.mark.parametrize(
    "key",
    [
        "rigId",
        "logicalId",
        "rigName",
        "canonicalSessionName",
        "runtime",
        "sessionStatus",
    ],
)
def test_desired_state_names_the_missing_rig_ps_field(key):
    rows, nodes, graph = source()
    del rows[0][key]
    assert (
        message(rig_tiles.desired_state, rows, nodes, graph)
        == f"rig ps: missing or invalid {key}"
    )


@pytest.mark.parametrize("key", ["logicalId", "podId", "podNamespace"])
def test_desired_state_names_the_missing_node_field(key):
    rows, nodes, graph = source()
    del nodes[0][key]
    assert (
        message(rig_tiles.desired_state, rows, nodes, graph)
        == f"/nodes: missing or invalid {key}"
    )


@pytest.mark.parametrize(
    "graph, expected",
    [
        ({}, "/graph: missing or invalid nodes"),
        ({"nodes": [{}]}, "/graph: missing or invalid type"),
        ({"nodes": [{"type": "podGroup"}]}, "/graph: missing or invalid data"),
        (
            {"nodes": [{"type": "podGroup", "data": {}}]},
            "/graph: missing or invalid podId",
        ),
        (
            {"nodes": [{"type": "podGroup", "data": {"podId": "id-p", "podLabel": 5}}]},
            "/graph: invalid podLabel",
        ),
    ],
)
def test_desired_state_names_the_bad_graph_field(graph, expected):
    rows, nodes, _ = source()
    assert message(rig_tiles.desired_state, rows, nodes, graph) == expected


def test_desired_state_rejects_each_non_list_input():
    rows, nodes, graph = source()
    expected = "rig ps or /nodes: expected list"
    assert message(rig_tiles.desired_state, {}, nodes, graph) == expected
    assert message(rig_tiles.desired_state, rows, {}, graph) == expected


def test_desired_state_names_a_seat_missing_from_nodes():
    rows, _, graph = source()
    assert (
        message(rig_tiles.desired_state, rows, [], graph)
        == "/nodes: missing logicalId p.owner"
    )


def test_desired_state_reads_pod_labels_after_other_graph_nodes():
    rows, nodes, graph = source(labels={"p": "Real label"})
    graph["nodes"].insert(0, {"type": "edgeGroup"})
    assert [t["label"] for t in rig_tiles.desired_state(rows, nodes, graph)[RID]] == [
        "Real label: owner, builder"
    ]


def test_desired_state_falls_back_to_a_readable_namespace_label():
    rows, nodes, graph = source(
        [seat("owner", "token-baseline"), seat("builder", "token-baseline")],
        labels={"token-baseline": None},
    )
    (tab,) = rig_tiles.desired_state(rows, nodes, graph)[RID]
    assert tab["label"] == "Token baseline: owner, builder"
    assert tab["label_fallback"] is True


def test_desired_state_orders_known_roles_then_unknown_roles_by_name():
    roles = ["zeta", "rules", "abc", "reviewer", "builder", "owner"]
    rows, nodes, graph = source([seat(role, "a") for role in roles], {"a": "A"})
    assert [
        (t["label"], t["seats"])
        for t in rig_tiles.desired_state(rows, nodes, graph)[RID]
    ] == [
        ("A: owner, builder", ["a.owner", "a.builder"]),
        ("A: reviewer, rules", ["a.reviewer", "a.rules"]),
        ("A: abc, zeta", ["a.abc", "a.zeta"]),
    ]


def test_desired_state_takes_the_role_after_the_last_dot_and_allows_no_dot():
    rows, nodes, graph = source(
        [seat("builder", "a.b"), seat("owner", "a.b")], {"a": "A"}
    )
    (tab,) = rig_tiles.desired_state(rows, nodes, graph)[RID]
    assert (tab["label"], tab["seats"]) == (
        "A: owner, builder",
        ["a.b.owner", "a.b.builder"],
    )
    rows, nodes, graph = source([seat("owner", "q")], {"q": "Q"})
    rows[0]["logicalId"] = "solo"
    nodes[0].update(logicalId="solo", podId="id-q", podNamespace="q")
    (tab,) = rig_tiles.desired_state(rows, nodes, graph)[RID]
    assert tab["label"] == "Q: solo"


def test_plan_matches_workspace_slug_without_edge_punctuation():
    desired = desired_of()
    state = actual(workspaces=[{"workspace_id": WORKSPACE, "label": "!tile-test!"}])
    assert rig_tiles.plan(desired, state)["issues"] == []


@pytest.mark.parametrize("label_value", [None, "missing"])
def test_unlabelled_herdr_objects_do_not_abort_a_pass(label_value):
    state = actual(
        [pane("p.owner"), pane("unused", "t2", running=False)],
        [dict(TAB), {"tab_id": "t2", "workspace_id": WORKSPACE, "label": None}],
        [
            {"workspace_id": WORKSPACE, "label": RIG},
            {"workspace_id": "other", "label": None},
        ],
    )
    state["panes"][1]["label"] = None
    if label_value == "missing":
        state["workspaces"][1].pop("label")
        state["tabs"][1].pop("label")
        state["panes"][1].pop("label")
    result = run(FakeAdapter(state=state))
    assert result["issues"] == [{"seat": "p.builder", "reason": "missing tile"}]


def test_null_workspace_label_does_not_match_a_named_rig():
    rows, nodes, graph = source()
    for row in rows:
        row["rigName"] = "xxxx"
    state = actual(
        workspaces=[
            {"workspace_id": WORKSPACE, "label": "xxxx"},
            {"workspace_id": "other", "label": None},
        ]
    )
    result = run(FakeAdapter(rows, nodes, graph, state))
    assert result["actions"][0]["kind"] == "create_tab"
    assert result["issues"] == []


def test_plan_names_invalid_label_on_a_tab_without_panes():
    state = planned_state()
    state["tabs"].append({"tab_id": "t2", "workspace_id": WORKSPACE, "label": 42})
    assert (
        message(rig_tiles.plan, desired_of(), state) == "tab: missing or invalid label"
    )


@pytest.mark.parametrize("object_kind", ["pane", "tab"])
def test_reconcile_names_invalid_label_outside_the_rig_workspace(object_kind):
    state = actual(
        workspaces=[
            {"workspace_id": WORKSPACE, "label": RIG},
            {"workspace_id": "other", "label": "other"},
        ],
        tabs=[{"tab_id": "t2", "workspace_id": "other", "label": "Other"}],
        panes=[
            {"pane_id": "p2", "tab_id": "t2", "workspace_id": "other", "label": "other"}
        ],
    )
    state["panes" if object_kind == "pane" else "tabs"][0]["label"] = 42
    assert message(rig_tiles.reconcile, FakeAdapter(state=state)) == (
        f"{object_kind}: missing or invalid label"
    )


@pytest.mark.parametrize("attached", [False, True])
@pytest.mark.parametrize("workspace_list", [[], [{"workspace_id": "unlabelled"}]])
def test_live_fixture_accepts_only_default_tab_without_seat_tiles(
    monkeypatch, attached, workspace_list
):
    live_tests = runpy.run_path("tests/local/test_rig_tiles_live.py")
    fixture = live_tests["live"].__wrapped__
    globals_ = fixture.__globals__
    monkeypatch.setenv("RIG_TILES_LIVE_RIG", "tile-test-live")
    monkeypatch.setenv("RIG_TILES_LIVE_HERDR_SESSION", "rig-tiles-test")
    rows = [seat("owner"), seat("builder", runtime="terminal")]
    for row in rows:
        row["rigName"] = "tile-test-live"
    monkeypatch.setitem(
        globals_,
        "_call",
        lambda *args: json.dumps(rows),
    )

    def herdr(_session, *args):
        if args[:2] == ("workspace", "list"):
            return {"workspaces": workspace_list}
        if args[:2] == ("workspace", "create"):
            return {"workspace": {"workspace_id": WORKSPACE, "label": "tile-test-live"}}
        raise AssertionError(args)

    monkeypatch.setitem(globals_, "_herdr", herdr)
    monkeypatch.setattr(
        rig_tiles,
        "CLIAdapter",
        lambda session: SimpleNamespace(
            read_herdr=lambda: {
                "tabs": [],
                "panes": [
                    {
                        "pane_id": "p1",
                        "workspace_id": WORKSPACE,
                        "label": None,
                        "processes": [
                            {
                                "args": (
                                    [
                                        "rig",
                                        "terminal",
                                        "attach",
                                        rows[0]["canonicalSessionName"],
                                    ]
                                    if attached
                                    else ["bash"]
                                )
                            }
                        ],
                    }
                ],
            }
        ),
    )
    if attached:
        with pytest.raises(AssertionError, match="without seat tiles"):
            fixture()
    else:
        assert fixture()["workspace"] == WORKSPACE


def test_live_case_one_ignores_herdr_default_tab(monkeypatch):
    live_tests = runpy.run_path("tests/local/test_rig_tiles_live.py")
    case = live_tests["test_01_creates_one_tile_per_running_seat"]
    globals_ = case.__globals__
    live = {
        "session": "rig-tiles-test",
        "workspace": WORKSPACE,
        "adapter": SimpleNamespace(
            read_herdr=lambda: {
                "tabs": [
                    {"workspace_id": WORKSPACE, "label": "1"},
                    {"workspace_id": WORKSPACE, "label": "P: owner, builder"},
                ]
            }
        ),
        "agent": seat("owner"),
        "terminal": seat("builder", runtime="terminal"),
    }
    monkeypatch.setattr(
        rig_tiles,
        "reconcile",
        lambda *args, **kwargs: {"desired": {RID: [{"label": "P: owner, builder"}]}},
    )
    monkeypatch.setitem(globals_, "_pane", lambda *args: {"pane_id": "p1"})
    monkeypatch.setitem(globals_, "_attached", lambda *args: True)
    monkeypatch.setitem(globals_, "_until", lambda check: check())
    case(live)


def test_live_pane_helper_skips_panes_without_labels(monkeypatch):
    live_tests = runpy.run_path("tests/local/test_rig_tiles_live.py")
    helper = live_tests["_pane"]
    live = {
        "workspace": WORKSPACE,
        "adapter": SimpleNamespace(
            read_herdr=lambda: {
                "panes": [
                    {"pane_id": "default", "workspace_id": WORKSPACE},
                    {"pane_id": "seat", "workspace_id": WORKSPACE, "label": "p.owner"},
                ]
            }
        ),
    }
    assert helper(live, "p.owner") == {
        "pane_id": "seat",
        "workspace_id": WORKSPACE,
        "label": "p.owner",
    }


def test_live_attached_ignores_process_without_argv(monkeypatch):
    live_tests = runpy.run_path("tests/local/test_rig_tiles_live.py")
    helper = live_tests["_attached"]
    monkeypatch.setitem(
        helper.__globals__,
        "_pane",
        lambda *args: {"pane_id": "p1", "processes": [{"args": [], "unknown": True}]},
    )
    assert (
        helper({"session": "rig-tiles-test"}, "p.owner", "p-owner@tile-test") is False
    )


def test_live_restart_waits_for_agent_field(monkeypatch):
    live_tests = runpy.run_path("tests/local/test_rig_tiles_live.py")
    case = live_tests["test_10_restart_restores_agent_and_repairs_terminal"]
    globals_ = case.__globals__
    seen = 0

    def pane(_live, logical):
        nonlocal seen
        if logical == "p.owner":
            seen += 1
            return {"pane_id": "p1", **({"agent": "claude"} if seen > 2 else {})}
        return {"pane_id": "p2"}

    def until(check):
        assert check() is False
        assert check() is True

    monkeypatch.setitem(globals_, "_pane", pane)
    monkeypatch.setitem(globals_, "_until", until)
    monkeypatch.setattr(
        rig_tiles,
        "reconcile",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("reached reconcile")
        ),
    )
    live = {
        "agent": seat("owner"),
        "terminal": seat("builder", runtime="terminal"),
        "adapter": SimpleNamespace(reported=set()),
    }
    with pytest.raises(RuntimeError, match="reached reconcile"):
        case(live)


def test_live_restart_waits_for_restored_panes(monkeypatch):
    live_tests = runpy.run_path("tests/local/test_rig_tiles_live.py")
    case = live_tests["test_10_restart_restores_agent_and_repairs_terminal"]
    globals_ = case.__globals__
    restarted = False
    reads_after_restart = 0
    panes = [
        {
            "pane_id": "p1",
            "workspace_id": WORKSPACE,
            "label": "p.owner",
            "agent": "claude",
        },
        {"pane_id": "p2", "workspace_id": WORKSPACE, "label": "p.builder"},
    ]

    def read_herdr():
        nonlocal reads_after_restart
        panes[0]["report_source"] = (
            "rig-tiles" if live["adapter"].reported.get("p1") == 8 else None
        )
        if restarted:
            reads_after_restart += 1
            if reads_after_restart == 1:
                return {"panes": panes[1:]}
        return {"panes": panes}

    def call(*args):
        nonlocal restarted
        if args[:3] == ("herdr", "session", "stop"):
            restarted = True
        return ""

    def until(check):
        for _ in range(3):
            value = check()
            if value:
                return value
        pytest.fail("condition did not become true")

    monkeypatch.setitem(globals_, "_call", call)
    monkeypatch.setitem(globals_, "_herdr", lambda *args: {"workspaces": []})
    monkeypatch.setitem(globals_, "_until", until)
    monkeypatch.setitem(
        globals_,
        "_attached",
        lambda *args: (_ for _ in ()).throw(RuntimeError("reached attach")),
    )

    def reconcile(adapter, **_kwargs):
        # Case 10 leaves the adapter's memory alone: an earlier report of pgid 7
        # is still there, and the pass itself renews it for the current pgid 8.
        assert adapter.reported == {"p1": 7}
        adapter.reported["p1"] = 8

    monkeypatch.setattr(rig_tiles, "reconcile", reconcile)
    monkeypatch.setattr(
        globals_["subprocess"],
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(
            poll=lambda: None, terminate=lambda: None, wait=lambda timeout: None
        ),
    )
    live = {
        "agent": seat("owner"),
        "terminal": seat("builder", runtime="terminal"),
        "adapter": SimpleNamespace(read_herdr=read_herdr, reported={"p1": 7}),
        "session": "rig-tiles-test",
        "workspace": WORKSPACE,
    }
    with pytest.raises(RuntimeError, match="reached attach"):
        case(live)


def planned_state():
    return actual([pane("p.owner"), pane("p.builder")], [dict(TAB)])


@pytest.mark.parametrize(
    "corrupt, expected",
    [
        (lambda s: s.pop("workspaces"), "herdr: missing or invalid workspaces"),
        (lambda s: s.pop("tabs"), "herdr: missing or invalid tabs"),
        (lambda s: s.pop("panes"), "herdr: missing or invalid panes"),
        (
            lambda s: s["workspaces"][0].update(label=42),
            "workspace: missing or invalid label",
        ),
        (
            lambda s: s["workspaces"].__setitem__(0, None),
            "workspace: missing or invalid label",
        ),
        (
            lambda s: s["workspaces"][0].pop("workspace_id"),
            "workspace: missing or invalid workspace_id",
        ),
        (
            lambda s: s["tabs"][0].pop("workspace_id"),
            "tab: missing or invalid workspace_id",
        ),
        (lambda s: s["tabs"][0].update(label=42), "tab: missing or invalid label"),
        (
            lambda s: s["panes"][0].pop("workspace_id"),
            "pane: missing or invalid workspace_id",
        ),
        (lambda s: s["panes"][0].update(label=42), "pane: missing or invalid label"),
    ],
)
def test_plan_names_the_malformed_herdr_field(corrupt, expected):
    state = planned_state()
    corrupt(state)
    assert message(rig_tiles.plan, desired_of(), state) == expected


def test_plan_names_a_seat_row_without_rig_name():
    desired = desired_of()
    del desired[RID][0]["rows"][0]["rigName"]
    assert (
        message(rig_tiles.plan, desired, planned_state())
        == "rig ps: missing or invalid rigName"
    )


def second_rig_desired():
    rows, nodes, graph = source([seat("owner"), seat("builder")])
    for row in rows:
        row["rigId"], row["rigName"] = "rig-2", "other"
        row["canonicalSessionName"] = row["canonicalSessionName"].replace(RIG, "other")
    other = rig_tiles.desired_state(rows, nodes, graph)
    return {"rig-2": other["rig-2"], RID: desired_of()[RID]}


def test_plan_continues_with_later_rigs_after_an_empty_or_unmatched_rig():
    desired = {"empty": [], **second_rig_desired()}
    result = rig_tiles.plan(desired, actual())
    assert result["issues"] == [{"rig": "other", "reason": "no workspace"}]
    assert [(a["kind"], a["seat"]) for a in result["actions"]] == [
        ("create_tab", "p.owner"),
        ("split", "p.builder"),
    ]


def test_plan_ignores_panes_outside_seat_tabs_and_keeps_scanning():
    state = actual(
        [
            pane("w: job", tab="nowhere", pane_id="lost"),
            pane("job: run", tab="jobs", pane_id="job"),
            pane("p.owner"),
            pane("p.builder"),
        ],
        [dict(TAB), {"tab_id": "jobs", "workspace_id": WORKSPACE, "label": "Jobs 2"}],
    )
    assert rig_tiles.plan(desired_of(), state) == {"actions": [], "issues": []}


def test_plan_keeps_scanning_after_an_orphaned_job_pane():
    state = actual(
        [pane("job: run", pane_id="job"), pane("p.owner"), pane("p.builder")],
        [dict(TAB)],
    )
    assert rig_tiles.plan(desired_of(), state) == {
        "actions": [],
        "issues": [
            {"pane": "job", "reason": "orphaned job pane"},
            {"pane": "job", "reason": "non-seat pane"},
        ],
    }


def test_plan_leaves_duplicated_seats_alone():
    first, second = pane("p.owner"), pane("p.owner", pane_id="again")
    for one in (first, second):
        one["processes"] = [{"args": ["bash"]}]
        one["report_source"] = None
    state = actual([first, second, pane("p.builder")], [dict(TAB)])
    assert rig_tiles.plan(desired_of(), state) == {
        "actions": [],
        "issues": [
            {
                "seat": "p.owner",
                "reason": "duplicate tiles",
                "panes": ["pane-p.owner", "again"],
            }
        ],
    }


def test_plan_reports_a_pod_label_fallback_issue():
    state = actual([pane("p.owner"), pane("p.builder")], [dict(TAB)])
    assert rig_tiles.plan(desired_of(labels={}), state) == {
        "actions": [],
        "issues": [{"pod": "p", "reason": "pod label fallback"}],
    }


def test_plan_handles_every_tab_after_stopped_duplicate_and_unsafe_ones():
    rows = [
        seat("owner", "p", running=False),
        seat("builder", "p", running=False),
        seat("reviewer", "p"),
        seat("rules", "p"),
        seat("owner", "q"),
        seat("builder", "q"),
        seat("reviewer", "q"),
    ]
    desired = desired_of(rows, {"p": "P", "q": "Q"})
    tabs = [
        {"tab_id": "d1", "workspace_id": WORKSPACE, "label": "P: reviewer, rules"},
        {"tab_id": "d2", "workspace_id": WORKSPACE, "label": "P: reviewer, rules"},
        {"tab_id": "u1", "workspace_id": WORKSPACE, "label": "Q: owner, builder"},
    ]
    stray = pane("", tab="u1", running=False, pane_id="stray", reported=False)
    state = actual([stray], tabs)
    assert rig_tiles.plan(desired, state) == {
        "actions": [
            {
                "kind": "create_tab",
                "workspace_id": WORKSPACE,
                "label": "Q: reviewer",
                "seat": "q.reviewer",
            }
        ],
        "issues": [
            {"tab": "P: reviewer, rules", "reason": "duplicate tabs"},
            {"pane": "stray", "reason": "non-seat pane"},
        ],
    }


def test_plan_repairs_a_later_seat_when_an_earlier_one_has_no_tile():
    state = actual([pane("p.builder", running=False)], [dict(TAB)])
    state["panes"][0]["report_source"] = None
    result = rig_tiles.plan(desired_of(), state, launched=("p-builder@tile-test",))
    assert result == {
        "actions": [
            {
                "kind": "run",
                "pane_id": "pane-p.builder",
                "argv": [
                    "env",
                    "HERDR_AGENT=claude",
                    "rig",
                    "terminal",
                    "attach",
                    "p-builder@tile-test",
                ],
            }
        ],
        "issues": [
            {"seat": "p.owner", "reason": "missing tile"},
            {"seat": "p.builder", "reason": "tile not attached"},
        ],
    }


def test_plan_tracks_repair_attempts_by_pane_and_forgets_attached_panes():
    state = actual([pane("p.owner", running=False), pane("p.builder")], [dict(TAB)])
    state["panes"][0]["report_source"] = None
    retries = {"pane-p.builder": {"count": 2, "next": 5}}
    rig_tiles.plan(desired_of(), state, retries, now=0, launched=("p-owner@tile-test",))
    assert retries == {"pane-p.owner": {"count": 1, "next": 30}}


def test_plan_reports_only_unique_running_seats_and_scans_past_skipped_ones():
    first, second = (
        pane("p.owner", reported=False),
        pane("p.owner", pane_id="again", reported=False),
    )
    state = actual([first, second, pane("p.builder", reported=False)], [dict(TAB)])
    result = rig_tiles.plan(desired_of(), state)
    assert [(a["kind"], a["pane_id"]) for a in result["actions"]] == [
        ("report", "pane-p.builder")
    ]


def test_retry_schedules_attempts_and_gives_up_after_three():
    retries = {}
    assert rig_tiles._retry(retries, "x", 100, False) == (False, False)
    assert retries["x"] == {"count": 0, "next": 110}
    assert rig_tiles._retry(retries, "x", 109, False) == (False, False)
    assert rig_tiles._retry(retries, "x", 110, False) == (True, False)
    assert retries["x"] == {"count": 1, "next": 140}
    assert rig_tiles._retry(retries, "x", 140, False) == (True, False)
    assert retries["x"] == {"count": 2, "next": 230}
    assert rig_tiles._retry(retries, "x", 230, False) == (True, False)
    assert retries["x"] == {"count": 3, "next": 320}
    assert rig_tiles._retry(retries, "x", 1000, False) == (False, True)


def test_retry_reset_starts_a_fresh_immediate_attempt():
    retries = {"x": {"count": 3, "next": 999}}
    assert rig_tiles._retry(retries, "x", 100, True) == (True, False)
    assert retries["x"] == {"count": 1, "next": 130}


@pytest.mark.parametrize(
    "args, expected",
    [
        (["rig", "terminal", "attach", "s"], True),
        (["/usr/bin/rig", "terminal", "attach", "s", "extra"], True),
        (["env", "X=1", "rig", "terminal", "attach", "s"], True),
        (["rig", "terminal", "attach", "other", "x"], False),
        (["notrig", "terminal", "attach", "s", "x"], False),
        (["x", "terminal", "attach", "s", "y"], False),
        (["rig", "terminal", "attach"], False),
        (["bash"], False),
    ],
)
def test_attached_recognises_a_rig_attach_for_the_session(args, expected):
    assert rig_tiles._attached({"processes": [{"args": args}]}, "s") is expected


def test_attached_ignores_panes_without_processes_and_odd_process_entries():
    assert rig_tiles._attached({}, "s") is False
    assert (
        rig_tiles._attached({"processes": ["bash", None, {"args": "rig"}]}, "s")
        is False
    )
    good = {"args": ["rig", "terminal", "attach", "s"]}
    assert rig_tiles._attached({"processes": ["bash", good]}, "s") is True


TILE_ATTACH = [
    "/bin/sh",
    "-c",
    "exec tmux",
    "openrig-tile",
    "p-owner@tile-test",
    "/usr/bin/tmux",
    "-S",
    "/tmp/tmux-test",
]


def test_b1_openrig_tile_attach_never_retries_or_reports():
    state = actual([pane("p.owner", reported=True)], [dict(TAB)])
    state["panes"][0]["processes"] = [
        {"args": TILE_ATTACH},
        {"args": ["tmux", "attach"]},
    ]
    retries = {}
    for now in (0, 100, 200, 300):
        result = rig_tiles.plan(desired_of([seat("owner")]), state, retries, now)
        assert result == {"actions": [], "issues": []}
        assert retries == {}


def test_b2_other_tile_attach_is_busy():
    state = actual([pane("p.owner")], [dict(TAB)])
    state["panes"][0]["processes"] = [{"args": TILE_ATTACH[:4] + ["another@tile-test"]}]
    result = rig_tiles.plan(desired_of([seat("owner")]), state, now=100)
    assert result == {
        "actions": [],
        "issues": [{"seat": "p.owner", "reason": "pane busy"}],
    }


def test_b3_busy_claude_never_retries():
    state = actual([pane("p.owner")], [dict(TAB)])
    state["panes"][0]["processes"] = [{"args": ["claude"]}]
    retries = {}
    for now in (0, 100, 200, 300):
        result = rig_tiles.plan(desired_of([seat("owner")]), state, retries, now)
        assert result == {
            "actions": [],
            "issues": [{"seat": "p.owner", "reason": "pane busy"}],
        }
        assert retries == {}


def test_b4_idle_shell_still_retries_attach():
    state = actual([pane("p.owner", running=False)], [dict(TAB)])
    retries = {}
    result = rig_tiles.plan(desired_of([seat("owner")]), state, retries, now=100)
    assert result["actions"] == []
    result = rig_tiles.plan(desired_of([seat("owner")]), state, retries, now=111)
    assert result["actions"] == [
        {
            "kind": "run",
            "pane_id": "pane-p.owner",
            "argv": [
                "env",
                "HERDR_AGENT=claude",
                "rig",
                "terminal",
                "attach",
                "p-owner@tile-test",
            ],
        }
    ]


@pytest.mark.parametrize("shell_pid", [None, "101"])
def test_b5_missing_or_string_shell_pid_is_busy(shell_pid):
    state = actual([pane("p.owner", running=False)], [dict(TAB)])
    if shell_pid is None:
        del state["panes"][0]["shell_pid"]
    else:
        state["panes"][0]["shell_pid"] = shell_pid
    result = rig_tiles.plan(desired_of([seat("owner")]), state, now=100)
    assert result == {
        "actions": [],
        "issues": [{"seat": "p.owner", "reason": "pane busy"}],
    }


def test_b6_busy_middle_pane_does_not_block_other_seats():
    rows = [seat("owner"), seat("builder"), seat("reviewer")]
    tabs = [dict(TAB)]
    panes = [
        pane("p.owner", running=False),
        pane("p.builder", running=False),
        pane("p.reviewer", running=False),
    ]
    panes[1]["foreground_process_group_id"] = 202
    desired = {
        RID: [
            {
                "label": TAB["label"],
                "seats": [row["logicalId"] for row in rows],
                "rows": rows,
                "running": [row["logicalId"] for row in rows],
                "pod": "p",
                "label_fallback": False,
            }
        ]
    }
    result = rig_tiles.plan(
        desired,
        actual(panes, tabs),
        now=100,
        launched=tuple(row["canonicalSessionName"] for row in rows),
    )
    assert [
        action["pane_id"] for action in result["actions"] if action["kind"] == "run"
    ] == ["pane-p.owner", "pane-p.reviewer"]
    assert result["issues"] == [
        {"seat": "p.owner", "reason": "tile not attached"},
        {"seat": "p.builder", "reason": "pane busy"},
        {"seat": "p.reviewer", "reason": "tile not attached"},
    ]


@pytest.mark.parametrize(
    "idle, expected", [(False, {"skipped": "pane busy"}), (True, {})]
)
def test_b7_b8_apply_checks_fresh_foreground_before_typing(idle, expected):
    adapter = rig_tiles.CLIAdapter()
    calls = []
    adapter._herdr = lambda *args: (
        calls.append(args)
        or {
            "result": {
                "process_info": {
                    "shell_pid": 101,
                    "foreground_process_group_id": 101 if idle else 202,
                    "foreground_processes": [
                        {"argv": ["bash"] if idle else ["claude"]}
                    ],
                }
            }
        }
    )
    adapter._call = lambda *args: calls.append(args) or ""
    action = {
        "kind": "run",
        "pane_id": "p1",
        "argv": ["rig", "terminal", "attach", "s"],
    }
    assert adapter.apply(action) == expected
    assert calls == (
        [
            ("pane", "process-info", "--pane", "p1"),
            ("herdr", "pane", "run", "p1", "rig terminal attach s"),
        ]
        if idle
        else [("pane", "process-info", "--pane", "p1")]
    )


def test_b9_tile_marker_must_match():
    state = actual([pane("p.owner")], [dict(TAB)])
    state["panes"][0]["processes"] = [
        {"args": TILE_ATTACH[:3] + ["not-openrig-tile", "p-owner@tile-test"]}
    ]
    result = rig_tiles.plan(desired_of([seat("owner")]), state, now=100)
    assert result == {
        "actions": [],
        "issues": [{"seat": "p.owner", "reason": "pane busy"}],
    }


@pytest.mark.parametrize(
    "shell_pid, foreground, expected",
    [
        (101, 101, True),
        (0, 0, True),
        (101, 202, False),
        (None, 101, False),
        ("101", 101, False),
        (True, 1, False),
        (101, None, False),
        (101, "101", False),
    ],
)
def test_idle_shell_requires_equal_integer_process_groups(
    shell_pid, foreground, expected
):
    assert (
        rig_tiles._idle_shell(
            {"shell_pid": shell_pid, "foreground_process_group_id": foreground}
        )
        is expected
    )


def test_tile_attach_can_be_second_process_and_short_argv_is_safe():
    assert (
        rig_tiles._attached(
            {
                "processes": [
                    {"args": ["sh", "-c", "script", "openrig-tile"]},
                    {"args": TILE_ATTACH},
                ]
            },
            "p-owner@tile-test",
        )
        is True
    )


def test_tile_attach_with_exactly_five_words_is_attached():
    assert (
        rig_tiles._attached(
            {"processes": [{"args": TILE_ATTACH[:5]}]}, "p-owner@tile-test"
        )
        is True
    )


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "pane process-info: missing or invalid process_info"),
        (
            {"process_info": {}},
            "pane process-info: missing or invalid foreground_processes",
        ),
        (
            {"process_info": {"foreground_processes": [{"argv": ["a", 1]}]}},
            "pane process-info: invalid argv",
        ),
        (
            {"process_info": {"foreground_processes": [{"argv": "rig"}]}},
            "pane process-info: missing or invalid argv",
        ),
    ],
)
def test_processes_names_the_malformed_field(reply, expected):
    assert message(rig_tiles._processes, reply) == expected


def test_running_names_a_missing_status():
    assert message(rig_tiles._running, {}) == "rig ps: missing or invalid sessionStatus"


def test_read_names_a_row_without_rig_id():
    class Rows:
        def read_rig_ps(self):
            return [{}]

    assert message(rig_tiles._read, Rows()) == "rig ps: missing or invalid rigId"


class SilentReports(FakeAdapter):
    """Applies a report without the pane ever showing it, as a slow herdr would."""

    def apply(self, action):
        if action["kind"] == "report":
            self.mutations.append(action)
            return {}
        return super().apply(action)


def test_reconcile_sends_exact_split_and_report_actions_once():
    fake = SilentReports()
    result = run(fake)
    assert [m for m in fake.mutations if m["kind"] in ("create_tab", "split")] == [
        {
            "kind": "create_tab",
            "workspace_id": WORKSPACE,
            "label": "P: owner, builder",
            "seat": "p.owner",
        },
        {"kind": "split", "seat": "p.builder", "tab_id": "t1", "beside": "root-t1"},
    ]
    argv = lambda who: [
        "env",
        "HERDR_AGENT=claude",
        "rig",
        "terminal",
        "attach",
        f"p-{who}@tile-test",
    ]
    reports = [
        {"kind": "report", "pane_id": pane_id, "agent": "claude", "argv": argv(who)}
        for pane_id, who in (("root-t1", "owner"), ("split-2", "builder"))
    ]
    assert [m for m in fake.mutations if m["kind"] == "report"] == reports
    assert [a for a in result["actions"] if a["kind"] == "report"] == reports


def test_reconcile_reports_each_detected_agent_once_after_a_plan_report():
    state = actual(
        [pane("p.owner", reported=False), pane("p.builder", reported=False)],
        [dict(TAB)],
    )
    fake = SilentReports(state=state)
    result = run(fake)
    assert [m["pane_id"] for m in fake.mutations] == ["pane-p.owner", "pane-p.builder"]
    assert [a["pane_id"] for a in result["actions"]] == [
        "pane-p.owner",
        "pane-p.builder",
    ]


def test_reconcile_second_pass_scans_past_non_seat_panes():
    state = actual(
        [pane("job: run", tab="jobs", pane_id="job")],
        [{"tab_id": "jobs", "workspace_id": WORKSPACE, "label": "Jobs"}],
    )
    fake = FakeAdapter(state=state)
    run(fake)
    reported = [m["pane_id"] for m in fake.mutations if m["kind"] == "report"]
    assert reported == ["root-t2", "split-3"]


# --- Adapter boundary, event streams, watch loop and entry point ---


class Recorder:
    """Stands in for subprocess.run and records each call."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.calls = []
        self.reply = SimpleNamespace(
            returncode=returncode, stdout=stdout, stderr=stderr
        )

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return self.reply


def test_call_runs_commands_without_a_terminal_and_without_a_session_flag(monkeypatch):
    recorder = Recorder(stdout="out")
    monkeypatch.setattr(rig_tiles.subprocess, "run", recorder)
    assert rig_tiles.CLIAdapter("iso")._call("rig", "ps", "--json") == "out"
    assert recorder.calls == [
        (
            ["rig", "ps", "--json"],
            {
                "stdin": rig_tiles.subprocess.DEVNULL,
                "capture_output": True,
                "text": True,
                "check": False,
            },
        )
    ]


@pytest.mark.parametrize(
    "session, expected",
    [
        ("iso", ["herdr", "--session", "iso", "pane", "list"]),
        ("default", ["herdr", "pane", "list"]),
        (None, ["herdr", "pane", "list"]),
        ("", ["herdr", "pane", "list"]),
    ],
)
def test_call_selects_the_herdr_session_only_for_herdr(monkeypatch, session, expected):
    recorder = Recorder()
    monkeypatch.setattr(rig_tiles.subprocess, "run", recorder)
    rig_tiles.CLIAdapter(session)._call("herdr", "pane", "list")
    assert recorder.calls[0][0] == expected


def test_call_failure_names_the_command_and_its_error(monkeypatch):
    monkeypatch.setattr(
        rig_tiles.subprocess, "run", Recorder(returncode=1, stderr=" boom \n")
    )
    with pytest.raises(RuntimeError) as caught:
        rig_tiles.CLIAdapter()._call("herdr", "pane", "list", "--workspace")
    assert str(caught.value) == "herdr pane list failed: boom"


def test_json_failure_names_the_command(monkeypatch):
    monkeypatch.setattr(rig_tiles.subprocess, "run", Recorder(stdout="nope"))
    assert (
        message(rig_tiles.CLIAdapter()._json, "herdr", "pane", "list", "--workspace")
        == "herdr pane list: invalid JSON"
    )


def herdr_replies():
    return {
        ("workspace", "list"): {
            "result": {"workspaces": [{"workspace_id": WORKSPACE, "label": RIG}]}
        },
        ("tab", "list"): {"result": {"tabs": [dict(TAB)]}},
        ("pane", "list"): {"result": {"panes": [{"pane_id": "p1"}]}},
        ("pane", "get"): {"result": {"pane": {"pane_id": "p1", "label": "p.owner"}}},
        ("pane", "process-info"): {
            "result": {"process_info": {"foreground_processes": [{"argv": ["rig"]}]}}
        },
    }


def read_with(replies):
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: deepcopy(replies[args[:2]])
    return adapter.read_herdr()


def test_read_herdr_snapshot_from_valid_replies():
    assert read_with(herdr_replies())["panes"] == [
        {
            "pane_id": "p1",
            "label": "p.owner",
            "processes": [{"args": ["rig"]}],
            "shell_pid": None,
            "foreground_process_group_id": None,
            "report_source": None,
        }
    ]


def test_read_herdr_keeps_foreground_process_group_ids():
    replies = herdr_replies()
    info = replies[("pane", "process-info")]["result"]["process_info"]
    info["shell_pid"] = 101
    info["foreground_process_group_id"] = 101
    pane = read_with(replies)["panes"][0]
    assert pane["shell_pid"] == 101
    assert pane["foreground_process_group_id"] == 101


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "pane process-info: missing or invalid result"),
        ({"result": {}}, "pane process-info: missing or invalid process_info"),
    ],
)
def test_apply_run_names_malformed_fresh_process_reply(reply, expected):
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: reply
    adapter._call = lambda *args: pytest.fail(
        "must not type with malformed process info"
    )
    assert (
        message(adapter.apply, {"kind": "run", "pane_id": "p1", "argv": ["rig"]})
        == expected
    )


def test_apply_run_rejects_missing_foreground_processes_even_with_equal_ids():
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: {
        "result": {
            "process_info": {"shell_pid": 101, "foreground_process_group_id": 101}
        }
    }
    adapter._call = lambda *args: pytest.fail(
        "must not type with malformed process info"
    )
    assert message(
        adapter.apply, {"kind": "run", "pane_id": "p1", "argv": ["rig"]}
    ) == ("pane process-info: missing or invalid foreground_processes")


@pytest.mark.parametrize(
    "corrupt, expected",
    [
        (
            lambda r: r[("workspace", "list")].clear(),
            "workspace list: missing or invalid result",
        ),
        (
            lambda r: r[("workspace", "list")]["result"].clear(),
            "workspace list: missing or invalid workspaces",
        ),
        (
            lambda r: r[("workspace", "list")]["result"]["workspaces"][0].clear(),
            "workspace list: missing or invalid workspace_id",
        ),
        (lambda r: r[("tab", "list")].clear(), "tab list: missing or invalid result"),
        (
            lambda r: r[("tab", "list")]["result"].clear(),
            "tab list: missing or invalid tabs",
        ),
        (lambda r: r[("pane", "list")].clear(), "pane list: missing or invalid result"),
        (
            lambda r: r[("pane", "list")]["result"].clear(),
            "pane list: missing or invalid panes",
        ),
        (
            lambda r: r[("pane", "list")]["result"]["panes"][0].clear(),
            "pane list: missing or invalid pane_id",
        ),
        (lambda r: r[("pane", "get")].clear(), "pane get: missing or invalid result"),
        (
            lambda r: r[("pane", "get")]["result"].clear(),
            "pane get: missing or invalid pane",
        ),
        (
            lambda r: r[("pane", "process-info")].clear(),
            "pane process-info: missing or invalid result",
        ),
    ],
)
def test_read_herdr_names_the_malformed_reply(corrupt, expected):
    replies = herdr_replies()
    corrupt(replies)
    assert message(read_with, replies) == expected


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "tab create: missing or invalid result"),
        ({"result": {}}, "tab create: missing or invalid tab"),
        ({"result": {"tab": {}}}, "tab create: missing or invalid root_pane"),
        (
            {"result": {"tab": {}, "root_pane": {}}},
            "tab create: missing or invalid tab_id",
        ),
        (
            {"result": {"tab": {"tab_id": "t"}, "root_pane": {}}},
            "tab create: missing or invalid pane_id",
        ),
    ],
)
def test_apply_create_tab_names_the_malformed_reply(reply, expected):
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: reply
    action = {"kind": "create_tab", "workspace_id": WORKSPACE, "label": "L"}
    assert message(adapter.apply, action) == expected


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "pane split: missing or invalid result"),
        ({"result": {}}, "pane split: missing or invalid pane"),
        ({"result": {"pane": {}}}, "pane split: missing or invalid pane_id"),
    ],
)
def test_apply_split_names_the_malformed_reply(reply, expected):
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: reply
    assert message(adapter.apply, {"kind": "split", "beside": "p"}) == expected


def test_apply_rejects_an_unknown_action():
    assert (
        message(rig_tiles.CLIAdapter().apply, {"kind": "nope"}) == "unknown action nope"
    )


class Stream:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def __iter__(self):
        return iter(self.lines)


def run_openrig_events(monkeypatch, lines, extra_calls=1):
    requests, wakes = [], queue.Queue()

    def urlopen(request, **kwargs):
        requests.append((request, kwargs))
        if len(requests) == 1:
            return Stream(lines)
        raise StopIteration

    monkeypatch.setattr(rig_tiles.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(rig_tiles.time, "sleep", lambda _: pytest.fail("slept"))
    with pytest.raises(StopIteration):
        rig_tiles._openrig_events(wakes)
    return requests, [wakes.get_nowait() for _ in range(wakes.qsize())]


def test_openrig_events_wake_only_for_seat_changes(monkeypatch):
    lines = [
        b"id:1\n",
        b'data:{"type":"node.launched","canonicalSessionName":"a@r"}\n',
        b"\n",
        b"id:2\n",
        b'data: {"event":"seat.fresh_launched","sessionName":"b@r"}\n',
        b"\n",
        b'data: {"type":"session.stopped"}\n',
        b"\n",
        b'data: {"type":"node.added","canonicalSessionName":"c@r"}\n',
        b"\n",
        b'data: {"type":"node.removed","canonicalSessionName":"d@r"}\n',
        b"\n",
        b"data: not json\n",
        b"\n",
        b'data: {"type":"other","canonicalSessionName":"x@r"}\n',
        b"\n",
        b"\n",
        b"id: 9\n",
        b"\n",
    ]
    requests, wakes = run_openrig_events(monkeypatch, lines)
    assert wakes == [
        ("openrig", ("a@r",)),
        ("openrig", ("b@r",)),
        ("openrig", ()),
        ("openrig", ("c@r",)),
        ("openrig", ("d@r",)),
    ]
    assert [kwargs for _, kwargs in requests] == [{"timeout": 65}, {"timeout": 65}]
    assert requests[1][0].headers == {"Last-event-id": "2"}


def test_openrig_events_wait_five_seconds_after_a_failed_connection(monkeypatch):
    sleeps = []

    def urlopen(*_, **__):
        raise OSError("down")

    def sleep(seconds):
        sleeps.append(seconds)
        raise StopIteration

    monkeypatch.setattr(rig_tiles.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(rig_tiles.time, "sleep", sleep)
    with pytest.raises(StopIteration):
        rig_tiles._openrig_events(queue.Queue())
    assert sleeps == [5]


def test_herdr_socket_path_follows_config_home_and_session(monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", "/cfg")
    assert rig_tiles._herdr_socket(None) == Path("/cfg/herdr/herdr.sock")
    assert rig_tiles._herdr_socket("default") == Path("/cfg/herdr/herdr.sock")
    assert rig_tiles._herdr_socket("iso") == Path("/cfg/herdr/sessions/iso/herdr.sock")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", "/home/u")
    assert rig_tiles._herdr_socket(None) == Path("/home/u/.config/herdr/herdr.sock")


class ScriptedSocket:
    created = []
    lines = [
        b"not json\n",
        STARTED,
        b'{"event":"pane_closed"}\n',
        b'{"event":"pane_exited"}\n',
        b'{"event":"something_else"}\n',
        b'{"event":"pane_agent_detected"}\n',
    ]

    def __init__(self, *args):
        self.args, self.sent, self.path, self.mode = args, [], None, None
        ScriptedSocket.created.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def connect(self, path):
        self.path = path

    def sendall(self, data):
        self.sent.append(data)

    def makefile(self, mode):
        self.mode = mode
        return ScriptedSocket.lines


def test_herdr_events_subscribe_over_the_session_socket(monkeypatch):
    # R9: the subscription names are herdr's dotted names.
    ScriptedSocket.created = []
    sleeps, wakes = [], queue.Queue()

    def sleep(seconds):
        sleeps.append(seconds)
        raise StopIteration

    monkeypatch.setenv("XDG_CONFIG_HOME", "/cfg")
    monkeypatch.setattr(rig_tiles.socket, "socket", ScriptedSocket)
    monkeypatch.setattr(rig_tiles.time, "sleep", sleep)
    with pytest.raises(StopIteration):
        rig_tiles._herdr_events(wakes, SimpleNamespace(herdr_session="iso"))
    (client,) = ScriptedSocket.created
    assert client.args == (rig_tiles.socket.AF_UNIX, rig_tiles.socket.SOCK_STREAM)
    assert client.path == "/cfg/herdr/sessions/iso/herdr.sock"
    assert client.mode == "rb"
    assert client.sent == [
        (
            json.dumps(
                {
                    "id": "rig-tiles",
                    "method": "events.subscribe",
                    "params": {
                        "subscriptions": [
                            {"type": "pane.exited"},
                            {"type": "pane.closed"},
                            {"type": "pane.agent_detected"},
                            {"type": "pane.moved"},
                        ]
                    },
                }
            )
            + "\n"
        ).encode()
    ]
    assert [wakes.get_nowait() for _ in range(wakes.qsize())] == [
        ("herdr-reconnect", ()),
        ("herdr", ()),
        ("herdr", ()),
        ("herdr", ()),
    ]
    assert sleeps == [5]


def test_herdr_events_retry_after_the_socket_fails(monkeypatch):
    class Broken:
        def __init__(self, *_):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def connect(self, _):
            raise OSError("no socket")

    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        raise StopIteration

    monkeypatch.setattr(rig_tiles.socket, "socket", Broken)
    monkeypatch.setattr(rig_tiles.time, "sleep", sleep)
    wakes = queue.Queue()
    with pytest.raises(StopIteration):
        rig_tiles._herdr_events(wakes, SimpleNamespace(herdr_session=None))
    assert (sleeps, wakes.qsize()) == ([5], 0)


class ScriptedWakes:
    """A wake queue whose waits follow a script: wake, empty or stop."""

    def __init__(self, script, extra=()):
        self.script, self.extra, self.items, self.timeouts = (
            list(script),
            list(extra),
            [],
            [],
        )
        self.put_calls = 0

    def put(self, item):
        self.items.append(item)
        self.put_calls += 1
        if self.put_calls == 1:
            self.items.extend(self.extra)

    def get(self, timeout):
        self.timeouts.append(timeout)
        step = self.script.pop(0)
        if step == "stop":
            raise StopIteration
        if step == "empty":
            raise queue.Empty
        return self.items.pop(0)

    def get_nowait(self):
        if not self.items:
            raise queue.Empty
        return self.items.pop(0)


class WatchHarness:
    def __init__(self, monkeypatch, script, extra=(), times=None):
        self.wakes = ScriptedWakes(script, extra)
        self.threads, self.sleeps, self.reconciles, self.printed = [], [], [], []
        self.times = iter(times or range(0, 1000))
        harness = self

        class Thread:
            def __init__(self, target=None, args=(), daemon=None):
                self.record = (target, args, daemon)
                self.started = False
                harness.threads.append(self)

            def start(self):
                self.started = True

        def fake_reconcile(adapter, retries=None, now=0, launched=(), idle=None):
            harness.reconciles.append((adapter, retries, now, set(launched)))
            return {"actions": [{"kind": "run"}], "issues": [{"seat": "s"}]}

        monkeypatch.setattr(rig_tiles.queue, "Queue", lambda: self.wakes)
        monkeypatch.setattr(rig_tiles.threading, "Thread", Thread)
        monkeypatch.setattr(rig_tiles.time, "sleep", self.sleeps.append)
        monkeypatch.setattr(rig_tiles, "reconcile", fake_reconcile)
        monkeypatch.setattr(
            rig_tiles,
            "print",
            lambda *a, **k: self.printed.append((a, k)),
            raising=False,
        )

    def clock(self):
        return next(self.times)


class RowsAdapter:
    def __init__(self, *snapshots):
        self.snapshots = list(snapshots)

    def read_rig_ps(self):
        snapshot = self.snapshots.pop(0)
        if isinstance(snapshot, Exception):
            raise snapshot
        return snapshot


def running_row(role):
    return seat(role)


def test_watch_starts_both_event_threads_and_polls_every_minute(monkeypatch):
    harness = WatchHarness(
        monkeypatch, ["wake", "empty", "stop"], times=[0, 0, 1, 61, 61, 62, 62]
    )
    owner, builder = running_row("owner"), running_row("builder")
    adapter = RowsAdapter([owner], [owner, builder])
    with pytest.raises(StopIteration):
        rig_tiles.watch(adapter, clock=harness.clock)
    assert [(t.record, t.started) for t in harness.threads] == [
        ((rig_tiles._openrig_events, (harness.wakes,), True), True),
        ((rig_tiles._herdr_events, (harness.wakes, adapter), True), True),
    ]
    assert harness.wakes.timeouts == [60, 0, 59]
    assert harness.sleeps == [0.5, 0.5]
    retries = harness.reconciles[0][1]
    assert retries == {} and harness.reconciles[1][1] is retries
    assert [
        (adapter_, now, launched) for adapter_, _, now, launched in harness.reconciles
    ] == [
        (adapter, 1, {"p-owner@tile-test"}),
        (adapter, 62, {"p-builder@tile-test"}),
    ]
    assert [(a[0], k) for a, k in harness.printed] == [
        (
            json.dumps(
                {
                    "wake": ["startup"],
                    "actions": [{"kind": "run"}],
                    "issues": [{"seat": "s"}],
                }
            ),
            {"flush": True},
        ),
        (
            json.dumps(
                {
                    "wake": ["poll"],
                    "actions": [{"kind": "run"}],
                    "issues": [{"seat": "s"}],
                }
            ),
            {"flush": True},
        ),
    ]


def test_watch_merges_every_pending_wake_into_one_pass(monkeypatch):
    extra = [("openrig", ("x@r",)), ("herdr", ())]
    harness = WatchHarness(monkeypatch, ["wake", "stop"], extra=extra)
    owner = running_row("owner")
    with pytest.raises(StopIteration):
        rig_tiles.watch(RowsAdapter([owner]), clock=harness.clock)
    assert harness.reconciles[0][3] == {"p-owner@tile-test", "x@r"}
    assert json.loads(harness.printed[0][0][0])["wake"] == [
        "herdr",
        "openrig",
        "startup",
    ]


def test_watch_reports_a_failed_pass_and_keeps_watching(monkeypatch):
    harness = WatchHarness(monkeypatch, ["wake", "empty", "stop"])
    adapter = RowsAdapter(ValueError("boom"), [running_row("owner")])
    with pytest.raises(StopIteration):
        rig_tiles.watch(adapter, clock=harness.clock)
    assert harness.printed[0] == (
        ("rig-tiles: boom",),
        {"file": rig_tiles.sys.stderr, "flush": True},
    )
    assert len(harness.reconciles) == 1


def test_watch_stop_runs_one_pass_and_names_the_wake(monkeypatch):
    calls = []

    def fake_reconcile(adapter, retries=None, now=0, launched=()):
        calls.append((adapter, retries, now))
        return {"actions": [], "issues": []}

    monkeypatch.setattr(rig_tiles, "reconcile", fake_reconcile)
    monkeypatch.setattr(rig_tiles.time, "monotonic", lambda: 7)
    adapter = object()
    assert rig_tiles.watch(adapter, stop=lambda: True) == {
        "actions": [],
        "issues": [],
        "wake": "herdr-reconnect",
    }
    assert calls == [(adapter, None, 7)]
    assert (
        rig_tiles.watch(adapter, clock=lambda: 3, stop=lambda: True)["wake"]
        == "herdr-reconnect"
    )
    assert calls[1] == (adapter, None, 3)


def test_main_hands_off_to_the_dev_container_with_the_same_arguments(monkeypatch):
    recorder = Recorder(returncode=3)
    monkeypatch.setattr(rig_tiles, "_inside_dev", lambda: False)
    monkeypatch.setattr(rig_tiles.subprocess, "run", recorder)
    monkeypatch.setenv("PATH", "/p")
    assert rig_tiles.main(["status"]) == 3
    monkeypatch.setattr(rig_tiles.sys, "argv", ["rig-tiles", "watch"])
    assert rig_tiles.main() == 3
    script = rig_tiles.os.path.realpath(rig_tiles.__file__)
    assert recorder.calls == [
        (
            ["distrobox", "enter", "dev", "--", "env", "PATH=/p", script, "status"],
            {"check": False},
        ),
        (
            ["distrobox", "enter", "dev", "--", "env", "PATH=/p", script, "watch"],
            {"check": False},
        ),
    ]


def test_main_runs_in_place_when_given_an_adapter_or_inside_dev(monkeypatch, capsys):
    monkeypatch.setattr(
        rig_tiles.subprocess, "run", lambda *a, **k: pytest.fail("handed off")
    )
    monkeypatch.setattr(rig_tiles, "_inside_dev", lambda: False)
    assert rig_tiles.main(["status"], adapter=FakeAdapter()) == 0
    monkeypatch.setattr(rig_tiles, "_inside_dev", lambda: True)
    assert rig_tiles.main(["status"], adapter=FakeAdapter()) == 0
    assert capsys.readouterr().out.splitlines() == ["[]", "[]"]


def test_main_builds_the_cli_adapter_from_the_herdr_session_variable(
    monkeypatch, capsys
):
    made = []

    def build(session):
        made.append(session)
        return FakeAdapter()

    monkeypatch.setattr(rig_tiles, "_inside_dev", lambda: True)
    monkeypatch.setattr(rig_tiles, "CLIAdapter", build)
    monkeypatch.setenv("RIG_TILES_HERDR_SESSION", "iso")
    assert rig_tiles.main(["status"]) == 0
    monkeypatch.delenv("RIG_TILES_HERDR_SESSION")
    assert rig_tiles.main(["status"]) == 0
    assert made == ["iso", None]


def test_main_prints_reconcile_and_status_results_as_json(monkeypatch, capsys):
    monkeypatch.setattr(rig_tiles.time, "monotonic", lambda: 0)
    assert rig_tiles.main(["reconcile"], adapter=FakeAdapter()) == 0
    printed = json.loads(capsys.readouterr().out)
    assert sorted(printed) == ["actions", "issues"]
    assert printed["issues"] == []
    assert [a["kind"] for a in printed["actions"]][:2] == ["create_tab", "split"]
    state = actual([pane("p.owner")], [dict(TAB)])
    assert rig_tiles.main(["status"], adapter=FakeAdapter(state=state)) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"seat": "p.builder", "reason": "missing tile"}
    ]


def test_main_runs_the_watch_loop_for_watch_mode(monkeypatch):
    seen = []
    adapter = FakeAdapter()
    monkeypatch.setattr(rig_tiles, "watch", seen.append)
    assert rig_tiles.main(["watch"], adapter=adapter) == 0
    assert seen == [adapter]


def test_main_rejects_an_unknown_mode(capsys):
    with pytest.raises(SystemExit) as caught:
        rig_tiles.main(["bogus"], adapter=FakeAdapter())
    assert caught.value.code == 2
    assert "usage: rig-tiles" in capsys.readouterr().err


def test_main_reports_a_failed_pass_on_stderr(monkeypatch, capsys):
    fake = FakeAdapter()
    fake.fail_daemon = True
    assert rig_tiles.main(["status"], adapter=fake) == 1
    captured = capsys.readouterr()
    assert (captured.out, captured.err) == ("", "rig-tiles: 127.0.0.1:7433 refused\n")


def test_inside_dev_reads_the_container_marker(monkeypatch):
    seen = []

    class Marker:
        text = 'name="dev"\n'

        def __init__(self, path):
            seen.append(path)

        def read_text(self):
            if isinstance(Marker.text, Exception):
                raise Marker.text
            return Marker.text

    monkeypatch.setattr(rig_tiles, "Path", Marker)
    assert rig_tiles._inside_dev() is True
    Marker.text = 'name="other"\n'
    assert rig_tiles._inside_dev() is False
    Marker.text = OSError("missing")
    assert rig_tiles._inside_dev() is False
    assert seen == ["/run/.containerenv"] * 3


def test_plan_and_reconcile_schedule_the_first_repair_from_time_zero():
    state = actual([pane("p.owner", running=False), pane("p.builder")], [dict(TAB)])
    state["panes"][0]["report_source"] = None
    retries = {}
    rig_tiles.plan(desired_of(), state, retries, launched=("p-owner@tile-test",))
    assert retries == {"pane-p.owner": {"count": 1, "next": 30}}
    retries = {}
    rig_tiles.reconcile(
        FakeAdapter(state=state), retries, launched=("p-owner@tile-test",)
    )
    assert retries["pane-p.owner"] == {"count": 1, "next": 30}


def test_plan_identifies_an_unlabelled_pane_by_its_attach_process():
    attached = pane("", "t1", True, "loose", True)
    attached["processes"] = [
        {"args": ["rig", "terminal", "attach", "p-owner@tile-test"]}
    ]
    state = actual([attached, pane("p.builder")], [dict(TAB)])
    result = rig_tiles.plan(desired_of(), state)
    assert result["issues"] == [] and result["actions"] == []


class MalformedReplies(FakeAdapter):
    def __init__(self, replies):
        super().__init__(state=actual([], []))
        self.replies = replies

    def apply(self, action):
        super().apply(action)
        return self.replies[action["kind"]]


@pytest.mark.parametrize(
    "replies, expected",
    [
        ({"create_tab": {"tab_id": "t"}}, "create_tab: missing or invalid pane_id"),
        ({"create_tab": {"pane_id": "p"}}, "create_tab: missing or invalid tab_id"),
        (
            {
                "create_tab": {"tab_id": "t1", "pane_id": "root-t1"},
                "rename_pane": {},
                "run": {},
                "split": {},
            },
            "split: missing or invalid pane_id",
        ),
    ],
)
def test_reconcile_names_a_malformed_adapter_reply(replies, expected):
    assert message(rig_tiles.reconcile, MalformedReplies(replies)) == expected


def test_main_reconcile_passes_the_monotonic_clock(monkeypatch, capsys):
    seen = []

    def fake_reconcile(adapter, retries=None, now=None, launched=()):
        seen.append(now)
        return {"actions": [], "issues": []}

    monkeypatch.setattr(rig_tiles, "reconcile", fake_reconcile)
    monkeypatch.setattr(rig_tiles.time, "monotonic", lambda: 42)
    assert rig_tiles.main(["reconcile"], adapter=FakeAdapter()) == 0
    assert seen == [42]


class Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self, *_):
        return self.body


def test_api_reads_json_from_the_local_daemon(monkeypatch):
    seen = []

    def urlopen(url, timeout):
        seen.append((url, timeout))
        return Reply(b'{"ok": true}')

    monkeypatch.setattr(rig_tiles.urllib.request, "urlopen", urlopen)
    assert rig_tiles.CLIAdapter()._api("/api/x") == {"ok": True}
    assert seen == [("http://127.0.0.1:7433/api/x", 5)]


def test_api_names_the_path_when_the_daemon_is_unreachable(monkeypatch):
    def urlopen(*_, **__):
        raise rig_tiles.urllib.error.URLError("refused")

    monkeypatch.setattr(rig_tiles.urllib.request, "urlopen", urlopen)
    with pytest.raises(ConnectionError) as caught:
        rig_tiles.CLIAdapter()._api("/api/x")
    assert str(caught.value) == "127.0.0.1:7433 /api/x: <urlopen error refused>"


def test_read_rig_ps_runs_the_listing_and_checks_its_shape(monkeypatch):
    recorder = Recorder(stdout="[1]")
    monkeypatch.setattr(rig_tiles.subprocess, "run", recorder)
    assert rig_tiles.CLIAdapter().read_rig_ps() == [1]
    assert recorder.calls[0][0] == ["rig", "ps", "--nodes", "-A", "--json"]
    monkeypatch.setattr(rig_tiles.subprocess, "run", Recorder(stdout="{}"))
    assert message(rig_tiles.CLIAdapter().read_rig_ps) == "rig ps: expected list"
    monkeypatch.setattr(
        rig_tiles.subprocess, "run", Recorder(returncode=1, stderr="down")
    )
    with pytest.raises(ConnectionError) as caught:
        rig_tiles.CLIAdapter().read_rig_ps()
    assert str(caught.value) == "127.0.0.1:7433: rig ps --nodes failed: down"


def test_read_rig_nodes_and_graph_use_the_rig_paths():
    paths = []
    adapter = rig_tiles.CLIAdapter()
    adapter._api = lambda path: paths.append(path) or []
    assert adapter.read_rig_nodes("r1") == []
    adapter.read_rig_graph("r1")
    assert paths == ["/api/rigs/r1/nodes", "/api/rigs/r1/graph"]
    adapter._api = lambda path: {}
    assert message(adapter.read_rig_nodes, "r1") == "/nodes: expected list"


# Slice 03: a report belongs to one agent process, a tile running the wrong
# agent is reported, and herdr's event subscription is confirmed before use.

REPORT_ARGV = [
    "env",
    "HERDR_AGENT=claude",
    "rig",
    "terminal",
    "attach",
    "p-owner@tile-test",
]
REPORT = {"kind": "report", "pane_id": "p1", "agent": "claude", "argv": REPORT_ARGV}
OWNER_TAB = {"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner"}


def pgid_adapter(monkeypatch, pgid, report_code=0):
    """A CLIAdapter over a scripted herdr whose agent pgid the test can change."""
    state = {"pgid": pgid, "pane": True}
    calls = []

    def replies():
        info = {
            "shell_pid": 100,
            "foreground_processes": [
                {"argv": ["rig", "terminal", "attach", "p-owner@tile-test"]}
            ],
        }
        if state["pgid"] is not None:
            info["foreground_process_group_id"] = state["pgid"]
        return {
            ("workspace", "list"): {
                "workspaces": [{"workspace_id": WORKSPACE, "label": RIG}]
            },
            ("tab", "list", "--workspace", WORKSPACE): {"tabs": [dict(OWNER_TAB)]},
            ("pane", "list", "--workspace", WORKSPACE): {
                "panes": [{"pane_id": "p1"}] if state["pane"] else []
            },
            ("pane", "get", "p1"): {
                "pane": {
                    "pane_id": "p1",
                    "tab_id": "t1",
                    "workspace_id": WORKSPACE,
                    "label": "p.owner",
                    "agent": "claude",
                }
            },
            ("pane", "process-info", "--pane", "p1"): {"process_info": info},
        }

    def fake_run(command, **_kwargs):
        args = tuple(command[3:])
        calls.append(args)
        if args[:2] == ("pane", "report-agent-session"):
            return SimpleNamespace(returncode=report_code, stdout="", stderr="refused")
        payload = {"result": replies()[args]}
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    return rig_tiles.CLIAdapter("rig-tiles-test"), calls, state


def p1_source(adapter):
    (found,) = adapter.read_herdr()["panes"]
    return found["report_source"]


def test_r1_report_is_not_kept_for_a_new_agent_process(monkeypatch):
    adapter, _calls, state = pgid_adapter(monkeypatch, 500)
    adapter.apply(REPORT)
    state["pgid"] = 600
    snapshot = adapter.read_herdr()
    assert snapshot["panes"][0]["report_source"] is None
    assert rig_tiles.plan(desired_of([seat("owner")]), snapshot)["actions"] == [REPORT]


def test_r2_report_holds_while_the_same_agent_process_runs(monkeypatch):
    adapter, _calls, _state = pgid_adapter(monkeypatch, 500)
    adapter.apply(REPORT)
    assert p1_source(adapter) == "rig-tiles"
    snapshot = adapter.read_herdr()
    assert snapshot["panes"][0]["report_source"] == "rig-tiles"
    assert rig_tiles.plan(desired_of([seat("owner")]), snapshot) == {
        "actions": [],
        "issues": [],
    }


def test_r3_report_records_the_process_read_inside_apply(monkeypatch):
    adapter, calls, state = pgid_adapter(monkeypatch, 500)
    (action,) = rig_tiles.plan(desired_of([seat("owner")]), adapter.read_herdr())[
        "actions"
    ]
    assert action == REPORT
    state["pgid"] = 700
    calls.clear()
    adapter.apply(action)
    applied = list(calls)
    assert p1_source(adapter) == "rig-tiles"
    state["pgid"] = 500
    assert p1_source(adapter) is None
    assert applied == [
        ("pane", "process-info", "--pane", "p1"),
        (
            "pane",
            "report-agent-session",
            "--source",
            "rig-tiles",
            "--agent",
            "claude",
            "p1",
            "--",
            *REPORT_ARGV,
        ),
    ]


def test_r4_report_without_a_process_group_is_not_kept(monkeypatch):
    adapter, _calls, _state = pgid_adapter(monkeypatch, None)
    adapter.apply(REPORT)
    assert p1_source(adapter) is None


def test_r5_refused_report_records_nothing(monkeypatch):
    adapter, _calls, _state = pgid_adapter(monkeypatch, 500, report_code=1)
    with pytest.raises(rig_tiles.HerdrCommandError):
        adapter.apply(REPORT)
    assert not adapter.reported
    assert p1_source(adapter) is None


def test_report_of_process_group_zero_is_kept(monkeypatch):
    adapter, _calls, _state = pgid_adapter(monkeypatch, 0)
    adapter.apply(REPORT)
    assert p1_source(adapter) == "rig-tiles"


def test_reported_pane_that_vanished_is_skipped(monkeypatch):
    adapter, _calls, state = pgid_adapter(monkeypatch, 500)
    adapter.apply(REPORT)
    state["pane"] = False
    assert adapter.read_herdr()["panes"] == []


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "pane process-info: missing or invalid result"),
        ({"result": {}}, "pane process-info: missing or invalid process_info"),
    ],
)
def test_report_needs_a_valid_process_reading(reply, expected):
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: deepcopy(reply)
    adapter._call = lambda *args: pytest.fail("reported without a process reading")
    assert message(adapter.apply, REPORT) == expected
    assert not adapter.reported


def owner_plan(runtime, agent, idle, retries=None, now=100):
    found = pane("p.owner")
    found["agent"] = agent
    if idle:
        found["processes"] = [{"args": ["bash"]}]
        found["foreground_process_group_id"] = found["shell_pid"]
    return rig_tiles.plan(
        desired_of([seat("owner", runtime=runtime)]),
        actual([found], [dict(OWNER_TAB)]),
        retries if retries is not None else {},
        now=now,
        launched=("p-owner@tile-test",),
    )


@pytest.mark.parametrize("idle", [False, True], ids=["attached", "idle"])
def test_r6_tile_running_the_wrong_agent_is_reported(idle):
    retries = {}
    expected = (
        {"actions": [], "issues": [{"seat": "p.owner", "reason": "pane agent differs"}]}
        if idle
        else {
            "actions": [
                {
                    "kind": "end_attach",
                    "pane_id": "pane-p.owner",
                    "session": "p-owner@tile-test",
                }
            ],
            "issues": [],
        }
    )
    assert owner_plan("codex", "claude", idle, retries, now=100) == expected
    assert owner_plan("codex", "claude", idle, retries, now=200) == expected


def test_r7_tile_without_a_known_agent_keeps_todays_plan():
    assert owner_plan("codex", None, idle=False) == {"actions": [], "issues": []}
    assert owner_plan("codex", None, idle=True) == {
        "actions": [
            {
                "kind": "run",
                "pane_id": "pane-p.owner",
                "argv": [
                    "env",
                    "HERDR_AGENT=codex",
                    "rig",
                    "terminal",
                    "attach",
                    "p-owner@tile-test",
                ],
            }
        ],
        "issues": [{"seat": "p.owner", "reason": "tile not attached"}],
    }


def test_r8_runtime_without_an_expected_agent_keeps_todays_plan():
    assert owner_plan("terminal", "claude", idle=False) == {
        "actions": [],
        "issues": [],
    }
    assert owner_plan("terminal", "claude", idle=True) == {
        "actions": [
            {
                "kind": "run",
                "pane_id": "pane-p.owner",
                "argv": ["rig", "terminal", "attach", "p-owner@tile-test"],
            }
        ],
        "issues": [{"seat": "p.owner", "reason": "tile not attached"}],
    }


def test_status_names_an_idle_unattached_tile():
    row = seat("owner")
    fake = FakeAdapter(
        rows=[row], state=actual([pane("p.owner", running=False)], [dict(OWNER_TAB)])
    )
    assert rig_tiles.status(fake) == [
        {"seat": "p.owner", "reason": "tile not attached"}
    ]


@pytest.mark.parametrize(
    "retry, expected",
    [
        ({"count": 3, "next": 0}, ["tile not attached", "attach keeps exiting"]),
        ({"count": 1, "next": 200}, ["tile not attached"]),
    ],
)
def test_unattached_tile_is_named_while_retry_waits_or_exhausts(retry, expected):
    retries = {"pane-p.owner": retry}
    result = rig_tiles.plan(
        desired_of([seat("owner", runtime="codex")]),
        actual([pane("p.owner", running=False)], [dict(OWNER_TAB)]),
        retries,
        now=100,
    )
    assert result["actions"] == []
    assert [issue["reason"] for issue in result["issues"]] == expected


@pytest.mark.parametrize("mode", ["busy", "unknown", "different"])
def test_unattached_issue_excludes_other_pane_states(mode):
    found = pane("p.owner", running=False)
    if mode == "busy":
        found["foreground_process_group_id"] = 202
    elif mode == "unknown":
        found["processes"] = [{"args": [], "unknown": True}]
    else:
        found["agent"] = "claude"
    result = rig_tiles.plan(
        desired_of([seat("owner", runtime="codex")]),
        actual([found], [dict(OWNER_TAB)]),
    )
    assert "tile not attached" not in [issue["reason"] for issue in result["issues"]]


def test_wrong_attached_agent_is_ended_and_next_pass_reattaches_immediately():
    retries = {}
    found = pane("p.owner")
    result = rig_tiles.plan(
        desired_of([seat("owner", runtime="codex")]),
        actual([found], [dict(OWNER_TAB)]),
        retries,
        now=100,
    )
    assert result == {
        "actions": [
            {
                "kind": "end_attach",
                "pane_id": "pane-p.owner",
                "session": "p-owner@tile-test",
            }
        ],
        "issues": [],
    }
    assert retries == {"pane-p.owner": {"count": 0, "next": 100}}
    found["processes"] = [{"args": ["bash"]}]
    found["foreground_process_group_id"] = 101
    found["agent"] = None
    next_pass = rig_tiles.plan(
        desired_of([seat("owner", runtime="codex")]),
        actual([found], [dict(OWNER_TAB)]),
        retries,
        now=100,
    )
    assert next_pass["actions"] == [
        {
            "kind": "run",
            "pane_id": "pane-p.owner",
            "argv": [
                "env",
                "HERDR_AGENT=codex",
                "rig",
                "terminal",
                "attach",
                "p-owner@tile-test",
            ],
        }
    ]


def test_wrong_attached_agent_resets_retry_for_immediate_reattach():
    retries = {"pane-p.owner": {"count": 2, "next": 200}}
    found = pane("p.owner")
    rig_tiles.plan(
        desired_of([seat("owner", runtime="codex")]),
        actual([found], [dict(OWNER_TAB)]),
        retries,
        now=100,
    )
    found["processes"] = [{"args": ["bash"]}]
    found["foreground_process_group_id"] = 101
    found["agent"] = None
    next_pass = rig_tiles.plan(
        desired_of([seat("owner", runtime="codex")]),
        actual([found], [dict(OWNER_TAB)]),
        retries,
        now=100,
    )
    assert [action["kind"] for action in next_pass["actions"]] == ["run"]


def test_wrong_agent_in_shell_attach_form_is_ended():
    found = pane("p.owner")
    found["processes"] = [
        {"args": ["sh", "-c", "attach", "openrig-tile", "p-owner@tile-test"]}
    ]
    result = rig_tiles.plan(
        desired_of([seat("owner", runtime="codex")]), actual([found], [dict(OWNER_TAB)])
    )
    assert result == {
        "actions": [
            {
                "kind": "end_attach",
                "pane_id": "pane-p.owner",
                "session": "p-owner@tile-test",
            }
        ],
        "issues": [],
    }


def test_ending_one_attach_still_reports_the_next_seat():
    owner = pane("p.owner")
    builder = pane("p.builder", reported=False)
    result = rig_tiles.plan(
        desired_of([seat("owner", runtime="codex"), seat("builder")]),
        actual([owner, builder], [dict(TAB)]),
    )
    assert result == {
        "actions": [
            {
                "kind": "end_attach",
                "pane_id": "pane-p.owner",
                "session": "p-owner@tile-test",
            },
            {
                "kind": "report",
                "pane_id": "pane-p.builder",
                "agent": "claude",
                "argv": [
                    "env",
                    "HERDR_AGENT=claude",
                    "rig",
                    "terminal",
                    "attach",
                    "p-builder@tile-test",
                ],
            },
        ],
        "issues": [],
    }


@pytest.mark.parametrize(
    "runtime, agent, idle, expected",
    [
        (
            "claude-code",
            "claude",
            False,
            {
                "actions": [
                    {
                        "kind": "report",
                        "pane_id": "pane-p.owner",
                        "agent": "claude",
                        "argv": [
                            "env",
                            "HERDR_AGENT=claude",
                            "rig",
                            "terminal",
                            "attach",
                            "p-owner@tile-test",
                        ],
                    }
                ],
                "issues": [],
            },
        ),
        ("codex", None, False, {"actions": [], "issues": []}),
        (
            "codex",
            "claude",
            True,
            {
                "actions": [],
                "issues": [{"seat": "p.owner", "reason": "pane agent differs"}],
            },
        ),
        ("terminal", "claude", False, {"actions": [], "issues": []}),
    ],
    ids=["same-agent", "attached-no-agent", "idle-differs", "terminal"],
)
def test_attach_that_matches_or_cannot_differ_is_not_ended(
    runtime, agent, idle, expected
):
    found = pane("p.owner", reported=False)
    found["agent"] = agent
    if idle:
        found["processes"] = [{"args": ["bash"]}]
        found["foreground_process_group_id"] = found["shell_pid"]
    retries = {}
    result = rig_tiles.plan(
        desired_of([seat("owner", runtime=runtime)]),
        actual([found], [dict(OWNER_TAB)]),
        retries,
        now=100,
    )
    assert result == expected
    assert "end_attach" not in [action["kind"] for action in result["actions"]]


def test_fake_adapter_end_attach_returns_to_idle_shell():
    fake = FakeAdapter(state=actual([pane("p.owner")], [dict(OWNER_TAB)]))
    fake.apply(
        {
            "kind": "end_attach",
            "pane_id": "pane-p.owner",
            "session": "p-owner@tile-test",
        }
    )
    found = fake.state["panes"][0]
    assert found["processes"] == [{"args": ["bash"]}]
    assert found["foreground_process_group_id"] == found["shell_pid"]
    assert found["agent"] is None


def apply_end_attach(adapter, action):
    try:
        return adapter.apply(action)
    except ValueError as error:
        return {"unsupported": str(error)}


@pytest.mark.parametrize(
    "fresh",
    ["shell", "other-session", "same-group", "group-one", "no-group", "no-shell"],
)
def test_end_attach_skips_a_changed_or_unsafe_process(monkeypatch, fresh):
    calls = []
    adapter = rig_tiles.CLIAdapter()

    def read(*args):
        calls.append(args)
        group = {"shell": 101, "same-group": 101, "group-one": 1, "no-group": None}
        argv = (
            ["bash"]
            if fresh == "shell"
            else [
                "rig",
                "terminal",
                "attach",
                "other@tile-test" if fresh == "other-session" else "p-owner@tile-test",
            ]
        )
        return {
            "result": {
                "process_info": {
                    "shell_pid": None if fresh == "no-shell" else 101,
                    "foreground_process_group_id": group.get(fresh, 202),
                    "foreground_processes": [{"argv": argv}],
                }
            }
        }

    monkeypatch.setattr(adapter, "_herdr", read)
    monkeypatch.setattr(
        rig_tiles.os, "kill", lambda *args: pytest.fail("signalled a changed pane")
    )
    assert apply_end_attach(
        adapter, {"kind": "end_attach", "pane_id": "p1", "session": "p-owner@tile-test"}
    ) == {"skipped": "pane changed"}
    assert calls == [("pane", "process-info", "--pane", "p1")]


@pytest.mark.parametrize("ends", [True, False])
def test_end_attach_signals_once_and_waits_for_shell(monkeypatch, ends):
    adapter = rig_tiles.CLIAdapter()
    signals, sleeps = [], []
    reads = 0
    ticks = iter([0, 0.2, 0.4, 5.0, 5.0])

    def read(*args):
        nonlocal reads
        reads += 1
        group = 101 if ends and reads > 1 else 202
        argv = (
            ["bash"]
            if group == 101
            else ["rig", "terminal", "attach", "p-owner@tile-test"]
        )
        return {
            "result": {
                "process_info": {
                    "shell_pid": 101,
                    "foreground_process_group_id": group,
                    "foreground_processes": [{"argv": argv}],
                }
            }
        }

    monkeypatch.setattr(adapter, "_herdr", read)
    monkeypatch.setattr(rig_tiles.os, "kill", lambda *args: signals.append(args))
    monkeypatch.setattr(rig_tiles.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(rig_tiles.time, "sleep", sleeps.append)
    assert apply_end_attach(
        adapter, {"kind": "end_attach", "pane_id": "p1", "session": "p-owner@tile-test"}
    ) == {"ended": ends}
    assert signals == [(-202, rig_tiles.signal.SIGTERM)]
    assert all(seconds <= 5 for seconds in sleeps)


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "pane process-info: missing or invalid result"),
        ({"result": {}}, "pane process-info: missing or invalid process_info"),
    ],
    ids=["no-result", "no-process-info"],
)
def test_end_attach_needs_a_valid_process_reading(monkeypatch, reply, expected):
    adapter = rig_tiles.CLIAdapter()
    monkeypatch.setattr(adapter, "_herdr", lambda *args: reply)
    monkeypatch.setattr(
        rig_tiles.os, "kill", lambda *args: pytest.fail("signalled without a reading")
    )
    assert apply_end_attach(
        adapter, {"kind": "end_attach", "pane_id": "p1", "session": "p-owner@tile-test"}
    ) == {"unsupported": expected}


def test_end_attach_polls_every_fifth_of_a_second_until_the_limit(monkeypatch):
    # Group 2 is the lowest group that may be signalled. The attach is still in
    # front at 4.5 seconds and gone at the next poll, 0.2 seconds later.
    adapter = rig_tiles.CLIAdapter()
    signals, sleeps = [], []
    reads = 0
    ticks = iter([0, 4.5])

    def read(*args):
        nonlocal reads
        reads += 1
        group = 101 if reads > 2 else 2
        argv = (
            ["bash"]
            if group == 101
            else ["rig", "terminal", "attach", "p-owner@tile-test"]
        )
        return {
            "result": {
                "process_info": {
                    "shell_pid": 101,
                    "foreground_process_group_id": group,
                    "foreground_processes": [{"argv": argv}],
                }
            }
        }

    monkeypatch.setattr(adapter, "_herdr", read)
    monkeypatch.setattr(rig_tiles.os, "kill", lambda *args: signals.append(args))
    monkeypatch.setattr(rig_tiles.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(rig_tiles.time, "sleep", sleeps.append)
    assert apply_end_attach(
        adapter, {"kind": "end_attach", "pane_id": "p1", "session": "p-owner@tile-test"}
    ) == {"ended": True}
    assert signals == [(-2, rig_tiles.signal.SIGTERM)]
    assert sleeps == [0.2]
    assert reads == 3


def test_end_attach_wakes_watch_before_poll(monkeypatch):
    harness = WatchHarness(monkeypatch, ["wake", "wake", "stop"])
    scripted_get = harness.wakes.get

    def get_or_poll(timeout):
        try:
            return scripted_get(timeout)
        except IndexError:
            return "poll", ()

    harness.wakes.get = get_or_poll
    seen = 0

    def reconcile(adapter, retries=None, now=0, launched=(), idle=None):
        nonlocal seen
        seen += 1
        return {"actions": [{"kind": "end_attach"}] if seen == 1 else [], "issues": []}

    monkeypatch.setattr(rig_tiles, "reconcile", reconcile)
    with pytest.raises(StopIteration):
        rig_tiles.watch(
            SimpleNamespace(read_rig_ps=lambda: [seat("owner")]),
            clock=harness.clock,
        )
    assert json.loads(harness.printed[1][0][0])["wake"] == ["end_attach"]
    assert harness.wakes.timeouts[1] < 60


def run_events(monkeypatch, lines):
    ScriptedSocket.created = []
    monkeypatch.setattr(ScriptedSocket, "lines", lines)
    sleeps, wakes = [], queue.Queue()

    def sleep(seconds):
        sleeps.append(seconds)
        raise StopIteration

    monkeypatch.setenv("XDG_CONFIG_HOME", "/cfg")
    monkeypatch.setattr(rig_tiles.socket, "socket", ScriptedSocket)
    monkeypatch.setattr(rig_tiles.time, "sleep", sleep)
    with pytest.raises(StopIteration):
        rig_tiles._herdr_events(wakes, SimpleNamespace(herdr_session=None))
    return [wakes.get_nowait() for _ in range(wakes.qsize())], sleeps


def test_r10_confirmed_subscription_wakes_on_pane_events(monkeypatch):
    wakes, sleeps = run_events(
        monkeypatch,
        [
            STARTED,
            b'{"event":"pane_closed"}\n',
            b'{"event":"pane_exited"}\n',
            b'{"event":"something_else"}\n',
            b'{"event":"pane_agent_detected"}\n',
        ],
    )
    assert wakes == [
        ("herdr-reconnect", ()),
        ("herdr", ()),
        ("herdr", ()),
        ("herdr", ()),
    ]
    assert sleeps == [5]


def test_herdr_events_skip_noise_around_the_confirmation(monkeypatch):
    wakes, _sleeps = run_events(
        monkeypatch,
        [
            b"not json\n",
            STARTED,
            b"{bad json\n",
            b'{"event":"pane_agent_detected","released":true}\n',
        ],
    )
    assert wakes == [("herdr-reconnect", ()), ("herdr", ())]


def test_herdr_events_need_their_own_confirmation(monkeypatch):
    wakes, sleeps = run_events(
        monkeypatch,
        [
            b'{"id":"other","result":{"type":"subscription_started"}}\n',
            b'{"id":"rig-tiles","result":{"type":"something_else"}}\n',
            b'{"id":"rig-tiles","result":"subscription_started"}\n',
            b'{"id":"rig-tiles"}\n',
        ],
    )
    assert wakes == []
    assert sleeps == [5]


def test_r11_refused_subscription_logs_herdrs_message(monkeypatch, capsys):
    wakes, sleeps = run_events(monkeypatch, [REFUSED])
    assert wakes == []
    assert sleeps == [5]
    (line,) = capsys.readouterr().err.splitlines()
    assert "invalid request: unknown variant `pane_exited`" in line


def test_refusal_log_line_is_rig_tiles_and_herdrs_message_alone(monkeypatch, capsys):
    run_events(monkeypatch, [REFUSED])
    assert capsys.readouterr().err == (
        "rig-tiles: herdr refused the event subscription: "
        "invalid request: unknown variant `pane_exited`\n"
    )


def test_refused_subscription_stops_reading_the_stream(monkeypatch, capsys):
    wakes, sleeps = run_events(
        monkeypatch, [REFUSED, STARTED, b'{"event":"pane_exited"}\n']
    )
    assert wakes == []
    assert sleeps == [5]
    assert len(capsys.readouterr().err.splitlines()) == 1


def test_refusal_without_an_error_object_is_still_logged(monkeypatch, capsys):
    wakes, _sleeps = run_events(
        monkeypatch, [b'{"id":"rig-tiles","error":"subscriptions closed"}\n']
    )
    assert wakes == []
    (line,) = capsys.readouterr().err.splitlines()
    assert "subscriptions closed" in line


def test_r12_stream_closed_before_a_reply_wakes_nothing(monkeypatch):
    wakes, sleeps = run_events(monkeypatch, [])
    assert wakes == []
    assert sleeps == [5]


# --- Slice 04: pod workspaces (W1 to W20) ---


def tile(logical, tab, workspace, pane_id=None, **kwargs):
    one = pane(logical, tab, pane_id=pane_id, **kwargs)
    one["workspace_id"] = workspace
    return one


def declare(monkeypatch, tmp_path, text):
    path = tmp_path / "workspaces.toml"
    path.write_text(text)
    monkeypatch.setenv("RIG_TILES_WORKSPACES", str(path))
    return path


Q_HOME = '[tile-test]\nq = "Q home"\n'
RIG_W = {"workspace_id": "w1", "label": RIG}
Q_W = {"workspace_id": "w2", "label": "Q home"}


class WorkspaceFake(FakeAdapter):
    """FakeAdapter whose herdr has several workspaces and moves panes between them."""

    def __init__(self, rows=None, nodes=None, graph=None, state=None, rigs=None):
        super().__init__(rows, nodes, graph, state)
        self.rigs = rigs or {}
        self.fail_move = None
        self.count = 0

    def read_rig_nodes(self, rig_id):
        if rig_id in self.rigs:
            return deepcopy(self.rigs[rig_id][0])
        return super().read_rig_nodes(rig_id)

    def read_rig_graph(self, rig_id):
        if rig_id in self.rigs:
            return deepcopy(self.rigs[rig_id][1])
        return super().read_rig_graph(rig_id)

    def _new(self, prefix):
        self.count += 1
        return f"{prefix}{self.count}"

    def _tab(self, workspace, label):
        tab_id = self._new("nt")
        self.state["tabs"].append(
            {"tab_id": tab_id, "workspace_id": workspace, "label": label}
        )
        return tab_id

    def _workspace(self, label):
        workspace = self._new("nw")
        self.state["workspaces"].append({"workspace_id": workspace, "label": label})
        return workspace

    def apply(self, action):
        kind = action["kind"]
        if kind == "create_tab":
            self.mutations.append(action)
            tab_id = self._tab(action["workspace_id"], action["label"])
            root = tile(
                "",
                tab_id,
                action["workspace_id"],
                f"root-{tab_id}",
                running=False,
                reported=False,
            )
            self.state["panes"].append(root)
            return {"tab_id": tab_id, "pane_id": root["pane_id"]}
        if kind == "split":
            self.mutations.append(action)
            tab = next(t for t in self.state["tabs"] if t["tab_id"] == action["tab_id"])
            new = tile(
                "",
                tab["tab_id"],
                tab["workspace_id"],
                self._new("split-"),
                running=False,
                reported=False,
            )
            self.state["panes"].append(new)
            return {"pane_id": new["pane_id"]}
        if kind == "create_workspace":
            self.mutations.append(action)
            workspace = self._workspace(action["label"])
            tab_id = self._tab(workspace, "1")
            root = tile(
                "", tab_id, workspace, f"root-{tab_id}", running=False, reported=False
            )
            self.state["panes"].append(root)
            return {
                "workspace_id": workspace,
                "tab_id": tab_id,
                "pane_id": root["pane_id"],
            }
        if kind == "rename_tab":
            self.mutations.append(action)
            tab = next(t for t in self.state["tabs"] if t["tab_id"] == action["tab_id"])
            tab["label"] = action["label"]
            return {}
        if kind == "move_pane":
            self.mutations.append(action)
            if action["pane_id"] == self.fail_move:
                raise RuntimeError(f"herdr pane move failed: {action['pane_id']}")
            moved = next(
                p for p in self.state["panes"] if p["pane_id"] == action["pane_id"]
            )
            if "tab_id" in action:
                tab_id = action["tab_id"]
                workspace = next(
                    t["workspace_id"]
                    for t in self.state["tabs"]
                    if t["tab_id"] == tab_id
                )
            elif "workspace_id" in action:
                workspace = action["workspace_id"]
                tab_id = self._tab(workspace, action["label"])
            else:
                workspace = self._workspace(action["new_workspace"])
                tab_id = self._tab(workspace, action["label"])
            self.state["panes"].remove(moved)
            moved.update(
                pane_id=self._new("moved-"), tab_id=tab_id, workspace_id=workspace
            )
            self.state["panes"].append(moved)
            # herdr closes a tab and a workspace emptied by moves.
            used = {p["tab_id"] for p in self.state["panes"]}
            self.state["tabs"] = [t for t in self.state["tabs"] if t["tab_id"] in used]
            live = {t["workspace_id"] for t in self.state["tabs"]}
            self.state["workspaces"] = [
                w for w in self.state["workspaces"] if w["workspace_id"] in live
            ]
            return {
                "pane_id": moved["pane_id"],
                "tab_id": tab_id,
                "workspace_id": workspace,
            }
        return super().apply(action)


def q_fake(tiles, tabs, workspaces, roles=("owner", "builder"), extra=()):
    rows = [seat("owner"), *[seat(role, "q") for role in roles], *extra]
    rows, nodes, graph = source(rows, {"p": "P", "q": "Q"})
    p_tile = tile("p.owner", "t1", "w1")
    p_tab = {"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"}
    return WorkspaceFake(
        rows, nodes, graph, actual([p_tile, *tiles], [p_tab, *tabs], workspaces)
    )


def planned(result, kinds=None):
    return [a for a in result["actions"] if kinds is None or a["kind"] in kinds]


def seats_in(fake, workspace_label):
    workspace = next(
        w["workspace_id"]
        for w in fake.state["workspaces"]
        if w["label"] == workspace_label
    )
    tabs = {
        t["tab_id"]: t["label"]
        for t in fake.state["tabs"]
        if t["workspace_id"] == workspace
    }
    return [
        (tabs[p["tab_id"]], p["label"])
        for p in fake.state["panes"]
        if p["workspace_id"] == workspace
    ]


def test_w01_tiles_in_another_workspace_move_to_the_rig_workspace():
    fake = q_fake(
        [tile("q.owner", "t9", "w2"), tile("q.builder", "t9", "w2")],
        [{"tab_id": "t9", "workspace_id": "w2", "label": "Q: owner, builder"}],
        [RIG_W, Q_W],
    )
    result = run(fake)
    assert planned(result, ("create_tab", "split")) == []
    assert planned(result, ("move_tab",)) == [
        {
            "kind": "move_tab",
            "tab_id": "t9",
            "label": "Q: owner, builder",
            "panes": ["pane-q.owner", "pane-q.builder"],
            "seats": ["q.owner", "q.builder"],
            "workspace_label": RIG,
            "workspace_id": "w1",
        }
    ]
    assert seats_in(fake, RIG)[1:] == [
        ("Q: owner, builder", "q.owner"),
        ("Q: owner, builder", "q.builder"),
    ]


def test_w02_a_declared_pod_moves_whole_to_its_workspace(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [tile("q.builder", "t5", "w1"), tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner, builder"}],
        [RIG_W, Q_W],
    )
    result = run(fake)
    assert result["actions"] == [
        {
            "kind": "move_tab",
            "tab_id": "t5",
            "label": "Q: owner, builder",
            "panes": ["pane-q.builder", "pane-q.owner"],
            "seats": ["q.builder", "q.owner"],
            "workspace_label": "Q home",
            "workspace_id": "w2",
        }
    ]
    assert result["issues"] == []
    assert seats_in(fake, "Q home") == [
        ("Q: owner, builder", "q.builder"),
        ("Q: owner, builder", "q.owner"),
    ]
    assert [m["kind"] for m in fake.mutations] == ["move_pane", "move_pane"]


def test_w02_two_pods_share_one_existing_workspace(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, '[tile-test]\np = "Shared"\nq = "Shared"\n')
    shared = {"workspace_id": "w2", "label": "Shared"}
    fake = q_fake(
        [tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"}],
        [RIG_W, shared],
        roles=("owner",),
    )
    fake.state["panes"][0]["workspace_id"] = "w2"
    fake.state["tabs"][0]["workspace_id"] = "w2"

    result = run(fake)

    assert result["actions"] == [
        {
            "kind": "move_tab",
            "tab_id": "t5",
            "label": "Q: owner",
            "panes": ["pane-q.owner"],
            "seats": ["q.owner"],
            "workspace_label": "Shared",
            "workspace_id": "w2",
        }
    ]
    assert result["issues"] == []
    assert next(t for t in fake.state["tabs"] if t["tab_id"] == "t1") == {
        "tab_id": "t1",
        "workspace_id": "w2",
        "label": "P: owner",
    }
    assert seats_in(fake, "Shared") == [
        ("P: owner", "p.owner"),
        ("Q: owner", "q.owner"),
    ]


def test_w03_a_missing_pod_workspace_is_named_in_the_move(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [tile("q.owner", "t5", "w1"), tile("q.builder", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner, builder"}],
        [RIG_W],
    )
    result = run(fake)
    assert [
        (m["workspace_id"], m["workspace_label"])
        for m in planned(result, ("move_tab",))
    ] == [(None, "Q home")]
    assert seats_in(fake, "Q home") == [
        ("Q: owner, builder", "q.owner"),
        ("Q: owner, builder", "q.builder"),
    ]


def test_w04_tiles_already_home_plan_nothing_but_todays_rules(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [
            tile("q.owner", "t9", "w2"),
            tile("q.builder", "t9", "w2", reported=False),
        ],
        [{"tab_id": "t9", "workspace_id": "w2", "label": "Q: owner, builder"}],
        [RIG_W, Q_W],
    )
    result = run(fake)
    assert result["issues"] == []
    assert [(a["kind"], a.get("pane_id")) for a in result["actions"]] == [
        ("report", "pane-q.builder")
    ]


def test_w05_one_tile_in_each_workspace_is_a_duplicate(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [tile("q.owner", "t5", "w1", "A"), tile("q.owner", "t6", "w2", "B")],
        [
            {"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"},
            {"tab_id": "t6", "workspace_id": "w2", "label": "Q: owner"},
        ],
        [RIG_W, Q_W],
        roles=("owner",),
    )
    result = run(fake)
    assert result["issues"] == [
        {"seat": "q.owner", "reason": "duplicate tiles", "panes": ["A", "B"]}
    ]
    assert result["actions"] == []
    assert fake.mutations == []


def test_w06_a_tab_with_a_shell_beside_the_tile_is_mixed(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    shell = tile("", "t5", "w1", "shell", running=False)
    fake = q_fake(
        [tile("q.owner", "t5", "w1"), shell],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"}],
        [RIG_W, Q_W],
        roles=("owner",),
    )
    result = run(fake)
    assert result["issues"] == [{"tab": "t5", "reason": "mixed tab"}]
    assert result["actions"] == []
    assert fake.mutations == []


def test_w07_a_tab_with_two_homes_is_mixed(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    rows, nodes, graph = source(
        [seat("owner"), seat("owner", "q")], {"p": "P", "q": "Q"}
    )
    state = actual(
        [tile("p.owner", "t5", "w1"), tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Mixed"}],
        [RIG_W, Q_W],
    )
    fake = WorkspaceFake(rows, nodes, graph, state)
    result = run(fake)
    assert result["issues"] == [{"tab": "t5", "reason": "mixed tab"}]
    assert result["actions"] == []
    assert fake.mutations == []


def test_w08_new_tiles_of_a_declared_pod_create_its_workspace(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake([], [], [RIG_W])
    result = run(fake)
    assert planned(result, ("create_tab", "split")) == [
        {
            "kind": "create_tab",
            "workspace_id": None,
            "workspace_label": "Q home",
            "label": "Q: owner, builder",
            "seat": "q.owner",
        },
        {
            "kind": "split",
            "seat": "q.builder",
            "tab_label": "Q: owner, builder",
            "beside": "q.owner",
        },
    ]
    assert seats_in(fake, "Q home") == [
        ("Q: owner, builder", "q.owner"),
        ("Q: owner, builder", "q.builder"),
    ]


def test_w09_an_undeclared_pod_in_a_loose_workspace_goes_home():
    fake = q_fake(
        [tile("q.owner", "t7", "w3"), tile("q.builder", "t7", "w3")],
        [{"tab_id": "t7", "workspace_id": "w3", "label": "Q: owner, builder"}],
        [RIG_W, {"workspace_id": "w3", "label": "Old home"}],
    )
    result = run(fake)
    assert [
        (m["tab_id"], m["workspace_id"], m["workspace_label"])
        for m in planned(result, ("move_tab",))
    ] == [("t7", "w1", RIG)]
    assert planned(result, ("create_tab", "split")) == []


def other_rig(roles, pod, rig_id="rig-2", rig_name="other"):
    rows, nodes, graph = source([seat(role, pod) for role in roles], {pod: pod.upper()})
    for row in rows:
        row["rigId"], row["rigName"] = rig_id, rig_name
        row["canonicalSessionName"] = row["canonicalSessionName"].replace(RIG, rig_name)
    for node in nodes:
        node["rigId"] = rig_id
    return rows, nodes, graph


def test_w10_a_shared_label_in_a_loose_workspace_counts_by_attachment():
    mine = rig_tiles.desired_state(*source([seat("owner", "x")], {"x": "X"}))
    theirs = rig_tiles.desired_state(*other_rig(["owner"], "x"))
    loose = tile("x.owner", "t7", "w3", "loose")
    loose["processes"] = [{"args": ["rig", "terminal", "attach", "x-owner@other"]}]
    state = actual(
        [loose],
        [{"tab_id": "t7", "workspace_id": "w3", "label": "X: owner"}],
        [
            RIG_W,
            {"workspace_id": "w2", "label": "other"},
            {"workspace_id": "w3", "label": "Loose"},
        ],
    )
    result = rig_tiles.plan({**mine, **theirs}, state)
    assert result == {
        "actions": [
            {
                "kind": "create_tab",
                "workspace_id": "w1",
                "label": "X: owner",
                "seat": "x.owner",
            },
            {
                "kind": "move_tab",
                "tab_id": "t7",
                "label": "X: owner",
                "panes": ["loose"],
                "seats": ["x.owner"],
                "workspace_label": "other",
                "workspace_id": "w2",
            },
        ],
        "issues": [],
    }


def test_w11_jobs_in_a_loose_workspace_raise_nothing():
    fake = q_fake(
        [
            tile("q.owner", "j1", "w3", "in-jobs"),
            tile("q: tests", "t8", "w3", "job"),
            tile("q.owner", "t7", "w3"),
        ],
        [
            {"tab_id": "j1", "workspace_id": "w3", "label": "Jobs"},
            {"tab_id": "t8", "workspace_id": "w3", "label": "Scratch"},
            {"tab_id": "t7", "workspace_id": "w3", "label": "Q: owner"},
        ],
        [RIG_W, {"workspace_id": "w3", "label": "Loose"}],
        roles=("owner",),
    )
    result = run(fake)
    assert result["issues"] == []
    assert result["actions"] == [
        {
            "kind": "move_tab",
            "tab_id": "t7",
            "label": "Q: owner",
            "panes": ["pane-q.owner"],
            "seats": ["q.owner"],
            "workspace_label": RIG,
            "workspace_id": "w1",
        }
    ]


@pytest.mark.parametrize(
    "text, reason",
    [
        ('[tile-test]\nq = "Tile test"\n', "names a rig key"),
        ('[tile-test]\nq = "Q home"\nr = "q home"\n', "share a slug"),
        ('[tile-test]\nq = "Q home"\n[other]\nq = "Q home"\n', "under two rigs"),
        ("[tile-test]\nq = 3\n", "not a non-empty string"),
        ('[tile-test]\nq = ""\n', "not a non-empty string"),
        ('tile-test = "Q home"\n', "not a table"),
        ("[tile-test\n", "invalid TOML"),
        (b"\xff\xfe".decode("latin-1"), "invalid TOML"),
    ],
)
def test_w12_a_bad_map_stops_the_pass_and_names_the_file(
    monkeypatch, tmp_path, text, reason
):
    path = declare(monkeypatch, tmp_path, "")
    path.write_bytes(text.encode("latin-1") if "\xff" in text else text.encode())
    for call in (rig_tiles.reconcile, rig_tiles.status):
        fake = q_fake([], [], [RIG_W])
        error = message(call, fake)
        assert error.startswith(f"rig-tiles: {path}: ")
        assert reason in error
        assert fake.mutations == []


def test_w13_a_label_naming_a_rig_keeps_the_pod_home(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, '[tile-test]\nq = "Platform"\n')
    rows, nodes, graph = source([seat("owner", "q")], {"q": "Q"})
    theirs = other_rig(["owner"], "z", "rig-2", "platform")
    state = actual(
        [tile("q.owner", "t5", "w1"), tile("z.owner", "t6", "w2")],
        [
            {"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"},
            {"tab_id": "t6", "workspace_id": "w2", "label": "Z: owner"},
        ],
        [RIG_W, {"workspace_id": "w2", "label": "Platform"}],
    )
    fake = WorkspaceFake(
        rows + theirs[0], nodes, graph, state, rigs={"rig-2": theirs[1:]}
    )
    for row in fake.rows[1:]:
        row["canonicalSessionName"] = "z-owner@platform"
    fake.state["panes"][1]["processes"] = [
        {"args": ["rig", "terminal", "attach", "z-owner@platform"]}
    ]
    result = run(fake)
    assert result["issues"] == [{"pod": "q", "reason": "workspace label names a rig"}]
    assert result["actions"] == []


def test_w14_without_a_map_the_plan_is_todays(monkeypatch):
    rows = [
        seat("owner", "p", running=False),
        seat("builder", "p", running=False),
        seat("reviewer", "p"),
        seat("rules", "p"),
        seat("owner", "q"),
        seat("builder", "q"),
        seat("reviewer", "q"),
    ]
    rows, nodes, graph = source(rows, {"p": "P", "q": "Q"})
    tabs = [
        {"tab_id": "d1", "workspace_id": WORKSPACE, "label": "P: reviewer, rules"},
        {"tab_id": "d2", "workspace_id": WORKSPACE, "label": "P: reviewer, rules"},
        {"tab_id": "u1", "workspace_id": WORKSPACE, "label": "Q: owner, builder"},
    ]
    stray = pane("", tab="u1", running=False, pane_id="stray", reported=False)
    fake = FakeAdapter(rows, nodes, graph, actual([stray], tabs))
    assert rig_tiles.status(fake) == [
        {"tab": "P: reviewer, rules", "reason": "duplicate tabs"},
        {"pane": "stray", "reason": "non-seat pane"},
    ]
    assert run(fake)["actions"][0] == {
        "kind": "create_tab",
        "workspace_id": WORKSPACE,
        "label": "Q: reviewer",
        "seat": "q.reviewer",
    }


def test_w15_a_declared_pod_of_a_rig_without_a_workspace_is_skipped(
    monkeypatch, tmp_path
):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [tile("q.owner", "t9", "w2")],
        [{"tab_id": "t9", "workspace_id": "w2", "label": "Q: owner"}],
        [Q_W],
        roles=("owner",),
    )
    fake.state["panes"] = fake.state["panes"][1:]
    fake.state["tabs"] = fake.state["tabs"][1:]
    result = run(fake)
    assert result["issues"] == [{"rig": RIG, "reason": "no workspace"}]
    assert result["actions"] == []
    assert fake.mutations == []


class FixedCLI(rig_tiles.CLIAdapter):
    """The real adapter's apply over a fixed OpenRig and herdr snapshot."""

    def __init__(self, fake):
        super().__init__("rig-tiles-test")
        self.fake = fake

    def read_rig_ps(self):
        return self.fake.read_rig_ps()

    def read_rig_nodes(self, rig_id):
        return self.fake.read_rig_nodes(rig_id)

    def read_rig_graph(self, rig_id):
        return self.fake.read_rig_graph(rig_id)

    def read_herdr(self):
        return self.fake.read_herdr()


def scripted_herdr(monkeypatch, replies, fail=None):
    """Answer herdr commands in order; `replies` maps a command pair to results."""
    calls = []

    def fake_run(command, **_):
        calls.append(command)
        key = tuple(command[3:5])
        if fail and command[3:6] == ["pane", "move", fail]:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr='{"error":{"code":"pane_not_found","message":"gone"}}',
            )
        if key == ("pane", "process-info"):
            result = {
                "process_info": {
                    "shell_pid": 101,
                    "foreground_process_group_id": 101,
                    "foreground_processes": [{"argv": ["bash"]}],
                }
            }
        else:
            result = replies.get(key, [{}]).pop(0) if replies.get(key) else {}
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({"result": result}), stderr=""
        )

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    return calls


def moved(pane_id, tab_id, workspace_id):
    return {
        "move_result": {
            "pane": {"pane_id": pane_id, "tab_id": tab_id, "workspace_id": workspace_id}
        }
    }


HERDR = ["herdr", "--session", "rig-tiles-test"]


def test_w16_two_tabs_to_one_missing_workspace_create_it_once(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [
            tile("q.owner", "t5", "w1", "a"),
            tile("q.builder", "t5", "w1", "b"),
            tile("q.reviewer", "t6", "w1", "c"),
        ],
        [
            {"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner, builder"},
            {"tab_id": "t6", "workspace_id": "w1", "label": "Q: reviewer"},
        ],
        [RIG_W],
        roles=("owner", "builder", "reviewer"),
    )
    calls = scripted_herdr(
        monkeypatch,
        {
            ("pane", "move"): [
                moved("w9:p1", "w9:1", "w9"),
                moved("w9:p2", "w9:1", "w9"),
                moved("w9:p3", "w9:2", "w9"),
            ]
        },
    )
    rig_tiles.reconcile(FixedCLI(fake))
    assert [c for c in calls if c[3:5] == ["pane", "move"]] == [
        [
            *HERDR,
            "pane",
            "move",
            "a",
            "--new-workspace",
            "--label",
            "Q home",
            "--tab-label",
            "Q: owner, builder",
            "--no-focus",
        ],
        [
            *HERDR,
            "pane",
            "move",
            "b",
            "--tab",
            "w9:1",
            "--target-pane",
            "w9:p1",
            "--split",
            "right",
            "--no-focus",
        ],
        [
            *HERDR,
            "pane",
            "move",
            "c",
            "--workspace",
            "w9",
            "--new-tab",
            "--label",
            "Q: reviewer",
            "--no-focus",
        ],
    ]


def test_w17_a_moved_pane_wakes_the_watch(monkeypatch):
    wakes, _sleeps = run_events(monkeypatch, [STARTED, b'{"event":"pane_moved"}\n'])
    (client,) = ScriptedSocket.created
    sent = json.loads(client.sent[0])
    assert {"type": "pane.moved"} in sent["params"]["subscriptions"]
    assert wakes == [("herdr-reconnect", ()), ("herdr", ())]


def test_w18_a_new_tile_in_a_missing_workspace_creates_it(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake([], [], [RIG_W], roles=("owner",))
    calls = scripted_herdr(
        monkeypatch,
        {
            ("workspace", "create"): [
                {
                    "workspace": {"workspace_id": "w9"},
                    "tab": {"tab_id": "w9:1"},
                    "root_pane": {"pane_id": "w9:p1"},
                }
            ],
            # Answers today's wrong command too, so the test fails on the calls.
            ("tab", "create"): [
                {"tab": {"tab_id": "w1:9"}, "root_pane": {"pane_id": "w1:p9"}}
            ],
        },
    )
    rig_tiles.reconcile(FixedCLI(fake))
    assert calls == [
        [
            *HERDR,
            "workspace",
            "create",
            "--label",
            "Q home",
            "--cwd",
            rig_tiles.os.getcwd(),
            "--no-focus",
        ],
        [*HERDR, "tab", "rename", "w9:1", "Q: owner"],
        [*HERDR, "pane", "rename", "w9:p1", "q.owner"],
        [*HERDR, "pane", "process-info", "--pane", "w9:p1"],
        [
            *HERDR,
            "pane",
            "run",
            "w9:p1",
            "env HERDR_AGENT=claude rig terminal attach q-owner@tile-test",
        ],
    ]


def test_w19_the_map_is_read_from_the_config_home(monkeypatch, tmp_path):
    monkeypatch.delenv("RIG_TILES_WORKSPACES")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    (tmp_path / "rig-tiles").mkdir()
    (tmp_path / "rig-tiles" / "workspaces.toml").write_text(Q_HOME)
    fake = q_fake(
        [tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"}],
        [RIG_W, Q_W],
        roles=("owner",),
    )
    assert [m["workspace_id"] for m in planned(run(fake), ("move_tab",))] == ["w2"]


def test_w20_a_failed_move_stops_that_tab_and_is_reported(
    monkeypatch, tmp_path, capsys
):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [tile("q.owner", "t5", "w1", "a"), tile("q.builder", "t5", "w1", "b")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner, builder"}],
        [RIG_W, Q_W],
    )
    calls = scripted_herdr(monkeypatch, {}, fail="a")
    assert rig_tiles.main(["reconcile"], adapter=FixedCLI(fake)) == 1
    assert [c[5] for c in calls if c[3:5] == ["pane", "move"]] == ["a"]
    assert capsys.readouterr().err == "rig-tiles: herdr pane move failed: " + (
        '{"error":{"code":"pane_not_found","message":"gone"}}\n'
    )


# --- Slice 04: inputs the spec implies, and the adapter's new replies ---


def test_the_map_falls_back_to_the_home_config_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("RIG_TILES_WORKSPACES", "")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config" / "rig-tiles").mkdir(parents=True)
    (tmp_path / ".config" / "rig-tiles" / "workspaces.toml").write_text(Q_HOME)
    assert rig_tiles._workspace_map() == {RIG: {"q": "Q home"}}


def test_an_empty_xdg_config_home_falls_back_to_home(monkeypatch, tmp_path):
    monkeypatch.delenv("RIG_TILES_WORKSPACES")
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".config" / "rig-tiles").mkdir(parents=True)
    (tmp_path / ".config" / "rig-tiles" / "workspaces.toml").write_text(Q_HOME)
    assert rig_tiles._workspace_map() == {RIG: {"q": "Q home"}}


def _assert_repository_map_is_valid(monkeypatch, path):
    monkeypatch.setenv("RIG_TILES_WORKSPACES", str(path))
    workspace_map = rig_tiles._workspace_map()
    assert workspace_map, "workspace map is empty"
    rigs = Path(__file__).resolve().parents[1] / "rigs"
    specs = {}
    for spec_path in rigs.glob("*.yaml"):
        spec = yaml.safe_load(spec_path.read_text())
        specs[spec["name"]] = spec
    for rig, pods in workspace_map.items():
        for pod in pods:
            assert rig in specs, f"{rig}.{pod}: no rig spec"
            declared = {entry["id"] for entry in specs[rig]["pods"]}
            assert pod in declared, f"{rig}.{pod}: pod is not declared"


def test_the_repository_map_is_valid(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "rigs" / "herdr-workspaces.toml"
    _assert_repository_map_is_valid(monkeypatch, path)


@pytest.mark.parametrize(
    ("replacement", "expected"),
    [
        ("local-helper", "workflow-engine.local-helper: pod is not declared"),
        ("no-such-rig", "no-such-rig.p: no rig spec"),
    ],
)
def test_repository_map_rejects_undeclared_keys(
    monkeypatch, tmp_path, replacement, expected
):
    original = (
        Path(__file__).resolve().parents[1] / "rigs" / "herdr-workspaces.toml"
    ).read_text()
    if replacement == "local-helper":
        altered = original.replace("local-helpers =", "local-helper =", 1)
    else:
        altered = original + '\n[no-such-rig]\np = "Somewhere"\n'
    path = tmp_path / "herdr-workspaces.toml"
    path.write_text(altered)
    with pytest.raises(AssertionError) as error:
        _assert_repository_map_is_valid(monkeypatch, path)
    assert str(error.value).splitlines()[0] == expected


def _q_in_rig_workspace():
    return q_fake(
        [tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"}],
        [RIG_W, Q_W],
        roles=("owner",),
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        '[other-rig]\nq = "Elsewhere"\n',
        '[tile-test]\nzz = "Nowhere"\n',
    ],
    ids=["empty map", "rig not running", "pod the rig lacks"],
)
def test_a_map_declaring_nothing_here_plans_as_today(monkeypatch, tmp_path, text):
    declare(monkeypatch, tmp_path, text)
    fake = _q_in_rig_workspace()
    result = run(fake)
    assert result == {"actions": [], "issues": [], "desired": result["desired"]}
    assert fake.mutations == []


def test_a_declared_pod_with_every_seat_stopped_is_not_moved(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    rows, nodes, graph = source(
        [seat("owner"), seat("owner", "q", running=False)], {"p": "P", "q": "Q"}
    )
    state = actual(
        [tile("p.owner", "t1", "w1"), tile("q.owner", "t5", "w1", running=False)],
        [
            {"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"},
            {"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"},
        ],
        [RIG_W, Q_W],
    )
    fake = WorkspaceFake(rows, nodes, graph, state)
    result = run(fake)
    assert planned(result, ("move_tab", "create_tab", "split")) == []
    assert {"seat": "q.owner", "reason": "seat stopped"} in result["issues"]
    assert fake.mutations == []


def test_two_workspaces_matching_a_pod_label_skip_the_pod(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"}],
        [RIG_W, Q_W, {"workspace_id": "w3", "label": "Q Home"}],
        roles=("owner",),
    )
    result = run(fake)
    assert result["issues"] == [{"pod": "q", "reason": "two workspaces match"}]
    assert result["actions"] == []
    assert fake.mutations == []


def test_two_pods_sharing_a_missing_home_create_it_once(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, '[tile-test]\nq = "Q home"\nr = "Q home"\n')
    rows, nodes, graph = source(
        [seat("owner"), seat("owner", "q"), seat("owner", "r")],
        {"p": "P", "q": "Q", "r": "R"},
    )
    state = actual(
        [tile("p.owner", "t1", "w1")],
        [{"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"}],
        [RIG_W],
    )
    fake = WorkspaceFake(rows, nodes, graph, state)
    run(fake)
    created = [
        m for m in fake.mutations if m["kind"] in ("create_workspace", "create_tab")
    ]
    assert created == [
        {"kind": "create_workspace", "label": "Q home"},
        {
            "kind": "create_tab",
            "workspace_id": "nw1",
            "label": "R: owner",
            "seat": "r.owner",
        },
    ]
    assert seats_in(fake, "Q home") == [
        ("Q: owner", "q.owner"),
        ("R: owner", "r.owner"),
    ]


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "workspace create: missing or invalid result"),
        ({"result": {}}, "workspace create: missing or invalid workspace"),
        ({"result": {"workspace": {}}}, "workspace create: missing or invalid tab"),
        (
            {"result": {"workspace": {}, "tab": {}}},
            "workspace create: missing or invalid root_pane",
        ),
        (
            {"result": {"workspace": {}, "tab": {}, "root_pane": {}}},
            "workspace create: missing or invalid workspace_id",
        ),
        (
            {
                "result": {
                    "workspace": {"workspace_id": "w"},
                    "tab": {},
                    "root_pane": {},
                }
            },
            "workspace create: missing or invalid tab_id",
        ),
        (
            {
                "result": {
                    "workspace": {"workspace_id": "w"},
                    "tab": {"tab_id": "t"},
                    "root_pane": {},
                }
            },
            "workspace create: missing or invalid pane_id",
        ),
    ],
)
def test_apply_create_workspace_names_the_malformed_reply(reply, expected):
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: reply
    assert (
        message(adapter.apply, {"kind": "create_workspace", "label": "L"}) == expected
    )


def test_apply_create_workspace_returns_its_ids():
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: {
        "result": {
            "workspace": {"workspace_id": "w"},
            "tab": {"tab_id": "t"},
            "root_pane": {"pane_id": "p"},
        }
    }
    assert adapter.apply({"kind": "create_workspace", "label": "L"}) == {
        "workspace_id": "w",
        "tab_id": "t",
        "pane_id": "p",
    }


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "pane move: missing or invalid result"),
        ({"result": {}}, "pane move: missing or invalid move_result"),
        ({"result": {"move_result": {}}}, "pane move: missing or invalid pane"),
        (
            {"result": {"move_result": {"pane": {}}}},
            "pane move: missing or invalid pane_id",
        ),
        (
            {"result": {"move_result": {"pane": {"pane_id": "p"}}}},
            "pane move: missing or invalid tab_id",
        ),
        (
            {"result": {"move_result": {"pane": {"pane_id": "p", "tab_id": "t"}}}},
            "pane move: missing or invalid workspace_id",
        ),
    ],
)
def test_apply_move_pane_names_the_malformed_reply(reply, expected):
    adapter = rig_tiles.CLIAdapter()
    adapter._herdr = lambda *args: reply
    action = {"kind": "move_pane", "pane_id": "a", "workspace_id": "w", "label": "L"}
    assert message(adapter.apply, action) == expected


def test_apply_rename_tab_calls_herdr(monkeypatch):
    calls = scripted_herdr(monkeypatch, {})
    adapter = rig_tiles.CLIAdapter("rig-tiles-test")
    assert adapter.apply({"kind": "rename_tab", "tab_id": "t", "label": "Q: x"}) == {}
    assert calls == [[*HERDR, "tab", "rename", "t", "Q: x"]]


def test_a_move_reply_without_a_workspace_names_it(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)

    class NoWorkspace(WorkspaceFake):
        def apply(self, action):
            reply = super().apply(action)
            if action["kind"] == "move_pane":
                reply.pop("workspace_id")
            return reply

    fake = q_fake(
        [tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"}],
        [RIG_W],
        roles=("owner",),
    )
    fake.__class__ = NoWorkspace
    assert (
        message(rig_tiles.reconcile, fake)
        == "move_pane: missing or invalid workspace_id"
    )


# --- Slice 04: inputs that tell each planning rule apart ---


def two_rigs(rows, labels, theirs):
    return {**rig_tiles.desired_state(*source(rows, labels)), **theirs}


def test_a_slug_clash_names_both_labels(monkeypatch, tmp_path):
    path = declare(monkeypatch, tmp_path, '[tile-test]\nq = "q home"\nr = "Q home"\n')
    assert message(rig_tiles._workspace_map) == (
        f"rig-tiles: {path}: labels Q home, q home share a slug"
    )


def test_plan_reads_the_map_it_is_given():
    desired = rig_tiles.desired_state(
        *source([seat("owner"), seat("owner", "q")], {"p": "P", "q": "Q"})
    )
    state = actual(
        [tile("p.owner", "t1", "w1"), tile("q.owner", "t5", "w1")],
        [
            {"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"},
            {"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"},
        ],
        [RIG_W, Q_W],
    )
    assert rig_tiles.plan(desired, state, pod_workspaces={RIG: {"q": "Q home"}}) == {
        "actions": [
            {
                "kind": "move_tab",
                "tab_id": "t5",
                "label": "Q: owner",
                "panes": ["pane-q.owner"],
                "seats": ["q.owner"],
                "workspace_label": "Q home",
                "workspace_id": "w2",
            }
        ],
        "issues": [],
    }


def test_status_reports_a_pod_issue_from_the_map(monkeypatch, tmp_path):
    declare(monkeypatch, tmp_path, Q_HOME)
    fake = q_fake(
        [tile("q.owner", "t5", "w1")],
        [{"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"}],
        [RIG_W, Q_W, {"workspace_id": "w3", "label": "Q Home"}],
        roles=("owner",),
    )
    assert rig_tiles.status(fake) == [{"pod": "q", "reason": "two workspaces match"}]


def test_a_labelled_idle_tile_in_a_loose_workspace_is_found_by_its_label():
    # Not attached, so only its label names it: one rig declares q.owner.
    fake = q_fake(
        [tile("q.owner", "t7", "w3", running=False)],
        [{"tab_id": "t7", "workspace_id": "w3", "label": "Q: owner"}],
        [RIG_W, {"workspace_id": "w3", "label": "Loose"}],
        roles=("owner",),
    )
    desired = rig_tiles.desired_state(fake.rows, fake.nodes, fake.graph)
    assert rig_tiles.plan(desired, fake.state) == {
        "actions": [
            {
                "kind": "move_tab",
                "tab_id": "t7",
                "label": "Q: owner",
                "panes": ["pane-q.owner"],
                "seats": ["q.owner"],
                "workspace_label": RIG,
                "workspace_id": "w1",
            }
        ],
        "issues": [],
    }


def test_a_label_naming_a_rig_still_plans_that_pod_and_the_next():
    desired = two_rigs(
        [seat("owner"), seat("owner", "q"), seat("owner", "r")],
        {"p": "P", "q": "Q", "r": "R"},
        rig_tiles.desired_state(*other_rig(["owner"], "z", "rig-2", "platform")),
    )
    state = actual(
        [tile("p.owner", "t1", "w1"), tile("z.owner", "t6", "w2")],
        [
            {"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"},
            {"tab_id": "t6", "workspace_id": "w2", "label": "Z: owner"},
        ],
        [RIG_W, {"workspace_id": "w2", "label": "Platform"}],
    )
    state["panes"][1]["processes"] = [
        {"args": ["rig", "terminal", "attach", "z-owner@platform"]}
    ]
    result = rig_tiles.plan(desired, state, pod_workspaces={RIG: {"q": "Platform"}})
    assert result == {
        "actions": [
            {
                "kind": "create_tab",
                "workspace_id": "w1",
                "label": "Q: owner",
                "seat": "q.owner",
            },
            {
                "kind": "create_tab",
                "workspace_id": "w1",
                "label": "R: owner",
                "seat": "r.owner",
            },
        ],
        "issues": [{"pod": "q", "reason": "workspace label names a rig"}],
    }


@pytest.mark.parametrize("declared", [True, False], ids=["pod home", "loose"])
def test_a_workspace_without_an_id_is_named(declared):
    desired = rig_tiles.desired_state(
        *source([seat("owner"), seat("owner", "q")], {"p": "P", "q": "Q"})
    )
    state = actual(workspaces=[RIG_W, {"label": "Q home"}])
    pod_workspaces = {RIG: {"q": "Q home"}} if declared else None
    assert (
        message(rig_tiles.plan, desired, state, None, 0, (), pod_workspaces)
        == "workspace: missing or invalid workspace_id"
    )


def test_a_tab_without_panes_or_a_workspace_is_named():
    state = actual(tabs=[{"tab_id": "t9", "label": "Empty"}])
    assert (
        message(rig_tiles.plan, desired_of(), state)
        == "tab: missing or invalid workspace_id"
    )


def test_a_tile_in_another_rigs_workspace_is_not_searched():
    desired = two_rigs(
        [seat("owner"), seat("owner", "q")],
        {"p": "P", "q": "Q"},
        rig_tiles.desired_state(*other_rig(["owner"], "x")),
    )
    state = actual(
        [tile("p.owner", "t1", "w1"), tile("q.owner", "t7", "w2")],
        [
            {"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"},
            {"tab_id": "t7", "workspace_id": "w2", "label": "Q: owner"},
        ],
        [RIG_W, {"workspace_id": "w2", "label": "other"}],
    )
    assert rig_tiles.plan(desired, state) == {
        "actions": [
            {
                "kind": "create_tab",
                "workspace_id": "w1",
                "label": "Q: owner",
                "seat": "q.owner",
            },
            {
                "kind": "create_tab",
                "workspace_id": "w2",
                "label": "X: owner",
                "seat": "x.owner",
            },
        ],
        "issues": [],
    }


def test_two_pods_moving_get_no_report_until_they_are_home():
    desired = rig_tiles.desired_state(
        *source(
            [seat("owner"), seat("owner", "q"), seat("owner", "r")],
            {"p": "P", "q": "Q", "r": "R"},
        )
    )
    state = actual(
        [
            tile("p.owner", "t1", "w1"),
            tile("q.owner", "t5", "w1", reported=False),
            tile("r.owner", "t6", "w1", reported=False),
        ],
        [
            {"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"},
            {"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"},
            {"tab_id": "t6", "workspace_id": "w1", "label": "R: owner"},
        ],
        [RIG_W, Q_W, {"workspace_id": "w3", "label": "R home"}],
    )
    result = rig_tiles.plan(
        desired, state, pod_workspaces={RIG: {"q": "Q home", "r": "R home"}}
    )
    assert result == {
        "actions": [
            {
                "kind": "move_tab",
                "tab_id": "t5",
                "label": "Q: owner",
                "panes": ["pane-q.owner"],
                "seats": ["q.owner"],
                "workspace_label": "Q home",
                "workspace_id": "w2",
            },
            {
                "kind": "move_tab",
                "tab_id": "t6",
                "label": "R: owner",
                "panes": ["pane-r.owner"],
                "seats": ["r.owner"],
                "workspace_label": "R home",
                "workspace_id": "w3",
            },
        ],
        "issues": [],
    }


def test_duplicate_tabs_of_one_pod_leave_the_next_pod_planned():
    desired = rig_tiles.desired_state(
        *source([seat("owner"), seat("owner", "q")], {"p": "P", "q": "Q"})
    )
    state = actual(
        tabs=[
            {"tab_id": "d1", "workspace_id": "w1", "label": "P: owner"},
            {"tab_id": "d2", "workspace_id": "w1", "label": "P: owner"},
        ]
    )
    assert rig_tiles.plan(desired, state) == {
        "actions": [
            {
                "kind": "create_tab",
                "workspace_id": "w1",
                "label": "Q: owner",
                "seat": "q.owner",
            }
        ],
        "issues": [{"tab": "P: owner", "reason": "duplicate tabs"}],
    }


def test_a_moving_pod_leaves_the_next_pod_planned():
    desired = rig_tiles.desired_state(
        *source(
            [seat("owner"), seat("owner", "q"), seat("owner", "r")],
            {"p": "P", "q": "Q", "r": "R"},
        )
    )
    state = actual(
        [tile("p.owner", "t1", "w1"), tile("q.owner", "t5", "w1")],
        [
            {"tab_id": "t1", "workspace_id": "w1", "label": "P: owner"},
            {"tab_id": "t5", "workspace_id": "w1", "label": "Q: owner"},
        ],
        [RIG_W, Q_W],
    )
    assert rig_tiles.plan(desired, state, pod_workspaces={RIG: {"q": "Q home"}}) == {
        "actions": [
            {
                "kind": "move_tab",
                "tab_id": "t5",
                "label": "Q: owner",
                "panes": ["pane-q.owner"],
                "seats": ["q.owner"],
                "workspace_label": "Q home",
                "workspace_id": "w2",
            },
            {
                "kind": "create_tab",
                "workspace_id": "w1",
                "label": "R: owner",
                "seat": "r.owner",
            },
        ],
        "issues": [],
    }


@pytest.mark.parametrize("object_kind", ["pane", "tab"])
def test_reconcile_names_invalid_label_in_a_workspace_no_rig_searches(object_kind):
    state = actual(
        tabs=[{"tab_id": "t2", "workspace_id": "gone", "label": "Other"}],
        panes=[{"pane_id": "p2", "tab_id": "t2", "workspace_id": "gone", "label": "x"}],
    )
    state["panes" if object_kind == "pane" else "tabs"][0]["label"] = 42
    assert message(rig_tiles.reconcile, FakeAdapter(state=state)) == (
        f"{object_kind}: missing or invalid label"
    )


@pytest.mark.parametrize("key", ["workspace_id", "tab_id"])
def test_a_create_workspace_reply_without_an_id_is_named(monkeypatch, tmp_path, key):
    declare(monkeypatch, tmp_path, Q_HOME)

    class Missing(WorkspaceFake):
        def apply(self, action):
            reply = super().apply(action)
            if action["kind"] == "create_workspace":
                reply.pop(key)
            return reply

    fake = q_fake([], [], [RIG_W], roles=("owner",))
    fake.__class__ = Missing
    assert message(rig_tiles.reconcile, fake) == (
        f"create_workspace: missing or invalid {key}"
    )


# Slice 07: the watch closes a job pane whose job is dead.

JOBS_TAB = {"tab_id": "jobs", "workspace_id": WORKSPACE, "label": "Jobs"}
NOT_RESTORED = "Saved directory is unavailable. Restore the directory and restart this session."


def job(pane_id, label="p-owner: item job", tab="jobs", busy=False, workspace=WORKSPACE):
    return {
        "pane_id": pane_id,
        "tab_id": tab,
        "workspace_id": workspace,
        "label": label,
        "processes": [{"args": ["sleep", "900"] if busy else ["bash"]}],
        "shell_pid": 101,
        "foreground_process_group_id": 202 if busy else 101,
        "agent": None,
        "report_source": None,
    }


def not_restored(pane_id, label="p-owner: item job", tab="jobs", workspace=WORKSPACE):
    return {
        "pane_id": pane_id,
        "tab_id": tab,
        "workspace_id": workspace,
        "label": label,
        "restore_error": NOT_RESTORED,
    }


class JobsAdapter(FakeAdapter):
    """No rigs unless rows are given; closed panes leave the snapshot."""

    def __init__(self, panes, unrestored=(), tabs=None, workspaces=None, rows=()):
        super().__init__(
            *source(list(rows), {"p": "P"}),
            state=actual(panes, tabs or [dict(JOBS_TAB)], workspaces),
        )
        self.state["unrestored"] = list(unrestored)
        # pane id -> what the second look finds, once: a changed pane or None (gone).
        self.second_look = {}
        self.gone_at_close = set()

    def read_pane(self, pane_id):
        if pane_id in self.second_look:
            return self.second_look.pop(pane_id)
        return deepcopy(
            next((p for p in self.state["panes"] if p["pane_id"] == pane_id), None)
        )

    def apply(self, action):
        if action["kind"] != "close_pane":
            return super().apply(action)
        if action["pane_id"] in self.gone_at_close:
            self.drop(action["pane_id"])
            raise rig_tiles.HerdrCommandError("pane not found", "pane_not_found")
        self.mutations.append(action)
        self.drop(action["pane_id"])
        return {}

    def drop(self, pane_id):
        for key in ("panes", "unrestored"):
            self.state[key] = [p for p in self.state[key] if p["pane_id"] != pane_id]

    def closed(self):
        return [a["pane_id"] for a in self.mutations if a["kind"] == "close_pane"]


def keeper(workspace=WORKSPACE):
    """A pane that is no job, so a job pane beside it isn't the last one."""
    return job(f"keep-{workspace}", "p-owner: free", workspace=workspace)


def watch_passes(monkeypatch, capsys, fake, times, before=None):
    """Run the real watch with one pass at each time; return what each pass saw."""
    now, passes, pending = [0], [], list(times)

    class Wakes:
        def put(self, item):
            pass

        def get(self, **_):
            line = capsys.readouterr().out.strip()
            if len(pending) < len(times):
                passes.append(
                    {
                        "closed": fake.closed(),
                        "line": json.loads(line) if line else None,
                    }
                )
            if not pending:
                raise StopIteration
            now[0] = pending.pop(0)
            fake.fail_daemon = False
            if before and now[0] in before:
                before[now[0]](fake)
            return ("herdr", ())

        def get_nowait(self):
            raise queue.Empty

    class Thread:
        def __init__(self, **_):
            pass

        def start(self):
            pass

    monkeypatch.setattr(rig_tiles.queue, "Queue", Wakes)
    monkeypatch.setattr(rig_tiles.threading, "Thread", Thread)
    monkeypatch.setattr(rig_tiles.time, "sleep", lambda _: None)
    with pytest.raises(StopIteration):
        rig_tiles.watch(fake, clock=lambda: now[0])
    return passes


def closed_after(passes):
    return [p["closed"] for p in passes]


def test_j1_idle_job_pane_closes_after_five_minutes(monkeypatch, capsys):
    fake = JobsAdapter([job("j1"), keeper()])
    passes = watch_passes(monkeypatch, capsys, fake, [0, 299, 300])
    assert closed_after(passes) == [[], [], ["j1"]]
    assert passes[2]["line"]["actions"] == [
        {
            "kind": "close_pane",
            "pane_id": "j1",
            "label": "p-owner: item job",
            "reason": "idle for 5 minutes",
        }
    ]


def set_busy(pane_id, busy):
    def change(fake):
        fake.state["panes"] = [
            job(pane_id, busy=busy) if p["pane_id"] == pane_id else p
            for p in fake.state["panes"]
        ]

    return change


def test_j2_a_busy_look_starts_the_time_again(monkeypatch, capsys):
    fake = JobsAdapter([job("j1"), keeper()])
    passes = watch_passes(
        monkeypatch,
        capsys,
        fake,
        [0, 200, 250, 400, 549, 550],
        {200: set_busy("j1", True), 250: set_busy("j1", False)},
    )
    assert closed_after(passes) == [[], [], [], [], [], ["j1"]]


def test_j3_a_failed_pass_neither_counts_nor_starts_again(monkeypatch, capsys):
    def unanswered(fake):
        fake.fail_daemon = True

    fake = JobsAdapter([job("j1"), keeper()])
    passes = watch_passes(monkeypatch, capsys, fake, [0, 100, 300], {100: unanswered})
    assert closed_after(passes) == [[], [], ["j1"]]


def test_j4_only_the_pane_herdr_could_not_restore_closes_at_once(monkeypatch, capsys):
    fake = JobsAdapter(
        [job("first", busy=True), job("last", busy=True)], [not_restored("middle")]
    )
    passes = watch_passes(monkeypatch, capsys, fake, [0])
    assert closed_after(passes) == [["middle"]]
    assert passes[0]["line"]["actions"] == [
        {
            "kind": "close_pane",
            "pane_id": "middle",
            "label": "p-owner: item job",
            "reason": "not restored",
        }
    ]


def test_j5_only_a_job_label_in_a_jobs_tab_counts(monkeypatch, capsys):
    rows = [seat("owner")]
    tile = pane("p.owner", "seats")
    tile.update(processes=[{"args": ["bash"]}], foreground_process_group_id=101)
    others = [
        job("free", "openrig-team-owner: free"),
        job("in-seat-tab", "p-owner: item job", tab="seats"),
        job("unlabelled", ""),
        job("capital", "P-owner: item job"),
        job("digit", "1-owner: item job"),
        job("no-item", "p-owner:  job"),
        job("no-colon", "p-owner item job"),
        tile,
    ]
    tabs = [
        dict(JOBS_TAB),
        {"tab_id": "seats", "workspace_id": WORKSPACE, "label": "P: owner"},
    ]
    fake = JobsAdapter(others, tabs=tabs, rows=rows)
    watch_passes(monkeypatch, capsys, fake, [0, 600])
    assert fake.closed() == []


def test_j6_a_job_pane_that_runs_an_agent_stays(monkeypatch, capsys):
    fake = JobsAdapter([job("agent", busy=True), keeper()])
    watch_passes(monkeypatch, capsys, fake, [0, 600])
    assert fake.closed() == []


@pytest.mark.parametrize("mode", ["reconcile", "status"])
def test_j7_a_single_look_never_closes(monkeypatch, capsys, mode):
    fake = JobsAdapter([job("idle"), keeper()], [not_restored("gone")])
    monkeypatch.setattr(rig_tiles.time, "monotonic", lambda: 1000)
    assert rig_tiles.main([mode], adapter=fake) == 0
    assert fake.closed() == []


@pytest.mark.parametrize(
    "found",
    [job("j1", busy=True), job("j1", "p-owner: item other")],
    ids=["busy", "another label"],
)
def test_j8_it_looks_again_just_before_it_closes(monkeypatch, capsys, found):
    def change(fake):
        fake.second_look["j1"] = found

    fake = JobsAdapter([job("j1"), keeper()])
    passes = watch_passes(
        monkeypatch, capsys, fake, [0, 300, 360, 659, 660], {300: change}
    )
    assert closed_after(passes) == [[], [], [], [], ["j1"]]
    assert passes[1]["line"]["actions"] == []


@pytest.mark.parametrize("when", ["second look", "close"])
def test_j9_a_pane_that_has_gone_does_not_end_the_pass(monkeypatch, capsys, when):
    def vanish(fake):
        if when == "close":
            fake.gone_at_close.add("first")
        else:
            fake.second_look["first"] = None

    fake = JobsAdapter([job("first"), job("second"), keeper()])
    passes = watch_passes(monkeypatch, capsys, fake, [0, 300], {300: vanish})
    assert closed_after(passes) == [[], ["second"]]
    assert [a["pane_id"] for a in passes[1]["line"]["actions"]] == ["second"]
    assert passes[1]["line"]["issues"] == []


def test_j10_the_last_pane_of_a_workspace_stays(monkeypatch, capsys):
    fake = JobsAdapter([], [not_restored("one"), not_restored("two")])
    passes = watch_passes(monkeypatch, capsys, fake, [0])
    assert closed_after(passes) == [["one"]]
    assert passes[0]["line"]["issues"] == [
        {"pane": "two", "reason": "dead job pane is the last in its workspace"}
    ]


def test_j10_a_pane_gone_in_this_pass_does_not_count_as_left(monkeypatch, capsys):
    def vanish(fake):
        fake.second_look["first"] = None

    fake = JobsAdapter([job("first"), job("second")])
    passes = watch_passes(monkeypatch, capsys, fake, [0, 300], {300: vanish})
    assert closed_after(passes) == [[], []]
    assert passes[1]["line"]["issues"] == [
        {"pane": "second", "reason": "dead job pane is the last in its workspace"}
    ]


def test_j11_any_workspace_and_any_jobs_tab_count(monkeypatch, capsys):
    tabs = [
        {"tab_id": "other", "workspace_id": "w9", "label": "Jobs"},
        {"tab_id": "numbered", "workspace_id": WORKSPACE, "label": "jobs 12"},
    ]
    workspaces = [
        {"workspace_id": WORKSPACE, "label": RIG},
        {"workspace_id": "w9", "label": "no rig"},
    ]
    fake = JobsAdapter(
        [keeper(), keeper("w9")],
        [
            not_restored("outside", tab="other", workspace="w9"),
            not_restored("numbered", tab="numbered"),
        ],
        tabs=tabs,
        workspaces=workspaces,
    )
    watch_passes(monkeypatch, capsys, fake, [0])
    assert sorted(fake.closed()) == ["numbered", "outside"]


def test_j12_a_seat_tile_herdr_could_not_restore_changes_nothing(monkeypatch, capsys):
    fake = JobsAdapter(
        [pane("p.builder")],
        [not_restored("tile", "p.owner", tab="t1")],
        tabs=[{"tab_id": "t1", "workspace_id": WORKSPACE, "label": "P: owner, builder"}],
        rows=[seat("owner"), seat("builder")],
    )
    passes = watch_passes(monkeypatch, capsys, fake, [0])
    assert passes[0]["line"]["actions"] == []
    assert passes[0]["line"]["issues"] == [
        {"seat": "p.owner", "reason": "missing tile"}
    ]


def herdr_fake(monkeypatch, panes):
    """herdr's replies for panes: id -> (pane get result, process-info result)."""
    calls = []
    not_found = SimpleNamespace(
        returncode=1,
        stdout="",
        stderr=json.dumps(
            {"error": {"code": "pane_not_found", "message": "pane not found"}}
        ),
    )

    def fake_run(command, **_):
        calls.append(command[1:])
        noun, verb = command[1:3]
        if verb == "list":
            items = {
                "workspace": [{"workspace_id": WORKSPACE, "label": RIG}],
                "tab": [dict(JOBS_TAB)],
                "pane": [{"pane_id": pane_id} for pane_id in panes],
            }[noun]
            result = {f"{noun}s": items}
        else:
            reply = panes.get(command[-1], (None, None))[0 if verb == "get" else 1]
            if reply is None:
                return not_found
            result = {"pane": reply} if verb == "get" else {"process_info": reply}
        return SimpleNamespace(
            returncode=0, stderr="", stdout=json.dumps({"result": result})
        )

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    return calls


def idle_info(shell=4037741):
    return {
        "shell_pid": shell,
        "foreground_process_group_id": shell,
        "foreground_processes": [{"argv": ["bash"]}],
    }


def test_j13_a_pane_without_a_folder_is_read_as_unrestored(monkeypatch):
    herdr_fake(
        monkeypatch,
        {
            "w1:p1": ({"label": "t-owner: 1 idle", "tab_id": "jobs"}, idle_info()),
            "w1:p2": (
                {
                    "label": "t-owner: 2 folder-gone",
                    "restore_error": NOT_RESTORED,
                    "tab_id": "jobs",
                },
                None,
            ),
            "w1:p3": (None, None),
            "w1:p4": ({"label": "gone between", "tab_id": "jobs"}, None),
        },
    )
    read = rig_tiles.CLIAdapter().read_herdr()
    assert [p["pane_id"] if "pane_id" in p else p["label"] for p in read["panes"]] == [
        "t-owner: 1 idle"
    ]
    assert read.get("unrestored") == [
        {
            "pane_id": "w1:p2",
            "tab_id": "jobs",
            "workspace_id": WORKSPACE,
            "label": "t-owner: 2 folder-gone",
            "restore_error": NOT_RESTORED,
        }
    ]


def test_j14_a_new_pane_with_a_closed_panes_id_starts_from_zero(monkeypatch, capsys):
    def reuse(fake):
        fake.state["panes"].append(job("j1"))

    fake = JobsAdapter([job("j1"), keeper()])
    passes = watch_passes(
        monkeypatch, capsys, fake, [0, 300, 360, 659, 660], {360: reuse}
    )
    assert closed_after(passes) == [
        [],
        ["j1"],
        ["j1"],
        ["j1"],
        ["j1", "j1"],
    ]


def test_j14_a_pane_that_was_away_starts_from_zero(monkeypatch, capsys):
    def leave(fake):
        fake.drop("j1")

    def come_back(fake):
        fake.state["panes"].append(job("j1"))

    fake = JobsAdapter([job("j1"), keeper()])
    passes = watch_passes(
        monkeypatch,
        capsys,
        fake,
        [0, 100, 200, 499, 500],
        {100: leave, 200: come_back},
    )
    assert closed_after(passes) == [[], [], [], [], ["j1"]]


def test_a_new_label_starts_the_time_again(monkeypatch, capsys):
    def relabel(fake):
        fake.state["panes"][0]["label"] = "p-owner: next job"

    fake = JobsAdapter([job("j1"), keeper()])
    passes = watch_passes(monkeypatch, capsys, fake, [0, 200, 499, 500], {200: relabel})
    assert closed_after(passes) == [[], [], [], ["j1"]]


def test_j15_missing_process_information_is_never_idle(monkeypatch, capsys):
    unknown = job("j1")
    del unknown["shell_pid"]
    fake = JobsAdapter([unknown, keeper()])
    watch_passes(monkeypatch, capsys, fake, [0, 600])
    assert fake.closed() == []


def test_adapter_reads_one_pane_again_and_closes_it(monkeypatch):
    calls = herdr_fake(
        monkeypatch,
        {
            "p1": ({"pane_id": "p1", "label": "p-owner: item job"}, idle_info(7)),
            "p2": ({"pane_id": "p2"}, None),
        },
    )
    adapter = rig_tiles.CLIAdapter()
    found = adapter.read_pane("p1")
    assert (
        found["label"],
        found["shell_pid"],
        found["foreground_process_group_id"],
    ) == ("p-owner: item job", 7, 7)
    assert adapter.read_pane("p2") is None
    assert adapter.read_pane("p3") is None
    adapter.apply({"kind": "close_pane", "pane_id": "p1"})
    assert calls[-1] == ["pane", "close", "p1"]


@pytest.mark.parametrize("call", ["read", "close"])
def test_another_herdr_error_on_a_job_pane_ends_the_pass(monkeypatch, call):
    def denied(command, **_):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=json.dumps({"error": {"code": "permission_denied"}}),
        )

    monkeypatch.setattr(rig_tiles.subprocess, "run", denied)
    adapter = rig_tiles.CLIAdapter()
    with pytest.raises(rig_tiles.HerdrCommandError):
        if call == "read":
            adapter.read_pane("p1")
        else:
            adapter.apply({"kind": "close_pane", "pane_id": "p1"})


DENIED = rig_tiles.HerdrCommandError("close refused", "permission_denied")


@pytest.mark.parametrize(
    "error",
    [DENIED, ValueError("pane get: invalid JSON"), OSError("herdr is gone")],
    ids=["herdr refuses", "bad reply", "herdr missing"],
)
@pytest.mark.parametrize("call", ["read", "close"])
def test_a_later_failure_loses_no_close(monkeypatch, capsys, call, error):
    class Failing(JobsAdapter):
        broken = True

        def read_pane(self, pane_id):
            if self.broken and call == "read" and pane_id == "two":
                raise error
            return super().read_pane(pane_id)

        def apply(self, action):
            if self.broken and call == "close" and action["pane_id"] == "two":
                raise error
            return super().apply(action)

    def mend(fake):
        fake.broken = False

    fake = Failing([job("one"), job("two"), job("three"), keeper()])
    passes = watch_passes(monkeypatch, capsys, fake, [0, 300, 360], {360: mend})
    assert passes[1]["line"] is not None, "the pass printed no line"
    # The pane that failed stays, the one after it still closes, and both closes show.
    assert [a["pane_id"] for a in passes[1]["line"]["actions"]] == ["one", "three"]
    assert passes[1]["line"]["issues"] == [
        {"pane": "two", "reason": f"dead job pane not closed: {error}"}
    ]
    # It keeps its idle time, so the next pass closes it.
    assert closed_after(passes)[-1] == ["one", "three", "two"]


def test_a_pane_that_failed_to_close_still_counts_as_left(monkeypatch, capsys):
    class Refused(JobsAdapter):
        def apply(self, action):
            if action["pane_id"] == "one":
                raise DENIED
            return super().apply(action)

    fake = Refused([], [not_restored("one"), not_restored("two")])
    passes = watch_passes(monkeypatch, capsys, fake, [0])
    assert passes[0]["line"] is not None, "the pass printed no line"
    assert passes[0]["line"]["actions"] == [
        {
            "kind": "close_pane",
            "pane_id": "two",
            "label": "p-owner: item job",
            "reason": "not restored",
        }
    ]
    assert passes[0]["line"]["issues"] == [
        {"pane": "one", "reason": "dead job pane not closed: close refused"}
    ]


def test_a_pane_that_stays_does_not_stop_the_ones_after_it(monkeypatch, capsys):
    tabs = [dict(JOBS_TAB), {"tab_id": "solo", "workspace_id": "w9", "label": "Jobs"}]
    fake = JobsAdapter(
        [keeper()],
        [not_restored("alone", tab="solo", workspace="w9"), not_restored("gone")],
        tabs=tabs,
    )
    watch_passes(monkeypatch, capsys, fake, [0])
    assert fake.closed() == ["gone"]


def test_a_busy_second_look_does_not_stop_the_ones_after_it(monkeypatch, capsys):
    def change(fake):
        fake.second_look["first"] = job("first", busy=True)

    fake = JobsAdapter([job("first"), job("second"), keeper()])
    watch_passes(monkeypatch, capsys, fake, [0, 300], {300: change})
    assert fake.closed() == ["second"]


def test_a_close_is_listed_beside_the_layout_actions():
    fake = JobsAdapter([keeper()], [not_restored("gone")], rows=[seat("owner")])
    result = run(fake, idle={})
    assert [a["kind"] for a in result["actions"]] == [
        "create_tab",
        "report",
        "close_pane",
    ]


@pytest.mark.parametrize(
    "change, expected",
    [
        (("tabs", "label", 5), "tab: missing or invalid label"),
        (("panes", "label", 5), "pane: missing or invalid label"),
        (("panes", "workspace_id", 5), "pane: missing or invalid workspace_id"),
    ],
)
def test_a_malformed_tab_or_job_pane_fails_the_pass_by_name(change, expected):
    key, field, value = change

    class ChangedSinceTheFirstRead(JobsAdapter):
        reads = 0

        def read_herdr(self):
            self.reads += 1
            if self.reads == 2:
                self.state[key][0][field] = value
            return super().read_herdr()

    fake = ChangedSinceTheFirstRead([job("j1"), keeper()])
    with pytest.raises(ValueError) as error:
        run(fake, idle={})
    assert str(error.value) == expected


def test_a_malformed_second_look_is_reported_by_name():
    fake = JobsAdapter([job("j1"), keeper()])
    idle = {}
    run(fake, idle=idle, now=0)
    fake.second_look["j1"] = {**job("j1"), "label": 5}
    assert run(fake, idle=idle, now=300)["issues"] == [
        {
            "pane": "j1",
            "reason": "dead job pane not closed: pane: missing or invalid label",
        }
    ]


@pytest.mark.parametrize(
    "detail, expected",
    [
        ({"label": "p-owner: item job"}, "pane get: missing or invalid tab_id"),
        ({"tab_id": "jobs", "label": 5}, "pane get: missing or invalid label"),
    ],
)
def test_a_malformed_unrestored_pane_is_reported_by_name(
    monkeypatch, detail, expected
):
    herdr_fake(monkeypatch, {"p1": ({**detail, "restore_error": NOT_RESTORED}, None)})
    with pytest.raises(ValueError) as error:
        rig_tiles.CLIAdapter().read_herdr()
    assert str(error.value) == expected


def test_the_second_look_asks_herdr_for_that_pane(monkeypatch):
    calls = herdr_fake(monkeypatch, {"p1": ({"label": "x"}, idle_info())})
    rig_tiles.CLIAdapter().read_pane("p1")
    assert calls == [["pane", "get", "p1"], ["pane", "process-info", "--pane", "p1"]]


@pytest.mark.parametrize(
    "reply, expected",
    [
        ({}, "pane get: missing or invalid result"),
        ({"result": {}}, "pane get: missing or invalid pane"),
    ],
)
def test_a_malformed_second_look_reply_is_reported_by_name(
    monkeypatch, reply, expected
):
    def fake_run(command, **_):
        payload = reply if command[2] == "get" else {"result": {}}
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(payload))

    monkeypatch.setattr(rig_tiles.subprocess, "run", fake_run)
    with pytest.raises(ValueError) as error:
        rig_tiles.CLIAdapter().read_pane("p1")
    assert str(error.value) == expected
