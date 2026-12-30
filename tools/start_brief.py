#!/usr/bin/env python3
"""Print the start brief of an OpenRig seat.

The brief is an index of where the seat stopped, what it owes, where its project
stands and where the rest is, in at most ``TOTAL`` characters. The program only
reads. A part that was cut, or whose source gave no usable answer, says so: a
brief must never look complete when it isn't.
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor


VAULT = "~/Documents/Second_Brain"
TOTAL = 12_000
HEADER = 900
# Each part's limit covers its heading, its cut line and the blank line after it.
LIMITS = {
    "next-step": 2_200,
    "rows": 2_300,
    "cited": 1_000,
    "project": 500,
    "standing": 1_500,
    "next-items": 1_200,
    "charter": 300,
    "decisions": 1_000,
    "buildlogs": 500,
    "slices": 600,
}
# The order in which the parts that were cut get the room that is left.
ROOM_ORDER = (
    "next-step",
    "cited",
    "rows",
    "decisions",
    "next-items",
    "standing",
    "slices",
    "buildlogs",
    "project",
)
NOTE_PARTS = ("project", "standing", "next-items", "charter", "decisions")
CALL_SECONDS = 10
ENTRY = 140
CLAUSE = 200
REASON = 300
WIDE_RANGE = 20
# How far before a citation a note's name is looked for; a name is far shorter.
NEAR = 200
FULL = 200
STATUSES = ("active", "waiting", "failed")
INDEX_LINE = (
    "This is an index, not the record. A decision's title can hide a rule that "
    "binds your work."
)
SHORTENED_LINE = (
    "A text that ends in … was shortened. start-brief --part <name> prints it whole."
)

# A backtick fence whose line holds another backtick is inline code, not a fence.
FENCE = re.compile(r"\s*(`{3,}(?=[^`]*$)|~{3,})")
ITEM = re.compile(r"(\s*)(?:\d+[.)]|[-*+])\s+(?:\[(.)\](?:\s+|$))?(.*)")
DECISION = re.compile(r"(\d+)\. (.*)")
TAG_OPEN = re.compile(r"`\[(?!\[)")
# A tag that never closes runs to the end of its decision.
TAG = re.compile(r"`\[(?!\[)(.*?)(?:\]`|\Z)", re.DOTALL)
BOLD = re.compile(r"\*\*(.*?)\*\*")
MARK = re.compile(r"\b(?:superseded|withdrawn|replaced|amended)\b", re.IGNORECASE)
LINK = re.compile(r"\[\[([^\]|#]+)")
# A number that isn't the start of a date, a time or a version.
NUMBER = r"\d{1,4}(?!\w|-\d\d-\d\d|[.:]\d)"
JOINER = r"\s*(?:,\s*and\b|,|\band\b|\bor\b|\bto\b|-|–)\s*"
CITATION = re.compile(rf"\bdecisions?\s+({NUMBER}(?:{JOINER}{NUMBER})*)", re.IGNORECASE)
SPAN = re.compile(r"(\d+)(?:\s*(?:\bto\b|-|–)\s*(\d+))?", re.IGNORECASE)
SLICE_PATH = re.compile(
    r"(?:projects/([^/\s]+)/missions/)?"
    r"([^/\s`'\"()\[\]]+)/slices/([^/\s`'\"()\[\],:;]+)"
)
PATH_PART = re.compile(r"[A-Za-z0-9._-]+")


def now():
    return time.time()


class Unreadable(Exception):
    """A source gave no usable answer; the message names it and says why."""


# --- rig ---


def rig(arguments, name):
    """The standard output of ``rig``, which is killed when it takes too long."""
    try:
        process = subprocess.Popen(
            ["rig", *arguments],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError:
        raise Unreadable(f"{name} can't be started") from None
    try:
        out, err = process.communicate(timeout=CALL_SECONDS)
    except subprocess.TimeoutExpired:
        # The whole group, so that nothing it started holds the pipes open.
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise Unreadable(f"{name} gave no answer in {CALL_SECONDS} seconds") from None
    if process.returncode:
        said = err.decode("utf-8", "replace").strip().split("\n")[0]
        said = f": {said}" if said else ""
        raise Unreadable(f"{name} exited {process.returncode}{said}")
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        raise Unreadable(f"{name} gave no JSON") from None


def parsed(text, name):
    try:
        return json.loads(text)
    except ValueError:
        raise Unreadable(f"{name} gave no JSON") from None


def listing(arguments, name):
    answer = parsed(rig(arguments, name), name)
    if not isinstance(answer, list):
        raise Unreadable(f"{name} gave JSON of another shape")
    return answer


def folder_setting(key):
    """The folder that ``rig config get`` prints, which must be a full path."""
    name = f"rig config get {key}"
    text = rig(["config", "get", key], name).strip()
    if not text.startswith("/") or "\n" in text:
        parsed(text, name)
        raise Unreadable(f"{name} gave JSON of another shape")
    return text


def identity(seat):
    """The seat's address, rig and pod."""
    arguments = ["whoami", "--session", seat] if seat else ["whoami"]
    answer = parsed(rig([*arguments, "--json"], "rig whoami"), "rig whoami")
    try:
        found = answer["identity"]
        values = (
            seat or found["sessionName"],
            found["rigName"],
            found["podNamespace"],
        )
    except (KeyError, TypeError):
        values = (None,)
    if not all(isinstance(value, str) and value for value in values):
        raise Unreadable("rig whoami gave JSON of another shape")
    return values


