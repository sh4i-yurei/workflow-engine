"""The reading server: what a worker can reach through search, read, files and answer.

The server is built in this process, with the real secret scanner.
"""

import inspect
import io
import json
import os
import runpy
import shutil
import signal
import subprocess
import tracemalloc

import pytest

from reader_world import MARK, World, fakes, some
from test_secret_text import archive, real_scanner  # noqa: F401  (fixtures)
from tools import gatherer, reader_server, secret_text

NAMES = None


def names():
    """The secret names of the committed read policy."""
    from tools import gatherer

    return gatherer.load_reads(*gatherer.committed_head())["secret_names"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


@pytest.fixture
def real(world, real_scanner):  # noqa: F811
    """The real secret scanner, for the cases about what it finds."""
    shutil.copy(real_scanner, world.scanner)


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
    ok(reader, "answer", **reply(citations=[cite(world.alpha / "guide.md", 1, "proxy listens on port 8080")]))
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
    assert "skips .git and node_modules" in reader_server.TOOLS[0]["description"]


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
    assert [sorted(entry) for entry in entries] == [["call"], ["error", "result", "with"]] * 2
    assert entries[0] == {"call": "search"} and entries[1]["with"] == {"pattern": "proxy"}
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


@pytest.mark.usefixtures("real")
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
        ok(reader, "search", pattern="of the note", context=40),
    ]
    for said in heard:
        assert MARK in said and "held back:" in said
    secret_lines = [
        {"path": str(path), "line": number, "contains": "held back: possible secret"}
        for number, row in enumerate(rows, 1)
        if any(value in row for value in values.values())
    ]
    ok(reader, "answer", **reply(citations=secret_lines))
    shown = accepted(reader)
    assert all(MARK in block for block in shown["blocks"])
    assert shown["held"] == len(secret_lines) == 6
    heard.append(json.dumps(shown))
    heard.append((reader.out / "record.jsonl").read_text())
    for kind, value in values.items():
        assert not any(value in said for said in heard), kind
    assert "start of the note" in heard[0] and "end of the note" in heard[0]


@pytest.mark.usefixtures("real")
def test_a_guess_at_a_secret_finds_nothing(world, server):
    token = "ghp_" + some(36)
    world.write("note.md", f"token {token}\n")
    reader = server()
    assert ok(reader, "search", pattern=token[:10]) == "no match"
    assert ok(reader, "search", pattern=token[:10], files_only=True) == "no match"


@pytest.mark.usefixtures("real")
def test_a_file_name_and_a_worker_answer_with_a_token_show_the_marker(world, server):
    token = "ghp_" + some(36)
    world.write(f"dump {token} .txt", "nothing here\n")
    reader = server()
    listed = ok(reader, "files")
    assert MARK in listed and token not in listed
    said = refused(reader, "answer", **reply(answer=f"the token is {token}", citations=[cite("guide.md", 2, "port 8080")]))
    assert "secret" in said and token not in said
    assert token not in (reader.out / "record.jsonl").read_text()


@pytest.mark.usefixtures("real")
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
    assert "possible secret(s)" not in ok(server(), "read", path="about.md")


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


def test_a_folder_is_not_read_as_a_file(world, server):
    world.write("sub/a.md", "x\n")
    assert "not a regular file" in refused(server(), "read", path="sub")


def test_a_search_says_when_a_file_could_not_be_read_and_does_not_count(world, server):
    closed = world.write("closed.md", "needle\n")
    closed.chmod(0)
    reader = server()
    assert "some files couldn't be read" in ok(reader, "search", pattern="needle")
    assert reader.searches == {}


def test_a_search_that_runs_out_of_time_between_files_does_not_count(world, server, monkeypatch):
    clock = iter([0.0, 0.0, 0.0])
    monkeypatch.setattr(reader_server.time, "monotonic", lambda: next(clock, 1000.0))
    reader = server()
    assert "stopped" in refused(reader, "search", pattern="proxy")
    assert reader.searches == {}


def test_a_batch_of_only_large_files_is_named_and_not_searched(world, server, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 2000)
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", 1)
    world.write("big.txt", "needle " * 400 + "\n")
    found = ok(server(), "search", pattern="needle")
    assert found == f"{world.alpha / 'big.txt'}: too large to check for secrets, not searched"


