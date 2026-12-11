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
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request


ROLE_ORDER = {"owner": 0, "builder": 1, "reviewer": 2, "rules": 3}
REPAIR_WAITS = (10, 30, 90)
JOBS = re.compile(r"jobs(?: [0-9]+)?", re.IGNORECASE)
JOB_PANE = re.compile(r"^[a-z][a-z0-9_-]*: .+")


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


def plan(desired, actual, retries=None, now=0, launched=()):
    """Return actions and anomalies without changing the actual snapshot."""
    retries = retries if retries is not None else {}
    workspaces = _field(actual, "workspaces", "herdr", list)
    tabs = _field(actual, "tabs", "herdr", list)
    panes = _field(actual, "panes", "herdr", list)
    issues, actions = [], []
    for rid, specs in desired.items():
        if not specs:
            continue
        rig_name = _field(specs[0]["rows"][0], "rigName", "rig ps")
        matches = [w for w in workspaces if _slug(_label(w, "workspace")) == rig_name]
        if len(matches) != 1:
            issues.append(
                {
                    "rig": rig_name,
                    "reason": "no workspace" if not matches else "two workspaces match",
                }
            )
            continue
        wid = _field(matches[0], "workspace_id", "workspace")
        ws_tabs = [t for t in tabs if _field(t, "workspace_id", "tab") == wid]
        ws_panes = [p for p in panes if _field(p, "workspace_id", "pane") == wid]
        rows = {row["logicalId"]: row for spec in specs for row in spec["rows"]}
        identified = defaultdict(list)
        for pane in ws_panes:
            label = _label(pane, "pane")
            tab = next((t for t in ws_tabs if t["tab_id"] == pane["tab_id"]), None)
            if tab is None or JOBS.fullmatch(_label(tab, "tab")):
                continue
            if JOB_PANE.fullmatch(label):
                issues.append({"pane": pane["pane_id"], "reason": "orphaned job pane"})
                continue
            logical = (
                label
                if label in rows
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
        for spec in specs:
            if spec["label_fallback"]:
                issues.append({"pod": spec["pod"], "reason": "pod label fallback"})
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
                    actions.append(
                        {
                            "kind": "create_tab",
                            "workspace_id": wid,
                            "label": spec["label"],
                            "seat": missing[0],
                        }
                    )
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
            if logical in duplicate or not _running(rows[logical]):
                continue
            pane = found[0]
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
    return {"actions": actions, "issues": issues}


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


def reconcile(adapter, retries=None, now=0, launched=()):
    retries = retries if retries is not None else {}
    with _pass_lock():
        desired, actual = _read(adapter)
        result = plan(desired, actual, retries, now, launched)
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
        for action in result["actions"]:
            kind = action["kind"]
            if kind == "create_tab":
                reply = adapter.apply(action)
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
            if logical not in rows or pane["pane_id"] in reported:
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
        result["desired"] = desired
        return result


def status(adapter):
    desired, actual = _read(adapter)
    return plan(desired, actual)["issues"]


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
        tabs, panes = [], []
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
                    if error.code == "pane_not_found":
                        continue
                    raise
                process_result = _field(
                    process_reply, "result", "pane process-info", dict
                )
                pane["processes"] = _processes(process_result)
                process_info = _field(
                    process_result, "process_info", "pane process-info", dict
                )
                pane["shell_pid"] = process_info.get("shell_pid")
                pane["foreground_process_group_id"] = process_info.get(
                    "foreground_process_group_id"
                )
                foreground = pane["foreground_process_group_id"]
                pane["report_source"] = (
                    "rig-tiles"
                    if type(foreground) is int
                    and self.reported.get(pane_id) == foreground
                    else None
                )
                panes.append(pane)
        return {"workspaces": workspaces, "tabs": tabs, "panes": panes}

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
        if kind == "rename_pane":
            self._call("herdr", "pane", "rename", action["pane_id"], action["label"])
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
    retries = {}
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
            result = reconcile(adapter, retries, now=clock(), launched=launches)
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
                    for name in ("pane.exited", "pane.closed", "pane.agent_detected")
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
