#!/usr/bin/env python3
"""Apply a language server's proposed rename completely, or change nothing.

The proposal is an LSP WorkspaceEdit on standard input. A file that a deny rule in one of the
Claude Code settings files protects is never written, and one bad file or place refuses the whole
rename. Exit codes: 0 applied, 1 refused, 2 wrong arguments, 3 a write failed and every file is as
it was, 4 a write failed and the files named could not be put back.
"""

import argparse
import contextlib
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import PurePath
from urllib.parse import unquote_to_bytes, urlsplit

NAME = re.compile(r"#?(?!\d)[\w$]+")
RULE = re.compile(r"(mcp__[\w*-]+|\w+)(?:\((.*)\))?", re.S)
FILE_TOOLS = ("Read", "Edit", "Write")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# What a rule's path may not hold: git would read it differently from Claude Code, or not at all.
UNSUPPORTED = re.compile(rf"[\[\]{{}}!?\\]|{CONTROL.pattern}|\s\Z")
STOPS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)


class Refused(Exception):
    """The rename may not be made; nothing has been changed."""


@dataclass
class Rewrite:
    """One file's content as it was read and as it is to be."""

    before: bytes
    after: bytes
    places: int
    repeats: int


def literal(path):
    """Write a path so that git's ignore matcher takes every character as itself."""
    return re.sub(r"([*?\[\\ ])", r"\\\1", path)


def patterns(rule, path):
    """Write a file rule's path as ignore lines: as it stands, and with its links followed."""
    if path is None:
        return {"/**"}
    if path.startswith("~/"):
        base, rest = os.path.expanduser("~"), path[2:]
    elif path.startswith("//"):
        base, rest = "/", path[2:]
    else:
        raise Refused(f"cannot read the rule {rule}")
    parts = rest.split("/")
    if UNSUPPORTED.search(path) or {"", ".", ".."} & set(parts):
        raise Refused(f"cannot read the rule {rule}")
    plain = next((at for at, part in enumerate(parts) if "*" in part), len(parts))
    fixed = os.path.join(base, *parts[:plain])
    lines = set()
    for start in (fixed, os.path.realpath(fixed)):
        if CONTROL.search(start):
            raise Refused(f"cannot read the rule {rule}")
        lines.add("/".join([literal(start.rstrip("/")), *parts[plain:]]))
    return lines


def protections(settings):
    """Give (ignore line, rule) for every deny rule in the settings files that protects files."""
    found = []
    for name in settings:
        try:
            with open(name, "rb") as file:
                deny = json.load(file).get("permissions", {}).get("deny", [])
        except (OSError, ValueError, AttributeError) as error:
            raise Refused(f"cannot read the settings {name}: {error}") from None
        if not isinstance(deny, list) or not all(
            isinstance(rule, str) for rule in deny
        ):
            raise Refused(
                f"cannot read the settings {name}: deny is not a list of rules"
            )
        for rule in deny:
            match = RULE.fullmatch(rule)
            if not match or (
                match[1] not in FILE_TOOLS and match[1].capitalize() in FILE_TOOLS
            ):
                raise Refused(f"cannot read the rule {rule}")
            if match[1] in FILE_TOOLS:
                found += [(line, rule) for line in sorted(patterns(rule, match[2]))]
    return found


def git(repo, *args, asked=b""):
    """Run git so that neither the user's configuration nor the caller's variables reach it."""
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    command = ["git", "-C", repo, "-c", f"core.excludesFile={os.devnull}", *args]
    try:
        done = subprocess.run(command, env=env, input=asked, capture_output=True)
    except OSError as error:
        raise Refused(f"git could not check the rules: {error}") from None
    # check-ignore exits 1 when nothing matches.
    if done.returncode not in (0, 1):
        raise Refused(
            f"git could not check the rules: {os.fsdecode(done.stderr).strip()}"
        )
    return done.stdout


def denied(rules, paths):
    """Ask git, in an empty repository, which paths the rules match; give each one's rule."""
    if not rules:
        return {}
    with tempfile.TemporaryDirectory() as repo:
        # Without a template, the machine's own can't add settings; nor does it make info/.
        git(repo, "init", "--template=")
        os.mkdir(f"{repo}/.git/info")
        with open(f"{repo}/.git/info/exclude", "wb") as file:
            file.write(b"".join(os.fsencode(line) + b"\n" for line, _ in rules))
        asked = b"".join(os.fsencode(path[1:]) + b"\0" for path in paths)
        fields = git(repo, "check-ignore", "-v", "-z", "--stdin", asked=asked).split(b"\0")
    # Each match is four fields: the ignore file, the line number, the pattern and the path.
    # zip leaves out the empty field that follows the last separator.
    return {
        "/" + os.fsdecode(path): rules[int(number) - 1][1]
        for _, number, _, path in zip(*[iter(fields)] * 4)
    }