def test_a_result_too_large_to_check_is_not_given(world, server, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 10)
    said = refused(server(), "files")
    assert "too large to check" in said and "guide" not in said


def test_the_script_runs_as_a_program(world, tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"roots": [str(world.alpha / "guide.md")], "secret_names": [], "out": str(tmp_path)}))
    monkeypatch.setattr("sys.argv", ["reader_server.py", str(config)])
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(reader_server.__file__), run_name="__main__")
    assert raised.value.code == 0


# A search that stops before the last matching file says so, and doesn't count


@pytest.fixture
def two_roots(world, server, tmp_path, monkeypatch):
    """A reader over two roots, looking at one file at a time, so that the second is only
    reached when the first leaves room."""
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", 1)
    one, two = tmp_path / "one", tmp_path / "two"
    log = world.write("1.log", "needle\n" * 20, folder=one)
    note = world.write("2.md", "needle is 90\n", folder=two)
    return server(one, two), log, note


def test_names_only_are_measured_as_names_so_no_file_is_lost(two_roots, monkeypatch):
    reader, log, note = two_roots
    monkeypatch.setattr(reader_server, "CAP", len(f"{log}\n{note}"))
    assert ok(reader, "search", pattern="needle", files_only=True) == f"{log}\n{note}"
    assert list(reader.searches) == ["needle"]


@pytest.mark.parametrize("files_only", [True, False])
def test_a_search_that_leaves_a_file_unexamined_says_so_and_does_not_count(
    two_roots, monkeypatch, files_only
):
    reader, _, note = two_roots
    monkeypatch.setattr(reader_server, "CAP", 10)
    said = ok(reader, "search", pattern="needle", files_only=files_only)
    assert str(note) not in said
    assert "not every matching file was looked at" in said
    assert reader.searches == {}


def test_lines_that_just_fit_do_not_end_a_search_in_silence(two_roots, monkeypatch):
    reader, log, note = two_roots
    first = "\n".join(f"{log}:{number}:needle" for number in range(1, 21))
    monkeypatch.setattr(reader_server, "CAP", len(first) + 5)
    said = ok(reader, "search", pattern="needle")
    assert str(note) in said or "[cut:" in said


def test_a_file_whose_name_is_not_utf_8_is_found_read_and_cited_by_the_name_shown(world, server):
    (world.alpha / os.fsdecode(b"bad-\xff.md")).write_text("needle here\n")
    reader = server()
    name = f"{world.alpha}/bad-\\xff.md"
    assert ok(reader, "search", pattern="needle") == f"{name}:1:needle here"
    assert ok(reader, "search", pattern="needle", files_only=True) == name
    assert name in ok(reader, "files")
    assert ok(reader, "read", path=name) == f"{name}, lines 1-1 of 1\n1\tneedle here"
    ok(reader, "answer", **reply(citations=[cite(name, 1, "needle here")]))
    assert accepted(reader)["blocks"] == [f"{name}:1\nneedle here"]
    assert accepted(reader)["files"] == [name]


def test_names_only_still_say_which_file_was_too_large_to_search(world, server, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 2000)
    world.write("big.txt", "needle " * 400 + "\n")
    said = ok(server(), "search", pattern="needle", files_only=True)
    assert said == f"{world.alpha / 'big.txt'}: too large to check for secrets, not searched"


@pytest.mark.parametrize("ending", [b"\n", b"\r\n"], ids=["LF", "CRLF"])
def test_a_bare_carriage_return_in_a_matching_line_does_not_fail_the_search(world, server, ending):
    log = world.alpha / "run.log"
    log.write_bytes(ending.join([b"error: fetch 10%\rfetch 100%", b"then", b"error: done", b""]))
    note = world.write("notes.md", "error: the port is taken\n")
    reader = server()
    said = ok(reader, "search", pattern="error")
    end = "\r" if ending == b"\r\n" else ""
    assert f"{log}:1:error: fetch 10%\rfetch 100%{end}\n" in said
    assert f"{log}:3:error: done{end}" in said and f"{note}:1:error: the port is taken" in said
    assert list(reader.searches) == ["error"]
    assert ok(reader, "read", path=str(log), offset=3, limit=1).endswith(f"\n3\terror: done{end}")
    ok(reader, "answer", **reply(citations=[cite(log, 3, "error: done")]))
    assert accepted(reader)["blocks"] == [f"{log}:3\nerror: done{end}"]


