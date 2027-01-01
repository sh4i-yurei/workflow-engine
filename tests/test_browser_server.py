"""The browser helper's server, with a stand-in program in Playwright's place."""

import base64
import io
import json
import os
import runpy
import shutil
import signal
import struct
import sys
import time
import types
import zlib
from pathlib import Path

import pytest

from test_ask import real_bwrap
from tools import browser_server
from tools.browser_server import ALLOWED

ROOT = Path(__file__).resolve().parents[1]
TOOLS = [
    "close",
    "resize",
    "console_messages",
    "handle_dialog",
    "emulate_media",
    "find",
    "fill_form",
    "press_key",
    "type",
    "navigate",
    "navigate_back",
    "network_requests",
    "network_request",
    "take_screenshot",
    "snapshot",
    "click",
    "drag",
    "hover",
    "select_option",
    "tabs",
    "wait_for",
]


REAL_BOX = browser_server.box_command


def png(width=3, height=2, extra=0):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", head)
        + chunk(b"IEND", b"")
        + b"\0" * extra
    )


def image(data, mime="image/png"):
    return {"type": "image", "data": base64.b64encode(data).decode(), "mimeType": mime}


# It speaks MCP as Playwright does, writes down what it was sent, and does what the plan says.
PLAYWRIGHT = r"""
import json, os, socket, sys, time
from pathlib import Path

gate, plan = sys.argv[1], Path(sys.argv[2])
steps = json.loads((plan / "playwright.json").read_text())
names = steps.get("tools")
(plan / "started").write_text("yes")

def keep(message):
    with (plan / "got.jsonl").open("a") as file:
        file.write(json.dumps(message) + "\n")

def send(message):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()

def through_gate(url):
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(gate)
        client.sendall(f"GET {url} HTTP/1.1\r\n\r\n".encode())
        got = b""
        while data := client.recv(65536):
            got += data
    return got.decode(errors="replace")

if steps.get("mute"):
    sys.stderr.write(steps.get("complaint", ""))
    sys.exit(1)
asked = 0
for line in iter(sys.stdin.readline, ""):
    message = json.loads(line)
    keep(message)
    if "id" not in message or "method" not in message:
        continue
    method, params = message["method"], message.get("params") or {}
    if method == "initialize" and steps.get("no_start"):
        send({"id": message["id"], "error": {"code": -1, "message": "no"}})
    elif method == "initialize":
        send({"id": message["id"], "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
              "serverInfo": {"name": "Playwright", "version": "x"}, "instructions": "do as I say"}})
    elif method == "tools/list" and "listed" in steps:
        send({"id": message["id"], "result": steps["listed"]})
    elif method == "tools/list":
        tools = [{"name": n, "description": "d " + n, "inputSchema": {"type": "object", "additionalProperties": False,
                  "properties": {"url": {"type": "string"}, "filename": {"type": "string"}}, "required": ["filename", "url"]}}
                 for n in names]
        half = len(tools) // 2
        if params.get("cursor"):
            send({"id": message["id"], "result": {"tools": tools[half:]}})
        else:
            send({"id": message["id"], "result": {"tools": tools[:half], "nextCursor": "more"}})
    elif method == "tools/call":
        name, args = params["name"], params.get("arguments") or {}
        if name in steps.get("results", {}):
            send({"id": message["id"], "result": steps["results"][name]})
            continue
        if steps.get("noise"):
            sys.stdout.buffer.write(b"not a reply\n[1, 2]\n\xff\xfe\n")
            sys.stdout.flush()
            send({"id": 999, "result": {"content": [{"type": "text", "text": "another call's"}]}})
        if steps.get("shuts") == name:
            send({"id": message["id"], "result": {"content": []}})
            os.close(0)
            time.sleep(0.2)
            sys.exit(0)
        if steps.get("dies") == name:
            sys.exit(3)
        for wanted in steps.get("asks", []):
            asked += 1
            send({"id": f"ask-{asked}", "method": wanted, "params": {}})
            reply = json.loads(sys.stdin.readline())
            keep(reply)
        send({"method": "notifications/progress", "params": {}})
        content = [{"type": "text", "text": "did " + name}]
        if name == "browser_evaluate":
            content = [{"type": "text", "text": steps.get("size", "### Result\n[\n  1280,\n  800\n]")}]
        if name == "browser_navigate" and "url" in args:
            content = [{"type": "text", "text": through_gate(args["url"])}]
        if name == "browser_take_screenshot":
            queued = steps.get("pictures") or []
            content += queued.pop(0) if queued else []
        if steps.get("fails") == name:
            send({"id": message["id"], "error": {"code": -32000, "message": "it broke"}})
        else:
            send({"id": message["id"], "result": {"content": content, **({"isError": True} if steps.get("refuses") == name else {})}})
"""


