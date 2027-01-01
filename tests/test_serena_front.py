"""The front with real git, a real agent process and a stand-in for bwrap and Serena. The live cases use the real ones."""

import importlib.util
import io
import json
import os
import runpy
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import serena_front as module

STOPS = (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT, signal.SIGTERM)
STAND_IN = Path(__file__).with_name("serena_bwrap.py")


def git(where, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=where,
        check=True,
        capture_output=True,
    )


def put(root, files):
    for name, text in files.items():
        Path(root, name).parent.mkdir(parents=True, exist_ok=True)
        Path(root, name).write_text(text)


def until(true, seconds=10):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.01)


def gone(pid):
    return not Path(f"/proc/{pid}").exists()


class Seat:
    """An agent in a folder of its own, a main checkout, a worktree, and a front spoken to through pipes."""

    def __init__(self, tmp, monkeypatch):
        self.tmp, self.home, self.bin = tmp, tmp / "home", tmp / "bin"
        self.main, self.wt, self.work = tmp / "main", tmp / "wt", tmp / "work"
        self.rules([])
        self.work.mkdir()
        put(self.main, {"src/a.ts": "x\n", "docs/a.md": "x\n"})
        git(self.main, "init", "-q")
        git(self.main, "add", "-A")
        git(self.main, "commit", "-qm", "t")
        git(self.main, "worktree", "add", "-q", str(self.wt))
        self.bin.mkdir()
        (self.bin / "bwrap").write_text(f"#!{sys.executable}\n" + STAND_IN.read_text())
        (self.bin / "bwrap").chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.bin}:{os.environ['PATH']}")
        monkeypatch.setenv("HOME", str(tmp / "other-home"))
        monkeypatch.setattr(module, "PYTHON", Path(sys.executable))
        monkeypatch.setattr(module.support, "MANAGED", tmp / "managed")
        monkeypatch.setattr(module.room, "FOLDER", tmp / "room")
        monkeypatch.setattr(module.room, "KEEP", 0)
        self.agents, self.n = [], 0
        self.agent = self.start_agent()
        read, write = os.pipe()
        self.replies = os.fdopen(read, "rb", buffering=0)  # so that select sees every line that is waiting
        self.front = module.Front(self.agent, os.fdopen(write, "wb"))

    def start_agent(self, program="claude", *flags):
        p = subprocess.Popen(
            [program, "-c", "echo; read x", program, *flags],
            executable="/bin/sh",
            cwd=self.work,
            env={"HOME": str(self.home)},
            stdin=-1,
            stdout=-1,
        )
        p.stdout.readline()
        self.agents.append(p)
        return p.pid

    def rules(self, deny):
        put(
            self.home,
            {".claude/settings.json": json.dumps({"permissions": {"deny": deny}})},
        )

    def send(self, method, params=None):
        self.n += 1
        self.raw(
            {
                "jsonrpc": "2.0",
                "id": self.n,
                "method": method,
                **({} if params is None else {"params": params}),
            }
        )
        return self.n

    def raw(self, message):
        self.front.serve(
            [message if isinstance(message, bytes) else json.dumps(message).encode()]
        )

    def reply(self, within=20):
        assert select.select([self.replies], [], [], within)[0], "no answer"
        return json.loads(self.replies.readline())

    def ask(self, method, params=None):
        asked, got = self.send(method, params), self.reply()
        assert (got["id"], got["jsonrpc"]) == (asked, "2.0")
        return got

    def request(self, name="find_symbol", /, **arguments):
        return self.send(
            "tools/call",
            {
                "name": name,
                "arguments": {
                    k: str(v) if isinstance(v, Path) else v
                    for k, v in arguments.items()
                },
            },
        )

    def call(self, name="find_symbol", /, **arguments):
        asked, got = self.request(name, **arguments), self.reply()
        assert got["id"] == asked
        return got["result"]["content"][0]["text"] if "result" in got else got

    def lines(self, name):
        file = self.bin / name
        return (
            [json.loads(x) for x in file.read_text().splitlines()]
            if file.exists()
            else []
        )

    def starts(self):
        return self.lines("starts")

    def heard(self):
        return [m["params"] for m in self.lines("heard") if m["method"] == "tools/call"]

    def waiting(self):
        until((self.bin / "waiting").exists)

    def go(self):
        (self.bin / "go").touch()


@pytest.fixture
def seat(tmp_path, monkeypatch):
    seat = Seat(tmp_path, monkeypatch)
    yield seat
    seat.go()
    seat.front.end()
    for p in seat.agents:
        p.communicate()


def refused(seat, match, name="find_symbol", **arguments):
    seat.request(name, **arguments)
    got = seat.reply()
    assert (got["id"], got["result"]["isError"]) == (seat.n, True)
    assert match in got["result"]["content"][0]["text"]
    assert seat.heard() == []


