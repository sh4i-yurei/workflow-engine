#!/usr/bin/env python3
"""Queue and sandbox operations for the local read-only gatherer seat."""

import argparse
import fnmatch
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path


WINDOW = 16384
REPLY = 2048
MARGIN = 4096
BYTES_PER_TOKEN = 3
RESULT_LIMIT = 12000
NO_ROOM = "[no room left for more reading: call answer_row now with what you found, or with no citations and an answer starting NOT FOUND:]\n"
STATE_CHANGED = 3
RESOLUTION_LIMIT = 6000
REFUSAL_LIMIT = 2000
# The same sentence as NEUTRAL_EXAMPLE in the gatherer extension: prose, never a JSON call,
# because the model copies a JSON example as text instead of calling the tool.
ANSWER_EXAMPLE = (
    "For example, if the question were what port the proxy listens on, a call to "
    "answer_row would set citations to one entry with path proxy/config.yaml, line 3 "
    "and contains listen: 8080, and answer to The proxy listens on port 8080."
)
GREP_SPLIT = re.compile(r":(\d+): |-(\d+)- ")
# A citation's words and operators: a run of word characters, or a run of the
# characters that are none of whitespace, a word character, a quote mark, a
# comma, a colon, a semicolon or a bracket. So "x": "off", matches x: off, while
# operators such as != and . stay part of what must match.
TOKEN = re.compile(r"\w+|[^\s\w\"'`,:;()\[\]{}]+")
WORD = re.compile(r"\w+")
# The most lines one citation covers, cited or found elsewhere in its file.
RANGE_LIMIT = 12
# The most places a refusal names when contains is in several.
PLACES_SHOWN = 5
PI_FILES = (
    "settings.json",
    "models.json",
    "APPEND_SYSTEM.md",
    "extensions/gatherer.ts",
)
# Each seat this launcher starts, with the files it copies from agents/<name>/pi.
AGENT_PI_FILES = {
    "gatherer": PI_FILES,
    "checker": ("settings.json", "models.json", "extensions/checker.ts"),
}
POLICY_FILE = "agents/gatherer/reads.toml"
POLICY_KEYS = {"owner", "roots", "deny", "extras", "secret_names", "only"}
SECRET_REFUSAL = "that file may hold a secret and is not read"


class GathererError(Exception):
    pass


def home_path():
    value = os.environ.get("HOME")
    if not value or not Path(value).is_absolute():
        raise GathererError("HOME must be an absolute path")
    return Path(value)


def policy_path(value, home):
    return (
        home
        if value == "~"
        else home / value[2:]
        if value.startswith("~/")
        else Path(value)
    )


def committed_head():
    """The repository this script is in, and the commit its HEAD names."""
    repository = Path(__file__).resolve().parent.parent
    commit = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        capture_output=True,
        check=False,
    )
    if commit.returncode:
        raise GathererError(
            f"cannot identify repository at {repository}: "
            f"{commit.stderr.decode(errors='replace').strip()}"
        )
    return repository, commit.stdout.decode().strip()


