"""The adapter and the front with the real Serena 2.1.0, its language servers and bwrap, in throwaway projects. Runs with SERENA_LIVE=1."""

import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools import serena_front, serena_support

pytestmark = pytest.mark.skipif(
    os.environ.get("SERENA_LIVE") != "1",
    reason="needs Serena 2.1.0 and its language servers",
)
ADAPTER = Path(os.environ.get("ADAPTER") or Path(__file__).resolve().parents[1] / "tools/serena_adapter.py")
REAL = Path.home()
BOM = "\ufeff"
OLD = "2020-01-01"
CONTEXT = """description: lookups and rename
prompt: ""
excluded_tools: []
included_optional_tools: []
fixed_tools: [get_symbols_overview, find_symbol, find_referencing_symbols, rename_symbol]
tool_description_overrides: {}
single_project: true
"""
TS = {
    "tsconfig.json": '{"compilerOptions": {"strict": true, "module": "nodenext", "target": "es2022"}, "include": ["src"]}',
    "src/lib.ts": "export function addTwo(a: number, b: number): number { return a + b; }\n",
    "src/use.ts": "import { addTwo } from './lib.js'; console.log(addTwo(1, 2));\nconsole.log(addTwo(3, 4));\n",
}
PY = {
    "pyrightconfig.json": '{"include": ["src"], "extraPaths": ["src"]}',
    "src/lib.py": "def add_two(a, b): return a + b\n",
    "src/use.py": "from lib import add_two; print(add_two(1, 2))\nprint(add_two(3, 4))\n",
}
RULE = '{"permissions": {"deny": ["Edit(%s/src/use.ts)"]}}'


class Session:
    """A checkout, and an agent's process with the adapter as its child, spoken to over MCP."""

    def __init__(self, tmp, files, flags=(), rules="{}", config="", part="."):
        self.root, home, serena = tmp / "co", tmp / "home", tmp / "serena"
        for name, text in files.items():
            self.put(name, text)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "t")
        (home / ".claude").mkdir(parents=True)
        (home / ".claude/settings.json").write_text(rules)
        (home / "co").symlink_to(self.root)
        serena.mkdir()
        (serena / "language_servers").symlink_to(REAL / ".config/serena/language_servers")
        (serena / "serena_config.yml").write_text(
            f"projects: []\nweb_dashboard: false\ngui_log_window: false\nproject_serena_folder_location: {serena}/projects/$projectFolderName\n{config}"
        )
        (tmp / "context.yml").write_text(CONTEXT)
        python = Path(shutil.which("serena")).resolve().with_name("python")
        command = [
            str(python),
            "-I",
            str(ADAPTER),
            "start-mcp-server",
            "--context",
            str(tmp / "context.yml"),
        ]
        command += [
            "--project-from-cwd",
            "--agent-interface",
            "tools",
            "--enable-web-dashboard",
            "false",
        ]
        env = {
            **os.environ,
            "HOME": str(home),
            "SERENA_HOME": str(serena),
            "SERENA_USAGE_REPORTING": "false",
            "UV_OFFLINE": "1",
            "TYPESCRIPT_MEMORY": "1024",
        }
        env |= {
            "XDG_CACHE_HOME": str(REAL / ".cache"),
            "XDG_DATA_HOME": str(REAL / ".local/share"),
            "COMMAND": shlex.join(command),
        }
        env.pop("CLAUDE_CONFIG_DIR", None)
        log = (tmp / "log").open("w")
        self.p = subprocess.Popen(
            ["claude", "-c", 'eval "$COMMAND"; exit $?', "claude", *flags],
            executable="/bin/sh",
            cwd=self.root / part,
            env=env,
            stdin=-1,
            stdout=-1,
            stderr=log,
            text=True,
        )
        self.n = 0
        self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        )
        self.send({"method": "notifications/initialized"})

    def git(self, *args):
        subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=self.root,
            check=True,
            capture_output=True,
        )

    def put(self, name, text, old=False):
        (self.root / name).parent.mkdir(parents=True, exist_ok=True)
        (self.root / name).write_text(text)
        if old:
            subprocess.run(["touch", "-d", OLD, self.root / name], check=True)

    def send(self, message):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.p.stdin.flush()

    def rpc(self, method, params):
        self.n += 1
        self.send({"id": self.n, "method": method, "params": params})
        for line in self.p.stdout:
            answer = json.loads(line)
            if answer.get("id") == self.n:
                return answer["result"]
        raise AssertionError("Serena ended")

    def call(self, tool, **arguments):
        return self.rpc("tools/call", {"name": tool, "arguments": arguments, "_meta": serena_support.meta(serena_support.asking(self.p.pid))})["content"][0]["text"]

    def rename(self, name, file, new="total"):
        return self.call("rename_symbol", name_path=name, relative_path=file, new_name=new)

    def files(self):
        return {str(p.relative_to(self.root)): p.read_text() for p in (self.root / "src").iterdir() if p.is_file()}

    def end(self):
        if not self.p.stdin.closed:
            self.p.stdin.close()
        self.p.wait(30)