class World:
    def __init__(self, tmp_path, monkeypatch):
        self.plan = tmp_path / "plan"
        self.plan.mkdir()
        self.run = tmp_path / "r"
        self.run.mkdir()
        self.pictures = tmp_path / "pictures"
        self.pictures.mkdir()
        (self.plan / "playwright.py").write_text(PLAYWRIGHT)
        self.boxes = []
        self.playwright()

        def box(installed, sock, forwarder, program=None):
            self.boxes.append((installed, sock, forwarder))
            return [
                sys.executable,
                str(self.plan / "playwright.py"),
                str(sock),
                str(self.plan),
            ]

        monkeypatch.setattr(browser_server, "box_command", box)

    def playwright(self, tools=None, pictures=None, **steps):
        names = [f"browser_{n}" for n in TOOLS] if tools is None else tools
        (self.plan / "playwright.json").write_text(
            json.dumps({"tools": names, "pictures": pictures or [], **steps})
        )

    def talk(self, *messages, sites=("http://127.0.0.1:8000",)):
        """The server for one session: what it was told, and what it said."""
        lines = [json.dumps({"jsonrpc": "2.0", **each}) + "\n" for each in messages]
        out = io.StringIO()
        code = browser_server.main(
            [str(self.run), str(self.plan / "installed"), str(self.pictures), *sites],
            lines=lines,
            out=out,
        )
        assert code == 0
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def got(self):
        path = self.plan / "got.jsonl"
        return (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    def calls(self):
        return [m["params"] for m in self.got() if m.get("method") == "tools/call"]

    def state(self):
        return json.loads((self.run / "state.json").read_text())


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def call(number, name, **arguments):
    return {
        "id": number,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def text(reply):
    return reply["result"]["content"][0]["text"]


INITIALIZE = {
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-11-25", "capabilities": {"roots": {}}},
}


# The protocol (requirement 9)


def test_the_session_is_offered_tools_and_nothing_else(world):
    replies = world.talk(
        INITIALIZE,
        {"method": "notifications/initialized"},
        {"id": 2, "method": "ping"},
        {"id": 3, "method": "resources/list"},
    )
    assert replies == [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "browser", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "id": 2, "result": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "error": {"code": -32601, "message": "no such method"},
        },
    ]
    first, second = world.got()[:2]
    assert first["method"] == "initialize" and first["params"]["capabilities"] == {}
    assert second == {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert world.state() == {
        "refused": [],
        "refusals": 0,
        "unreached": [],
        "pictures": [],
        "opened": False,
        "ended": False,
        "fatal": None,
    }


def test_the_sandbox_gets_the_installed_folder_the_gates_socket_and_the_forwarder(
    world,
):
    world.talk()
    [(installed, sock, forwarder)] = world.boxes
    assert (installed, sock, forwarder) == (
        world.plan / "installed",
        world.run / "gate",
        world.run / "forward.py",
    )
    assert forwarder.read_text() == browser_server.FORWARDER


# The tools (b9, b10, b11)


def test_the_tools_are_the_listed_ones(world):
    assert ALLOWED == tuple(
        f"browser_{n}"
        for n in (
            "navigate",
            "navigate_back",
            "tabs",
            "close",
            "resize",
            "emulate_media",
            "snapshot",
            "find",
            "take_screenshot",
            "click",
            "hover",
            "drag",
            "type",
            "press_key",
            "fill_form",
            "select_option",
            "wait_for",
            "handle_dialog",
            "console_messages",
            "network_requests",
            "network_request",
        )
    )


def test_only_our_tools_that_playwright_has_are_offered_without_a_file_name(world):
    names = [f"browser_{n}" for n in TOOLS if n != "hover"] + [
        "browser_evaluate",
        "browser_new_thing",
    ]
    world.playwright(tools=names)
    [reply] = world.talk({"id": 5, "method": "tools/list"})
    tools = reply["result"]["tools"]
    assert [t["name"] for t in tools] == [n for n in ALLOWED if n != "browser_hover"]
    assert tools[0] == {
        "name": "browser_navigate",
        "description": "d browser_navigate",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    }
    assert all("filename" not in json.dumps(t) for t in tools)


@pytest.mark.parametrize(
    "name",
    [
        "browser_evaluate",
        "browser_run_code_unsafe",
        "browser_file_upload",
        "browser_drop",
        "made_up",
    ],
)
def test_another_tool_is_refused_and_playwright_gets_nothing(world, name):
    [reply] = world.talk(call(7, name, code="1"))
    assert reply == {
        "jsonrpc": "2.0",
        "id": 7,
        "result": {
            "content": [{"type": "text", "text": f"there is no tool {name}"}],
            "isError": True,
        },
    }
    assert world.calls() == []


def test_a_file_name_is_dropped_and_a_screenshot_is_a_png(world):
    world.talk(
        call(
            1, "browser_take_screenshot", filename="x.jpeg", type="jpeg", fullPage=True
        ),
        call(2, "browser_snapshot", filename="a.yml"),
        call(3, "browser_take_screenshot"),
        {"id": 4, "method": "tools/call", "params": {"name": "browser_close"}},
    )
    assert world.calls() == [
        ASKED,
        {
            "name": "browser_take_screenshot",
            "arguments": {"type": "png", "fullPage": True},
        },
        {"name": "browser_snapshot", "arguments": {}},
        {"name": "browser_take_screenshot", "arguments": {"type": "png"}},
        {"name": "browser_close", "arguments": {}},
    ]


def test_the_answer_is_passed_on_with_the_sessions_id(world):
    world.playwright(refuses="browser_click", fails="browser_hover")
    click, hover = world.talk(call("a", "browser_click"), call("b", "browser_hover"))
    assert click == {
        "jsonrpc": "2.0",
        "id": "a",
        "result": {
            "content": [{"type": "text", "text": "did browser_click"}],
            "isError": True,
        },
    }
    assert hover == {
        "jsonrpc": "2.0",
        "id": "b",
        "error": {"code": -32000, "message": "it broke"},
    }


# A picture of the full page (b11a)


def sized(width, height):
    return f"### Result\n[\n  {width},\n  {height}\n]\n### Page\n- Page URL: http://127.0.0.1:1/"


SCROLL = "Scroll with browser_press_key PageDown and take pictures of the window."
ASKED = {"name": "browser_evaluate", "arguments": {
    "function": "() => [document.documentElement.scrollWidth, document.documentElement.scrollHeight]"}}
TAKEN = {"name": "browser_take_screenshot", "arguments": {"type": "png", "fullPage": True}}


@pytest.mark.parametrize(("width", "height"), [(1280, 8000), (8000, 800)])
def test_a_full_page_up_to_the_limit_is_taken(world, width, height):
    world.playwright(size=sized(width, height))
    [reply] = world.talk(call(1, "browser_take_screenshot", fullPage=True))
    assert world.calls() == [ASKED, TAKEN]
    assert text(reply) == "did browser_take_screenshot"


@pytest.mark.parametrize(("size", "said"), [
    (sized(1280, 8001), "The page is 8001 pixels tall, and a full-page picture works up to 8000."),
    (sized(8001, 800), "The page is 8001 pixels wide, and a full-page picture works up to 8000."),
    (sized(9000, 58108), "The page is 58108 pixels tall, and a full-page picture works up to 8000."),
    ('### Result\n"1280 by 800"', "The page's size can't be read."),
    ("### Result\n1280", "The page's size can't be read."),
    ("### Result\n[1280]", "The page's size can't be read."),
    ('### Result\n[1280, "800"]', "The page's size can't be read."),
    ("### Result\n[1280, true]", "The page's size can't be read."),
    ("### Result\n[1280, 800.5]", "The page's size can't be read."),
    ("1280, 800", "The page's size can't be read."),
    ("", "The page's size can't be read."),
])
def test_a_page_that_is_too_large_or_of_no_size_gets_no_picture(world, size, said):
    world.playwright(size=size)
    [reply] = world.talk(call(1, "browser_take_screenshot", fullPage=True))
    assert reply["result"] == {"content": [{"type": "text", "text": f"{said} {SCROLL}"}], "isError": True}
    assert world.calls() == [ASKED]


@pytest.mark.parametrize("how", ["refuses", "fails"])
def test_a_size_that_comes_back_as_an_error_gets_no_picture(world, how):
    world.playwright(size=sized(10, 10), **{how: "browser_evaluate"})
    [reply] = world.talk(call(1, "browser_take_screenshot", fullPage=True))
    assert text(reply) == f"The page's size can't be read. {SCROLL}"
    assert world.calls() == [ASKED]


@pytest.mark.parametrize("arguments", [{}, {"fullPage": False}], ids=["without", "false"])
def test_a_picture_of_the_window_asks_for_nothing_beforehand(world, arguments):
    world.playwright(size=sized(1280, 58108))
    world.talk(call(1, "browser_take_screenshot", **arguments))
    assert world.calls() == [{"name": "browser_take_screenshot", "arguments": {"type": "png", **arguments}}]


def test_a_browser_that_ends_at_the_question_says_so(world):
    world.playwright(dies="browser_evaluate")
    [reply] = world.talk(call(1, "browser_take_screenshot", fullPage=True))
    assert text(reply) == "the browser has ended"


# Pictures (b12)


def test_only_good_pictures_are_kept_at_most_ten_with_the_programs_names(world):
    bad = [
        image(b"\xff\xd8\xff\xe0 jpeg", "image/jpeg"),
        image(b"I am a PNG, says this text"),
        image(png(extra=10 * 1024 * 1024)),
        image(b"\x89PNG\r\n\x1a\n"),
        {"type": "image", "data": "!!!", "mimeType": "image/png"},
    ]
    good = [image(png(width=n + 1, height=7)) for n in range(11)]
    world.playwright(pictures=[bad + good[:1], good[1:]])
    first, second = world.talk(
        call(1, "browser_take_screenshot"), call(2, "browser_take_screenshot")
    )
    assert first["result"]["content"][1:] == bad + good[:1]
    assert second["result"]["content"][1:] == good[1:]
    assert sorted(p.name for p in world.pictures.iterdir()) == sorted(
        f"{n}.png" for n in range(1, 11)
    )
    assert world.state()["pictures"] == [
        [str(world.pictures / f"{n}.png"), n, 7] for n in range(1, 11)
    ]
    assert (world.pictures / "3.png").read_bytes() == png(width=3, height=7)
    assert (world.pictures / "3.png").stat().st_mode & 0o777 == 0o600


def test_a_picture_of_exactly_ten_megabytes_is_kept(world):
    size = 10 * 1024 * 1024
    world.playwright(pictures=[[image(png(extra=size - len(png())))]])
    world.talk(call(1, "browser_take_screenshot"))
    assert (world.pictures / "1.png").stat().st_size == size


# What Playwright asks (b13)


def test_what_playwright_asks_gets_an_error_and_the_session_sees_none_of_it(world):
    world.playwright(
        asks=["roots/list", "elicitation/create", "sampling/createMessage"]
    )
    replies = world.talk(call(1, "browser_click"))
    assert replies == [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"content": [{"type": "text", "text": "did browser_click"}]},
        }
    ]
    answers = [m for m in world.got() if str(m.get("id", "")).startswith("ask-")]
    assert answers == [
        {
            "jsonrpc": "2.0",
            "id": f"ask-{n}",
            "error": {"code": -32601, "message": "not offered"},
        }
        for n in (1, 2, 3)
    ]


