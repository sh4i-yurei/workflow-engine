#!/usr/bin/python3
"""Keep herdr seat tiles aligned with running OpenRig seats."""

import argparse
from collections import defaultdict
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import queue
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request


ROLE_ORDER = {"owner": 0, "builder": 1, "reviewer": 2, "rules": 3}
REPAIR_WAITS = (10, 30, 90)
JOBS = re.compile(r"jobs(?: [0-9]+)?", re.IGNORECASE)
JOB_PANE = re.compile(r"^[a-z][a-z0-9_-]*: .+")
# The whole form "<seat>: <item> <job>"; only such a pane is ever closed.
JOB = re.compile(r"[a-z][a-z0-9_-]*: \S+ \S.*")
IDLE_SECONDS = 300


def _field(value, name, source, kind=str):
    if not isinstance(value, dict) or not isinstance(value.get(name), kind):
        raise ValueError(f"{source}: missing or invalid {name}")
    return value[name]


def _label(value, source):
    if not isinstance(value, dict):
        raise ValueError(f"{source}: missing or invalid label")
    label = value.get("label")
    if label is None:
        return ""
    if not isinstance(label, str):
        raise ValueError(f"{source}: missing or invalid label")
    return label


def _slug(label):
    label = re.sub(r"\s*\[[^\[\]]*\]$|\s*\([^()]*\)$", "", label)
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")


def _command(row):
    session = _field(row, "canonicalSessionName", "rig ps")
    runtime = _field(row, "runtime", "rig ps")
    agent = {"claude-code": "claude", "codex": "codex"}.get(runtime)
    base = ["rig", "terminal", "attach", session]
    return (["env", f"HERDR_AGENT={agent}", *base] if agent else base), agent


def _running(row):
    return _field(row, "sessionStatus", "rig ps") == "running"


def desired_state(ps, nodes, graph):
    """Return stable tabs computed over all declared seats."""
    if not isinstance(ps, list) or not isinstance(nodes, list):
        raise ValueError("rig ps or /nodes: expected list")
    graph_nodes = _field(graph, "nodes", "/graph", list)
    membership = {}
    for node in nodes:
        membership[_field(node, "logicalId", "/nodes")] = (
            _field(node, "podId", "/nodes"),
            _field(node, "podNamespace", "/nodes"),
        )
    labels = {}
    for node in graph_nodes:
        if _field(node, "type", "/graph") != "podGroup":
            continue
        data = _field(node, "data", "/graph", dict)
        pod_id = _field(data, "podId", "/graph")
        label = data.get("podLabel")
        if label is not None and not isinstance(label, str):
            raise ValueError("/graph: invalid podLabel")
        labels[pod_id] = label
    groups = {}
    for row in ps:
        rid = _field(row, "rigId", "rig ps")
        logical = _field(row, "logicalId", "rig ps")
        _field(row, "rigName", "rig ps")
        _command(row)
        _running(row)
        if logical not in membership:
            raise ValueError(f"/nodes: missing logicalId {logical}")
        pod_id, namespace = membership[logical]
        groups.setdefault(rid, {}).setdefault(namespace, (pod_id, []))[1].append(row)
    result = {}
    for rid, pods in groups.items():
        tabs = []
        for namespace, (pod_id, rows) in pods.items():
            rows = sorted(
                rows,
                key=lambda row: (
                    ROLE_ORDER.get(row["logicalId"].rsplit(".", 1)[-1], 4),
                    row["logicalId"],
                ),
            )
            label = labels.get(pod_id)
            fallback = label is None
            if fallback:
                label = namespace.replace("-", " ").capitalize()
            for start in range(0, len(rows), 2):
                part = rows[start : start + 2]
                roles = [row["logicalId"].rsplit(".", 1)[-1] for row in part]
                tabs.append(
                    {
                        "label": f"{label}: {', '.join(roles)}",
                        "seats": [row["logicalId"] for row in part],
                        "rows": part,
                        "running": [row["logicalId"] for row in part if _running(row)],
                        "pod": namespace,
                        "label_fallback": fallback,
                    }
                )
        result[rid] = tabs
    return result


def _attached(pane, session):
    for process in pane.get("processes", []):
        args = process.get("args", []) if isinstance(process, dict) else []
        if (
            isinstance(args, list)
            and len(args) >= 5
            and isinstance(args[0], str)
            and Path(args[0]).name == "sh"
            and args[1] == "-c"
            and args[3:5] == ["openrig-tile", session]
        ):
            return True
        if isinstance(args, list) and any(
            Path(args[i]).name == "rig"
            and args[i + 1 : i + 4] == ["terminal", "attach", session]
            for i in range(max(0, len(args) - 3))
        ):
            return True
    return False


def _idle_shell(process_info):
    shell = process_info.get("shell_pid")
    foreground = process_info.get("foreground_process_group_id")
    return type(shell) is int and type(foreground) is int and shell == foreground


def _agent_differs(row, pane):
    """True when herdr names an agent in the pane other than the seat's own."""
    agent = _command(row)[1]
    return bool(agent) and pane.get("agent") is not None and pane["agent"] != agent