def load_reads(repository, commit):
    result = subprocess.run(
        ["git", "-C", str(repository), "show", f"{commit}:{POLICY_FILE}"],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise GathererError(f"HEAD lacks {POLICY_FILE}")
    try:
        value = tomllib.loads(result.stdout.decode())
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise GathererError(f"invalid TOML in {POLICY_FILE}: {error}") from error
    if set(value) - POLICY_KEYS or POLICY_KEYS - set(value) - {"only"}:
        raise GathererError(
            f"reads.toml has missing or unknown keys: {set(value) ^ POLICY_KEYS}"
        )
    value.setdefault("only", {})
    if not isinstance(value["owner"], str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", value["owner"]
    ):
        raise GathererError("reads.toml owner is invalid")
    for key in ("roots", "deny", "extras", "secret_names"):
        if not isinstance(value[key], list) or any(
            not isinstance(item, str) for item in value[key]
        ):
            raise GathererError(f"reads.toml {key} must be a list of strings")
    if not value["roots"]:
        raise GathererError("reads.toml roots is empty")
    if any(
        not (item == "~" or item.startswith(("~/", "/")))
        for key in ("roots", "extras")
        for item in value[key]
    ):
        raise GathererError("reads.toml roots and extras need absolute paths")
    if any(not item or "/" in item or item in (".", "..") for item in value["deny"]):
        raise GathererError("reads.toml deny needs folder names")
    if not isinstance(value["only"], dict) or any(
        not isinstance(name, str)
        or not name
        or "/" in name
        or name in (".", "..")
        or not isinstance(children, list)
        or any(
            not isinstance(child, str)
            or not child
            or "/" in child
            or child in (".", "..")
            for child in children
        )
        for name, children in value["only"].items()
    ):
        raise GathererError("reads.toml only needs folder names and child lists")
    return value


def origin_is_owned(config, owner):
    try:
        lines = config.read_text().splitlines()
    except (OSError, UnicodeError):
        return False
    section = None
    origins = 0
    urls = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.endswith("\\") or '"' in line and not line.startswith("["):
            return False
        if line.startswith("["):
            match = re.fullmatch(
                r'\[([A-Za-z][A-Za-z0-9-]*)(?:\s+"([^"\n]+)")?\]', line
            )
            if not match:
                return False
            section = (match.group(1).lower(), match.group(2))
            if section[0] in ("include", "includeif", "url"):
                return False
            if section == ("remote", "origin"):
                origins += 1
            continue
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9-]*)\s*=\s*(.*)", line)
        if not match or section is None:
            return False
        if section == ("remote", "origin") and match.group(1).lower() == "url":
            urls.append(match.group(2))
    if origins != 1 or len(urls) != 1:
        return False
    pattern = rf"(?:https://github\.com/|git@github\.com:)({re.escape(owner)})/([A-Za-z0-9._-]+?)(?:\.git)?"
    match = re.fullmatch(pattern, urls[0], re.IGNORECASE)
    return bool(match and match.group(2) not in (".", ".."))


def is_project(path, owner):
    git = path / ".git"
    head = git / "HEAD"
    config = git / "config"
    return (
        path.is_dir()
        and not path.is_symlink()
        and git.is_dir()
        and not git.is_symlink()
        and head.is_file()
        and not head.is_symlink()
        and config.is_file()
        and not config.is_symlink()
        and origin_is_owned(config, owner)
    )


def discover_reads(policy, home):
    paths = []
    denied = []
    found = set()
    messages = []
    roots = []
    for root_value in policy["roots"]:
        root = policy_path(root_value, home)
        if not root.is_dir():
            raise GathererError(f"root {root} does not exist")
        roots.append(Path(os.path.realpath(root)))
        for child in sorted(root.iterdir()):
            if child.name in policy["deny"]:
                denied.append(Path(os.path.realpath(child)))
                messages.append(f"denied {child}")
                continue
            if not is_project(child, policy["owner"]):
                continue
            found.add(child.name)
            if child.name in policy["only"]:
                for name in policy["only"][child.name]:
                    entry = child / name
                    if entry.exists():
                        paths.append(entry)
                        messages.append(f"bind {entry}")
                    else:
                        messages.append(f"skipped missing {entry}")
            else:
                paths.append(child)
                messages.append(f"bind {child}")
    for name in policy["only"]:
        if name not in found:
            messages.append(f"skipped only {name}: no discovered project")
    for extra_value in policy["extras"]:
        extra = policy_path(extra_value, home)
        real = Path(os.path.realpath(extra))
        if any(real == item or real.is_relative_to(item) for item in denied):
            messages.append(f"denied extra {extra}")
            continue
        if any(item.is_relative_to(real) for item in denied):
            blocked = next(item for item in denied if item.is_relative_to(real))
            raise GathererError(f"extra {extra} contains denied folder {blocked}")
        if real in roots:
            raise GathererError(f"extra {extra} is the root {real}")
        if extra.exists():
            paths.append(extra)
            messages.append(f"bind extra {extra}")
        else:
            messages.append(f"skipped missing extra {extra}")
    return list(dict.fromkeys(paths)), messages


