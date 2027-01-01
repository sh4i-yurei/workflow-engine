"""seek, against a stand-in Lumen that answers in the form Lumen 0.0.42 gives."""

import hashlib
import json
import os
import runpy
import site
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools import seek

MADE = "2026-12-30T21:19:23Z"
FAKE = """#!{python}
import json, os, sys, time
how = json.load(open({how!r}))
log = open({log!r}, "a")
log.write(json.dumps(dict(args=sys.argv[1:], cwd=os.getcwd(), data=os.environ.get("XDG_DATA_HOME"), ttl=os.environ.get("LUMEN_FRESHNESS_TTL"))) + "\\n")
for line in sys.stdin:
    m = json.loads(line)
    log.write(json.dumps(m) + "\\n"); log.flush()
    if "id" not in m: continue
    if m["method"] == "initialize":
        if how.get("quits"):
            os.close(0)
            print(json.dumps(dict(jsonrpc="2.0", id=m["id"], result=dict())), flush=True); sys.exit(0)
        print(json.dumps(dict(jsonrpc="2.0", method="notifications/other")), flush=True)
        print(json.dumps(dict(jsonrpc="2.0", id=m["id"], result=dict())), flush=True); continue
    if how.get("stops"): sys.exit(0)
    if "late" in how and m["params"]["name"] == how["late"]: time.sleep(8)
    if how.get("junk"): print("not an answer", flush=True)
    if how.get("number"): print(5, flush=True)
    print("a line of Lumen's log", file=sys.stderr, flush=True)
    if m["params"]["name"] == "index_status":
        text = how.get("status", "Index: x\\nFiles: 3 | Indexed: 3 | Chunks: 9 | Model: embed\\nLast indexed: 2026-12-30T21:19:23Z | Stale: yes")
        print(json.dumps(dict(jsonrpc="2.0", id=m["id"], result=dict(content=[dict(type="text", text=text)]))), flush=True); continue
    print(json.dumps(dict(jsonrpc="2.0", id=m["id"], **how["says"])), flush=True)
"""


def run(*args, cwd):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def answer(*files, head=None):
    count = sum(len(places) for _, places in files)
    blocks = "\n".join(
        f'<result:file filename="{name}">\n'
        + "\n".join(
            f'  <result:chunk line-start="{a}" line-end="{b}" symbol="{symbol}" kind="function" score="0.79">\n  </result:chunk>'
            for a, b, symbol in places
        )
        + "\n</result:file>"
        for name, places in files
    )
    return says((head or f"Found {count} results") + ":\n\n" + blocks if files else "No results found.")


def says(text):
    return {"says": {"result": {"content": [{"type": "text", "text": text}]}}}


