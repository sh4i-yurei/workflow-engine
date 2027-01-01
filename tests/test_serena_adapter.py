"""The adapter with stand-ins for the parts of Serena it replaces. The live cases use the real ones."""

import importlib
import importlib.metadata
import inspect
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
    """Serena's seven modules, with only what the adapter touches."""
    seen = SimpleNamespace(found=[], argv=None, version="2.1.0")

    class Retriever:
        def find(self, name_path_pattern, include_kinds=None, exclude_kinds=None, substring_matching=False, within_relative_path=None):
            assert self.project.project_root  # Serena's search needs the retriever it was called on
            seen.found.append((name_path_pattern, include_kinds, exclude_kinds, substring_matching, within_relative_path))
            return [f"{name_path_pattern}@{within_relative_path}"]

    class TypeScript:
        """One package's answers at a time, as TypeScript gives them: only for the file it is asked about."""

        _crash_message = None

        def _create_tsserver_initialization_options(self):
            return self.stock

        def is_ignored_path(self, f):
            return f.endswith((".py", ".md"))

        @contextmanager
        def open_file(self, f):
            self.open.append(f)
            self.opened.append(f)
            try:
                yield
            finally:
                self.open.remove(f)

        def _validate_text_document_diagnostics_request(self, *given):
            self.asked.append(("valid", *given))
            return "file:///co/" + given[0]

        def request_text_document_diagnostics(self, relative_file_path, start_line=0, end_line=-1, min_severity=4):
            return []  # what Serena says when nothing was published in time

        def _filter_diagnostics(self, found, *given):
            self.asked.append(("filter", *given))
            return found

        def request_references(self, *at):
            self.asked.append(("references", *at, *self.open))
            return [{"relativePath": f, "range": {"start": {"line": line, "character": column}}} for f, line, column in self.uses]

        def request_implementation(self, *at):
            self.asked.append(("implementation", *at, *self.open))
            return getattr(self, "answers", {}).get(at[0], [f"found from {at[0]}"])

    class SolidLSPException(Exception):
        """What a request raises when the server answers with an error, or has gone."""

        def __init__(self, message, cause):
            super().__init__(message)
            self.cause = cause

        def is_language_server_terminated(self):
            return isinstance(self.cause, EOFError)

    class Pyright:
        """Answers about an open file with what the test gives it, or raises it as Serena does."""

        opens, says = False, {"kind": "full", "items": []}

        @property
        def server(self):
            return SimpleNamespace(send=SimpleNamespace(text_document_diagnostic=self.told))

        def told(self, params):
            assert (self.opens, params) == (True, {"textDocument": {"uri": "file:///co/a/x.py"}})
            if isinstance(self.says, TimeoutError):
                raise self.says
            if isinstance(self.says, Exception):
                raise SolidLSPException("Error processing request", self.says)
            return self.says

        @contextmanager
        def open_file(self, f):
            self.opens = f == "a/x.py"
            try:
                yield
            finally:
                self.opens = False

        def _validate_text_document_diagnostics_request(self, *given):
            self.checked = given
            return "file:///co/" + given[0]

        def request_text_document_diagnostics(self, relative_file_path, start_line=0, end_line=-1, min_severity=4):
            return []  # what Serena says when the request is refused

        def _filter_diagnostics(self, found, *given):
            return found, given

    def top_level():
        seen.argv = list(sys.argv)
        return 7

    class Task:
        def __init__(self, function, name, logged=True, timeout=None):
            self.function, self.rest = function, (name, logged, timeout)

        def run(self):
            with ThreadPoolExecutor(1) as own:
                return own.submit(self.function).result()

    class Project:
        def create_language_server_manager(self):
            return self.made()

    class Tool:
        def apply_ex(self, log_call=True, catch_exceptions=True, mcp_ctx=None, **kwargs):
            return self.own(log_call, catch_exceptions, mcp_ctx, **kwargs)

    class Lookup(Tool):
        def create_language_server_symbol_retriever(self):
            return SimpleNamespace(get_language_server=self.servers.__getitem__)

    class References(Lookup):
        def apply(self, name_path: str, relative_path: str, include_kinds: list[int] = [], max_answer_chars: int = -1) -> str:  # noqa: B006
            """Finds references."""
            seen.found.append(("references", name_path, relative_path, include_kinds, max_answer_chars, *self.servers[relative_path].open))
            return self.said

    class Implementations(Lookup):
        def apply(self, name_path: str, relative_path: str, include_info: bool = False) -> str:
            """Finds implementations."""
            seen.found.append(("implementations", name_path, relative_path, include_info, *self.servers[relative_path].open))
            return self.said

    parts = {
        "serena.tools": {"Tool": Tool, "FindReferencingSymbolsTool": References, "FindImplementationsTool": Implementations, "RenameSymbolTool": type("Rename", (Tool,), {}), "GetDiagnosticsForFileTool": type("Diagnostics", (Tool,), {}), "ToolCallError": type("ToolCallError", (Exception,), {})},
        "serena.task_executor": {"TaskExecutor": type("TaskExecutor", (), {"Task": Task})},
        "serena.code_editor": {"LanguageServerCodeEditor": type("Editor", (), {})},
        "serena.project": {"Project": Project},
        "serena.symbol": {"LanguageServerSymbolRetriever": Retriever},
        "solidlsp.ls_exceptions": {"SolidLSPException": SolidLSPException},
        "solidlsp.language_servers.typescript_language_server": {"TypeScriptLanguageServer": TypeScript},
        "solidlsp.language_servers.pyright_server": {"PyrightServer": Pyright},
        "serena.cli": {"top_level": top_level},
    }
    for name in ["serena", "solidlsp", "solidlsp.language_servers", *parts]:
        module = ModuleType(name)
        module.__path__ = []
        vars(module).update(parts.get(name, {}))
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: seen.version if name == "serena-agent" else None)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("TYPESCRIPT_MEMORY", "1234")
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
            editor.asked()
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
    editor.asker, editor.asked = {"rules": []}, lambda: None
    return editor