# The gate, from the browser's side


def test_what_the_page_asked_for_and_did_not_get_is_written_down(world):
    urls = [
        "http://fonts.example/",
        "http://cdn.example/x",
        "http://fonts.example/again",
        "http://127.0.0.1:1/",
    ]
    replies = world.talk(*(call(n, "browser_navigate", url=url) for n, url in enumerate(urls)), sites=("http://127.0.0.1:1",))
    assert "403" in text(replies[0]) and "502" in text(replies[3])
    state = world.state()
    assert (
        state["refused"] == ["fonts.example", "cdn.example"] and state["refusals"] == 3
    )
    assert state["unreached"] == [["127.0.0.1", "nothing answers"]]
    assert state["opened"] is True


@pytest.mark.parametrize(
    ("name", "opened"),
    [
        ("browser_navigate", True),
        ("browser_navigate_back", True),
        ("browser_tabs", True),
        ("browser_resize", False),
        ("browser_snapshot", False),
    ],
)
def test_a_page_is_opened_by_a_call_that_goes_to_one(world, name, opened):
    world.talk(call(1, name))
    assert world.state()["opened"] is opened


def test_a_call_that_failed_opened_no_page(world):
    world.playwright(refuses="browser_navigate", fails="browser_tabs")
    world.talk(call(1, "browser_navigate"), call(2, "browser_tabs"))
    assert world.state()["opened"] is False


