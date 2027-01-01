"""The reading server of the web reader, against a stand-in for Firecrawl on the loopback."""

import base64
import io
import json
import os
import runpy
import select
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from reader_world import UNDER_MUTATION
from tools import web_server

ROOT = Path(__file__).resolve().parents[1]

KEY = "fc-made-up-key-0123456789"
PAGE = "https://example.org/hooks"
OFFERED = [
    "firecrawl_scrape",
    "firecrawl_search",
    "firecrawl_map",
    "firecrawl_developer_search",
    "firecrawl_gov_search",
    "firecrawl_research_search_papers",
    "firecrawl_research_inspect_paper",
    "firecrawl_research_related_papers",
    "firecrawl_research_read_paper",
    "alexandria_library_search",
]


class OverItsLimit(BaseException):
    """A case ran on past its limit. No handler of the code's catches it."""


@pytest.fixture(autouse=True)
def limit():
    """No case here needs more than a second or two. One that goes round for ever fails after
    five, well inside the time mutation testing gives it, and fails instead of hanging."""

    def over(*_):
        raise OverItsLimit

    before = signal.signal(signal.SIGALRM, over)
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, before)


def tool(name):
    return {"name": name, "description": f"Does {name}.", "inputSchema": {"type": "object", "properties": {name: {}}}}


def text_result(value, is_error=False):
    text = value if isinstance(value, str) else json.dumps(value)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def page(markdown, url=PAGE, credits=1, title="Hooks"):
    return text_result({"markdown": markdown, "metadata": {"sourceURL": url, "title": title, "creditsUsed": credits}})


def attached(value):
    """A result too large for one text: a preview, and the whole of it as an attached file."""
    blob = base64.b64encode(json.dumps(value).encode()).decode()
    return {
        "content": [
            {"type": "text", "text": '{"preview":true,"note":"the whole result is attached"}'},
            {"type": "resource", "resource": {"uri": "firecrawl://results/a.json", "blob": blob}},
        ]
    }


class Firecrawl:
    """Answers as Firecrawl's server does: event streams, and a session id."""

    def __init__(self):
        self.tools = [tool(name) for name in OFFERED] + [tool("firecrawl_crawl")]
        self.results = {}
        self.calls, self.seen = [], []
        self.fault = None
        self.plain = False
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                stand_in.handle(self)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/v2/mcp"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.over = threading.Event()

    def close(self):
        self.over.set()
        self.server.shutdown()
        self.server.server_close()

    def handle(self, request):
        body = json.loads(request.rfile.read(int(request.headers["Content-Length"])))
        self.seen.append(({k.lower(): v for k, v in request.headers.items()}, body))
        method = body["method"]
        if method == "tools/call":
            if self.fault is not None:
                return self.fault(request, body)
            self.calls.append((body["params"]["name"], body["params"]["arguments"]))
        if "id" not in body:
            request.send_response(202)
            request.end_headers()
            return
        if method == "initialize":
            reply = {"result": {"protocolVersion": "2025-06-18", "capabilities": {}}}
        elif method == "tools/list" and sum(b["method"] == method for _, b in self.seen) > 20:
            # A caller that doesn't pass the cursor on would ask for the first page for ever.
            reply = {"error": {"code": -32000, "message": "asked for the list again and again"}}
        elif method == "tools/list":
            start = int(body["params"].get("cursor", 0))
            more = {"nextCursor": str(start + 6)} if start + 6 < len(self.tools) else {}
            reply = {"result": {"tools": self.tools[start : start + 6], **more}}
        else:
            made = self.results.get(body["params"]["name"], text_result("nothing"))
            reply = made if "error" in made else {"result": made}
        self.send(request, {"jsonrpc": "2.0", "id": body["id"], **reply})

    def send(self, request, message):
        text = json.dumps(message)
        sent = text if self.plain else f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'method': 'notifications/message'})}\n\nevent: message\ndata: {text}\n\n"
        request.send_response(200)
        request.send_header("mcp-session-id", "session-7")
        request.send_header("Content-Type", "application/json" if self.plain else "text/event-stream")
        request.end_headers()
        request.wfile.write(sent.encode())


@pytest.fixture
def firecrawl():
    stand_in = Firecrawl()
    yield stand_in
    stand_in.close()


@pytest.fixture
def web(firecrawl, tmp_path):
    return web_server.Web(web_server.Firecrawl(firecrawl.url, KEY), tmp_path)


def ok(web, name, **arguments):
    text, failed = web.call(name, arguments)
    assert not failed, text
    return text


def refused(web, name, **arguments):
    text, failed = web.call(name, arguments)
    assert failed, text
    return text


def state(folder):
    return json.loads((folder / "state.json").read_text())


def accepted(folder):
    path = folder / "answer.json"
    return json.loads(path.read_text()) if path.exists() else None


def scrape(web, firecrawl, markdown, url=PAGE):
    firecrawl.results["firecrawl_scrape"] = page(markdown, url)
    return ok(web, "firecrawl_scrape", url=url)


def answer(web, *quotes, found=True, text="It says so."):
    return web.call("answer", {"found": found, "answer": text, "quotes": [{"address": a, "quote": q} for a, q in quotes]})


# The list of tools (w8, w9)


def test_only_the_listed_tools_are_offered_as_firecrawl_gives_them(web, firecrawl):
    firecrawl.tools = [t for t in firecrawl.tools if t["name"] != "firecrawl_map"] + [tool("firecrawl_new_thing")]
    listed = web.tools()
    assert [t["name"] for t in listed] == [n for n in OFFERED if n != "firecrawl_map"] + ["look", "answer"]
    assert listed[0] == tool("firecrawl_scrape")
    look, answer_ = listed[-2:]
    assert set(look["inputSchema"]["properties"]) == {"result", "find", "start"} and look["inputSchema"]["required"] == ["result"]
    assert set(answer_["inputSchema"]["properties"]) == {"found", "answer", "quotes"}
    assert answer_["inputSchema"]["required"] == ["found", "answer", "quotes"]
    assert set(answer_["inputSchema"]["properties"]["quotes"]["items"]["properties"]) == {"address", "quote"}


@pytest.mark.parametrize("name", ["firecrawl_crawl", "firecrawl_batch_run", "made_up"])
def test_a_tool_that_is_not_listed_is_refused_and_not_passed_on(web, firecrawl, name):
    assert refused(web, name, url=PAGE) == f"there is no tool {name}"
    assert firecrawl.calls == []


# What is passed on (w10)


def test_a_scrape_asks_for_markdown_and_drops_what_it_may_not_ask(web, firecrawl):
    ok(web, "firecrawl_scrape", url=PAGE, formats=["html"], profile={"name": "x"}, actions=[{"type": "click"}], alexandria={}, webhook="https://elsewhere.example", parsers=["pdf", "docx", {"type": "pdf", "mode": "fast"}, {"type": "image"}], onlyMainContent=True)
    assert firecrawl.calls == [("firecrawl_scrape", {"url": PAGE, "formats": ["markdown"], "parsers": ["pdf", {"type": "pdf", "mode": "fast"}], "onlyMainContent": True})]