def attempt(function, *arguments):
    """The function's result, or the reason its source couldn't be read."""
    try:
        return function(*arguments), None
    except Unreadable as problem:
        return None, str(problem)


def ask_rig(seat):
    """Every answer the brief needs after the seat is known, asked at once."""
    limit = ["--limit", str(FULL)]
    calls = {
        "rows": (
            listing,
            ["queue", "list", "--destination", seat, "--full", "--json", *limit],
            "rig queue list",
        ),
        "topology": (folder_setting, "topology.root"),
        "workspace": (folder_setting, "workspace.root"),
    }
    for status in STATUSES:
        calls[status] = (
            listing,
            ["workflow", "list", "--status", status, *limit, "--json"],
            f"rig workflow list --status {status}",
        )
    with ThreadPoolExecutor() as pool:
        running = {key: pool.submit(attempt, *call) for key, call in calls.items()}
        return {key: future.result() for key, future in running.items()}


# --- files ---


def failure(path, error):
    if isinstance(error, FileNotFoundError):
        return Unreadable(f"{path} is missing")
    if isinstance(error, UnicodeDecodeError):
        return Unreadable(f"{path} isn't UTF-8")
    return Unreadable(f"{path} can't be read")


def read(path):
    try:
        with open(path, encoding="utf-8") as stream:
            return stream.read()
    except (OSError, UnicodeDecodeError) as error:
        raise failure(path, error) from None


def entries(folder):
    """The names in a folder. Unlike a glob, a folder that can't be read is an error."""
    try:
        with os.scandir(folder) as found:
            return sorted((entry.name, entry.is_dir()) for entry in found)
    except NotADirectoryError:
        raise Unreadable(f"{folder} is missing") from None
    except OSError as error:
        raise failure(folder, error) from None


def is_folder(path):
    """Whether the folder is there; an error when that can't be told."""
    try:
        os.stat(os.path.join(path, "."))
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        raise Unreadable(f"{path} can't be read") from None
    return True


# --- markdown ---


class Note:
    """A markdown file as its numbered lines, each marked as fenced or not."""

    def __init__(self, path):
        self.path = path
        text = read(path).split("\n")
        self.front = []
        start = 0
        if text[0].rstrip() == "---":
            for index in range(1, len(text)):
                if text[index].rstrip() == "---":
                    self.front = text[1:index]
                    start = index + 1
                    break
        self.lines = []
        fence = None
        for number, line in enumerate(text[start:], start + 1):
            found = FENCE.match(line)
            if fence is None:
                if found:
                    fence = found[1]
                self.lines.append((number, line, found is not None))
                continue
            self.lines.append((number, line, True))
            closes = found and found[1].startswith(fence)
            if closes and not line[found.end() :].strip():
                fence = None

    def link(self, name):
        """The note that a frontmatter line links to, or None."""
        for line in self.front:
            if line.startswith(f"{name}:"):
                found = LINK.search(line)
                return found[1].strip() if found else None
        return None

    def sections(self):
        """Every ``## `` section as its title, its heading's line and its lines."""
        found = []
        # Lines before the first section, or under a ``# `` heading, go nowhere.
        body = []
        for number, line, fenced in self.lines:
            if fenced or not line.startswith(("# ", "## ")):
                body.append((number, line, fenced))
                continue
            body = []
            if line.startswith("## "):
                found.append((line[3:].strip(), number, body))
        return found

    def section(self, *titles):
        sections = self.sections()
        for title in titles:
            for section in sections:
                if section[0] == title:
                    return section
        return None