def _retry(retries, pane_id, now, reset):
    if reset:
        retries[pane_id] = {"count": 0, "next": now}
    entry = retries.setdefault(pane_id, {"count": 0, "next": now + 10})
    if entry["count"] == 3:
        return False, True
    if now < entry["next"]:
        return False, False
    entry["count"] += 1
    entry["next"] = now + REPAIR_WAITS[min(entry["count"], 2)]
    return True, False


def _workspace_map():
    """Read the declared pod workspaces: {rig name: {pod namespace: label}}."""
    path = os.environ.get("RIG_TILES_WORKSPACES") or str(
        Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        / "rig-tiles"
        / "workspaces.toml"
    )
    try:
        with open(path, "rb") as stream:
            declared = tomllib.load(stream)
    except FileNotFoundError:
        return {}
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ValueError(f"rig-tiles: {path}: invalid TOML: {error}") from error
    slugs = {}
    for rig_name, pods in declared.items():
        if not isinstance(pods, dict):
            raise ValueError(f"rig-tiles: {path}: {rig_name} is not a table")
        for pod, label in pods.items():
            if not isinstance(label, str) or not label:
                raise ValueError(
                    f"rig-tiles: {path}: {rig_name}.{pod} is not a non-empty string"
                )
            labels, rigs = slugs.setdefault(_slug(label), (set(), set()))
            labels.add(label)
            rigs.add(rig_name)
    for slug, (labels, rigs) in slugs.items():
        if len(labels) > 1:
            names = ", ".join(sorted(labels))
            raise ValueError(f"rig-tiles: {path}: labels {names} share a slug")
        if len(rigs) > 1:
            raise ValueError(
                f"rig-tiles: {path}: {labels.pop()} is declared under two rigs"
            )
        if slug in declared:
            raise ValueError(
                f"rig-tiles: {path}: {labels.pop()} names a rig key, {slug}"
            )
    return declared


def plan(desired, actual, retries=None, now=0, launched=(), pod_workspaces=None):
    """Return actions and anomalies without changing the actual snapshot."""
    result, _quiet = _plan(desired, actual, retries, now, launched, pod_workspaces)
    return result