# What a worker sees, line by line


def test_the_protocol_replies_in_full(world, server):
    reader = server()
    requests = [
        {"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"id": 2, "method": "tools/call", "params": {"name": "files"}},
        {"id": 3, "method": "resources/list"},
    ]
    out = io.StringIO()
    reader.serve([json.dumps(request) + "\n" for request in requests], out)
    start, listed, unknown = (json.loads(line) for line in out.getvalue().splitlines())
    assert start == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "reader", "version": "1"},
        },
    }
    size = (world.alpha / "guide.md").stat().st_size
    assert listed == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {
            "content": [{"type": "text", "text": f"{world.alpha / 'guide.md'}\t{size}"}],
            "isError": False,
        },
    }
    assert unknown == {"jsonrpc": "2.0", "id": 3, "error": {"code": -32601, "message": "no such method"}}


def test_each_tool_is_advertised_as_it_can_be_called(world, server):
    reader = server()
    out = io.StringIO()
    reader.serve([json.dumps({"id": 1, "method": "tools/list"}) + "\n"], out)
    listed = json.loads(out.getvalue())["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["search", "read", "files", "answer"]
    for tool in listed:
        parameters = inspect.signature(getattr(reader, tool["name"])).parameters.values()
        schema = tool["inputSchema"]
        assert schema["type"] == "object"
        assert list(schema["properties"]) == [p.name for p in parameters], tool["name"]
        assert schema["required"] == [p.name for p in parameters if p.default is p.empty]


@pytest.mark.parametrize(
    "arguments",
    [
        {"found": "yes"},
        {"answer": "  "},
        {"answer": 8080},
        {"found": True, "answer": None},
    ],
)
def test_one_wrong_part_is_enough_to_refuse_an_answer(world, server, arguments):
    reader = server()
    cited = [cite(world.alpha / "guide.md", 2, "listens on port 8080")]
    said = refused(reader, "answer", **{**reply(citations=cited), **arguments})
    assert "found as true or false" in said and accepted(reader) is None


def test_the_reason_for_a_refused_answer_is_given(world, server):
    reader = server()
    cited = [cite(world.alpha / "guide.md", 2, "listens on port 8080")]
    assert "cite the lines" in refused(reader, "answer", **reply(citations=[]))
    ok(reader, "answer", **reply(citations=cited))
    assert "already accepted" in refused(reader, "answer", **reply(citations=cited))


def test_not_found_needs_no_citations_argument(world, server):
    reader = server()
    for pattern in ("zebra", "giraffe", "okapi"):
        ok(reader, "search", pattern=pattern)
    ok(reader, "answer", found=False, answer="No file says.")
    assert accepted(reader)["blocks"] == []


def test_words_that_differ_only_by_a_blank_are_one_search(world, server):
    reader = server()
    for pattern in ("no such", "nosuch", "NOSU CH"):
        ok(reader, "search", pattern=pattern)
    refused(reader, "answer", found=False, answer="No file says.")


def test_a_cited_file_with_a_blank_and_a_colon_in_its_name(world, server):
    path = world.write("a note: two.md", "first\nthe cited words here\n")
    reader = server()
    ok(reader, "answer", **reply(citations=[cite(path, 1, "the cited words")]))
    assert accepted(reader)["blocks"] == [f"{path}:2 (cited as line 1)\nthe cited words here"]
    assert accepted(reader)["held"] == 0


@pytest.mark.parametrize("tool", ["search", "files"])
def test_a_secret_named_file_is_refused_as_the_place_to_look(world, server, tool):
    world.write(".env", "needle\n")
    arguments = {"pattern": "needle"} if tool == "search" else {}
    assert "may hold a secret" in refused(server(), tool, path=".env", **arguments)


@pytest.mark.parametrize("tool", ["search", "files"])
def test_a_folder_is_looked_in_whatever_its_name(world, server, tool):
    inside_ = world.write("credentials/how-to.md", "needle\n")
    arguments = {"pattern": "needle"} if tool == "search" else {}
    assert str(inside_) in ok(server(), tool, path="credentials", **arguments)


def test_files_lists_each_file_with_its_size(world, server, monkeypatch):
    one = world.write("sub/one.txt", "12345\n")
    two = world.write("sub/two.txt", "1\n")
    reader = server()
    assert ok(reader, "files", path="sub") == f"{one}\t6\n{two}\t2"
    assert ok(reader, "files", name="nothing") == "no file"
    monkeypatch.setattr(reader_server, "CAP", len(f"{one}\t6\n"))
    assert ok(reader, "files", path="sub") == f"{one}\t6\n[cut: give a narrower path or name]"


def test_a_cut_keeps_whole_lines_or_the_start_of_a_long_one(world, server, monkeypatch):
    path = world.write("rows.txt", "aaaa\nbbbb\ncccc\n")
    long = world.write("long.txt", "x" * 100 + "\n")
    reader = server()
    assert ok(reader, "read", path=str(path), limit=2) == f"{path}, lines 1-2 of 3\n1\taaaa\n2\tbbbb"
    monkeypatch.setattr(reader_server, "CAP", 15)
    note = "[cut: read on with offset]"
    assert ok(reader, "read", path=str(path)) == f"{path}, lines 1-3 of 3\n1\taaaa\n2\tbbbb\n{note}"
    assert ok(reader, "read", path=str(long)) == f"{long}, lines 1-1 of 1\n1\t{'x' * 13}\n{note}"


def test_a_read_shows_400_lines_unless_asked_for_more(world, server):
    path = world.write("many.txt", "row\n" * 402)
    assert f"{path}, lines 1-400 of 402\n" in ok(server(), "read", path=str(path))


def test_an_empty_file_has_no_lines(world, server):
    path = world.write("empty.txt", "")
    assert ok(server(), "read", path=str(path)) == f"{path}, lines 1-0 of 0\n"


def test_a_bad_pattern_is_refused_with_greps_reason(world, server):
    said = refused(server(), "search", pattern="(")
    assert said.startswith("bad pattern: ") and "(" in said.removeprefix("bad pattern: ")


def test_a_pattern_that_starts_with_a_dash_is_a_pattern(world, server):
    path = world.write("flags.md", "use -rf with care\n")
    assert ok(server(), "search", pattern="-rf") == f"{path}:1:use -rf with care"


def test_context_stops_at_ten_lines_and_at_the_first(world, server):
    path = world.write("tall.txt", "needle\n" + "".join(f"row {n}\n" for n in range(2, 30)))
    rows = ok(server(), "search", pattern="^needle$", context=11).splitlines()
    assert rows[0] == f"{path}:1:needle" and rows[-1] == f"{path}-11-row 11" and len(rows) == 11


def test_a_byte_that_is_not_utf_8_does_not_hide_a_file(world, server, monkeypatch):
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    path = world.alpha / "latin.txt"
    path.write_bytes(b"caf\xe9 needle\n")
    reader = server()
    assert ok(reader, "search", pattern="needle") == f"{path}:1:caf\ufffd needle"
    assert ok(reader, "read", path=str(path)).endswith("1\tcaf\ufffd needle")


def test_a_line_with_a_nul_far_into_a_file_is_shown_whole(world, server):
    path = world.alpha / "late.txt"
    path.write_bytes(b"needle first\n" + b"row\n" * 40_000 + b"needle \0 tail\n")
    said = ok(server(), "search", pattern="needle")
    assert said == f"{path}:1:needle first\n{path}:40002:needle \0 tail"


def test_a_file_too_large_to_search_does_not_hide_the_one_after_it(world, server, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 2000)
    big = world.write("a-big.txt", "needle " * 400 + "\n")
    small = world.write("b-small.txt", "needle\n")
    said = ok(server(big, small), "search", pattern="needle")
    assert f"{small}:1:needle" in said and f"{big}: too large" in said


@pytest.mark.parametrize(
    ("short_by", "left"), [(0, False), (1, True)], ids=["just fits", "one over"]
)
def test_a_search_stops_exactly_when_its_rows_no_longer_fit(world, server, tmp_path, monkeypatch, short_by, left):
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", 1)
    notes = [world.write(f"{n}.md", "needle\n", folder=tmp_path / str(n)) for n in (1, 2, 3)]
    reader = server(*(note.parent for note in notes))
    monkeypatch.setattr(reader_server, "CAP", len(f"{notes[0]}\n{notes[1]}") - short_by)
    said = ok(reader, "search", pattern="needle", files_only=True)
    assert ("not every matching file was looked at" in said) == left


def test_a_search_stops_at_the_first_file_that_is_already_too_long(world, server, tmp_path, monkeypatch):
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", 1)
    notes = [world.write(f"{n}.md", "needle\n", folder=tmp_path / str(n)) for n in (1, 2)]
    reader = server(*(note.parent for note in notes))
    monkeypatch.setattr(reader_server, "CAP", len(str(notes[0])) - 1)
    said = ok(reader, "search", pattern="needle", files_only=True)
    assert "not every matching file was looked at" in said
    assert "\n[not every matching file" in said


def test_a_batch_is_full_only_when_its_files_reach_its_size(world, server, tmp_path, monkeypatch):
    notes = [world.write(f"{n}.md", "needle\n", folder=tmp_path / str(n)) for n in (1, 2)]
    reader = server(*(note.parent for note in notes))
    # The first file is one byte short of a batch, so both are looked at together.
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", notes[0].stat().st_size + 1)
    monkeypatch.setattr(reader_server, "CAP", len(str(notes[0])) - 1)
    said = ok(reader, "search", pattern="needle", files_only=True)
    assert "not every matching file was looked at" not in said


def test_a_search_reads_bytes_as_they_are_whatever_the_callers_locale(world, server, monkeypatch):
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    note = world.write("latin.md", "")
    note.write_bytes(b"caf\xe9 needle\n")
    assert f"{note}:1:" in ok(server(), "search", pattern="caf.* needle")


def test_a_cut_search_says_how_to_narrow_it(world, server, monkeypatch):
    world.write("many.txt", "needle\n" * 100)
    monkeypatch.setattr(reader_server, "CAP", 200)
    assert ok(server(), "search", pattern="needle").endswith("\n[cut: narrow the pattern or the path]")


@pytest.mark.usefixtures("real")
def test_the_count_of_what_was_held_back_is_of_the_lines_shown(world, server):
    one = world.write("a.md", f"token ghp_{some(36)}\ntoken ghp_{some(36)}\nlast line\n")
    two = world.write("b.md", f"token ghp_{some(36)}\n")
    reader = server()
    note = "\n[held back: {} possible secret(s) in this result]"
    assert ok(reader, "search", pattern="^token").endswith(note.format(3))
    assert ok(reader, "search", pattern="^token", path=str(one)).endswith(note.format(2))
    assert ok(reader, "read", path=str(one), offset=1, limit=1).endswith(note.format(1))
    for offset in (3,):
        assert "possible secret(s)" not in ok(reader, "read", path=str(one), offset=offset, limit=1)
    world.write(f"name ghp_{some(36)} .txt", "x\n")
    assert ok(reader, "files").endswith(note.format(1))
    assert two.name in ok(reader, "files")


def test_an_unknown_tool_is_recorded_without_its_name(world, server):
    reader = server()
    refused(reader, "shell-of-my-own")
    first = json.loads((reader.out / "record.jsonl").read_text().splitlines()[0])
    assert first == {"call": "?"}


def test_a_check_that_fails_inside_a_tool_gives_its_reason(world, server, monkeypatch):
    def broken(paths):
        raise secret_text.Unchecked("the check broke here")

    reader = server()
    monkeypatch.setattr(reader, "checked", broken)
    assert "the check broke here" in refused(reader, "read", path="guide.md")


def test_an_error_names_its_kind_and_keeps_to_text(world, server):
    reader = server()
    assert refused(reader, "read", nothing="x").startswith("TypeError: ")
    assert "outside the folders" in refused(reader, "read", path="/nowhere-\udcff")


def test_a_result_too_large_to_check_is_a_refusal(world, server, monkeypatch):
    monkeypatch.setattr(secret_text, "MAX_BYTES", 10)
    assert refused(server(), "files").startswith("refused: ")


@pytest.mark.parametrize("root", ["folder", "file"])
def test_the_command_starts_in_the_first_root(world, tmp_path, monkeypatch, capsys, root):
    out = tmp_path / "out"
    out.mkdir()
    config = tmp_path / "config.json"
    first = world.alpha if root == "folder" else world.alpha / "guide.md"
    config.write_text(json.dumps({"roots": [str(first)], "secret_names": [".env"], "out": str(out)}))
    request = {"id": 1, "method": "tools/call", "params": {"name": "read", "arguments": {"path": "guide.md"}}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(request) + "\n"))
    monkeypatch.chdir(tmp_path)
    assert reader_server.main([str(config)]) == 0
    assert "8080" in json.loads(capsys.readouterr().out)["result"]["content"][0]["text"]


