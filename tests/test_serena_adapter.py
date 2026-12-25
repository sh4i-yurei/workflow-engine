"""The adapter with stand-ins for the parts of Serena it replaces. The live cases use the real ones."""

import importlib
import importlib.metadata
import runpy
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

FILE = Path(__file__).resolve().parents[1] / "tools/serena_adapter.py"
LIB = "export function addTwo() {}\n"


@pytest.fixture
def serena(monkeypatch):
    """Serena's six modules, with only what the adapter touches."""
    seen = SimpleNamespace(found=[], argv=None, version="2.1.0")

    class Retriever:
        def find(self, name_path_pattern, include_kinds=None, exclude_kinds=None, substring_matching=False, within_relative_path=None):
            assert self.project.project_root  # Serena's search needs the retriever it was called on
            seen.found.append((name_path_pattern, include_kinds, exclude_kinds, substring_matching, within_relative_path))
            return [f"{name_path_pattern}@{within_relative_path}"]

    class TypeScript:
        def _create_tsserver_initialization_options(self):
            return self.stock

    def top_level():
        seen.argv = list(sys.argv)
        return 7

    class Task:
        def __init__(self, function, name, logged=True, timeout=None):
            self.function, self.rest = function, (name, logged, timeout)

        def run(self):
            with ThreadPoolExecutor(1) as own:
                return own.submit(self.function).result()

    class Tool:
        def apply_ex(self, log_call=True, catch_exceptions=True, mcp_ctx=None, **kwargs):
            return self.own(log_call, catch_exceptions, mcp_ctx, **kwargs)

    parts = {
        "serena.tools": {"Tool": Tool},
        "serena.task_executor": {"TaskExecutor": type("TaskExecutor", (), {"Task": Task})},
        "serena.code_editor": {"LanguageServerCodeEditor": type("Editor", (), {})},
        "serena.symbol": {"LanguageServerSymbolRetriever": Retriever},
        "solidlsp.language_servers.typescript_language_server": {"TypeScriptLanguageServer": TypeScript},
        "serena.cli": {"top_level": top_level},
    }
    for name in ["serena", "solidlsp", "solidlsp.language_servers", *parts]:
        module = ModuleType(name)
        module.__path__ = []
        vars(module).update(parts.get(name, {}))
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: seen.version if name == "serena-agent" else None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delitem(sys.modules, "tools.serena_adapter", raising=False)
    seen.load = lambda: importlib.import_module("tools.serena_adapter")
    yield seen
    sys.modules.pop("tools.serena_adapter", None)


@pytest.fixture
def root(tmp_path):
    root = tmp_path / "co"
    for name, text in {"src/lib.ts": LIB, "src/use.ts": "addTwo();\n", "src/none.ts": "x;\n", "a.md": "addTwo\n", "b/c.ts": "addTwoMore\n"}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def test_21_another_version(serena):
    serena.version = "2.2.0"
    with pytest.raises(SystemExit, match="^serena-adapter: this was written for Serena 2.1.0, and another version is installed$"):
        serena.load()


def finder(serena, root):
    r = serena.load().Retriever()
    r.project = SimpleNamespace(project_root=str(root))
    servers = [SimpleNamespace(is_ignored_path=lambda f, e=e: not f.endswith(e)) for e in (".py", ".ts")]
    r._ls_manager = SimpleNamespace(iter_language_servers=lambda: iter(servers))
    return r


def test_22_a_lookup_asks_only_about_files_that_hold_the_name(serena, root):
    r = finder(serena, root)
    assert r.find("Some/addTwo", [1], exclude_kinds=[2]) == ["Some/addTwo@src/lib.ts", "Some/addTwo@src/use.ts"]
    assert serena.found == [("Some/addTwo", [1], [2], False, "src/lib.ts"), ("Some/addTwo", [1], [2], False, "src/use.ts")]
    assert r.find("addTwo", substring_matching=True, within_relative_path="b") == ["addTwo@b/c.ts"]
    assert serena.found[2:] == [("addTwo", None, None, True, "b/c.ts")]


def test_23_a_lookup_in_one_file_is_serenas_own(serena, root):
    r = finder(serena, root)
    for file in ("src/none.ts", "gone.ts"):
        assert r.find("addTwo", [1], [2], True, file) == [f"addTwo@{file}"]
    assert serena.found == [("addTwo", [1], [2], True, "src/none.ts"), ("addTwo", [1], [2], True, "gone.ts")]


