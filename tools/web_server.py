#!/usr/bin/python3
"""The reading server of the web reader: all that its session can reach.

A stdio MCP server in front of Firecrawl's own. It offers a fixed list of Firecrawl's tools,
keeps what they return, hands a long result out in parts (``look``) and takes the answer
(``answer``) only when its quotes stand in the pages they name. It alone holds the key.

It is started as ``web_server.py RUN``, and leaves in the folder RUN what the run has come to:
``state.json`` and, once an answer is accepted, ``answer.json``.
"""

import base64
import binascii
import ctypes
import http.client
import itertools
import json
import re
import signal
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

URL = "https://mcp.firecrawl.dev/v2/mcp"
ITEM = "Firecrawl API key"
PROTOCOL = "2025-06-18"
# The tools of Firecrawl's server that are passed on. One it adds isn't offered.
ALLOWED = (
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
)
# What a scrape may not ask for.
DROPPED = ("profile", "alexandria", "webhook", "actions")
# One read of the key took 12 seconds on a busy laptop, and calls side by side take longer.
VAULT_SECONDS = 40
# From this call of a run on, only answer is taken. That leaves the session turns for the
# answer and for putting a quote right before its turns are used up.
CALLS = 12
REQUEST_SECONDS = 45
# The most one run spends, in Firecrawl's credits.
CREDITS = 20
# A result up to SHOWN characters is given whole, and of a longer one the first PART.
SHOWN = 9000
PART = 5000
# What one reply of look holds: up to PLACES places, or WINDOW characters from a position.
PLACES = 5
BEFORE = 600
AFTER = 1200
WINDOW = 9800
# How often an answer is refused for its quotes before it is taken as it is.
REFUSALS = 2

SHAPE = "refused: give found as true or false, answer as text, and quotes as a list of address and quote."
NO_CREDITS = "Firecrawl refused: the credits are used up (402)"
TOO_MANY = "Firecrawl refused: too many requests (429)"
STATUSES = {402: NO_CREDITS, 429: TOO_MANY}
UNKNOWN_ADDRESS = "(an address that no result has)"
PUNCTUATION = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"


class Failed(Exception):
    """A call to Firecrawl gave no result; the text says why in plain words."""


def fetch_key():
    """Firecrawl's key from the vault, on a pipe, or None when the vault gives none.

    A vault that doesn't answer in time raises ``subprocess.TimeoutExpired``: that it is
    locked is something only an answer of its own says.
    """
    try:
        done = subprocess.run(
            ["vault-run", "--stdin", ITEM, "--", "cat"],
            capture_output=True,
            text=True,
            timeout=VAULT_SECONDS,
            check=True,
        )
    except subprocess.TimeoutExpired:
        raise
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None


def within(seconds, work):
    """The result of ``work``, which is given up after that many seconds."""
    outcome = []

    def run():
        try:
            outcome.append((work(), None))
        except Exception as error:
            outcome.append((None, error))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if not outcome:
        raise Failed(f"Firecrawl didn't answer in {seconds} seconds")
    value, error = outcome[0]
    if error:
        raise error
    return value


def refusal_in(text):
    """The plain words for a refusal of Firecrawl's own, told by its wording, or None. A
    number alone says nothing: a page's own error can hold 402 or 429."""
    if re.search(r"insufficient credits|payment required: insufficient|mcp_credits_exhausted", text, re.IGNORECASE):
        return NO_CREDITS
    if re.search(r"rate limit exceeded|concurrency limit reached", text, re.IGNORECASE):
        return TOO_MANY
    return None