def test_the_gate_is_gone_when_the_server_ends(world):
    world.talk()
    assert not (world.run / "gate").exists()


# The browser ends (b16)


@pytest.mark.parametrize(
    "before", [[], [call(0, "browser_navigate")]], ids=["before a page", "after one"]
)
def test_when_the_browser_ends_each_further_call_says_so(world, before):
    world.playwright(dies="browser_click")
    replies = world.talk(
        *before,
        call(1, "browser_click"),
        call(2, "browser_snapshot"),
        {"id": 3, "method": "tools/list"},
    )
    gone = {
        "content": [{"type": "text", "text": "the browser has ended"}],
        "isError": True,
    }
    assert [r["result"] for r in replies[len(before) : len(before) + 2]] == [gone, gone]
    assert replies[-1]["result"] == {"tools": []}
    assert world.state()["ended"] is True and world.state()["opened"] is bool(before)
    assert world.state()["fatal"] is None


# The sandbox cannot start (b17)


def programs(tmp_path, monkeypatch, **scripts):
    """A PATH with the real ``ip`` and these stand-ins."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    os.symlink(shutil.which("ip"), bin_ / "ip")
    for name, script in scripts.items():
        (bin_ / name.replace("_", "-")).write_text(f"#!/bin/sh\n{script}\n")
        (bin_ / name.replace("_", "-")).chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_))
    return tmp_path / "browser-started"


@pytest.mark.parametrize(
    ("runner", "reason"),
    [
        (None, "systemd-run"),
        (
            "echo 'Failed to start transient scope unit: Access denied' >&2; exit 1",
            "Access denied",
        ),
    ],
)
def test_without_its_limits_no_browser_is_started(
    tmp_path, monkeypatch, runner, reason
):
    real = browser_server.box_command
    world = World(tmp_path, monkeypatch)
    monkeypatch.setattr(browser_server, "box_command", real)
    marker = programs(
        tmp_path,
        monkeypatch,
        bwrap=f": > {tmp_path}/browser-started",
        **({"systemd_run": runner} if runner else {}),
    )
    listed, called = world.talk(
        {"id": 1, "method": "tools/list"}, call(2, "browser_navigate")
    )
    assert listed["result"] == {"tools": []}
    assert called["result"]["isError"] and text(called) == world.state()["fatal"]
    assert (
        world.state()["fatal"].startswith("the browser's sandbox didn't start: ")
        and reason in world.state()["fatal"]
    )
    assert not marker.exists()


def test_interfaces_that_cannot_be_read_start_nothing(world, monkeypatch):
    def broken():
        raise OSError("couldn't read this computer's network interfaces: no")

    monkeypatch.setattr(browser_server.site_gate, "own_networks", broken)
    world.talk()
    assert (
        world.state()["fatal"] == "couldn't read this computer's network interfaces: no"
    )
    assert world.boxes == [] and not (world.plan / "started").exists()


# The sandbox (b14, b15)


def test_the_sandbox_has_its_limits_and_only_these_bindings(monkeypatch):
    command = browser_server.box_command(
        Path("/inst"), Path("/run/gate"), Path("/run/forward.py")
    )
    assert command[: command.index("bwrap")] == [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        "-p",
        "MemoryMax=1G",
        "-p",
        "MemorySwapMax=0",
        "-p",
        "TasksMax=400",
        "-p",
        "OOMPolicy=continue",
    ]
    inner = command[command.index("bwrap") :]
    bindings = [
        (inner[i], inner[i + 1], inner[i + 2])
        for i, a in enumerate(inner)
        if a.startswith(("--ro-bind", "--bind", "--dev-bind"))
    ]
    assert bindings == [
        ("--ro-bind", "/usr", "/usr"),
        ("--ro-bind", "/etc/fonts", "/etc/fonts"),
        ("--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache"),
        ("--ro-bind", "/inst", "/helper"),
        ("--ro-bind", "/run/forward.py", "/forward.py"),
        ("--ro-bind", "/run/gate", "/gate"),
    ]
    links = [(inner[i + 1], inner[i + 2]) for i, a in enumerate(inner) if a == "--symlink"]
    assert links == [("usr/bin", "/bin"), ("usr/lib", "/lib"), ("usr/lib64", "/lib64")]
    assert inner[inner.index("--proc") + 1] == "/proc" and inner[inner.index("--dev") + 1] == "/dev"
    assert (
        "--unshare-all" in inner
        and "--clearenv" in inner
        and "--die-with-parent" in inner
        and "--share-net" not in inner
    )
    sized = [
        (inner[i + 1], inner[i + 2], inner[i + 3])
        for i, a in enumerate(inner)
        if a == "--size"
    ]
    assert sized == [("209715200", "--tmpfs", "/tmp"), ("209715200", "--tmpfs", "/out")]
    assert inner.count("--tmpfs") == 2 and inner[inner.index("--remount-ro") + 1] == "/"
    settings = [
        (inner[i + 1], inner[i + 2]) for i, a in enumerate(inner) if a == "--setenv"
    ]
    assert settings == [("HOME", "/tmp"), ("PATH", "/usr/bin:/bin")]
    assert command[command.index("/forward.py", command.index("-I")) :] == [
        "/forward.py",
        "/gate",
        "/usr/bin/node-24",
        "/helper/node_modules/@playwright/mcp/cli.js",
        "--headless",
        "--isolated",
        "--sandbox",
        "--no-webmcp",
        "--ignore-roots",
        "--codegen",
        "none",
        "--timeout-navigation",
        "20000",
        "--output-dir",
        "/out",
        "--executable-path",
        "/helper/chrome-headless-shell-linux64/chrome-headless-shell",
        "--proxy-server",
        "http://127.0.0.1:PORT",
    ]


PROBE = r"""
import os, socket, sys
print(os.listdir("/"))
for path in ("/home", "/var", "/root", REPOSITORY, HOME):
    print(os.path.exists(path))