def secret_name(names, patterns):
    """Whether any of the file names is one that may hold a secret, in any letter case."""
    return any(
        fnmatch.fnmatch(name.lower(), pattern.lower())
        for name in names
        for pattern in patterns
    )


def hidden_files(paths, patterns):
    for root in paths:
        if root.is_file():
            candidates = [root]
        else:
            candidates = (
                Path(folder) / name
                for folder, dirs, files in os.walk(root, followlinks=False)
                for name in files
            )
        for path in candidates:
            if (
                path.is_file()
                and not path.is_symlink()
                and secret_name((path.name,), patterns)
            ):
                yield path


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
    home = home_path()
    value = name.removeprefix("@")
    if value == "~":
        value = str(home)
    elif value.startswith("~/"):
        value = str(home / value[2:])
    return Path(os.path.abspath(value))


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
    """Show paths under the working folder, then home, in their short forms."""
    if path.is_relative_to(cwd):
        return path.relative_to(cwd).as_posix()
    home = home_path()
    return (
        "~/" + path.relative_to(home).as_posix()
        if path.is_relative_to(home)
        else str(path)
    )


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

    # What is wrong with the arguments' shape, without the words meant for one caller.
    rule = None


def checked_path(name, patterns):
    """Resolve a tool path once, to the path as named and the file it really is.

    Both names are checked, and the real file is the one to open.
    """
    path = resolve_path(name)
    real = Path(os.path.realpath(path))
    if secret_name((path.name, real.name), patterns):
        raise Refused(SECRET_REFUSAL)
    return path, real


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
    """The refusal for arguments of the wrong shape, with an example in prose."""
    error = Refused(
        f"answer refused: {rule}. Call answer_row again. {ANSWER_EXAMPLE}"
    )
    error.rule = rule
    return error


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


def match_form(form):
    """One form of ``contains`` as it is looked for: its text, and its tokens
    between spaces when it may also match by tokens.

    Only a form whose words hold at least 6 word characters, one word of them
    at least 3 long, matches by tokens, so a few short words can't match
    nearly anywhere. Tokens never hold a space, so a space marks where each one
    starts and ends."""
    words = WORD.findall(form)
    if sum(map(len, words)) >= 6 and any(len(word) >= 3 for word in words):
        return form, " " + " ".join(TOKEN.findall(form)) + " "
    return form, None


def run_matches(forms, lines, tokens, start, end):
    """Whether some form matches the file's lines from index start to end:
    as a substring of their text, or by their tokens in order, one after
    another, across the line breaks."""
    quote = normalize_words(" ".join(lines[start:end]))
    run = " " + " ".join(token for line in tokens[start:end] for token in line) + " "
    return any(
        (text and text in quote) or (wanted and wanted in run) for text, wanted in forms
    )


def places(forms, lines, tokens):
    """The places a form matches in the whole file, in file order: runs of at
    most RANGE_LIMIT lines, each as (first, last) counted from 1, that hold no
    shorter run a form matches.

    A run that matches still matches when it grows. So from each start only
    the first end that matches can make a place, and it makes one when the run
    without its first line doesn't match."""
    found = []
    for start in range(len(lines)):
        for end in range(start + 1, min(start + RANGE_LIMIT, len(lines)) + 1):
            if run_matches(forms, lines, tokens, start, end):
                if not run_matches(forms, lines, tokens, start + 1, end):
                    found.append((start + 1, end))
                break
    return found


def span_text(first, last):
    return f"{first}" if last == first else f"{first}-{last}"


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
    checked = parse_citations(citations)
    answer = answer.strip()
    if not checked and not answer.startswith("NOT FOUND:"):
        raise shape_error("with no citations, the answer must start NOT FOUND:")
    return checked, answer