@pytest.mark.usefixtures("real")
def test_a_first_row_with_a_nul_of_its_own_is_shown_whole(world, server):
    # The first line matches only by what is held back, so the first row shown is the later one.
    path = world.alpha / "late.txt"
    path.write_bytes(f"ghp_{some(36)}\n".encode() + b"row\n" * 40_000 + b"tail \0 end\n")
    assert ok(server(), "search", pattern="ghp_|tail") == f"{path}:40002:tail \0 end"
    assert ok(server(), "search", pattern="ghp_|tail", files_only=True) == str(path)


# Boundaries a change can move without any other case noticing


def logs(world, tmp_path, *sizes):
    """One root for each size, each holding a file of that many bytes that says needle."""
    made = []
    for number, size in enumerate(sizes, 1):
        made.append(world.write("x.log", "needle\n" + "y" * (size - 8) + "\n", folder=tmp_path / str(number)))
        assert made[-1].stat().st_size == size
    return made


def test_small_files_add_up_to_a_batch_so_a_full_search_stops(world, server, tmp_path, monkeypatch):
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", 150)
    reader = server(*(log.parent for log in logs(world, tmp_path, 98, 98, 98)))
    monkeypatch.setattr(reader_server, "CAP", 10)
    said = ok(reader, "search", pattern="needle", files_only=True)
    assert "not every matching file was looked at" in said
    assert reader.searches == {}