# --- text ---


def collapsed(text):
    return " ".join(text.split())


class Words:
    """Makes one line of a text, shortened in the brief and whole in a single part."""

    def __init__(self, whole):
        self.whole = whole

    def __call__(self, text, limit=ENTRY):
        text = collapsed(text)
        if self.whole or len(text) <= limit:
            return text
        return text[: limit - 1] + "…"

    def around_mark(self, clause):
        """A clause, shortened so that the word that marks it stays in it."""
        clause = collapsed(clause)
        if self.whole:
            return clause
        found = MARK.search(clause)
        start = max(0, min(found.start() - CLAUSE // 2, len(clause) - CLAUSE))
        piece = clause[start : start + CLAUSE]
        if start:
            piece = "…" + piece[1:]
        if start + CLAUSE < len(clause):
            piece = piece[:-1] + "…"
        return piece


# Shortens as the brief does, whatever was asked for.
IN_BRIEF = Words(False)


class Part:
    # Set when a source couldn't be read, or gave a list that was full.
    unreadable = False
    full = False

    def __init__(self, name, title=""):
        self.name = name
        self.title = title
        # Heading-adjacent lines; source notices can be cut if room runs out.
        self.top = []
        # Unreadable-source details can be found in full with --part if room runs out.
        self.notices = []
        self.body = []

    def heading(self):
        return f"## {self.name}{self.title}"

    def cannot(self, reason, words):
        line = f"[COULD NOT READ: {words(reason, REASON)}]"
        if line not in self.top:
            self.top.append(line)
            self.notices.append(line)
        self.unreadable = True

    def bad(self, message):
        self.top.append(f"[COULD NOT READ: {message}]")
        self.unreadable = True

    def answered(self):
        """Say "None." for a list that is empty because its source answered."""
        if not self.body and not self.unreadable and not self.full:
            self.body.append("None.")

    def whole(self):
        return "\n".join([self.heading(), *self.top, *self.body])


def size(part):
    """The characters a part takes, with its newline and the blank line after it."""
    return len(part.whole()) + 2


def cut(part, limit, command):
    """The part's text within ``limit``, and whether lines had to be left out."""
    protected = [line for line in part.top if line not in part.notices]
    optional = [*part.notices, *part.body]
    total = len(optional)
    if size(part) <= limit or not total:
        return part.whole(), False

    def text(shown, note=""):
        left = total - len(shown)
        line = f"[CUT: {left} of {total} lines left out{note}. All of it: {command}]"
        return "\n".join([part.heading(), *protected, *shown, line])

    for left in range(1, total):
        candidate = text(optional[: total - left])
        if len(candidate) + 2 <= limit:
            return candidate, True
    first = optional[0]
    note = ", 1 line shortened"
    room = limit - len(text([""], note)) - 2
    return text([first[: max(room - 1, 0)] + "…"], note), True


def minimum_size(part, command):
    """The room needed to keep protected lines and a cut marker."""
    if not part.body and not part.notices:
        return size(part)
    shortest, _ = cut(part, 0, command)
    return min(size(part), len(shortest) + 2)


# --- what a seat reads ---


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def stem(path):
    return os.path.basename(path)[: -len(".md")]


def is_note(name):
    return name.endswith(".md") and name != "README.md"


class Vault:
    """The project notes, each read once."""

    def __init__(self, root):
        self.root = os.path.expanduser(root)
        self.projects = os.path.join(self.root, "10_Projects")
        self.notes = {}
        self.problem = None
        # (archived, path) of every note: those at the top and in numbered folders.
        self.found = []
        try:
            self.find()
        except Unreadable as problem:
            self.problem = str(problem)

    def find(self):
        for name, is_dir in entries(self.projects):
            path = os.path.join(self.projects, name)
            if not is_dir:
                if is_note(name):
                    self.found.append((False, path))
            elif name.startswith("1"):
                for file, nested in entries(path):
                    if not nested and is_note(file):
                        archived = name == "19_Archive"
                        self.found.append((archived, os.path.join(path, file)))

    def note(self, path):
        if path not in self.notes:
            self.notes[path] = Note(path)
        return self.notes[path]

    def named(self, name):
        """The path of the note with this name, a live one first, or None."""
        wanted = slug(name)
        found = sorted(item for item in self.found if slug(stem(item[1])) == wanted)
        return found[0][1] if found else None

    def project_notes(self, pod_slug):
        """The notes that can be a pod's project note: in a numbered live folder."""
        return sorted(
            path
            for archived, path in self.found
            if slug(stem(path)) == pod_slug
            and not archived
            and os.path.dirname(path) != self.projects
        )


# --- decisions ---


def decisions(note):
    """A note's decisions by number: first line, last line with text, their lines."""
    section = note.section("Decisions")
    if section is None:
        return None
    found = {}
    # Lines before the first decision are gathered here and never read.
    current = [0, 0, []]
    for number, line, fenced in section[2]:
        match = None if fenced else DECISION.match(line)
        if match:
            current = found[int(match[1])] = [number, number, [(match[2], fenced)]]
            continue
        current[2].append((line, fenced))
        if line.strip():
            current[1] = number
    return found


def title(lines):
    paragraph = []
    for line, fenced in lines:
        if fenced or not line.strip():
            break
        paragraph.append(line.strip())
    text = " ".join(paragraph)
    bold = BOLD.match(text)
    if bold:
        return bold[1]
    tag = TAG_OPEN.search(text)
    if tag:
        text = text[: tag.start()]
    return text.replace("**", "")


def marks(lines):
    """Each clause of a decision's tags that says it no longer stands as written."""
    text = "\n".join(line for line, fenced in lines if not fenced)
    clauses = [clause for tag in TAG.findall(text) for clause in tag.split(";")]
    return [clause for clause in clauses if MARK.search(clause)]


def entry(number, decision, words):
    first, last, lines = decision
    marked = "; ".join(words.around_mark(clause) for clause in marks(lines))
    marked = f" [{marked}]" if marked else ""
    return f"{number} (lines {first}-{last}){marked}: {words(title(lines))}"


def decision_lines(note, words):
    """The note's decisions, highest number first, or None without the heading."""
    found = decisions(note)
    if found is None:
        return None
    return [entry(n, found[n], words) for n in sorted(found, reverse=True)]


# --- next-step and rows ---


def age(written):
    seconds = int(max(0, now() - written))
    if seconds < 3600:
        return f"{seconds // 60} min"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} days"


def recap_of(root, seat, rig_name):
    """The seat's recap and when it was written, or None when it has none."""
    if not is_folder(root):
        raise Unreadable(f"{root} is missing")
    name = seat.split("@")[0]
    path = os.path.join(root, "rigs", rig_name, "seats", name, "RECAP.md")
    try:
        written = os.stat(path).st_mtime
    except FileNotFoundError:
        return None
    except OSError:
        raise Unreadable(f"{path} can't be read") from None
    return Note(path), written


def next_step(seat, rig_name, topology, words):
    part = Part("next-step")
    root, problem = topology
    if problem is None:
        found, problem = attempt(recap_of, root, seat, rig_name)
    if problem is not None:
        part.cannot(problem, words)
        return part
    if found is None:
        part.body.append("This seat has no recap.")
        return part
    recap, written = found
    sections = recap.sections()
    wanted = (
        [s for s in sections if "exact next step" in s[0].lower()]
        or [s for s in sections if "next step" in s[0].lower()]
        or [s for s in sections if s[0].lower().startswith("next")]
    )
    if not wanted:
        part.title = f": {recap.path}, written {age(written)} ago"
        if sections:
            part.body.append("No next-step section. Its headings:")
            part.body.extend(words(s[0]) for s in sections)
        else:
            part.body.append("No next-step section, and no headings.")
        return part
    name, number, lines = wanted[0]
    part.title = f": {recap.path}:{number}, written {age(written)} ago: {words(name)}"
    part.body = [line for _, line, _ in lines if line.strip()]
    part.answered()
    return part


def tags(row):
    """A row's ``name:value`` tags."""
    found = {}
    values = row.get("tags")
    for tag in values if isinstance(values, list) else []:
        name, colon, value = str(tag).partition(":")
        if colon:
            found.setdefault(name, value)
    return found


def text_of(source, key):
    value = source.get(key)
    return value if isinstance(value, str) else ""


def named_entries(answer, key):
    """The entries of a list that name themselves by ``key``."""
    return [
        item
        for item in answer
        if isinstance(item, dict) and isinstance(item.get(key), str)
    ]


def good_rows(answer):
    """The rows that have an id, the ready ones first."""
    ready = ("pending", "in-progress")
    return sorted(
        named_entries(answer, "qitemId"), key=lambda row: row.get("state") not in ready
    )


def rows_part(answer, words):
    part = Part("rows")
    rows, problem = answer
    if problem is not None:
        part.cannot(problem, words)
        return part
    good = good_rows(rows)
    bad = len(rows) - len(good)
    part.title = f": {len(good)} open"
    if len(rows) >= FULL:
        part.full = True
        part.top.append(f"There may be more: the list was full at {FULL} rows.")
    if bad:
        entries_have = "entry has" if bad == 1 else "entries have"
        part.bad(f"{bad} {entries_have} no qitemId")
    for row in good:
        blocked = text_of(row, "blockedOn")
        blocked = f" on {blocked}" if blocked else ""
        summary = text_of(row, "summary") or text_of(row, "displayText")
        part.body.append(
            f"{row['qitemId']} {text_of(row, 'state') or '?'} "
            f"[{tags(row).get('item', '-')}]{blocked}: "
            f"{words(summary) or '(no summary)'}"
        )
    part.answered()
    return part


# --- cited ---


def citing_name(vault, before):
    """The note named directly before a citation; the longest name that fits."""
    before = before[-NEAR:].lower()
    names = {stem(path) for _, path in vault.found}
    for name in sorted(names, key=len, reverse=True):
        spelled = r"\s+".join(re.escape(word) for word in name.lower().split())
        if re.search(rf"(?<![\w-]){spelled}(?:\]\])?(?:['’]s)?\s*\Z", before):
            return name
    return None


def cited_numbers(listed):
    """The numbers a citation names, and the ranges too wide to show in full."""
    numbers, wide = [], []
    for first, last in SPAN.findall(listed):
        first = int(first)
        last = int(last or first)
        # Empty when the range runs backwards; its ends are then two numbers.
        span = range(first, last + 1)
        if span and len(span) <= WIDE_RANGE:
            numbers.extend(span)
            continue
        numbers.extend([first, last])
        if span:
            wide.append((first, last))
    return numbers, wide


class Cited:
    """The lines of the cited part, each decision once."""

    def __init__(self, vault, part, words):
        self.vault = vault
        self.part = part
        self.words = words
        self.seen = set()

    def add(self, line):
        if line not in self.part.body:
            self.part.body.append(line)

    def look(self, path, number, said=""):
        """Add the decision's line, or say that the note doesn't have it.

        ``said`` is the row's own words when they name no note.
        """
        if (path, number) in self.seen:
            return
        self.seen.add((path, number))
        try:
            found = decisions(self.vault.note(path)) or {}
        except Unreadable as error:
            self.part.cannot(str(error), self.words)
            return
        name = stem(path)
        lead = f'"{said}" names no note' if said else ""
        if number in found:
            line = f"{name} {entry(number, found[number], self.words)}"
            self.add(f"{lead}: {line}" if lead else line)
        elif lead:
            self.add(f"{lead}; tried {name}: not found")
        else:
            self.add(f"{name} {number}: not found")

    def row(self, row, own):
        text = collapsed(f"{text_of(row, 'summary')} \n {text_of(row, 'body')}")
        project = tags(row).get("project")
        for match in CITATION.finditer(text):
            before = text[: match.start()]
            word = match[0].split()[0]
            name = citing_name(self.vault, before)
            numbers, wide = cited_numbers(match[1])
            for first, last in wide:
                line = f"{word} {first} to {last}: only its two ends are shown"
                self.add(f"{name} {line}" if name else line[0].upper() + line[1:])
            for number in numbers:
                if name:
                    self.look(self.vault.named(name), number)
                    continue
                said = " ".join([*before.split()[-3:], word, str(number)])
                paths = [project and self.vault.named(project), own]
                paths = list(dict.fromkeys(path for path in paths if path))
                if not paths:
                    self.add(
                        f'"{said}" names no note, and there is no project note '
                        "to look in"
                    )
                for path in paths:
                    self.look(path, number, said)


def cited_part(vault, rows, own, words):
    part = Part("cited", ": decisions the open rows name")
    answer, problem = rows
    problem = problem or vault.problem
    if problem is not None:
        part.cannot(problem, words)
        return part
    if len(answer) >= FULL:
        part.top.append(f"Built from the first {FULL} rows.")
    bad = len(answer) - len(good_rows(answer))
    if bad:
        part.bad(f"{bad} {'entry has' if bad == 1 else 'entries have'} no qitemId")
    cited = Cited(vault, part, words)
    for row in good_rows(answer):
        cited.row(row, own)
    part.answered()
    return part


# --- the project note's parts ---


def section_part(name, note, titles):
    part = Part(name)
    section = note.section(*titles)
    if section is None:
        wanted = " or ".join(f"## {title_}" for title_ in titles)
        part.body.append(f"No {wanted} heading.")
        return part
    found, number, lines = section
    last = max([n for n, line, _ in lines if line.strip()], default=number)
    part.title = f": {found} (lines {number}-{last})"
    part.body = [line for _, line, _ in lines if line.strip()]
    part.answered()
    return part


def indent_of(line):
    return len(line) - len(line.lstrip())


def item_text(lines, start, indent):
    """The lines after the item at ``start`` that are its words.

    A sub-item with a box is an entry of its own, so its lines are left out.
    """
    found = []
    blank = False
    # The indent of the sub-item with a box whose lines are being left out.
    skipped = None
    for _, line, fenced in lines[start + 1 :]:
        if not line.strip():
            blank = True
            continue
        item = None if fenced else ITEM.match(line)
        depth = indent_of(line)
        heading = not fenced and line.startswith("#")
        if heading or ((item or blank) and depth <= indent):
            break
        if skipped is not None and (item or blank) and depth <= skipped:
            skipped = None
        blank = False
        if skipped is None:
            if item and item[2] is not None:
                skipped = depth
            else:
                found.append(line)
    return found


def next_items(note, words):
    part = Part("next-items")
    sections = [s for s in note.sections() if s[0].startswith("Next")]
    if not sections:
        part.body.append("No heading that starts with Next.")
        return part
    for _, _, lines in sections:
        for index, (number, line, fenced) in enumerate(lines):
            item = None if fenced else ITEM.match(line)
            if not item:
                continue
            indent, box, first = item.groups()
            top = box is None and not indent and not first.startswith("~~")
            if box != " " and not top:
                continue
            rest = item_text(lines, index, len(indent))
            part.body.append(f"{number}: {words(' '.join([first, *rest]))}")
    part.title = f": {len(part.body)} open"
    part.answered()
    return part


def decisions_part(note, words):
    part = Part("decisions")
    lines = decision_lines(note, words)
    if lines is None:
        part.body.append("No ## Decisions heading.")
        return part
    part.title = f": {len(lines)}, highest number first"
    part.body = lines
    part.answered()
    return part


def charter_part(vault, note, whole, command, words):
    part = Part("charter")
    name = note.link("program")
    if name is None:
        part.body.append("This note has no charter.")
        return part
    path = vault.named(name)
    if path is None:
        part.cannot(f"{vault.projects}/*/{name}.md is missing", words)
        return part
    charter, problem = attempt(vault.note, path)
    if problem is not None:
        part.cannot(problem, words)
        return part
    lines = decision_lines(charter, words)
    part.title = f": {path}"
    if lines is None:
        part.body.append("No ## Decisions heading.")
        return part
    part.body.append(f"{len(lines)} decisions. Their titles: {command}")
    if whole:
        part.body.extend(lines)
    return part


def project_note(vault, pod, key):
    """The pod's note: its path, the note itself, and why it couldn't be read.

    The path is known even when the note can't be read, and is None only when
    there is no one note.
    """
    if vault.problem is not None:
        return None, None, vault.problem
    paths = vault.project_notes(key)
    if len(paths) > 1:
        return None, None, f"{' and '.join(paths)} both match pod {pod}"
    if not paths:
        return None, None, None
    return (paths[0], *attempt(vault.note, paths[0]))


def note_parts(vault, note, problem, pod, whole_charter, command, words):
    """The parts that come from the project note."""
    if problem is not None:
        parts = [Part(name) for name in NOTE_PARTS]
        for part in parts:
            part.cannot(problem, words)
        return parts
    if note is None:
        part = Part("project", f": none for pod {pod}")
        part.body.append(
            "No project note, so there is no project, standing, next-items, "
            "charter or decisions."
        )
        return [part]
    return [
        section_part("project", note, ["What it is"]),
        section_part("standing", note, ["Where it stands", "Roadmap"]),
        next_items(note, words),
        charter_part(vault, note, whole_charter, command, words),
        decisions_part(note, words),
    ]


# --- buildlogs and slices ---


def log_line(vault, folder, file, wanted, words):
    """The line for a log of the project ``wanted``, or None for another's."""
    log = Note(os.path.join(vault.root, "20_Buildlogs", folder, file))
    project = log.link("project")
    if project is None or slug(project) != wanted:
        return None
    where = f"20_Buildlogs/{folder}/{file}"
    sections = log.sections()
    if not sections:
        return f"{where} (no ## heading)"
    heading, number, _ = sections[-1]
    return f"{where}:{number} {words(heading)}"


def buildlogs_part(vault, path, problem, words):
    part = Part("buildlogs", ": the latest entry of each")
    if problem is not None:
        part.cannot(problem, words)
        return part
    root = os.path.join(vault.root, "20_Buildlogs")
    folders, problem = attempt(entries, root)
    if problem is not None:
        part.cannot(problem, words)
        return part
    # A seat with no project note has no buildlog that could name it.
    for folder, is_dir in folders if path else []:
        if not is_dir:
            continue
        files, problem = attempt(entries, os.path.join(root, folder))
        if problem is not None:
            part.cannot(problem, words)
            continue
        for file, _ in files:
            if not file.endswith("-log.md"):
                continue
            wanted = slug(stem(path))
            line, problem = attempt(log_line, vault, folder, file, wanted, words)
            if problem is not None:
                part.cannot(problem, words)
            elif line:
                part.body.append(line)
    part.answered()
    return part


def build_lines(part, answers, pod, rig_name, words):
    """Add a line for each build of the seat's, and return what they name."""
    named = []
    for status in STATUSES:
        builds, problem = answers[status]
        command = f"rig workflow list --status {status}"
        if problem is not None:
            part.cannot(problem, words)
            continue
        if len(builds) >= FULL:
            part.full = True
            part.top.append(f"There may be more: {command} was full at {FULL}.")
        good = named_entries(builds, "instanceId")
        bad = len(builds) - len(good)
        if bad:
            entries_have = "entry" if bad == 1 else "entries"
            have = "has" if bad == 1 else "have"
            part.bad(f"{bad} {entries_have} of {command} {have} no instanceId")
        for build in good:
            scope = build.get("scope")
            scope = scope if isinstance(scope, dict) else {}
            mine = build.get("boundPod") == pod and build.get("boundRig") == rig_name
            if not mine and scope.get("project") != pod:
                continue
            mission, piece = scope.get("mission"), scope.get("slice")
            mission = mission if isinstance(mission, str) else ""
            piece = piece if isinstance(piece, str) else ""
            part.body.append(
                f"build {status} {build['instanceId']} step "
                f"{build.get('currentStepId') or '-'} {mission or '-'}/{piece or '-'}"
            )
            named.append((scope, text_of(build, "rootObjective")))
    return named


def named_folders(named, pod):
    """The (project, mission, slice) that the rows and builds name, each once."""
    found = {}
    for tagged, body in named:
        project = tagged.get("project") or pod
        if not isinstance(project, str):
            project = pod
        if (
            all(isinstance(tagged.get(key), str) for key in ("mission", "slice"))
            and tagged.get("mission")
            and tagged.get("slice")
        ):
            found[(project, tagged["mission"], tagged["slice"])] = None
        for other, mission, piece in SLICE_PATH.findall(body):
            found[(other or project, mission, piece.rstrip("."))] = None
    return [
        names
        for names in found
        if all(
            isinstance(name, str)
            and PATH_PART.fullmatch(name)
            and name not in (".", "..")
            for name in names
        )
    ]


def workspace_root(workspace):
    root, problem = workspace
    if problem is None:
        there, problem = attempt(is_folder, root)
        if problem is None and not there:
            problem = f"{root} is missing"
    return root, problem


def slices_part(answers, pod, rig_name, words):
    part = Part("slices", ": builds and slice folders")
    rows, rows_problem = answers["rows"]
    if rows_problem is not None:
        part.cannot(rows_problem, words)
        part.top.append("Folders that only rows name are missing from this part.")
        rows = []
    elif len(rows) >= FULL:
        part.top.append(f"Built from the first {FULL} rows.")
    bad = len(rows) - len(good_rows(rows))
    if bad:
        part.bad(f"{bad} {'entry has' if bad == 1 else 'entries have'} no qitemId")
    named = [(tags(row), text_of(row, "body")) for row in good_rows(rows)]
    named += build_lines(part, answers, pod, rig_name, words)
    root, problem = workspace_root(answers["workspace"])
    if problem is not None:
        part.cannot(problem, words)
    for project, mission, piece in named_folders(named, pod):
        line = f"slice {project}/{mission}/{piece}"
        if problem is None:
            path = os.path.join(
                root, "projects", project, "missions", mission, "slices", piece
            )
            there, unreadable = attempt(is_folder, path)
            if unreadable is not None:
                part.cannot(unreadable, words)
                continue
            line += ": ok" if there else ": folder missing"
        part.body.append(line)
    part.answered()
    return part


# --- the brief ---


def header(seat, note_line, cut_parts, unread):
    stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime(now()))
    lines = [f"Start brief for {IN_BRIEF(seat)}, {stamp} UTC"]
    after = [INDEX_LINE, SHORTENED_LINE]
    if cut_parts:
        after.append(f"CUT: {', '.join(cut_parts)}")
    if unread:
        after.append(f"COULD NOT READ: {', '.join(unread)}")
    # Only the path is shortened: the lists must name every part.
    room = HEADER - sum(len(line) + 1 for line in lines + after) - 2
    line = f"Project note: {note_line}"
    lines.append(line if len(line) <= room else line[: room - 1] + "…")
    return "\n".join(lines + after)