@pytest.fixture
def start(tmp_path):
    sessions = []

    def one(files, **how):
        sessions.append(Session(tmp_path, files, **how))
        return sessions[-1]

    yield one
    for s in sessions:
        s.end()


def sources(files, old="", new=""):
    return {n: t.replace(old, new) if old else t for n, t in files.items() if n.startswith("src/")}


@pytest.mark.parametrize(
    "files, name, lib",
    [(TS, "addTwo", "src/lib.ts"), (PY, "add_two", "src/lib.py")],
    ids=["ts", "py"],
)
class TestBoth:
    def test_31_byte_order_marks(self, start, files, name, lib):
        end = lib[-3:]
        marked = {
            **files,
            lib: BOM + files[lib],
            "src/marked" + end: BOM + files["src/use" + end],
        }
        s = start(marked)
        out = s.rename(name, lib)
        assert s.files() == sources(marked, name, "total")
        assert out == f"Renamed {name} to total: 7 places in 3 files. No line still holds the old name."
        assert "src/lib" in s.call("find_symbol", name_path_pattern="total")
        assert "7 places in 3 files" in s.rename("total", lib, name)
        assert s.files() == sources(marked)

    def test_32_files_changed_without_a_newer_time(self, start, files, name, lib):
        """Serena tells its servers only about files whose time grew."""
        s, end = start(files), lib[-3:]
        s.call("find_referencing_symbols", name_path=name, relative_path=lib)
        pad = "const pad = 1;\n" if end == ".ts" else "pad = 1\n"
        now = {
            lib: pad + files[lib],
            "src/use" + end: pad + files["src/use" + end],
            "src/late" + end: files["src/use" + end],
        }
        for file, text in now.items():
            s.put(file, text, old=True)
        out = s.rename(name, lib)
        assert s.files() == sources(now, name, "total")
        assert "7 places in 3 files" in out


def test_33_a_first_rename_through_a_file_without_the_name(start):
    """index.ts doesn't hold the name, so it isn't opened, and only a loaded project can follow it."""
    files = {
        **TS,
        "src/index.ts": "export * from './lib.js';\n",
        "src/far.ts": TS["src/use.ts"].replace("lib.js", "index.js"),
    }
    s = start(files)
    out = s.rename("addTwo", "src/lib.ts")
    assert s.files() == sources(files, "addTwo", "total")
    assert "7 places in 3 files" in out


def test_34_a_test_outside_the_project(start):
    test = TS["src/use.ts"].replace("./lib.js", "../src/lib.js")
    s = start({**TS, "test/a.test.ts": test})
    out = s.rename("addTwo", "src/lib.ts")
    assert (s.root / "test/a.test.ts").read_text() == test.replace("addTwo", "total")
    assert "7 places in 3 files" in out


def test_35_repeats_and_lines_left(start):
    more = "import { addTwo } from './lib.js';\nexport { addTwo };\nconst o = { addTwo };\nconsole.log(o.addTwo(1, 2)); // addTwo\n"
    s = start({**TS, "src/more.ts": more})
    out = s.rename("addTwo", "src/lib.ts").split("\n")
    assert s.files()["src/more.ts"].split("\n")[:3] == [
        "import { total } from './lib.js';",
        "export { total as addTwo };",
        "const o = { addTwo: total };",
    ]
    assert [x.split(": ")[0] for x in out[2:]] == [
        "src/more.ts:2",
        "src/more.ts:3",
        "src/more.ts:4",
    ]


