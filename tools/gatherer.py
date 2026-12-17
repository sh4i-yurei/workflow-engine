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
NO_ROOM = "[no room left for more reading: call answer_row now with what you found, or with no citations and an answer starting NOT FOUND:]\n"
STATE_CHANGED = 3
RESOLUTION_LIMIT = 6000
REFUSAL_LIMIT = 2000
ANSWER_EXAMPLE = (
    '{"citations":[{"path":"workflow-engine/tools/gatherer.py",'
    '"line":16,"last_line":17,"contains":"WINDOW = 16384"}],'
    '"answer":"The window is 16,384 tokens and 2,048 are kept for the reply."}'
)
GREP_SPLIT = re.compile(r":(\d+): |-(\d+)- ")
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


def resolve_path(name):
    """Resolve a tool path as Pi does: a leading @ is dropped, ~ is the home
    folder, and a relative path is taken against the working folder. Pi does
    not follow symlinks, so neither does this."""
    return Path(os.path.abspath(os.path.expanduser(name.removeprefix("@"))))


def first_lines(path, count):
    """Read at most count lines; the empty piece after a final newline is not a line."""
    with path.open("rb") as source:
        # range comes first, so zip stops before taking a line past the count.
        return [
            raw.removesuffix(b"\n").decode() for _, raw in zip(range(count), source)
        ]


def number_read(data, path, start, limit, shown):
    """Number a read result's lines, only when they are the file's own lines."""
    try:
        source = resolve_path(path)
        if start < 0 or not source.is_file():
            return data
        text = data.decode()
        # A result never shows more lines than it holds, and one line past them
        # shows whether the file has grown, so this bounds the read.
        lines = first_lines(source, start + len(text.split("\n")) + 1)
    except (OSError, UnicodeError):
        return data
    if shown is None:
        shown = len(lines) - start
        if limit is not None:
            shown = min(shown, limit)
    shown_lines = lines[start : start + shown]
    # A file shorter than the count fails here. So does a negative count, which
    # no slice's length matches; a count of zero numbers nothing.
    if len(shown_lines) != shown:
        return data
    original = "\n".join(shown_lines)
    rest = text[len(original) :]
    if not text.startswith(original) or not (
        rest in ("", "\n") or rest.startswith("\n\n[")
    ):
        return data
    numbered = "\n".join(
        f"{start + index}: {line}" for index, line in enumerate(shown_lines, 1)
    )
    return (numbered + rest).encode()


def citable_name(path, cwd):
    """A path relative to the working folder when it is inside it, else absolute."""
    return path.relative_to(cwd).as_posix() if path.is_relative_to(cwd) else str(path)


def truncate_line(line):
    """Cut a line as Pi's truncateLine cuts a grep line."""
    return line if len(line) <= 500 else line[:500] + "... [truncated]"


def rewrite_find(text, root, cwd):
    result = []
    for line in text.split("\n"):
        joined = Path(os.path.normpath(root / line))
        if line and joined.exists():
            line = citable_name(joined, cwd) + ("/" if line.endswith("/") else "")
        result.append(line)
    return "\n".join(result)


def rewrite_grep(text, root, cwd):
    lines = text.split("\n")
    # Every split point is a candidate: a file name or the matched text can hold
    # ":<n>: " or "-<n>- " too. A candidate needs a regular file and a line number.
    candidates = []
    needed = {}
    for line in lines:
        splits = []
        for match in GREP_SPLIT.finditer(line):
            prefix = line[: match.start()]
            if root.is_file():
                if prefix != root.name:
                    continue
                file = root
            else:
                file = Path(os.path.normpath(root / prefix))
            number = int(match.group(1) or match.group(2))
            if number < 1 or not file.is_file():
                continue
            needed.setdefault(file, []).append(number)
            splits.append((file, number, match.group(0)[0], line[match.end() :]))
        candidates.append(splits)
    cache = {}
    for file, numbers in needed.items():
        try:
            cache[file] = first_lines(file, max(numbers))
        except (OSError, UnicodeError):
            cache[file] = []
    result = []
    for line, splits in zip(lines, candidates):
        matches = [
            f"{citable_name(file, cwd)}{mark}{number}{mark} {shown}"
            for file, number, mark, shown in splits
            if number <= len(cache[file])
            and truncate_line(cache[file][number - 1].removesuffix("\r")) == shown
        ]
        result.append(matches[0] if len(matches) == 1 else line)
    return "\n".join(result)