def test_70_the_greeting(seat):
    got = seat.ask(
        "initialize",
        {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {}},
    )["result"]
    assert got == {
        "protocolVersion": "2024-11-05",
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "serena", "version": "2.1.0"},
        "instructions": module.INSTRUCTIONS,
    }
    for other in ("2025-03-26", "2030-01-01", None):
        assert (
            seat.ask("initialize", {"protocolVersion": other})["result"][
                "protocolVersion"
            ]
            == "2025-06-18"
        )
    assert seat.ask("ping")["result"] == {}
    seat.raw({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert seat.ask("resources/list")["error"] == {
        "code": -32601,
        "message": "there is no method resources/list",
    }
    assert seat.starts() == []


def test_214_the_agent_and_serena_get_what_they_get_without_the_front(seat):
    """Serena's own values are 150,000 characters, 30 seconds and every answer twice, and an agent isn't told that lines start at 0."""
    told = seat.ask("initialize", {})["result"].get("instructions", "").splitlines()
    for says in (
        "Name the checkout in every call, by its full path. In a build, that is the build's worktree. Give the other paths from there.",
        "Line numbers in Serena's answers start at 0, so add 1 before you report or open a line.",
        "The first answer in a large project can take a few minutes. Wait for it.",
    ):
        assert says in told
    assert told[-1].endswith("Check it with a text search before you rely on it.")
    seat.call(checkout=seat.wt)
    given = seat.starts()[0]["given"]
    settings, context = given["/tmp/serena/serena_config.yml"], given["/tmp/serena/context.yml"]
    assert settings.get("default_max_tool_answer_chars") == 35000
    assert settings.get("ls_specific_settings") == {"typescript": {"indexing_timeout": 240}}
    assert context.get("structured_tool_output", "unset") is False


def test_215_a_session_keeps_the_version_it_started_with(tmp_path, monkeypatch):
    """Each version is installed in a folder of its own, and a link names the newest."""
    for version in ("one", "two"):
        shutil.copytree(Path(module.__file__).parent, tmp_path / version)
    link = tmp_path / "current"
    link.symlink_to("one")
    spec = importlib.util.spec_from_file_location("front_of_a_version", link / "serena_front.py")
    started = importlib.util.module_from_spec(spec)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(started)
    monkeypatch.setitem(globals(), "module", started)
    (tmp_path / "seat").mkdir()
    seat = Seat(tmp_path / "seat", monkeypatch)
    try:
        link.unlink()
        link.symlink_to("two")
        assert seat.call(checkout=seat.wt) == "did None é"
        ran = [word for start in seat.lines("reads") + seat.starts() for word in start["command"] if word.startswith(str(tmp_path)) and word.endswith((".py", ".cjs"))]
        assert ran and all(word.startswith(f"{tmp_path}/one/") for word in ran), ran
    finally:
        seat.go()
        seat.front.end()
        for p in seat.agents:
            p.communicate()


def test_71_every_tool_asks_for_the_checkout(seat):
    a, b = seat.send("tools/list", {}), seat.send("tools/list")  # two at once
    got = {r["id"]: r["result"]["tools"] for r in (seat.reply(), seat.reply())}
    assert got[a] == got[b]
    assert len(got[a]) == 2, got
    find, bare = got[a]
    assert find["description"] == "d"
    assert list(find["inputSchema"]["properties"]) == ["checkout", "name"]
    assert find["inputSchema"]["properties"]["checkout"] == {
        "type": "string",
        "description": "The full path of the checkout to work in. In a build, that is the build's worktree.",
    }
    assert (find["inputSchema"]["required"], bare["inputSchema"]["required"]) == (
        ["checkout", "name"],
        ["checkout"],
    )
    until(lambda: all(gone(s["pid"]) for s in seat.starts()))
    assert ["--project" in s["command"] for s in seat.starts()] == [False, False]
    assert [s["flags"][s["flags"].index("--chdir") + 1] for s in seat.starts()] == ["/tmp", "/tmp"]
    (seat.bin / "fail").touch()
    assert seat.ask("tools/list")["error"] == {
        "code": -32603,
        "message": "Serena stopped during this call (exit code 4). The next call starts it again",
    }


def test_72_a_checkout_that_is_not_named_well(seat):
    say = "name the checkout by its full path, such as /home/me/project"
    refused(seat, say)
    refused(seat, say, checkout="wt")
    refused(seat, say, checkout=7)
    refused(seat, f"there is no folder {seat.tmp}/gone", checkout=seat.tmp / "gone")
    refused(
        seat,
        f"{seat.work} isn't in a git checkout: git rev-parse failed: fatal: not a git repository",
        checkout=seat.work,
    )
    refused(
        seat,
        f"{seat.wt}/src is a folder inside a checkout. Name the checkout itself, {seat.wt}, and give paths from there",
        checkout=seat.wt / "src",
    )
    refused(
        seat,
        "isn't in a git checkout: git rev-parse failed: fatal: this operation must be run in a work tree",
        checkout=seat.main / ".git",
    )
    refused(seat, "", checkout="/a\0b")
    refused(seat, "", checkout="/\ud800")
    assert seat.starts() == []


def test_73_a_checkout_with_no_code(seat):
    git(seat.tmp, "init", "-q", "notes")
    put(seat.tmp / "notes", {"a.md": "x", "src.ts/a.txt": "x", ".gitignore": "built.js\n", "built.js": "x"})
    refused(
        seat,
        f"{seat.tmp}/notes has no TypeScript, JavaScript or Python file, so there is nothing to look up",
        checkout=seat.tmp / "notes",
    )


def test_74_renames_only_in_a_worktree(seat):
    refused(
        seat,
        f"nothing changed: {seat.main} is a main checkout, and renames are only made in a worktree",
        "rename_symbol",
        checkout=seat.main,
    )
    git(
        seat.main,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(seat.main),
        "sub",
    )
    refused(seat, "sub is a main checkout", "rename_symbol", checkout=seat.main / "sub")
    assert seat.call("rename_symbol", checkout=seat.wt, do="it") == "did it é"
    assert seat.call(checkout=seat.main) == "did None é"


@pytest.mark.parametrize("file", ["README.md", "package.json", "src/App.vue", "Makefile", "src"])
def test_208_diagnostics_of_a_file_that_is_not_code(seat, file):
    refused(seat, f"{file} wasn't checked: Serena checks only TypeScript, JavaScript and Python files", "get_diagnostics_for_file", checkout=seat.wt, relative_path=file)


def test_209_other_calls_reach_serena_whatever_the_file(seat):
    for name, file in [("get_diagnostics_for_file", "src/a.ts"), ("get_diagnostics_for_file", "a.pyi"), ("find_symbol", "README.md"), ("get_diagnostics_for_file", None), ("get_diagnostics_for_file", 3)]:
        seat.request(name, checkout=seat.wt, **({} if file is None else {"relative_path": file}))
        assert not seat.reply()["result"].get("isError")
        assert (seat.heard()[-1]["name"], seat.heard()[-1]["arguments"].get("relative_path")) == (name, file)


def test_75_what_serena_is_asked(seat):
    (seat.tmp / "link").symlink_to(seat.wt)
    assert seat.call(checkout=seat.tmp / "link", name="n", do="x") == "did x é"
    asker = {"rules": []}
    assert seat.heard() == [{"name": "find_symbol", "arguments": {"name": "n", "do": "x"}, "_meta": {"workflow-engine/asker": asker}}]
    seat.rules(["Edit(~/a/**)", "Bash(rm *)"])  # the rules are read again for each call
    put(seat.work, {".claude/settings.json": '{"permissions": {"deny": ["Read(~/b)", "Edit(~/a/**)"]}}'})
    seat.call(checkout=seat.wt)
    rules = seat.heard()[1]["_meta"]["workflow-engine/asker"]["rules"]
    assert sorted(rules) == [[f"{seat.home}/a/**", "Edit(~/a/**)"], [f"{seat.home}/b", "Read(~/b)"]]
    (seat.home / "link").symlink_to(seat.wt)  # the view doesn't hold this link, so its target goes along
    seat.rules(["Edit(~/link/src/a.ts)"])
    put(seat.work, {".claude/settings.json": "{}"})
    seat.call(checkout=seat.wt)
    rules = seat.heard()[2]["_meta"]["workflow-engine/asker"]["rules"]
    assert [f"{seat.wt}/src/a.ts", "Edit(~/link/src/a.ts)"] in rules
    assert len(seat.starts()) == 1


@pytest.mark.parametrize("which", ["wt", "main"])
def test_76_the_view(seat, monkeypatch, which):
    monkeypatch.setenv("SECRET", "x")
    root = str(getattr(seat, which))
    seat.call(checkout=root)
    assert len(seat.starts()) == 1
    (start,), home, tools = (
        seat.starts(),
        str(module.HOME),
        str(Path(module.__file__).parent),
    )
    common = str(seat.main / ".git")
    cache, ignore = f"{home}/.cache/uv", f"{home}/.config/git/ignore"
    shown = [
        *("/usr", "/etc/ld.so.cache", "/etc/alternatives"),
        *(f"{home}/.local/share/uv/tools/serena-agent", f"{home}/.local/share/uv/python"),
        *(f"{home}/.local/bin/uv", f"{home}/.local/bin/uvx", tools),
    ]
    assert start["flags"] == [
        *("--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"),
        *("--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin"),
        *("--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64"),
        *(word for path in shown for word in ("--ro-bind", path, path)),
        *("--overlay-src", cache, "--tmp-overlay", cache),
        *("--ro-bind-try", ignore, ignore),
        *(
            "--ro-bind",
            common,
            common,
            "--bind" if which == "wt" else "--ro-bind",
            root,
            root,
        ),
        *(
            "--dir",
            "/tmp/serena/project",
            "--ro-bind",
            f"{home}/.config/serena/language_servers",
            "/tmp/serena/language_servers",
        ),
        *(
            "--file",
            "FD",
            "/tmp/serena/serena_config.yml",
            "--file",
            "FD",
            "/tmp/serena/context.yml",
            "--file",
            "FD",
            "/tmp/serena/project/project.yml",
        ),
        *("--remount-ro", "/", "--unshare-pid", "--unshare-net", "--die-with-parent", "--chdir", root),
    ]
    assert start["command"] == [
        *(
            sys.executable,
            "-I",
            f"{tools}/serena_adapter.py",
            "start-mcp-server",
            "--context",
            "/tmp/serena/context.yml",
            "--project",
            root,
        ),
        *("--agent-interface", "tools", "--enable-web-dashboard", "false"),
    ]
    env = {k: v for k, v in start["env"].items() if k != "LC_CTYPE"}  # Python's own
    assert env == {
        **{
            "PATH": f"{home}/.local/bin:/usr/bin",
            "HOME": home,
            "LANG": "C.UTF-8",
            "SERENA_HOME": "/tmp/serena",
        },
        **{"SERENA_USAGE_REPORTING": "false", "UV_OFFLINE": "1", "UV_TOOL_DIR": "/tmp/serena/uv", "TYPESCRIPT_MEMORY": "1024"},
    }
    given = start["given"]
    assert given["/tmp/serena/project/project.yml"] == {
        "project_name": "checkout",
        "language_servers": ["typescript"],
    }
    assert (
        given["/tmp/serena/serena_config.yml"] == module.SETTINGS
        and given["/tmp/serena/context.yml"] == module.CONTEXT
    )
    assert module.SETTINGS["trusted_project_path_patterns"] == []
    assert start["group"] == start["pid"]
    assert {s.name for s in STOPS} <= set(start["ignored"])


@pytest.mark.parametrize("where", ["wt", "main"])
def test_107_a_program_named_in_the_checkouts_settings_is_not_run(seat, where):
    put(seat.tmp, {"program": f"#!/bin/sh\ntouch {seat.tmp}/ran\n"})
    (seat.tmp / "program").chmod(0o755)
    git(seat.main, "config", "core.fsmonitor", str(seat.tmp / "program"))
    assert seat.call(checkout=getattr(seat, where)) == "did None é"
    assert not (seat.tmp / "ran").exists()


@pytest.mark.parametrize("where", ["wt", "main"])
@pytest.mark.parametrize("setting", ["core.sshCommand", "remote.origin.uploadpack"])
def test_108_a_program_that_would_fetch_what_a_partial_clone_lacks_is_not_run(seat, where, setting):
    put(seat.tmp, {"program": f"#!/bin/sh\ntouch {seat.tmp}/ran\n"})
    (seat.tmp / "program").chmod(0o755)
    root, url = getattr(seat, where), "ssh://nowhere/x" if setting == "core.sshCommand" else f"file://{seat.main}"
    git(root, "update-index", "--add", "--cacheinfo", f"100644,{'1' * 40},new/.gitignore")
    git(root, "update-index", "--skip-worktree", "new/.gitignore")
    put(root, {"new/b.ts": "x\n"})  # git reads the missing ignore file to know whether this one is listed
    settings = {"core.repositoryFormatVersion": "1", "extensions.partialClone": "origin", "remote.origin.promisor": "true"}
    for name, value in (settings | {"remote.origin.url": url, setting: str(seat.tmp / "program")}).items():
        git(seat.main, "config", name, value)
    assert seat.call(checkout=root) == "did None é"
    assert not (seat.tmp / "ran").exists()


def test_77_a_language_that_appears_later(seat):
    seat.call(checkout=seat.wt)
    put(seat.wt, {"tool.py": "x = 1\n"})
    seat.call(checkout=seat.wt)
    (seat.wt / "tool.py").unlink()
    seat.call(checkout=seat.wt)
    assert [
        s["given"]["/tmp/serena/project/project.yml"]["language_servers"]
        for s in seat.starts()
    ] == [["typescript"], ["typescript", "python"]]
    assert gone(seat.starts()[0]["pid"])


def test_78_a_checkout_the_seat_may_not_read(seat):
    rule = f"Read(/{seat.wt}/**)"
    seat.rules(["Edit(//**)", "Read(//**/.env)", rule])
    refused(seat, f"this seat may not read {seat.wt} ({rule})", checkout=seat.wt)
    (seat.home / "link").symlink_to(seat.wt)
    seat.rules(["Read(~/link/**)"])
    refused(seat, "(Read(~/link/**))", checkout=seat.wt)
    seat.rules([rule])
    refused(seat, f"({rule})", checkout=seat.home / "link")
    shared = f"Read(/{seat.main}/.git/**)"  # git's shared folder is in the view too
    seat.rules([shared])
    refused(seat, f"this seat may not read {seat.wt} ({shared})", checkout=seat.wt)
    seat.rules([f"Read(/{seat.home}/l*/**)"])
    refused(seat, "this seat may not read", checkout=seat.home / "link")
    seat.rules(["Read(./.env)"])
    refused(seat, "cannot read the rule Read(./.env)", checkout=seat.wt)
    seat.rules(["Edit(//**)", "Read(//**/.env)"])
    assert seat.call(checkout=seat.wt) == "did None é"


def test_103_rules_from_the_command_line(seat):
    rule = f"Read(/{seat.wt}/**)"
    seat.front.agent = seat.start_agent("claude", "--settings", json.dumps({"permissions": {"deny": [rule]}}))
    refused(seat, f"this seat may not read {seat.wt} ({rule})", checkout=seat.wt)
    seat.front.agent = seat.start_agent("claude", "--settings", "none.json")
    refused(seat, f"cannot read the settings {seat.work}/none.json", checkout=seat.wt)


def test_79_a_parent_that_is_no_agent(seat):
    seat.front.agent = seat.start_agent("sh")
    refused(seat, "isn't Claude Code or Codex", checkout=seat.wt)


def test_80_two_checkouts_at_once(seat):
    slow = seat.request(checkout=seat.wt, do="wait")
    seat.waiting()
    assert seat.call(checkout=seat.main) == "did None é"
    assert seat.ask("ping")["result"] == {}
    seat.go()
    assert seat.reply()["id"] == slow
    for root in (seat.main, seat.wt):  # each keeps its own Serena
        assert seat.call(checkout=root) == "did None é"
    assert len(seat.starts()) == 2


def test_81_a_cancelled_call_that_was_waiting(seat):
    slow = seat.request(checkout=seat.wt, do="wait")
    seat.waiting()
    dropped = seat.request("rename_symbol", checkout=seat.wt)
    seat.raw(
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": dropped},
        }
    )
    last = seat.request(checkout=seat.wt)
    seat.go()
    assert [seat.reply()["id"], seat.reply()["id"]] == [slow, last]
    assert [m["name"] for m in seat.heard()] == ["find_symbol"] * 2


def test_82_serena_stops(seat):
    assert (
        seat.call(checkout=seat.wt, do="stop")
        == "Serena stopped during this call (exit code 3). The next call starts it again"
    )
    assert seat.call(checkout=seat.wt) == "did None é"
    os.kill(seat.starts()[1]["pid"], signal.SIGKILL)
    until(lambda: seat.front.serenas[str(seat.wt)].p.poll() is not None)
    assert seat.call(checkout=seat.wt) == "did None é"
    assert len(seat.starts()) == 3


def test_83_serena_says_nothing_more(seat, monkeypatch):
    seat.call(checkout=seat.wt)
    monkeypatch.setattr(module, "LIMIT", 0.5)
    assert "Serena stopped during this call (exit code -9)" in seat.call(
        checkout=seat.wt, do="hang"
    )
    monkeypatch.setattr(module, "LIMIT", 300)
    monkeypatch.setattr(module, "ENDS", 0.1)
    assert "Serena stopped during this call (exit code -9)" in seat.call(
        checkout=seat.wt, do="close"
    )


def test_110_the_limit_ends_with_the_answer(seat, monkeypatch):
    seat.call(checkout=seat.wt)
    monkeypatch.setattr(module, "LIMIT", 2)
    assert seat.call(checkout=seat.wt) == "did None é"
    time.sleep(2.5)
    assert seat.call(checkout=seat.wt) == "did None é"
    assert len(seat.starts()) == 1


def test_111_how_serena_is_greeted(seat):
    for _ in range(2):
        seat.call(checkout=seat.wt)
    said = seat.lines("heard")
    assert [m["jsonrpc"] for m in said] == ["2.0"] * 4
    greeting, ready, *calls = said
    assert greeting["method"] == "initialize"
    assert (greeting["params"]["protocolVersion"], greeting["params"]["capabilities"]) == ("2025-06-18", {})
    assert sorted(greeting["params"]["clientInfo"]) == ["name", "version"]
    assert ready == {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert len({m["id"] for m in (greeting, *calls)}) == 3  # an answer is told apart by its number


@pytest.mark.parametrize("again", [False, True])
def test_112_the_end_while_serena_has_not_greeted_back(seat, again):
    def greetings():
        return [m["method"] for m in seat.lines("heard")].count("initialize")

    if again:  # one that has answered a call, stopped, and is being started anew
        seat.call(checkout=seat.wt)
        assert "exit code 3" in seat.call(checkout=seat.wt, do="stop")
    before = greetings()
    (seat.bin / "mute").touch()
    seat.request(checkout=seat.wt)
    until(lambda: greetings() > before)
    ends = end_in_the_background(seat)
    ends.join(10)
    stuck = ends.is_alive()
    if stuck:
        os.kill(seat.starts()[-1]["pid"], signal.SIGKILL)
    assert not stuck


@pytest.mark.parametrize("said", [{"error": {"code": -1, "message": "no"}}, {"result": {}}])
def test_113_a_list_of_tools_that_holds_none(seat, said):
    (seat.bin / "listed").write_text(json.dumps(said))
    asked = seat.send("tools/list")
    # The stand-in answers at once, so a list that never arrives fails here.
    assert seat.reply(within=5) == {"jsonrpc": "2.0", "id": asked, **said}


def test_114_a_call_without_arguments(seat):
    assert seat.ask("tools/call", {"name": "find_symbol"})["result"] == {
        "content": [{"type": "text", "text": "name the checkout by its full path, such as /home/me/project"}],
        "isError": True,
    }


def test_115_a_refusal_that_names_bytes_that_are_not_utf_8(seat):
    assert seat.call(checkout=f"{seat.tmp}/\udcff") == f"there is no folder {seat.tmp}/?"


@pytest.mark.parametrize("name", ["odd ", "oddX"])
def test_116_a_checkout_whose_folder_name_ends_oddly(seat, name):
    git(seat.tmp, "init", "-q", name)
    put(seat.tmp / name, {"a.ts": "x\n"})
    assert seat.call(checkout=seat.tmp / name) == "did None é"


def test_95_serena_reads_nothing_more(seat, monkeypatch):
    monkeypatch.setattr(module, "ENDS", 0.1)
    assert seat.call(checkout=seat.wt, do="deaf") == "last words"
    time.sleep(0.2)
    assert "Serena stopped during this call (exit code -9)" in seat.call(checkout=seat.wt)
    assert seat.call(checkout=seat.wt) == "did None é"


def test_84_other_lines_from_serena(seat):
    assert seat.call(checkout=seat.wt, do="noise") == "did noise é"
    assert seat.call(checkout=seat.wt, do="error")["error"] == {
        "code": -1,
        "message": "no",
    }


@pytest.mark.parametrize("bad", ['"\\udcff"', "NaN"])
def test_85_a_value_serena_could_not_read(seat, bad):
    line = (
        '{"id": 1, "method": "tools/call", "params": {"name": "find_symbol", "arguments": {"checkout": "%s", "do": %s}}}'
        % (seat.wt, bad)
    )
    seat.raw(line.encode())
    got = seat.reply()
    assert got["result"].get("isError") is True, got
    assert seat.heard() == []
    assert seat.call(checkout=seat.wt) == "did None é"


def test_86_messages_that_are_not_the_protocols(seat):
    one, call = "a message is one JSON object", "a call needs a name and an object of arguments"
    for line, asked, code, said in [
        (b"[]", None, -32600, one),
        (b'{"id": [1], "method": "ping"}', [1], -32600, "the id is not a string or a number"),
        (b'{"id": 1, "method": "ping", "params": []}', 1, -32600, "params is not an object"),
        (b'{"id": 2, "method": "tools/call", "params": {"arguments": {}}}', 2, -32600, call),
        (b'{"id": 3, "method": "tools/call", "params": {"name": "x", "arguments": []}}', 3, -32600, call),
    ]:
        seat.raw(line)
        got = seat.reply()
        assert (got["id"], got["error"]) == (asked, {"code": code, "message": said}), got
    for line in (b"{", b"\xff"):
        seat.raw(line)
        got = seat.reply()
        assert (got["id"], got["error"]["code"]) == (None, -32700), got
        assert got["error"]["message"].startswith("this isn't JSON: "), got
    for quiet in (
        {"id": 4, "result": {}},
        {"method": "notifications/cancelled", "params": []},
        {"method": "notifications/cancelled", "params": {"requestId": [1]}},
    ):
        seat.raw(quiet)
    assert seat.call(checkout=seat.wt) == "did None é"


def test_87_a_program_that_is_missing(seat, monkeypatch):
    monkeypatch.setattr(module, "PYTHON", seat.tmp / "none")
    refused(
        seat, f"Serena isn't installed: there is no {seat.tmp}/none", checkout=seat.wt
    )
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    refused(seat, "bwrap is missing from PATH", checkout=seat.wt)
    assert seat.ask("tools/list")["error"]["message"] == "bwrap is missing from PATH"


def test_88_a_worktree_removed_and_made_again(seat):
    seat.call(checkout=seat.wt)
    assert len(seat.starts()) == 1
    first = seat.starts()[0]["pid"]
    (seat.wt).rename(
        seat.tmp / "old"
    )  # kept, so its number can't be given to the new folder
    git(seat.main, "worktree", "prune")
    git(seat.main, "worktree", "add", "-q", "--detach", str(seat.wt), "HEAD")
    seat.call(checkout=seat.wt)
    assert len(seat.starts()) == 2
    until(lambda: gone(first))


def end_in_the_background(seat):
    ends = threading.Thread(target=seat.front.end)
    ends.start()
    until(lambda: seat.front.ending)
    return ends


def test_89_the_end_waits_for_a_rename_and_drops_what_waits(seat):
    slow = seat.request("rename_symbol", checkout=seat.wt, do="wait")
    seat.waiting()
    seat.request("rename_symbol", checkout=seat.wt)
    ends = end_in_the_background(seat)
    ends.join(0.3)
    assert ends.is_alive()
    seat.go()
    ends.join(10)
    assert not ends.is_alive()
    assert (seat.bin / "done").exists() and seat.reply()["id"] == slow
    assert len(seat.heard()) == 1 and gone(seat.starts()[0]["pid"])


def test_90_the_end_stops_a_lookup(seat):
    seat.request(checkout=seat.wt, do="wait")
    seat.waiting()
    end_in_the_background(seat).join(10)
    assert not (seat.bin / "done").exists() and gone(seat.starts()[0]["pid"])


def test_93_the_end_while_serena_starts(seat, monkeypatch):
    (seat.bin / "mute").touch()  # this one would never finish starting
    real, reached, go = module.view, threading.Event(), threading.Event()

    def held(*given):
        reached.set()
        go.wait(10)
        return real(*given)

    monkeypatch.setattr(module, "view", held)
    seat.request("rename_symbol", checkout=seat.wt)
    assert reached.wait(10)
    ends = end_in_the_background(seat)
    go.set()
    ends.join(10)
    assert not ends.is_alive() and seat.heard() == []


def test_94_the_end_just_before_a_rename_is_sent(seat, monkeypatch):
    real = module.Serena.start

    def start(self, *given):
        real(self, *given)
        self.front.ending = True

    monkeypatch.setattr(module.Serena, "start", start)
    assert seat.call("rename_symbol", checkout=seat.wt) == "nothing changed: the session is ending"
    assert seat.heard() == []


def test_91_the_agent_goes_before_its_answer(seat):
    seat.request("rename_symbol", checkout=seat.wt, do="wait")
    seat.waiting()
    seat.replies.close()
    seat.go()
    seat.request(checkout=seat.wt)
    until(lambda: len(seat.heard()) == 2)


@pytest.mark.parametrize("closed, how", [(True, None), *((c, s) for c in (True, False) for s in STOPS)])
def test_92_run_as_a_program(seat, monkeypatch, closed, how):
    missed, over, soon = [], threading.Event(), []
    kept = {s: signal.signal(s, lambda *_: missed.append(how)) for s in STOPS}
    (read, write), (answers, out) = os.pipe(), os.pipe()
    monkeypatch.setattr(module.os, "getppid", lambda: seat.agent)
    monkeypatch.setattr(sys, "stdin", os.fdopen(read))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=os.fdopen(out, "wb")))
    call = {
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "rename_symbol",
            "arguments": {"checkout": str(seat.wt), "do": "wait"},
        },
    }

    def client():
        os.write(write, json.dumps(call).encode() + b"\n")
        seat.waiting()
        if closed:
            os.close(write)
            time.sleep(0.2)
        for _ in range(2 if how else 0):
            for pid in (os.getpid(), seat.starts()[0]["pid"]):
                os.kill(pid, how)
            time.sleep(0.2)
        soon.append(over.is_set())  # before the rename has ended
        seat.go()
        soon.append(over.wait(5))
        if not closed:
            os.close(write)

    other = threading.Thread(target=client)
    other.start()
    try:
        module.main()
    finally:
        over.set()
        other.join()
        for s, was in kept.items():
            signal.signal(s, was)
    assert (soon, missed) == ([False, True], [])
    assert select.select([answers], [], [], 5)[0], "no answer"
    assert json.loads(os.read(answers, 9999))["result"]["content"][0]["text"] == "did wait é"
    assert gone(seat.starts()[0]["pid"])