def assemble(seat, note_line, parts, command):
    """The header and the parts, the parts cut to fit ``TOTAL``."""
    unread = [part.name for part in parts if part.unreadable]
    floor = {part.name: minimum_size(part, command(part.name)) for part in parts}
    by_name = {part.name: part for part in parts}
    # The parts whose names the header holds room for. A part is named only once it
    # is cut, so that a brief with room for all of a part never cuts it.
    predicted = set()
    while True:
        give = {
            part.name: min(size(part), max(LIMITS[part.name], floor[part.name]))
            for part in parts
        }
        room = (
            TOTAL
            - len(
                header(
                    seat,
                    note_line,
                    [p.name for p in parts if p.name in predicted],
                    unread,
                )
            )
            - 2
        )
        room -= sum(give.values())
        # Reserve protected lines and cut markers before giving lines spare room.
        order = (*ROOM_ORDER, "charter")
        for name in sorted(give, key=order.index, reverse=True):
            if room >= 0:
                break
            removed = min(-room, give[name] - floor[name])
            give[name] -= removed
            room += removed
        for name in ROOM_ORDER:
            if name in by_name:
                more = min(max(room, 0), size(by_name[name]) - give[name])
                give[name] += more
                room -= more
        texts, cut_parts = [], []
        for part in parts:
            text, was_cut = cut(part, give[part.name], command(part.name))
            texts.append(text)
            if was_cut or part.full:
                cut_parts.append(part.name)
        if set(cut_parts) <= predicted:
            return "\n\n".join([header(seat, note_line, cut_parts, unread), *texts])
        predicted.update(cut_parts)