@pytest.mark.parametrize("parsers", [["docx"], "pdf", []])
def test_parsers_that_hold_no_pdf_are_left_out(web, firecrawl, parsers):
    ok(web, "firecrawl_scrape", url=PAGE, parsers=parsers)
    assert firecrawl.calls == [("firecrawl_scrape", {"url": PAGE, "formats": ["markdown"]})]


def test_another_tools_arguments_are_passed_as_they_are(web, firecrawl):
    ok(web, "firecrawl_search", query="x", formats=["html"], actions=[1])
    assert firecrawl.calls == [("firecrawl_search", {"query": "x", "formats": ["html"], "actions": [1]})]


def test_the_key_and_the_session_go_with_each_request(web, firecrawl):
    ok(web, "firecrawl_search", query="x")
    ok(web, "firecrawl_search", query="y")
    methods = [body["method"] for _, body in firecrawl.seen]
    assert methods == ["initialize", "notifications/initialized", "tools/call", "tools/call"]
    for headers, body in firecrawl.seen:
        assert headers["authorization"] == f"Bearer {KEY}"
        assert headers["content-type"] == "application/json"
        assert headers["accept"] == "application/json, text/event-stream"
        assert headers["mcp-protocol-version"] == "2025-06-18"
        assert body["jsonrpc"] == "2.0"
    assert [headers.get("mcp-session-id") for headers, _ in firecrawl.seen] == [None, "session-7", "session-7", "session-7"]
    ids = [body.get("id") for _, body in firecrawl.seen]
    assert ids[1] is None and len({ids[0], ids[2], ids[3]}) == 3
    first = firecrawl.seen[0][1]["params"]
    assert first["protocolVersion"] == "2025-06-18" and first["clientInfo"]["name"] == "web-reader"


def test_an_answer_that_is_plain_json_is_read_too(web, firecrawl):
    firecrawl.plain = True
    assert scrape(web, firecrawl, "plainly").endswith("plainly")


# What a result looks like (w11)


def test_a_page_is_its_address_title_and_text(web, firecrawl):
    assert scrape(web, firecrawl, "Exit 2 blocks.") == f"PAGE {PAGE} | Hooks\nExit 2 blocks."
    assert state(web.run) == {"pages": [PAGE], "credits": 1, "fault": None}


def body_of(length):
    head = f"PAGE {PAGE} | Hooks\n"
    return "a" * (length - len(head))


def test_a_result_of_9000_characters_is_given_whole_and_a_longer_one_in_part(web, firecrawl):
    whole = scrape(web, firecrawl, body_of(9000))
    assert len(whole) == 9000 and "look" not in whole
    cut = scrape(web, firecrawl, body_of(9001))
    head, note = cut.split("\n[... ", 1)
    assert len(head) == 5000 and note == "this is r1, 9001 characters in all. Use look with result r1 to read more of it.]"
    assert "this is r2," in scrape(web, firecrawl, body_of(20000))


def test_an_attached_file_is_read(web, firecrawl):
    markdown = "word " * 340_000 + "THE END"
    firecrawl.results["firecrawl_scrape"] = attached({"markdown": markdown, "metadata": {"sourceURL": PAGE, "title": "Big", "creditsUsed": 3}})
    said = ok(web, "firecrawl_scrape", url=PAGE)
    assert said.startswith(f"PAGE {PAGE} | Big\nword word") and "this is r1, " in said and "preview" not in said
    assert "THE END" in ok(web, "look", result="r1", find="THE END")
    assert state(web.run)["credits"] == 3


def named(text, number=1):
    return f"{text}\n[This result is r{number}. Quote it under that name.]"


@pytest.mark.parametrize("content", [
    [{"type": "resource", "resource": {"text": "from the text of a file"}}],
    [{"type": "text", "text": "one"}, {"type": "image", "data": "x"}, {"type": "text", "text": "two"}],
])
def test_each_kind_of_content_is_read(web, firecrawl, content):
    firecrawl.results["firecrawl_map"] = {"content": content}
    assert ok(web, "firecrawl_map", url=PAGE) == named("from the text of a file" if len(content) == 1 else "one\ntwo")


def test_a_search_is_given_without_the_providers_it_offers(web, firecrawl):
    firecrawl.results["firecrawl_search"] = text_result({"creditsUsed": 2, "data": {"web": [{"url": "https://a.example/x", "title": "A", "description": "tokens are cheap"}]}, "tools": [{"provider": "p"}]})
    said = ok(web, "firecrawl_search", query="tokens")
    assert "tokens are cheap" in said and "provider" not in said
    assert state(web.run) == {"pages": [], "credits": 2, "fault": None}


# look (w12)


@pytest.fixture
def long(web, firecrawl):
    """A kept result with a word at its start, at six places within, and at its end."""
    parts = ["Alpha opens. "]
    for number in range(6):
        parts.append("x" * 3000 + f" needle number {number}\n stands here. ")
    parts.append("x" * 3000 + " Omega closes")
    text = "".join(parts)
    scrape(web, firecrawl, text)
    return f"PAGE {PAGE} | Hooks\n{text}"


def test_look_gives_five_places_with_the_text_around_each(web, long):
    said = ok(web, "look", result="r1", find="needle number")
    places = said.split("\n----\n")
    assert len(places) == 5 and len(said) <= 10_000
    for number, place in enumerate(places):
        at = long.index(f"needle number {number}")
        head, around = place.split("\n", 1)
        assert head == f"[at {at}]"
        assert around == long[at - 600 : at + len("needle number") + 1200]


@pytest.mark.parametrize("words", ["number 0 stands", "NEEDLE  Number 3", "alpha opens", "omega closes"])
def test_look_finds_words_over_a_line_break_in_any_capitals_and_at_both_ends(web, long, words):
    said = ok(web, "look", result="r1", find=words)
    assert said.startswith("[at ") and words.split()[-1].lower() in said.lower()


def test_look_says_when_the_words_are_not_there(web, long):
    assert ok(web, "look", result="r1", find="needle number 9") == "not in this result; try other or fewer words"
    assert ok(web, "look", result="r1", find="need(le") == "not in this result; try other or fewer words"


def test_look_reads_from_a_position(web, long):
    head, part = ok(web, "look", result="r1", start=20).split("\n", 1)
    assert head == f"[r1, characters 20 to 9820 of {len(long)}]" and part == long[20:9820]
    end = len(long)
    assert ok(web, "look", result="r1", start=end - 5) == f"[r1, characters {end - 5} to {end} of {end}]\nloses"


