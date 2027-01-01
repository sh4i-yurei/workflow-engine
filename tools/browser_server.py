#!/usr/bin/python3
"""The browser helper's server: all that its session can reach.

A stdio MCP server in front of Playwright's, which runs with the browser in a sandbox that has
no network. It offers a fixed list of Playwright's tools, keeps the pictures that their answers
hold, and runs the gate, the sandbox's only way out. Nothing that Playwright asks reaches the
session.

It is started as ``browser_server.py RUN INSTALLED PICTURES SITE...``, and leaves in the folder
RUN what the run has come to: ``state.json``.
"""

import base64
import binascii
import ctypes
import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import threading
from contextlib import suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import site_gate  # noqa: E402

PROTOCOL = "2025-06-18"
# The tools of Playwright's server that are passed on. One it adds isn't offered.
ALLOWED = tuple(
    f"browser_{name}"
    for name in (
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
# A call of one of these that succeeds has opened a page.
OPENS = ("browser_navigate", "browser_navigate_back", "browser_tabs")
PNG = b"\x89PNG\r\n\x1a\n"
PICTURE_BYTES = 10 * 1024 * 1024
PICTURES = 10
# The longest side a picture of the full page may have, and what asks Playwright for the
# page's size beforehand. A longer one fills the sandbox's memory, and nobody can read it.
SIDE = 8000
PAGE_SIZE = "() => [document.documentElement.scrollWidth, document.documentElement.scrollHeight]"
SCROLL = "Scroll with browser_press_key PageDown and take pictures of the window."
# The most distinct hosts that are kept by name; all are counted.
HOSTS = 1000
ENDED = "the browser has ended"
NO_SANDBOX = "the browser's sandbox didn't start"
LIMITS = ("MemoryMax=1G", "MemorySwapMax=0", "TasksMax=400", "OOMPolicy=continue")
SIZE = str(200 * 1024 * 1024)
NODE = "/usr/bin/node-24"

# Runs first in the sandbox: a port of its own loopback that leads to the gate's socket, and
# then the program, with that port in place of PORT.
FORWARDER = """
import socket, subprocess, sys, threading

def pump(source, sink):
    try:
        while data := source.recv(65536):
            sink.sendall(data)
    except OSError:
        pass
    try:
        sink.shutdown(socket.SHUT_WR)
    except OSError:
        pass

listener = socket.create_server(("127.0.0.1", 0), backlog=64)
port = str(listener.getsockname()[1])

def serve():
    while True:
        client, _ = listener.accept()
        gate = socket.socket(socket.AF_UNIX)
        gate.connect(sys.argv[1])
        for source, sink in ((client, gate), (gate, client)):
            threading.Thread(target=pump, args=(source, sink), daemon=True).start()

threading.Thread(target=serve, daemon=True).start()
sys.exit(subprocess.call([argument.replace("PORT", port) for argument in sys.argv[2:]]))
"""


def box_command(installed, sock, forwarder, program=None):
    """The sandbox: limits on memory and processes around a bwrap with no network, no home
    folder and no repository."""
    if program is None:
        program = [
            NODE,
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
    limits = [word for limit in LIMITS for word in ("-p", limit)]
    return [
        "systemd-run", "--user", "--scope", "--quiet", "--collect", *limits,
        "bwrap",
        "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--ro-bind", "/etc/fonts", "/etc/fonts",
        "--ro-bind", "/etc/ld.so.cache", "/etc/ld.so.cache",
        "--proc", "/proc",
        "--dev", "/dev",
        "--size", SIZE, "--tmpfs", "/tmp",
        "--size", SIZE, "--tmpfs", "/out",
        "--ro-bind", str(installed), "/helper",
        "--ro-bind", str(forwarder), "/forward.py",
        "--ro-bind", str(sock), "/gate",
        "--remount-ro", "/",
        "--unshare-all", "--die-with-parent", "--clearenv",
        "--setenv", "HOME", "/tmp",
        "--setenv", "PATH", "/usr/bin:/bin",
        "--chdir", "/out",
        "/usr/bin/python3", "-I", "/forward.py", "/gate", *program,
    ]  # fmt: skip


class Gone(Exception):
    """Playwright's end of the pipe is closed."""


class Playwright:
    """The program in the sandbox, spoken to in MCP."""

    def __init__(self, command):
        self.errors = tempfile.TemporaryFile("w+", errors="replace")
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.errors,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.number = 0

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self.process.stdin.flush()
        except (OSError, ValueError):
            raise Gone from None

    def request(self, method, params):
        """Playwright's reply. What it asks of us meanwhile is answered with an error."""
        self.number += 1
        self.send({"id": self.number, "method": method, "params": params})
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise Gone
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            if "method" in message:
                if "id" in message:
                    self.send(
                        {
                            "id": message["id"],
                            "error": {"code": -32601, "message": "not offered"},
                        }
                    )
            elif message.get("id") == self.number:
                return message

    def start(self):
        # That it can do nothing but call tools: Playwright then never asks for folders.
        reply = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "helper", "version": "1"},
            },
        )
        if "result" not in reply:
            raise Gone
        self.send({"method": "notifications/initialized"})

    def complaint(self):
        self.errors.seek(0)
        return " ".join(self.errors.read().split())[-300:]

    def close(self):
        with suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()
        self.errors.close()