def parse_citations(citations):
    """Check the shape of each citation and return it as (path, line, last, contains)."""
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
    return checked


def build_answer(raw, locate=None, lines_of=None):
    """Build the resolution from the cited files' own lines."""
    citations, answer = parse_answer(raw)
    if locate is None:
        names = load_reads(*committed_head())["secret_names"]
        locate = functools.partial(checked_path, patterns=names)
    blocks = cited_blocks(citations, locate, lines_of or file_lines)
    parts = [answer, *blocks] if answer.startswith("NOT FOUND:") else [*blocks, answer]
    return within_limit("\n\n".join(parts))


def within_limit(resolution):
    size = len(resolution.encode())
    if size > RESOLUTION_LIMIT:
        raise Refused(
            f"answer refused: the resolution is {size} bytes, "
            f"over the {RESOLUTION_LIMIT}-byte limit; cite fewer lines"
        )
    return resolution


def cited_blocks(citations, locate, lines_of):
    """One block of the file's own lines for each citation, or Refused.

    ``locate`` turns a cited name into the path to show and the file to open, and
    ``lines_of`` reads that file's lines.
    """
    blocks = []
    # Each cited file is read and split into tokens once per call, since the
    # search tries every run of up to RANGE_LIMIT lines in it.
    files = {}
    for index, (name, first, last, contains) in enumerate(citations, 1):
        span = span_text(first, last)
        reference = f"{name}:{span}"
        if first < 1:
            raise citation_error(index, reference, "line must be at least 1")
        if last < first:
            raise citation_error(index, reference, "last_line is below line")
        if last - first + 1 > RANGE_LIMIT:
            raise citation_error(
                index, reference, f"a range is at most {RANGE_LIMIT} lines"
            )
        try:
            path, real = locate(name)
            if path not in files:
                lines = lines_of(real)
                files[path] = lines, [TOKEN.findall(line) for line in lines]
        except Refused as error:
            raise citation_error(index, reference, str(error)) from None
        lines, tokens = files[path]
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
        forms = [match_form(form) for form in contains_forms(contains, path)]
        if run_matches(forms, lines, tokens, first - 1, last):
            blocks.append(f"{path}:{span}\n" + "\n".join(lines[first - 1 : last]))
            continue
        # Not in the cited lines: the citation moves only to the one place in
        # the file that holds it, so it never lands on a line it may not mean.
        found = places(forms, lines, tokens)
        if not found:
            raise citation_error(
                index, reference, "contains is not in these lines", lines, first, last
            )
        if len(found) > 1:
            named = ", ".join(span_text(*place) for place in found[:PLACES_SHOWN])
            if len(found) > PLACES_SHOWN:
                named += f", and {len(found) - PLACES_SHOWN} more"
            raise citation_error(
                index,
                reference,
                f"contains is not in these lines; it is in more than one place: {named}",
                lines,
                first,
                last,
            )
        [(start, end)] = found
        cited_as = ("line " if last == first else "lines ") + span
        blocks.append(
            f"{path}:{span_text(start, end)} (cited as {cited_as})\n"
            + "\n".join(lines[start - 1 : end])
        )
    return blocks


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


