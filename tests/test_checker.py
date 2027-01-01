"""Queue and model behavior of the local claim checker."""

import json
import os
import runpy
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tools import checker
from test_gatherer import (  # noqa: F401 - sandbox is a fixture
    ROOT,
    global_case,
    global_project,
    global_reads,
    head,
    launch_in,
    sandbox,
)


SYSTEM = {
    kind: f"You check whether a {kind} supports a claim. Reply with one word: yes if the {kind} supports the claim, no if it does not."
    for kind in ("log", "page")
}
CAUTION = (
    "A flag means the checker found the source does not support the claim: read that part of the source again before acting on it. "
    "No flag does not mean the claim is true."
)
OPENED = None


def record_open(event, args):
    if OPENED is not None and event == "open":
        OPENED.append(str(args[0]))


# An audit hook can't be removed, so one is added for the module and records only
# while a test sets OPENED to a list.
sys.addaudithook(record_open)


class Model:
    """A chat endpoint that records each request and gives scripted answers.

    An answer is the reply's text, a (status, headers, body) tuple, or raw bytes sent
    as the whole 200 response. With none left it answers yes.
    """

    def __init__(self):
        self.requests = []
        self.headers = []
        self.answers = []
        self.pause = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_POST(self):
                assert self.path == "/v1/chat/completions"
                owner.headers.append(self.headers)
                owner.requests.append(
                    json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                )
                if owner.pause is not None:
                    owner.pause.wait(timeout=10)
                answer = owner.answers.pop(0) if owner.answers else "yes"
                if isinstance(answer, tuple):
                    status, headers, body = answer
                    data = json.dumps(body).encode()
                elif isinstance(answer, bytes):
                    status, headers, data = 200, {}, answer
                else:
                    status, headers = 200, {}
                    data = json.dumps(
                        {"choices": [{"message": {"content": answer}}]}
                    ).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(
            target=self.server.serve_forever, args=(0.01,), daemon=True
        )
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


SEAT = "checker@rig-x"


def options(args, known):
    """The options in a rig command, refusing what the real command line refuses.

    `known` maps each option to whether it takes a value.
    """
    found = {}
    items = iter(args)
    for item in items:
        if not isinstance(item, str):
            raise TypeError(f"expected str, not {type(item).__name__}")
        if not item.startswith("--"):
            raise checker.gatherer.GathererError("too many arguments")
        if item not in known:
            raise checker.gatherer.GathererError(f"unknown option '{item}'")
        found[item] = next(items) if known[item] else True
    return found


class Rig:
    """The queue commands as rig 0.8.3 answers them, over rows held in memory.

    `list` gives every active row of the rig unless it is narrowed, and never a body.
    `show` cuts a long body short unless it is asked for the full row.
    """

    def __init__(self, rows):
        self.rows = {row["qitemId"]: row for row in rows}
        self.calls = []
        self.close_changes = set()
        self.unclaimable = {}
        self.close_errors = {}

    def list(self, args):
        found = options(args, {"--owned": False, "--state": True, "--json": False})
        states = found.get("--state", "pending,in-progress,blocked").split(",")
        return [
            {name: value for name, value in row.items() if name != "body"}
            for row in self.rows.values()
            if row["state"] in states
            and ("--owned" not in found or row["destinationSession"] == SEAT)
        ]

    def call(self, *args):
        self.calls.append(args)
        if args[:2] == ("queue", "list"):
            return self.list(args[2:])
        row = self.rows[args[2]]
        if args[:2] == ("queue", "claim"):
            options(args[3:], {"--json": False})
            if row["qitemId"] in self.unclaimable:
                raise checker.gatherer.GathererError(self.unclaimable[row["qitemId"]])
            assert row["state"] == "pending"
            row["state"] = "in-progress"
            return row.copy()
        if args[:2] == ("queue", "show"):
            shown = row.copy()
            if "--full" not in options(args[3:], {"--full": False, "--json": False}):
                shown["body"] = f"{row['body'][:200]} [cut short]"
            return shown
        if args[:2] == ("queue", "update"):
            if row["qitemId"] in self.close_changes:
                row["state"] = "done"
                raise checker.gatherer.GathererError("qitem_state_changed")
            if row["qitemId"] in self.close_errors:
                raise checker.gatherer.GathererError(self.close_errors[row["qitemId"]])
            assert row["state"] == "in-progress"
            assert args[3:-1] == (
                "--state",
                "done",
                "--closure-reason",
                "no-follow-on",
                "--expect-state",
                "in-progress",
            )
            row["state"] = "done"
            row["resolution"] = next(
                a[13:] for a in args if a.startswith("--resolution=")
            )
            return row.copy()
        raise AssertionError(args)


