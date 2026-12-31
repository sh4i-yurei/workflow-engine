"""What the Serena adapter does that needs none of Serena's code: text search, the rename's steps, the rules, the answer."""

import contextlib
import functools
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import safe_rename  # noqa: E402

MOST_FILES = 300
MOST_LINES = 60
WRITING = 30
ASKER = "workflow-engine/asker"
MANAGED = Path("/etc/claude-code")


AGAIN = 70  # the exit code of an adapter that was asked something after its TypeScript server had gone, and did nothing
STOPPED = "TypeScript stopped during this call, most likely because it ran out of memory, so its answer isn't given. The next call starts it again"


class RenameError(Exception):
    """Why a rename didn't happen; its text goes to the agent."""

    def __init__(self, text):
        super().__init__(clean(text))


def clean(text):
    """Text that can be sent: a byte of a file name that isn't UTF-8 becomes a mark."""
    return text.encode("utf-8", "surrogateescape").decode(errors="replace")


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {"LC_ALL": "C"}
    # A checkout's settings can name programs for git to run when it lists files: one that watches the folder, and one that
    # fetches an object a partial clone lacks. This also runs outside Serena's view, so git is told to use neither.
    done = subprocess.run(["git", "--no-lazy-fetch", "-c", "core.fsmonitor=false", *args], cwd=root, env=env, capture_output=True)
    if done.returncode:
        raise RenameError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout.decode("utf-8", "surrogateescape")


def last_name(name_path):
    return re.sub(r"\[\d+\]$", "", name_path.rstrip("/").split("/")[-1])


def holding(root, name, word=True):
    """Every file under ROOT that holds NAME, with its content, and what wasn't searched, each with the reason.

    Git says which files there are: tracked ones, and untracked ones that aren't ignored. Their content is read here, because
    git's own search leaves out files it takes for binary and tracked files that an ignore rule matches.
    """
    listed = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    held, found, skipped, real = holder(name, word), {}, [], functools.cache(os.path.realpath)
    for f in sorted(set(listed.split("\0")) - {""}):
        path = Path(root, f)
        try:
            if path.is_symlink() or real(path.parent) != str(Path(real(root), f).parent):
                continue  # A link, or in a folder that a link has replaced: it leads somewhere that git doesn't list here.
            if path.is_dir():
                skipped.append(f"{f.rstrip('/')} (a repository of its own)")
            elif path.is_file() and held(data := path.read_bytes()):
                found[f] = data
        except OSError as e:
            skipped.append(f"{f} ({e.strerror})")
    return found, skipped


def holder(name, word):
    """A test of whether some bytes hold NAME, as a whole word or anywhere."""
    text = name.encode()
    whole = re.compile(rb"(?<![A-Za-z0-9_])" + re.escape(text) + rb"(?![A-Za-z0-9_])")
    return lambda data: text in data and (not word or whole.search(data) is not None)


def candidates(root, name_path, under, word):
    """The files under a folder worth asking for a definition of NAME_PATH, in order."""
    under = os.path.normpath(under or ".")
    return sorted(f for f in holding(root, last_name(name_path), word)[0] if under == "." or f.startswith(under + "/"))


def lines_left(root, name):
    """The lines under ROOT that hold NAME as (file, number), and what wasn't searched."""
    found, skipped = holding(root, name)
    held = holder(name, True)
    return [(f, n) for f, data in found.items() for n, line in enumerate(data.split(b"\n"), 1) if held(line)], skipped


def files_in(root, edit):
    """The files that a proposed change touches, as paths from the checkout. One outside it is left for safe_rename to refuse."""
    uris = [d["textDocument"]["uri"] for d in edit.get("documentChanges") or [] if "textDocument" in d] or edit.get("changes") or []
    return {os.path.relpath(unquote(urlsplit(u).path), root) for u in uris}


def read(root, file):
    try:
        return Path(root, file).read_bytes()
    except OSError as e:
        raise RenameError(f"nothing changed: can't read {file}: {e.strerror}") from e


def rename(server, root, asker, name_path, file, new):
    """Rename a symbol in every file that holds its name, or raise. SERVER has covers(file), open(file), ask() and left()."""
    old = last_name(name_path)
    top = git(root, "rev-parse", "--show-toplevel").rstrip("\n")
    if os.path.realpath(root) != top:
        raise RenameError(f"nothing changed: Serena's project is only a part of its checkout, {top}, so uses elsewhere would be missed")

    def holders():
        found = {f: data for f, data in holding(root, old)[0].items() if server.covers(f)}
        if len(found) > MOST_FILES:
            raise RenameError(f"nothing changed: {len(found)} code files hold the name {old}, and a rename checks {MOST_FILES} at most")
        return set(found)

    seen, todo, done = {}, {file} | holders(), None
    try:
        with contextlib.ExitStack() as opened:
            while todo:
                for f in sorted(todo):
                    seen[f] = read(root, f)
                    try:
                        seen[f].decode()
                    except UnicodeDecodeError as e:
                        raise RenameError(f"nothing changed: {f} holds the name and isn't UTF-8") from e
                    opened.enter_context(server.open(f))
                edit = server.ask()
                if not edit:
                    raise RenameError("nothing changed: the language server gave no change for this name")
                todo = (files_in(root, edit) | holders()) - set(seen)
            moved = [f for f in sorted(seen) if read(root, f) != seen[f]]
            if moved:
                raise RenameError(f"nothing changed: edited while the rename was worked out: {', '.join(moved)}. Ask again")
            if server.left() < WRITING:
                raise RenameError(f"nothing changed: under {WRITING} seconds of Serena's time limit were left, too few to write safely. Ask again")
            done = apply(root, asker, edit, old, new)
    except Exception:
        # Once the files are written, trouble closing them in the server must not read as a failed rename.
        if done is None:
            raise
    return report(root, done, old, new, server.covers)


