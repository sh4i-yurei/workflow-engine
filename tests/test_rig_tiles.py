"""The tile reconciler's observable plan and adapter effects."""

from copy import deepcopy
import json
from pathlib import Path
import queue
from types import SimpleNamespace

import pytest

from tools import rig_tiles


RIG = "tile-test"
RID = "rig-1"
WORKSPACE = "w1"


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
        if kind in ("rename_pane", "run", "report"):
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
            return []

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
                ]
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


def test_cli_adapter_apply_uses_safe_herdr_commands(monkeypatch):
    calls = []

    def fake_run(command, **_):
        calls.append(command)
        if command[3:5] == ["tab", "create"]:
            result = {"tab": {"tab_id": "t1"}, "root_pane": {"pane_id": "p1"}}
        elif command[3:5] == ["pane", "split"]:
            result = {"pane": {"pane_id": "p2"}}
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
    assert rig_tiles.main(["reconcile"], adapter=fake) == 1
    assert capsys.readouterr().err.startswith("rig-tiles: 127.0.0.1:7433 refused")
    assert fake.mutations == []