def row(name, body, state="pending", created="2026-12-23T00:00:00Z", tags=()):
    return {
        "qitemId": name,
        "state": state,
        "tsCreated": created,
        "body": body,
        "tags": list(tags),
        "sourceSession": "caller@rig-x",
        "destinationSession": SEAT,
    }


def body(kind, path, *claims):
    return "\n".join(
        [
            f"CHECK {kind} {path}",
            *(f"{i}. {claim}" for i, claim in enumerate(claims, 1)),
        ]
    )


@pytest.fixture(autouse=True)
def no_real_queue(tmp_path_factory, monkeypatch):
    """A rig first on PATH that refuses, so no test can reach the live queue."""
    folder = tmp_path_factory.mktemp("no-rig")
    (folder / "rig").write_text(
        "#!/bin/sh\necho 'the live queue is off limits' >&2\nexit 97\n"
    )
    (folder / "rig").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")


def test_the_live_queue_cannot_be_reached():
    with pytest.raises(checker.gatherer.GathererError) as caught:
        checker.gatherer.call_rig("queue", "list")
    assert str(caught.value) == "the live queue is off limits"


@pytest.fixture
def scene(tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    source = allowed / "source.txt"
    source.write_text("first line\nsecond line\n")
    model = Model()
    agent = tmp_path / "agent"
    agent.mkdir()
    (agent / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "llamaswap": {
                        "baseUrl": f"http://127.0.0.1:{model.server.server_port}/v1",
                        "apiKey": "local-model",
                    }
                }
            }
        )
    )
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent))
    monkeypatch.setenv("CHECKER_READS", json.dumps([str(allowed)]))
    rig = Rig([])
    monkeypatch.setattr(checker.gatherer, "call_rig", rig.call)
    yield source, model, rig
    model.close()


@pytest.mark.parametrize("kind", ["log", "page"])
def test_p1_exact_request_per_claim(scene, kind):
    source, model, rig = scene
    rig.rows["A"] = row("A", body(kind, source, "one", "two", "three"))
    checker.run()
    assert len(model.requests) == 3
    assert model.requests == [
        {
            "model": "gen",
            "temperature": 0,
            "max_tokens": 8,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {"role": "system", "content": SYSTEM[kind]},
                {
                    "role": "user",
                    "content": f"{kind.title()}:\n\n{source.read_text()}\n\nClaim: {claim}",
                },
            ],
        }
        for claim in ("one", "two", "three")
    ]
    assert [
        (headers["Authorization"], headers["Content-Type"]) for headers in model.headers
    ] == [("Bearer local-model", "application/json")] * 3


def test_p2_only_exact_yes_or_no_is_decisive(scene):
    source, model, rig = scene
    model.answers = ["yes", " Yes.\n", "YES", "no", "No.", "maybe", "", "yes, it does"]
    rig.rows["A"] = row("A", body("log", source, *(f"claim {i}" for i in range(1, 9))))
    checker.run()
    assert rig.rows["A"]["state"] == "done"
    result = rig.rows["A"]["resolution"]
    assert [line for line in result.splitlines() if line.startswith("FLAGGED ")] == [
        "FLAGGED 4: claim 4",
        "FLAGGED 5: claim 5",
    ]
    assert [line for line in result.splitlines() if line.startswith("NO FLAG ")] == [
        "NO FLAG 1: claim 1",
        "NO FLAG 2: claim 2",
        "NO FLAG 3: claim 3",
    ]
    assert [line for line in result.splitlines() if line.startswith("UNREADABLE ")] == [
        "UNREADABLE 6: claim 6 (reply: maybe)",
        "UNREADABLE 7: claim 7 (reply: )",
        "UNREADABLE 8: claim 8 (reply: yes, it does)",
    ]


def test_p3_resolution_order_and_warning_are_exact(scene):
    source, model, rig = scene
    model.answers = ["no", "maybe", "No.", "yes"]
    rig.rows["A"] = row("A", body("log", source, "one", "two", "three", "four"))
    checker.run()
    assert rig.rows["A"]["state"] == "done"
    assert rig.rows["A"]["resolution"] == "\n".join(
        [
            f"CHECKED 4 claims against {source}: 2 flagged, 1 unreadable.",
            "FLAGGED 1: one",
            "FLAGGED 3: three",
            "UNREADABLE 2: two (reply: maybe)",
            "NO FLAG 4: four",
            CAUTION,
        ]
    )


def claims(count):
    return "".join(f"\n{number}. claim" for number in range(1, count + 1))


NUMBERING = "claims must be written '<n>. <claim>', numbered from 1 with no gaps"


