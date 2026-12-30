#!/usr/bin/python3
"""Hold back keys, tokens and private keys before a text is given to a model.

`mask` runs the pinned Betterleaks over texts and cuts out each match. The only command,
`install`, downloads that program, checks it against its pinned hashes and puts it in place.
"""

import argparse
import bisect
from dataclasses import dataclass
import hashlib
import http.client
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import urllib.request

URL = "https://github.com/betterleaks/betterleaks/releases/download/v2.0.3/betterleaks_2.0.3_linux_x64.tar.gz"
ARCHIVE_SHA256 = "08300905d9c526a19712779ba05084a734ed9fdcc633da72a8ec4a708a6ba2ac"
PROGRAM_SHA256 = "180e4c18aa5f556b4b8e25c900840370bced8b6775105de9b84b20ef7f96b171"
PROGRAM = Path.home() / ".local/share/workflow-engine/betterleaks-2.0.3/betterleaks"
RULES = Path(__file__).resolve().parents[1] / "agents/reader/secret-rules.toml"
MARKER = "[held back: possible secret]"
MAX_BYTES = 32 * 1024 * 1024
SCAN_SECONDS = 10
SCAN_BYTES = 4 * 1024 * 1024
# The scanner cuts its input into chunks and finds nothing that lies over a cut. It cuts at any
# byte, but first reads on for up to 25,000 bytes to the next blank line. So it gets the text in
# windows shorter than that, with a blank line only between them, and whatever is no longer than
# the overlap lies whole in one of them. Only a private key is often longer, so `private_keys`
# finds those without the scanner.
WINDOW = 24_000
OVERLAP = 8_000
DOWNLOAD_SECONDS = 120
FOUND = 42
SEPARATOR = b"\n\x1e\n\n"
BLANK_LINE = re.compile(rb"(?<=\n)([ \t\r]*)\n")
KEY_BEGIN = rb"(?i)-----BEGIN[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----"
WHOLE_KEY = re.compile(
    KEY_BEGIN + rb"[\s\S]{64,}?-----END[ A-Z0-9_-]{0,100}PRIVATE KEY(?: BLOCK)?-----"
)
# A key that is cut off before its END line. A few header lines may come first, and every line
# may have something before it, such as a line number.
CUT_KEY = re.compile(
    KEY_BEGIN + rb"(?:[^\n]{0,80}\n){0,6}?[^\n]{0,80}?[A-Z0-9+/]{40,}={0,2}"
    rb"(?:(?:[^\n]{0,80}\n)?[^\n]{0,80}?[A-Z0-9+/]{48,}={0,2})*"
    rb"(?:(?:\\[nr]|[\s\"',+|>])*[A-Z0-9+/]{16,}={0,2})?"
)
COLOUR = r"(?:(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]+[0-~])"
# Control, format, line, paragraph and space characters.
HIDDEN = ("Cc", "Cf", "Zl", "Zp", "Zs")
# What a rule may match after a value although it isn't part of it.
AFTER_VALUE = b" \t\r\n\x0b\x0c\"'`;)&"


class Unchecked(Exception):
    """The texts couldn't be checked, so none of them may be given out."""


class NotInstalled(Exception):
    """The scanner wasn't installed, and nothing was changed."""


@dataclass(frozen=True)
class Masked:
    """A checked text and how many places in it were held back.

    text is None when the text is too large to check.
    """

    text: str | None
    held: int = 0


def spaces(match):
    return " " * len(match.group().encode())


def hidden(char):
    """Whether a character can hide a key's edge from a rule, as a no-break space can."""
    return char not in " \t\n\r" and unicodedata.category(char) in HIDDEN


def views(text):
    """The text as the scanner reads it, each time with a way back to a place in the text.

    The first view has spaces for everything hidden, which keeps a key apart from a word that
    only a colour code stands between. The second leaves out colour codes and characters
    without a width, which puts a key back together that has one inside it. It is there only
    when it differs from the first.
    """
    odd = set(filter(hidden, set(text)))
    blank = {ord(char): " " * len(char.encode()) for char in odd if char.isspace()}
    text = text.translate(blank)
    unseen = "".join(char for char in odd if not char.isspace())
    parts = re.compile(COLOUR + (f"|[{re.escape(unseen)}]" if unseen else ""))
    yield parts.sub(spaces, text).encode(), lambda at: at
    if parts.search(text):
        yield without(parts, text)


