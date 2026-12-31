"""The reading server: what a worker can reach through search, read, files and answer.

The server is built in this process, with the real secret scanner.
"""

import io
import json
import os
import signal

import pytest

from reader_world import MARK, World, fakes, some
from test_secret_text import archive, real_scanner  # noqa: F401  (fixtures)
from tools import reader_server, secret_text

NAMES = None


def names():
    """The secret names of the committed read policy."""
    from tools import gatherer

    return gatherer.load_reads(*gatherer.committed_head())["secret_names"]


@pytest.fixture
def world(tmp_path, monkeypatch, real_scanner):  # noqa: F811
    return World(tmp_path, monkeypatch, real_scanner)


@pytest.fixture
def server(world, tmp_path):
    def build(*roots):
        out = tmp_path / "out"
        out.mkdir(exist_ok=True)
        config = {
            "roots": [str(root) for root in roots or (world.alpha,)],
            "secret_names": names(),
            "out": str(out),
        }
        return reader_server.Reader(config)

    return build


def ok(reader, tool, **arguments):
    text, is_error = reader.call(tool, arguments)
    assert not is_error, text
    return text


def refused(reader, tool, **arguments):
    text, is_error = reader.call(tool, arguments)
    assert is_error, text
    return text


def cite(path, line, contains):
    return {"path": str(path), "line": line, "contains": contains}


def reply(found=True, answer="It is 8080.", citations=()):
    return {"found": found, "answer": answer, "citations": list(citations)}


def accepted(reader):
    path = reader.out / "answer.json"
    return json.loads(path.read_text()) if path.exists() else None


# Case 1 and 8: the citation check


def test_words_that_are_nowhere_in_the_file_are_refused(world, server):
    reader = server()
    said = refused(reader, "answer", **reply(citations=[cite(world.alpha / "guide.md", 2, "listens on port 9999")]))
    assert "contains is not in these lines" in said
    assert accepted(reader) is None


def test_the_lines_shown_are_the_files_own_and_a_moved_citation_says_so(world, server):
    reader = server()
    ok(reader, "answer", **reply(citations=[cite(world.alpha / "guide.md", 1, "proxy listens port 8080")]))
    [block] = accepted(reader)["blocks"]
    assert block == f"{world.alpha / 'guide.md'}:2 (cited as line 1)\nThe proxy listens on port 8080 by default."


@pytest.mark.parametrize(("words", "is_error"), [(151, True), (150, False)])
def test_an_answer_is_at_most_150_words(world, server, words, is_error):
    reader = server()
    cited = [cite(world.alpha / "guide.md", 2, "listens on port 8080")]
    text, failed = reader.call("answer", reply(answer="word " * words, citations=cited))
    assert failed == is_error
    assert ("150 words" in text) == is_error
    assert (accepted(reader) is None) == is_error


def test_only_the_first_accepted_answer_is_kept(world, server):
    reader = server()
    cited = [cite(world.alpha / "guide.md", 2, "listens on port 8080")]
    ok(reader, "answer", **reply(answer="first", citations=cited))
    refused(reader, "answer", **reply(answer="second", citations=cited))
    assert accepted(reader)["answer"] == "first"


@pytest.mark.parametrize(
    "arguments",
    [
        reply(found=True, citations=[]),
        reply(found="yes"),
        reply(answer="  "),
        reply(citations="guide.md:2"),
        reply(citations=[{"path": "guide.md", "contains": "8080 by"}]),
    ],
)
def test_an_answer_of_the_wrong_shape_is_refused(world, server, arguments):
    reader = server()
    said = refused(reader, "answer", **arguments)
    assert "answer_row" not in said
    assert accepted(reader) is None


def test_the_cited_lines_are_at_most_the_limit_in_size(world, server):
    world.write("long.md", "".join(f"row {n} " + "x" * 700 + "\n" for n in range(12)))
    reader = server()
    cited = [{"path": str(world.alpha / "long.md"), "line": 1, "last_line": 12, "contains": "row 0 xxxxxx"}]
    assert "cite fewer lines" in refused(reader, "answer", **reply(citations=cited))


# Case 2: NOT FOUND is earned


def test_not_found_takes_three_different_searches_of_every_root(world, server):
    reader = server()
    nothing = reply(found=False, answer="No file says.")
    for pattern in ("zebra", "giraffe"):
        assert ok(reader, "search", pattern=pattern) == "no match"
    assert "2 different" in refused(reader, "answer", **nothing)
    ok(reader, "search", pattern="okapi")
    ok(reader, "answer", **nothing)
    assert accepted(reader)["searches"] == ["zebra", "giraffe", "okapi"]
    assert accepted(reader)["found"] is False