def address(uri):
    """Turn a local file's URI into its path."""
    parts = urlsplit(uri)
    # An unencoded ? or # would cut the path short and name another file.
    if (
        parts.scheme != "file"
        or parts.netloc
        or not parts.path.startswith("/")
        or {"?", "#"} & set(uri)
    ):
        raise Refused(f"not a file on this computer: {uri}")
    return os.fsdecode(unquote_to_bytes(parts.path))


def proposed(change):
    """Group the proposed edits by real path, with the addresses each file came under."""
    if change.get("documentChanges") is not None:
        documents = []
        for document in change["documentChanges"]:
            if "edits" not in document:
                raise Refused(f"it would {document.get('kind')} a file")
            documents.append((document["textDocument"]["uri"], document["edits"]))
    else:
        documents = (change.get("changes") or {}).items()
    files = {}
    for uri, edits in documents:
        path = address(uri)
        if edits:
            names, together = files.setdefault(os.path.realpath(path), (set(), []))
            names.add(os.path.normpath(path))
            together.extend(edits)
    return files


def direct(name, path, root):
    """Say whether the address, from where it enters the checkout, reaches the file without a link."""
    for above in reversed(PurePath(name).parents):
        if os.path.realpath(above) == root:
            return os.path.join(above, os.path.relpath(path, root)) == name
    return False


def check_protected(files, root, rules):
    """Refuse the whole rename, naming every file that may not be written."""
    asked = {name for path, (names, _) in files.items() for name in (path, *names)}
    hits = denied(rules, sorted(asked))
    inside = os.path.join(root, "")
    bad = []
    for path, (names, _) in sorted(files.items()):
        rule = next(
            (hits[name] for name in (path, *sorted(names)) if name in hits), None
        )
        if rule:
            bad.append(f"{path} ({rule})")
        elif not path.startswith(inside):
            bad.append(f"{path} (outside {root})")
        elif ".git" in path.removeprefix(inside).split("/"):
            bad.append(f"{path} (inside .git)")
        else:
            bad += [
                f"{name} (a link to {path})"
                for name in sorted(names)
                if not direct(name, path, root)
            ]
    if bad:
        raise Refused("protected: " + ", ".join(bad))


def column(line, units):
    """Give the index of the character that starts ``units`` UTF-16 units into the line, if one does."""
    seen = 0
    for at, char in enumerate(line):
        if seen == units:
            return at
        seen += 2 if ord(char) > 0xFFFF else 1
    return len(line) if seen == units else None


def rewrite(path, edits, old, new):
    """Check every edit against the file as it is, and give the content they would make."""
    with open(path, "rb") as file:
        before = file.read()
    if not os.access(path, os.W_OK):
        raise Refused(f"{path} is read-only")
    try:
        text = before.decode()
    except UnicodeDecodeError:
        raise Refused(f"{path} is not UTF-8 text") from None
    if "\u2028" in text or "\u2029" in text:
        raise Refused(
            f"{path} holds a U+2028 or U+2029 line separator, which language servers count differently"
        )
    lines = re.split(r"(?<=\n)|(?<=\r)(?!\n)", text)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    whole = re.compile(rf"(?<![\w$#]){re.escape(new)}(?![\w$])")
    places = {}
    for edit in edits:
        start, end = edit["range"]["start"], edit["range"]["end"]
        row, replacement = start["line"], edit["newText"]
        line = lines[row] if end["line"] == row and 0 <= row < len(lines) else ""
        left, right = column(line, start["character"]), column(line, end["character"])
        held = "" if left is None or right is None else line[left:right]
        where = f"{path} line {row + 1}"
        if held != old:
            raise Refused(f"{where} holds {held!r} where {old!r} was expected")
        if re.search(r"[\w$]", line[:left][-1:] + line[right:][:1]):
            raise Refused(f"{where} holds {old!r} only inside a longer name")
        if not whole.search(replacement):
            raise Refused(f"{where} would become {replacement!r}, without {new!r}")
        place = (offsets[row] + left, offsets[row] + right)
        if places.setdefault(place, replacement) != replacement:
            raise Refused(f"{where} has two different changes in one place")
    # From the end, so that the places still to be changed don't move.
    for (left, right), replacement in sorted(places.items(), reverse=True):
        text = text[:left] + replacement + text[right:]
    return Rewrite(before, text.encode(), len(places), len(edits) - len(places))