@pytest.mark.parametrize(
    ("invalid", "reason"),
    [
        ("", "line 1 must be CHECK <kind> <absolute path>[:<first>-<last>]"),
        ("1. claim", "line 1 must be CHECK <kind> <absolute path>[:<first>-<last>]"),
        (
            "CHECK log notes.txt\n1. claim",
            "line 1 must be CHECK <kind> <absolute path>[:<first>-<last>]",
        ),
        ("CHECK prose {path}\n1. claim", "the kind must be log or page"),
        ("CHECK log {path}", "at least 1 claim is needed"),
        ("CHECK log {path}" + claims(21), "at most 20 claims are allowed"),
        ("CHECK log {path}\nclaim", NUMBERING),
        ("CHECK log {path}\n1. one\n2. two\n4. four", NUMBERING),
        ("CHECK log {path}\n1. " + "x" * 501, "claim 1 is over 500 characters"),
        (
            "CHECK log {path}:2-1\n1. claim",
            "the line range must start at 1 and not end before it starts",
        ),
        (
            "CHECK log {path}:0-1\n1. claim",
            "the line range must start at 1 and not end before it starts",
        ),
    ],
)
def test_p4_bad_body_closes_without_model_call(scene, invalid, reason):
    source, model, rig = scene
    rig.rows["A"] = row("A", invalid.replace("{path}", str(source)))
    checker.run()
    assert rig.rows["A"]["state"] == "done"
    assert rig.rows["A"]["resolution"] == f"NOT CHECKED: {reason}"
    assert model.requests == []


def test_p4_the_largest_body_allowed_is_checked(scene):
    source, model, rig = scene
    text = "\n\n".join(f"{number}. {'x' * 500}" for number in range(1, 21))
    rig.rows["A"] = row("A", f"CHECK log {source}\r\n{text}\n \n")
    checker.run()
    assert rig.rows["A"]["resolution"].startswith("CHECKED 20 claims")
    assert [
        request["messages"][1]["content"].split("Claim: ")[1]
        for request in model.requests
    ] == ["x" * 500] * 20


def test_p5_policy_paths_secrets_and_missing_sources(scene, tmp_path, monkeypatch):
    source, model, rig = scene
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    beside = tmp_path / "allowed-not"
    beside.write_text("a name that only starts like the allowed folder")
    escape = source.parent / "escape.txt"
    escape.symlink_to(outside)
    secret = source.parent / "deploy.key"
    secret.write_text("private")
    alias = source.parent / "alias.txt"
    alias.symlink_to(secret)
    missing = source.parent / "missing.txt"
    dot = source.parent / ".github/workflows/ci.yml"
    dot.parent.mkdir(parents=True)
    dot.write_text("job: check\n")
    policy = "the path is outside the folders the checker may read"
    secrets = "that file may hold a secret and is not read"
    refused = {
        str(outside): policy,
        str(beside): policy,
        str(escape): policy,
        str(secret): secrets,
        str(alias): secrets,
        str(missing): "the source is missing or is not a file",
        str(source.parent): "the source is missing or is not a file",
        f"{source}:1-3": "the line range is past the file's end, which is line 2",
        f"{source}:1-{'9' * 5000}": None,
    }
    for path in refused:
        rig.rows[path] = row(path, body("log", path, "claim"))
    opened = []
    monkeypatch.setitem(globals(), "OPENED", opened)
    checker.run()
    assert model.requests == []
    for path, reason in refused.items():
        assert rig.rows[path]["state"] == "done"
        if reason is None:
            assert rig.rows[path]["resolution"].startswith("NOT CHECKED: ")
        else:
            assert rig.rows[path]["resolution"] == f"NOT CHECKED: {reason}"
    assert not {str(p) for p in (outside, beside, escape, secret, alias)} & set(opened)

    rig.rows["dot"] = row("dot", body("page", dot, "job is check"))
    checker.run()
    assert rig.rows["dot"]["resolution"].startswith("CHECKED 1 claims")
    assert str(dot) in opened


def test_p5_a_secret_reached_through_a_linked_folder_is_refused(scene, monkeypatch):
    """The system follows link before "..", so the path opens other/note.txt."""
    source, model, rig = scene
    allowed = source.parent
    (allowed / "other/sub").mkdir(parents=True)
    (allowed / "link").symlink_to(allowed / "other/sub")
    secret = allowed / "deploy.key"
    secret.write_text("private")
    (allowed / "other/note.txt").symlink_to(secret)
    path = f"{allowed}/link/../note.txt"
    assert Path(path).read_text() == "private"
    rig.rows["A"] = row("A", body("log", path, "claim"))
    opened = []
    monkeypatch.setitem(globals(), "OPENED", opened)
    checker.run()
    assert rig.rows["A"]["resolution"] == (
        "NOT CHECKED: that file may hold a secret and is not read"
    )
    assert model.requests == []
    assert not {path, str(secret)} & set(opened)