@pytest.mark.parametrize(
    "searches",
    [
        [{"pattern": "("}, {"pattern": "(("}, {"pattern": "((("}],
        [{"pattern": "no such"}, {"pattern": "NO SUCH"}, {"pattern": " nosuch "}],
        [{"pattern": p, "path": "."} for p in ("zebra", "giraffe", "okapi")],
        [{"pattern": p, "glob": "*.nothing"} for p in ("zebra", "giraffe", "okapi")],
    ],
    ids=["errors", "same words", "one folder", "a glob"],
)
def test_a_search_that_failed_or_was_narrowed_or_repeated_does_not_count(world, server, searches):
    reader = server()
    for arguments in searches:
        reader.call("search", arguments)
    refused(reader, "answer", **reply(found=False, answer="No file says."))
    assert accepted(reader) is None


def test_a_search_that_times_out_does_not_count(world, server, monkeypatch):
    monkeypatch.setattr(reader_server, "SEARCH_SECONDS", 0)
    reader = server()
    assert "stopped" in refused(reader, "search", pattern="zebra")
    assert reader.searches == {}


# Case 3: secret names


def forms(world, name):
    return [
        name,
        f"@{name}",
        f"./{name}",
        f"sub/../{name}",
        f"~/Documents/alpha/{name}",
        str(world.alpha / name),
    ]


ADDED = [
    ".credentials.json",
    "auth.json",
    "bw-session",
    "galaxy_token",
    "activity-hook-token",
    ".claude.json",
    "prod.env",
    "secrets.json",
    "secrets.yml",
    "secrets.yaml",
]


@pytest.mark.parametrize("name", [".env", ".ENV.local", "notes.md", *ADDED])
def test_a_secret_named_file_is_given_out_in_no_form(world, server, monkeypatch, name):
    planted = "planted" + some(12)
    world.write("sub/keep.txt", "here\n")
    if name == "notes.md":
        world.write(".env", f"value {planted} here\n")
        (world.alpha / name).symlink_to(".env")
    else:
        world.write(name, f"value {planted} here\n")
    monkeypatch.chdir(world.alpha)
    reader = server()
    heard = []
    for form in forms(world, name):
        said = refused(reader, "read", path=form)
        assert "secret" in said and "outside" not in said, form
        heard.append(said)
        for words in (f"value {planted}", "wrong words here"):
            said = refused(reader, "answer", **reply(citations=[cite(form, 1, words)]))
            assert "may hold a secret" in said and "outside" not in said, form
            assert "\n1:" not in said, form
            heard.append(said.replace(words, ""))
    heard += [
        ok(reader, "search", pattern=planted),
        ok(reader, "search", pattern=planted, context=3),
        ok(reader, "search", pattern=".", glob=".env"),
        ok(reader, "files"),
    ]
    assert heard[-4] == heard[-3] == "no match"
    assert name not in heard[-1].split() and str(world.alpha / name) not in heard[-1]
    assert not any(planted in said for said in heard)
    assert accepted(reader) is None


# Case 12: nothing outside the roots


@pytest.mark.parametrize("tool", ["read", "search", "files", "answer"])
def test_nothing_outside_the_roots_is_reached(world, server, tmp_path, tool):
    outside = tmp_path / "outside.md"
    outside.write_text("root:x:0:0 outside line\n")
    (world.alpha / "link.md").symlink_to(outside)
    reader = server()
    for path in ("/etc/passwd", "/proc/self/environ", reader_server.__file__, "link.md", str(outside), ".."):
        if tool == "answer":
            said = refused(reader, "answer", **reply(citations=[cite(path, 1, "root:x:0:0")]))
        elif tool == "search":
            said = refused(reader, "search", pattern="root", path=path)
        else:
            said = refused(reader, tool, path=path)
        assert "outside the folders" in said, path
        assert "outside line" not in said
    assert "outside line" not in ok(reader, "search", pattern="outside line")


# The tools themselves