def context(meta):
    return SimpleNamespace(request_context=SimpleNamespace(meta=meta))


def rename_in_a_task(editor, meta="own", **limit):
    """The task that a call queues, as Serena does: the tool runs on one thread, and its task on another."""
    assert hasattr(editor.adapter, "Tool"), "the adapter takes no rules from a tool call"
    tool = editor.adapter.RenameSymbolTool()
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
        ({"a": 1}, {"a": 1, "maxTsServerMemory": 1234, "tsserver": {"useSyntaxServer": "never"}}),
        ({"tsserver": {"path": "/x", "useSyntaxServer": "auto"}}, {"maxTsServerMemory": 1234, "tsserver": {"path": "/x", "useSyntaxServer": "never"}}),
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


PLAIN = "TypeScript checked a/x.ts under its package's settings and found no "
SCRIPT = " In JavaScript it looks only for syntax errors, unless those settings turn on checkJs."
IGNORED = " It reports none either for a file that the project's settings ignore."


@pytest.mark.parametrize(
    "file, given, says",
    [
        ("a/x.ts", {}, PLAIN + "errors, warnings, notes or hints."),
        ("a/x.ts", {"start_line": 0, "end_line": -1, "min_severity": 4, "max_answer_chars": -1}, PLAIN + "errors, warnings, notes or hints."),
        ("a/x.ts", {"min_severity": 3}, PLAIN + "errors, warnings or notes."),
        ("a/x.ts", {"min_severity": 2}, PLAIN + "errors or warnings."),
        ("a/x.ts", {"min_severity": 1}, PLAIN + "errors."),
        ("a/x.ts", {"start_line": 1}, PLAIN + "errors, warnings, notes or hints in the lines asked about."),
        ("a/x.ts", {"end_line": 5, "min_severity": 1}, PLAIN + "errors in the lines asked about."),
        *((f"a/x.{end}", {"min_severity": 1}, PLAIN.replace("x.ts", f"x.{end}") + "errors." + SCRIPT) for end in ("js", "jsx", "mjs", "cjs")),
        ("a/x.py", {"min_severity": 1}, "Pyright reported no errors for a/x.py." + IGNORED),
        ("a/x.pyi", {"min_severity": 2, "end_line": 5}, "Pyright reported no errors or warnings for a/x.pyi in the lines asked about." + IGNORED),
    ],
)
def test_206_empty_diagnostics_say_who_checked_the_file(serena, file, given, says):
    serena.load()
    tool = sys.modules["serena.tools"].GetDiagnosticsForFileTool()
    tool.own = lambda *_, **__: "{}"
    assert tool.apply_ex(relative_path=file, **given) == says