def test_p5_a_secret_name_is_refused_whatever_it_links_to(scene):
    source, model, rig = scene
    named = source.parent / "deploy.key"
    named.symlink_to(source)
    rig.rows["A"] = row("A", body("log", named, "claim"))
    checker.run()
    assert rig.rows["A"]["resolution"] == (
        "NOT CHECKED: that file may hold a secret and is not read"
    )
    assert model.requests == []


def test_p5_an_allowed_file_can_be_listed_itself(scene, monkeypatch):
    source, model, rig = scene
    monkeypatch.setenv("CHECKER_READS", json.dumps([str(source)]))
    rig.rows["A"] = row("A", body("log", source, "claim"))
    checker.run()
    assert rig.rows["A"]["resolution"].startswith("CHECKED 1 claims")


def test_p5_an_unreadable_file_closes_its_row_and_the_run_goes_on(scene):
    source, model, rig = scene
    locked = source.parent / "locked.txt"
    locked.write_text("locked")
    locked.chmod(0)
    rig.rows["A"] = row("A", body("log", locked, "claim"))
    rig.rows["B"] = row("B", body("log", source, "claim"))
    checker.run()
    assert rig.rows["A"]["resolution"] == (
        f"NOT CHECKED: [Errno 13] Permission denied: '{locked}'"
    )
    assert rig.rows["B"]["resolution"].startswith("CHECKED 1 claims")


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (None, "CHECKER_READS is missing"),
        ("not json", "CHECKER_READS must be a JSON list of absolute paths"),
        ('"/a"', "CHECKER_READS must be a JSON list of absolute paths"),
        ("[1]", "CHECKER_READS must be a JSON list of absolute paths"),
        ('["relative"]', "CHECKER_READS must be a JSON list of absolute paths"),
    ],
)
def test_p5_without_a_read_list_nothing_is_claimed(scene, monkeypatch, value, message):
    source, model, rig = scene
    rig.rows["A"] = row("A", body("log", source, "claim"))
    if value is None:
        monkeypatch.delenv("CHECKER_READS")
    else:
        monkeypatch.setenv("CHECKER_READS", value)
    with pytest.raises(checker.gatherer.GathererError) as caught:
        checker.main(["run"])
    assert str(caught.value) == message
    assert rig.rows["A"]["state"] == "pending"
    assert rig.calls == []
    assert model.requests == []


def test_p5_the_script_exits_non_zero_without_a_read_list(monkeypatch, capsys):
    # Run by path, as Pi's extension runs it, so gatherer is imported from beside it.
    monkeypatch.delenv("CHECKER_READS", raising=False)
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    monkeypatch.setattr(sys, "argv", ["checker.py", "run"])
    with pytest.raises(SystemExit) as caught:
        runpy.run_path(str(ROOT / "tools/checker.py"), run_name="__main__")
    sys.modules.pop("gatherer", None)
    assert caught.value.code == 1
    assert capsys.readouterr().err == "CHECKER_READS is missing\n"


def test_p6_byte_limit_and_selected_range(scene):
    source, model, rig = scene
    source.write_bytes(b"a" * 24001)
    rig.rows["large"] = row("large", body("log", source, "claim"))
    checker.run()
    assert rig.rows["large"]["state"] == "done"
    assert rig.rows["large"]["resolution"] == (
        "NOT CHECKED: the source is 24,001 bytes, over 24,000; name a line range"
    )
    assert model.requests == []
    # A byte that isn't UTF-8 becomes a three-byte character; the file is still 24,000.
    source.write_bytes(b"a" * 23999 + b"\xff")
    rig.rows["limit"] = row("limit", body("log", source, "claim"))
    checker.run()
    assert rig.rows["limit"]["resolution"].startswith("CHECKED 1 claims")
    assert model.requests[-1]["messages"][1]["content"] == (
        "Log:\n\n" + "a" * 23999 + "\ufffd\n\nClaim: claim"
    )


def test_p6_a_range_sends_only_its_lines(scene):
    source, model, rig = scene
    # A form feed and a Unicode line separator are not line ends in a file.
    source.write_text("first\nse\x0ccond\nth\u2028ird\n" + "x" * 24001 + "\nlast\n")
    rig.rows["range"] = row("range", body("page", f"{source}:2-3", "claim"))
    rig.rows["last"] = row("last", body("page", f"{source}:5-5", "claim"))
    rig.rows["past"] = row("past", body("page", f"{source}:5-6", "claim"))
    rig.rows["long"] = row("long", body("page", f"{source}:4-4", "claim"))
    checker.run()
    assert [request["messages"][1]["content"] for request in model.requests] == [
        "Page:\n\nse\x0ccond\nth\u2028ird\n\nClaim: claim",
        "Page:\n\nlast\n\nClaim: claim",
    ]
    assert rig.rows["range"]["resolution"].startswith(
        f"CHECKED 1 claims against {source}:2-3: 0 flagged, 0 unreadable.\n"
    )
    assert rig.rows["past"]["resolution"] == (
        "NOT CHECKED: the line range is past the file's end, which is line 5"
    )
    assert rig.rows["long"]["resolution"] == (
        "NOT CHECKED: the source is 24,001 bytes, over 24,000; name a line range"
    )