@pytest.fixture
def editor(serena, root, tmp_path):
    """The adapter's editor, with a language server that knows two files, and an agent's rules."""
    (tmp_path / "home/.claude").mkdir(parents=True)
    (tmp_path / "home/.claude/settings.json").write_text("{}")
    adapter = serena.load()
    is_open = set()

    class Language:
        def is_ignored_path(self, f):
            return not f.endswith(".ts")

        @contextmanager
        def open_file(self, f):
            is_open.add(f)
            yield

        def request_rename_symbol_edit(self, relative_file_path, line, column, new_name):
            assert (relative_file_path, line, column, is_open) == ("src/lib.ts", 0, 16, {"src/lib.ts", "src/use.ts"})
            at = lambda c: {"range": {"start": {"line": 0, "character": c}, "end": {"line": 0, "character": c + 6}}, "newText": new_name}
            return {"changes": {(root / "src/lib.ts").as_uri(): [at(16)], (root / "src/use.ts").as_uri(): [at(0)]}}

    editor = adapter.Editor()
    editor.project_root = str(root)
    editor._get_language_server = {"src/lib.ts": Language()}.__getitem__
    editor._find_unique_symbol = lambda name, file: (
        {("addTwo", "src/lib.ts"): SimpleNamespace(location=SimpleNamespace(line=0, column=16))}[name, file] if is_open else None
    )
    editor.adapter = adapter
    editor.asker = {"rules": []}
    return editor


def context(meta):
    return SimpleNamespace(request_context=SimpleNamespace(meta=meta))


def rename_in_a_task(editor, meta="own", **limit):
    """The task that a call queues, as Serena does: the tool runs on one thread, and its task on another."""
    assert hasattr(editor.adapter, "Tool"), "the adapter takes no rules from a tool call"
    tool = editor.adapter.Tool()
    tool.own = lambda *_, **__: editor.adapter.TaskExecutor.Task(lambda: editor.rename_symbol("addTwo", "src/lib.ts", "sum"), "RenameSymbolTool", **limit)
    return tool.apply_ex(mcp_ctx=context({"workflow-engine/asker": editor.asker} if meta == "own" else meta))


def test_24_a_rename(editor, root):
    task = rename_in_a_task(editor, logged=False)
    assert task.rest == ("RenameSymbolTool", False, None)
    assert task.run().split("\n") == [
        "Renamed addTwo to sum: 2 places in 2 files.",
        "Lines that still hold the old name: 1, code files first. Check each one: code that uses the symbol through built files isn't renamed.",
        "a.md:1",
    ]
    assert ((root / "src/lib.ts").read_text(), (root / "src/use.ts").read_text()) == ("export function sum() {}\n", "sum();\n")


@pytest.mark.parametrize(
    "stock, want",
    [
        ({"a": 1}, {"a": 1, "tsserver": {"useSyntaxServer": "never"}}),
        ({"tsserver": {"path": "/x", "useSyntaxServer": "auto"}}, {"tsserver": {"path": "/x", "useSyntaxServer": "never"}}),
    ],
)
def test_25_one_typescript_server(serena, stock, want):
    server = serena.load().TypeScript()
    server.stock = stock
    assert server._create_tsserver_initialization_options() == want


def test_26_run_as_a_program(serena, monkeypatch):
    monkeypatch.setattr(sys, "argv", [str(FILE), "start-mcp-server", "--x"])
    with pytest.raises(SystemExit) as end:
        runpy.run_path(str(FILE), run_name="__main__")
    assert (end.value.code, serena.argv) == (7, ["serena", "start-mcp-server", "--x"])


@pytest.mark.parametrize("meta", [None, {}, {"other": 1}])
def test_27_a_rename_without_the_agents_rules(editor, root, meta):
    rename_in_a_task(editor)  # an earlier call's rules aren't used for this one
    with pytest.raises(Exception, match="^nothing changed: the call came without the asking agent's rules$"):
        rename_in_a_task(editor, meta).run()
    assert (root / "src/lib.ts").read_text() == LIB


def test_69_a_tool_call_is_serenas_own(serena):
    adapter = serena.load()
    assert hasattr(adapter, "Tool"), "the adapter leaves a tool call alone"
    tool, seen, here = adapter.Tool(), [], context(None)
    tool.own = lambda *given, **more: seen.append((given, more)) or "said"
    assert (tool.apply_ex(False, False, here, name="x"), tool.apply_ex(log_call=False), tool.apply_ex()) == ("said",) * 3
    assert seen == [((False, False, here), {"name": "x"}), ((False, True, None), {}), ((True, True, None), {})]


def test_48_the_time_limit_counts_from_when_the_call_was_queued(editor, root, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(editor.adapter, "time", SimpleNamespace(monotonic=lambda: now[0]))
    late = rename_in_a_task(editor, timeout=60)
    assert late.rest == ("RenameSymbolTool", True, 60)
    now[0] += 31
    with pytest.raises(Exception, match="^nothing changed: under 30 seconds of Serena's time limit were left"):
        late.run()
    assert (root / "src/lib.ts").read_text() == LIB
    in_time = rename_in_a_task(editor, timeout=60)
    now[0] += 30
    assert in_time.run().startswith("Renamed addTwo to sum: 2 places in 2 files.")


def test_120_a_task_that_no_tool_call_queued(serena):
    # Serena queues tasks of its own as it starts, on a thread no call has passed through.
    assert serena.load().TaskExecutor.Task(lambda: "ran", "startup").run() == "ran"