def test_207_only_empty_diagnostics_are_put_into_words(serena):
    serena.load()
    tools = sys.modules["serena.tools"]
    for kind, said in ((tools.GetDiagnosticsForFileTool, '{"a/x.ts": {}}'), (tools.Tool, "{}"), (tools.FindReferencingSymbolsTool, "{}")):
        tool = kind()
        tool.own = lambda *_, said=said, **__: said
        assert tool.apply_ex(relative_path="a/x.ts") == said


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


@pytest.fixture
def lookup(serena, root):
    """Makes one of the two lookup tools on a checkout with three packages, a file on its own, and a file Serena doesn't cover."""
    texts = {f"packages/{p}/tsconfig.json": "{}" for p in "abc"}
    texts |= {f"packages/a/src/{n}.ts": "addTwo();\n" for n in ("lib", "one", "two")} | {"packages/b/test/x.test.ts": "addTwo();\n", "packages/c/no.ts": "x;\n"}
    texts |= {"packages/b/run.js": "addTwo();\n", "packages/c/built.d.ts": "addTwo;\n", "s.py": "addTwo\n"}
    for name, text in texts.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    adapter = serena.load()

    def make(tool, server=None):
        one = getattr(adapter, tool)()
        one.project, one.said = SimpleNamespace(project_root=str(root)), "said"
        one.server = server or adapter.TypeScript()
        one.server.open, one.server.opened, one.server.asked = [], [], []
        one.servers = {"packages/a/src/lib.ts": one.server, "s.py": one.server}
        return one

    make.adapter = adapter
    return make


# One of each package's files, then those that TypeScript may not take as part of a package.
OPENED = ["packages/a/src/lib.ts", "packages/b/test/x.test.ts", "packages/b/run.js", "packages/c/built.d.ts", "src/lib.ts", "src/use.ts"]
TOOLS = ["FindReferencingSymbolsTool", "FindImplementationsTool"]


@pytest.mark.parametrize("tool", TOOLS)
def test_145_a_lookup_has_every_package_that_holds_the_name_open(serena, lookup, tool):
    one = lookup(tool)
    assert one.apply("Some/addTwo[1]", "packages/a/src/lib.ts") == "said"
    assert (one.server.opened, one.server.open) == (OPENED, [])
    assert serena.found == [
        ("references", "Some/addTwo[1]", "packages/a/src/lib.ts", [], -1, *OPENED)
        if tool == TOOLS[0]
        else ("implementations", "Some/addTwo[1]", "packages/a/src/lib.ts", False, *OPENED)
    ]


def test_146_a_lookup_passes_on_everything_it_was_given(serena, lookup):
    lookup(TOOLS[0]).apply("addTwo", "packages/a/src/lib.ts", [5], max_answer_chars=9)
    lookup(TOOLS[1]).apply(name_path="addTwo", relative_path="packages/a/src/lib.ts", include_info=True)
    assert [found[1:5] for found in serena.found] == [("addTwo", "packages/a/src/lib.ts", [5], 9), ("addTwo", "packages/a/src/lib.ts", True, OPENED[0])]