@pytest.mark.parametrize("where", ["user", "home", "settings flag", "tools flag"])
def test_36_protected(start, tmp_path, where):
    root = f"/{tmp_path / 'co'}"
    how = {
        "user": {"rules": RULE % root},
        "home": {"rules": RULE % "~/co"},
        "settings flag": {"flags": ["--settings", RULE % root]},
        "tools flag": {"flags": ["--disallowedTools", "Bash(rm *)", f"Edit({root}/src/use.ts)"]},
    }[where]
    s = start(TS, **how)
    out = s.rename("addTwo", "src/lib.ts")
    assert s.files() == sources(TS)
    assert "refused, nothing changed: protected: " in out and "src/use.ts" in out


def test_37_a_lookup_reads_only_files_that_hold_the_name(start, tmp_path):
    s = start(
        {
            **TS,
            **{f"src/other{n}.ts": f"export const other{n} = {n};\n" for n in range(9)},
        }
    )
    assert [x["relative_path"] for x in json.loads(s.call("find_symbol", name_path_pattern="addTwo"))] == ["src/lib.ts"]
    assert "addTwo" in s.call("find_symbol", name_path_pattern="addT", substring_matching=True)
    s.end()
    kept = b"".join(p.read_bytes() for p in (tmp_path / "serena/projects").rglob("*.pkl"))
    assert [n for n in range(9) if f"other{n}.ts".encode() in kept] == []
    assert b"src/lib.ts" in kept


def test_38_too_little_time_left(start):
    """Serena stops waiting after its limit, but the call goes on, so it must not write then."""
    s = start(TS, config="tool_timeout: 25\n")
    out = s.rename("addTwo", "src/lib.ts")
    assert "nothing changed: under 30 seconds of Serena's time limit were left" in out
    assert s.files() == sources(TS)


def test_39_files_git_would_not_search_and_other_text(start):
    test = TS["src/use.ts"].replace("./lib.js", "../src/lib.js")
    s = start({**TS, "test/a.test.ts": test, ".gitattributes": "test/** -diff\n"})
    s.put("vendor/a.ts", test)
    subprocess.run(["git", "init", "-q"], cwd=s.root / "vendor", check=True)
    (s.root / "notes.txt").write_bytes(b"caf\xe9 calls addTwo\n")
    out = s.rename("addTwo", "src/lib.ts").split("\n")
    assert (s.root / "test/a.test.ts").read_text() == test.replace("addTwo", "total")
    assert out[0] == "Renamed addTwo to total: 7 places in 3 files."
    assert out[2:] == ["notes.txt:1", "Not searched, so look there for the old name: vendor (a repository of its own)"]


def test_40_a_project_that_is_part_of_a_checkout(start):
    part = {f"part/{n}": t for n, t in TS.items()}
    s = start({**part, "part/.serena/project.yml": "project_name: part\nlanguages: [typescript]\n"}, part="part")
    assert "nothing changed: Serena's project is only a part of its checkout" in s.rename("addTwo", "src/lib.ts")
    assert (s.root / "part/src/use.ts").read_text() == TS["src/use.ts"]


FRONT = """import runpy, sys
from pathlib import Path
_, folder, places, front = sys.argv
sys.path.insert(0, str(Path(front).parent))
import serena_room
serena_room.FOLDER, serena_room.PLACES, serena_room.KEEP = Path(folder), {"ordinary": int(places), "large": 1}, 0
runpy.run_path(front, run_name="__main__")
"""  # the real front, with a throwaway folder for the laptop's places, so that a test takes no agent's


