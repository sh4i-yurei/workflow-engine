#!/usr/bin/python3
"""The reading server: all that a reader worker can reach.

A stdio MCP server with four tools, search, read, files and answer, over the roots its
config file names. It runs in bwrap with no network and every file read-only, and it also
checks each path itself. No text leaves it, or enters the record, until the secret check
has seen it.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import gatherer, secret_text  # noqa: E402

SEARCH_SECONDS = 30
# The most one tool result holds, and the most of one line it shows.
CAP = 24_000
SEARCH_LINE = 400
READ_LINE = 1500
# About how much text goes to the secret check at once during a search.
SEARCH_BATCH = 2 * 1024 * 1024
ANSWER_WORDS = 150
SEARCHES_NEEDED = 3
NOT_RECORDED = "[not recorded: it couldn't be checked]"
TOO_LARGE = "too large to check for secrets"
SKIPPED = (".git", "node_modules")
# Said with a warning of grep's, which takes what it warns about as plain letters.
PATTERN_HINT = "use [0-9], [[:space:]] or ignore_case"
# One escaped character, or one bracket expression with what it holds: a ] first in it is
# itself, and so is everything up to the ] of [:space:] and its kind.
ESCAPE_OR_BRACKETS = re.compile(
    r"\\.|\[\^?\]?(?:\[:[a-z]*:\]|\[\.[^]]*\.\]|\[=[^]]*=\]|[^]])*\]", re.DOTALL
)
# grep warns about none of these: in brackets the backslash is a character of its own.
ESCAPE_IN_BRACKETS = (
    "bad pattern: inside [ ] a backslash is a plain character, so \\w there is a backslash "
    "or a w; write [[:alnum:]_.-], [0-9] or [[:space:]]"
)
# Outside brackets, GNU grep documents \\w, \\s, \\b and their capitals. Another letter there is
# warned about by some builds of grep and not by others, so it is refused here.
ESCAPED_LETTER = (
    "bad pattern: after a backslash outside [ ] only w, W, s, S, b and B are letters grep is "
    "sure to know, so \\d may be searched as a d; write [0-9] for a digit and [[:space:]] for a blank"
)
# The most file filters one with braces may stand for.
FILTER_CHOICES = 64


class Reader:
    def __init__(self, config):
        self.roots = [Path(os.path.realpath(root)) for root in config["roots"]]
        self.names = config["secret_names"]
        self.out = Path(config["out"])
        # The searches that count towards NOT FOUND: the pattern without its case and
        # blanks, and the pattern as first written.
        self.searches = {}
        self.cache = {}

    # Paths

    def locate(self, name, folder=False):
        """The path as named and the real file, when it is under a root and no secret."""
        path = gatherer.resolve_path(name)
        if not path.exists():
            path = Path(unprinted(str(path)))
        real = Path(os.path.realpath(path))
        if not (folder and real.is_dir()) and gatherer.secret_name(
            (path.name, real.name), self.names
        ):
            raise gatherer.Refused(gatherer.SECRET_REFUSAL)
        if not any(real == root or real.is_relative_to(root) for root in self.roots):
            raise gatherer.Refused(
                f"{name} is outside the folders this question may read"
            )
        return path, real

    def shown(self, name):
        """A cited place: the real path is both what is shown and what is opened."""
        _, real = self.locate(name)
        return real, real

    # Text

    def checked(self, paths):
        """Each file as (lines after the secret check, what was held back on each line).

        A file that is too large to check has None.
        """
        stamps = {}
        for path in paths:
            status = path.stat()
            stamps[path] = status.st_size, status.st_mtime_ns
        fresh = [p for p in paths if self.cache.get(p, (None,))[0] != stamps[p]]
        small = [p for p in fresh if stamps[p][0] <= secret_text.MAX_BYTES]
        datas = [path.read_bytes() for path in small]
        results = secret_text.mask(datas)
        # Nothing is kept until the check has answered for every file.
        for path in fresh:
            self.cache[path] = stamps[path], None
        for path, data, masked in zip(small, datas, results):
            lines = split_lines(masked.text)
            raw = split_lines(data.decode(errors="replace"))
            held = [
                line.count(secret_text.MARKER) - before.count(secret_text.MARKER)
                for line, before in zip(lines, raw)
            ]
            self.cache[path] = stamps[path], (lines, held)
        return [self.cache[path][1] for path in paths]

    def lines(self, path):
        if not path.exists():
            raise gatherer.Refused("file does not exist")
        if not path.is_file():
            raise gatherer.Refused("not a regular file")
        [found] = self.checked([path])
        if found is None:
            raise gatherer.Refused(f"the file is {TOO_LARGE}")
        return found

    # Tools

    def search(
        self,
        pattern,
        path=None,
        ignore_case=False,
        context=0,
        files_only=False,
        glob=None,
    ):
        deadline = time.monotonic() + SEARCH_SECONDS
        # Models write this often, and grep would look for the letter i.
        if pattern.startswith("(?i)"):
            pattern, ignore_case = pattern.removeprefix("(?i)"), True
        flags = ["-E", "-i"] if ignore_case else ["-E"]
        where = [self.locate(path, folder=True)[1]] if path else self.roots
        if escapes_a_letter(pattern):
            raise gatherer.Refused(ESCAPED_LETTER)
        probe = grep([*flags, "-e", pattern, "--", os.devnull], deadline)
        if probe.returncode > 1:
            raise gatherer.Refused(f"bad pattern: {probe.stderr.strip()[:300]}")
        if probe.stderr:
            raise gatherer.Refused(f"bad pattern: {probe.stderr.strip()[:300]}; {PATTERN_HINT}")
        if escapes_in_brackets(pattern):
            raise gatherer.Refused(ESCAPE_IN_BRACKETS)
        args = ["-rIlZ", *flags, *(f"--exclude-dir={name}" for name in SKIPPED)]
        if glob:
            args += [f"--include={each}" for each in choices(glob)]
        def listing(wanted):
            return grep([*args, "-e", wanted, "--", *map(str, where)], deadline)

        done = listing(pattern)
        matched = []
        for name in dict.fromkeys(done.stdout.split("\0")[:-1]):
            try:
                matched.append(self.locate(name)[1])
            except gatherer.Refused:
                pass
        around = 0 if files_only else max(0, min(int(context), 10))
        result, held, left = self.matches(
            matched, flags, pattern, around, files_only, deadline
        )
        notes = []
        if done.returncode > 1:
            notes.append("[some files couldn't be read, so this search doesn't count]")
        if left:
            notes.append(
                "[not every matching file was looked at, so this search doesn't count: "
                "narrow the pattern or the path]"
            )
        # A stopped search has raised by now; one that met an error or left a matching
        # file unexamined didn't run to the end.
        if not notes and not path and not glob:
            self.searches.setdefault("".join(pattern.lower().split()), pattern)
        text = cut("\n".join(result), "narrow the pattern or the path") or "no match"
        # The empty pattern lists every file the filter lets through that has a line.
        if glob and not done.stdout and not listing("").stdout:
            text = "no file matches the filter"
        return "\n".join([text, *notes]) + held_note(held)

    def matches(self, paths, flags, pattern, around, files_only, deadline):
        """What these files show for the pattern, as they read after the secret check.

        A line that matches only by what was held back is no match, so a guess at a
        secret finds nothing. It stops once what it would return fills a result. Returns
        the rows, how much was held back on the lines in them, and whether any file was
        left unexamined.
        """
        rows, size, batch, pending, held = [], 0, [], 0, 0
        for number, path in enumerate(paths, 1):
            batch.append(path)
            pending += path.stat().st_size
            if pending < SEARCH_BATCH and number < len(paths):
                continue
            if time.monotonic() > deadline:
                raise stopped()
            for shown, count in self.batch_matches(
                batch, flags, pattern, around, deadline
            ):
                name, rest = shown[0].split("\0", 1)
                # A file that wasn't searched keeps the words that say so.
                if files_only and TOO_LARGE not in rest:
                    shown, count = [name], 0
                else:
                    shown = [row.replace("\0", "", 1) for row in shown]
                shown = [printable(row) for row in shown]
                rows += shown
                held += count
                size += sum(len(row) + 1 for row in shown)
            batch, pending = [], 0
            # The text has one line break fewer than there are rows.
            if size - 1 > CAP:
                return rows, held, number < len(paths)
        return rows, held, False

    def batch_matches(self, paths, flags, pattern, around, deadline):
        found = self.checked(paths)
        with tempfile.TemporaryDirectory() as folder:
            copies = []
            for number, (path, checked) in enumerate(zip(paths, found)):
                if checked is None:
                    yield [f"{path}\0: {TOO_LARGE}, not searched"], 0
                    continue
                copy = Path(folder) / str(number)
                copy.write_text("\n".join(checked[0]))
                copies.append(str(copy))
            if not copies:
                return
            done = grep(["-anHZ", *flags, "-e", pattern, "--", *copies], deadline)
        hits = {}
        for row in done.stdout.split("\n")[:-1]:
            name, rest = row.split("\0", 1)
            hits.setdefault(int(Path(name).name), []).append(int(rest.split(":")[0]))
        for number, numbers in sorted(hits.items()):
            yield rendered(paths[number], found[number], numbers, around)

    def read(self, path, offset=1, limit=400):
        _, real = self.locate(path)
        lines, held = self.lines(real)
        first = max(1, int(offset))
        chosen = lines[first - 1 : first - 1 + int(limit)]
        body = "\n".join(
            f"{number}\t{line[:READ_LINE]}" for number, line in enumerate(chosen, first)
        )
        header = f"{printable(str(real))}, lines {first}-{first + len(chosen) - 1} of {len(lines)}\n"
        note = held_note(sum(held[first - 1 : first - 1 + len(chosen)]))
        return header + cut(body, "read on with offset") + note

    def files(self, path=None, name="*"):
        where = [self.locate(path, folder=True)[1]] if path else self.roots
        command = ["find", *map(str, where)]
        for skipped in SKIPPED:
            command += ["-name", skipped, "-prune", "-o"]
        command += ["-type", "f", "-name", name, "-printf", "%p\\0%s\\0"]
        done = output(command, SEARCH_SECONDS)
        parts = done.stdout.split("\0")
        rows = [
            f"{printable(file)}\t{size}"
            for file, size in zip(parts[::2], parts[1::2])
            if not gatherer.secret_name((Path(file).name,), self.names)
        ]
        return (
            cut("\n".join(sorted(set(rows))), "give a narrower path or name")
            or "no file"
        )

    def answer(self, found, answer, citations=None):
        target = self.out / "answer.json"
        if target.exists():
            raise gatherer.Refused("an answer was already accepted; stop now")
        citations = [] if citations is None else citations
        if (
            not isinstance(found, bool)
            or not isinstance(answer, str)
            or not answer.strip()
            or not isinstance(citations, list)
        ):
            raise gatherer.Refused(
                "answer refused: give found as true or false, answer as text and "
                "citations as a list"
            )
        if len(answer.split()) > ANSWER_WORDS:
            raise gatherer.Refused(
                f"answer refused: at most {ANSWER_WORDS} words; shorten it"
            )
        if found and not citations:
            raise gatherer.Refused(
                "answer refused: found is true, so cite the lines that show it"
            )
        if not found and len(self.searches) < SEARCHES_NEEDED:
            raise gatherer.Refused(
                f"answer refused: you have searched every folder with only "
                f"{len(self.searches)} different patterns that ran to the end. Search "
                f"with no path and no glob for at least {SEARCHES_NEEDED} different "
                "wordings before you answer found: false."
            )
        [masked] = secret_text.mask([answer.strip().encode()])
        if masked.held:
            raise gatherer.Refused(
                "answer refused: it holds what looks like a secret; leave it out"
            )
        blocks = gatherer.cited_blocks(
            gatherer.parse_citations(citations), self.shown, self.cited_lines
        )
        held = sum(map(self.held_in, blocks))
        blocks = [printable(block) for block in blocks]
        gatherer.within_limit("\n\n".join([answer, *blocks]))
        value = {
            "found": found,
            "held": held,
            "answer": answer.strip(),
            "blocks": blocks,
            "files": list(dict.fromkeys(
                    printable(str(self.shown(c["path"])[1])) for c in citations
                )),
            "searches": list(self.searches.values()),
        }
        part = self.out / "answer.part"
        part.write_text(json.dumps(value))
        part.replace(target)
        return "accepted. Stop now."

    def cited_lines(self, path):
        return self.lines(path)[0]

    def held_in(self, block):
        """How much was held back on the lines of one cited block."""
        header = block.split("\n", 1)[0].split(" (cited as ")[0]
        path, span = header.rsplit(":", 1)
        first, _, last = span.partition("-")
        return sum(self.lines(Path(path))[1][int(first) - 1 : int(last or first)])

    # Calls

    def call(self, name, arguments):
        """Run one tool and record it. Returns the text for the worker and whether it failed."""
        # Written before the tool runs: it shows that the worker got as far as a call.
        self.record({"call": name if name in NAMES else "?"})
        try:
            if name not in NAMES:
                raise gatherer.Refused(f"there is no tool {name}")
            text, failed = getattr(self, name)(**arguments), False
        except gatherer.Refused as error:
            text = f"refused: {error.rule}" if error.rule else str(error)
            failed = True
        except secret_text.Unchecked as error:
            text, failed = unchecked(error), True
        except Exception as error:
            text, failed = f"{type(error).__name__}: {error}", True
        # One more check, over names and all, of the result and of what was asked.
        try:
            said, asked = secret_text.mask(
                [text.encode(errors="replace"), json.dumps(arguments).encode()]
            )
        except secret_text.Unchecked as error:
            text, failed, asked = unchecked(error), True, None
        else:
            if said.text is None:
                text, failed = "refused: the result is " + TOO_LARGE, True
            else:
                text = said.text + held_note(said.held)
        self.record({"with": checked_json(asked), "result": text, "error": failed})
        return text, failed

    def record(self, entry):
        with (self.out / "record.jsonl").open("a") as record:
            record.write(json.dumps(entry) + "\n")

    # Protocol

    def serve(self, lines, out):
        for line in lines:
            message = json.loads(line)
            if "id" not in message:
                continue
            reply = {"jsonrpc": "2.0", "id": message["id"]}
            method, params = message.get("method"), message.get("params", {})
            if method == "initialize":
                reply["result"] = {
                    "protocolVersion": params["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "reader", "version": "1"},
                }
            elif method == "tools/list":
                reply["result"] = {"tools": TOOLS}
            elif method == "tools/call":
                text, failed = self.call(params["name"], params.get("arguments", {}))
                reply["result"] = {
                    "content": [{"type": "text", "text": text}],
                    "isError": failed,
                }
            elif method == "ping":
                reply["result"] = {}
            else:
                reply["error"] = {"code": -32601, "message": "no such method"}
            out.write(json.dumps(reply) + "\n")
            out.flush()


def split_lines(text):
    """Lines as the citation check counts them: split on newline only."""
    return text.removesuffix("\n").split("\n") if text else []


def escapes_in_brackets(pattern):
    """Whether a letter or digit follows a backslash inside square brackets."""
    return any(
        found[0].startswith("[") and re.search(r"\\[a-zA-Z0-9]", found[0])
        for found in ESCAPE_OR_BRACKETS.finditer(pattern)
    )


def escapes_a_letter(pattern):
    """Whether a backslash outside square brackets stands before a letter grep may not know."""
    return any(
        re.fullmatch(r"\\[a-zA-Z]", found[0]) and found[0][1] not in "wWsSbB"
        for found in ESCAPE_OR_BRACKETS.finditer(pattern)
    )


def choices(glob):
    """The file filters that one with braces stands for, as a shell opens it up.

    One that stands for more than FILTER_CHOICES is refused before it is opened up.
    """
    closed, opened = [glob], []
    while closed:
        name = closed.pop()
        braces = re.search(r"\{([^{}]*,[^{}]*)\}", name)
        if not braces:
            opened.append(name)
            continue
        each = braces[1].split(",")
        # Every name not yet opened up stands for one filter or more.
        if len(closed) + len(opened) + len(each) > FILTER_CHOICES:
            raise gatherer.Refused("too many choices in the filter")
        before, after = name[: braces.start()], name[braces.end() :]
        closed += [before + choice + after for choice in each]
    return opened


def stopped():
    return gatherer.Refused(f"the search was stopped after {SEARCH_SECONDS} seconds")


def output(command, seconds, env=None):
    """Run grep or find, reading their output as it is.

    Only a line feed ends a line, as for read and the citation check, so a carriage
    return stays inside its line. A file name need not be UTF-8, and keeps its bytes.
    """
    done = subprocess.run(command, capture_output=True, env=env, timeout=seconds)
    done.stdout = done.stdout.decode(errors="surrogateescape")
    done.stderr = done.stderr.decode(errors="replace")
    return done


def grep(args, deadline):
    try:
        return output(
            ["grep", "-s", *args],
            max(0, deadline - time.monotonic()),
            {**os.environ, "LC_ALL": "C"},
        )
    except subprocess.TimeoutExpired:
        raise stopped() from None


def printable(name):
    """A file name as it can be written out: a byte that isn't UTF-8 as \\xNN."""
    return name.encode(errors="surrogateescape").decode(errors="backslashreplace")