def without(parts, text):
    """The text with those parts left out, and where a byte of the rest stands in the text."""
    kept = [piece.encode() for piece in parts.split(text)]
    starts = [0, *itertools.accumulate(map(len, kept[:-1]))]
    gaps = [
        0,
        *itertools.accumulate(len(part.encode()) for part in parts.findall(text)),
    ]
    return b"".join(kept), lambda at: at + gaps[bisect.bisect_right(starts, at) - 1]


def private_keys(data):
    """Where each private key starts and ends in the data, whatever its length.

    A key ends before the next BEGIN line at the latest.
    """
    begins = [match.start() for match in re.finditer(KEY_BEGIN, data)]
    for start, end in itertools.pairwise([*begins, len(data)]):
        match = WHOLE_KEY.match(data, start, end) or CUT_KEY.match(data, start, end)
        if match:
            yield match.span()


def windows(data):
    """The data in overlapping pieces without blank lines, each with its place in the data."""
    data = BLANK_LINE.sub(b"\\1\x1e", data)
    start = 0
    while start < len(data):
        end = start + WINDOW
        yield start, data[start:end]
        if end >= len(data):
            return
        start = end - OVERLAP
        while data[start] & 0xC0 == 0x80:  # inside a character
            start -= 1


def batches(pieces):
    """The pieces in lists that each fit one scan."""
    batch, size = [], 0
    for piece in pieces:
        length = len(piece[-1]) + len(SEPARATOR)
        if batch and size + length > SCAN_BYTES:
            yield batch
            batch, size = [], 0
        batch.append(piece)
        size += length
    if batch:
        yield batch


def scan(payload):
    """The findings of one Betterleaks run over the whole payload."""
    command = [
        PROGRAM,
        "stdin",
        "-c",
        RULES,
        "--no-banner",
        "--no-color",
        "-l",
        "error",
    ]
    command += [
        "--redact",
        "--no-allow-signatures",
        "--exit-code",
        str(FOUND),
        "-o",
        "-",
    ]
    try:
        with tempfile.TemporaryDirectory() as empty:
            done = subprocess.run(
                command,
                input=payload,
                capture_output=True,
                env={},
                cwd=empty,
                timeout=SCAN_SECONDS,
            )
    except subprocess.TimeoutExpired:
        raise Unchecked(
            f"the secret scanner took over {SCAN_SECONDS} seconds"
        ) from None
    except OSError as error:
        raise Unchecked(f"the secret scanner can't run: {error.strerror}") from None
    if done.returncode not in (0, FOUND):
        raise Unchecked(f"the secret scanner failed with exit {done.returncode}")
    try:
        report = json.loads(done.stdout)
        state, size = report["scan"]["state"], report["scan"]["bytes_scanned"]
        findings = report["findings"]
        whole = state == "complete" and size == len(payload)
        if not whole or bool(findings) != (done.returncode == FOUND):
            raise ValueError
        return [
            place(match["location"])
            for finding in findings
            for match in matches(finding)
        ]
    except (ValueError, KeyError, TypeError):
        raise Unchecked("the secret scanner gave an incomplete report") from None


def matches(finding):
    """A finding and the matches it was paired with, such as an AWS key id and its secret.

    The scanner reports a paired secret only inside the finding it belongs to, and leaves out
    the pairs after the first 100.
    """
    if finding.get("component_sets_truncated"):
        raise ValueError
    yield finding
    for paired in finding.get("component_sets", []):
        yield from paired["components"]


def place(location):
    """Where a match starts and ends, counted from 1.

    The scanner leaves out an end column of 0, which means that the match ends with the line
    break before its end line.
    """
    start = location["start_line"], location["start_column"]
    end = location["end_line"], location.get("end_column", 0)
    if min(*start, end[0]) < 1 or end[1] < 0:
        raise ValueError
    return *start, *end


def ranges(payload):
    """The byte ranges in the payload that hold a possible secret."""
    lines = [0] + [match.end() for match in re.finditer(b"\n", payload)]
    for start_line, start_column, end_line, end_column in scan(payload):
        if end_line > len(lines):
            raise Unchecked("the secret scanner gave an incomplete report")
        start = lines[start_line - 1] + start_column - 1
        end = lines[end_line - 1] + end_column
        value = payload[start:end].rstrip(AFTER_VALUE)
        if not value:
            raise Unchecked("the secret scanner gave an incomplete report")
        yield start, start + len(value)