class Seat(Session):
    """An agent in a folder that is no checkout, with the front as its child; a main checkout and its worktree."""

    def __init__(self, tmp, files, rules="{}", places=4, room=None):
        self.root, self.wt, home, work = tmp / "co", tmp / "wt", tmp / "home", tmp / "work"
        for name, text in files.items():
            self.put(name, text)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "t")
        self.git("worktree", "add", "-q", str(self.wt))
        work.mkdir()
        (home / ".claude").mkdir(parents=True)
        (home / ".claude/settings.json").write_text(rules)
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "COMMAND": shlex.join([sys.executable, "-I", "-c", FRONT, str(room or tmp / "room"), str(places), serena_front.__file__])}
        self.p = subprocess.Popen(["claude", "-c", 'eval "$COMMAND"; exit $?'], executable="/bin/sh", cwd=work, env=env, stdin=-1, stdout=-1, text=True)
        self.n = 0
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})

    def call(self, tool, **arguments):
        return self.rpc("tools/call", {"name": tool, "arguments": {"checkout": str(self.wt), **arguments}})["content"][0]["text"]

    def changed(self, where):
        return subprocess.run(["git", "status", "--short", "--ignored"], cwd=where, check=True, capture_output=True, text=True).stdout.split("\n")[:-1]

    def serenas(self):
        """The processes of the views that show this test's folders."""
        found = []
        for p in Path("/proc").glob("[0-9]*"):
            try:
                words = (p / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            if str(ADAPTER).encode() in words and str(self.wt).encode() in words:
                found.append(int(p.name))
        return found


BOTH = {
    **{n.replace("src/", "ts/"): t.replace('"src"', '"ts"') for n, t in TS.items()},
    **{n.replace("src/", "py/"): t.replace('"src"', '"py"') for n, t in PY.items()},
}


@pytest.fixture
def seat(tmp_path):
    seats = []

    def one(files=BOTH, **how):
        seats.append(Seat(tmp_path, files, **how))
        return seats[-1]

    yield one
    for s in seats:
        s.end()


def test_97_the_worktree_from_a_seat_that_starts_elsewhere(seat):
    s = seat()
    tools = s.rpc("tools/list", {})["tools"]
    assert sorted(t["name"] for t in tools) == sorted(serena_front.CONTEXT["fixed_tools"])
    assert all(t["inputSchema"]["required"][0] == "checkout" for t in tools)
    assert "ts/lib.ts" in s.call("find_symbol", name_path_pattern="addTwo")
    for name, file, new in (("addTwo", "ts/lib.ts", "total"), ("add_two", "py/lib.py", "total_py")):
        out = s.rename(name, file, new)
        assert out == f"Renamed {name} to {new}: 4 places in 2 files. No line still holds the old name."
    for file, text in BOTH.items():
        assert (s.wt / file).read_text() == text.replace("addTwo", "total").replace("add_two", "total_py")
        assert (s.root / file).read_text() == text
    assert s.changed(s.root) == []
    assert s.changed(s.wt) == [" M py/lib.py", " M py/use.py", " M ts/lib.ts", " M ts/use.ts"]
    s.end()
    assert s.p.returncode == 0 and s.serenas() == []


def test_98_the_main_checkout_beside_it(seat):
    s = seat()
    (s.wt / "ts/lib.ts").write_text(BOTH["ts/lib.ts"].replace("addTwo", "inWorktree"))
    main = {"checkout": str(s.root)}
    assert "ts/lib.ts" in s.call("find_symbol", name_path_pattern="addTwo", **main)
    assert json.loads(s.call("find_symbol", name_path_pattern="addTwo")) == []
    assert "is a main checkout" in s.call("rename_symbol", name_path="addTwo", relative_path="ts/lib.ts", new_name="total", **main)
    assert s.changed(s.root) == []


def test_99_a_rule_of_the_seat(seat, tmp_path):
    s = seat(rules=json.dumps({"permissions": {"deny": [f"Edit(/{tmp_path}/wt/ts/use.ts)"]}}))
    out = s.rename("addTwo", "ts/lib.ts")
    assert "refused, nothing changed: protected: " in out and "ts/use.ts" in out
    assert s.changed(s.wt) == []


def test_105_a_rule_through_a_link_the_view_does_not_hold(seat, tmp_path):
    s = seat(rules=json.dumps({"permissions": {"deny": ["Edit(~/link/ts/use.ts)"]}}))
    (tmp_path / "home/link").symlink_to(s.wt)
    out = s.rename("addTwo", "ts/lib.ts")
    assert "refused, nothing changed: protected: " in out and "(Edit(~/link/ts/use.ts))" in out
    assert s.changed(s.wt) == []


def test_106_a_link_out_of_the_checkout(seat, tmp_path):
    s = seat()
    (s.wt / "ts/hidden.ts").symlink_to(s.root / "ts/lib.ts")
    (s.wt / "ts/usr.ts").symlink_to("/usr/bin/git")
    for name in ("ts/hidden.ts", "ts/usr.ts"):
        out = s.call("get_symbols_overview", relative_path=name)
        assert "points outside the project root" in out, out


def test_100_serena_is_killed_between_calls(seat):
    s = seat()
    s.call("find_symbol", name_path_pattern="addTwo")
    for pid in s.serenas():
        os.kill(pid, signal.SIGKILL)
    time.sleep(1)
    assert "4 places in 2 files" in s.rename("addTwo", "ts/lib.ts")


def test_101_the_session_ends_during_a_rename(seat):
    s = seat()
    s.call("find_symbol", name_path_pattern="addTwo")
    s.send({"id": 99, "method": "tools/call", "params": {"name": "rename_symbol", "arguments": {"checkout": str(s.wt), "name_path": "addTwo", "relative_path": "ts/lib.ts", "new_name": "total"}}})
    time.sleep(0.1)  # one that hasn't begun is dropped
    s.end()
    assert s.changed(s.wt) == [" M ts/lib.ts", " M ts/use.ts"]
    assert s.serenas() == []


def tree(pid):
    """PID and every process under it. It reads only those, so it is quick enough to catch the writer."""
    under = []
    for task in Path(f"/proc/{pid}/task").glob("*/children"):
        with contextlib.suppress(OSError):  # it ended
            under += task.read_text().split()
    return [pid, *(p for child in under for p in tree(int(child)))]


def writer(pid):
    """The process under PID that writes a rename's files, or None."""
    for p in tree(pid):
        with contextlib.suppress(OSError):
            if str(ADAPTER.with_name("safe_rename.py")).encode() in Path(f"/proc/{p}/cmdline").read_bytes().split(b"\0"):
                return p
    return None


@pytest.mark.parametrize("how", serena_front.safe_rename.STOPS)
def test_109_every_process_gets_a_signal_while_the_files_are_written(seat, how):
    s = seat()
    s.call("find_symbol", name_path_pattern="addTwo")
    s.send({"id": 99, "method": "tools/call", "params": {"name": "rename_symbol", "arguments": {"checkout": str(s.wt), "name_path": "addTwo", "relative_path": "ts/lib.ts", "new_name": "total"}}})
    end = time.monotonic() + 30
    while not (held := writer(s.p.pid)):
        assert time.monotonic() < end, "no writer"
    os.kill(held, signal.SIGSTOP)  # held, so that the signal surely comes before the last file is written
    assert s.changed(s.wt) == []
    for pid in tree(s.p.pid)[1:]:  # all but the agent
        with contextlib.suppress(ProcessLookupError):  # one may end with another
            os.kill(pid, how)
    time.sleep(0.5)
    with contextlib.suppress(ProcessLookupError):
        os.kill(held, signal.SIGCONT)
    s.end()
    assert s.changed(s.wt) == [" M ts/lib.ts", " M ts/use.ts"]
    assert s.serenas() == []


@pytest.mark.parametrize("linked", [True, False])
def test_102_what_can_be_written_in_the_view(tmp_path, linked):
    root, common, other = tmp_path / "co", tmp_path / "git", tmp_path / "other"
    for d in (root, common, other):
        d.mkdir()
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(other / "s"))
    fds = [serena_front.in_memory({}) for _ in range(3)]
    script = """for f in "$0" "$1" "$2" "$3" "$HOME" / /etc /usr /tmp/serena; do touch "$f/a" 2>/dev/null && echo "$f"; done
[ -e "$2" ] && echo "$2"; ls -d /run /etc/passwd "$HOME/.ssh" "$HOME/Documents" 2>/dev/null; find / -xdev -type s 2>/dev/null; tail -n +3 /proc/net/dev | cut -d: -f1; ls /proc | grep -c '^[0-9]'"""
    folders = [str(root), str(common), str(other), str(serena_front.HERE)]
    got = subprocess.run([*serena_front.view(str(root), str(common), linked, fds), "sh", "-c", script, *folders], pass_fds=fds, capture_output=True, text=True, check=True).stdout.split()
    for fd in fds:
        os.close(fd)
    assert got[:-1] == [*([str(root)] if linked else []), "/tmp/serena", "lo"]
    assert int(got[-1]) < 8  # its own processes, not the machine's
    assert (root / "a").exists() is linked