def unprinted(name):
    """The name that ``printable`` wrote out, with its bytes back."""
    return re.sub(
        r"\\x([89a-f][0-9a-f])", lambda byte: chr(0xDC00 + int(byte[1], 16)), name
    )


def rendered(path, checked, numbers, around):
    """Matching lines as rows of path, a NUL, then the place and the text.

    Also returns how much was held back on the lines shown.
    """
    lines, held = checked
    matched = set(numbers)
    shown = sorted(
        {
            near
            for number in matched
            for near in range(number - around, number + around + 1)
            if 0 < near <= len(lines)
        }
    )
    rows = []
    for number in shown:
        mark = ":" if number in matched else "-"
        rows.append(f"{path}\0{mark}{number}{mark}{lines[number - 1][:SEARCH_LINE]}")
    return rows, sum(held[number - 1] for number in shown)


def cut(text, how):
    if len(text) <= CAP:
        return text
    kept = text[: text.rfind("\n", 0, CAP) + 1] or text[:CAP] + "\n"
    return kept + f"[cut: {how}]"


def checked_json(masked):
    """What was asked, as it may be kept."""
    try:
        return json.loads(masked.text)
    except (AttributeError, TypeError, ValueError):
        return NOT_RECORDED


def held_note(count):
    return f"\n[held back: {count} possible secret(s) in this result]" if count else ""