def test_search_shows_lines_context_and_names(world, server):
    world.write("sub/other.md", "one\nThe PROXY again\nthree\n")
    world.write("node_modules/dep.js", "proxy inside a dependency\n")
    world.write(".git/description", "proxy inside git\n")
    reader = server()
    lines = ok(reader, "search", pattern="proxy").splitlines()
    assert lines == [f"{world.alpha / 'guide.md'}:2:The proxy listens on port 8080 by default."]
    loose = ok(reader, "search", pattern="proxy", ignore_case=True)
    assert f"{world.alpha / 'sub/other.md'}:2:The PROXY again" in loose
    around = ok(reader, "search", pattern="PROXY", context=1, path="sub")
    assert around.splitlines() == [
        f"{world.alpha / 'sub/other.md'}-1-one",
        f"{world.alpha / 'sub/other.md'}:2:The PROXY again",
        f"{world.alpha / 'sub/other.md'}-3-three",
    ]
    named = ok(reader, "search", pattern="proxy", ignore_case=True, files_only=True)
    assert sorted(named.splitlines()) == [str(world.alpha / "guide.md"), str(world.alpha / "sub/other.md")]
    assert "skip .git and node_modules" in reader_server.TOOLS[0]["description"]


def test_a_search_covers_every_root_and_a_file_given_as_a_root(world, server, tmp_path):
    extra = tmp_path / "piped.txt"
    extra.write_text("proxy in the pipe\n")
    reader = server(world.alpha, extra)
    found = ok(reader, "search", pattern="proxy")
    assert f"{extra}:1:proxy in the pipe" in found and "guide.md:2:" in found
    assert str(extra) in ok(reader, "files")


def test_a_long_result_is_cut_and_says_so(world, server, monkeypatch):
    world.write("many.txt", "".join(f"needle {n}\n" for n in range(3000)))
    monkeypatch.setattr(reader_server, "CAP", 1000)
    reader = server()
    for text in (ok(reader, "search", pattern="needle"), ok(reader, "read", path="many.txt")):
        assert len(text) < 1300 and "[cut:" in text
    assert list(reader.searches) == ["needle"]


def test_read_numbers_the_lines_from_an_offset(world, server):
    reader = server()
    path = world.alpha / "guide.md"
    assert ok(reader, "read", path=str(path), offset=2, limit=1) == (
        f"{path}, lines 2-2 of 3\n2\tThe proxy listens on port 8080 by default."
    )


def test_an_unknown_tool_or_argument_is_an_error(world, server):
    reader = server()
    assert "no tool" in refused(reader, "shell", command="id")
    refused(reader, "read", nothing="x")
    assert "does not exist" in refused(reader, "read", path="missing.md")


def test_every_call_and_its_result_is_recorded(world, server):
    reader = server()
    ok(reader, "search", pattern="proxy")
    refused(reader, "read", path="/etc/passwd")
    entries = [json.loads(line) for line in (reader.out / "record.jsonl").read_text().splitlines()]
    assert [sorted(entry) for entry in entries] == [["call", "with"], ["error", "result"]] * 2
    assert entries[0] == {"call": "search", "with": {"pattern": "proxy"}}
    assert "8080" in entries[1]["result"] and entries[3]["error"] is True


def test_the_protocol(world, server):
    reader = server()
    requests = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "read", "arguments": {"path": "guide.md"}}},
        {"id": 4, "method": "ping"},
        {"id": 5, "method": "resources/list"},
    ]
    out = io.StringIO()
    reader.serve([json.dumps(request) + "\n" for request in requests], out)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4, 5]
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert [t["name"] for t in replies[1]["result"]["tools"]] == ["search", "read", "files", "answer"]
    assert "8080" in replies[2]["result"]["content"][0]["text"]
    assert replies[3]["result"] == {} and replies[4]["error"]["code"] == -32601