def _plan(desired, actual, retries=None, now=0, launched=(), pod_workspaces=None):
    """Plan one pass; also return the seats that get no report this pass."""
    retries = retries if retries is not None else {}
    pod_workspaces = pod_workspaces or {}
    workspaces = _field(actual, "workspaces", "herdr", list)
    tabs = _field(actual, "tabs", "herdr", list)
    panes = _field(actual, "panes", "herdr", list)
    issues, actions, quiet = [], [], set()
    ending = set()
    rig_names = {
        _field(spec["rows"][0], "rigName", "rig ps")
        for specs in desired.values()
        for spec in specs
    }
    # How many rigs declare each logical id: a label outside a rig's own
    # workspaces only names a seat when exactly one rig has it.
    owners = defaultdict(int)
    for specs in desired.values():
        for logical in {row["logicalId"] for spec in specs for row in spec["rows"]}:
            owners[logical] += 1
    for rid, specs in desired.items():
        if not specs:
            continue
        rig_name = _field(specs[0]["rows"][0], "rigName", "rig ps")
        slugged = [(w, _slug(_label(w, "workspace"))) for w in workspaces]
        matches = [w for w, slug in slugged if slug == rig_name]
        if len(matches) != 1:
            issues.append(
                {
                    "rig": rig_name,
                    "reason": "no workspace" if not matches else "two workspaces match",
                }
            )
            continue
        wid = _field(matches[0], "workspace_id", "workspace")
        rig_home = (_label(matches[0], "workspace"), wid)
        declared = pod_workspaces.get(rig_name, {})
        homes, own = {}, {wid}
        for spec in specs:
            pod = spec["pod"]
            if pod in homes:
                continue
            label = declared.get(pod)
            if label is None:
                homes[pod] = rig_home
                continue
            if _slug(label) in rig_names:
                issues.append({"pod": pod, "reason": "workspace label names a rig"})
                homes[pod] = rig_home
                continue
            found = [
                _field(w, "workspace_id", "workspace")
                for w, slug in slugged
                if slug == _slug(label)
            ]
            own.update(found)
            if len(found) > 1:
                issues.append({"pod": pod, "reason": "two workspaces match"})
                homes[pod] = None
            else:
                homes[pod] = (label, found[0] if found else None)
        searched = {
            _field(w, "workspace_id", "workspace")
            for w, slug in slugged
            if slug not in rig_names or slug == rig_name
        } | own
        by_tab = {t["tab_id"]: t for t in tabs}
        rows = {row["logicalId"]: row for spec in specs for row in spec["rows"]}
        pod_of = {
            row["logicalId"]: spec["pod"] for spec in specs for row in spec["rows"]
        }
        identified = defaultdict(list)
        tile_of = {}
        for pane in panes:
            workspace = _field(pane, "workspace_id", "pane")
            if workspace not in searched:
                continue
            label = _label(pane, "pane")
            tab = by_tab.get(pane["tab_id"])
            if (
                tab is None
                or _field(tab, "workspace_id", "tab") != workspace
                or JOBS.fullmatch(_label(tab, "tab"))
            ):
                continue
            if JOB_PANE.fullmatch(label):
                if workspace in own:
                    issues.append(
                        {"pane": pane["pane_id"], "reason": "orphaned job pane"}
                    )
                continue
            named = label in rows and (workspace in own or owners[label] == 1)
            logical = (
                label
                if named
                else next(
                    (
                        key
                        for key, row in rows.items()
                        if _attached(pane, row["canonicalSessionName"])
                    ),
                    None,
                )
            )
            if logical:
                identified[logical].append(pane)
                tile_of[pane["pane_id"]] = logical
        duplicate = set()
        for logical, found in identified.items():
            if len(found) > 1:
                duplicate.add(logical)
                issues.append(
                    {
                        "seat": logical,
                        "reason": "duplicate tiles",
                        "panes": [p["pane_id"] for p in found],
                    }
                )
        running_pods = {spec["pod"] for spec in specs if spec["running"]}
        held = set()
        for tab in tabs:
            workspace = _field(tab, "workspace_id", "tab")
            if workspace not in searched or JOBS.fullmatch(_label(tab, "tab")):
                continue
            tab_panes = [p for p in panes if p["tab_id"] == tab["tab_id"]]
            seats = [tile_of.get(p["pane_id"]) for p in tab_panes]
            tiles = [s for s in seats if s and s not in duplicate]
            if not any(
                pod_of[s] in running_pods
                and homes[pod_of[s]] is not None
                and homes[pod_of[s]][1] != workspace
                for s in tiles
            ):
                continue
            pods = {pod_of[s] for s in seats if s}
            held |= pods
            if len(tiles) == len(seats) and len({homes[p] for p in pods}) == 1:
                home_label, home_id = homes[pod_of[tiles[0]]]
                actions.append(
                    {
                        "kind": "move_tab",
                        "tab_id": tab["tab_id"],
                        "label": _label(tab, "tab"),
                        "panes": [p["pane_id"] for p in tab_panes],
                        "seats": seats,
                        "workspace_label": home_label,
                        "workspace_id": home_id,
                    }
                )
            else:
                issues.append({"tab": tab["tab_id"], "reason": "mixed tab"})
        skipped = held | {pod for pod, home in homes.items() if home is None}
        quiet.update(s for s, pod in pod_of.items() if pod in skipped)
        for spec in specs:
            if spec["label_fallback"]:
                issues.append({"pod": spec["pod"], "reason": "pod label fallback"})
            if spec["pod"] in skipped:
                continue
            home_id = homes[spec["pod"]][1]
            ws_tabs = [t for t in tabs if t["workspace_id"] == home_id]
            ws_panes = [p for p in panes if p["workspace_id"] == home_id]
            if not spec["running"]:
                for logical in spec["seats"]:
                    if logical in identified:
                        issues.append({"seat": logical, "reason": "seat stopped"})
                continue
            matches = [t for t in ws_tabs if _label(t, "tab") == spec["label"]]
            tab = matches[0] if len(matches) == 1 else None
            if len(matches) > 1:
                issues.append({"tab": spec["label"], "reason": "duplicate tabs"})
                continue
            tab_panes = [p for p in ws_panes if tab and p["tab_id"] == tab["tab_id"]]
            unsafe = [
                p
                for p in tab_panes
                if not any(p in found for found in identified.values())
            ]
            if unsafe:
                issues.extend(
                    {"pane": p["pane_id"], "reason": "non-seat pane"} for p in unsafe
                )
                continue
            if tab is None:
                missing = [
                    logical for logical in spec["seats"] if logical not in identified
                ]
                if missing:
                    create = {
                        "kind": "create_tab",
                        "workspace_id": home_id,
                        "label": spec["label"],
                        "seat": missing[0],
                    }
                    if home_id is None:
                        create["workspace_label"] = homes[spec["pod"]][0]
                    actions.append(create)
                    for logical in missing[1:]:
                        actions.append(
                            {
                                "kind": "split",
                                "seat": logical,
                                "tab_label": spec["label"],
                                "beside": missing[0],
                            }
                        )
                for logical in spec["seats"]:
                    if logical not in spec["running"]:
                        issues.append({"seat": logical, "reason": "seat stopped"})
            else:
                for logical in spec["seats"]:
                    if logical not in identified:
                        issues.append({"seat": logical, "reason": "missing tile"})
            for logical in spec["seats"]:
                if logical in duplicate or logical not in identified:
                    continue
                row = rows[logical]
                pane = identified[logical][0]
                if not _running(row):
                    issues.append({"seat": logical, "reason": "seat stopped"})
                elif _attached(pane, row["canonicalSessionName"]):
                    if _agent_differs(row, pane):
                        actions.append(
                            {
                                "kind": "end_attach",
                                "pane_id": pane["pane_id"],
                                "session": row["canonicalSessionName"],
                            }
                        )
                        retries[pane["pane_id"]] = {"count": 0, "next": now}
                        ending.add(pane["pane_id"])
                    else:
                        retries.pop(pane["pane_id"], None)
                elif any(
                    process.get("unknown")
                    for process in pane.get("processes", [])
                    if isinstance(process, dict)
                ):
                    issues.append({"seat": logical, "reason": "pane process unknown"})
                    continue
                elif not _idle_shell(pane):
                    issues.append({"seat": logical, "reason": "pane busy"})
                    continue
                elif not _agent_differs(row, pane):
                    issues.append({"seat": logical, "reason": "tile not attached"})
                    ready, limit = _retry(
                        retries,
                        pane["pane_id"],
                        now,
                        row["canonicalSessionName"] in launched,
                    )
                    if limit:
                        issues.append(
                            {"seat": logical, "reason": "attach keeps exiting"}
                        )
                    elif ready:
                        actions.append(
                            {
                                "kind": "run",
                                "pane_id": pane["pane_id"],
                                "argv": _command(row)[0],
                            }
                        )
        for logical, found in identified.items():
            if logical in duplicate or logical in quiet or not _running(rows[logical]):
                continue
            pane = found[0]
            if pane["pane_id"] in ending:
                continue
            if _agent_differs(rows[logical], pane):
                issues.append({"seat": logical, "reason": "pane agent differs"})
            argv, agent = _command(rows[logical])
            if (
                agent
                and pane.get("agent") == agent
                and pane.get("report_source") != "rig-tiles"
            ):
                actions.append(
                    {
                        "kind": "report",
                        "pane_id": pane["pane_id"],
                        "agent": agent,
                        "argv": argv,
                    }
                )
    return {"actions": actions, "issues": issues}, quiet