def test_p6_a_last_line_without_a_newline_counts(scene):
    source, model, rig = scene
    source.write_text("one\ntwo")
    rig.rows["A"] = row("A", body("log", f"{source}:2-2", "claim"))
    checker.run()
    assert model.requests[0]["messages"][1]["content"] == (
        "Log:\n\ntwo\n\nClaim: claim"
    )


@pytest.mark.parametrize(
    "refusal",
    [
        {"error": {"type": "exceed_context_size_error", "message": "too long"}},
        {"error": "upstream said exceed_context_size_error"},
    ],
    ids=["llama-server", "reworded-by-a-proxy"],
)
def test_p6b_context_refusal_discards_prior_answers(scene, refusal):
    source, model, rig = scene
    model.answers = ["yes", (400, {}, refusal)]
    rig.rows["A"] = row("A", body("log", source, "one", "two", "three"))
    checker.run()
    assert len(model.requests) == 2
    assert rig.rows["A"]["resolution"] == (
        "NOT CHECKED: the source is too long for the model's window; name a line range"
    )


@pytest.fixture
def sleeps(monkeypatch):
    waited = []
    monkeypatch.setattr(checker, "sleep", waited.append)
    return waited


def test_p7_rate_limit_waits_and_timeout_is_1800(scene, monkeypatch, sleeps):
    source, model, rig = scene
    model.answers = [(429, {"Retry-After": "2"}, {"error": "busy"})] * 3 + ["yes"]
    timeouts = []
    original = checker.urlopen

    def measured(request, *, timeout):
        timeouts.append(timeout)
        return original(request, timeout=timeout)

    monkeypatch.setattr(checker, "urlopen", measured)
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert sleeps == [2, 2, 2]
    assert timeouts == [1800] * 4
    assert "\nNO FLAG 1: one\n" in rig.rows["A"]["resolution"]


@pytest.mark.parametrize(
    "headers",
    [{}, {"Retry-After": "Wed, 23 Dec 2026 00:00:00 GMT"}, {"Retry-After": "nan"}],
    ids=["absent", "a-date", "not-a-number"],
)
def test_p7_a_429_without_usable_seconds_waits_one(scene, sleeps, headers):
    source, model, rig = scene
    model.answers = [(429, headers, {}), "yes"]
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert sleeps == [1]
    assert rig.rows["A"]["resolution"].startswith("CHECKED 1 claims")


def test_p7_a_429_between_errors_does_not_buy_more_attempts(scene, sleeps, capsys):
    source, model, rig = scene
    broken = (500, {}, {"error": "broken"})
    busy = (429, {"Retry-After": "2"}, {})
    model.answers = [broken, broken, busy, broken]
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert sleeps == [10, 10, 2]
    assert len(model.requests) == 4
    assert rig.rows["A"]["state"] == "in-progress"
    assert capsys.readouterr().err == (
        "A: not checked, left in progress: HTTP 500: Internal Server Error\n"
    )


def test_p7_service_error_leaves_row_and_continues(scene, sleeps, capsys):
    source, model, rig = scene
    model.answers = [(500, {}, {"error": "broken"})] * 3 + ["yes"]
    rig.rows["old"] = row("old", body("log", source, "one"))
    rig.rows["next"] = row(
        "next", body("log", source, "two"), created="2026-12-23T00:01:00Z"
    )
    checker.run()
    assert rig.rows["old"]["state"] == "in-progress"
    assert "resolution" not in rig.rows["old"]
    assert rig.rows["next"]["state"] == "done"
    assert "\nNO FLAG 1: two\n" in rig.rows["next"]["resolution"]
    assert sleeps == [10, 10]
    assert capsys.readouterr().err == (
        "old: not checked, left in progress: HTTP 500: Internal Server Error\n"
    )


def test_p7_refused_connection_leaves_row_after_three_tries(
    scene, monkeypatch, sleeps, capsys
):
    source, _model, rig = scene
    attempts = []

    def refused(_request, *, timeout):
        attempts.append(timeout)
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(checker, "urlopen", refused)
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert len(attempts) == 3
    assert sleeps == [10, 10]
    assert rig.rows["A"]["state"] == "in-progress"
    assert "resolution" not in rig.rows["A"]
    assert capsys.readouterr().err == (
        "A: not checked, left in progress: connection refused\n"
    )