def test_a_file_of_exactly_one_batch_is_looked_at_on_its_own(world, server, tmp_path, monkeypatch):
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", 100)
    reader = server(*(log.parent for log in logs(world, tmp_path, 100, 100)))
    monkeypatch.setattr(reader_server, "CAP", 10)
    assert "not every matching file was looked at" in ok(reader, "search", pattern="needle", files_only=True)


def test_each_batch_is_measured_from_nothing(world, server, tmp_path, monkeypatch):
    monkeypatch.setattr(reader_server, "SEARCH_BATCH", 99)
    made = logs(world, tmp_path, 100, 98, 98)
    reader = server(*(log.parent for log in made))
    # The first file's name fits, so the second batch is taken: the last two files together.
    monkeypatch.setattr(reader_server, "CAP", len(str(made[0])))
    said = ok(reader, "search", pattern="needle", files_only=True)
    assert "not every matching file" not in said and list(reader.searches) == ["needle"]


def test_a_listing_past_the_time_limit_is_refused(world, server, monkeypatch):
    monkeypatch.setattr(reader_server, "SEARCH_SECONDS", 0.000001)
    assert refused(server(), "files").startswith("TimeoutExpired: ")


@pytest.mark.parametrize(("short_by", "is_error"), [(0, False), (1, True)])
def test_an_answer_of_exactly_the_size_limit_is_accepted(world, server, monkeypatch, short_by, is_error):
    reader = server()
    block = f"{world.alpha / 'guide.md'}:2\nThe proxy listens on port 8080 by default."
    monkeypatch.setattr(reader_server.gatherer, "RESOLUTION_LIMIT", len(f"It is 8080.\n\n{block}") - short_by)
    cited = [cite(world.alpha / "guide.md", 2, "listens on port 8080")]
    assert reader.call("answer", reply(citations=cited))[1] == is_error