@contextmanager
def _pass_lock():
    path = Path("/tmp") / f"rig-tiles-{os.getuid()}.lock"
    with path.open("a+b") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _read(adapter):
    rows = adapter.read_rig_ps()
    rigs = {}
    for row in rows:
        rigs.setdefault(_field(row, "rigId", "rig ps"), []).append(row)
    desired = {}
    for rid, members in rigs.items():
        desired.update(
            desired_state(
                members, adapter.read_rig_nodes(rid), adapter.read_rig_graph(rid)
            )
        )
    return desired, adapter.read_herdr()


def close_dead_job_panes(adapter, actual, idle, now):
    """Close each job pane whose job is dead; return the actions and the issues.

    A job pane is dead when herdr couldn't restore it, or when every look for
    IDLE_SECONDS found its shell idle. idle holds, per pane id, the label and the
    time of the first such look, and the watch keeps it between its passes."""
    jobs_tabs = {
        tab["tab_id"]
        for tab in _field(actual, "tabs", "herdr", list)
        if JOBS.fullmatch(_label(tab, "tab"))
    }
    panes = [
        *_field(actual, "panes", "herdr", list),
        *_field(actual, "unrestored", "herdr", list),
    ]
    left = defaultdict(int)
    dead, still_idle = [], {}
    for pane in panes:
        left[_field(pane, "workspace_id", "pane")] += 1
        label = _label(pane, "pane")
        if pane["tab_id"] not in jobs_tabs or not JOB.fullmatch(label):
            continue
        pane_id = pane["pane_id"]
        if pane.get("restore_error"):
            dead.append((pane, label, "not restored"))
        elif _idle_shell(pane):
            judged, since = idle.get(pane_id, (label, now))
            if judged != label:
                since = now
            still_idle[pane_id] = (label, since)
            if now - since >= IDLE_SECONDS:
                dead.append((pane, label, "idle for 5 minutes"))
    idle.clear()
    idle.update(still_idle)

    actions, issues = [], []
    for pane, label, reason in dead:
        pane_id, workspace = pane["pane_id"], pane["workspace_id"]
        # herdr closes a workspace with its last pane.
        if left[workspace] == 1:
            issues.append(
                {
                    "pane": pane_id,
                    "reason": "dead job pane is the last in its workspace",
                }
            )
            continue
        action = {
            "kind": "close_pane",
            "pane_id": pane_id,
            "label": label,
            "reason": reason,
        }
        try:
            if pane_id in still_idle:
                # An idle shell may have been given work since the list was read.
                found = adapter.read_pane(pane_id)
                if found is None:
                    left[workspace] -= 1
                    del idle[pane_id]
                    continue
                if not _idle_shell(found) or _label(found, "pane") != label:
                    del idle[pane_id]
                    continue
            adapter.apply(action)
            actions.append(action)
        except (OSError, RuntimeError, ValueError) as error:
            # Ending the pass here would lose the line that lists the panes
            # already closed, so this pane is reported and the pass goes on.
            gone = (
                isinstance(error, HerdrCommandError) and error.code == "pane_not_found"
            )
            if not gone:
                issues.append(
                    {"pane": pane_id, "reason": f"dead job pane not closed: {error}"}
                )
                continue
        left[workspace] -= 1
        idle.pop(pane_id, None)
    return actions, issues