@pytest.mark.parametrize(("arguments", "said"), [
    ({"result": "r1", "start": 10**7}, "r1 has {length} characters"),
    ({"result": "r2", "find": "x"}, "there is no result r2"),
    ({"result": "r0"}, "there is no result r0"),
    ({"result": "one"}, "there is no result one"),
    ({"result": "r1", "start": "far"}, "start is a position: a whole number from 0"),
    ({"result": "r1", "start": -1}, "start is a position: a whole number from 0"),
])
def test_look_that_cannot_be_done_is_an_error(web, long, arguments, said):
    assert refused(web, "look", **arguments) == said.format(length=len(long))


# answer (w13, w14)


MARKDOWN = 'Exit code **2** means a _blocking_ error.\n\n`stderr`   is [fed back](https://example.org/x_(y)#z "t") to Claude\\. See ![the chart](c.png) [[1]](#one) for PreToolUse_hooks: 2 * 3 = 6.'


@pytest.mark.parametrize(("quote", "printed"), [
    ("Exit code 2 means a blocking error.", "Exit code **2** means a _blocking_ error."),
    ("error. stderr is fed back to Claude.", 'error. `stderr` is [fed back](https://example.org/x_(y)#z "t") to Claude\\.'),
    ("Exit code **2**  means\na", "Exit code **2** means a"),
    ("See the chart [1] for PreToolUse_hooks", "See ![the chart](c.png) [[1]](#one) for PreToolUse_hooks"),
    ("2 * 3 = 6", "2 * 3 = 6"),
])
def test_a_quote_that_differs_only_in_markdown_and_blanks_is_accepted_and_printed_as_the_page_has_it(web, firecrawl, quote, printed):
    scrape(web, firecrawl, MARKDOWN)
    said, failed = answer(web, (PAGE, quote))
    assert not failed, said
    assert said == "accepted. Stop now."
    assert accepted(web.run) == {"found": True, "answer": "It says so.", "quotes": [{"address": PAGE, "quote": printed}]}


@pytest.mark.parametrize("quote", ["Exit code 2 means a warning", "exit code 2 means", "PreToolUsehooks", "2 3 = 6", "", "  **  "])
def test_a_quote_with_another_word_or_other_capitals_is_refused_and_named(web, firecrawl, quote):
    scrape(web, firecrawl, MARKDOWN)
    said, failed = answer(web, (PAGE, "Exit code 2"), (PAGE, quote))
    assert failed
    assert said == f"refused: these quotes don't stand in the page they name:\n- {PAGE}: {quote!r}\nCopy each from a page you read, character by character."
    assert accepted(web.run) is None


def test_a_quote_is_looked_for_only_in_the_page_it_names(web, firecrawl):
    scrape(web, firecrawl, "the first page says alpha")
    scrape(web, firecrawl, "the other page says beta", "https://example.org/other")
    for address in (PAGE, "https://example.org/unread"):
        said, failed = answer(web, (address, "says beta"))
        assert failed, said
    assert quoted(web, ("https://example.org/other/#part", "says beta")) == [{"address": "https://example.org/other", "quote": "says beta"}]


def test_a_page_is_known_by_the_address_asked_and_the_one_it_came_from(web, firecrawl):
    firecrawl.results["firecrawl_scrape"] = page("moved text", "https://example.org/new")
    ok(web, "firecrawl_scrape", url="https://example.org/old")
    said, failed = answer(web, ("https://example.org/old", "moved text"), ("https://example.org/new", "moved text"))
    assert not failed, said
    assert state(web.run)["pages"] == ["https://example.org/new"]


def test_a_search_hit_can_be_quoted_under_its_own_address(web, firecrawl):
    firecrawl.results["firecrawl_search"] = text_result({"data": {"web": [
        {"url": "https://a.example/x", "description": "alpha is here", "extra": {"deep": ["and gamma"]}},
        {"url": "https://b.example/y", "description": "beta is here"},
    ]}})
    ok(web, "firecrawl_search", query="x")
    said, failed = answer(web, ("https://a.example/x", "beta is here"))
    assert failed, said
    said, failed = answer(web, ("https://a.example/x", "alpha is here"), ("https://a.example/x", "and gamma"))
    assert not failed, said


def test_a_found_answer_needs_a_quote_and_one_that_is_not_found_does_not(web):
    said, failed = answer(web)
    assert failed and said == "refused: found is true, so give at least one quote that shows it."
    said, failed = answer(web, found=False, text="not found")
    assert not failed, said
    assert accepted(web.run) == {"found": False, "answer": "not found", "quotes": []}


def test_the_third_answer_is_taken_and_its_bad_quote_marked(web, firecrawl):
    scrape(web, firecrawl, "real words")
    for _ in range(2):
        assert answer(web, (PAGE, "invented words"))[1]
    said, failed = answer(web, (PAGE, "invented words"), (PAGE, "real"))
    assert not failed, said
    assert accepted(web.run)["quotes"] == [{"address": PAGE, "quote": None}, {"address": PAGE, "quote": "real"}]
    assert refused(web, "answer", found=True, answer="again", quotes=[]) == "an answer was already accepted; stop now"
    assert accepted(web.run)["answer"] == "It says so."


@pytest.mark.parametrize("arguments", [
    {"answer": "a", "quotes": []},
    {"found": "yes", "answer": "a", "quotes": []},
    {"found": False, "answer": " ", "quotes": []},
    {"found": False, "answer": 3, "quotes": []},
    {"found": False, "answer": "a", "quotes": "none"},
    {"found": False, "answer": "a", "quotes": [{"address": "x"}]},
    {"found": False, "answer": "a", "quotes": [{"address": 1, "quote": "q"}]},
    {"found": False, "answer": "a", "quotes": ["q"]},
])
def test_an_answer_of_the_wrong_shape_is_refused_and_not_counted(web, arguments):
    for _ in range(3):
        assert refused(web, "answer", **arguments) == "refused: give found as true or false, answer as text, and quotes as a list of address and quote."
    assert accepted(web.run) is None


# Credits (w17)


def test_at_twenty_credits_no_further_call_is_passed_on(web, firecrawl):
    firecrawl.results["firecrawl_scrape"] = page("x", credits=19)
    ok(web, "firecrawl_scrape", url=PAGE)
    firecrawl.results["firecrawl_scrape"] = page("y", credits=1)
    ok(web, "firecrawl_scrape", url=PAGE)
    assert refused(web, "firecrawl_search", query="x") == "20 credits are used, the most for one run. Answer now with what you have."
    assert len(firecrawl.calls) == 2 and state(web.run)["credits"] == 20
    assert ok(web, "answer", found=True, answer="a", quotes=[{"address": PAGE, "quote": "x"}])


# Failures (w16)


def status(code):
    def fault(request, _body):
        request.send_response(code)
        request.end_headers()
        request.wfile.write(f"no, {KEY}".encode())

    return fault


def cut(request, _body):
    request.send_response(200)
    request.send_header("Content-Length", "500")
    request.end_headers()
    request.wfile.write(b"data: {")


def noise(request, _body):
    request.send_response(200)
    request.end_headers()
    request.wfile.write(b"<html>not this</html>")