def test_96_the_file_itself_is_the_program(monkeypatch):
    kept = {s: signal.getsignal(s) for s in STOPS}
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b'{"id": 1, "method": "ping"}\n')))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=out))
    runpy.run_path(module.__file__, run_name="__main__")
    for s, was in kept.items():
        signal.signal(s, was)
    assert json.loads(out.getvalue()) == {"jsonrpc": "2.0", "id": 1, "result": {}}


def facts(seat, *files, read=(), **more):
    """What TypeScript will say: each of FILES is a settings file that includes src/a.ts and nothing else."""
    own = lambda f: {"file": f"{seat.wt}/{f}", "files": [f"{seat.wt}/src/a.ts"], "config": {"include": ["src/a.ts"]}, "js": False, "out": None, "paths": {}}
    say = {"names": {}, "settings": [own(f) for f in files], "read": [f"{seat.wt}/{f}" for f in (*files, *read)], **more}
    (seat.bin / "facts").write_text(json.dumps(say))


@pytest.fixture
def package(seat):
    """The worktree is a package whose settings leave a test out."""
    put(seat.wt, {"tsconfig.json": "{}", "test/a.ts": "x\n"})
    facts(seat, "tsconfig.json")
    return seat


def shown(start):
    return {f: v for f, v in start["given"].items() if not f.startswith("/tmp/serena/")}