def plan(change, root, rules, old, new):
    """Work out every file's new content, or refuse, before anything is written."""
    files = proposed(change)
    if not files:
        raise Refused("the language server returned no changes")
    check_protected(files, root, rules)
    return {path: rewrite(path, files[path][1], old, new) for path in sorted(files)}


def stage(path, data, spare):
    """Write the new content beside the file, and keep the old file under a second name."""
    handle, name = tempfile.mkstemp(prefix=".safe-rename-", dir=os.path.dirname(path))
    spare.add(name)
    with os.fdopen(handle, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    os.chmod(name, stat.S_IMODE(os.stat(path).st_mode))
    os.link(path, name + ".old")
    spare.add(name + ".old")
    return name


def check_holds(path, data):
    """Fail if someone else has changed the file."""
    with open(path, "rb") as file:
        if file.read() != data:
            raise OSError(f"{path} changed during the rename")


def swap(planned):
    """Put every new content in place, or put back the files already swapped.

    Give the failure, if any, and the files that could not be put back.
    """
    spare, staged, done, stuck, failure = set(), {}, [], [], None
    try:
        for path, file in planned.items():
            staged[path] = stage(path, file.after, spare)
        for path, name in staged.items():
            check_holds(path, planned[path].before)
            os.replace(name, path)
            done.append(path)
    except BaseException as error:  # whatever stopped it, the files go back
        failure = error
        for path in done:
            old = staged[path] + ".old"
            try:
                check_holds(path, planned[path].after)
                os.replace(old, path)
            except BaseException:
                spare.remove(old)
                stuck.append(f"{path} (its old content is in {old})")
    for name in spare:
        # A name that was swapped into place is already gone.
        with contextlib.suppress(OSError):
            os.unlink(name)
    return failure, stuck


@contextlib.contextmanager
def alone(checkout):
    """Give the checkout's real path, holding a lock on it so that two renames can't mix."""
    root = os.path.realpath(checkout)
    try:
        handle = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as error:
        raise Refused(f"cannot use the checkout {root}: {error}") from None
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused(f"another rename is running in {root}") from None
        yield root
    finally:
        os.close(handle)


@contextlib.contextmanager
def uninterrupted():
    """Ignore requests to stop while files are being swapped, which takes moments."""
    before = {number: signal.signal(number, signal.SIG_IGN) for number in STOPS}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def say(text, stream):
    """Print one line; a caller that has stopped listening doesn't change the exit code."""
    if stream is None:
        return
    try:
        print(text, file=stream, flush=True)
    except OSError:
        # Send what is still buffered nowhere, or Python fails again as it exits.
        os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())


def complain(message):
    """Say what went wrong on one line, whatever a path or a rule holds."""
    escaped = CONTROL.sub(
        lambda match: match[0].encode("unicode_escape").decode(), message
    )
    say(f"safe-rename: {escaped}", sys.stderr)


def report(planned, failure, stuck):
    """Say what the swap did, and give the exit code."""
    why = f"{type(failure).__name__}: {failure}"
    if stuck:
        complain(f"failed ({why}) and could not put back: {', '.join(stuck)}")
        return 4
    if failure:
        complain(f"failed, every file is as it was: {why}")
        return 3
    places = sum(file.places for file in planned.values())
    repeats = sum(file.repeats for file in planned.values())
    say(
        json.dumps({"files": list(planned), "places": places, "repeats": repeats}),
        sys.stdout,
    )
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--checkout", required=True, help="the only folder whose files may be written"
    )
    given = parser.add_mutually_exclusive_group(required=True)
    given.add_argument(
        "--settings", action="append", help="a settings file with deny rules"
    )
    given.add_argument(
        "--rules", help="a JSON list of [ignore line, rule], as protections() gives it"
    )
    parser.add_argument("--old", required=True, help="the name the proposal changes")
    parser.add_argument("--new", required=True, help="the name it changes to")
    args = parser.parse_args(argv)
    try:
        for name in (args.old, args.new):
            if not NAME.fullmatch(name):
                raise Refused(f"not a single name: {name!r}")
        with alone(args.checkout) as root:
            try:
                if args.settings:
                    rules = protections(args.settings)
                else:
                    with open(args.rules, encoding="utf-8") as file:
                        rules = json.load(file)
                planned = plan(json.load(sys.stdin), root, rules, args.old, args.new)
            except Refused:
                raise
            except Exception as error:
                raise Refused(
                    f"cannot read the change: {type(error).__name__}: {error}"
                ) from None
            with uninterrupted():
                return report(planned, *swap(planned))
    except Refused as error:
        complain(f"refused, nothing changed: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