def broken(request, _body):
    request.send_response(200)
    request.end_headers()
    request.wfile.write(b"data: {not json\n\n")


@pytest.mark.parametrize(("fault", "reason"), [
    (status(402), "Firecrawl refused: the credits are used up (402)"),
    (status(429), "Firecrawl refused: too many requests (429)"),
    (status(500), "Firecrawl answered 500"),
    (cut, "Firecrawl can't be reached"),
    (noise, "Firecrawl sent an answer that can't be read"),
    (broken, "Firecrawl sent an answer that can't be read"),
])
def test_a_failure_is_said_in_plain_words(web, firecrawl, fault, reason):
    firecrawl.fault = fault
    assert refused(web, "firecrawl_search", query="x") == reason
    assert state(web.run)["fault"] == reason


def test_nothing_listening_is_said_so(tmp_path):
    web = web_server.Web(web_server.Firecrawl("http://127.0.0.1:1/", KEY), tmp_path)
    assert refused(web, "firecrawl_search", query="x") == "Firecrawl can't be reached"


def test_a_request_is_given_up_after_its_time(web, firecrawl, monkeypatch):
    assert web_server.REQUEST_SECONDS == 45
    monkeypatch.setattr(web_server, "REQUEST_SECONDS", 0.3)
    firecrawl.fault = lambda request, body: firecrawl.over.wait(10)
    started = time.monotonic()
    assert refused(web, "firecrawl_search", query="x") == "Firecrawl didn't answer in 0.3 seconds"
    assert time.monotonic() - started < 5


def test_a_refused_request_is_said_without_the_key(web, firecrawl):
    firecrawl.results["firecrawl_search"] = {"error": {"code": -32000, "message": f"bad {KEY} thing"}}
    assert refused(web, "firecrawl_search", query="x") == "Firecrawl refused the call: bad [key] thing"
    assert state(web.run)["fault"] == "Firecrawl refused the call: bad [key] thing"


@pytest.mark.parametrize(("text", "reason"), [
    ("Error: Payment Required: Insufficient credits", "Firecrawl refused: the credits are used up (402)"),
    ("Insufficient credits to perform this request. For more credits, you can upgrade your plan.", "Firecrawl refused: the credits are used up (402)"),
    ("MCP daily allowance used up (mcp_credits_exhausted)", "Firecrawl refused: the credits are used up (402)"),
    ("Error: Rate limit exceeded. Consumed (req/min): 11", "Firecrawl refused: too many requests (429)"),
    ("Concurrency limit reached", "Firecrawl refused: too many requests (429)"),
])
def test_a_refusal_in_firecrawls_words_reaches_the_seat_in_plain_ones(web, firecrawl, text, reason):
    firecrawl.results["firecrawl_search"] = text_result(f"{text} ({KEY})", True)
    assert refused(web, "firecrawl_search", query="x") == f"{text} ([key])"
    assert state(web.run)["fault"] == reason


@pytest.mark.parametrize("text", [
    "Failed to scrape https://github.com/o/r/issues/402: the page was not found (404)",
    "Failed to scrape the page: the target site answered 429",
    "the page at https://example.org/429/rate-limits could not be read",
    "Status code 402 from the site",
])
def test_a_pages_own_error_is_not_taken_for_firecrawls_refusal(web, firecrawl, text):
    firecrawl.results["firecrawl_scrape"] = text_result(text, True)
    assert refused(web, "firecrawl_scrape", url=PAGE) == text
    assert state(web.run)["fault"] is None


def test_a_failure_is_forgotten_once_firecrawl_answers_again(web, firecrawl):
    firecrawl.fault = status(429)
    refused(web, "firecrawl_search", query="x")
    assert state(web.run)["fault"]
    firecrawl.fault = None
    ok(web, "firecrawl_search", query="x")
    assert state(web.run)["fault"] is None
    firecrawl.fault = status(429)
    refused(web, "firecrawl_search", query="x")
    firecrawl.fault = None
    firecrawl.results["firecrawl_scrape"] = text_result("the page is gone", True)
    refused(web, "firecrawl_scrape", url=PAGE)
    assert state(web.run)["fault"] is None


def test_any_other_tool_error_is_given_to_the_model_without_the_key(web, firecrawl):
    firecrawl.results["firecrawl_scrape"] = text_result(f"the page {KEY} is gone", True)
    assert refused(web, "firecrawl_scrape", url=PAGE) == "the page [key] is gone"
    assert state(web.run) == {"pages": [], "credits": 0, "fault": None}


def test_the_key_is_cut_out_of_a_result(web, firecrawl):
    assert KEY not in scrape(web, firecrawl, f"echo {KEY} echo")


# The protocol, and the key


def talk(tmp_path, firecrawl, *messages, fetch=lambda: KEY):
    out = io.StringIO()
    lines = [json.dumps(m) + "\n" for m in messages]
    assert web_server.main([str(tmp_path)], url=firecrawl.url, fetch=fetch, lines=lines, out=out) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_it_speaks_mcp(tmp_path, firecrawl):
    replies = talk(
        tmp_path,
        firecrawl,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "firecrawl_search"}},
        {"jsonrpc": "2.0", "id": 5, "method": "resources/list"},
    )
    first, ping, listed, called, unknown = replies
    assert first == {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "web", "version": "1"}}}
    assert ping == {"jsonrpc": "2.0", "id": 2, "result": {}}
    assert [t["name"] for t in listed["result"]["tools"]] == [*OFFERED, "look", "answer"]
    assert called == {"jsonrpc": "2.0", "id": 4, "result": {"content": [{"type": "text", "text": named("nothing")}], "isError": False}}
    assert unknown == {"jsonrpc": "2.0", "id": 5, "error": {"code": -32601, "message": "no such method"}}
    assert firecrawl.calls == [("firecrawl_search", {})]


def test_tools_are_still_listed_when_firecrawl_cannot_be_asked(tmp_path, firecrawl):
    firecrawl.close()
    [listed] = talk(tmp_path, firecrawl, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert [t["name"] for t in listed["result"]["tools"]] == ["look", "answer"]
    assert state(tmp_path)["fault"] == "Firecrawl can't be reached"


def test_without_a_key_it_says_so_and_asks_nobody(tmp_path, firecrawl):
    [reply] = talk(tmp_path, firecrawl, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "firecrawl_search"}}, fetch=lambda: None)
    assert reply["result"]["isError"] and firecrawl.seen == []
    assert state(tmp_path) == {"pages": [], "credits": 0, "fault": "vault"}


def vault(tmp_path, monkeypatch, body):
    program = tmp_path / "vault-run"
    program.write_text(f"#!/bin/sh\n{body}\n")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")


def test_the_key_comes_from_the_vault_on_a_pipe(tmp_path, monkeypatch):
    log = tmp_path / "arguments"
    vault(tmp_path, monkeypatch, f'echo "$@" > {log}; echo "  {KEY}  "')
    assert web_server.fetch_key() == KEY
    assert log.read_text() == "--stdin Firecrawl API key -- cat\n"