class Run:
    """One run: the browser, its pictures and what the gate turned away."""

    def __init__(self, run, pictures):
        self.run, self.pictures = Path(run), Path(pictures)
        self.playwright = None
        # The gate's threads write the state too.
        self.lock = threading.Lock()
        self.refused, self.refusals, self.unreached = {}, 0, {}
        self.kept, self.opened, self.ended, self.fatal = [], False, False, None
        if (self.run / "state.json").exists():
            self.take_up(json.loads((self.run / "state.json").read_text()))
        self.write()

    def take_up(self, before):
        """Go on from what an earlier server of this run left. Claude Code starts the server
        again when it was killed; its browser and that browser's pages are gone."""
        self.refused, self.refusals = dict.fromkeys(before["refused"], True), before["refusals"]
        self.unreached = dict.fromkeys(map(tuple, before["unreached"]), True)
        self.kept, self.opened, self.fatal = before["pictures"], before["opened"], before["fatal"]
        self.ended = True

    def write(self):
        state = {
            "refused": list(self.refused),
            "refusals": self.refusals,
            "unreached": list(map(list, self.unreached)),
            "pictures": self.kept,
            "opened": self.opened,
            "ended": self.ended,
            "fatal": self.fatal,
        }
        part = self.run / "state.json.part"
        part.write_text(json.dumps(state))
        part.replace(self.run / "state.json")

    def note(self, kind, host, why=None):
        with self.lock:
            if kind == "refused":
                self.refusals += 1
                if len(self.refused) < HOSTS:
                    self.refused[host] = True
            else:
                self.unreached[host, why] = True
            self.write()

    def start(self, installed, sites):
        """Start the gate and the sandbox. Returns the gate, or None when nothing was started."""
        gate = None
        if self.ended:
            return None
        try:
            gate = site_gate.Gate(
                str(self.run / "gate"),
                site_gate.parse_sites(sites),
                site_gate.own_networks(),
                self.note,
            )
            gate.start()
        except (OSError, ValueError) as error:
            self.fail(str(error))
            return None
        forwarder = self.run / "forward.py"
        forwarder.write_text(FORWARDER)
        try:
            self.playwright = Playwright(
                box_command(Path(installed), self.run / "gate", forwarder)
            )
            self.playwright.start()
        except OSError as error:
            self.fail(f"{NO_SANDBOX}: {error.filename}: {error.strerror}")
        except Gone:
            self.fail(
                f"{NO_SANDBOX}: {self.playwright.complaint() or 'it ended without a word'}"
            )
        return gate

    def fail(self, reason):
        with self.lock:
            self.fatal = reason
            self.write()

    def end(self):
        with self.lock:
            self.ended = True
            self.write()

    def ask(self, method, params):
        """Playwright's reply, or None when there is no browser."""
        if self.fatal or self.ended:
            return None
        try:
            return self.playwright.request(method, params)
        except Gone:
            self.end()
            return None

    def tools(self):
        """The listed tools that Playwright has, as it describes them, without a file name."""
        theirs, params = {}, {}
        while (reply := self.ask("tools/list", params)) is not None:
            result = reply.get("result") or {}
            theirs.update({tool["name"]: tool for tool in result.get("tools", [])})
            if not result.get("nextCursor"):
                break
            params = {"cursor": result["nextCursor"]}
        else:
            return []
        offered = [theirs[name] for name in ALLOWED if name in theirs]
        for tool in offered:
            schema = tool.get("inputSchema", {})
            schema.get("properties", {}).pop("filename", None)
            if "filename" in schema.get("required", []):
                schema["required"].remove("filename")
        return offered

    def too_large(self, arguments):
        """Why a picture of the full page isn't asked for, or None."""
        if not arguments.get("fullPage"):
            return None
        reply = self.ask("tools/call", {"name": "browser_evaluate", "arguments": {"function": PAGE_SIZE}})
        if reply is None:
            # The call for the picture says what became of the browser.
            return None
        size = read_size(reply.get("result"))
        if size is None:
            return f"The page's size can't be read. {SCROLL}"
        for length, way in ((size[1], "tall"), (size[0], "wide")):
            if length > SIDE:
                return f"The page is {length} pixels {way}, and a full-page picture works up to {SIDE}. {SCROLL}"
        return None

    def call(self, name, arguments):
        """The result or the error that the session gets for one call."""
        if name not in ALLOWED:
            return refusal(f"there is no tool {name}")
        arguments = {
            key: value for key, value in arguments.items() if key != "filename"
        }
        if name == "browser_take_screenshot":
            # So the model always sees the picture it takes.
            arguments["type"] = "png"
            if why := self.too_large(arguments):
                return refusal(why)
        reply = self.ask("tools/call", {"name": name, "arguments": arguments})
        if reply is None:
            return refusal(self.fatal or ENDED)
        if "result" not in reply:
            return {"error": reply.get("error")}
        result = reply["result"]
        for content in result.get("content", []):
            if content.get("type") == "image":
                self.keep(content)
        if name in OPENS and not result.get("isError") and not self.opened:
            with self.lock:
                self.opened = True
                self.write()
        return {"result": result}

    def keep(self, content):
        """Keep a picture from an answer itself: nothing is copied out of the sandbox."""
        if len(self.kept) >= PICTURES:
            return
        try:
            data = base64.b64decode(content.get("data", ""), validate=True)
        except (binascii.Error, ValueError, TypeError):
            return
        if (
            len(data) > PICTURE_BYTES
            or len(data) < 24
            or not data.startswith(PNG)
            or data[12:16] != b"IHDR"
        ):
            return
        path = self.pictures / f"{len(self.kept) + 1}.png"
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as file:
            file.write(data)
        with self.lock:
            self.kept.append([str(path), *struct.unpack(">II", data[16:24])])
            self.write()