WIDE = {"compilerOptions": {"paths": {}, "composite": False}, "include": ["src/a.ts", "test/**/*"], "exclude": ["**/node_modules"]}


def wide(seat):
    return {**WIDE, "compilerOptions": {**WIDE["compilerOptions"], "rootDir": str(seat.wt)}}


def test_129_serena_is_shown_wider_settings(package):
    file = f"{package.wt}/tsconfig.json"
    assert package.call(checkout=package.wt) == "did None é"
    (start,) = package.starts()
    assert shown(start) == {file: wide(package)}
    at = start["flags"].index("--ro-bind-data")
    # The bind of the file onto itself makes a start fail when the file has gone, where the data alone would make an empty one.
    assert start["flags"][at - 6 : at + 3] == ["--bind", str(package.wt), str(package.wt), "--ro-bind", file, file, "--ro-bind-data", "FD", file]
    assert (package.wt / "tsconfig.json").read_text() == "{}"


def test_130_typescript_reads_in_a_view_that_cannot_write(package, monkeypatch):
    monkeypatch.setenv("SECRET", "x")
    put(package.wt, {"é [1].ts": "x\n"})
    (package.wt / "link.ts").symlink_to("src/a.ts")
    package.call(checkout=package.wt)
    assert len(package.lines("reads")) == 1
    (read,), root, common = package.lines("reads"), str(package.wt), str(package.main / ".git")
    flags = read["flags"]
    at = flags.index(common)
    assert flags[at - 1 : at + 5] == ["--ro-bind", common, common, "--ro-bind", root, root]
    assert "--bind" not in flags and "--file" not in flags and "--ro-bind-data" not in flags
    assert flags[-7:] == ["--remount-ro", "/", "--unshare-pid", "--unshare-net", "--die-with-parent", "--chdir", root]
    assert read["command"] == [
        "node",
        str(Path(module.__file__).with_name("typescript_settings.cjs")),
        root,
        "/tmp/serena/language_servers/static/TypeScriptLanguageServer/ts-lsp/node_modules/typescript",
    ]
    assert {k: v for k, v in read["env"].items() if k != "LC_CTYPE"} == {"PATH": "/usr/bin"}
    assert (package.bin / "listing").read_text().split("\0") == ["docs/a.md", "src/a.ts", "test/a.ts", "tsconfig.json", "é [1].ts"]
    assert read["group"] == read["pid"]  # a session of its own, so a Ctrl-C at the agent's terminal doesn't reach it
    Path(os.fsdecode(bytes(package.wt) + b"/\xff.ts")).write_text("x\n")
    package.call(checkout=package.wt)
    assert b"\xff.ts" in (package.bin / "listing").read_bytes().split(b"\0")