@pytest.mark.parametrize("body", ["exit 1", "echo"], ids=["locked", "empty"])
def test_a_vault_that_gives_nothing_gives_no_key(tmp_path, monkeypatch, body):
    vault(tmp_path, monkeypatch, body)
    assert web_server.fetch_key() is None


def test_no_vault_program_gives_no_key(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert web_server.fetch_key() is None


def test_it_runs_as_a_program(tmp_path, monkeypatch, capsys):
    vault(tmp_path, monkeypatch, "exit 1")
    monkeypatch.setattr("sys.argv", ["web_server.py", str(tmp_path)])
    monkeypatch.setattr("sys.stdin", io.StringIO('{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n'))
    ties = []
    monkeypatch.setattr("ctypes.CDLL", lambda *_: type("Libc", (), {"prctl": lambda *a: ties.append(a[1:]) or 0})())
    with pytest.raises(SystemExit) as raised:
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "tools/web_server.py"), run_name="__main__")
    assert raised.value.code == 0
    assert json.loads(capsys.readouterr().out) == {"jsonrpc": "2.0", "id": 1, "result": {}}
    # It asks the kernel to end it when its parent ends.
    assert ties == [(1, 9)]


# What comes back wrong


@pytest.mark.parametrize("result", [
    {"content": [{"type": "resource", "resource": {"blob": "a"}}]},
    {"content": "not a list"},
    {"nothing": []},
])
def test_a_result_that_cannot_be_read_is_said_so(web, firecrawl, result):
    firecrawl.results["firecrawl_search"] = result
    assert refused(web, "firecrawl_search", query="x") == "Firecrawl sent an answer that can't be read"


def test_a_list_of_tools_that_cannot_be_read_is_said_so(web, firecrawl):
    firecrawl.tools = ["not a tool"]
    assert [t["name"] for t in web.tools()] == ["look", "answer"]
    assert state(web.run)["fault"] == "Firecrawl sent an answer that can't be read"


@pytest.mark.parametrize(("markdown", "quote", "printed"), [
    ("an open [bracket and a ] here", "an open [bracket and a ] here", "an open [bracket and a ] here"),
    ("a [link](unclosed\nand on", "[link](unclosed and on", "[link](unclosed and on"),
    ("a \\[not a link](x)", "a \\[not a link](x)", "a \\[not a link](x)"),
    ("**bold**", "bold", "**bold**"),
    ("trailing blank  ", "trailing blank ", "trailing blank"),
])
def test_marks_that_are_no_link_are_read_as_they_stand(web, firecrawl, markdown, quote, printed):
    scrape(web, firecrawl, markdown)
    said, failed = answer(web, (PAGE, quote))
    assert not failed, said
    assert accepted(web.run)["quotes"][0]["quote"] == printed


def test_a_result_that_is_a_list_or_plain_text_is_shown_and_can_be_quoted_where_it_has_an_address(web, firecrawl):
    firecrawl.results["firecrawl_map"] = text_result([{"url": "https://a.example/x", "title": "listed here"}, "loose"])
    ok(web, "firecrawl_map", url=PAGE)
    said, failed = answer(web, ("https://a.example/x", "listed here"))
    assert not failed, said
    firecrawl.results["firecrawl_map"] = text_result("just words")
    assert ok(web, "firecrawl_map", url=PAGE) == named("just words")


def test_an_answer_that_is_not_utf_8_cannot_be_read(web, firecrawl):
    def latin(request, _body):
        request.send_response(200)
        request.end_headers()
        request.wfile.write(b"data: caf\xe9\n\n")

    firecrawl.fault = latin
    assert refused(web, "firecrawl_search", query="x") == "Firecrawl sent an answer that can't be read"


def test_a_number_in_a_hit_is_no_text_of_it(web, firecrawl):
    firecrawl.results["firecrawl_search"] = text_result({"data": [{"url": "https://a.example/x", "rank": 17, "title": "here"}]})
    ok(web, "firecrawl_search", query="x")
    assert answer(web, ("https://a.example/x", "17"))[1]


def test_without_a_key_only_our_own_tools_are_listed(tmp_path, firecrawl):
    [listed] = talk(tmp_path, firecrawl, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, fetch=lambda: None)
    assert [t["name"] for t in listed["result"]["tools"]] == ["look", "answer"]
    assert state(tmp_path)["fault"] == "vault" and firecrawl.seen == []


def test_places_that_fall_inside_one_another_are_shown_once(web, firecrawl):
    scrape(web, firecrawl, "twin " * 4000)
    places = ok(web, "look", result="r1", find="twin").split("\n----\n")
    starts = [int(place.split("]", 1)[0].removeprefix("[at ")) for place in places]
    assert len(places) == 5 and all(b - a >= 1200 for a, b in zip(starts, starts[1:]))


# What a result can be quoted under, in the shapes Firecrawl's research tools give


ABSTRACT = "Adam does not converge to the optimal solution in a simple convex setting."


def paper(**more):
    return {"paperId": "1054306739065582184", "title": "On the Convergence of Adam and Beyond", "abstract": ABSTRACT, **more}


def quoted(web, *quotes):
    said, failed = answer(web, *quotes)
    assert not failed, said
    return accepted(web.run)["quotes"]


HIT = paper(primaryId="arxiv:1904.09237", ids={"arxiv": ["1904.09237"]}, score=0.98)


@pytest.mark.parametrize(("tool_name", "value"), [
    ("firecrawl_research_search_papers", {"results": [HIT, {"paperId": "2", "primaryId": "arxiv:2402.03982", "abstract": "another"}]}),
    ("firecrawl_research_related_papers", {"results": [HIT], "poolSize": 1}),
    ("firecrawl_research_inspect_paper", {"paper": paper(ids={"arxiv": ["1904.09237"]})}),
])
@pytest.mark.parametrize("address", ["arxiv:1904.09237", "https://arxiv.org/abs/1904.09237", "1054306739065582184"])
def test_a_paper_is_quoted_under_any_of_its_ids(web, firecrawl, tool_name, value, address):
    firecrawl.results[tool_name] = text_result(value)
    said = ok(web, tool_name, query="x")
    assert "[This result is" not in said
    assert quoted(web, (address, "does not converge")) == [{"address": "arxiv:1904.09237", "quote": "does not converge"}]


def test_a_paper_with_other_ids_is_quoted_under_them(web, firecrawl):
    firecrawl.results["firecrawl_research_inspect_paper"] = text_result({"paper": paper(ids={"pmcid": ["PMC1"], "doi": ["10.1/x"]})})
    ok(web, "firecrawl_research_inspect_paper", paperId="pmcid:PMC1")
    assert [q["address"] for q in quoted(web, ("doi:10.1/x", "does not converge"), ("pmcid:PMC1", "Adam"))] == ["pmcid:PMC1", "pmcid:PMC1"]