def member(name, **more):
    return json.dumps({"name": name, "type": "module", "exports": {"./lib": {"types": "./dist/lib.d.ts", "import": "./dist/lib.js"}}, **more})


SETTINGS = '{"compilerOptions": {"strict": true, "module": "nodenext", "target": "es2022", "declaration": true, "rootDir": "src", "outDir": "dist", "types": []}, "include": ["src"]}'
WORKSPACE = {
    "package.json": '{"private": true, "workspaces": ["packages/*"]}',
    ".gitignore": "dist/\nnode_modules/\n",
    "packages/a/package.json": member("@x/a"),
    "packages/a/tsconfig.json": SETTINGS,
    "packages/a/src/lib.ts": "export function greet(n: string): string { return n; }\nexport interface Shape { area(): number }\n",
    "packages/a/src/own.ts": 'import { greet } from "./lib.js";\nexport const own = greet("own");\n',
    "packages/a/test/lib.test.ts": 'import { greet, type Shape } from "../src/lib.js";\ngreet("a");\nexport class BoxA implements Shape { area() { return 1; } }\n',
    "packages/b/package.json": member("@x/b", dependencies={"@x/a": "*"}),
    "packages/b/tsconfig.json": SETTINGS,
    "packages/b/src/use.ts": 'import { greet } from "@x/a/lib";\nexport const used = greet("b");\n',
    "packages/b/test/name.test.ts": 'import { greet, type Shape } from "@x/a/lib";\ngreet("name");\nexport class BoxB implements Shape { area() { return 2; } }\n',
    "packages/b/test/path.test.ts": 'import { greet } from "../../a/src/lib.js";\ngreet("path");\n',
}
USES = ["packages/a/src/own.ts", "packages/a/test/lib.test.ts", "packages/b/src/use.ts", "packages/b/test/name.test.ts", "packages/b/test/path.test.ts"]
LIBRARY = "packages/a/src/lib.ts"
ALL = "errors, warnings, notes or hints"