class Firecrawl:
    """Firecrawl's MCP server, asked over HTTP."""

    def __init__(self, url, key):
        self.url, self.key = url, key
        self.session, self.numbers, self.opened = None, itertools.count(), False

    def hidden(self, text):
        """A text without the key, should Firecrawl repeat it."""
        return text.replace(self.key, "[key]")

    def post(self, message):
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "mcp-protocol-version": PROTOCOL,
        }
        if self.session:
            headers["mcp-session-id"] = self.session
        request = urllib.request.Request(self.url, json.dumps(message).encode(), headers)
        with urllib.request.urlopen(request, timeout=REQUEST_SECONDS) as answer:
            self.session = answer.headers.get("mcp-session-id") or self.session
            return answer.read().decode()

    def send(self, message):
        try:
            return within(REQUEST_SECONDS, lambda: self.post(message))
        except urllib.error.HTTPError as error:
            raise Failed(STATUSES.get(error.code, f"Firecrawl answered {error.code}")) from None
        except TimeoutError:
            # The connection's own time, as long as the wait's, can be up first.
            raise Failed(f"Firecrawl didn't answer in {REQUEST_SECONDS} seconds") from None
        except UnicodeError:
            raise Failed("Firecrawl sent an answer that can't be read") from None
        except (OSError, http.client.HTTPException):
            raise Failed("Firecrawl can't be reached") from None

    def request(self, method, params):
        """The result of one request. The connection is opened by the first one."""
        if not self.opened:
            self.opened = True
            self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL,
                    "capabilities": {},
                    "clientInfo": {"name": "web-reader", "version": "1"},
                },
            )
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        number = next(self.numbers)
        said = self.send({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
        # One JSON object, or an event stream with the answer on one of its data lines.
        lines = [said] if said.lstrip().startswith("{") else [line[5:] for line in said.splitlines() if line.startswith("data:")]
        try:
            messages = [json.loads(line) for line in lines]
            [reply] = [each for each in messages if each.get("id") == number]
            if "error" in reply:
                raise Failed(self.hidden(f"Firecrawl refused the call: {reply['error'].get('message')}"))
            return dict(reply["result"])
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Failed("Firecrawl sent an answer that can't be read") from None


# What Firecrawl returns


def flatten(content):
    """The text of a result's content. A result too large for one text comes as an attached
    file, with a preview that is left out."""
    parts = []
    for item in content:
        resource = item.get("resource") or {}
        if item.get("type") == "text" and not item["text"].startswith('{"preview":true'):
            parts.append(item["text"])
        elif resource.get("text"):
            parts.append(resource["text"])
        elif resource.get("blob"):
            try:
                parts.append(base64.b64decode(resource["blob"]).decode(errors="replace"))
            except binascii.Error:
                raise Failed("Firecrawl sent an answer that can't be read") from None
    return "\n".join(parts)


def strings(value):
    """Every text in a piece of JSON."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for each in value.values():
            yield from strings(each)
    elif isinstance(value, list):
        for each in value:
            yield from strings(each)


def identity(value):
    """(the address to print, every address to quote by) for a part of a result that says
    what it is, or (None, []): a page by its URL, a paper by its ids."""
    names = [value.get(key) for key in ("url", "sourceURL", "primaryId")]
    ids = value.get("ids")
    for kind, each in ids.items() if isinstance(ids, dict) else ():
        names += [f"{kind}:{one}" for one in strings(each)]
        if kind == "arxiv":
            names += [f"https://arxiv.org/abs/{one}" for one in strings(each)]
    names.append(value.get("paperId"))
    names = [name for name in names if isinstance(name, str) and name]
    return (names[0] if names else None), names


def entries(value):
    """(address, addresses, texts) for each part of a result that says what it is."""
    if isinstance(value, dict):
        address, names = identity(value)
        if address:
            yield address, names, tuple(strings(value))
            return
        value = list(value.values())
    if isinstance(value, list):
        for each in value:
            yield from entries(each)


def read_result(text, asked):
    """What a result says: (the text to show, [(address, addresses, texts) to quote from],
    the page read or None, the credits)."""
    try:
        value = json.loads(text)
    except ValueError:
        return text, [], None, 0
    if not isinstance(value, dict):
        return text, list(entries(value)), None, 0
    about = value.get("metadata")
    about = about if isinstance(about, dict) else {}
    credits = about.get("creditsUsed", value.get("creditsUsed", 0))
    credits = credits if isinstance(credits, int) else 0
    if isinstance(value.get("markdown"), str):
        address = about.get("sourceURL") or about.get("url") or asked
        title = about.get("title") or ""
        shown = f"PAGE {address} | {title}\n{value['markdown']}"
        names = [name for name in (address, asked, about.get("url")) if isinstance(name, str)]
        records = [(address, names, (f"{title}\n{value['markdown']}",))] if names else []
        return shown, records, address, credits
    # The providers Firecrawl offers to sell along with a search.
    value.pop("tools", None)
    return json.dumps(value, ensure_ascii=False), list(entries(value)), None, credits


# Quotes


def link_parts(text):
    """The positions of a Markdown link or image that aren't its words: the brackets, and
    the address in round brackets."""
    hidden, opened, at = set(), [], 0
    while at < len(text):
        if text[at] == "\\":
            at += 1
        elif text[at] == "[":
            opened.append(at)
        elif text[at] == "]" and opened:
            start = opened.pop()
            end, depth = at + 1, 0
            while end < len(text) and text[end : end + 1] != "\n":
                depth += {"(": 1, ")": -1}.get(text[end], 0)
                if depth <= 0:
                    break
                end += 1
            # Brackets that close again do so inside the text.
            if text[at + 1 : at + 2] == "(" and depth == 0:
                hidden.update(range(at, end + 1))
                hidden.add(start)
                if start and text[start - 1] == "!":
                    hidden.add(start - 1)
                at = end
        at += 1
    return hidden


def emphasis(text, at):
    """Whether the ``*`` or ``_`` at this place is Markdown's emphasis: it touches a word,
    and an underscore isn't inside one."""
    before, after = text[at - 1 : at], text[at + 1 : at + 2]
    if text[at] == "_" and before.isalnum() and after.isalnum():
        return False
    return (before.strip() + after.strip()) != ""


def visible(text):
    """The words of a Markdown text as they read, and for each character of them its place
    in the text. Runs of blanks are one space."""
    hidden = link_parts(text)
    said, places, at = [], [], 0
    while at < len(text):
        char = text[at]
        if at in hidden or char == "`" or (char in "*_" and emphasis(text, at)):
            at += 1
            continue
        following = text[at + 1 : at + 2]
        if char == "\\" and following and following in PUNCTUATION:
            at += 1
            char = following
        if char.isspace():
            if said and said[-1] != " ":
                said.append(" ")
                places.append(at)
        else:
            said.append(char)
            places.append(at)
        at += 1
    if said and said[-1] == " ":
        del said[-1], places[-1]
    return "".join(said), places


def cut_out(quote, texts):
    """The quote as the first of these texts has it, or None."""
    wanted, _ = visible(quote)
    if not wanted:
        return None
    for text in texts:
        said, places = visible(text)
        start = said.find(wanted)
        if start >= 0:
            first, last = places[start], places[start + len(wanted) - 1]
            # The signs that open or close the words belong to them.
            while first and text[first - 1] in "*_`[":
                first -= 1
            while (sign := text[last + 1 : last + 2]) and sign in "*_`":
                last += 1
            return " ".join(text[first : last + 1].split())
    return None


def plain_address(address):
    return address.partition("#")[0].rstrip("/")


# The tools


OWN = [
    {
        "name": "look",
        "description": "Read a part of a long result that was kept. Give find (words that stand together in the text) to get the places around them, or start (a character position).",
        "inputSchema": {
            "type": "object",
            "properties": {"result": {"type": "string", "description": "its name, such as r1"}, "find": {"type": "string"}, "start": {"type": "integer"}},
            "required": ["result"],
        },
    },
    {
        "name": "answer",
        "description": "Give the final answer and end the run. A program checks each quote against the page it names.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "found": {"type": "boolean"},
                "answer": {"type": "string"},
                "quotes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "address": {"type": "string", "description": "a page's address, a paper's id such as arxiv:1706.03762, or a result's name such as r2"},
                            "quote": {"type": "string"},
                        },
                        "required": ["address", "quote"],
                    },
                },
            },
            "required": ["found", "answer", "quotes"],
        },
    },
]