def test_the_reason_for_a_bad_pattern_is_cut_to_300_characters(world, server, monkeypatch):
    def long_reason(args, deadline):
        return subprocess.CompletedProcess(args, 2, "", "z" * 1000)

    monkeypatch.setattr(reader_server, "grep", long_reason)
    assert refused(server(), "search", pattern="x") == "bad pattern: " + "z" * 300


def test_a_folder_with_a_secrets_name_is_refused_as_a_secret_when_read(world, server):
    world.write("credentials/how-to.md", "x\n")
    assert "may hold a secret" in refused(server(), "read", path="credentials")


# A search that found nothing really looked (context-on-demand slice 09, s1 to s6)

HINT = "; use [0-9], [[:space:]] or ignore_case"
# Our own refusal of a backslash before a letter, which doesn't rest on what grep says.
LETTER = (
    "bad pattern: after a backslash outside [ ] only w, W, s, S, b and B are letters grep is "
    "sure to know, so \\d may be searched as a d; write [0-9] for a digit and [[:space:]] for a blank"
)
NO_FILE = "no file matches the filter"


def test_s1_a_leading_ignore_case_flag_ignores_case(world, server):
    path = world.write("shout.md", "the DECISION stands\n")
    reader = server()
    assert ok(reader, "search", pattern="(?i)decision") == f"{path}:1:the DECISION stands"
    assert list(reader.searches.values()) == ["decision"]