def places(answer):
    """The files a lookup names, one for each symbol it found."""
    return sorted(re.findall(r'"relative_path": "([^"]+)"', answer))


def test_153_tests_and_other_packages_in_the_first_lookup(seat):
    s = seat(WORKSPACE)
    answer = s.call("find_referencing_symbols", name_path="greet", relative_path=LIBRARY)
    assert sorted(set(re.findall(r"packages/[\w./]+\.ts", answer))) == USES, answer
    assert s.changed(s.wt) == s.changed(s.root) == []


def test_154_implementations_in_every_package(seat):
    s = seat(WORKSPACE)
    answer = s.call("find_implementations", name_path="Shape", relative_path=LIBRARY)
    assert places(answer) == ["packages/a/test/lib.test.ts", "packages/b/test/name.test.ts"], answer


def test_155_a_first_rename_reaches_the_tests_of_every_package(seat):
    s = seat(WORKSPACE)
    assert s.rename("greet", LIBRARY, "hail") == "Renamed greet to hail: 11 places in 6 files. No line still holds the old name."
    for file, text in WORKSPACE.items():
        assert (s.wt / file).read_text() == text.replace("greet", "hail")
    assert s.changed(s.wt) == [f" M {f}" for f in sorted([LIBRARY, *USES])]
    assert s.changed(s.root) == []


def test_156_a_test_is_checked_with_its_packages_settings(seat):
    s = seat(WORKSPACE)
    for file in USES:
        assert s.call("get_diagnostics_for_file", relative_path=file) == f"TypeScript checked {file} under its package's settings and found no {ALL}."
    (s.wt / USES[1]).write_text(WORKSPACE[USES[1]].replace('greet("a")', "greet(1)"))
    assert "not assignable to parameter of type 'string'" in s.call("get_diagnostics_for_file", relative_path=USES[1])


def test_157_settings_replaced_with_the_same_text(seat):
    """Git replaces a file rather than writing into it, and that takes away what Serena was shown in its place."""
    s = seat(WORKSPACE)
    ask = lambda: s.call("find_referencing_symbols", name_path="greet", relative_path=LIBRARY)
    first = ask()
    for name in ("a", "b"):
        settings = s.wt / f"packages/{name}/tsconfig.json"
        settings.with_name("new").write_text(settings.read_text())
        settings.with_name("new").replace(settings)
    time.sleep(3)  # long enough for the TypeScript server to have seen it
    assert ask() == first and "packages/b/test/path.test.ts" in first