def find(batch):
    """Each possible secret in pieces scanned together: its text, and its start and end there.

    A match can run from one piece into the next. When the next one is another text, both are
    held back. When it is the next window of the same text, the place runs on from where it
    started, because the window begins again before that.
    """
    datas = [piece for *_, piece in batch]
    starts = [0, *itertools.accumulate(len(data) + len(SEPARATOR) for data in datas)]
    for start, end in ranges(SEPARATOR.join(datas)):
        first, last = (
            bisect.bisect_right(starts, start) - 1,
            bisect.bisect_left(starts, end),
        )
        places = {}
        for number in range(first, last):
            index, origin, offset, piece = batch[number]
            begin = max(start - starts[number], 0)
            stop = min(end - starts[number], len(piece))
            if begin < stop:
                begin, stop = origin(offset + begin), origin(offset + stop - 1) + 1
                earlier = places.get(index, (begin, stop))
                places[index] = earlier[0], max(earlier[1], stop)
        yield from places.items()


def cut(original, places):
    """The text with each place cut out, and the marker on every line a place covered.

    The line breaks inside a place stay, so the lines keep their numbers.
    """
    merged = []
    for start, end in sorted(places):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    pieces, at = [], 0
    for start, end in merged:
        marked = re.sub(rb"[^\r\n]+", MARKER.encode(), original[start:end])
        pieces += [original[at:start], marked]
        at = end
    pieces.append(original[at:])
    return Masked(b"".join(pieces).decode(errors="replace"), len(merged))


def mask(texts):
    """Check texts given as bytes and return a Masked for each, in order.

    Raises Unchecked when the scanner can't vouch for every text it was given.
    """
    texts = [data.decode(errors="replace") for data in texts]
    small = [
        index for index, text in enumerate(texts) if len(text.encode()) <= MAX_BYTES
    ]
    read = {index: list(views(texts[index])) for index in small}
    # The two views of a text never share a scan: a match could run from one into the other.
    chosen = [0, -1] if any(len(both) > 1 for both in read.values()) else [0]
    found = {
        index: [
            (origin(start), origin(end - 1) + 1)
            for view, origin in both
            for start, end in private_keys(view)
        ]
        for index, both in read.items()
    }
    for which in chosen:
        pieces = (
            (index, origin, offset, piece)
            for index, both in read.items()
            for view, origin in [both[which]]
            for offset, piece in windows(view)
        )
        for batch in batches(pieces):
            for index, where in find(batch):
                found[index].append(where)
    return [
        cut(text.encode(), found[index]) if index in found else Masked(None)
        for index, text in enumerate(texts)
    ]


def digest(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def installed():
    return PROGRAM.is_file() and digest(PROGRAM) == PROGRAM_SHA256


def download(target):
    try:
        with urllib.request.urlopen(URL, timeout=DOWNLOAD_SECONDS) as answer:
            target.write_bytes(answer.read())
    except (OSError, http.client.HTTPException) as error:
        raise NotInstalled(f"the download failed: {error}") from None


def install(archive=None):
    """Put the pinned scanner in place, from an archive on disk or from its release."""
    if installed():
        return
    folder = PROGRAM.parent
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as staging:
        if archive is None:
            archive = Path(staging) / "archive.tar.gz"
            download(archive)
        if digest(archive) != ARCHIVE_SHA256:
            raise NotInstalled("the archive isn't the pinned one")
        with tarfile.open(archive) as members:
            members.extract("betterleaks", staging, filter="data")
        program = Path(staging) / "betterleaks"
        if digest(program) != PROGRAM_SHA256:
            raise NotInstalled("the program in the archive isn't the pinned one")
        os.replace(program, PROGRAM)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    installing = commands.add_parser(
        "install", help="install the pinned secret scanner"
    )
    installing.add_argument(
        "--archive", type=Path, help="use this file instead of downloading"
    )
    args = parser.parse_args(argv)
    try:
        install(args.archive)
    except (NotInstalled, OSError) as error:
        print(f"secret_text: nothing was installed: {error}", file=sys.stderr)
        return 1
    print(f"the secret scanner is installed at {PROGRAM}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