def rewrite_search(data, tool, search_path):
    """Make every grep or find line that names a real file name it citably."""
    try:
        text = data.decode()
    except UnicodeError:
        return data
    root = resolve_path(search_path)
    cwd = Path(os.getcwd())
    rewrite = rewrite_find if tool == "find" else rewrite_grep
    return rewrite(text, root, cwd).encode()


def cap(data, used_tokens, start, tool=None, path=None, limit=None, shown=None):
    """Fit one tool result into the row's shared budget.

    ``start`` is the number of file lines before the result's first line, so the
    note can name the offset that continues the read. A read is numbered and a
    search's paths made citable before the cut, so the cut counts their bytes.
    """
    if path is not None:
        if tool == "read":
            data = number_read(data, path, start, limit, shown)
        elif tool in ("grep", "find"):
            data = rewrite_search(data, tool, path)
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


class Refused(GathererError):
    """An answer the model must correct; its message is what the model sees."""


def file_lines(path):
    """Return a cited file's lines as requirement 1 counts them.

    Pi splits on newline only, so a form feed or other Unicode line separator
    stays inside its line here too. A final newline ends the last line rather
    than starting an empty one.
    """
    if not path.exists():
        raise Refused("file does not exist")
    if not path.is_file():
        raise Refused("not a regular file")
    try:
        data = path.read_bytes()
    except OSError as error:
        raise Refused(f"not a readable file ({error.strerror})") from None
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise Refused("file is not UTF-8 text") from None
    if not text:
        # An empty file has no lines to quote, so any cite of it is past the end.
        return []
    return text.removesuffix("\n").split("\n")


def shape_error(rule):
    """The refusal for arguments of the wrong shape, with a call that works."""
    return Refused(
        f"answer refused: {rule}. Call answer_row like this: {ANSWER_EXAMPLE}"
    )


def whole_number(value, name):
    """A JSON number equal to an integer, so 16 and 16.0 are both 16."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (isinstance(value, float) and not value.is_integer())
    ):
        raise shape_error(f"{name} must be an integer")
    return int(value)


def normalize_words(value):
    return " ".join(value.split())


def contains_forms(value, path):
    """The forms of ``contains`` to look for: as given, and stripped of what a
    read or grep result puts around a line."""
    forms = [value, value.removesuffix("... [truncated]")]
    for form in tuple(forms):
        numbered = re.match(r"\d+: ", form)
        if numbered:
            forms.append(form[numbered.end() :])
        for split in GREP_SPLIT.finditer(form):
            if resolve_path(form[: split.start()]) == path:
                forms.append(form[split.end() :])
    return {normalize_words(form) for form in forms}


def citation_error(index, reference, rule, lines=None, first=None, last=None):
    """The refusal for one citation; with its file's lines, it shows them
    around the cited range."""
    message = f"answer refused: citation {index} {reference}: {rule}"
    if lines is not None:
        low = max(1, min(first, len(lines) + 1) - 3)
        for number in range(low, min(len(lines), last + 3) + 1):
            shown = f"\n{number}: {lines[number - 1][:160]}"
            # Whole lines only, and room for the newline the refusal is printed with.
            if len((message + shown).encode()) >= REFUSAL_LIMIT:
                break
            message += shown
    return Refused(message)


def parse_answer(raw):
    """Check the shape of answer_row's arguments and return them."""
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        raise shape_error("input is not JSON") from None
    if not isinstance(value, dict):
        raise shape_error("input is not a JSON object")
    answer = value.get("answer")
    if not isinstance(answer, str) or not answer.strip():
        raise shape_error("answer must be a non-empty string")
    citations = value.get("citations", [])
    if not isinstance(citations, list):
        raise shape_error("citations must be a list")
    checked = []
    for index, citation in enumerate(citations, 1):
        name = f"citation {index}"
        if not isinstance(citation, dict):
            raise shape_error(f"{name} must be an object with path, line and contains")
        if not isinstance(citation.get("path"), str):
            raise shape_error(f"{name} path must be a string")
        if not isinstance(citation.get("contains"), str):
            raise shape_error(f"{name} contains must be a string")
        first = whole_number(citation.get("line"), f"{name} line")
        last = whole_number(citation.get("last_line", first), f"{name} last_line")
        checked.append((citation["path"], first, last, citation["contains"]))
    answer = answer.strip()
    if not checked and not answer.startswith("NOT FOUND:"):
        raise shape_error("with no citations, the answer must start NOT FOUND:")
    return checked, answer