def reconcile(adapter, retries=None, now=0, launched=(), idle=None):
    """Run one pass. Only a caller that keeps idle between passes closes job panes."""
    retries = retries if retries is not None else {}
    with _pass_lock():
        pod_workspaces = _workspace_map()
        desired, actual = _read(adapter)
        result, quiet = _plan(desired, actual, retries, now, launched, pod_workspaces)
        rows = {
            r["logicalId"]: r
            for specs in desired.values()
            for spec in specs
            for r in spec["rows"]
        }
        references = {
            _label(p, "pane"): p["pane_id"]
            for p in actual["panes"]
            if _label(p, "pane") in rows
        }
        tabs = {_label(t, "tab"): t["tab_id"] for t in actual["tabs"]}
        # Workspaces this pass created, by label, so a later tab reuses them.
        created = {}
        for action in result["actions"]:
            kind = action["kind"]
            if kind == "move_tab":
                _move_tab(adapter, action, created)
            elif kind == "create_tab":
                if action["workspace_id"] is not None:
                    reply = adapter.apply(action)
                elif action["workspace_label"] in created:
                    reply = adapter.apply(
                        {
                            "kind": "create_tab",
                            "workspace_id": created[action["workspace_label"]],
                            "label": action["label"],
                            "seat": action["seat"],
                        }
                    )
                else:
                    reply = adapter.apply(
                        {"kind": "create_workspace", "label": action["workspace_label"]}
                    )
                    created[action["workspace_label"]] = _field(
                        reply, "workspace_id", "create_workspace"
                    )
                    adapter.apply(
                        {
                            "kind": "rename_tab",
                            "tab_id": _field(reply, "tab_id", "create_workspace"),
                            "label": action["label"],
                        }
                    )
                pane_id = _field(reply, "pane_id", "create_tab")
                tabs[action["label"]] = _field(reply, "tab_id", "create_tab")
                logical = action["seat"]
                references[logical] = pane_id
                adapter.apply(
                    {"kind": "rename_pane", "pane_id": pane_id, "label": logical}
                )
                if _running(rows[logical]):
                    adapter.apply(
                        {
                            "kind": "run",
                            "pane_id": pane_id,
                            "argv": _command(rows[logical])[0],
                        }
                    )
            elif kind == "split":
                logical = action["seat"]
                reply = adapter.apply(
                    {
                        "kind": "split",
                        "seat": logical,
                        "tab_id": action.get("tab_id") or tabs[action["tab_label"]],
                        "beside": references[action["beside"]],
                    }
                )
                pane_id = _field(reply, "pane_id", "split")
                references[logical] = pane_id
                adapter.apply(
                    {"kind": "rename_pane", "pane_id": pane_id, "label": logical}
                )
                if _running(rows[logical]):
                    adapter.apply(
                        {
                            "kind": "run",
                            "pane_id": pane_id,
                            "argv": _command(rows[logical])[0],
                        }
                    )
            else:
                adapter.apply(action)
        fresh = adapter.read_herdr()
        reported = {a["pane_id"] for a in result["actions"] if a["kind"] == "report"}
        for pane in fresh["panes"]:
            logical = pane.get("label")
            if logical not in rows or logical in quiet or pane["pane_id"] in reported:
                continue
            argv, agent = _command(rows[logical])
            if (
                agent
                and pane.get("agent") == agent
                and pane.get("report_source") != "rig-tiles"
            ):
                action = {
                    "kind": "report",
                    "pane_id": pane["pane_id"],
                    "agent": agent,
                    "argv": argv,
                }
                adapter.apply(action)
                result["actions"].append(action)
        if idle is not None:
            actions, issues = close_dead_job_panes(adapter, fresh, idle, now)
            result["actions"] += actions
            result["issues"] += issues
        result["desired"] = desired
        return result


def _move_tab(adapter, action, created):
    """Move a tab's panes in order; herdr gives each moved pane a new id."""
    target = action["workspace_id"] or created.get(action["workspace_label"])
    previous = None
    for pane_id in action["panes"]:
        if previous:
            move = {
                "kind": "move_pane",
                "pane_id": pane_id,
                "tab_id": previous["tab_id"],
                "beside": previous["pane_id"],
            }
        elif target:
            move = {
                "kind": "move_pane",
                "pane_id": pane_id,
                "workspace_id": target,
                "label": action["label"],
            }
        else:
            move = {
                "kind": "move_pane",
                "pane_id": pane_id,
                "new_workspace": action["workspace_label"],
                "label": action["label"],
            }
        previous = adapter.apply(move)
        if not target:
            target = _field(previous, "workspace_id", "move_pane")
            created[action["workspace_label"]] = target


def status(adapter):
    pod_workspaces = _workspace_map()
    desired, actual = _read(adapter)
    return plan(desired, actual, pod_workspaces=pod_workspaces)["issues"]


def _processes(reply):
    info = _field(reply, "process_info", "pane process-info", dict)
    raw = _field(info, "foreground_processes", "pane process-info", list)
    result = []
    for process in raw:
        if isinstance(process, dict) and "argv" not in process:
            result.append({"args": [], "unknown": True})
            continue
        argv = _field(process, "argv", "pane process-info", list)
        if not all(isinstance(word, str) for word in argv):
            raise ValueError("pane process-info: invalid argv")
        result.append({"args": argv})
    return result


class HerdrCommandError(RuntimeError):
    def __init__(self, message, code):
        super().__init__(message)
        self.code = code