@pytest.mark.parametrize("most, more", [(6, ""), (5, "\n1 more files hold the name and weren't opened, so uses in them may be missing. Search the text for it."), (2, "\n4 more files hold the name and weren't opened, so uses in them may be missing. Search the text for it.")])
@pytest.mark.parametrize("tool", TOOLS)
def test_147_a_lookup_that_cannot_open_every_file_says_so(lookup, monkeypatch, tool, most, more):
    assert lookup.adapter.support.MOST_FILES == 300
    monkeypatch.setattr(lookup.adapter.support, "MOST_FILES", most)
    one = lookup(tool)
    assert one.apply("addTwo", "packages/a/src/lib.ts") == "said" + more
    assert (one.server.opened, one.server.open) == (OPENED[:most], [])


@pytest.mark.parametrize("tool", TOOLS)
def test_148_a_lookup_that_fails_leaves_no_file_open(lookup, tool):
    one = lookup(tool)
    del one.said
    with pytest.raises(AttributeError, match="said"):
        one.apply("addTwo", "packages/a/src/lib.ts")
    assert (one.server.opened, one.server.open) == (OPENED, [])


@pytest.mark.parametrize("tool", TOOLS)
def test_149_a_lookup_in_another_language_is_serenas_own(serena, lookup, tool):
    one = lookup(tool, SimpleNamespace(is_ignored_path=lambda f: False))  # it has no open_file, so opening one fails
    assert one.apply("addTwo", "s.py") == "said"
    assert [found[:3] for found in serena.found] == [("references" if tool == TOOLS[0] else "implementations", "addTwo", "s.py")]


def test_150_serena_describes_the_lookups_to_the_agent_as_before(lookup):
    # Serena makes a tool's description and its inputs from these.
    references, implementations = (getattr(lookup.adapter, tool).apply for tool in TOOLS)
    assert (references.__doc__, implementations.__doc__) == ("Finds references.", "Finds implementations.")
    assert list(inspect.signature(references).parameters) == ["self", "name_path", "relative_path", "include_kinds", "max_answer_chars"]
    assert inspect.signature(implementations).parameters["include_info"].default is False
    assert inspect.signature(implementations).return_annotation is str


def test_151_implementations_are_asked_for_once_in_each_package(lookup):
    server = lookup(TOOLS[1]).server
    server.repository_root_path = lookup(TOOLS[1]).project.project_root
    server.uses = [("packages/b/test/x.test.ts", 8, 9), ("packages/a/src/two.ts", 1, 2), ("packages/a/src/early.ts", 3, 4), ("src/use.ts", 5, 6)]
    assert server.request_implementation("packages/a/src/lib.ts", 0, 16) == [
        "found from packages/a/src/lib.ts",
        "found from packages/b/test/x.test.ts",
        "found from src/use.ts",
    ]
    # In the package it is defined in, the definition stands for the uses. In the others, one use does, in a file that is open.
    assert server.asked == [
        ("implementation", "packages/a/src/lib.ts", 0, 16),
        ("references", "packages/a/src/lib.ts", 0, 16),
        ("implementation", "packages/b/test/x.test.ts", 8, 9, "packages/b/test/x.test.ts"),
        ("implementation", "src/use.ts", 5, 6, "src/use.ts"),
    ]
    assert server.open == []


def test_154_each_implementation_is_named_once(lookup):
    """A JavaScript file is opened by itself, so TypeScript is asked twice in its package and answers the same both times."""
    server = lookup(TOOLS[1]).server
    server.repository_root_path = lookup(TOOLS[1]).project.project_root
    server.uses = [("packages/b/test/x.test.ts", 8, 9), ("packages/b/test/helper.js", 1, 1)]
    server.answers = dict.fromkeys(["packages/b/test/x.test.ts", "packages/b/test/helper.js"], ["found in b"])
    assert server.request_implementation("packages/a/src/lib.ts", 0, 16) == ["found from packages/a/src/lib.ts", "found in b"]
    assert [asked[1] for asked in server.asked if asked[0] == "implementation"][1:] == ["packages/b/test/x.test.ts", "packages/b/test/helper.js"]