def apply(root, asker, edit, old, new):
    if not asker:
        raise RenameError("nothing changed: the call came without the asking agent's rules")
    with tempfile.TemporaryDirectory() as folder:
        rules = Path(folder, "rules.json")
        rules.write_text(json.dumps(asker["rules"]))
        command = [sys.executable, "-I", Path(__file__).with_name("safe_rename.py"), "--checkout", root, "--rules", rules]
        run = subprocess.run([*command, f"--old={old}", f"--new={new}"], input=json.dumps(edit).encode(), capture_output=True)
    if run.returncode:
        raise RenameError(run.stderr.decode(errors="replace").strip() or f"safe-rename ended with {run.returncode} and said nothing")
    return json.loads(run.stdout)


def count(n, what):
    return f"{n} {what}" if n == 1 else f"{n} {what}s"


def report(root, done, old, new, covers):
    text = f"Renamed {old} to {new}: {count(done['places'], 'place')} in {count(len(done['files']), 'file')}."
    try:
        left, skipped = lines_left(root, old)
        left.sort(key=lambda x: not covers(x[0]))
    except Exception as e:  # noqa: BLE001 - the files have changed, whatever goes wrong now
        return clean(f"{text} Looking for lines that still hold the old name failed, so search for it: {e}")
    lines = [text]
    if left:
        lines += [
            f"Lines that still hold the old name: {len(left)}, code files first. Check each one: code that uses the symbol through built files isn't renamed."
        ]
        # Without their text: the asking agent may not be allowed to read these files, and its own tools know that.
        lines += [f"{f}:{n}" for f, n in left[:MOST_LINES]]
        lines += [f"... and {len(left) - MOST_LINES} more"] * (len(left) > MOST_LINES)
    if skipped:
        lines += [f"Not searched, so look there for the old name: {', '.join(skipped)}"]
    if not left and not skipped:
        lines[0] += " No line still holds the old name."
    return clean("\n".join(lines))


def process(pid, what):
    return Path(f"/proc/{pid}/{what}").read_bytes().decode("utf-8", "surrogateescape").rstrip("\0").split("\0")


def rules_of(pid):
    """The home folder, settings files and inline settings of the agent whose process is PID."""
    try:
        env = dict(x.partition("=")[::2] for x in process(pid, "environ"))
        argv, cwd = process(pid, "cmdline"), os.readlink(f"/proc/{pid}/cwd")
    except OSError as e:
        raise RenameError(f"nothing changed: can't read how the asking agent was started: {e}") from e
    if not re.search(r"(^|/)(claude|codex|claude/versions/[^/]+)$", argv[0]):
        raise RenameError("nothing changed: the program that started Serena isn't Claude Code or Codex, so the asking agent's rules can't be read")
    home = env.get("HOME", "")
    if not os.path.isabs(home):
        raise RenameError("nothing changed: the asking agent has no home folder")
    user = Path(env.get("CLAUDE_CONFIG_DIR") or Path(home, ".claude"), "settings.json")
    try:
        top, common = git(cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir").splitlines()
    except RenameError as e:
        if "fatal: not a git repository" not in str(e):
            raise
        top, common = cwd, os.path.join(cwd, ".git")
    may = [MANAGED / "managed-settings.json", *sorted((MANAGED / "managed-settings.d").glob("*.json"))]
    for folder in sorted({cwd, top, os.path.dirname(common)}):
        may += [Path(folder, ".claude", name) for name in ("settings.json", "settings.local.json")]
    files, inline = launch_rules(argv, cwd)
    return home, [user, *(p for p in may if os.path.lexists(p)), *files], inline


def asking(pid):
    """The agent's rules about files, as (ignore line, rule). Read outside Serena's view, where a rule's links can't be followed."""
    home, files, inline = rules_of(pid)
    os.environ["HOME"] = home  # safe_rename reads ~ in a rule from here
    with tempfile.TemporaryDirectory() as folder:
        for n, given in enumerate(inline):
            files.append(Path(folder, f"launch-{n}.json"))
            files[-1].write_text(given, "utf-8", "surrogateescape")
        try:
            return safe_rename.protections(files)
        except safe_rename.Refused as e:
            raise RenameError(f"nothing changed: {e}") from e


def meta(rules):
    """What goes with a call, so that the adapter knows the asking agent's rules."""
    return {ASKER: {"rules": list(dict.fromkeys(rules))}}


def launch_rules(argv, cwd):
    """The settings files and inline settings that an agent's command line names."""
    files, inline, rest = [], [], argv[1:]
    while rest:
        flag, has_value, value = rest.pop(0).partition("=")
        if flag == "--settings":
            value = value if has_value else (rest.pop(0) if rest else "")
            if value.lstrip().startswith("{"):
                inline.append(value)
            else:
                files.append(Path(cwd, value))
        elif flag in ("--disallowedTools", "--disallowed-tools"):
            values = [value]  # empty without an "=", and split_rules drops empty rules
            while not has_value and rest and not rest[0].startswith("-"):
                values.append(rest.pop(0))
            inline.append(json.dumps({"permissions": {"deny": split_rules(",".join(values))}}))
    return files, inline


def split_rules(text):
    """Rules parted by commas or spaces, but not inside brackets."""
    rules, depth = [""], 0
    for c in text:
        depth += (c == "(") - (c == ")")
        if c in ", " and depth == 0:
            rules.append("")
        else:
            rules[-1] += c
    return [r for r in rules if r]