class CLIAdapter:
    """The single boundary for all OpenRig, daemon, and herdr calls."""

    def __init__(self, herdr_session=None):
        self.herdr_session = herdr_session
        # Pane id -> the agent's foreground process group when it was reported.
        self.reported = {}

    def _call(self, program, *args):
        command = [program, *args]
        if (
            program == "herdr"
            and self.herdr_session
            and self.herdr_session != "default"
        ):
            command = [program, "--session", self.herdr_session, *args]
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            message = f"{program} {' '.join(args[:2])} failed: {result.stderr.strip()}"
            if program == "herdr":
                try:
                    payload = json.loads(result.stderr)
                except ValueError:
                    payload = None
                error = payload.get("error") if isinstance(payload, dict) else None
                code = error.get("code") if isinstance(error, dict) else None
                raise HerdrCommandError(message, code)
            raise RuntimeError(message)
        return result.stdout

    def _json(self, program, *args):
        try:
            return json.loads(self._call(program, *args))
        except ValueError as error:
            raise ValueError(f"{program} {' '.join(args[:2])}: invalid JSON") from error

    def _api(self, path):
        try:
            with urllib.request.urlopen(
                "http://127.0.0.1:7433" + path, timeout=5
            ) as reply:
                return json.load(reply)
        except (OSError, urllib.error.URLError) as error:
            raise ConnectionError(f"127.0.0.1:7433 {path}: {error}") from error

    def read_rig_ps(self):
        try:
            rows = self._json("rig", "ps", "--nodes", "-A", "--json")
        except RuntimeError as error:
            raise ConnectionError(f"127.0.0.1:7433: {error}") from error
        if not isinstance(rows, list):
            raise ValueError("rig ps: expected list")
        return rows

    def read_rig_nodes(self, rig_id):
        result = self._api(f"/api/rigs/{rig_id}/nodes")
        if not isinstance(result, list):
            raise ValueError("/nodes: expected list")
        return result

    def read_rig_graph(self, rig_id):
        return self._api(f"/api/rigs/{rig_id}/graph")

    def _herdr(self, *args):
        return self._json("herdr", *args)

    def read_herdr(self):
        result = _field(
            self._herdr("workspace", "list"), "result", "workspace list", dict
        )
        workspaces = _field(result, "workspaces", "workspace list", list)
        tabs, panes, unrestored = [], [], []
        for workspace in workspaces:
            workspace_id = _field(workspace, "workspace_id", "workspace list")
            tab_reply = _field(
                self._herdr("tab", "list", "--workspace", workspace_id),
                "result",
                "tab list",
                dict,
            )
            tabs.extend(_field(tab_reply, "tabs", "tab list", list))
            pane_reply = _field(
                self._herdr("pane", "list", "--workspace", workspace_id),
                "result",
                "pane list",
                dict,
            )
            for item in _field(pane_reply, "panes", "pane list", list):
                pane_id = _field(item, "pane_id", "pane list")
                try:
                    detail_reply = self._herdr("pane", "get", pane_id)
                except HerdrCommandError as error:
                    if error.code == "pane_not_found":
                        continue
                    raise
                detail = _field(detail_reply, "result", "pane get", dict)
                pane = dict(_field(detail, "pane", "pane get", dict))
                try:
                    process_reply = self._herdr(
                        "pane", "process-info", "--pane", pane_id
                    )
                except HerdrCommandError as error:
                    if error.code != "pane_not_found":
                        raise
                    # herdr lists a pane it couldn't restore, but has no process.
                    if pane.get("restore_error"):
                        unrestored.append(
                            {
                                "pane_id": pane_id,
                                "tab_id": _field(pane, "tab_id", "pane get"),
                                "workspace_id": workspace_id,
                                "label": _label(pane, "pane get"),
                                "restore_error": pane["restore_error"],
                            }
                        )
                    continue
                self._add_processes(pane, process_reply)
                foreground = pane["foreground_process_group_id"]
                pane["report_source"] = (
                    "rig-tiles"
                    if type(foreground) is int
                    and self.reported.get(pane_id) == foreground
                    else None
                )
                panes.append(pane)
        return {
            "workspaces": workspaces,
            "tabs": tabs,
            "panes": panes,
            "unrestored": unrestored,
        }

    def _add_processes(self, pane, process_reply):
        process_result = _field(process_reply, "result", "pane process-info", dict)
        pane["processes"] = _processes(process_result)
        process_info = _field(
            process_result, "process_info", "pane process-info", dict
        )
        pane["shell_pid"] = process_info.get("shell_pid")
        pane["foreground_process_group_id"] = process_info.get(
            "foreground_process_group_id"
        )

    def read_pane(self, pane_id):
        """Read one pane again; None when it has gone."""
        try:
            detail_reply = self._herdr("pane", "get", pane_id)
            process_reply = self._herdr("pane", "process-info", "--pane", pane_id)
        except HerdrCommandError as error:
            if error.code == "pane_not_found":
                return None
            raise
        detail = _field(detail_reply, "result", "pane get", dict)
        pane = dict(_field(detail, "pane", "pane get", dict))
        self._add_processes(pane, process_reply)
        return pane

    def apply(self, action):
        kind = action["kind"]
        if kind == "create_tab":
            reply = self._herdr(
                "tab",
                "create",
                "--workspace",
                action["workspace_id"],
                "--label",
                action["label"],
                "--cwd",
                os.getcwd(),
                "--no-focus",
            )
            result = _field(reply, "result", "tab create", dict)
            tab = _field(result, "tab", "tab create", dict)
            root = _field(result, "root_pane", "tab create", dict)
            return {
                "tab_id": _field(tab, "tab_id", "tab create"),
                "pane_id": _field(root, "pane_id", "tab create"),
            }
        if kind == "split":
            reply = self._herdr(
                "pane",
                "split",
                action["beside"],
                "--direction",
                "right",
                "--ratio",
                "0.5",
                "--cwd",
                os.getcwd(),
                "--no-focus",
            )
            pane = _field(
                _field(reply, "result", "pane split", dict), "pane", "pane split", dict
            )
            return {"pane_id": _field(pane, "pane_id", "pane split")}
        if kind == "create_workspace":
            reply = self._herdr(
                "workspace",
                "create",
                "--label",
                action["label"],
                "--cwd",
                os.getcwd(),
                "--no-focus",
            )
            result = _field(reply, "result", "workspace create", dict)
            workspace = _field(result, "workspace", "workspace create", dict)
            tab = _field(result, "tab", "workspace create", dict)
            root = _field(result, "root_pane", "workspace create", dict)
            return {
                "workspace_id": _field(workspace, "workspace_id", "workspace create"),
                "tab_id": _field(tab, "tab_id", "workspace create"),
                "pane_id": _field(root, "pane_id", "workspace create"),
            }
        if kind == "move_pane":
            if "tab_id" in action:
                where = [
                    "--tab",
                    action["tab_id"],
                    "--target-pane",
                    action["beside"],
                    "--split",
                    "right",
                ]
            elif "workspace_id" in action:
                where = [
                    "--workspace",
                    action["workspace_id"],
                    "--new-tab",
                    "--label",
                    action["label"],
                ]
            else:
                where = [
                    "--new-workspace",
                    "--label",
                    action["new_workspace"],
                    "--tab-label",
                    action["label"],
                ]
            reply = self._herdr("pane", "move", action["pane_id"], *where, "--no-focus")
            result = _field(reply, "result", "pane move", dict)
            moved = _field(result, "move_result", "pane move", dict)
            pane = _field(moved, "pane", "pane move", dict)
            return {
                "pane_id": _field(pane, "pane_id", "pane move"),
                "tab_id": _field(pane, "tab_id", "pane move"),
                "workspace_id": _field(pane, "workspace_id", "pane move"),
            }
        if kind == "rename_tab":
            self._call("herdr", "tab", "rename", action["tab_id"], action["label"])
        elif kind == "rename_pane":
            self._call("herdr", "pane", "rename", action["pane_id"], action["label"])
        elif kind == "close_pane":
            self._call("herdr", "pane", "close", action["pane_id"])
        elif kind == "run":
            process_reply = self._herdr(
                "pane", "process-info", "--pane", action["pane_id"]
            )
            process_result = _field(process_reply, "result", "pane process-info", dict)
            _processes(process_result)
            process_info = _field(
                process_result, "process_info", "pane process-info", dict
            )
            if not _idle_shell(process_info):
                return {"skipped": "pane busy"}
            self._call(
                "herdr", "pane", "run", action["pane_id"], shlex.join(action["argv"])
            )
        elif kind == "end_attach":

            def process_info():
                reply = self._herdr("pane", "process-info", "--pane", action["pane_id"])
                result = _field(reply, "result", "pane process-info", dict)
                processes = _processes(result)
                info = _field(result, "process_info", "pane process-info", dict)
                return processes, info

            processes, info = process_info()
            group = info.get("foreground_process_group_id")
            shell = info.get("shell_pid")
            if (
                not _attached({"processes": processes}, action["session"])
                or type(group) is not int
                or group <= 1
                or type(shell) is not int
                or group == shell
            ):
                return {"skipped": "pane changed"}
            os.kill(-group, signal.SIGTERM)
            deadline = time.monotonic() + 5
            while True:
                _, info = process_info()
                if info.get("foreground_process_group_id") == info.get("shell_pid"):
                    return {"ended": True}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ended": False}
                time.sleep(min(0.2, remaining))
        elif kind == "report":
            process_result = _field(
                self._herdr("pane", "process-info", "--pane", action["pane_id"]),
                "result",
                "pane process-info",
                dict,
            )
            foreground = _field(
                process_result, "process_info", "pane process-info", dict
            ).get("foreground_process_group_id")
            self._call(
                "herdr",
                "pane",
                "report-agent-session",
                "--source",
                "rig-tiles",
                "--agent",
                action["agent"],
                action["pane_id"],
                "--",
                *action["argv"],
            )
            self.reported[action["pane_id"]] = foreground
        else:
            raise ValueError(f"unknown action {kind}")
        return {}


