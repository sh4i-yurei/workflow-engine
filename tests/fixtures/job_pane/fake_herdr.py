"""Stateful herdr 0.9.5 stand-in for job-pane's public command tests."""

import copy
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time


ROOT = Path(os.environ["FAKE_HERDR_DIR"])
ARGS = sys.argv[1:]
WORDS = " ".join(ARGS[:2])


def emit(value):
    print(json.dumps(value, ensure_ascii=False))


def error(code, message):
    print(
        json.dumps(
            {
                "error": {"code": code, "message": message},
                "id": f"cli:{WORDS.replace(' ', ':')}",
            }
        ),
        file=sys.stderr,
    )
    raise SystemExit(1)


def locked():
    path = os.environ.get("FAKE_LOCK_FILE")
    if not path:
        return None
    with open(path, "rb") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(file, fcntl.LOCK_UN)
        return False


def update(action):
    with open(ROOT / "state.lock", "a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads((ROOT / "state.json").read_text())
        result = action(state)
        # Tests read the state without the lock, while a pane's shell may be writing it.
        # Replacing the file in one step means they never find it half written.
        new = ROOT / "state.new"
        new.write_text(json.dumps(state))
        os.replace(new, ROOT / "state.json")
        return result


def flag(name, default=None):
    try:
        return ARGS[ARGS.index(name) + 1]
    except (ValueError, IndexError):
        return default


def screen(pane):
    return ROOT / f"screen-{pane.replace(':', '-')}.txt"


def make_pane(state, tab_id, cwd, rows=15):
    pane = copy.deepcopy(
        json.loads((Path(__file__).parent / "pane.json").read_text())["result"]["pane"]
    )
    state["next"] += 1
    pane_id = f"wK:pNEW{state['next']}"
    pane.update(
        pane_id=pane_id,
        tab_id=tab_id,
        cwd=cwd,
        foreground_cwd=cwd,
        terminal_title=cwd,
        terminal_title_stripped=cwd,
        agent=None,
        agent_status="unknown",
        scroll={**pane["scroll"], "viewport_rows": rows},
    )
    pane.pop("label", None)
    state["panes"].append(pane)
    state["prompt_due"][pane_id] = (
        None
        if os.environ.get("FAKE_PROMPT_DELAY") == "never"
        else time.time() + float(os.environ.get("FAKE_PROMPT_DELAY", "0"))
    )
    screen(pane_id).write_text("")
    return pane


def record(state):
    with open(ROOT / "calls", "a") as file:
        entry = {"args": ARGS, "locked": locked()}
        if os.environ.get("FAKE_READ_STDIN"):
            entry["stdin"] = sys.stdin.read()
        file.write(json.dumps(entry) + "\n")


def first(state, key, value):
    return next((part for part in state[key] if part[f"{key[:-1]}_id"] == value), None)


def remove(state, pane):
    state["panes"].remove(pane)
    tab = first(state, "tabs", pane["tab_id"])
    tab["pane_count"] -= 1
    if tab["pane_count"] == 0:
        state["tabs"].remove(tab)


def run(state):
    record(state)
    failures = os.environ.get("FAKE_FAIL", "").split(",")
    if WORDS in failures:
        if "FAKE_FAIL_TEXT" in os.environ:
            print(os.environ["FAKE_FAIL_TEXT"], file=sys.stderr)
            raise SystemExit(1)
        error(
            os.environ.get("FAKE_FAIL_CODE", "fake_failure"),
            f"injected failure in {WORDS}",
        )
    if os.environ.get("FAKE_SHAPE") == WORDS:
        print(os.environ.get("FAKE_SHAPE_TEXT", '{"result": {}}'))
        return
    if WORDS == "workspace list":
        emit(
            {"id": "cli:workspace:list", "result": {"workspaces": state["workspaces"]}}
        )
    elif WORDS == "tab list":
        tabs = [
            tab for tab in state["tabs"] if tab["workspace_id"] == flag("--workspace")
        ]
        if "FAKE_LIST_DELAY" in os.environ:
            time.sleep(float(os.environ["FAKE_LIST_DELAY"]))
        emit({"id": "cli:tab:list", "result": {"tabs": tabs}})
    elif WORDS == "pane list":
        panes = [
            pane
            for pane in state["panes"]
            if pane["workspace_id"] == flag("--workspace")
        ]
        emit({"id": "cli:pane:list", "result": {"panes": panes}})
    elif WORDS == "pane split":
        source = first(state, "panes", ARGS[2])
        if source is None:
            error("pane_not_found", f"pane {ARGS[2]} not found")
        rows = source["scroll"]["viewport_rows"]
        if flag("--direction") == "down":
            source["scroll"]["viewport_rows"] = (rows + 1) // 2
            rows = rows // 2
        pane = make_pane(state, source["tab_id"], flag("--cwd"), rows)
        first(state, "tabs", source["tab_id"])["pane_count"] += 1
        emit({"id": "cli:pane:split", "result": {"pane": pane, "type": "pane_info"}})
    elif WORDS == "tab create":
        state["next"] += 1
        tab_id = f"wK:tNEW{state['next']}"
        tab = {
            "tab_id": tab_id,
            "workspace_id": flag("--workspace"),
            "label": flag("--label"),
            "number": 1,
            "pane_count": 1,
        }
        state["tabs"].append(tab)
        pane = make_pane(state, tab_id, flag("--cwd"))
        emit(
            {
                "id": "cli:tab:create",
                "result": {"type": "tab_created", "tab": tab, "root_pane": pane},
            }
        )
    elif WORDS in (
        "pane rename",
        "pane get",
        "pane close",
        "pane run",
        "pane report-agent",
        "pane release-agent",
    ):
        pane = first(state, "panes", ARGS[2])
        if pane is None:
            error("pane_not_found", f"pane {ARGS[2]} not found")
        if WORDS == "pane rename":
            pane["label"] = ARGS[3]
            emit(
                {"id": "cli:pane:rename", "result": {"type": "pane_info", "pane": pane}}
            )
        elif WORDS == "pane get":
            emit({"id": "cli:pane:get", "result": {"type": "pane_info", "pane": pane}})
        elif WORDS == "pane close":
            remove(state, pane)
            emit({"id": "cli:pane:close", "result": {"type": "ok"}})
            pid = state["pids"].get(pane["pane_id"])
            if pid:
                return pid
        elif WORDS == "pane run":
            due = state["prompt_due"].get(pane["pane_id"])
            if due is None or time.time() < due:
                state["lost"].append(pane["pane_id"])
            else:
                env = os.environ.copy()
                # A shell that isn't told to exit goes on to the next line and stays.
                stayed = ROOT / f"stayed-{pane['pane_id'].replace(':', '-')}"
                typed = (
                    f"(\n{ARGS[3]}\n: > '{stayed}'\n)\n"
                    f"[ -e '{stayed}' ] || herdr shell exited {pane['pane_id']}\n"
                )
                env["FAKE_PANE_ID"] = pane["pane_id"]
                with open(screen(pane["pane_id"]), "a") as output:
                    process = subprocess.Popen(
                        ["bash", "-c", typed],
                        cwd=pane["cwd"],
                        env=env,
                        stdout=output,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                state["pids"][pane["pane_id"]] = process.pid
        elif WORDS == "pane report-agent":
            pane["agent"] = flag("--agent")
            pane["agent_status"] = flag("--state")
        elif WORDS == "pane release-agent":
            pane["agent"] = None
    else:
        error("unknown_command", WORDS)


def wait_output():
    pane_id = ARGS[2]
    if WORDS in os.environ.get("FAKE_FAIL", "").split(","):
        update(record)
        error(
            os.environ.get("FAKE_FAIL_CODE", "fake_failure"),
            f"injected failure in {WORDS}",
        )
    if os.environ.get("FAKE_SHAPE") == WORDS:
        update(record)
        print(os.environ.get("FAKE_SHAPE_TEXT", '{"result": {}}'))
        return
    timeout = flag("--timeout")
    deadline = (
        None
        if timeout is None
        else time.monotonic()
        + int(timeout) / 1000 * float(os.environ.get("FAKE_TIME_SCALE", "1"))
    )
    regex = re.compile(flag("--regex"))
    while True:

        def check(state):
            record(state) if not getattr(check, "recorded", False) else None
            check.recorded = True
            pane = first(state, "panes", pane_id)
            if pane is None:
                return None, None
            due = state["prompt_due"].get(pane_id)
            if (
                due is not None
                and time.time() >= due
                and not state["prompted"].get(pane_id)
            ):
                with open(screen(pane_id), "a") as file:
                    file.write("📦[sh4i_yurei@dev scratchpad]$\n")
                state["prompted"][pane_id] = True
            lines = screen(pane_id).read_text().splitlines()
            return pane, next((line for line in lines if regex.search(line)), None)

        pane, matched = update(check)
        if pane is None:
            error("pane_not_found", f"pane {pane_id} not found")
        if matched is not None:
            emit(
                {
                    "id": "cli:pane:wait-output",
                    "result": {
                        "type": "output_matched",
                        "pane_id": pane_id,
                        "matched_line": matched,
                    },
                }
            )
            return
        if deadline is not None and time.monotonic() >= deadline:
            error("timeout", "timed out waiting for output match")
        time.sleep(0.05)


def shell_exited(state):
    pane = first(state, "panes", ARGS[2])
    if pane is not None:
        remove(state, pane)


if WORDS == "pane wait-output":
    wait_output()
elif WORDS == "shell exited":
    update(shell_exited)
else:
    process_group = update(run)
    if WORDS == "pane close" and process_group:
        try:
            os.killpg(process_group, signal.SIGTERM)
        except ProcessLookupError:
            pass