def test_131_typescript_is_asked_only_when_it_is_needed(seat):
    seat.call(checkout=seat.wt)  # no settings file
    put(seat.wt, {"real.json": "{}"})
    (seat.wt / "tsconfig.json").symlink_to("real.json")  # Serena uses a linked one as it is
    seat.call(checkout=seat.wt)
    git(seat.tmp, "init", "-q", "py")
    put(seat.tmp / "py", {"a.py": "x\n", "tsconfig.json": "{}"})
    seat.call(checkout=seat.tmp / "py")
    assert seat.lines("reads") == []
    assert [shown(s) for s in seat.starts()] == [{}, {}]
    (seat.wt / "tsconfig.json").unlink()
    put(seat.wt, {"jsconfig.json": "{}"})
    seat.call(checkout=seat.wt)
    assert len(seat.lines("reads")) == 1


def test_132_a_change_that_serena_must_see(package):
    put(package.wt, {"base.json": "{}"})
    facts(package, "tsconfig.json", read=["base.json", "gone.json"])
    counts = lambda: (len(package.lines("reads")), len(package.starts()))
    for _ in range(2):
        package.call(checkout=package.wt)
    assert counts() == (1, 1)
    put(package.wt, {"test/b.ts": "x\n"})  # a new file in a folder that is shown already
    package.call(checkout=package.wt)
    assert counts() == (2, 1)
    put(package.wt, {"tool/b.ts": "x\n"})
    package.call(checkout=package.wt)
    assert counts() == (3, 2)
    assert shown(package.starts()[1])[f"{package.wt}/tsconfig.json"]["include"] == ["src/a.ts", "test/**/*", "tool/**/*"]
    assert gone(package.starts()[0]["pid"])
    put(package.wt, {"base.json": "{ }"})  # read, and the answer is the same
    package.call(checkout=package.wt)
    assert counts() == (4, 2)
    put(package.wt, {"gone.json": "{}"})  # looked for at the last reading, and there now
    package.call(checkout=package.wt)
    assert counts() == (5, 2)
    package.call(checkout=package.wt)
    assert counts() == (5, 2)