@pytest.mark.parametrize(
    "answer",
    [
        b"not json",
        b"[]",
        b'{"choices": []}',
        b'{"choices": null}',
        b'{"choices": [{"message": {"content": 1}}]}',
        (400, {}, {"error": "bad request"}),
        (400, {}, ["bad request"]),
    ],
)
def test_p7_a_reply_that_is_not_an_answer_is_a_failed_attempt(scene, sleeps, answer):
    source, model, rig = scene
    model.answers = [answer] * 3
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert sleeps == [10, 10]
    assert len(model.requests) == 3
    assert rig.rows["A"]["state"] == "in-progress"


def test_p7_a_reply_that_is_not_text_says_so(scene, sleeps, capsys):
    source, model, rig = scene
    model.answers = [b'{"choices": [{"message": {"content": 1}}]}'] * 3
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert capsys.readouterr().err == (
        "A: not checked, left in progress: the reply's content is not text\n"
    )


def test_p7_a_dropped_connection_is_a_failed_attempt(scene, sleeps, monkeypatch):
    source, model, rig = scene
    original = checker.urlopen
    faults = [TimeoutError("timed out"), checker.HTTPException("cut off")]

    def flaky(request, *, timeout):
        if faults:
            raise faults.pop(0)
        return original(request, timeout=timeout)

    monkeypatch.setattr(checker, "urlopen", flaky)
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert sleeps == [10, 10]
    assert rig.rows["A"]["resolution"].startswith("CHECKED 1 claims")


def test_p7_a_null_reply_is_an_empty_one(scene, sleeps):
    source, model, rig = scene
    model.answers = [b'{"choices": [{"message": {"content": null}}]}']
    rig.rows["A"] = row("A", body("log", source, "one"))
    checker.run()
    assert "\nUNREADABLE 1: one (reply: )\n" in rig.rows["A"]["resolution"]
    assert sleeps == []


@pytest.mark.parametrize(
    ("break_it", "message"),
    [
        (
            lambda patch, agent: patch.delenv("PI_CODING_AGENT_DIR"),
            "PI_CODING_AGENT_DIR is missing",
        ),
        (
            lambda patch, agent: (agent / "models.json").write_text("{}"),
            "models.json has no usable llamaswap provider",
        ),
        (
            lambda patch, agent: (agent / "models.json").unlink(),
            "models.json has no usable llamaswap provider",
        ),
    ],
    ids=["no-folder", "no-provider", "no-file"],
)
def test_p7_without_model_settings_nothing_is_claimed(
    scene, monkeypatch, break_it, message
):
    source, model, rig = scene
    rig.rows["A"] = row("A", body("log", source, "one"))
    break_it(monkeypatch, Path(os.environ["PI_CODING_AGENT_DIR"]))
    with pytest.raises(checker.gatherer.GathererError) as caught:
        checker.run()
    assert str(caught.value) == message
    assert rig.calls == []


def asked(model):
    return [
        request["messages"][1]["content"].split("Claim: ")[1]
        for request in model.requests
    ]


def three_rows(source, rig):
    rig.rows["stuck"] = row("stuck", body("log", source, "stuck"), state="in-progress")
    rig.rows["newer"] = row(
        "newer", body("log", source, "newer"), created="2026-12-23T00:02:00Z"
    )
    rig.rows["older"] = row(
        "older", body("log", source, "older"), created="2026-12-23T00:01:00Z"
    )


def test_p8_pending_oldest_first_then_in_progress_oldest_first(scene):
    source, model, rig = scene
    rig.rows["stuck-2"] = row(
        "stuck-2",
        body("log", source, "stuck-2"),
        state="in-progress",
        created="2026-12-23T00:03:00Z",
    )
    three_rows(source, rig)
    rig.rows["finding"] = row(
        "finding", body("log", source, "finding"), tags=("stuck-sweep-finding",)
    )
    checker.run()
    assert asked(model) == ["older", "newer", "stuck", "stuck-2"]
    assert rig.rows.pop("finding")["state"] == "pending"
    assert {item["state"] for item in rig.rows.values()} == {"done"}


def test_p8_only_this_seats_open_rows_are_taken(scene):
    source, model, rig = scene
    three_rows(source, rig)
    rig.rows["other"] = row("other", body("log", source, "other"))
    rig.rows["other"]["destinationSession"] = "writer@rig-x"
    rig.rows["parked"] = row("parked", body("log", source, "parked"), state="blocked")
    checker.run()
    assert asked(model) == ["older", "newer", "stuck"]
    assert rig.rows["other"]["state"] == "pending"
    assert rig.rows["parked"]["state"] == "blocked"