@pytest.mark.parametrize("pattern", ["(?<=a)b", "a(?i)b"])
def test_s2_a_pattern_grep_warns_about_is_refused_with_its_words(world, server, pattern):
    reader = server()
    said = refused(reader, "search", pattern=pattern)
    assert said.startswith("bad pattern: ") and "? at start of expression" in said and said.endswith(HINT)
    assert reader.searches == {}


def test_s2_a_backslash_and_d_is_refused_with_our_words(world, server):
    reader = server()
    assert refused(reader, "search", pattern=r"\d+") == LETTER
    assert reader.searches == {}


@pytest.mark.parametrize("glob", ["*.{md,yaml}", "{one,two}.{md,yaml}", "*.{md,{yaml,yml}}"])
def test_s3_a_filter_with_braces_looks_in_each_choice(world, server, glob):
    world.write("set/one.md", "zebra\n")
    world.write("set/two.yaml", "zebra\n")
    world.write("set/three.py", "zebra\n")
    said = ok(server(), "search", pattern="zebra", path=str(world.alpha / "set"), glob=glob)
    assert sorted(said.split("\n")) == [
        f"{world.alpha / 'set/one.md'}:1:zebra",
        f"{world.alpha / 'set/two.yaml'}:1:zebra",
    ]


def test_s3_braces_with_one_choice_are_part_of_the_name(world, server):
    path = world.write("{draft}.md", "zebra\n")
    assert ok(server(), "search", pattern="zebra", glob="{draft}.md") == f"{path}:1:zebra"


@pytest.mark.parametrize("glob", ["*.nothing", "*.{nothing,nowhere}"])
def test_s4_a_filter_that_no_file_matches_is_said(world, server, glob):
    reader = server()
    assert ok(reader, "search", pattern="proxy", glob=glob) == NO_FILE
    assert reader.searches == {}


def test_s4_a_filter_that_matches_files_without_the_words_finds_no_match(world, server):
    assert ok(server(), "search", pattern="zebra", glob="*.md") == "no match"


def test_s5_not_found_is_not_accepted_when_one_of_three_searches_was_refused(world, server):
    reader = server()
    for pattern in ("zebra", "giraffe", r"\d+"):
        reader.call("search", {"pattern": pattern})
    said = refused(reader, "answer", **reply(found=False, answer="No file says."))
    assert "2 different" in said


@pytest.mark.parametrize("pattern", ["[0-9]+", r"a\.b", r"\bword\b", r"\w+"])
def test_s6_the_patterns_grep_knows_work_as_before(world, server, pattern):
    path = world.write("line.md", "a.b word 42\n")
    reader = server()
    assert f"{path}:1:a.b word 42" in ok(reader, "search", pattern=pattern).split("\n")
    assert len(reader.searches) == 1


def test_the_search_tool_says_which_patterns_work():
    [search] = [tool for tool in reader_server.TOOLS if tool["name"] == "search"]
    for words in ("[0-9]", "[[:space:]]", "(?i)", "{md,yaml}"):
        assert words in search["description"]


def test_the_words_of_a_long_warning_are_cut_to_300_characters(world, server, monkeypatch):
    def long_warning(args, deadline):
        return subprocess.CompletedProcess(args, 1, "", "z" * 1000)

    monkeypatch.setattr(reader_server, "grep", long_warning)
    assert refused(server(), "search", pattern="x") == "bad pattern: " + "z" * 300 + HINT


def test_without_a_filter_a_folder_with_nothing_in_it_has_no_match(world, server):
    (world.alpha / "bare").mkdir()
    assert ok(server(), "search", pattern="zebra", path=str(world.alpha / "bare")) == "no match"