def unchecked(error):
    return f"refused: {error}, so the text isn't given"


# What the worker is told about its tools. It is data: nothing here decides anything.
STRING = {"type": "string"}
INTEGER = {"type": "integer"}
BOOLEAN = {"type": "boolean"}
CITATION = {
    "type": "object",
    "required": ["path", "line", "contains"],
    "properties": {
        "path": STRING,
        "line": INTEGER,
        "last_line": INTEGER,
        "contains": STRING,
    },
}

TOOLS = [
    {
        "name": "search",
        "description": "Search file text with an extended regular expression. Returns "
        "path:line:text. With no path and no glob it searches every folder. It skips "
        ".git and node_modules. Patterns are GNU grep -E: write [0-9] and [[:space:]], "
        "not \\d or (?...), except a leading (?i) to ignore case, and no backslash before "
        "a letter or digit inside [ ]. A glob filters by file name, such as *.{md,yaml}.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": STRING,
                "path": STRING,
                "ignore_case": BOOLEAN,
                "context": INTEGER,
                "files_only": BOOLEAN,
                "glob": STRING,
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "read",
        "description": "Read a file with line numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": STRING, "offset": INTEGER, "limit": INTEGER},
            "required": ["path"],
        },
    },
    {
        "name": "files",
        "description": "List files under a folder with their sizes in bytes. It skips "
        ".git and node_modules.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": STRING, "name": STRING},
            "required": [],
        },
    },
    {
        "name": "answer",
        "description": "Give the final answer. A program checks each citation against "
        "the file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "found": BOOLEAN,
                "answer": STRING,
                "citations": {"type": "array", "items": CITATION},
            },
            "required": ["found", "answer"],
        },
    },
]
NAMES = [each["name"] for each in TOOLS]


def main(argv):
    reader = Reader(json.loads(Path(argv[0]).read_text()))
    os.chdir(reader.roots[0] if reader.roots[0].is_dir() else reader.roots[0].parent)
    reader.serve(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