def test_p8_a_row_listed_without_tags_is_checked(scene):
    source, model, rig = scene
    rig.rows["A"] = row("A", body("log", source, "one"))
    del rig.rows["A"]["tags"]
    checker.run()
    assert rig.rows["A"]["resolution"].startswith("CHECKED 1 claims")


def test_p8_a_stuck_row_that_fails_again_is_tried_once(scene, sleeps):
    source, model, rig = scene
    three_rows(source, rig)
    model.answers = ["yes", "yes"] + [(500, {}, {})] * 3
    checker.run()
    assert asked(model) == ["older", "newer", "stuck", "stuck", "stuck"]
    assert {name: item["state"] for name, item in rig.rows.items()} == {
        "stuck": "in-progress",
        "newer": "done",
        "older": "done",
    }


@pytest.mark.parametrize("error", ["qitem_not_claimable", "qitem_state_changed"])
def test_p8_a_row_that_can_no_longer_be_claimed_is_skipped(scene, error):
    source, model, rig = scene
    three_rows(source, rig)
    rig.unclaimable["older"] = f"{error}: older"
    checker.run()
    assert asked(model) == ["newer", "stuck"]
    assert rig.rows["older"]["state"] == "pending"


def test_p8_any_other_claim_error_stops_the_run(scene):
    source, model, rig = scene
    three_rows(source, rig)
    rig.unclaimable["older"] = "daemon is down"
    with pytest.raises(checker.gatherer.GathererError, match="daemon is down"):
        checker.run()
    assert model.requests == []


def test_p8_a_row_changed_before_the_close_is_left_as_it_is(scene, capsys):
    source, model, rig = scene
    three_rows(source, rig)
    rig.close_changes.add("older")
    checker.run()
    assert asked(model) == ["older", "newer", "stuck"]
    assert "resolution" not in rig.rows["older"]
    assert rig.rows["stuck"]["state"] == "done"
    assert capsys.readouterr().err == "qitem_state_changed\n"


def test_p8_a_refused_close_is_reported_and_the_run_goes_on(scene, capsys):
    source, model, rig = scene
    three_rows(source, rig)
    rig.close_errors["older"] = "resolution is too long"
    checker.run()
    assert rig.rows["older"]["state"] == "in-progress"
    assert rig.rows["newer"]["state"] == "done"
    assert rig.rows["stuck"]["state"] == "done"
    assert capsys.readouterr().err == (
        "older: not checked, left in progress: resolution is too long\n"
    )


PI_FILES = {"settings.json", "models.json", "extensions/checker.ts"}


@pytest.fixture
def launcher(sandbox, monkeypatch):  # noqa: F811 - the imported fixture
    """A fixture home and a repository that holds both seats' files, as committed."""
    from tools import gatherer

    # Tests of gatherer.py import it afresh, so point the checker at the current one.
    monkeypatch.setattr(checker, "gatherer", gatherer)
    case = global_case(
        sandbox, monkeypatch, global_reads(only={"vault": ["10_Projects"]})
    )
    alpha = global_project(case.documents, "alpha")
    (alpha / "deploy.key").write_text("private")
    vault = global_project(case.documents, "vault")
    (vault / "10_Projects").mkdir()
    (vault / "50_Personal").mkdir()
    for name in ("tools/checker.py", *(f"agents/checker/pi/{f}" for f in PI_FILES)):
        target = case.repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / name).read_bytes())
    git = ["git", "-C", str(case.repo)]
    subprocess.run([*git, "add", "."], check=True)
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    subprocess.run([*git, *identity, "commit", "-qm", "checker"], check=True)
    case.sandbox = sandbox
    return case


def test_p9_a_dry_run_without_agent_prints_what_it_did_before(
    launcher, monkeypatch, capsys
):
    # tools/gatherer.py at ed9ae12, the commit before --agent existed. It is kept as a
    # file because the shared Python workflow's "mutate" job runs these tests from a
    # checkout of the newest commit alone; only its "tests" and "plan" jobs fetch history.
    before = ROOT / "tests/fixtures/checker/gatherer-ed9ae12.py.txt"
    namespace = {
        "__file__": str(launcher.repo / "tools/gatherer.py"),
        "__name__": "before",
    }
    exec(compile(before.read_text(), str(before), "exec"), namespace)
    with monkeypatch.context() as patch:
        patch.setattr(os, "getcwd", lambda: str(launcher.work))
        namespace["main"](["launch", "--dry-run", "--", "/path/pi"])
    expected = capsys.readouterr()
    assert f"hidden {launcher.documents}/alpha/deploy.key\n" in expected.err
    launch_in(
        launcher.sandbox,
        monkeypatch,
        launcher.repo,
        cwd=str(launcher.work),
        args=("--dry-run", "--", "/path/pi"),
    )
    assert capsys.readouterr() == expected
    assert launcher.sandbox.execs == []