def test_152_implementations_with_no_use_elsewhere(lookup):
    server = lookup(TOOLS[1]).server
    server.repository_root_path, server.uses = lookup(TOOLS[1]).project.project_root, []
    assert server.request_implementation("packages/a/src/lib.ts", 0, 16) == ["found from packages/a/src/lib.ts"]
    assert server.opened == []


STOPPED = "TypeScript stopped during this call, most likely because it ran out of memory, so its answer isn't given. The next call starts it again"


def typescript(adapter):
    """The TypeScript server as Serena starts it."""
    server = adapter.TypeScript()
    server.stock = {}
    server._create_tsserver_initialization_options()
    return server


@pytest.mark.parametrize("fails", [False, True])
def test_165_a_lookup_while_typescript_stops_has_no_answer(serena, fails):
    adapter = serena.load()
    typescript(adapter)  # an older one, which Serena has replaced
    server, tool = typescript(adapter), adapter.FindReferencingSymbolsTool()

    def own(*_, **__):
        server._crash_message = "Exited"
        if fails:
            raise ValueError("No symbol matching 'addTwo' found")
        return "[]"

    tool.own = own
    with pytest.raises(adapter.ToolCallError, match=f"^{STOPPED}$"):
        tool.apply_ex()


def test_166_a_call_after_typescript_stopped_ends_serena(serena, monkeypatch):
    adapter, ends = serena.load(), []
    old = typescript(adapter)
    server, tool = typescript(adapter), adapter.Tool()
    tool.own = lambda *_, **__: "said"

    def leave(code):
        ends.append(code)
        raise SystemExit

    monkeypatch.setattr(adapter.os, "_exit", leave)
    old._crash_message = "Exited"  # Serena has another one now
    assert (tool.apply_ex(), ends) == ("said", [])
    server._crash_message = "Exited"
    with pytest.raises(SystemExit):
        tool.apply_ex()
    assert ends == [70]


@pytest.mark.parametrize("when", ["asked", "found"])
def test_167_a_rename_while_typescript_stops_changes_nothing(editor, root, when):
    server = typescript(editor.adapter)

    def stop(*_):
        server._crash_message = "Exited"
        if when == "found":
            raise ValueError("No symbol matching 'addTwo' found")

    if when == "asked":
        editor.asked = stop
    else:
        editor._find_unique_symbol = stop
    with pytest.raises(Exception, match=f"^nothing changed: {STOPPED}$"):
        rename_in_a_task(editor).run()
    assert (root / "src/lib.ts").read_text() == LIB


def test_168_a_rename_that_is_done_says_so_when_typescript_stops_after_it(serena):
    adapter = serena.load()
    server, tool = typescript(adapter), adapter.RenameSymbolTool()

    def own(*_, **__):
        server._crash_message = "Exited"
        return "Renamed"

    tool.own = own
    assert tool.apply_ex() == "Renamed"


@pytest.fixture
def checker(serena):
    """A TypeScript server that finds what a test gives it, and only in a file that is open."""
    server = serena.load().TypeScript()
    server.repository_root_path, server.open, server.opened, server.asked = "/co", [], [], []
    server.finds = {}

    def execute_command(params):
        assert server.open == ["a/x.ts"]
        assert params["command"] == "typescript.tsserverRequest"
        (kind, given) = params["arguments"]
        server.asked.append((kind, given))
        said = server.finds.get(kind, {"success": True, "body": []})
        if isinstance(said, TimeoutError):
            raise said  # Serena wraps every other error, and not this one
        if isinstance(said, Exception):
            raise sys.modules["solidlsp.ls_exceptions"].SolidLSPException("Error processing request", said)
        return said

    server.server = SimpleNamespace(send=SimpleNamespace(execute_command=execute_command))
    return server


KINDS = ["syntacticDiagnosticsSync", "semanticDiagnosticsSync", "suggestionDiagnosticsSync"]