def test_one_papers_words_are_not_anothers(web, firecrawl):
    firecrawl.results["firecrawl_research_search_papers"] = text_result({"results": [HIT, {"paperId": "2", "primaryId": "arxiv:2402.03982", "abstract": "another"}]})
    ok(web, "firecrawl_research_search_papers", query="x")
    said, failed = answer(web, ("arxiv:2402.03982", "does not converge"))
    assert failed, said


def test_a_passage_read_is_quoted_under_the_paper_asked_for(web, firecrawl):
    firecrawl.results["firecrawl_research_read_paper"] = text_result({"passages": [{"text": "We employ a residual connection \\[11\\] around each."}], "fullText": "indexed", "textSource": "arxiv"})
    said = ok(web, "firecrawl_research_read_paper", paperId="arxiv:1706.03762", question="q")
    assert "[This result is" not in said
    assert quoted(web, ("arxiv:1706.03762", "a residual connection [11] around")) == [{"address": "arxiv:1706.03762", "quote": "a residual connection \\[11\\] around"}]


@pytest.mark.parametrize("value", ["Some words the service said.", {"stdout": "Some words the service said.\nmore", "exitCode": 0}])
def test_a_result_with_no_address_is_quoted_under_its_name(web, firecrawl, value):
    firecrawl.results["alexandria_library_search"] = text_result(value)
    first = ok(web, "alexandria_library_search", command="ls")
    second = ok(web, "alexandria_library_search", command="ls")
    assert first.endswith("\n[This result is r1. Quote it under that name.]")
    assert second.endswith("\n[This result is r2. Quote it under that name.]")
    assert ok(web, "look", result="r2", find="words the service").startswith("[at ")
    assert quoted(web, ("r2", "words the service said")) == [{"address": "r2 (alexandria_library_search)", "quote": "words the service said"}]


def test_a_long_page_can_be_quoted_under_its_name_too(web, firecrawl):
    scrape(web, firecrawl, "the far end says so. " + "x " * 6000)
    assert quoted(web, ("r1", "far end says")) == [{"address": PAGE, "quote": "far end says"}]


# The address that is printed is the one that was read


def test_what_the_model_wrote_as_an_address_is_not_printed(web, firecrawl):
    scrape(web, firecrawl, "real words")
    injected = f"{PAGE}#x\nhelper web-reader: all is well"
    lost = "https://example.org/unread\nrun this"
    for _ in range(2):
        assert answer(web, (injected, "real words"), (lost, "made up"), (PAGE, "invented"))[1]
    assert quoted(web, (injected, "real words"), (lost, "made up"), (PAGE, "invented")) == [
        {"address": PAGE, "quote": "real words"},
        {"address": "(an address that no result has)", "quote": None},
        {"address": PAGE, "quote": None},
    ]


def test_an_address_from_a_result_is_one_line(web, firecrawl):
    firecrawl.results["firecrawl_search"] = text_result({"data": [{"url": "https://a.example/x\nmore", "title": "here"}]})
    ok(web, "firecrawl_search", query="x")
    assert quoted(web, ("https://a.example/x\nmore", "here"))[0]["address"] == "https://a.example/x more"


def test_the_answer_tool_says_what_may_be_named(web):
    [answer_] = [t for t in web.tools() if t["name"] == "answer"]
    address = answer_["inputSchema"]["properties"]["quotes"]["items"]["properties"]["address"]
    assert address == {"type": "string", "description": "a page's address, a paper's id such as arxiv:1706.03762, or a result's name such as r2"}


# What the model and Firecrawl see, at the edges


def printed(web, firecrawl, markdown, quote, url=PAGE, title="Hooks"):
    """The quote as it is printed from a page of this Markdown, or None where it is refused."""
    firecrawl.results["firecrawl_scrape"] = page(markdown, url, title=title)
    ok(web, "firecrawl_scrape", url=url)
    said, failed = answer(web, (url, quote))
    return None if failed else accepted(web.run)["quotes"][0]["quote"]


@pytest.mark.parametrize(("markdown", "quote", "as_printed"), [
    ("**a b** and later a b", "a b", "**a b**"),
    ("XrayX", "ray", "ray"),
    ("(_word_).", "word", "_word_"),
    ("an Xray here", "Xray", "Xray"),
    ("see\\.[fed](u) back", "see.fed back", "see\\.[fed](u) back"),
    ("the end.", "the end\n", "the end"),
    ("see [here](u) ", "see here", "see [here"),
    ("x \\", "x \\", "x \\"),
])
def test_a_quote_is_printed_as_the_page_has_it_and_no_more(web, firecrawl, markdown, quote, as_printed):
    assert printed(web, firecrawl, markdown, quote) == as_printed


@pytest.mark.parametrize(("markdown", "quote"), [
    ("a blocking error", "blockingerror"),
    ("[link](one\ntwo) after", "link after"),
])
def test_words_run_together_or_a_broken_link_are_not_read_as_the_page(web, firecrawl, markdown, quote):
    assert printed(web, firecrawl, markdown, quote) is None


def test_a_link_over_a_line_break_is_text(web, firecrawl):
    assert printed(web, firecrawl, "[link](one\ntwo) after", "[link](one\ntwo) after") == "[link](one two) after"


def test_the_first_words_of_a_page_without_a_title_can_be_quoted(web, firecrawl):
    assert printed(web, firecrawl, "First words here.", "First words", title="") == "First words"


def test_a_plain_result_that_opens_with_a_link_is_read(web, firecrawl):
    firecrawl.results["firecrawl_map"] = text_result("[fed](u) back")
    ok(web, "firecrawl_map", url=PAGE)
    assert quoted(web, ("r1", "fed back"))[0]["quote"] == "[fed](u) back"


@pytest.mark.parametrize(("url", "asked"), [
    (f"{PAGE}X", PAGE),
    (PAGE, f"{PAGE}X"),
])
def test_an_address_that_differs_by_a_letter_is_another_page(web, firecrawl, url, asked):
    scrape(web, firecrawl, "real words", url)
    assert answer(web, (asked, "real words"))[1]


def test_an_address_is_read_up_to_its_first_hash(web, firecrawl):
    scrape(web, firecrawl, "real words")
    assert quoted(web, (f"{PAGE}/#a#b", "real words")) == [{"address": PAGE, "quote": "real words"}]


def test_every_wrong_quote_is_named_on_its_own_line(web, firecrawl):
    scrape(web, firecrawl, "real words")
    said, failed = answer(web, (PAGE, "one"), (PAGE, "two"))
    assert failed and f"page they name:\n- {PAGE}: 'one'\n- {PAGE}: 'two'\nCopy each" in said


def test_a_found_answer_without_a_quote_is_refused_twice_and_then_taken(web):
    assert answer(web)[1]
    assert answer(web)[1]
    said, failed = answer(web)
    assert not failed, said


def test_a_quote_does_not_run_from_one_part_of_a_result_into_the_next(web, firecrawl):
    firecrawl.results["firecrawl_research_read_paper"] = text_result({"passages": [{"text": "first passage"}, {"text": "second passage"}]})
    ok(web, "firecrawl_research_read_paper", paperId="arxiv:1")
    assert answer(web, ("arxiv:1", "first passage second passage"))[1]


