"""The adapter with the real Serena 2.1.0 and its language servers, in throwaway projects. Runs with SERENA_LIVE=1."""

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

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
        return self.rpc("tools/call", {"name": tool, "arguments": arguments})["content"][0]["text"]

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