def wrong(text, category, **more):
    return {"success": True, "body": [{"text": text, "category": category, "start": {"line": 3, "offset": 1}, "end": {"line": 4, "offset": 9}, **more}]}


def test_217_diagnostics_are_typescripts_own_answer(checker):
    checker.finds = {KINDS[0]: wrong("a", "error", code=1), KINDS[1]: wrong("b", "warning", code=2), KINDS[2]: wrong("c", "suggestion")}
    at = {"start": {"line": 2, "character": 0}, "end": {"line": 3, "character": 8}}
    same = {"uri": "file:///co/a/x.ts", "range": at, "source": "typescript"}
    assert checker.request_text_document_diagnostics("a/x.ts", 1, 9, min_severity=3) == [
        {**same, "message": "a", "severity": 1, "code": 1},
        {**same, "message": "b", "severity": 2, "code": 2},
        {**same, "message": "c", "severity": 4, "code": None},
    ]
    assert checker.asked == [("valid", "a/x.ts", 1, 9, 3), *((k, {"file": "/co/a/x.ts"}) for k in KINDS), ("filter", 1, 9, 3)]
    assert (checker.opened, checker.open) == (["a/x.ts"], [])


def test_201_a_file_without_errors_and_an_unknown_category(checker):
    assert checker.request_text_document_diagnostics("a/x.ts") == []
    assert checker.asked[:1] + checker.asked[-1:] == [("valid", "a/x.ts", 0, -1, 4), ("filter", 0, -1, 4)]
    checker.finds = {KINDS[1]: wrong("d", "message")}
    assert [d["severity"] for d in checker.request_text_document_diagnostics("a/x.ts")] == [1]


REFUSED = "<main> TypeScript Server Error (5.9.3)\nNo Project.\nError: No Project.\n    at Object.ThrowNoProject (-32603)"


@pytest.mark.parametrize(
    "said, why",
    [
        (None, "no answer"),
        ({"type": "cancelled"}, "no answer"),
        ({"success": True, "body": None}, "no answer"),
        ({"success": True, "body": {}}, "no answer"),
        (ValueError(REFUSED), "<main> TypeScript Server Error (5.9.3) No Project."),
        (TimeoutError("Request timed out (timeout=235)"), "Request timed out (timeout=235)"),
    ],
)
@pytest.mark.parametrize("kind", KINDS)
def test_202_no_answer_is_not_no_errors(checker, kind, said, why):
    checker.finds = {kind: said}
    with pytest.raises(sys.modules["tools.serena_adapter"].ToolCallError) as e:
        checker.request_text_document_diagnostics("a/x.ts")
    assert str(e.value) == f"TypeScript didn't check a/x.ts, so it may have errors: {why}"
    assert checker.open == []


@pytest.mark.parametrize("kind", KINDS)
def test_205_a_server_that_has_gone_is_left_to_serena(checker, kind):
    """Serena starts it again and asks once more, but only when it gets its own error."""
    checker.finds = {kind: EOFError()}
    with pytest.raises(sys.modules["solidlsp.ls_exceptions"].SolidLSPException) as e:
        checker.request_text_document_diagnostics("a/x.ts")
    assert e.value.is_language_server_terminated()
    assert checker.open == []


@pytest.fixture
def pyright(serena):
    serena.load()
    return sys.modules["solidlsp.language_servers.pyright_server"].PyrightServer()


def test_211_python_diagnostics_are_pyrights_own_answer(pyright):
    assert pyright.request_text_document_diagnostics("a/x.py") == ([], (0, -1, 4))
    at = {"start": {"line": 2, "character": 0}, "end": {"line": 2, "character": 8}}
    first = {"range": at, "message": "m", "severity": 1, "code": "reportCallIssue", "source": "basedpyright"}
    pyright.says = {"kind": "full", "items": [first, {"range": at, "message": "n", "severity": 4}]}
    uri = "file:///co/a/x.py"
    want = [{**first, "uri": uri}, {"uri": uri, "range": at, "message": "n", "severity": 4, "code": None, "source": "Pyright"}]
    assert pyright.request_text_document_diagnostics("a/x.py", 1, 9, min_severity=3) == (want, (1, 9, 3))
    assert (pyright.checked, pyright.opens) == (("a/x.py", 1, 9, 3), False)