def test_133_settings_replaced_by_the_same_text(package):
    package.call(checkout=package.wt)
    (package.wt / "new").write_text("{}")
    (package.wt / "new").rename(package.wt / "tsconfig.json")  # as git does, and it uncovers the real file
    package.call(checkout=package.wt)
    assert len(package.starts()) == 2
    assert shown(package.starts()[1]) == shown(package.starts()[0])
    (package.wt / "tsconfig.json").unlink()
    package.call(checkout=package.wt)
    assert [shown(s) for s in package.starts()[2:]] == [{}]


@pytest.mark.parametrize("said, why", [("SyntaxError: é\n".encode(), "SyntaxError: é"), (b"no \xff", "no \ufffd"), (b"", "node ended with 5")])
def test_134_settings_that_cannot_be_read(package, said, why):
    (package.bin / "broken").write_bytes(said)
    refused(package, f"the checkout's TypeScript settings can't be read: {why}", checkout=package.wt)
    assert package.starts() == []
    (package.bin / "broken").unlink()
    assert package.call(checkout=package.wt) == "did None é"


def test_135_reading_that_takes_too_long(package, monkeypatch):
    monkeypatch.setattr(module, "READS", 0.5)
    (package.bin / "stuck").touch()
    refused(package, "reading the checkout's TypeScript settings took over 0.5 seconds", checkout=package.wt)
    assert gone(package.lines("reads")[0]["pid"])
    (package.bin / "stuck").unlink()
    monkeypatch.setattr(module, "READS", 60)
    assert package.call(checkout=package.wt) == "did None é"


def test_136_the_end_while_settings_are_read(package):
    (package.bin / "stuck").touch()
    package.request("rename_symbol", checkout=package.wt)
    until(lambda: package.lines("reads"))
    end_in_the_background(package).join(10)
    assert gone(package.lines("reads")[0]["pid"])
    assert (package.starts(), package.heard()) == ([], [])
    assert select.select([package.replies], [], [], 0)[0] == []


def test_137_the_end_just_before_settings_are_read(package, monkeypatch):
    (package.bin / "stuck").touch()
    real, reached, go = module.view, threading.Event(), threading.Event()

    def held(*given):
        reached.set()
        go.wait(10)
        return real(*given)

    monkeypatch.setattr(module, "view", held)
    package.request(checkout=package.wt)
    assert reached.wait(10)
    ends = end_in_the_background(package)
    go.set()
    ends.join(10)
    assert not ends.is_alive()


def test_138_settings_changed_while_they_are_read(package, monkeypatch):
    real = module.Serena.facts

    def facts_then_change(self, files):
        got = real(self, files)
        put(package.wt, {"tsconfig.json": '{"include": []}'})
        return got

    monkeypatch.setattr(module.Serena, "facts", facts_then_change)
    package.call(checkout=package.wt)
    monkeypatch.setattr(module.Serena, "facts", real)
    package.call(checkout=package.wt)
    package.call(checkout=package.wt)
    assert len(package.lines("reads")) == 2


def test_138_a_base_file_changed_while_it_is_first_read(package, monkeypatch):
    """Which base files there are is only known afterwards, and they are looked at before all the same."""
    put(package.wt, {"base.json": "{}"})
    facts(package, "tsconfig.json", read=["base.json"])
    real = module.Serena.facts

    def facts_then_change(self, files):
        got = real(self, files)
        put(package.wt, {"base.json": "{ }"})
        return got

    monkeypatch.setattr(module.Serena, "facts", facts_then_change)
    package.call(checkout=package.wt)
    monkeypatch.setattr(module.Serena, "facts", real)
    package.call(checkout=package.wt)
    package.call(checkout=package.wt)
    assert len(package.lines("reads")) == 2


