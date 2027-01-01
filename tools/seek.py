#!/usr/bin/python3
"""Find code or a note by meaning: ``seek "<what it does, in plain words>"``.

It asks Lumen's own server, answers from the index as it is, and says what in the index is out
of date. It never starts or updates an index, and it only reads Lumen's database.
"""

import contextlib
import hashlib
import html
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import tomllib
from datetime import datetime
from pathlib import Path

INSTRUCTION = "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:"
SECONDS = 25  # a search took 8 on a busy laptop; past this the agent is better off with grep
EVER = "876000h"  # Lumen then answers from the index as it is
NOTHING = r"No results found\.(\nResults exist but were below the [^\n]*)?"  # the second line: weak results were left out


def data():
    """Where every Lumen index is, given to Lumen as its data folder."""
    return Path.home() / ".cache"


def settings():
    return Path.home() / ".config/seek"


def stop(code, text):
    print(text, file=sys.stderr)
    sys.exit(code)


class Trouble(Exception):
    """No answer that can be used. The text says why, in one line."""

    def __init__(self, text):
        super().__init__(" ".join(text.split()))


def unreadable(text):
    return Trouble(f"Lumen's answer can't be read: {' '.join(text.split())[:200]}.")


def git(*args):
    """What Git prints for the current folder, without its line end, or "" when it fails."""
    done = subprocess.run(["git", *args], capture_output=True)
    return os.fsdecode(done.stdout).rstrip("\n") if done.returncode == 0 else ""


def listed():
    """What the list says about each repository. One that isn't on it can still have an index."""
    names = settings() / "repositories.toml"
    if not names.is_file():
        return {}
    try:
        said = tomllib.loads(names.read_text()).get("repository", [])
        return {Path(one["path"]).expanduser().resolve(): one for one in said}
    except (OSError, ValueError, KeyError, TypeError):
        raise Trouble(f"its list of repositories, {names}, can't be read.") from None


def read(db):
    """A connection that can't write, closed at the end of the block."""
    return contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True))


def database(root, made):
    """Lumen's database file for a repository, or None when there is none that can be read.

    There can be several, one for each setting of the search model. The date that Lumen gave says which it uses.
    """
    for db in data().glob("lumen/*/index.db"):
        try:
            with read(db) as c:
                if c.execute(
                    "select 1 from projects p join project_meta m on m.project_id = p.id"
                    " where p.path = ? and m.key = 'last_indexed_at' and m.value = ?",
                    (str(root), made),
                ).fetchone():
                    return db
        except sqlite3.Error:
            continue
    return None


def differing(here, root, made):
    """The files in the index whose text is another here, or that aren't here. None when that can't be told."""
    db = database(root, made)
    if not db:
        return None
    try:
        with read(db) as c:
            files = c.execute(
                "select f.relative_path, r.content_hash from project_files f join projects p on p.id = f.project_id"
                " join file_revisions r on r.id = f.file_revision_id where p.path = ?",
                (str(root),),
            ).fetchall()
    except sqlite3.Error:
        return None
    return {name for name, was in files if not same(Path(here, name), was)}


def same(file, was):
    try:
        return hashlib.sha256(file.read_bytes()).digest() == was
    except OSError:
        return False


class Lumen:
    """Lumen's own server for one repository, with one limit of time for all that is asked of it."""

    def __init__(self, root, seconds):
        env = {**os.environ, "XDG_DATA_HOME": str(data()), "LUMEN_FRESHNESS_TTL": EVER}
        self.root, self.seconds = root, seconds
        self.late = False
        self.n = 0
        try:
            self.p = subprocess.Popen(
                ["lumen", "stdio"],
                cwd=root,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
        except OSError as e:
            raise Trouble(f"Lumen can't be started ({e.strerror}).") from None
        self.timer = threading.Timer(seconds, self.end)
        self.timer.start()
        self.ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "seek", "version": "1"}})
        # A Lumen that has already gone is reported by the next question.
        with contextlib.suppress(OSError):
            self.send({"method": "notifications/initialized"})

    def end(self):
        self.late = True
        self.p.kill()

    def close(self):
        self.timer.cancel()
        self.p.kill()
        self.p.wait()
        self.p.stdout.close()
        with contextlib.suppress(OSError):  # what couldn't be sent is still waiting to be
            self.p.stdin.close()

    def send(self, message):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.p.stdin.flush()

    def ask(self, method, params):
        self.n += 1
        try:
            self.send({"id": self.n, "method": method, "params": params})
            for line in self.p.stdout:
                said = json.loads(line)
                if isinstance(said, dict) and said.get("id") == self.n:
                    return said
        except (OSError, ValueError):
            pass
        self.timer.cancel()
        if not self.late:
            raise Trouble("Lumen stopped without an answer.")
        # The status comes from this laptop alone. Only the search needs the workstation.
        asked = params.get("name") == "semantic_search"
        who = "The search model on the workstation may be off or busy." if asked else "This laptop may be busy."
        raise Trouble(f"no answer within {self.seconds} seconds. {who}")

    def tool(self, name, **given):
        said = self.ask("tools/call", {"name": name, "arguments": given})
        try:
            result = said.get("result", {})
            text = "\n".join(c.get("text", "") for c in result.get("content", []))
        except (AttributeError, TypeError):
            raise unreadable(json.dumps(said)) from None
        if "error" in said or result.get("isError"):
            why = " ".join((text or str(said.get("error"))).split())[:200]
            raise Trouble(f"the search failed: {why}.")
        return text

    def state(self):
        """The date of the index, None when there is no finished one."""
        text = self.tool("index_status", path=str(self.root), cwd=str(self.root))
        said = re.search(r"^Last indexed: (\S+) \| Stale: (?:yes|no)$", text, re.M)
        if not said:
            raise unreadable(text)
        if said[1] == "never":
            return None
        try:
            datetime.fromisoformat(said[1])
        except ValueError:
            raise unreadable(text) from None
        return said[1]