def test_162_a_file_git_ignores_is_not_renamed(seat):
    """The package's own exclude kept these out, and the copy replaces it."""
    options = '{"compilerOptions": {"strict": true, "module": "nodenext", "target": "es2022", "allowJs": true, "types": []}, "exclude": ["build", "test", "gen/old"]}'
    use = 'import { greet } from "../src/lib.js";\ngreet("a");\n'
    s = seat({"package.json": '{"type": "module"}', ".gitignore": "build/\nout/\ngen/\n", "tsconfig.json": options, "src/lib.ts": WORKSPACE[LIBRARY], "test/a.test.ts": use})
    made = {"build/out.js": use, "test/out/b.js": use.replace("../", "../../"), "gen/old/c.ts": use.replace("../", "../../")}
    taken = s.wt / "gen/api.ts"  # the package takes this one in, so it is renamed as before
    taken.parent.mkdir()
    taken.write_text(use)
    for name, text in made.items():
        (s.wt / name).parent.mkdir()
        (s.wt / name).write_text(text)
    assert s.rename("greet", "src/lib.ts", "hail").startswith("Renamed greet to hail: 5 places in 3 files.")
    assert {n: (s.wt / n).read_text() for n in made} == made
    assert taken.read_text() == use.replace("greet", "hail")
    assert s.changed(s.wt) == [" M src/lib.ts", " M test/a.test.ts", "!! build/", "!! gen/", "!! test/out/"]


@pytest.mark.parametrize("linked", [True, False])
def test_163_a_settings_file_that_goes_away_is_not_put_back(tmp_path, linked):
    root, common = tmp_path / "co", tmp_path / "git"
    root.mkdir()
    common.mkdir()
    fds = [serena_front.in_memory({}) for _ in range(4)]
    command = serena_front.view(str(root), str(common), linked, fds[:3], [(f"{root}/pkg/tsconfig.json", fds[3])])
    done = subprocess.run([*command, "true"], pass_fds=fds, capture_output=True, text=True)
    for fd in fds:
        os.close(fd)
    assert done.returncode == 1 and "Can't find source path" in done.stderr
    assert list(root.iterdir()) == []


def server_of(seat):
    """The TypeScript server's processes under this seat's front."""
    found = []
    for pid in tree(seat.p.pid):
        with contextlib.suppress(OSError):
            if b"tsserver.js" in Path(f"/proc/{pid}/cmdline").read_bytes():
                found.append(pid)
    return found


def test_171_typescript_stops_between_calls(seat):
    s = seat(WORKSPACE)
    ask = lambda: s.call("find_referencing_symbols", name_path="greet", relative_path=LIBRARY)
    first, servers = ask(), server_of(s)
    assert len(servers) == 1 and b"--max-old-space-size=1024" in Path(f"/proc/{servers[0]}/cmdline").read_bytes()
    os.kill(servers[0], signal.SIGKILL)
    time.sleep(1)
    assert ask() == first and "packages/b/test/path.test.ts" in first


@pytest.mark.parametrize("tool", ["find_symbol", "find_referencing_symbols", "rename_symbol"])
def test_172_typescript_stops_during_a_call(seat, tool):
    s = seat(WORKSPACE)
    s.call("find_symbol", name_path_pattern="Shape")
    (server,) = server_of(s)
    os.kill(server, signal.SIGSTOP)  # held, so that it surely stops before it answers
    given = {"find_symbol": {"name_path_pattern": "greet"}, "find_referencing_symbols": {"name_path": "greet", "relative_path": LIBRARY}}
    given["rename_symbol"] = {**given["find_referencing_symbols"], "new_name": "hail"}
    s.n += 1
    s.send({"id": s.n, "method": "tools/call", "params": {"name": tool, "arguments": {"checkout": str(s.wt), **given[tool]}}})
    time.sleep(1)
    os.kill(server, signal.SIGKILL)
    answer = json.loads(s.p.stdout.readline())
    assert answer["id"] == s.n
    assert "TypeScript stopped during this call" in answer["result"]["content"][0]["text"], answer
    assert ("nothing changed" in answer["result"]["content"][0]["text"]) is (tool == "rename_symbol")
    assert s.changed(s.wt) == []
    assert s.rename("greet", LIBRARY, "hail").startswith("Renamed greet to hail: 11 places in 6 files.")