class Place:
    def __init__(self, tmp, patch, capture):
        self.patch, self.capture = patch, capture
        self.tmp, self.repo, self.data, self.bin = (
            tmp,
            tmp / "repo",
            tmp / "home/.cache",
            tmp / "bin",
        )
        for folder in (
            self.repo / "tools",
            self.data / "lumen",
            self.bin,
            tmp / "home/.config/seek",
        ):
            folder.mkdir(parents=True)
        self.list = tmp / "home/.config/seek/repositories.toml"
        self.log, self.how = tmp / "asked", tmp / "how.json"
        fake = self.bin / "lumen"
        fake.write_text(
            FAKE.format(python=sys.executable, how=str(self.how), log=str(self.log))
        )
        fake.chmod(0o755)
        for name in ("a.py", "tools/b.py", "tools/c.py"):
            (self.repo / name).write_text(f"# {name}\n")
        (self.repo / ".gitignore").write_text("built/\n")
        run("init", "-q", cwd=self.repo)
        run("add", ".", cwd=self.repo)
        run("commit", "-qm", "x", cwd=self.repo)
        self.says(
            answer(("tools/b.py", [(135, 175, "_place")]), ("a.py", [(1, 9, "main")]))
        )
        self.index(self.repo, "a.py", "tools/b.py", "tools/c.py")

    def says(self, how):
        self.how.write_text(json.dumps(how))

    def index(self, root, *names, made=MADE, db="one", rows=True):
        folder = self.data / "lumen" / db
        folder.mkdir(exist_ok=True)
        (folder / "index.db").unlink(missing_ok=True)
        c = sqlite3.connect(folder / "index.db")
        c.executescript("""
            create table projects (id integer primary key, path text not null unique, created_at text not null, last_accessed_at text not null);
            create table project_meta (project_id integer not null, key text not null, value text not null, primary key(project_id, key)) without rowid;
            create table file_revisions (id integer primary key, relative_path text not null, content_hash blob not null, complete integer not null default 0, unique(relative_path, content_hash));
            create table project_files (project_id integer not null, relative_path text not null, file_revision_id integer not null, primary key(project_id, relative_path)) without rowid;
        """)
        if rows:
            c.execute(
                "insert into projects values (7, ?, '', ''), (8, '/another', '', '')",
                (str(root),),
            )
            c.execute("insert into project_meta values (7, 'embedding_model', 'embed')")
            c.execute(
                "insert into project_meta values (8, 'last_indexed_at', '2026-12-30T21:19:23Z')"
            )
            c.execute("insert into file_revisions values (900, 'other.py', x'00', 1)")
            c.execute("insert into project_files values (8, 'other.py', 900)")
            if made:
                c.execute(
                    "insert into project_meta values (7, 'last_indexed_at', ?)", (made,)
                )
            for n, name in enumerate(names, 1):
                c.execute(
                    "insert into file_revisions values (?, ?, ?, 1)",
                    (
                        n,
                        name,
                        hashlib.sha256((Path(root) / name).read_bytes()).digest(),
                    ),
                )
                c.execute("insert into project_files values (7, ?, ?)", (name, n))
        c.commit()
        c.close()

    def seek(self, *args, cwd=None):
        with self.patch.context() as m:
            for name, value in {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": str(self.tmp / "home"), "TZ": "America/Chicago"}.items():
                m.setenv(name, value)
            for name in ("XDG_DATA_HOME", "LUMEN_FRESHNESS_TTL"):
                m.delenv(name, raising=False)
            time.tzset()
            m.chdir(cwd or self.repo)
            m.setattr(sys, "argv", ["seek", *args])
            code = 0
            try:
                seek.main()
            except SystemExit as e:
                code = e.code
        time.tzset()  # the zone of the caller again, for the tests that follow
        return code, *self.capture.readouterr()

    def asked(self):
        lines = [json.loads(x) for x in self.log.read_text().splitlines()]
        return lines[0], [x for x in lines if x.get("method") == "tools/call"]


@pytest.fixture
def place(tmp_path, monkeypatch, capfd):
    return Place(tmp_path, monkeypatch, capfd)


def test_01_places_without_code_and_the_date(place):
    assert place.seek("what", "places", "it") == (
        0,
        "tools/b.py:135-175  _place\na.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n",
        "",
    )
    start, calls = place.asked()
    assert start == {
        "args": ["stdio"],
        "cwd": str(place.repo),
        "data": str(place.data),
        "ttl": "876000h",
    }
    where = {"path": str(place.repo), "cwd": str(place.repo)}
    assert [c["params"] for c in calls] == [
        {"name": "index_status", "arguments": where},
        {"name": "semantic_search", "arguments": {"query": "what places it", **where, "limit": 30, "summary": True}},
    ]


def test_02_from_a_folder_and_from_a_worktree(place):
    whole = place.seek("x")
    assert place.seek("x", cwd=place.repo / "tools") == whole
    run("worktree", "add", "-q", str(place.tmp / "tree"), cwd=place.repo)
    (place.tmp / "tree/tools/b.py").write_text("other\n")
    (place.tmp / "tree/a.py").unlink()
    assert place.seek("x", cwd=place.tmp / "tree/tools")[1] == (
        "tools/b.py:135-175  _place  (changed since the index)\na.py:1-9  main  (not in this checkout)\n\n"
        "Index of 2026-12-30 15:19. Files added since then aren't in it. 2 of the files in it have changed since, or are gone here.\n"
    )
    assert place.asked()[1][-1]["params"]["arguments"]["path"] == str(place.repo)
    assert place.seek("x") == whole


def test_03_five_files_and_two_places_in_each(place):
    place.says(
        answer(
            *[
                (f"f{i}.py", [(1, 2, "a"), (3, 4, "b" * 90), (5, 6, "c")])
                for i in range(6)
            ]
        )
    )
    lines = place.seek("x")[1].split("\n")
    assert [x.split(":")[0] for x in lines[:10]] == [
        f"f{i}.py" for i in range(5) for _ in range(2)
    ]
    assert lines[1] == "f0.py:3-4  " + "b" * 80 and lines[10] == ""


def test_04_special_characters(place):
    place.says(answer(("a &amp; b.md", [(1, 2, "&quot;one&quot; &lt;two&gt;")])))
    assert place.seek("x")[1].startswith('a & b.md:1-2  "one" <two>\n')


FLOOR = (
    "No results found.\nResults exist but were below the 0.20 noise floor (best match scored 0.11). "
    "Use min_score=-1 to see all results, or lower min_score."
)


@pytest.mark.parametrize("text", ["No results found.", FLOOR])
def test_05_nothing_found(place, text):
    place.says(says(text))
    assert place.seek("x")[:2] == (
        0,
        "Nothing close enough was found.\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n",
    )


def test_06_what_differs(place):
    (place.repo / "new.py").write_text("x")
    assert place.seek("x")[1].endswith("\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n")
    (place.repo / "tools/c.py").write_text("other")
    assert place.seek("x")[1].endswith(" 1 of the files in it has changed since, or is gone here.\n")
    assert "changed since the index" not in place.seek("x")[1]


def test_07_the_database_that_lumen_uses(place):
    """After a change of the model's settings the old database stays, and Lumen uses another."""
    (place.repo / "a.py").write_text("newer")
    place.index(place.repo, "a.py", "tools/b.py", "tools/c.py", made="2026-12-31T00:00:00Z", db="a")
    place.index(place.repo, "a.py", "tools/b.py", "tools/c.py", made="2026-12-29T00:00:00Z", db="z")
    assert "1 of the files" in place.seek("x")[1]


def test_08_what_the_list_says(place):
    place.list.write_text(
        f'[[repository]]\npath = "/another"\nholds = "nothing"\n'
        f'[[repository]]\npath = "{place.repo}"\nnotes = true\nholds = "tools"\n'
    )
    assert place.seek("why", "so")[1].endswith(
        "\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it. It holds tools.\n"
    )
    assert place.asked()[1][-1]["params"]["arguments"]["query"] == (
        "Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:why so"
    )


def test_15_a_listed_path_from_the_home_folder(place):
    """Here the home folder is reached through a link, as /home is on this laptop."""
    (place.tmp / "real").mkdir()
    place.repo = place.repo.rename(place.tmp / "real/repo")
    (place.tmp / "home/work").symlink_to(place.tmp / "real")
    place.list.write_text('[[repository]]\npath = "~/work/repo"\nholds = "home"\n')
    assert "It holds home." in place.seek("x")[1]


def test_09_no_index(place):
    """Lumen would start one if it were asked to search."""
    place.says({"status": "Index: x\nFiles: 0 | Indexed: 0\nLast indexed: never | Stale: yes", **answer()})
    assert place.seek("x") == (
        3, "", "seek: repo has no index yet, so it can't be searched by meaning. Use grep.\n")
    assert [c["params"]["name"] for c in place.asked()[1]] == ["index_status"]


@pytest.mark.parametrize("how", ["gone", "another repository's", "of another date", "damaged"])
def test_10_an_index_that_cannot_be_compared(place, how):
    if how == "gone":
        (place.data / "lumen/one/index.db").unlink()
    if how == "another repository's":
        place.index(place.tmp / "elsewhere")
    if how == "of another date":
        place.index(place.repo, "a.py", made="2026-12-29T00:00:00Z")
    if how == "damaged":
        (place.data / "lumen/one/index.db").write_text("not a database, but long enough to be read as one" * 30)
    assert place.seek("x") == (
        0, "tools/b.py:135-175  _place\na.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it. It couldn't be compared with the files here, so check the lines.\n", "")


def test_20_a_damaged_database_beside_the_right_one(place):
    (place.data / "lumen/one").rename(place.data / "lumen/m")
    for name in ("a", "z"):
        (place.data / "lumen" / name).mkdir()
        (place.data / "lumen" / name / "index.db").write_text("not a database, but long enough to be read as one" * 30)
    assert place.seek("x")[1].endswith("\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n")


UNREADABLE = [
    ("semantic_search", "Nothing", "Nothing"),
    ("semantic_search", "No results found.\nWarning: the index is empty", "No results found. Warning: the index is empty"),
    ("semantic_search", "Found 2 results:\n\n<file name='a.py'>", "Found 2 results: <file name='a.py'>"),
    (
        "semantic_search",
        FLOOR.replace("\n", "\nWarning: old\n"),
        FLOOR.replace("\n", " Warning: old ")[:200],
    ),
    ("index_status", "Indexed yesterday" + "y" * 300, ("Indexed yesterday" + "y" * 300)[:200]),
]


@pytest.mark.parametrize("tool, text, shown", UNREADABLE)
def test_18_an_answer_in_another_form(place, tool, text, shown):
    place.says(says(text) if tool == "semantic_search" else {"status": text, **answer()})
    assert place.seek("x") == (4, "", f"seek: Lumen's answer can't be read: {shown}. Use grep for now.\n")


def test_19_a_warning_beside_results(place):
    place.says(answer(("a.py", [(1, 9, "main")]), head="Found 1 results\nWarning: it is old\nWarning: and small"))
    assert place.seek("x")[1] == "a.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it. Lumen warns: it is old Lumen warns: and small\n"


def test_11_lumen_fails(place):
    long = "embedding server: 502\n" + "x" * 300
    place.says(
        {
            "says": {
                "result": {"content": [{"type": "text", "text": long}], "isError": True}
            }
        }
    )
    assert place.seek("x") == (
        4,
        "",
        f"seek: the search failed: {long.replace(chr(10), ' ')[:200]}. Use grep for now.\n",
    )
    place.says({"says": {"error": {"code": -1, "message": "no"}}})
    assert place.seek("x") == (
        4,
        "",
        "seek: the search failed: {'code': -1, 'message': 'no'}. Use grep for now.\n",
    )
    place.says({"stops": True})
    assert place.seek("x") == (
        4,
        "",
        "seek: Lumen stopped without an answer. Use grep for now.\n",
    )
    place.says({"junk": True, **answer()})
    assert place.seek("x")[2].startswith("seek: Lumen stopped without an answer. ")
    (place.bin / "lumen").unlink()
    assert place.seek("x") == (
        4,
        "",
        "seek: Lumen can't be started (No such file or directory). Use grep for now.\n",
    )


@pytest.mark.parametrize("tool, who", [("semantic_search", "The search model on the workstation may be off or busy."), ("index_status", "This laptop may be busy.")])
def test_12_no_answer_in_time(place, tool, who):
    assert seek.SECONDS == 25
    place.patch.setattr(seek, "SECONDS", 1)
    place.says({"late": tool, **answer()})
    start = time.monotonic()
    assert place.seek("x") == (4, "", f"seek: no answer within 1 seconds. {who} Use grep for now.\n")
    assert time.monotonic() - start < 6


@pytest.mark.parametrize("args", [(), ("",), (" ",), ("-h",), ("--help",), ("--notes",), ("--notes", " ")])
def test_13_wrong_calls(place, args):
    assert place.seek(*args) == (
        2,
        "",
        'usage: seek [--notes] "<what it does, in plain words>"\n',
    )


def test_14_outside_a_repository(place):
    assert place.seek("x", cwd=place.tmp) == (
        2,
        "",
        "seek: run it inside a git repository\n",
    )


def test_16_as_a_program(place):
    env = {"PATH": f"{place.bin}:/usr/bin:/bin", "HOME": str(place.tmp / "home"), "TZ": "America/Chicago"}
    # Under mutation testing the program is a mutated file. It imports mutmut, which may be
    # in the user's own packages, and must not try to record which tests reach it.
    if "MUTANT_UNDER_TEST" in os.environ:
        ran = os.environ["MUTANT_UNDER_TEST"]
        env |= {"MUTANT_UNDER_TEST": "" if ran == "stats" else ran, "PYTHONUSERBASE": site.getuserbase()}
    done = subprocess.run([sys.executable, seek.__file__, "x"], cwd=place.repo, env=env, capture_output=True, text=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, "tools/b.py:135-175  _place\na.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n", "")
    # The same start in this process, where coverage and mutation can see it.
    with place.patch.context() as m:
        m.setenv("PATH", env["PATH"])
        m.setenv("HOME", env["HOME"])
        m.setenv("TZ", env["TZ"])
        time.tzset()
        m.chdir(place.repo)
        m.setattr(sys, "argv", ["seek", "x"])
        runpy.run_path(seek.__file__, run_name="__main__")
    time.tzset()
    assert place.capture.readouterr() == (done.stdout, "")


def test_17_a_repository_that_is_not_listed(place):
    place.list.write_text('[[repository]]\npath = "/another"\nnotes = true\nholds = "nothing"\n')
    assert place.seek("x")[1].endswith("\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n")
    assert place.asked()[1][-1]["params"]["arguments"]["query"] == "x"


def test_24_the_notes_from_anywhere(place):
    place.list.write_text(f'[[repository]]\npath = "/another"\n[[repository]]\npath = "{place.repo}"\nnotes = true\n')
    (place.repo / "a.py").unlink()
    other = place.tmp / "other"
    other.mkdir()
    run("init", "-q", cwd=other)
    said = place.seek("--notes", "why", "so", cwd=other)
    assert said == place.seek("why", "so") == place.seek("--notes", "why so", cwd=place.tmp)
    assert said[0] == 0 and "a.py:1-9  main  (not in this checkout)" in said[1]
    call = place.asked()[1][1]["params"]["arguments"]
    assert (call["path"], call["cwd"]) == (str(place.repo), str(place.repo))
    assert call["query"].endswith("\nQuery:why so")


def test_25_no_notes_on_the_list(place):
    """Nor when the folder on the list is gone."""
    no = (2, "", "seek: no repository on its list holds notes\n")
    assert place.seek("--notes", "x") == no
    place.list.write_text(f'[[repository]]\npath = "{place.repo}"\n')
    assert place.seek("--notes", "x") == no
    place.list.write_text(f'[[repository]]\npath = "{place.tmp}/gone"\nnotes = true\n')
    assert place.seek("--notes", "x") == no


def test_26_notes_later_in_the_call_is_a_word(place):
    place.list.write_text('[[repository]]\npath = "/tmp"\nnotes = true\n')
    place.seek("why", "--notes")
    call = place.asked()[1][1]["params"]["arguments"]
    assert (call["path"], call["query"]) == (str(place.repo), "why --notes")


def test_a_list_that_is_empty_says_nothing(place):
    place.list.write_text("# nothing yet\n")
    assert place.seek("x") == (
        0,
        "tools/b.py:135-175  _place\na.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n",
        "",
    )


@pytest.mark.parametrize("text", ["[[repository]\n", '[[repository]]\nholds = "no path"\n', "repository = 5\n"])
def test_a_list_that_cannot_be_read(place, text):
    place.list.write_text(text)
    assert place.seek("x") == (
        4,
        "",
        f"seek: its list of repositories, {place.list}, can't be read. Use grep for now.\n",
    )


def test_a_date_in_another_form(place):
    """No search is sent, because the date says which database Lumen uses."""
    place.says({"status": "Last indexed: yesterday | Stale: no", **answer()})
    assert place.seek("x") == (
        4,
        "",
        "seek: Lumen's answer can't be read: Last indexed: yesterday | Stale: no. Use grep for now.\n",
    )
    assert [c["params"]["name"] for c in place.asked()[1]] == ["index_status"]


def test_lumen_quits_during_the_greeting(place):
    place.says({"quits": True})
    assert place.seek("x") == (4, "", "seek: Lumen stopped without an answer. Use grep for now.\n")


def test_a_line_that_is_not_a_message_is_passed_over(place):
    place.says({"number": True, **answer(("a.py", [(1, 9, "main")]))})
    assert place.seek("x")[:2] == (
        0,
        "a.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n",
    )


def test_a_database_without_its_files(place):
    """The date can be read from it and the files can't."""
    c = sqlite3.connect(place.data / "lumen/one/index.db")
    c.execute("drop table project_files")
    c.commit()
    c.close()
    assert place.seek("x") == (
        0, "tools/b.py:135-175  _place\na.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it. It couldn't be compared with the files here, so check the lines.\n", "")


def test_what_real_lumen_requires_of_each_message(place):
    """The stand-in takes anything, and Lumen 0.0.42 refuses a message without these."""
    place.seek("x")
    sent = [json.loads(line) for line in place.log.read_text().splitlines()][1:]
    assert {message["jsonrpc"] for message in sent} == {"2.0"}
    assert sent[0]["method"] == "initialize" and isinstance(sent[0]["params"], dict)
    assert sent[1]["method"] == "notifications/initialized"


def test_lumen_starts_in_the_main_checkout(place):
    place.seek("x", cwd=place.repo / "tools")
    assert place.asked()[0]["cwd"] == str(place.repo)


@pytest.mark.parametrize("name", ["repo ", "repoX"])
def test_a_folder_name_with_an_odd_last_character(place, name):
    place.repo = place.repo.rename(place.tmp / name)
    place.index(place.repo, "a.py", "tools/b.py", "tools/c.py")
    assert place.seek("x")[:2] == (
        0,
        "tools/b.py:135-175  _place\na.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n",
    )


def test_an_answer_in_several_parts(place):
    head, block = answer(("a.py", [(1, 9, "main")]))["says"]["result"]["content"][0]["text"].split("<result:file", 1)
    parts = [{"type": "text", "text": head}, {"type": "other"}, {"type": "text", "text": "<result:file" + block}]
    place.says({"says": {"result": {"content": parts}}})
    assert place.seek("x")[:2] == (
        0,
        "a.py:1-9  main\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n",
    )


def test_a_part_without_text_adds_nothing(place):
    place.says({"says": {"result": {"content": [{"type": "other"}, {"type": "text", "text": "Nothing"}]}}})
    assert place.seek("x") == (4, "", "seek: Lumen's answer can't be read: Nothing. Use grep for now.\n")


def test_a_warning_inside_a_result_is_not_lumens(place):
    text = answer(("a.py", [(1, 9, "main")]), ("tools/b.py", [(1, 2, "f")]))["says"]["result"]["content"][0]["text"]
    place.says(says(text.replace("  </result:chunk>", "Warning: a line of the file\n  </result:chunk>")))
    assert place.seek("x")[1].endswith("\n\nIndex of 2026-12-30 15:19. Files added since then aren't in it.\n")


@pytest.mark.parametrize("result", [None, {"content": None}, {"content": ["a"]}, {"content": [{"text": 5}]}])
def test_a_reply_of_another_shape(place, result):
    place.says({"says": {"result": result}})
    code, out, err = place.seek("x")
    assert (code, out) == (4, "")
    assert err.startswith("seek: Lumen's answer can't be read: {")
    assert err.endswith(f'"result": {json.dumps(result)}}}. Use grep for now.\n')