def build_answer(raw):
    """Build the resolution from the cited files' own lines."""
    citations, answer = parse_answer(raw)
    blocks = []
    for index, (name, first, last, contains) in enumerate(citations, 1):
        span = f"{first}" if last == first else f"{first}-{last}"
        reference = f"{name}:{span}"
        if first < 1:
            raise citation_error(index, reference, "line must be at least 1")
        if last < first:
            raise citation_error(index, reference, "last_line is below line")
        if last - first + 1 > 12:
            raise citation_error(index, reference, "a range is at most 12 lines")
        path = resolve_path(name)
        try:
            lines = file_lines(path)
        except Refused as error:
            raise citation_error(index, reference, str(error)) from None
        if last > len(lines):
            raise citation_error(
                index,
                reference,
                f"past the end of the file, which has {len(lines)} lines",
                lines,
                first,
                last,
            )
        if len("".join(contains.split())) < 6:
            raise citation_error(
                index,
                reference,
                "contains needs at least 6 characters that are not spaces",
                lines,
                first,
                last,
            )
        cited = lines[first - 1 : last]
        quote = normalize_words(" ".join(cited))
        if not any(form and form in quote for form in contains_forms(contains, path)):
            raise citation_error(
                index, reference, "contains is not in these lines", lines, first, last
            )
        blocks.append(f"{path}:{span}\n" + "\n".join(cited))
    parts = [answer, *blocks] if answer.startswith("NOT FOUND:") else [*blocks, answer]
    resolution = "\n\n".join(parts)
    size = len(resolution.encode())
    if size > RESOLUTION_LIMIT:
        raise Refused(
            f"answer refused: the resolution is {size} bytes, "
            f"over the {RESOLUTION_LIMIT}-byte limit; cite fewer lines"
        )
    return resolution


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
        passed["PI_CODING_AGENT_SESSION_DIR"] = os.environ[
            "PI_CODING_AGENT_SESSION_DIR"
        ]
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
        parser.add_argument("--tool", choices=("read", "grep", "find"))
        parser.add_argument("--path")
        parser.add_argument("--limit", type=int)
        parser.add_argument("--shown", type=int)
        options = parser.parse_args(arguments)
        if options.room:
            print(json.dumps(room(options.used_tokens)))
        else:
            sys.stdout.buffer.write(
                cap(
                    sys.stdin.buffer.read(),
                    options.used_tokens,
                    options.start,
                    options.tool,
                    options.path,
                    options.limit,
                    options.shown,
                )
            )
    elif command == "answer":
        resolution = build_answer(sys.stdin.read())
        return close_row(arguments[0], resolution)
    elif command == "fail":
        return close_row(arguments[0], f"NOT ANSWERED: {' '.join(arguments[1:])}")
    elif command == "launch":
        if arguments and arguments[0] == "--":
            arguments.pop(0)
        launch(arguments)
    else:
        raise GathererError(f"unknown command {command}")
    return 0


def run():
    """Run the command line in ``sys.argv`` and return its exit status.

    A refusal is reported where its caller reads it: as a JSON action for
    ``take``, which the extension parses, and on stderr for the rest.
    """
    arguments = sys.argv[1:]
    try:
        return main(arguments)
    except GathererError as error:
        if arguments[:1] == ["take"]:
            print(json.dumps({"action": "error", "message": str(error)}))
        else:
            message = str(error).encode()[: REFUSAL_LIMIT - 1]
            print(message.decode(errors="ignore"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