def read_size(result):
    """The width and height in Playwright's answer to PAGE_SIZE, or None."""
    if not result or result.get("isError"):
        return None
    text = "".join(c.get("text", "") for c in result.get("content", []))
    _, heading, value = text.partition("### Result\n")
    try:
        size, _ = json.JSONDecoder().raw_decode(value)
    except ValueError:
        return None
    # A bool is an int to Python, and no length.
    if not heading or not isinstance(size, list) or len(size) != 2 or any(type(each) is not int for each in size):
        return None
    return size


def refusal(text):
    return {"result": {"content": [{"type": "text", "text": text}], "isError": True}}


def serve(run, lines, out):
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
                "serverInfo": {"name": "browser", "version": "1"},
            }
        elif method == "tools/list":
            reply["result"] = {"tools": run.tools()}
        elif method == "tools/call":
            reply.update(run.call(params.get("name"), params.get("arguments") or {}))
        elif method == "ping":
            reply["result"] = {}
        else:
            reply["error"] = {"code": -32601, "message": "no such method"}
        out.write(json.dumps(reply) + "\n")
        out.flush()


def main(argv, lines=None, out=None):
    folder, installed, pictures, *sites = argv
    run = Run(folder, pictures)
    gate = run.start(installed, sites)
    try:
        serve(run, sys.stdin if lines is None else lines, out or sys.stdout)
    finally:
        if run.playwright:
            run.playwright.close()
        if gate:
            gate.close()
    return 0


if __name__ == "__main__":
    # End with the session that started this, however it ends: PR_SET_PDEATHSIG.
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)
    sys.exit(main(sys.argv[1:]))