def test_194_two_agents_and_one_place(seat, tmp_path):
    """The second agent's Serena starts once the first one's, which is idle, has made room, and both stay right."""
    (tmp_path / "two").mkdir()
    one, two = seat(places=1), Seat(tmp_path / "two", BOTH, places=1, room=tmp_path / "room")
    try:
        assert "ts/lib.ts" in one.call("find_symbol", name_path_pattern="addTwo")
        first = one.serenas()
        assert first
        assert "ts/lib.ts" in two.call("find_symbol", name_path_pattern="addTwo")
        assert one.serenas() == [] and two.serenas()
        assert "4 places in 2 files" in one.rename("addTwo", "ts/lib.ts")
        assert two.serenas() == []
    finally:
        two.end()


def test_203_a_slow_typescript_does_not_mean_no_errors(seat):
    s = seat(WORKSPACE)
    (s.wt / USES[1]).write_text(WORKSPACE[USES[1]].replace('greet("a")', "greet(1)"))
    s.call("find_symbol", name_path_pattern="Shape")
    (server,) = server_of(s)
    os.kill(server, signal.SIGSTOP)
    s.n += 1
    s.send({"id": s.n, "method": "tools/call", "params": {"name": "get_diagnostics_for_file", "arguments": {"checkout": str(s.wt), "relative_path": USES[1]}}})
    time.sleep(8)  # longer than Serena would wait for it
    os.kill(server, signal.SIGCONT)
    assert "not assignable to parameter of type 'string'" in s.p.stdout.readline()
    (s.wt / USES[1]).write_text(WORKSPACE[USES[1]])
    assert s.call("get_diagnostics_for_file", relative_path=USES[1]) == f"TypeScript checked {USES[1]} under its package's settings and found no {ALL}."


@pytest.mark.parametrize("file, text, says", [("ts/new.ts", "const x = (;\n", "Expression expected"), ("py/new.py", "import lib\nlib.add_three()\n", "add_three")])
def test_204_errors_in_the_first_call(seat, file, text, says):
    s = seat()
    (s.wt / file).write_text(text)
    assert says in s.call("get_diagnostics_for_file", relative_path=file)


@pytest.mark.parametrize(
    "file, says",
    [
        ("ts/lib.ts", "TypeScript checked ts/lib.ts under its package's settings and found no errors in the lines asked about."),
        ("py/lib.py", "Pyright reported no errors for py/lib.py in the lines asked about. It reports none either for a file that the project's settings ignore."),
    ],
)
def test_210_a_file_with_nothing_wrong_says_who_checked_it(seat, file, says):
    s = seat()
    said = next(t["description"] for t in s.rpc("tools/list", {})["tools"] if t["name"] == "get_diagnostics_for_file")
    assert "in one TypeScript, JavaScript or Python file" in said and "If it couldn't check the file, the call fails and says why." in said
    assert s.call("get_diagnostics_for_file", relative_path=file, min_severity=1, start_line=0, end_line=1) == says
    assert "min_severity must be one of" in s.call("get_diagnostics_for_file", relative_path=file, min_severity=5)


def test_216_a_long_answer_is_cut_and_sent_once(seat):
    s = seat({"tsconfig.json": TS["tsconfig.json"], "src/lib.ts": "export function hit() {}\n", **{f"src/use{n}.ts": 'import { hit } from "./lib.js";\n' + "hit();\n" * 3 for n in range(250)}})
    got = s.rpc("tools/call", {"name": "find_referencing_symbols", "arguments": {"checkout": str(s.wt), "name_path": "hit", "relative_path": "src/lib.ts"}})
    assert "structuredContent" not in got
    (part,) = got["content"]
    assert 100 < len(part["text"]) <= 36000 and "The answer is too long" in part["text"]


def test_219_serena_starts_again_after_a_start_that_failed(seat):
    """Reading the ignore files fails here because of a rule that Serena can't read. A folder that goes meanwhile fails in the same place."""
    s = seat()
    (s.wt / "ts/.gitignore").write_text("[z-a]\n")
    for _ in range(2):  # it is tried again at each call, and says so again
        said = s.call("find_symbol", name_path_pattern="add_two")
        assert said.endswith("Serena couldn't start on this checkout, so nothing was looked up or changed. The next call starts it again. It said: The ignored patterns could not be computed. Either a folder went while Serena read the checkout, or an ignore file holds a rule that Serena can't read")
    (s.wt / "ts/.gitignore").unlink()
    assert "py/lib.py" in s.call("find_symbol", name_path_pattern="add_two")