class Web:
    """One run: what was read, what it cost, and the answer.

    Without ``firecrawl`` there was no key, and ``no_key`` says why: ``vault`` for a locked
    one, ``vault-slow`` for one that didn't answer in time.
    """

    def __init__(self, firecrawl, run, no_key="vault"):
        self.firecrawl, self.run, self.no_key = firecrawl, Path(run), no_key
        self.calls = 0
        self.pages, self.credits, self.fault = [], 0, None
        self.kept, self.texts, self.refusals = [], {}, 0

    def note(self):
        self.write("state.json", {"pages": self.pages, "credits": self.credits, "fault": self.fault})

    def write(self, name, value):
        part = self.run / f"{name}.part"
        part.write_text(json.dumps(value))
        part.replace(self.run / name)

    def failed(self, reason):
        self.fault = reason
        self.note()
        return reason, True

    def tools(self):
        """The listed tools that Firecrawl has, as it describes them, and our two."""
        theirs, cursor = {}, None
        try:
            if self.firecrawl is None:
                raise Failed(self.no_key)
            while True:
                result = self.firecrawl.request("tools/list", {"cursor": cursor} if cursor else {})
                theirs.update({tool["name"]: tool for tool in result["tools"]})
                cursor = result.get("nextCursor")
                if not cursor:
                    break
        except Failed as error:
            self.failed(str(error))
        except (KeyError, TypeError):
            self.failed("Firecrawl sent an answer that can't be read")
        return [theirs[name] for name in ALLOWED if name in theirs] + OWN

    def call(self, name, arguments):
        """Run one tool. Returns the text for the model and whether it failed."""
        self.calls += 1
        if self.calls >= CALLS and name != "answer":
            return f"{CALLS} calls are used. Answer now with what you have.", True
        if name == "look":
            return self.look(**{key: arguments.get(key) for key in ("result", "find", "start")})
        if name == "answer":
            return self.answer(*(arguments.get(key) for key in ("found", "answer", "quotes")))
        if name not in ALLOWED:
            return f"there is no tool {name}", True
        if self.firecrawl is None:
            return self.failed(self.no_key)
        if self.credits >= CREDITS:
            return f"{CREDITS} credits are used, the most for one run. Answer now with what you have.", True
        if name == "firecrawl_scrape":
            arguments = scrape_arguments(arguments)
        try:
            return self.passed_on(name, arguments)
        except Failed as error:
            return self.failed(str(error))
        except (KeyError, TypeError, AttributeError):
            return self.failed("Firecrawl sent an answer that can't be read")

    def passed_on(self, name, arguments):
        result = self.firecrawl.request("tools/call", {"name": name, "arguments": arguments})
        text = self.firecrawl.hidden(flatten(result["content"]))
        if result.get("isError"):
            # The model gets the error as it is; a refusal of Firecrawl's is also kept
            # in plain words, for the seat when no answer comes.
            self.fault = refusal_in(text)
            self.note()
            return text, True
        shown, records, page, credits = read_result(text, arguments.get("url"))
        # A passage read names no paper: it is the one that was asked for.
        paper = arguments.get("paperId")
        if not records and isinstance(paper, str) and paper:
            records = [(paper, [paper], (shown, *strings(parsed(text))))]
        for address, names, words in records:
            for named in names:
                self.quotable(named, address, *words)
        self.fault = None
        if page and page not in self.pages:
            self.pages.append(page)
        self.credits += credits
        self.note()
        if len(shown) <= SHOWN and records:
            return shown, False
        # A long result is kept for look, and one with no address of its own needs a name
        # to be quoted by.
        self.kept.append(shown)
        number = len(self.kept)
        source = records[0][0] if page and records else f"r{number} ({name})"
        self.quotable(f"r{number}", source, shown, *strings(parsed(text)))
        if len(shown) > SHOWN:
            return f"{shown[:PART]}\n[... this is r{number}, {len(shown)} characters in all. Use look with result r{number} to read more of it.]", False
        return f"{shown}\n[This result is r{number}. Quote it under that name.]", False

    def quotable(self, name, address, *words):
        """Keep words to be quoted under this name; ``address`` is what gets printed."""
        _, texts = self.texts.setdefault(plain_address(name), (" ".join(address.split()), []))
        texts.extend(words)

    def look(self, result, find, start):
        named = re.fullmatch(r"r([1-9][0-9]*)", str(result))
        if not named or int(named[1]) > len(self.kept):
            return f"there is no result {result}", True
        text = self.kept[int(named[1]) - 1]
        if not find:
            start = 0 if start is None else start
            if not isinstance(start, int) or start < 0:
                return "start is a position: a whole number from 0", True
            if start >= len(text):
                return f"{result} has {len(text)} characters", True
            end = min(len(text), start + WINDOW)
            return f"[{result}, characters {start} to {end} of {len(text)}]\n{text[start:end]}", False
        words = r"\s+".join(map(re.escape, str(find).split()))
        places, shown_to = [], 0
        for match in re.finditer(words, text, re.IGNORECASE) if words else ():
            if match.start() < shown_to:
                continue
            shown_to = match.end() + AFTER
            places.append(f"[at {match.start()}]\n{text[max(0, match.start() - BEFORE) : shown_to]}")
            if len(places) == PLACES:
                break
        return "\n----\n".join(places) or "not in this result; try other or fewer words", False

    def answer(self, found, answer, quotes):
        if (self.run / "answer.json").exists():
            return "an answer was already accepted; stop now", True
        if (
            not isinstance(found, bool)
            or not isinstance(answer, str)
            or not answer.strip()
            or not isinstance(quotes, list)
            or not all(isinstance(q, dict) and isinstance(q.get("address"), str) and isinstance(q.get("quote"), str) for q in quotes)
        ):
            return SHAPE, True
        checked, wrong = [], []
        for each in quotes:
            # The address printed is the one a result had, never the model's own text.
            address, texts = self.texts.get(plain_address(each["address"]), (UNKNOWN_ADDRESS, []))
            as_read = cut_out(each["quote"], texts)
            if as_read is None:
                wrong.append(f"- {each['address']}: {each['quote']!r}")
            # None where the quote isn't on the page: only the page's own text is a quote.
            checked.append({"address": address, "quote": as_read})
        if self.refusals < REFUSALS:
            if wrong:
                self.refusals += 1
                listed = "\n".join(wrong)
                return f"refused: these quotes don't stand in the page they name:\n{listed}\nCopy each from a page you read, character by character.", True
            if found and not quotes:
                self.refusals += 1
                return "refused: found is true, so give at least one quote that shows it.", True
        self.write("answer.json", {"found": found, "answer": answer.strip(), "quotes": checked})
        return "accepted. Stop now.", False