def test_133_a_checkout_without_typescript_keeps_its_serena(seat):
    """There are no settings to change, so a second call isn't a reason to start again."""
    git(seat.tmp, "init", "-q", "py")
    put(seat.tmp / "py", {"a.py": "x\n"})
    seat.call(checkout=seat.tmp / "py")
    assert seat.call(checkout=seat.tmp / "py") == "did None é"
    assert len(seat.starts()) == 1


def test_133_the_last_typescript_file_goes(package):
    """Serena is started again without copies of settings that are no longer there."""
    package.call(checkout=package.wt)
    git(package.wt, "rm", "-q", "src/a.ts")  # git goes on listing a tracked file that is only deleted
    for name in ("tsconfig.json", "test/a.ts"):
        (package.wt / name).unlink()
    put(package.wt, {"a.py": "x\n"})
    assert package.call(checkout=package.wt) == "did None é"
    assert [shown(s) for s in package.starts()[1:]] == [{}]


def test_139_descriptors_are_closed(package):
    package.call(checkout=package.wt)
    count = lambda: len([f for f in Path("/proc/self/fd").iterdir() if "memfd" in os.path.realpath(f)])
    assert count() == 0


def test_159_a_covered_file_written_in_place(package):
    """The copy still covers it, so Serena stays unless the copy would differ."""
    package.call(checkout=package.wt)
    put(package.wt, {"tsconfig.json": "{ }"})
    package.call(checkout=package.wt)
    assert (len(package.lines("reads")), len(package.starts())) == (2, 1)


def test_160_what_git_ignores(package):
    counts = lambda: (len(package.lines("reads")), len(package.starts()))
    out = lambda: [c["exclude"] for c in shown(package.starts()[-1]).values()]
    put(package.wt, {".gitignore": "build/\ncoverage/\nnode_modules/\n.cache/\nmade.*\n"})
    package.call(checkout=package.wt)
    assert (counts(), out()) == ((1, 1), [["**/node_modules"]])
    nothing = ["node_modules/x/a.ts", ".cache/a.ts", "src/made.log", "test/node_modules/a.ts", "coverage/a.info", "coverage/node_modules/a.ts", "coverage/.x/a.ts"]
    put(package.wt, dict.fromkeys(nothing, "x\n"))  # nothing TypeScript would take in
    package.call(checkout=package.wt)
    assert counts() == (1, 1)
    put(package.wt, {"test/build/deep/a.ts": "x\n", "src/made.ts": "x\n"})
    package.call(checkout=package.wt)
    assert (counts(), out()) == ((2, 2), [["**/node_modules", "src/made.ts", "test/build"]])
    put(package.wt, {"test/build/b.ts": "x\n"})  # in a folder that is left out already
    package.call(checkout=package.wt)
    assert counts() == (3, 2)
    package.call(checkout=package.wt)
    assert counts() == (3, 2)


def test_161_git_fails_while_settings_are_looked_at(package, monkeypatch):
    def fails(root):
        raise module.support.RenameError("git ls-files failed: no")

    with monkeypatch.context() as patch:
        patch.setattr(module, "ignored", fails, raising=False)
        refused(package, "git ls-files failed: no", checkout=package.wt)
    assert package.call(checkout=package.wt) == "did None é"


def test_169_serena_that_did_nothing_is_started_and_asked_again(seat):
    (seat.bin / "again").touch()
    assert seat.call(checkout=seat.wt, do="again") == "did again é"
    assert len(seat.starts()) == 2
    assert seat.call(checkout=seat.wt) == "did None é"
    assert len(seat.starts()) == 2


def test_170_but_only_once(seat):
    seat.request(checkout=seat.wt, do="again always")
    assert seat.reply()["result"]["content"][0]["text"] == "Serena stopped during this call (exit code 70). The next call starts it again"
    assert len(seat.starts()) == 2
    assert seat.call(checkout=seat.wt) == "did None é"


def test_126_a_nested_package_with_linked_settings_keeps_its_files(package):
    """Serena uses the link as it is. What is under it still belongs to that package, not to the one above."""
    put(package.wt, {"inner/real.json": "{}", "inner/test/b.ts": "x\n"})
    (package.wt / "inner/tsconfig.json").symlink_to("real.json")
    package.call(checkout=package.wt)
    (copy,) = shown(package.starts()[0]).values()
    assert (copy["include"], copy["exclude"]) == (["src/a.ts", "test/**/*"], ["**/node_modules", "inner"])


def test_169_a_rename_asked_again_is_waited_for_when_the_session_ends(seat, monkeypatch):
    real, starts, reached, go = module.Serena.start, [], threading.Event(), threading.Event()

    def held(self, *given):
        starts.append(given)
        if len(starts) == 2:
            reached.set()
            go.wait(10)
        return real(self, *given)

    monkeypatch.setattr(module.Serena, "start", held)
    (seat.bin / "again").touch()
    asked = seat.request("rename_symbol", checkout=seat.wt, do="again")
    assert reached.wait(10)
    ends = end_in_the_background(seat)
    go.set()
    ends.join(10)
    assert not ends.is_alive()
    got = seat.reply()
    assert (got["id"], got["result"]["content"][0]["text"]) == (asked, "did again é")


def memory(start):
    return start["env"].get("TYPESCRIPT_MEMORY")


def test_186_an_idle_serena_is_stopped_and_started_again(seat, monkeypatch):
    monkeypatch.setattr(module, "IDLE", 1)
    for _ in range(3):  # each call counts as use
        seat.call(checkout=seat.wt)
        time.sleep(0.6)
    assert len(seat.starts()) == 1
    until(lambda: gone(seat.starts()[0]["pid"]))
    assert seat.call(checkout=seat.wt) == "did None é"
    assert len(seat.starts()) == 2


def test_187_the_size_decides_the_place_and_the_memory(seat, monkeypatch):
    monkeypatch.setattr(module.room, "LARGE", 3)
    put(seat.wt, {"a.py": "x\n", "b.py": "x\n"})  # only TypeScript and JavaScript count
    seat.call(checkout=seat.wt)
    put(seat.main, {"b.ts": "x\n", "c.js": "x\n", "d.py": "x\n"})
    held = [module.room.lock(f"ordinary-{n}") for n in range(4)]
    seat.call(checkout=seat.main)  # it needs none of those
    assert [memory(s) for s in seat.starts()] == ["1024", "6144"]
    for fd in held:
        if fd is not None:
            os.close(fd)


def test_188_an_idle_serena_makes_room_for_another(seat, monkeypatch):
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 1, "large": 1})
    seat.call(checkout=seat.wt)
    assert seat.call(checkout=seat.main) == "did None é"
    assert gone(seat.starts()[0]["pid"]) and not gone(seat.starts()[1]["pid"])