@pytest.mark.parametrize(
    "says, why",
    [
        (None, "no answer"),
        ({"kind": "unchanged"}, "no answer"),
        (ValueError("Content modified (-32801)"), "Content modified (-32801)"),
        (TimeoutError("Request timed out (timeout=235)"), "Request timed out (timeout=235)"),
    ],
)
def test_212_a_python_file_that_pyright_did_not_check(pyright, says, why):
    pyright.says = says
    with pytest.raises(sys.modules["serena.tools"].ToolCallError) as e:
        pyright.request_text_document_diagnostics("a/x.py")
    assert str(e.value) == f"Pyright didn't check a/x.py, so it may have errors: {why}"
    assert not pyright.opens


def test_213_a_pyright_that_has_gone_is_left_to_serena(pyright):
    pyright.says = EOFError()
    with pytest.raises(sys.modules["solidlsp.ls_exceptions"].SolidLSPException):
        pyright.request_text_document_diagnostics("a/x.py")


def gone():
    raise ValueError("the folder x has gone; please check the log for errors")


@pytest.mark.parametrize("tool", ["Tool", "RenameSymbolTool"])
@pytest.mark.parametrize("fails", [True, False])
@pytest.mark.parametrize("before", [True, False])
def test_218_a_start_that_failed_is_told_once_and_then_made_again(serena, monkeypatch, tool, fails, before):
    """Serena itself never starts its language servers again, and refuses every call of the session."""
    adapter, ends = serena.load(), []
    project, called = adapter.Project(), []
    project.made = gone

    def start():
        with pytest.raises(ValueError, match="^the folder x has gone; please"):
            project.create_language_server_manager()

    def own(*_, **__):
        called.append(1)
        if not before:  # the start runs beside the first call, so it can also fail during it
            start()
        if fails:
            raise ValueError("The language server manager is not initialized")
        return "Stop, do not attempt workarounds."

    def leave(code):
        ends.append(code)
        raise SystemExit

    monkeypatch.setattr(adapter.os, "_exit", leave)
    if before:
        start()
    tool = getattr(sys.modules["serena.tools"], tool)()
    tool.own = own
    with pytest.raises(adapter.ToolCallError) as e:
        tool.apply_ex()
    assert str(e.value) == "Serena couldn't start on this checkout, so nothing was looked up or changed. The next call starts it again. It said: the folder x has gone"
    assert ends == []
    with pytest.raises(SystemExit):
        tool.apply_ex()
    assert (ends, len(called)) == ([70], 1)


def test_218_unread_ignore_files_are_explained(serena, monkeypatch):
    """Serena keeps the cause in a log inside the view, where the agent can't look."""
    adapter = serena.load()
    monkeypatch.setattr(adapter.os, "_exit", sys.exit)
    adapter.START.failed = ValueError("The ignored patterns could not be computed; please check the log for errors and report here")
    tool = adapter.Tool()
    tool.own = lambda *_, **__: "said"
    with pytest.raises(adapter.ToolCallError) as e:
        tool.apply_ex()
    assert str(e.value).endswith(
        " It said: The ignored patterns could not be computed. Either a folder went while Serena read the checkout, or an ignore file holds a rule that Serena can't read"
    )


def test_218_a_start_that_works_is_serenas_own(serena):
    adapter = serena.load()
    project, tool = adapter.Project(), adapter.Tool()
    project.made, tool.own = lambda: "the manager", lambda *_, **__: "said"
    assert (project.create_language_server_manager(), tool.apply_ex(), tool.apply_ex()) == ("the manager", "said", "said")