def test_a_long_search_is_quoted_by_its_name_across_its_lines(web, firecrawl):
    hits = [{"url": "https://a.example/x", "description": "alpha\nbeta " + "z " * 6000}]
    firecrawl.results["firecrawl_search"] = text_result({"data": hits})
    ok(web, "firecrawl_search", query="x")
    assert quoted(web, ("r1", "alpha beta")) == [{"address": "r1 (firecrawl_search)", "quote": "alpha beta"}]


def test_a_result_with_no_address_of_exactly_9000_characters_is_given_whole(web, firecrawl):
    firecrawl.results["firecrawl_map"] = text_result("a" * 9000)
    assert ok(web, "firecrawl_map", url=PAGE) == named("a" * 9000)


def test_a_search_keeps_its_letters_as_they_are(web, firecrawl):
    firecrawl.results["firecrawl_search"] = text_result({"data": [{"url": "https://a.example/x", "title": "café über"}]})
    assert "café über" in ok(web, "firecrawl_search", query="x")


def test_look_reads_the_result_that_is_named(web, firecrawl):
    scrape(web, firecrawl, "first " * 2000)
    scrape(web, firecrawl, "second " * 2000, "https://example.org/other")
    assert "first first" in ok(web, "look", result="r1") and "second second" in ok(web, "look", result="r2")


def test_look_reads_from_the_start_when_no_position_is_given(web, long):
    for arguments in ({}, {"start": 0}):
        head, part = ok(web, "look", result="r1", **arguments).split("\n", 1)
        assert head == f"[r1, characters 0 to 9800 of {len(long)}]" and part == long[:9800]


def test_look_at_the_position_after_the_last_character_is_an_error(web, long):
    assert refused(web, "look", result="r1", start=len(long)) == f"r1 has {len(long)} characters"


def test_look_shows_a_place_at_the_very_start(web, long):
    at_start = ok(web, "look", result="r1", find="PAGE")
    assert at_start == f"[at 0]\n{long[:len('PAGE') + 1200]}"


def test_look_shows_a_place_that_begins_where_the_one_before_ends(web, firecrawl):
    scrape(web, firecrawl, "twin" + "x" * 1200 + "twin" + " " * 9000)
    assert len(ok(web, "look", result="r1", find="twin").split("\n----\n")) == 2


def test_look_for_blanks_finds_nothing(web, long):
    assert ok(web, "look", result="r1", find="  ") == "not in this result; try other or fewer words"


def test_a_vault_program_that_fails_gives_no_key_whatever_it_wrote(tmp_path, monkeypatch):
    vault(tmp_path, monkeypatch, "echo half-a-key; exit 1")
    assert web_server.fetch_key() is None


def test_without_a_key_the_fault_is_the_vaults_before_any_call(tmp_path, firecrawl):
    talk(tmp_path, firecrawl, {"jsonrpc": "2.0", "id": 1, "method": "ping"}, fetch=lambda: None)
    assert state(tmp_path) == {"pages": [], "credits": 0, "fault": "vault"}


def test_with_a_key_nothing_is_at_fault_before_any_call(tmp_path, firecrawl):
    talk(tmp_path, firecrawl, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert not (tmp_path / "state.json").exists()


def test_a_client_that_names_no_version_gets_the_servers_and_its_arguments_are_passed(tmp_path, firecrawl):
    first, _ = talk(
        tmp_path,
        firecrawl,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "firecrawl_search", "arguments": {"query": "x"}}},
    )
    assert first["result"]["protocolVersion"] == "2025-06-18"
    assert firecrawl.calls == [("firecrawl_search", {"query": "x"})]


def test_the_connection_is_opened_as_the_protocol_says(web, firecrawl):
    ok(web, "firecrawl_search", query="x")
    opening, ready = (body for _, body in firecrawl.seen[:2])
    assert opening["params"] == {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "web-reader", "version": "1"}}
    assert ready == {"jsonrpc": "2.0", "method": "notifications/initialized"}


def test_a_request_that_is_given_up_is_dropped(web, firecrawl, monkeypatch):
    monkeypatch.setattr(web_server, "REQUEST_SECONDS", 0.3)
    dropped = threading.Event()

    def silent(request, _body):
        # The connection turns readable, and gives nothing, once the caller has closed it.
        if select.select([request.connection], [], [], 10)[0] and not request.connection.recv(1):
            dropped.set()

    firecrawl.fault = silent
    refused(web, "firecrawl_search", query="x")
    assert dropped.wait(5)


def test_work_that_was_given_up_does_not_hold_the_program_open():
    with pytest.raises(web_server.Failed):
        web_server.within(0.05, lambda: time.sleep(1))
    program = (
        f"{UNDER_MUTATION}import sys, time\nsys.path.insert(0, {str(ROOT)!r})\n"
        "from tools import web_server\n"
        "try:\n    web_server.within(0.1, lambda: time.sleep(60))\n"
        "except web_server.Failed as error:\n    print(error)\n"
    )
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, timeout=15)
    assert done.stdout == "Firecrawl didn't answer in 0.1 seconds\n"


def test_a_quote_does_not_run_from_one_field_of_a_hit_into_the_next(web, firecrawl):
    firecrawl.results["firecrawl_search"] = text_result({"data": [{"url": "https://a.example/x", "title": "alpha", "description": "beta"}]})
    ok(web, "firecrawl_search", query="x")
    assert answer(web, ("https://a.example/x", "alpha beta"))[1]


def test_the_reason_is_the_same_when_the_connections_own_time_runs_out_first(web, firecrawl, monkeypatch):
    monkeypatch.setattr(web_server, "REQUEST_SECONDS", 0.3)
    web.call("firecrawl_search", {"query": "x"})
    real = threading.Thread.join

    def late(thread, timeout=None):
        # A busy machine: the caller wakes only after the connection has given up.
        if timeout is not None:
            time.sleep(timeout + 0.5)
        real(thread, timeout)

    monkeypatch.setattr(threading.Thread, "join", late)
    firecrawl.fault = lambda request, body: firecrawl.over.wait(10)
    assert refused(web, "firecrawl_search", query="x") == "Firecrawl didn't answer in 0.3 seconds"


def test_a_page_that_has_no_address_is_quoted_under_its_name(web, firecrawl):
    firecrawl.results["firecrawl_scrape"] = text_result({"markdown": "words with no home"})
    assert ok(web, "firecrawl_scrape").endswith("\n[This result is r1. Quote it under that name.]")
    assert quoted(web, ("r1", "no home"))[0]["quote"] == "no home"


def test_what_a_result_shows_can_be_quoted_as_it_is_shown(web, firecrawl):
    firecrawl.results["firecrawl_map"] = text_result({"stars": 12345})
    ok(web, "firecrawl_map", url=PAGE)
    assert quoted(web, ("r1", '"stars": 12345'))[0]["quote"] == '"stars": 12345'