def committed_pi_files(agent_dir, repository, commit, agent):
    files = {}
    for relative in AGENT_PI_FILES[agent]:
        path = f"agents/{agent}/pi/{relative}"
        result = subprocess.run(
            ["git", "-C", str(repository), "show", f"{commit}:{path}"],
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
    print(f"{agent} Pi files from {commit}", file=sys.stderr)


def launch(command, dry_run=False, *, agent):
    home = home_path()
    agent_value = os.environ.get("PI_CODING_AGENT_DIR")
    if not agent_value:
        raise GathererError("PI_CODING_AGENT_DIR is missing")
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise GathererError("bwrap is missing from PATH")
    try:
        cwd = Path(os.getcwd())
    except FileNotFoundError as error:
        folder = os.environ.get("PWD", "the current folder")
        raise GathererError(f"working folder {folder} does not exist") from error
    repository, commit = committed_head()
    policy = load_reads(repository, commit)
    reads, messages = discover_reads(policy, home)
    # Pi's own install is bound for Pi to run, not to be read, so it is never
    # walked for secret names: hiding its code breaks Pi.
    runtime = home / ".npm-global"
    paths = list(reads)
    if runtime.exists():
        paths = list(dict.fromkeys((*reads, runtime)))
        messages.append(f"bind runtime {runtime}")
    if not any(cwd == path or cwd.is_relative_to(path) for path in paths):
        raise GathererError(f"working folder {cwd} is outside the sandbox allowlist")
    masks = list(dict.fromkeys(hidden_files(reads, policy["secret_names"])))
    for message in messages:
        print(message, file=sys.stderr)
    for path in masks:
        print(f"hidden {path}", file=sys.stderr)
    if dry_run:
        return
    agent_dir = Path(agent_value)
    committed_pi_files(agent_dir, repository, commit, agent)
    state_dir = agent_dir.parent
    passed = {
        key: os.environ[key]
        for key in ("HOME", "USER", "LANG", "TERM")
        if key in os.environ
    }
    passed["PATH"] = f"{home}/.npm-global/bin:/usr/bin:/bin"
    passed.update(
        {key: value for key, value in os.environ.items() if key.startswith("OPENRIG_")}
    )
    passed["PI_CODING_AGENT_DIR"] = str(agent_dir)
    if agent == "checker":
        passed["CHECKER_SCRIPT"] = str(Path(__file__).resolve().with_name("checker.py"))
        passed["CHECKER_READS"] = json.dumps([str(path) for path in reads])
    else:
        passed["GATHERER_SCRIPT"] = str(Path(__file__).resolve())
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
    for path in masks:
        args.extend(("--ro-bind", "/dev/null", str(path)))
    args.extend(("--bind", str(state_dir), str(state_dir), "--chdir", str(cwd)))
    args.extend(("--unshare-pid", "--die-with-parent", "--new-session", *command))
    os.execv(bwrap, args)


def secret_check(name):
    checked_path(name, load_reads(*committed_head())["secret_names"])


def main(argv):
    arguments = list(argv)
    if not arguments:
        raise GathererError("expected take, cap, answer, fail, secret-check or launch")
    command = arguments.pop(0)
    home_path()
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
        if (
            len(arguments) != 3
            or arguments[1] != "--looked"
            or re.fullmatch(r"[0-9]+", arguments[2]) is None
        ):
            raise GathererError("expected answer <row> --looked <ASCII digit count>")
        if not arguments[2].strip("0"):
            raise Refused(
                "answer refused: nothing has been looked at for this row yet. If the "
                "question names a file, read it; otherwise grep the folder the "
                "question names for one distinctive word or name from the question, "
                "read around the matches with offset and limit, then call answer_row."
            )
        resolution = build_answer(sys.stdin.read())
        return close_row(arguments[0], resolution)
    elif command == "fail":
        return close_row(arguments[0], f"NOT ANSWERED: {' '.join(arguments[1:])}")
    elif command == "launch":
        dry_run = False
        agent = "gatherer"
        while arguments and arguments[0] in ("--dry-run", "--agent"):
            if arguments.pop(0) == "--dry-run":
                dry_run = True
            else:
                if not arguments or arguments[0] not in AGENT_PI_FILES:
                    raise GathererError("--agent needs gatherer or checker")
                agent = arguments.pop(0)
        if arguments and arguments[0] == "--":
            arguments.pop(0)
        launch(arguments, dry_run=dry_run, agent=agent)
    elif command == "secret-check":
        parser = argparse.ArgumentParser()
        parser.add_argument("--path", required=True)
        options = parser.parse_args(arguments)
        secret_check(options.path)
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