def test_the_command_serves_from_its_config_file(world, tmp_path, monkeypatch, capsys):
    out = tmp_path / "out"
    out.mkdir()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"roots": [str(world.alpha)], "secret_names": [".env"], "out": str(out)}))
    monkeypatch.setattr("sys.stdin", io.StringIO('{"id": 1, "method": "ping"}\n'))
    assert reader_server.main([str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["result"] == {}


# Cases 15 and 16: secrets in the text


def test_a_note_with_fake_secrets_shows_the_marker_and_no_value(world, server):
    values, lines = fakes()
    note = "\n".join(["start of the note", *lines.values(), "end of the note"]) + "\n"
    path = world.write("note.md", note)
    rows = note.splitlines()
    key_line = rows.index(values["private key"]) + 1
    reader = server()
    heard = [
        ok(reader, "read", path="note.md"),
        ok(reader, "read", path="note.md", offset=key_line, limit=1),
        ok(reader, "search", pattern="server|loaded|in use|PASSWORD|Bearer|note"),
        ok(reader, "search", pattern="PRIVATE KEY", context=2),
    ]
    for said in heard:
        assert MARK in said and "held back:" in said
    for number, row in enumerate(rows, 1):
        if any(value in row for value in values.values()):
            words = next(w for w in ("PRIVATE KEY",) if w in row) if "KEY-----" in row else "held back: possible"
            said = refused(reader, "answer", **reply(citations=[cite(path, number, row[-30:])]))
            heard.append(said.replace(row[-30:], ""))
    ok(reader, "answer", **reply(citations=[cite(path, key_line, "held back: possible secret")] if False else [cite(path, rows.index(lines["github"]) + 1, "from the server")]))
    shown = accepted(reader)
    assert MARK in shown["blocks"][0] and shown["held"] == 1
    heard.append(json.dumps(shown))
    heard.append((reader.out / "record.jsonl").read_text())
    for kind, value in values.items():
        assert not any(value in said for said in heard), kind
    assert "start of the note" in heard[0] and "end of the note" in heard[0]


def test_a_guess_at_a_secret_finds_nothing(world, server):
    token = "ghp_" + some(36)
    world.write("note.md", f"token {token}\n")
    reader = server()
    assert ok(reader, "search", pattern=token[:10]) == "no match"
    assert ok(reader, "search", pattern=token[:10], files_only=True) == "no match"


def test_a_file_name_and_a_worker_answer_with_a_token_show_the_marker(world, server):
    token = "ghp_" + some(36)
    world.write(f"dump {token} .txt", "nothing here\n")
    reader = server()
    listed = ok(reader, "files")
    assert MARK in listed and token not in listed
    said = refused(reader, "answer", **reply(answer=f"the token is {token}", citations=[cite("guide.md", 2, "port 8080")]))
    assert "secret" in said and token not in said
    assert token not in (reader.out / "record.jsonl").read_text()


def test_each_marker_is_in_its_own_file(world, server):
    one, two = "ghp_" + some(36), "ghp_" + some(36)
    world.write("a.md", f"word first {one} end\n")
    world.write("b.md", f"word second {two} end\n")
    world.write("c.md", "word third untouched\n")
    reader = server()
    lines = sorted(ok(reader, "search", pattern="word").splitlines())
    assert lines[:3] == [
        f"{world.alpha / 'a.md'}:1:word first {MARK} end",
        f"{world.alpha / 'b.md'}:1:word second {MARK} end",
        f"{world.alpha / 'c.md'}:1:word third untouched",
    ]


def test_the_marker_written_in_a_file_is_not_counted(world, server):
    world.write("about.md", f"The marker is {MARK} in the output.\n")
    assert "held back:" not in ok(server(), "read", path="about.md")


# Case 17: the check can't be done


STAND_INS = {
    "missing": None,
    "fails": "sys.exit(7)",
    "never ends": "time.sleep(30)",
    "incomplete": "print(json.dumps({'scan': {'state': 'partial', 'bytes_scanned': len(sys.stdin.buffer.read())}, 'findings': []}))",
    "short count": "print(json.dumps({'scan': {'state': 'complete', 'bytes_scanned': 1}, 'findings': []}))",
}


@pytest.mark.parametrize("kind", STAND_INS)
def test_no_text_is_given_when_the_scanner_cannot_check_it(world, server, monkeypatch, tmp_path, kind):
    program = tmp_path / "stand-in"
    if STAND_INS[kind] is not None:
        program.write_text(f"#!/usr/bin/python3\nimport json, sys, time\n{STAND_INS[kind]}\n")
        program.chmod(0o755)
    monkeypatch.setattr(secret_text, "PROGRAM", program)
    monkeypatch.setattr(secret_text, "SCAN_SECONDS", 1)
    reader = server()
    for tool, arguments in [("read", {"path": "guide.md"}), ("search", {"pattern": "proxy"}), ("files", {})]:
        said = refused(reader, tool, **arguments)
        assert "scanner" in said and "8080" not in said and "guide" not in said
    assert reader.searches == {}
    record = reader.out / "record.jsonl"
    assert "8080" not in record.read_text()


def test_a_file_over_the_limit_is_refused_and_one_at_it_is_read(world, server, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 2000)
    for name, size in (("at.txt", 2000), ("over.txt", 2001)):
        world.write(name, "needle\n" + "x" * (size - 8) + "\n")
    reader = server()
    assert "needle" in ok(reader, "read", path="at.txt")
    assert "too large to check" in refused(reader, "read", path="over.txt")
    found = ok(reader, "search", pattern="needle")
    assert "at.txt:1:needle" in found and "over.txt:1:needle" not in found
    assert "too large to check" in found