def results(text):
    """The files that Lumen found, with the places in each."""
    found = [
        (html.unescape(name), re.findall(r'line-start="(\d+)" line-end="(\d+)" symbol="([^"]*)"', inside))
        for name, inside in re.findall(r'<result:file filename="([^"]+)">(.*?)</result:file>', text, re.S)
    ]
    count = re.match(r"Found (\d+) results", text)
    if count:
        whole = int(count[1]) == sum(len(places) for _, places in found)
    else:
        whole = re.fullmatch(NOTHING, text)
    if not whole:
        raise unreadable(text)
    return found


def search(root, here, query):
    """The date of the index, the files that differ from it, Lumen's answer and what it found."""
    lumen = Lumen(root, SECONDS)
    try:
        # Asked first, because Lumen starts an index of its own when it is asked to search without one.
        made = lumen.state()
        if not made:
            stop(3, f"seek: {root.name} has no index yet, so it can't be searched by meaning. Use grep.")
        other = differing(here, root, made)
        text = lumen.tool("semantic_search", query=query, path=str(root), cwd=str(root), limit=30, summary=True)
    finally:
        lumen.close()
    return made, other, text, results(text)


def footer(made, other, about, text):
    """The last line: how old the index is, and everything that makes the results less sure."""
    when = datetime.fromisoformat(made).astimezone()
    said = [f"Index of {when:%Y-%m-%d %H:%M}. Files added since then aren't in it."]
    if other is None:
        said.append("It couldn't be compared with the files here, so check the lines.")
    elif other:
        have, are = ("has", "is") if len(other) == 1 else ("have", "are")
        said.append(f"{len(other)} of the files in it {have} changed since, or {are} gone here.")
    if "holds" in about:
        said.append(f"It holds {about['holds']}.")
    head = text.split("<result:file", 1)[0]
    said += [f"Lumen warns: {warning}" for warning in re.findall(r"^Warning: (.*?):?$", head, re.M)]
    return " ".join(said)


def main():
    words = sys.argv[1:]
    notes = words[:1] == ["--notes"]
    question = " ".join(words[notes:]).strip()
    if not question or question in ("-h", "--help"):
        stop(2, 'usage: seek [--notes] "<what it does, in plain words>"')
    try:
        repositories = listed()
        if notes:  # from anywhere, because decisions about code are in the notes
            root = next((path for path, one in repositories.items() if one.get("notes") and path.is_dir()), None)
            if not root:
                stop(2, "seek: no repository on its list holds notes")
            here = root
        else:
            here = git("rev-parse", "--show-toplevel")
            if not here:
                stop(2, "seek: run it inside a git repository")
            # A worktree is searched in its main checkout's index.
            root = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).parent
        about = repositories.get(root.resolve(), {})
        query = (INSTRUCTION if about.get("notes") else "") + question
        made, other, text, found = search(root, here, query)
    except Trouble as e:
        stop(4, f"seek: {e} Use grep for now.")
    for file, places in found[:5]:
        if file not in (other or ()):
            mark = ""
        elif Path(here, file).exists():
            mark = "  (changed since the index)"
        else:
            mark = "  (not in this checkout)"
        for start, end, symbol in places[:2]:
            print(f"{file}:{start}-{end}  {html.unescape(symbol)[:80]}{mark}")
    if not found:
        print("Nothing close enough was found.")
    print(f"\n{footer(made, other, about, text)}")


if __name__ == "__main__":
    main()