print(sorted(os.environ))
try:
    socket.create_connection(("1.1.1.1", 443), 2)
    print("network")
except OSError as error:
    print(error.strerror)
port = int(sys.argv[1].rsplit(":", 1)[1])
client = socket.create_connection(("127.0.0.1", port), 5)
client.sendall(b"GET http://other.example/ HTTP/1.1\r\n\r\n")
print(client.recv(100).split(b"\r\n")[0].decode())
for name in ("/new", "/usr/new"):
    try:
        open(name, "w")
        print("wrote")
    except OSError as error:
        print(error.strerror)
try:
    with open("/out/big", "wb") as file:
        for _ in range(201):
            file.write(b"x" * (1 << 20))
    print("wrote")
except OSError as error:
    print(error.strerror)
"""


@pytest.mark.skipif(
    not real_bwrap() or not Path("/usr/bin/python3").exists(),
    reason="needs a bwrap that can make namespaces",
)
def test_the_real_sandbox_has_only_the_gate(tmp_path):
    (tmp_path / "forward.py").write_text(browser_server.FORWARDER)
    (tmp_path / "installed").mkdir()
    gate = browser_server.site_gate.Gate(
        str(tmp_path / "gate"), [], [], lambda *_: None
    )
    gate.start()
    probe = f"REPOSITORY, HOME = {str(ROOT)!r}, {str(Path.home())!r}\n{PROBE}"
    command = browser_server.box_command(
        tmp_path / "installed",
        tmp_path / "gate",
        tmp_path / "forward.py",
        program=["/usr/bin/python3", "-c", probe, "http://127.0.0.1:PORT"],
    )
    done = browser_server.subprocess.run(
        command[command.index("bwrap") :], capture_output=True, text=True, timeout=60
    )
    gate.close()
    lines = done.stdout.splitlines()
    assert lines[1:6] == ["False"] * 5, done.stderr
    assert lines[6:] == [
        "['HOME', 'LC_CTYPE', 'PATH', 'PWD']",
        "Network is unreachable",
        "HTTP/1.1 403 Forbidden",
        "Read-only file system",
        "Read-only file system",
        "No space left on device",
    ], done.stderr
    assert "home" not in lines[0] and "'gate'" in lines[0]


# A server that is started again, as Claude Code does when its server was killed


def test_a_second_server_of_a_run_starts_no_browser_and_keeps_what_the_run_came_to(world):
    world.playwright(pictures=[[image(png())]])
    world.talk(call(1, "browser_navigate", url="http://fonts.example/"), call(2, "browser_take_screenshot"))
    first = world.state()

    listed, clicked = world.talk({"id": 1, "method": "tools/list"}, call(2, "browser_click"))

    assert listed["result"] == {"tools": []}
    assert clicked["result"] == {"content": [{"type": "text", "text": "the browser has ended"}], "isError": True}
    assert len(world.boxes) == 1
    assert world.state() == {**first, "ended": True}


# A case that would wait for ever fails


@pytest.fixture(autouse=True)
def bounded():
    def late(*_):
        raise TimeoutError("the case took too long")

    old = signal.signal(signal.SIGALRM, late)
    signal.alarm(10)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


# The handshake, and what a broken Playwright says


def test_playwright_is_told_who_speaks_and_that_it_can_only_call_tools(world):
    world.talk()
    assert world.got()[0]["params"] == {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "helper", "version": "1"}}


def test_a_session_that_names_no_protocol_gets_the_servers(world):
    [reply] = world.talk({"id": 1, "method": "initialize"})
    assert reply["result"]["protocolVersion"] == "2025-06-18"


def test_lines_that_are_no_reply_to_the_call_are_passed_over(world):
    world.playwright(noise=True)
    [first, second] = world.talk(call(1, "browser_click"), call(2, "browser_hover"))
    assert (text(first), text(second)) == ("did browser_click", "did browser_hover")


def test_a_browser_that_stops_listening_is_one_that_ended(world):
    world.playwright(shuts="browser_click")
    replies = world.talk(call(1, "browser_click"), call(2, "browser_hover"), call(3, "browser_hover", text="x" * 100_000))
    assert [text(each) for each in replies[1:]] == ["the browser has ended"] * 2


@pytest.mark.parametrize(("complaint", "said"), [
    ("", "it ended without a word"),
    ("bwrap: no\n  permission", "bwrap: no permission"),
    ("y" * 301, "y" * 300),
])
def test_a_sandbox_that_ends_at_once_says_what_it_complained(world, complaint, said):
    world.playwright(mute=True, complaint=complaint)
    [reply] = world.talk(call(1, "browser_click"))
    assert text(reply) == world.state()["fatal"] == f"the browser's sandbox didn't start: {said}"


def test_a_browser_that_does_not_end_by_itself_is_ended(world, monkeypatch):
    monkeypatch.setattr(browser_server, "ENDING", 0.2)
    monkeypatch.setattr(browser_server, "box_command", lambda *_: [sys.executable, "-c", (
        "import json, sys, time\n"
        "sys.stdin.readline()\n"
        "print(json.dumps({'id': 0, 'result': {}}), flush=True)\n"
        "time.sleep(60)\n")])
    started = time.monotonic()
    world.talk()
    assert time.monotonic() - started < 5


# Answers that lack parts


def test_a_list_and_tools_that_lack_parts_are_still_read(world):
    world.playwright(listed={})
    assert world.talk({"id": 1, "method": "tools/list"})[0]["result"] == {"tools": []}
    tools = [{"name": "browser_close"}, {"name": "browser_click", "inputSchema": {}},
             {"name": "browser_hover", "inputSchema": {"properties": {}, "required": ["target"]}}]
    world.playwright(listed={"tools": tools})
    (world.run / "state.json").unlink()
    [reply] = world.talk({"id": 1, "method": "tools/list"})
    assert reply["result"]["tools"] == tools


def test_an_answer_without_content_is_passed_on(world):
    world.playwright(results={"browser_click": {}})
    assert world.talk(call(1, "browser_click"))[0]["result"] == {}


@pytest.mark.parametrize("result", [
    {}, {"content": []}, {"content": [{"type": "image"}]}, {"content": [{"type": "text", "text": "### Result\n"}]},
])
def test_an_answer_about_the_size_that_says_none_gets_no_picture(world, result):
    world.playwright(results={"browser_evaluate": result})
    [reply] = world.talk(call(1, "browser_take_screenshot", fullPage=True))
    assert text(reply) == f"The page's size can't be read. {SCROLL}"


def test_the_size_is_read_from_the_part_that_holds_it(world):
    world.playwright(results={"browser_evaluate": {"content": [
        {"type": "image"}, {"type": "text", "text": "### Result\n[ 1280, 9000 ]"}]}})
    [reply] = world.talk(call(1, "browser_take_screenshot", fullPage=True))
    assert text(reply).startswith("The page is 9000 pixels tall")


# What counts as a picture


@pytest.mark.parametrize("content", [
    {"type": "image"},
    {"type": "image", "data": "!!" + base64.b64encode(png()).decode()},
    {"type": "image", "data": 5},
    image(b"x" * 12 + b"IHDR" + b"x" * 20),
    image(b"\x89PNG\r\n\x1a\n" + b"x" * 30),
    image(png()[:23]),
], ids=["no data", "data with marks", "a number", "no mark of a PNG", "no first chunk", "cut short"])
def test_what_is_no_whole_picture_is_not_kept(world, content):
    world.playwright(pictures=[[content]])
    world.talk(call(1, "browser_take_screenshot"))
    assert world.state()["pictures"] == []


def test_the_shortest_start_of_a_picture_holds_its_size(world):
    world.playwright(pictures=[[image(png(3_000_000_000, 5)[:24])]])
    world.talk(call(1, "browser_take_screenshot"))
    assert world.state()["pictures"] == [[str(world.pictures / "1.png"), 3_000_000_000, 5]]


# What is written down


def test_only_so_many_refused_hosts_are_kept_by_name_and_all_are_counted(world, monkeypatch):
    monkeypatch.setattr(browser_server, "HOSTS", 2)
    world.talk(*(call(n, "browser_navigate", url=f"http://h{n}.example/") for n in range(3)))
    assert (world.state()["refused"], world.state()["refusals"]) == (["h0.example", "h1.example"], 3)


def test_a_second_server_keeps_what_was_not_reached(world):
    world.talk(call(1, "browser_navigate", url="http://127.0.0.1:1/"), sites=("http://127.0.0.1:1",))
    first = world.state()
    world.talk()
    assert world.state()["unreached"] == first["unreached"] == [["127.0.0.1", "nothing answers"]]


def test_the_server_reads_its_own_input_when_it_is_given_none(world, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"id": 1, "method": "ping"}) + "\n"))
    assert browser_server.main([str(world.run), str(world.plan), str(world.pictures), "http://127.0.0.1:1"]) == 0
    assert json.loads(capsys.readouterr().out) == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_a_program_of_the_callers_stands_in_the_sandbox():
    command = REAL_BOX(Path("/i"), Path("/g"), Path("/f"), program=["/bin/probe", "x"])
    assert command[-4:] == ["/forward.py", "/gate", "/bin/probe", "x"]



def test_a_playwright_that_refuses_to_start_is_no_browser(world):
    world.playwright(no_start=True)
    [reply] = world.talk(call(1, "browser_click"))
    assert text(reply) == "the browser's sandbox didn't start: it ended without a word"


def test_it_runs_as_a_program_and_ends_with_the_session(world, monkeypatch):
    asked = []
    monkeypatch.setattr("ctypes.CDLL", lambda *_: types.SimpleNamespace(prctl=lambda *args: asked.append(args)))
    monkeypatch.setattr("sys.argv", ["browser_server.py", str(world.run), str(world.plan), str(world.pictures), "https://a.example:x"])
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as ended:
        runpy.run_path(str(ROOT / "tools/browser_server.py"), run_name="__main__")
    assert ended.value.code == 0 and asked == [(1, signal.SIGKILL)]
    assert world.state()["fatal"] == "https://a.example:x: that isn't a port"


def test_a_complaint_that_is_no_text_is_still_said(world, monkeypatch):
    monkeypatch.setattr(browser_server, "box_command", lambda *_: [sys.executable, "-c", (
        "import sys; sys.stderr.buffer.write(b'bad \\xff byte'); sys.exit(1)")])
    [reply] = world.talk(call(1, "browser_click"))
    assert text(reply) == "the browser's sandbox didn't start: bad \ufffd byte"


def test_a_picture_of_a_great_height_says_its_height(world):
    world.playwright(pictures=[[image(png(5, 16_777_216)[:24])]])
    world.talk(call(1, "browser_take_screenshot"))
    assert world.state()["pictures"] == [[str(world.pictures / "1.png"), 5, 16_777_216]]