# A backslash inside square brackets, and a filter of many choices (s7 to s9)


@pytest.mark.parametrize("pattern", [r"[\w.-]+", r"[^\d]x", r"[\s]", r"[]\d]", r"[[:alpha:]\w]", r"a\\[\d]", r"[\W]"])
def test_s7_a_letter_or_digit_after_a_backslash_in_brackets_is_refused(world, server, pattern):
    reader = server()
    said = refused(reader, "search", pattern=pattern)
    assert said.startswith("bad pattern: ")
    for words in ("[[:alnum:]_.-]", "[0-9]", "[[:space:]]"):
        assert words in said
    assert reader.searches == {}


@pytest.mark.parametrize(("pattern", "line"), [(r"[\]x]", r"back\x] here"), (r"[[:space:]\.]z", "dot .z here")])
def test_s8_another_backslash_in_brackets_is_searched_as_written(world, server, pattern, line):
    path = world.write("slash.md", line + "\n")
    reader = server()
    assert ok(reader, "search", pattern=pattern) == f"{path}:1:{line}"
    assert len(reader.searches) == 1


def test_s8_an_escaped_bracket_opens_no_brackets_so_the_letter_after_it_is_refused(world, server):
    assert refused(server(), "search", pattern=r"a\[\d") == LETTER


TOO_MANY = "too many choices in the filter"


@pytest.mark.parametrize(
    "glob",
    ["{a,b}" * 7, "{a,b}" * 16, "*.{" + ",".join(map(str, range(65))) + "}"],
    ids=["128", "65536", "65 in one"],
)
def test_s9_a_filter_that_opens_up_into_more_than_64_is_refused_at_once(world, server, glob):
    reader = server()
    assert refused(reader, "search", pattern="proxy", glob=glob) == TOO_MANY
    assert reader.searches == {}


def test_s9_a_filter_of_too_many_choices_is_refused_before_it_is_opened_up():
    # 65536 names opened up would take several megabytes.
    tracemalloc.start()
    try:
        with pytest.raises(gatherer.Refused, match=TOO_MANY):
            reader_server.choices("{a,b}" * 16)
        assert tracemalloc.get_traced_memory()[1] < 200_000
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    "glob",
    ["*.{md,md}", "{g,g}{u,u}{i,i}{d,d}{e,e}{.,.}md", "{" + ",".join(["guide.md"] * 64) + "}"],
    ids=["2", "64 from six groups", "64 in one"],
)
def test_s9_a_filter_of_up_to_64_choices_is_searched(world, server, glob):
    assert "guide.md:2:" in ok(server(), "search", pattern="proxy", glob=glob)


# A backslash before a letter, whatever grep says about it (s10 and s11)


@pytest.mark.parametrize("grep_warns", [True, False], ids=["with grep's warnings", "with none"])
@pytest.mark.parametrize("pattern", [r"\d+", r"\D", r"a\[\d", r"\z", r"\X", r"x\\\d"])
def test_s10_an_unknown_letter_after_a_backslash_is_refused_before_grep_is_asked(
    world, server, monkeypatch, pattern, grep_warns
):
    asked = []
    real_grep = reader_server.grep

    def stand_in(args, deadline):
        asked.append(args)
        done = real_grep(args, deadline)
        if not grep_warns:
            done.stderr = ""
        return done

    monkeypatch.setattr(reader_server, "grep", stand_in)
    reader = server()
    assert refused(reader, "search", pattern=pattern) == LETTER
    assert reader.searches == {} and asked == []


@pytest.mark.parametrize(
    ("pattern", "line"),
    [
        (r"\w+", "word"),
        (r"\W", "a b"),
        (r"\sx", "a x"),
        (r"\S", "word"),
        (r"\bword\b", "a word here"),
        (r"\Bx", "ax"),
        (r"(a)\1", "baa"),
        (r"a\.b", "a.b"),
        (r"a\\d", r"a\d"),
    ],
)
def test_s11_the_escapes_grep_documents_are_searched(world, server, pattern, line):
    path = world.write("set/line.md", line + "\n")
    reader = server()
    assert ok(reader, "search", pattern=pattern, path=str(path)) == f"{path}:1:{line}"
