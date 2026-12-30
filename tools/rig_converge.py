#!/usr/bin/python3
"""Converge merged OpenRig team declarations with running seats."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml


FULL_FIELDS = (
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
    "tmuxServerArgs",
)
# rig ps leaves this key out of a stopped seat's row; absent reads as null.
OPTIONAL_FULL_FIELDS = {"tmuxServerArgs": None}
REASON = "rig-converge: declared posture"
NEEDS_ACTION = {"add", "posture", "error"}
BUILDER_RULES = "rigs/claude-rules/builder.json"


def entry(kind, seat, message, **details):
    return {"kind": kind, "seat": seat, "message": message, **details}


def posture_kind(spec, member, runtime=None):
    runtime = runtime or member["runtime"]
    policy = member.get("permission_policy") or spec.get("permission_policy")
    if runtime == "claude-code" and policy == "builtin:auto":
        return "claude-auto"
    if runtime == member["runtime"] == "codex" and member.get("codex_permissions"):
        return "codex-openrig-seat"
    return None


def posture_commands(seat, rig, logical):
    return (
        f"rig policy apply auto --seat {seat} --reason '{REASON}'; "
        f"rig seat stop {seat} --reason '{REASON}'; rig launch {rig} {logical}"
    )


def rules_commands(seat, rig, logical, missing, shared):
    first = (
        ""
        if shared
        else ", after saving the member's claude_permissions as JSON in claude-rules.json"
    )
    path = (
        "~/Documents/workflow-engine/rigs/claude-rules/builder.json"
        if shared
        else "claude-rules.json"
    )
    return (
        f"missing deny rules: {', '.join(missing)}; "
        f"for openrig-team-owner@workflow-engine to run{first}: "
        f"rig seat set-permissions {seat} --rules {path} --reason '{REASON}'; "
        f"rig seat stop {seat} --reason '{REASON}'; rig launch {rig} {logical}"
    )


def make_plan(files, full, compact, markers, process_check, rules_check=None):
    """Return ordered, observable entries from declared and recorded state."""
    for record in full:
        for field in FULL_FIELDS:
            if field not in record and field not in OPTIONAL_FULL_FIELDS:
                raise ValueError(f"rig ps full row missing {field}")
    full = [{**OPTIONAL_FULL_FIELDS, **record} for record in full]
    for record in compact:
        for field in ("canonicalSessionName", "activity"):
            if field not in record:
                raise ValueError(f"rig ps compact row missing {field}")
    activities = {
        record["canonicalSessionName"]: record["activity"] for record in compact
    }
    by_rig = {}
    for record in full:
        by_rig.setdefault(record["rigName"], []).append(record)
    result = []
    declared_seats = set()
    for path, spec in sorted(files.items()):
        rig = spec["name"]
        rig_rows = by_rig.get(rig, [])
        if not rig_rows:
            result.append(entry("rig-not-running", rig, f"rig up {path}"))
            for pod in spec["pods"]:
                for member in pod["members"]:
                    declared_seats.add(f"{pod['id']}-{member['id']}@{rig}")
            continue
        for pod in spec["pods"]:
            pod_id = pod["id"]
            pod_rows = [r for r in rig_rows if r["podNamespace"] == pod_id]
            if not pod_rows:
                result.append(
                    entry("add-pod", f"{pod_id}@{rig}", f"rig expand {rig} {pod_id}")
                )
            missing = []
            for member in pod["members"]:
                seat = f"{pod_id}-{member['id']}@{rig}"
                declared_seats.add(seat)
                record = next(
                    (
                        r
                        for r in pod_rows
                        if r["logicalId"] == f"{pod_id}.{member['id']}"
                    ),
                    None,
                )
                if record is None:
                    missing.append((seat, member))
                    continue
                differences = []
                if record["runtime"] != member["runtime"]:
                    differences.append(
                        f"rig seat set-runtime {seat} {member['runtime']}"
                    )
                if record["agentRef"] != member["agent_ref"]:
                    differences.append(
                        f"remove-and-add {seat} for agent ref {member['agent_ref']}"
                    )
                if (
                    member.get("model")
                    and record["model"]
                    and member["model"] != record["model"]
                ):
                    differences.append(f"model differs for {seat}")
                if differences:
                    result.append(entry("drift", seat, "; ".join(differences)))
                if (
                    record["runtime"] != member["runtime"]
                    and record["runtime"] != "claude-code"
                ):
                    continue
                if record["intentionallyStopped"] and seat not in markers:
                    continue
                kind = posture_kind(spec, member, record["runtime"])
                if kind:
                    good, problem = process_check(
                        {
                            "row": record,
                            "kind": kind,
                            "moved": record["runtime"] != member["runtime"],
                        }
                    )
                    if not good:
                        if seat in markers and record["runtime"] == member["runtime"]:
                            result.append(
                                entry(
                                    "posture",
                                    seat,
                                    problem
                                    or posture_commands(seat, rig, record["logicalId"]),
                                    row=record,
                                    member=member,
                                    spec=spec,
                                    activity=activities.get(seat),
                                )
                            )
                        else:
                            result.append(
                                entry(
                                    "posture drift",
                                    seat,
                                    posture_commands(seat, rig, record["logicalId"]),
                                )
                            )
                if record["runtime"] == "claude-code" and rules_check is not None:
                    unheld, error = rules_check(record, member)
                    if error:
                        # One unusable shared list is one error, however many
                        # builders need it.
                        if not any(e["message"] == error for e in result):
                            result.append(entry("error", seat, error))
                    elif unheld:
                        result.append(
                            entry(
                                "rules drift",
                                seat,
                                rules_commands(
                                    seat,
                                    rig,
                                    record["logicalId"],
                                    unheld,
                                    member["runtime"] == "codex",
                                ),
                            )
                        )
            if pod_rows and missing:
                if all(r["intentionallyStopped"] for r in pod_rows):
                    result.append(
                        entry(
                            "pod stopped",
                            f"{pod_id}@{rig}",
                            f"pod stopped: {len(missing)} declared seats not added",
                        )
                    )
                else:
                    for seat, member in missing:
                        result.append(
                            entry(
                                "add",
                                seat,
                                f"rig add {rig} {pod_id} <fragment>",
                                member=member,
                                spec=spec,
                                pod=pod_id,
                            )
                        )
    declared_rigs = {spec["name"] for spec in files.values()}
    for record in full:
        if (
            record["rigName"] in declared_rigs
            and record["canonicalSessionName"] not in declared_seats
        ):
            result.append(
                entry(
                    "extra",
                    record["canonicalSessionName"],
                    "recorded seat not declared",
                )
            )
    for seat in sorted(markers - declared_seats):
        result.append(entry("stale marker", seat, "marker has no declared seat"))
    return result


def find_seat_process(shell_pid, processes, runtime):
    """Select the nearest agent executable under a seat pane shell."""
    pending = [(int(shell_pid), 0)]
    seen = set()
    matches = []
    while pending:
        pid, depth = pending.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        for process in processes:
            if int(process["ppid"]) == pid:
                child_pid = int(process["pid"])
                pending.append((child_pid, depth + 1))
                exe = process["exe"]
                is_agent = (
                    runtime == "claude-code" and "/.local/share/claude/versions/" in exe
                ) or (runtime == "codex" and Path(exe).name == "codex")
                if is_agent:
                    matches.append((depth + 1, process))
    if not matches:
        raise ValueError("seat process not found")
    nearest = min(depth for depth, _ in matches)
    nearest_matches = [process for depth, process in matches if depth == nearest]
    if len(nearest_matches) != 1:
        raise ValueError("several seat processes")
    return nearest_matches[0]


def read_processes(proc_root=Path("/proc")):
    """Read visible process ancestry and command lines; inaccessible entries vanish."""
    result = []
    for folder in proc_root.iterdir():
        if not folder.name.isdigit():
            continue
        try:
            stat = (folder / "stat").read_text()
            fields = stat[stat.rfind(")") + 2 :].split()
            result.append(
                {
                    "pid": int(folder.name),
                    "ppid": int(fields[1]),
                    "comm": (folder / "comm").read_text().strip(),
                    "exe": os.readlink(folder / "exe"),
                    "cmdline": [
                        arg.decode(errors="replace")
                        for arg in (folder / "cmdline").read_bytes().split(b"\0")
                        if arg
                    ],
                }
            )
        except (OSError, ValueError, IndexError):
            continue
    return result


def default_runner(args):
    completed = subprocess.run(args, text=True, capture_output=True, check=False)
    return completed.returncode, completed.stdout, completed.stderr


def _validate_team(parsed):
    if (
        not isinstance(parsed, dict)
        or not isinstance(parsed.get("name"), str)
        or not isinstance(parsed.get("pods"), list)
    ):
        raise ValueError("missing name or pods")
    for pod in parsed["pods"]:
        if (
            not isinstance(pod, dict)
            or not pod.get("id")
            or not isinstance(pod.get("members"), list)
        ):
            raise ValueError("pod missing id or members")
        for member in pod["members"]:
            for field in ("id", "runtime", "agent_ref"):
                if not isinstance(member, dict) or not member.get(field):
                    raise ValueError(f"member missing {field}")
    return parsed


def _posture_ok(kind, command_line):
    pairs = list(zip(command_line, command_line[1:]))
    if kind == "claude-auto":
        return ("--permission-mode", "auto") in pairs
    return ("-a", "never") in pairs and (
        "-c",
        'default_permissions="openrig-seat"',
    ) in pairs


def _json_object(text):
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _deny_from_settings(command_line):
    """Read the last inline Claude settings value, if it has a deny list."""
    settings = None
    for index, argument in enumerate(command_line):
        if argument == "--settings":
            settings = (
                command_line[index + 1] if index + 1 < len(command_line) else None
            )
        elif argument.startswith("--settings="):
            settings = argument.split("=", 1)[1]
    permissions = _json_object(settings or "").get("permissions")
    if not isinstance(permissions, dict):
        return []
    deny = permissions.get("deny")
    return deny if isinstance(deny, list) else []


def _refusal_message(result):
    """Name OpenRig's refusal as rig add's own text output does (add.js 129-131)."""
    if result.get("message"):
        return str(result["message"])
    if result.get("errors"):
        return "; ".join(map(str, result["errors"]))
    if result.get("error"):
        return str(result["error"])
    return ""


def _display(item):
    return f"{item['kind']}: {item['seat']}: {item['message']}"


def run_mode(mode, runner, repo, home, processes, output):
    """Fetch, plan and optionally apply one serialized convergence pass."""
    repo, home = Path(repo), Path(home)
    state = home / ".openrig/state/rig-converge"
    pending = state / "pending"
    log_file = home / ".openrig/logs/rig-converge.log"
    pending.mkdir(parents=True, exist_ok=True)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a") as lock, log_file.open("a") as log:
        fcntl.flock(lock, fcntl.LOCK_EX)

        def command(args):
            code, stdout, stderr = runner(args)
            log.write(
                f"command: {args!r} => {code}: {stderr.strip() or stdout.strip()}\n"
            )
            log.flush()
            return code, stdout, stderr

        def say(message):
            output.write(message + "\n")
            log.write(message + "\n")

        def finish(code):
            log.write(f"exit: {code}\n")
            log.flush()
            return code

        code, _, error = command(["git", "-C", str(repo), "fetch", "origin", "main"])
        if code:
            say(f"fetch failed: {error.strip()}")
            return finish(1)
        code, listing, error = command(
            [
                "git",
                "-C",
                str(repo),
                "ls-tree",
                "-r",
                "--name-only",
                "origin/main",
                "rigs",
            ]
        )
        if code:
            say(f"team file unreadable: rigs: {error.strip()}")
            return finish(1)
        files = {}
        errors = []
        for path in listing.splitlines():
            if not (
                path.startswith("rigs/")
                and path.count("/") == 1
                and path.endswith(".yaml")
            ):
                continue
            code, source, error = command(
                ["git", "-C", str(repo), "show", f"origin/main:{path}"]
            )
            try:
                if code:
                    raise ValueError(error.strip())
                files[path] = _validate_team(yaml.safe_load(source))
            except (ValueError, yaml.YAMLError) as exc:
                errors.append(f"team file unreadable: {path}: {exc}")
        code, full_text, error = command(
            ["rig", "ps", "--nodes", "-A", "--full", "--json"]
        )
        if code:
            say(f"rig ps full failed: {error.strip()}")
            return finish(1)
        code, compact_text, error = command(["rig", "ps", "--nodes", "-A", "--json"])
        if code:
            say(f"rig ps compact failed: {error.strip()}")
            return finish(1)
        try:
            full, compact = json.loads(full_text), json.loads(compact_text)
            if not isinstance(full, list) or not isinstance(compact, list):
                raise ValueError("rig ps payload must be a list")
            markers = {path.name for path in pending.iterdir() if path.is_file()}
            verified_markers = set()

            agents = {}

            def seat_agent(record):
                seat = record["canonicalSessionName"]
                if seat in agents:
                    return agents[seat]
                server = record["tmuxServerArgs"]
                if server is None:
                    agents[seat] = (None, "seat process not found")
                    return agents[seat]
                if not isinstance(server, list):
                    raise ValueError("tmuxServerArgs must be a list or null")
                code, pid_text, _ = command(
                    ["tmux", *server, "list-panes", "-t", seat, "-F", "#{pane_pid}"]
                )
                if code:
                    agents[seat] = (None, "seat process not found")
                    return agents[seat]
                try:
                    pid = int(pid_text.strip())
                    agent = find_seat_process(pid, processes(pid), record["runtime"])
                except (ValueError, OSError) as exc:
                    problem = (
                        str(exc)
                        if str(exc) == "several seat processes"
                        else "seat process not found"
                    )
                    agents[seat] = (None, problem)
                    return agents[seat]
                agents[seat] = (agent, "")
                return agents[seat]

            def check(info):
                record, kind = info["row"], info["kind"]
                agent, problem = seat_agent(record)
                if agent is None:
                    return False, problem
                good = _posture_ok(kind, agent["cmdline"])
                seat = record["canonicalSessionName"]
                # A right mode on another runtime confirms nothing about the
                # declared one, so a moved seat keeps its marker.
                if good and seat in markers and not info.get("moved"):
                    verified_markers.add(seat)
                return good, "posture missing from seat process"

            shared_rules = None

            def builder_rules():
                nonlocal shared_rules
                if shared_rules is None:
                    code, source, error = command(
                        ["git", "-C", str(repo), "show", f"origin/main:{BUILDER_RULES}"]
                    )
                    if code:
                        shared_rules = (None, error.strip() or f"git show exit {code}")
                    else:
                        try:
                            value = json.loads(source)
                            if not isinstance(value, dict) or not isinstance(
                                value.get("deny"), list
                            ):
                                raise ValueError("expected an object with a deny list")
                            shared_rules = (value["deny"], None)
                        except (ValueError, TypeError) as exc:
                            shared_rules = (None, str(exc))
                return shared_rules

            def rules_check(record, member):
                agent, _ = seat_agent(record)
                if agent is None:
                    return None, None
                if member["runtime"] == "codex":
                    declared, error = builder_rules()
                    if error:
                        return None, f"rules file unreadable: {BUILDER_RULES}: {error}"
                else:
                    permissions = member.get("claude_permissions") or {}
                    declared = permissions.get("deny", [])
                if not isinstance(declared, list):
                    declared = []
                observed = _deny_from_settings(agent["cmdline"])
                return [rule for rule in declared if rule not in observed], None

            planned = make_plan(files, full, compact, markers, check, rules_check)
        except (ValueError, TypeError, KeyError) as exc:
            say(f"running state unreadable: {exc}")
            return finish(1)
        for error in errors:
            say(error)
        for item in planned:
            say(_display(item))
        if mode == "plan":
            return finish(
                int(bool(errors or any(e["kind"] in NEEDS_ACTION for e in planned)))
            )
        for seat in sorted(verified_markers):
            (pending / seat).unlink()
            say(f"posture verified: {seat}")
        remaining = bool(errors)
        operator = None
        for item in planned:
            if item["kind"] not in NEEDS_ACTION:
                continue
            if item["kind"] == "error":
                remaining = True
                continue
            seat = item["seat"]
            if item["kind"] == "add":
                member = item["member"]
                cwd = member.get("cwd")
                code, is_repo, _ = command(
                    ["git", "-C", str(cwd or ""), "rev-parse", "--is-inside-work-tree"]
                )
                if code or is_repo.strip() != "true":
                    say(f"seat folder is not a repository: {seat}")
                    remaining = True
                    continue
                marker = pending / seat
                marker.touch()
                with tempfile.TemporaryDirectory(prefix="rig-converge-") as temp:
                    fragment = Path(temp) / "member.yaml"
                    fragment.write_text(yaml.safe_dump(member, sort_keys=False))
                    code, response, error = command(
                        [
                            "rig",
                            "add",
                            item["spec"]["name"],
                            item["pod"],
                            str(fragment),
                            "--rig-root",
                            str(repo / "rigs"),
                            "--json",
                        ]
                    )
                add_result = _json_object(response)
                if add_result.get("ok") is not True:
                    marker.unlink()
                    message = _refusal_message(add_result) or (
                        error.strip() or response.strip()
                    )
                    say(f"add failed: {seat}: {message}")
                    remaining = True
                    continue
                kind = posture_kind(item["spec"], member)
                if not kind:
                    marker.unlink()
                    continue
                activity = "idle"
                stopped = False
            else:
                marker = pending / seat
                kind = posture_kind(item["spec"], item["member"])
                activity = item.get("activity")
                stopped = item["row"]["intentionallyStopped"]
            if kind != "claude-auto":
                say(f"posture: {seat}: Codex posture repair unproven")
                remaining = True
                continue
            if activity == "working":
                say(f"posture deferred: {seat}: seat working")
                remaining = True
                continue
            if operator is None:
                code, address, error = command(
                    ["rig", "config", "get", "agents.operator_session"]
                )
                if code or not address.strip():
                    say(f"operator address unknown: {seat}: {error.strip()}")
                    remaining = True
                    continue
                operator = address.strip()
            sequence = [
                [
                    "rig",
                    "policy",
                    "apply",
                    "auto",
                    "--seat",
                    seat,
                    "--operator",
                    operator,
                    "--reason",
                    REASON,
                ]
            ]
            if not stopped:
                sequence.append(["rig", "seat", "stop", seat, "--reason", REASON])
            sequence.append(
                ["rig", "seat", "launch", seat, "--fresh", "--reason", REASON]
            )
            failed = False
            for args in sequence:
                code, response, error = command(args)
                if code:
                    say(
                        f"posture step failed: {seat}: {error.strip() or response.strip()}"
                    )
                    remaining = failed = True
                    break
            if failed:
                continue
            code, check_text, error = command(
                ["rig", "ps", "--nodes", "-A", "--full", "--json"]
            )
            if code:
                say(f"seat process not found: {seat}: {error.strip()}")
                remaining = True
                continue
            try:
                check_rows = json.loads(check_text)
                record = next(
                    (r for r in check_rows if r.get("canonicalSessionName") == seat),
                    None,
                )
                if record is None or record.get("tmuxServerArgs") is None:
                    good, problem = False, "seat process not found"
                else:
                    # The relaunch replaced the process read before the repair.
                    agents.pop(seat, None)
                    good, problem = check({"row": record, "kind": kind})
            except (ValueError, TypeError, KeyError) as exc:
                good, problem = False, str(exc)
            if good:
                marker.unlink()
                say(f"posture repaired: {seat}")
            else:
                say(f"posture check failed: {seat}: {problem}")
                remaining = True
        return finish(int(remaining))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "apply"))
    args = parser.parse_args(argv)
    try:
        in_dev = 'name="dev"' in Path("/run/.containerenv").read_text()
    except OSError:
        in_dev = False
    if not in_dev:
        return subprocess.run(
            [
                "distrobox",
                "enter",
                "dev",
                "--",
                "env",
                f"PATH={os.environ['PATH']}",
                str(Path(__file__).resolve()),
                *(argv if argv is not None else sys.argv[1:]),
            ],
            check=False,
        ).returncode
    return run_mode(
        args.mode,
        default_runner,
        Path.home() / "Documents/workflow-engine",
        Path.home(),
        lambda _: read_processes(),
        sys.stdout,
    )


if __name__ == "__main__":
    sys.exit(main())