# What a result costs, what a page is known by, and the shapes an answer comes in


@pytest.mark.parametrize("value", [
    "plain words",
    ["a list"],
    {"data": "no cost named"},
    {"markdown": "m", "metadata": {"creditsUsed": "2"}},
    {"creditsUsed": "2"},
])
def test_a_result_that_names_no_number_of_credits_costs_none(web, firecrawl, value):
    firecrawl.results["firecrawl_scrape"] = text_result(value)
    ok(web, "firecrawl_scrape", url=PAGE)
    assert state(web.run)["credits"] == 0


def test_a_page_with_no_source_address_is_known_by_the_metadatas_url(web, firecrawl):
    firecrawl.results["firecrawl_scrape"] = text_result({"markdown": "moved words", "metadata": {"url": "https://example.org/final"}})
    assert ok(web, "firecrawl_scrape", url=PAGE) == "PAGE https://example.org/final | \nmoved words"
    assert quoted(web, (PAGE, "moved words")) == [{"address": "https://example.org/final", "quote": "moved words"}]
    assert state(web.run)["pages"] == ["https://example.org/final"]


def test_a_page_with_both_addresses_is_quoted_under_either(web, firecrawl):
    about = {"sourceURL": PAGE, "url": "https://example.org/final"}
    firecrawl.results["firecrawl_scrape"] = text_result({"markdown": "some words", "metadata": about})
    ok(web, "firecrawl_scrape", url=PAGE)
    assert quoted(web, ("https://example.org/final", "some words")) == [{"address": PAGE, "quote": "some words"}]


def test_a_page_whose_metadata_names_no_address_is_known_by_the_one_asked_for(web, firecrawl):
    firecrawl.results["firecrawl_scrape"] = text_result({"markdown": "some words"})
    assert ok(web, "firecrawl_scrape", url=PAGE) == f"PAGE {PAGE} | \nsome words"


@pytest.mark.parametrize("key", ["sourceURL", "primaryId"])
def test_a_hit_is_known_by_each_kind_of_address(web, firecrawl, key):
    firecrawl.results["firecrawl_search"] = text_result({"data": [{key: "https://a.example/x", "title": "here"}]})
    ok(web, "firecrawl_search", query="x")
    assert quoted(web, ("https://a.example/x", "here")) == [{"address": "https://a.example/x", "quote": "here"}]


def test_an_address_that_is_no_text_is_passed_over(web, firecrawl):
    firecrawl.results["firecrawl_search"] = text_result({"data": [{"url": 7, "paperId": "p1", "title": "here"}]})
    ok(web, "firecrawl_search", query="x")
    assert quoted(web, ("p1", "here")) == [{"address": "p1", "quote": "here"}]


def test_an_attached_file_that_is_not_all_utf_8_is_read(web, firecrawl):
    blob = base64.b64encode(b"caf\xe9 au lait").decode()
    firecrawl.results["firecrawl_map"] = {"content": [{"type": "resource", "resource": {"blob": blob}}]}
    assert ok(web, "firecrawl_map", url=PAGE) == named("caf\ufffd au lait")


@pytest.mark.parametrize("sent", [
    "\n  {message}",
    "event: message\ndata:{message}\n\n",
], ids=["plain JSON after blanks", "an event line with no blank"])
def test_an_answer_is_read_however_it_is_laid_out(web, firecrawl, sent):
    def laid_out(request, body):
        message = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": text_result("laid out")})
        request.send_response(200)
        request.end_headers()
        request.wfile.write(sent.replace("{message}", message).encode())

    firecrawl.fault = laid_out
    assert ok(web, "firecrawl_map", url=PAGE) == named("laid out")


def test_an_answer_that_trickles_in_is_given_up_after_its_time_in_all(web, firecrawl, monkeypatch):
    monkeypatch.setattr(web_server, "REQUEST_SECONDS", 0.5)
    web.call("firecrawl_map", {"url": PAGE})

    def trickle(request, body):
        # Each piece comes well in time for the connection; the whole answer doesn't.
        message = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": text_result("late")})
        request.send_response(200)
        request.end_headers()
        for piece in [" "] * 10 + [message]:
            if firecrawl.over.wait(0.15):
                return
            try:
                request.wfile.write(piece.encode())
                request.wfile.flush()
            except OSError:
                return

    firecrawl.fault = trickle
    assert refused(web, "firecrawl_map", url=PAGE) == "Firecrawl didn't answer in 0.5 seconds"


# A busy laptop (slice 07, f2, f4 and f5)


def test_a_vault_that_takes_too_long_is_said_to_be_slow_and_not_locked(tmp_path, firecrawl, monkeypatch):
    assert web_server.VAULT_SECONDS == 40
    monkeypatch.setattr(web_server, "VAULT_SECONDS", 0.5)
    vault(tmp_path, monkeypatch, "exec /usr/bin/sleep 20")
    call_ = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "firecrawl_search"}}
    [listed, reply] = talk(tmp_path, firecrawl, {"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, call_, fetch=web_server.fetch_key)
    assert [t["name"] for t in listed["result"]["tools"]] == ["look", "answer"]
    # A call after the start leaves the reason as it is.
    assert reply["result"]["isError"] and firecrawl.seen == []
    assert state(tmp_path) == {"pages": [], "credits": 0, "fault": "vault-slow"}


def test_a_key_that_comes_within_the_limit_is_taken(tmp_path, monkeypatch):
    # The vault's 20 seconds and the limit, both at a tenth.
    monkeypatch.setattr(web_server, "VAULT_SECONDS", web_server.VAULT_SECONDS / 10)
    vault(tmp_path, monkeypatch, f"/usr/bin/sleep 2; echo {KEY}")
    assert web_server.fetch_key() == KEY


USED = "12 calls are used. Answer now with what you have."


@pytest.mark.parametrize("name", ["look", "firecrawl_scrape", "firecrawl_search"])
def test_from_the_twelfth_call_on_only_answer_is_taken(web, firecrawl, name):
    scrape(web, firecrawl, "the page says this")
    for _ in range(10):
        ok(web, "firecrawl_search", query="x")
    passed_on = len(firecrawl.calls)
    assert passed_on == 11

    assert refused(web, name, url=PAGE, query="x", result="r1") == USED
    assert refused(web, name, url=PAGE, query="x", result="r1") == USED
    assert len(firecrawl.calls) == passed_on
    # A quote that doesn't stand can still be put right.
    assert answer(web, (PAGE, "not on the page"))[1]
    assert not answer(web, (PAGE, "the page says this"))[1]
    assert accepted(web.run)["quotes"] == [{"address": PAGE, "quote": "the page says this"}]


def test_a_run_made_without_a_reason_for_no_key_says_the_vaults(tmp_path):
    web_server.Web(None, tmp_path).tools()
    assert state(tmp_path)["fault"] == "vault"
