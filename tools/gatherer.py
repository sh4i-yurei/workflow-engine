#!/usr/bin/env python3
"""Queue and sandbox operations for the local read-only gatherer seat."""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


DOCUMENTS = Path("/var/home/sh4i_yurei/Documents")
HOME = Path("/var/home/sh4i_yurei")
WINDOW = 16384
REPLY = 2048
MARGIN = 4096
BYTES_PER_TOKEN = 3
RESULT_LIMIT = 12000
NO_ROOM = "[no room left for more reading: call answer_row now with what you have, or start with NOT FOUND:]\n"
STATE_CHANGED = 3
REF = re.compile(r"^(\S+):(\d+)(?:-(\d+))?$")
PI_FILES = (
    "settings.json",
    "models.json",
    "APPEND_SYSTEM.md",
    "extensions/gatherer.ts",
)
CODE_FOLDERS = (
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
VAULT_FOLDERS = (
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


class GathererError(Exception):
    pass


def call_rig(*args):
    result = subprocess.run(["rig", *args], capture_output=True, text=True, check=False)
    if result.returncode:
        raise GathererError((result.stderr or result.stdout).strip())
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise GathererError(f"rig returned invalid JSON: {error}") from error


def take(attempted):
    rows = call_rig(
        "queue", "list", "--owned", "--state", "pending,in-progress", "--json"
    )
    rows = [row for row in rows if "stuck-sweep-finding" not in row.get("tags", [])]
    active = next(
        (
            row
            for row in rows
            if row["state"] == "in-progress" and row["qitemId"] not in attempted
        ),
        None,
    )
    if active is None:
        for row in sorted(
            (row for row in rows if row["state"] == "pending"),
            key=lambda item: item["tsCreated"],
        ):
            try:
                call_rig("queue", "claim", row["qitemId"], "--json")
            except GathererError as error:
                if "qitem_not_claimable" in str(error) or "qitem_state_changed" in str(
                    error
                ):
                    continue
                raise
            active = row
            break
    if active is None:
        return {"action": "idle"}
    shown = call_rig("queue", "show", active["qitemId"], "--full", "--json")
    return {
        "action": "task",
        "id": shown["qitemId"],
        "source": shown["sourceSession"],
        "body": shown["body"],
    }


def room(used_tokens):
    tokens = WINDOW - REPLY - MARGIN - used_tokens
    return {"tokens": tokens, "bytes": max(0, tokens * BYTES_PER_TOKEN)}


def cap(data, used_tokens, start=0):
    """Fit one tool result into the row's shared budget.

    ``start`` is the number of file lines before the result's first line, so the
    note can name the offset that continues the read.
    """
    available = room(used_tokens)
    if available["tokens"] < 500:
        return NO_ROOM.encode()
    limit = min(RESULT_LIMIT, available["bytes"])
    if len(data) <= limit:
        return data
    # Keep whole lines only: cut after the last newline that fits, so no line and
    # no UTF-8 character is split. Lines are counted by newline, as Pi's read does.
    kept = data[: data.rfind(b"\n", 0, limit) + 1]
    next_line = kept.count(b"\n") + 1
    note = (
        f"[cut at line {next_line} of this result; "
        f"read again with offset {next_line + start} to continue]\n"
    )
    return kept + note.encode()


def file_lines(reference, name):
    """Return a cited file's lines numbered as Pi's read numbers them.

    Pi splits on newline only, so a form feed or other Unicode line separator
    stays inside its line here too. A final newline ends the last line rather
    than starting an empty one.
    """
    # A relative path resolves against the working folder, as the seat's own
    # read tool resolves it; the extension runs this in the seat's folder.
    try:
        data = Path(name).read_bytes()
    except FileNotFoundError:
        raise GathererError(f"{reference}: file does not exist") from None
    except OSError as error:
        raise GathererError(
            f"{reference}: not a readable file ({error.strerror})"
        ) from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise GathererError(f"{reference}: file is not UTF-8 text") from None
    if not text:
        # An empty file has no lines to quote, so any cite of it is past the end.
        return []
    return text.removesuffix("\n").split("\n")


def validate_answer(answer):
    if len(answer.encode()) > 6000:
        raise GathererError("answer exceeds 6000 bytes")
    if answer.startswith("NOT FOUND:"):
        return
    lines = answer.split("\n")
    position = 0
    blocks = 0
    while position < len(lines):
        match = REF.fullmatch(lines[position])
        if not match:
            break
        reference = lines[position]
        first = int(match.group(2))
        last = int(match.group(3) or match.group(2))
        count = last - first + 1
        if first < 1 or last < first or count > 12:
            raise GathererError(f"{reference}: invalid range or more than 12 lines")
        actual = file_lines(reference, match.group(1))
        if last > len(actual):
            raise GathererError(f"{reference}: line past end of file")
        # The reference says how many lines follow, so a blank line inside the
        # cited range is quoted like any other line; the block's own blank line
        # comes after them.
        quote = lines[position + 1 : position + 1 + count]
        position += 1 + count
        for given, file_line in zip(quote, actual[first - 1 : last]):
            if given.strip() != file_line.strip():
                if given == "":
                    # The quote ended early, and its closing blank line fell
                    # inside the range.
                    raise GathererError(
                        f"{reference}: quoted line count differs from range"
                    )
                raise GathererError(f"{reference}: quoted line differs from file")
        if len(quote) < count or (position < len(lines) and lines[position] != ""):
            raise GathererError(f"{reference}: quoted line count differs from range")
        blocks += 1
        position += 1
    if not blocks:
        raise GathererError("answer needs a citation block or NOT FOUND:")


def close_row(row_id, resolution):
    args = (
        "queue",
        "update",
        row_id,
        "--state",
        "done",
        "--closure-reason",
        "no-follow-on",
        "--expect-state",
        "in-progress",
        f"--resolution={resolution}",
    )
    try:
        call_rig(*args)
    except GathererError as error:
        if "qitem_state_changed" in str(error):
            print(error, file=sys.stderr)
            return STATE_CHANGED
        raise
    return 0


def committed_pi_files(agent_dir):
    repository = Path(__file__).resolve().parent.parent
    commit = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if commit.returncode:
        raise GathererError(
            f"cannot identify repository at {repository}: {commit.stderr.strip()}"
        )
    files = {}
    for relative in PI_FILES:
        path = f"agents/gatherer/pi/{relative}"
        result = subprocess.run(
            ["git", "-C", str(repository), "show", f"HEAD:{path}"],
            capture_output=True,
            check=False,
        )
        if result.returncode:
            raise GathererError(
                f"HEAD lacks {path}: {result.stderr.decode(errors='replace').strip()}"
            )
        files[relative] = result.stdout
    for relative, contents in files.items():
        target = agent_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)
    print(f"gatherer Pi files from {commit.stdout.strip()}", file=sys.stderr)


def allowed_paths():
    paths = [DOCUMENTS / name for name in CODE_FOLDERS]
    paths.extend(DOCUMENTS / "Second_Brain" / name for name in VAULT_FOLDERS)
    acceptance = DOCUMENTS / "worktrees/gatherer-acceptance"
    if acceptance.exists():
        paths.append(acceptance)
    paths.extend((HOME / ".openrig/workspace", HOME / ".npm-global"))
    return paths


def launch(command):
    agent_value = os.environ.get("PI_CODING_AGENT_DIR")
    if not agent_value:
        raise GathererError("PI_CODING_AGENT_DIR is missing")
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise GathererError("bwrap is missing from PATH")
    cwd = Path(os.getcwd())
    paths = allowed_paths()
    if cwd != DOCUMENTS and not any(
        cwd == path or path in cwd.parents for path in paths
    ):
        raise GathererError(f"working folder {cwd} is outside the sandbox allowlist")
    agent_dir = Path(agent_value)
    committed_pi_files(agent_dir)
    state_dir = agent_dir.parent
    passed = {
        key: os.environ[key]
        for key in ("HOME", "USER", "LANG", "TERM")
        if key in os.environ
    }
    passed["PATH"] = "/var/home/sh4i_yurei/.npm-global/bin:/usr/bin:/bin"
    passed.update(
        {key: value for key, value in os.environ.items() if key.startswith("OPENRIG_")}
    )
    passed["PI_CODING_AGENT_DIR"] = str(agent_dir)
    if "PI_CODING_AGENT_SESSION_DIR" in os.environ:
        passed["PI_CODING_AGENT_SESSION_DIR"] = os.environ["PI_CODING_AGENT_SESSION_DIR"]
    passed["PI_SKIP_VERSION_CHECK"] = "1"
    args = [bwrap, "--clearenv"]
    for key, value in passed.items():
        args.extend(("--setenv", key, value))
    args.extend(("--ro-bind", "/usr", "/usr"))
    for name in ("bin", "sbin", "lib", "lib64"):
        args.extend(("--symlink", f"usr/{name}", f"/{name}"))
    args.extend(
        (
            "--ro-bind",
            "/etc",
            "/etc",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
        )
    )
    for path in paths:
        args.extend(("--ro-bind", str(path), str(path)))
    args.extend(("--bind", str(state_dir), str(state_dir), "--chdir", str(cwd)))
    args.extend(("--unshare-pid", "--die-with-parent", "--new-session", *command))
    os.execv(bwrap, args)


def main(argv):
    arguments = list(argv)
    if not arguments:
        raise GathererError("expected take, cap, answer, fail or launch")
    command = arguments.pop(0)
    if command == "take":
        parser = argparse.ArgumentParser()
        parser.add_argument("--attempted", default="")
        options = parser.parse_args(arguments)
        print(json.dumps(take(set(filter(None, options.attempted.split(","))))))
    elif command == "cap":
        parser = argparse.ArgumentParser()
        parser.add_argument("--used-tokens", type=int, required=True)
        parser.add_argument("--start", type=int, default=0)
        parser.add_argument("--room", action="store_true")
        options = parser.parse_args(arguments)
        if options.room:
            print(json.dumps(room(options.used_tokens)))
        else:
            sys.stdout.buffer.write(
                cap(sys.stdin.buffer.read(), options.used_tokens, options.start)
            )
    elif command == "answer":
        answer = sys.stdin.read()
        validate_answer(answer)
        return close_row(arguments[0], answer)
    elif command == "fail":
        return close_row(arguments[0], f"NOT ANSWERED: {' '.join(arguments[1:])}")
    elif command == "launch":
        if arguments and arguments[0] == "--":
            arguments.pop(0)
        launch(arguments)
    else:
        raise GathererError(f"unknown command {command}")
    return 0


def run(argv=None):
    """Run the command line and return its exit status.

    A refusal is reported where its caller reads it: as a JSON action for
    ``take``, which the extension parses, and on stderr for the rest.
    """
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        return main(arguments)
    except GathererError as error:
        if arguments[:1] == ["take"]:
            print(json.dumps({"action": "error", "message": str(error)}))
        else:
            print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