def brief(asked, part_name):
    """The brief of the seat ``asked`` for, or of this one, or one of its parts."""
    seat, rig_name, pod = identity(asked)
    words = Words(part_name is not None)
    suffix = f" --seat {asked}" if asked else ""

    def command(name):
        return f"start-brief --part {name}{suffix}"

    answers = ask_rig(seat)
    vault = Vault(VAULT)
    key = slug(rig_name) if pod == "program" else slug(pod)
    path, note, problem = project_note(vault, pod, key)
    whole_charter = part_name == "charter"
    parts = [
        next_step(seat, rig_name, answers["topology"], words),
        rows_part(answers["rows"], words),
        cited_part(vault, answers["rows"], path, words),
        *note_parts(
            vault, note, problem, pod, whole_charter, command("charter"), words
        ),
        buildlogs_part(vault, path, None if path else problem, words),
        slices_part(answers, pod, rig_name, words),
    ]
    if part_name is not None:
        by_name = {part.name: part for part in parts}
        # A seat with no project note has one line in place of the note's parts.
        if part_name not in by_name:
            part_name = "project"
        return by_name[part_name].whole()
    note_line = path or ("not read" if problem else f"none for pod {pod}")
    return assemble(seat, note_line, parts, command)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="start-brief", description="Print the start brief of an OpenRig seat."
    )
    parser.add_argument("--seat", help="another seat's address")
    parser.add_argument("--part", choices=list(LIMITS), help="print one part whole")
    arguments = parser.parse_args(argv)
    try:
        text = brief(arguments.seat, arguments.part)
    except Unreadable as problem:
        print(
            f"start-brief: can't identify this seat: {problem}. "
            'Read the sources named under "On start" instead.',
            file=sys.stderr,
        )
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