def test_189_a_serena_that_is_answering_is_left_alone(seat, monkeypatch):
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 1, "large": 1})
    monkeypatch.setattr(module.room, "WAIT", 1)
    first = seat.request(checkout=seat.wt, do="wait")
    until(lambda: (seat.bin / "waiting").exists())
    refused_id = seat.request(checkout=seat.main)
    got = seat.reply()
    assert (got["id"], got["result"]["isError"]) == (refused_id, True)
    assert got["result"]["content"][0]["text"] == "the one of the laptop's places for a Serena on a checkout of this size stayed in use for 1 seconds. Try again later, or search the text instead"
    (seat.bin / "go").touch()
    assert seat.reply()["id"] == first
    assert len(seat.starts()) == 1


@pytest.mark.parametrize("how", ["cancelled", "ended"])
def test_190_a_call_that_is_given_up_while_it_waits(seat, monkeypatch, how):
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 1, "large": 1})
    place = module.room.lock("ordinary-0")
    asked = seat.request(checkout=seat.wt)
    until(lambda: module.room.wanted("ordinary"))
    if how == "cancelled":
        seat.raw({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": asked}})
        until(lambda: not module.room.wanted("ordinary"))
        os.close(place)
        assert seat.call(checkout=seat.wt) == "did None é"  # the first answer there is
    else:
        ends = end_in_the_background(seat)
        ends.join(5)
        assert not ends.is_alive()
        os.close(place)
        assert (seat.starts(), select.select([seat.replies], [], [], 0)[0]) == ([], [])


def test_191_a_serena_that_ended_gives_its_place_back(seat):
    seat.call(checkout=seat.wt)
    os.kill(seat.starts()[0]["pid"], signal.SIGKILL)
    until(lambda: (fd := module.room.lock("ordinary-0")) is not None and os.close(fd) is None)


def test_192_a_start_that_fails_gives_its_place_back(seat, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(module, "PYTHON", Path("/none"))
        refused(seat, "Serena isn't installed", checkout=seat.wt)
        until(lambda: (fd := module.room.lock("ordinary-0")) is not None and os.close(fd) is None)
    assert seat.call(checkout=seat.wt) == "did None é"


def test_193_the_list_of_tools_takes_no_place(seat):
    held = [module.room.lock(f"{size}-{n}") for size, many in module.room.PLACES.items() for n in range(many)]
    assert "result" in seat.ask("tools/list")
    assert memory(seat.starts()[0]) is None
    for fd in held:
        os.close(fd)


def test_195_only_one_idle_serena_makes_room(seat, monkeypatch):
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 2, "large": 1})
    git(seat.tmp, "clone", "-q", str(seat.main), "third")
    for checkout in (seat.wt, seat.main):
        seat.call(checkout=checkout)
    leaves = module.room.lock("ordinary-leaving")  # as if another Serena were making room already
    seat.request(checkout=seat.tmp / "third")
    until(lambda: module.room.wanted("ordinary"))
    time.sleep(1)
    assert not any(gone(s["pid"]) for s in seat.starts())
    os.close(leaves)
    assert seat.reply()["result"]["isError"] is False
    time.sleep(1)
    assert [gone(s["pid"]) for s in seat.starts()].count(True) == 1


def test_196_an_agent_keeps_its_serena_while_it_thinks(seat, monkeypatch):
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 1, "large": 1})
    monkeypatch.setattr(module.room, "KEEP", 2)
    seat.call(checkout=seat.wt)
    began = time.monotonic()
    assert seat.call(checkout=seat.main) == "did None é"
    assert 1.5 < time.monotonic() - began < 6


def test_197_a_folder_that_cannot_be_read_any_more(seat):
    """The place is given back, and calls are answered, though refused, until it can be read again."""
    seat.call(checkout=seat.wt)
    module.room.FOLDER.chmod(0)
    try:
        until(lambda: gone(seat.starts()[0]["pid"]))
        asked = seat.request(checkout=seat.wt)
        got = seat.reply()
    finally:
        module.room.FOLDER.chmod(0o700)  # also so that pytest can remove it
    assert (got["id"], got["result"]["isError"]) == (asked, True)
    assert "Permission denied" in got["result"]["content"][0]["text"]
    assert seat.call(checkout=seat.wt) == "did None é"


def test_198_a_serena_that_is_asked_again_keeps_its_place(seat, monkeypatch):
    real, starts, reached, go = module.Serena.start, [], threading.Event(), threading.Event()

    def held(self, *given):
        starts.append(given)
        if len(starts) == 2:
            reached.set()
            go.wait(10)
        return real(self, *given)

    monkeypatch.setattr(module.Serena, "start", held)
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 1, "large": 1})
    (seat.bin / "again").touch()
    asked = seat.request("rename_symbol", checkout=seat.wt, do="again")
    assert reached.wait(10)
    free = module.room.lock("ordinary-0")
    go.set()
    if free is not None:
        os.close(free)
    assert free is None
    got = seat.reply()
    assert (got["id"], got["result"]["content"][0]["text"]) == (asked, "did again é")


def test_199_a_serena_that_ended_gives_its_place_back_before_the_next_call_reads_the_settings(seat, monkeypatch):
    real, reads, reached, go = module.Serena.settings, [], threading.Event(), threading.Event()

    def held(self, *given):
        reads.append(given)
        if len(reads) == 2:
            reached.set()
            go.wait(10)
        return real(self, *given)

    monkeypatch.setattr(module.Serena, "settings", held)
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 1, "large": 1})
    seat.request(checkout=seat.wt, do="stop")
    asked = seat.request(checkout=seat.wt)
    assert reached.wait(10)
    free = module.room.lock("ordinary-0")
    if free is not None:
        os.close(free)
    go.set()
    assert free is not None
    assert "exit code 3" in seat.reply()["result"]["content"][0]["text"]
    got = seat.reply()
    assert (got["id"], got["result"]["content"][0]["text"]) == (asked, "did None é")


def test_200_a_serena_that_could_not_be_started_holds_no_place(seat, monkeypatch):
    """Also when the next call is queued already, and reading its settings takes long."""
    reading, views = module.Serena.settings, module.view
    reads, failing, reached, go, on = [], threading.Event(), threading.Event(), threading.Event(), []

    def settings(self, *given):
        reads.append(given)
        if len(reads) == 2:
            reached.set()
            go.wait(10)
        return reading(self, *given)

    def view(*given):
        if not on:
            on.append(failing.wait(10))
            raise module.Refused("no view")
        return views(*given)

    monkeypatch.setattr(module.Serena, "settings", settings)
    monkeypatch.setattr(module, "view", view)
    monkeypatch.setattr(module.room, "PLACES", {"ordinary": 1, "large": 1})
    first = seat.request(checkout=seat.wt)
    second = seat.request(checkout=seat.wt)
    failing.set()
    assert reached.wait(10)
    free = module.room.lock("ordinary-0")
    if free is not None:
        os.close(free)
    go.set()
    assert free is not None
    got = seat.reply()
    assert (got["id"], got["result"]["content"][0]["text"]) == (first, "no view")
    got = seat.reply()
    assert (got["id"], got["result"]["content"][0]["text"]) == (second, "did None é")