def watch(adapter, clock=None, stop=None):
    clock = clock or time.monotonic
    if stop is not None and stop():
        result = reconcile(adapter, now=clock())
        result["wake"] = "herdr-reconnect"
        return result
    retries, idle = {}, {}
    wakeups = queue.Queue()
    workers = (
        threading.Thread(target=_openrig_events, args=(wakeups,), daemon=True),
        threading.Thread(target=_herdr_events, args=(wakeups, adapter), daemon=True),
    )
    for worker in workers:
        worker.start()
    wakeups.put(("startup", ()))
    next_poll = clock() + 60
    previous_running = set()
    while True:
        timeout = max(0, next_poll - clock())
        try:
            source, launched = wakeups.get(timeout=timeout)
        except queue.Empty:
            source, launched = "poll", ()
            next_poll = clock() + 60
        time.sleep(0.5)
        sources = {source}
        launches = set(launched)
        while True:
            try:
                extra_source, extra_launches = wakeups.get_nowait()
            except queue.Empty:
                break
            sources.add(extra_source)
            launches.update(extra_launches)
        try:
            rows = adapter.read_rig_ps()
            running = {row["canonicalSessionName"] for row in rows if _running(row)}
            launches.update(running - previous_running)
            previous_running = running
            result = reconcile(
                adapter, retries, now=clock(), launched=launches, idle=idle
            )
            if any(action["kind"] == "end_attach" for action in result["actions"]):
                wakeups.put(("end_attach", ()))
            print(
                json.dumps(
                    {
                        "wake": sorted(sources),
                        "actions": result["actions"],
                        "issues": result["issues"],
                    }
                ),
                flush=True,
            )
        except (OSError, RuntimeError, ValueError) as error:
            print(f"rig-tiles: {error}", file=sys.stderr, flush=True)