def pi_folder(sandbox):  # noqa: F811 - the fixture's value
    return {
        path.relative_to(sandbox.agent).as_posix(): path.read_bytes()
        for path in sandbox.agent.rglob("*")
        if path.is_file()
    }


def committed(name):
    return (ROOT / "agents/checker/pi" / name).read_bytes()


def test_p9_the_checker_gets_its_own_pi_files(launcher, capsys):
    commit = head(launcher.repo)
    checker.gatherer.committed_pi_files(
        launcher.sandbox.agent, launcher.repo, commit, agent="checker"
    )
    assert pi_folder(launcher.sandbox) == {name: committed(name) for name in PI_FILES}
    assert capsys.readouterr().err == f"checker Pi files from {commit}\n"


def split_launch(argv):
    """A bwrap command as its environment and everything else."""
    environment, rest = {}, []
    items = iter(argv)
    for item in items:
        if item == "--setenv":
            key = next(items)
            environment[key] = next(items)
        else:
            rest.append(item)
    return environment, rest


def test_p9_the_checker_launch_shares_the_gatherers_sandbox(launcher, monkeypatch):
    gatherer = checker.gatherer
    command = ["--", "/path/pi", "--mode", "rpc"]
    monkeypatch.setattr(gatherer, "__file__", str(launcher.repo / "tools/gatherer.py"))
    monkeypatch.setattr(os, "getcwd", lambda: str(launcher.work))
    assert checker.main(["launch", *command]) == 0
    assert pi_folder(launcher.sandbox) == {name: committed(name) for name in PI_FILES}
    gatherer.main(["launch", *command])
    [(program, checker_argv), (gatherer_program, gatherer_argv)] = (
        launcher.sandbox.execs
    )
    assert program == gatherer_program == launcher.sandbox.bwrap
    environment, rest = split_launch(checker_argv)
    gatherer_environment, gatherer_rest = split_launch(gatherer_argv)
    assert rest == gatherer_rest
    assert rest[-3:] == ["/path/pi", "--mode", "rpc"]
    key = str(launcher.documents / "alpha/deploy.key")
    assert rest[rest.index(key) - 2 : rest.index(key)] == ["--ro-bind", "/dev/null"]

    reads = json.loads(environment.pop("CHECKER_READS"))
    assert environment.pop("CHECKER_SCRIPT") == str(launcher.repo / "tools/checker.py")
    assert gatherer_environment.pop("GATHERER_SCRIPT") == str(
        launcher.repo / "tools/gatherer.py"
    )
    assert environment == gatherer_environment
    assert environment["PI_CODING_AGENT_DIR"] == str(launcher.sandbox.agent)
    discovered, _ = gatherer.discover_reads(
        gatherer.load_reads(launcher.repo, head(launcher.repo)), launcher.home
    )
    assert reads == [str(path) for path in discovered]
    assert set(reads) == {
        str(launcher.documents / "alpha"),
        str(launcher.documents / "vault/10_Projects"),
        str(launcher.home / ".openrig/workspace"),
    }


def test_p9_the_checker_dry_run_starts_nothing(launcher, monkeypatch, capsys):
    gatherer = checker.gatherer
    monkeypatch.setattr(gatherer, "__file__", str(launcher.repo / "tools/gatherer.py"))
    monkeypatch.setattr(os, "getcwd", lambda: str(launcher.work))
    assert checker.main(["launch", "--dry-run", "--", "/path/pi"]) == 0
    assert launcher.sandbox.execs == []
    assert f"hidden {launcher.documents}/alpha/deploy.key\n" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [["--agent"], ["--agent", "writer", "--", "pi"]])
def test_p9_an_unknown_agent_is_refused(launcher, monkeypatch, arguments):
    with pytest.raises(checker.gatherer.GathererError) as caught:
        launch_in(
            launcher.sandbox,
            monkeypatch,
            launcher.repo,
            cwd=str(launcher.work),
            args=arguments,
        )
    assert str(caught.value) == "--agent needs gatherer or checker"
    assert launcher.sandbox.execs == []


@pytest.mark.parametrize("arguments", [[], ["check"], ["run", "now"]])
def test_other_commands_are_refused(arguments):
    with pytest.raises(checker.gatherer.GathererError) as caught:
        checker.main(arguments)
    assert str(caught.value) == "expected run or launch -- <pi command>"


def test_main_runs_the_queue(scene):
    source, model, rig = scene
    rig.rows["A"] = row("A", body("log", source, "one"))
    assert checker.main(["run"]) == 0
    assert rig.rows["A"]["state"] == "done"