def parsed(text):
    """The JSON a text holds, or the text itself."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def scrape_arguments(arguments):
    """What a scrape asks Firecrawl for: the page's Markdown, and nothing that acts."""
    kept = {key: value for key, value in arguments.items() if key not in DROPPED}
    kept["formats"] = ["markdown"]
    parsers = kept.pop("parsers", None)
    if isinstance(parsers, list):
        pdf = [each for each in parsers if each == "pdf" or (isinstance(each, dict) and each.get("type") == "pdf")]
        if pdf:
            kept["parsers"] = pdf
    return kept


# The protocol


def serve(web, lines, out):
    for line in lines:
        message = json.loads(line)
        if "id" not in message:
            continue
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        method, params = message.get("method"), message.get("params") or {}
        if method == "initialize":
            reply["result"] = {
                "protocolVersion": params.get("protocolVersion", PROTOCOL),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "web", "version": "1"},
            }
        elif method == "tools/list":
            reply["result"] = {"tools": web.tools()}
        elif method == "tools/call":
            text, failed = web.call(params.get("name"), params.get("arguments") or {})
            reply["result"] = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "no such method"}
        out.write(json.dumps(reply) + "\n")
        out.flush()


def main(argv, url=URL, fetch=fetch_key, lines=None, out=None):
    try:
        key, no_key = fetch(), "vault"
    except subprocess.TimeoutExpired:
        key, no_key = None, "vault-slow"
    web = Web(Firecrawl(url, key) if key else None, argv[0], no_key)
    if key is None:
        web.failed(no_key)
    serve(web, lines or sys.stdin, out or sys.stdout)
    return 0


if __name__ == "__main__":
    # End with the session that started this, however it ends: PR_SET_PDEATHSIG.
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)
    sys.exit(main(sys.argv[1:]))