def _openrig_events(wakeups):
    last_id = None
    while True:
        suffix = "?replay=0" if last_id is None else ""
        headers = {} if last_id is None else {"Last-Event-ID": str(last_id)}
        request = urllib.request.Request(
            "http://127.0.0.1:7433/api/events" + suffix, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=65) as stream:
                event_id, data = None, None
                for raw in stream:
                    line = raw.decode("utf-8").strip()
                    if line.startswith("id:"):
                        event_id = line[3:].strip()
                    elif line.startswith("data:"):
                        data = line[5:].strip()
                    elif not line and data:
                        if event_id is not None:
                            last_id = event_id
                        try:
                            event = json.loads(data)
                        except ValueError:
                            event = {}
                        kind = event.get("type") or event.get("event")
                        if kind in {
                            "node.launched",
                            "seat.fresh_launched",
                            "session.stopped",
                            "node.added",
                            "node.removed",
                        }:
                            session = event.get("canonicalSessionName") or event.get(
                                "sessionName"
                            )
                            wakeups.put(("openrig", (session,) if session else ()))
                        data, event_id = None, None
        except (OSError, urllib.error.URLError):
            time.sleep(5)


def _herdr_socket(session):
    config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    base = config / "herdr"
    return (
        base / "sessions" / session / "herdr.sock"
        if session and session != "default"
        else base / "herdr.sock"
    )


def _herdr_events(wakeups, adapter):
    while True:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(_herdr_socket(adapter.herdr_session)))
                # herdr subscribes by dotted names but emits underscore events.
                subscriptions = [
                    {"type": name}
                    for name in (
                        "pane.exited",
                        "pane.closed",
                        "pane.agent_detected",
                        "pane.moved",
                    )
                ]
                request = {
                    "id": "rig-tiles",
                    "method": "events.subscribe",
                    "params": {"subscriptions": subscriptions},
                }
                client.sendall((json.dumps(request) + "\n").encode())
                for raw in client.makefile("rb"):
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue
                    if event.get("id") == "rig-tiles":
                        result = event.get("result")
                        if (
                            isinstance(result, dict)
                            and result.get("type") == "subscription_started"
                        ):
                            wakeups.put(("herdr-reconnect", ()))
                        elif "error" in event:
                            error = event["error"]
                            detail = (
                                error.get("message")
                                if isinstance(error, dict)
                                else error
                            )
                            print(
                                "rig-tiles: herdr refused the event subscription: "
                                f"{detail}",
                                file=sys.stderr,
                                flush=True,
                            )
                            break
                    elif event.get("event") in {
                        "pane_exited",
                        "pane_closed",
                        "pane_agent_detected",
                        "pane_moved",
                    }:
                        wakeups.put(("herdr", ()))
        except OSError:
            pass
        time.sleep(5)


def _inside_dev():
    try:
        return 'name="dev"' in Path("/run/.containerenv").read_text()
    except OSError:
        return False


def main(argv=None, adapter=None):
    parser = argparse.ArgumentParser(prog="rig-tiles")
    parser.add_argument("mode", choices=("reconcile", "watch", "status"))
    args = parser.parse_args(argv)
    if adapter is None and not _inside_dev():
        command = [
            "distrobox",
            "enter",
            "dev",
            "--",
            "env",
            f"PATH={os.environ['PATH']}",
            os.path.realpath(__file__),
            *(argv if argv is not None else sys.argv[1:]),
        ]
        return subprocess.run(command, check=False).returncode
    adapter = adapter or CLIAdapter(os.environ.get("RIG_TILES_HERDR_SESSION"))
    try:
        if args.mode == "watch":
            watch(adapter)
        elif args.mode == "status":
            print(json.dumps(status(adapter)))
        else:
            result = reconcile(adapter, now=time.monotonic())
            print(
                json.dumps({"actions": result["actions"], "issues": result["issues"]})
            )
    except (OSError, RuntimeError, ValueError) as error:
        print(f"rig-tiles: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
