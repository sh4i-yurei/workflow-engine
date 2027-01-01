# SPDX-License-Identifier: GPL-3.0-or-later
"""Starts Serena 2.1.0 with eleven parts replaced; takes Serena's own arguments.

This file loads and changes Serena's code, so it is under Serena's licence: see serena_adapter.LICENSE.
"""

import contextlib
import functools
import math
import os
import sys
import threading
import time
from importlib.metadata import version
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import serena_settings  # noqa: E402
import serena_support as support  # noqa: E402

if version("serena-agent") != "2.1.0":
    sys.exit("serena-adapter: this was written for Serena 2.1.0, and another version is installed")

from serena.code_editor import LanguageServerCodeEditor as Editor  # noqa: E402
from serena.project import Project  # noqa: E402
from serena.symbol import LanguageServerSymbolRetriever as Retriever  # noqa: E402
from serena.task_executor import TaskExecutor  # noqa: E402
from serena.tools import FindImplementationsTool, FindReferencingSymbolsTool, GetDiagnosticsForFileTool, RenameSymbolTool, Tool, ToolCallError  # noqa: E402
from solidlsp.language_servers.pyright_server import PyrightServer as Pyright  # noqa: E402
from solidlsp.ls_exceptions import SolidLSPException  # noqa: E402
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer as TypeScript  # noqa: E402

CALL = threading.local()
SERVERS = []  # the TypeScript server that Serena started last
START = SimpleNamespace(failed=None, told=False)  # why Serena's start on the checkout failed, and whether an agent knows
UNREAD = "The ignored patterns could not be computed"  # all that Serena says when it couldn't read the ignore files
NOTHING = {1: "errors", 2: "errors or warnings", 3: "errors, warnings or notes", 4: "errors, warnings, notes or hints"}
stock_find = Retriever.find
stock_start = Project.create_language_server_manager
stock_task = TaskExecutor.Task.__init__
stock_apply = Tool.apply_ex
stock_options = TypeScript._create_tsserver_initialization_options
stock_implementation = TypeScript.request_implementation


def stopped():
    """Whether TypeScript has gone. Serena notices for some requests and answers others as if the name didn't exist."""
    return any(s._crash_message for s in SERVERS)


def create_language_server_manager(self):
    """Serena's own. When it fails, as when a folder goes while it is read, Serena never tries again and refuses every later call."""
    try:
        return stock_start(self)
    except Exception as e:
        START.failed = e
        raise


def find(self, name_path_pattern, include_kinds=None, exclude_kinds=None, substring_matching=False, within_relative_path=None):
    """Serena's own search, asked only about files that hold the name, so no whole index is built."""
    root = self.project.project_root
    if within_relative_path and not os.path.isdir(os.path.join(root, within_relative_path)):
        return stock_find(self, name_path_pattern, include_kinds, exclude_kinds, substring_matching, within_relative_path)
    servers = list(self._ls_manager.iter_language_servers())
    files = support.candidates(root, name_path_pattern, within_relative_path, not substring_matching)
    return [
        symbol
        for f in files
        if any(not s.is_ignored_path(f) for s in servers)
        for symbol in stock_find(self, name_path_pattern, include_kinds, exclude_kinds, substring_matching, f)
    ]


def rename_symbol(self, name_path, relative_path, new_name):
    ls = self._get_language_server(relative_path)

    def ask():
        try:
            at = self._find_unique_symbol(name_path, relative_path).location
            return ls.request_rename_symbol_edit(relative_file_path=relative_path, line=at.line, column=at.column, new_name=new_name)
        finally:
            if stopped():
                raise support.RenameError(f"nothing changed: {support.STOPPED}")

    server = SimpleNamespace(covers=lambda f: not ls.is_ignored_path(f), open=ls.open_file, ask=ask, left=lambda: CALL.ends - time.monotonic())
    return support.rename(server, self.project_root, CALL.asker, name_path, relative_path, new_name)


def task(self, function, name, logged=True, timeout=None):
    """Serena's own, which also tells the call when Serena stops waiting for it. Its clock starts here, when the call is queued."""
    ends = time.monotonic() + (math.inf if timeout is None else timeout)
    asker = getattr(CALL, "asker", None)

    def timed():
        CALL.ends, CALL.asker = ends, asker
        return function()

    stock_task(self, timed, name, logged, timeout)


def apply_ex(self, log_call=True, catch_exceptions=True, mcp_ctx=None, **kwargs):
    """Serena's own, which also keeps the asking agent's rules that came with the call, for the task it queues.

    It gives no answer from a TypeScript server that has gone. A rename is checked where it asks, because once files are written
    its answer is right whatever happens to the server. It gives none either when Serena couldn't start on the checkout.

    Empty diagnostics come as {}, which an agent can't tell from a file nobody checked, so they are put into words.
    """
    if stopped() or START.told:
        os._exit(support.AGAIN)  # Serena also keeps what the dead server said, and how its start went, so it starts afresh as a whole
    meta = None if mcp_ctx is None else mcp_ctx.request_context.meta
    CALL.asker = (meta or {}).get(support.ASKER)
    try:
        answer = stock_apply(self, log_call, catch_exceptions, mcp_ctx, **kwargs)
    finally:
        if START.failed:
            START.told, why = True, str(START.failed).split("; please")[0]  # what follows sends the agent to a log that it can't read
            if why == UNREAD:
                why += ". Either a folder went while Serena read the checkout, or an ignore file holds a rule that Serena can't read"
            raise ToolCallError(f"Serena couldn't start on this checkout, so nothing was looked up or changed. The next call starts it again. It said: {why}")
        if stopped() and not isinstance(self, RenameSymbolTool):
            raise ToolCallError(support.STOPPED)  # Serena passes on the text of no other error
    if answer == "{}" and isinstance(self, GetDiagnosticsForFileTool):
        return nothing(**kwargs)
    return answer


def nothing(relative_path, start_line=0, end_line=-1, min_severity=4, **_):
    """What an empty answer means, and no more than that: the settings can leave a file out, or JavaScript's types."""
    kinds = NOTHING[min_severity]
    where = "" if (start_line, end_line) == (0, -1) else " in the lines asked about"
    if relative_path.endswith((".py", ".pyi")):
        return f"Pyright reported no {kinds} for {relative_path}{where}. It reports none either for a file that the project's settings ignore."
    said = f"TypeScript checked {relative_path} under its package's settings and found no {kinds}{where}."
    if relative_path.endswith((".js", ".jsx", ".mjs", ".cjs")):
        said += " In JavaScript it looks only for syntax errors, unless those settings turn on checkJs."
    return said


def options(self):
    """Without this, a half-loaded second server answers renames while the project loads."""
    SERVERS[:] = [self]
    stock = stock_options(self)
    return {**stock, "maxTsServerMemory": int(os.environ["TYPESCRIPT_MEMORY"]), "tsserver": {**stock.get("tsserver", {}), "useSyntaxServer": "never"}}


def request_implementation(self, relative_file_path, line, column):
    """Serena's own, asked once in each package: TypeScript looks for implementations only in the package of the file it is asked about."""
    found = stock_implementation(self, relative_file_path, line, column)
    uses = {u["relativePath"]: u["range"]["start"] for u in self.request_references(relative_file_path, line, column)}
    for f in serena_settings.to_open(self.repository_root_path, sorted({relative_file_path, *uses}, key=lambda f: (f != relative_file_path, f))):
        if f != relative_file_path:
            with self.open_file(f):
                more = stock_implementation(self, f, uses[f]["line"], uses[f]["character"])
            found += [one for one in more if one not in found]  # two files opened by themselves may be in one package
    return found


SEVERITY = {"warning": 2, "suggestion": 4}  # and 1, an error, for anything else, as typescript-language-server has it


def answered(checker, file, part, request, given):
    """The language server's answer about a file. Without one, the file may have errors, so there is nothing to report but that."""
    try:
        said, why = request(given), "no answer"
    except TimeoutError as e:
        said, why = None, str(e)
    except SolidLSPException as e:
        if e.is_language_server_terminated():
            raise  # Serena starts it again and asks once more
        said, why = None, " ".join(str(e.cause).split("\n")[:2])  # after these comes the server's own stack
    if not isinstance(said, dict) or not isinstance(said.get(part), list):
        raise ToolCallError(f"{checker} didn't check {file}, so it may have errors: {why}")
    return said[part]


def python_diagnostics(self, relative_file_path, start_line=0, end_line=-1, min_severity=4):
    """Asks Pyright. Serena's own takes a refusal for a file without errors."""
    uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
    with self.open_file(relative_file_path):
        said = answered("Pyright", relative_file_path, "items", self.server.send.text_document_diagnostic, {"textDocument": {"uri": uri}})
    found = [{"uri": uri, "source": "Pyright", "code": None, **d} for d in said]
    return self._filter_diagnostics(found, start_line, end_line, min_severity)


def request_text_document_diagnostics(self, relative_file_path, start_line=0, end_line=-1, min_severity=4):
    """Ask TypeScript directly, so an empty answer means all three checks finished."""
    uri = self._validate_text_document_diagnostics_request(relative_file_path, start_line, end_line, min_severity)
    given = {"file": os.path.join(self.repository_root_path, relative_file_path)}
    found = []
    with self.open_file(relative_file_path):
        for kind in ("syntactic", "semantic", "suggestion"):
            asked = {"command": "typescript.tsserverRequest", "arguments": [f"{kind}DiagnosticsSync", given]}
            for d in answered("TypeScript", relative_file_path, "body", self.server.send.execute_command, asked):
                at = {end: {"line": d[end]["line"] - 1, "character": d[end]["offset"] - 1} for end in ("start", "end")}
                found.append({"uri": uri, "severity": SEVERITY.get(d["category"], 1), "message": d["text"], "range": at, "code": d.get("code"), "source": "typescript"})
    return self._filter_diagnostics(found, start_line, end_line, min_severity)


def opening(stock):
    """A lookup tool of Serena's, run with a file of every package that holds the name open: TypeScript looks only in packages it has loaded."""

    @functools.wraps(stock)  # Serena describes a tool to the agent from its signature and its text
    def apply(self, name_path, relative_path, *args, **kwargs):
        ls = self.create_language_server_symbol_retriever().get_language_server(relative_path)
        if not isinstance(ls, TypeScript):
            return stock(self, name_path, relative_path, *args, **kwargs)
        root = self.project.project_root
        held = [f for f in support.holding(root, support.last_name(name_path))[0] if not ls.is_ignored_path(f)]
        files = serena_settings.to_open(root, held)
        with contextlib.ExitStack() as opened:
            for f in files[: support.MOST_FILES]:
                opened.enter_context(ls.open_file(f))
            answer = stock(self, name_path, relative_path, *args, **kwargs)
        if len(files) > support.MOST_FILES:
            answer += f"\n{len(files) - support.MOST_FILES} more files hold the name and weren't opened, so uses in them may be missing. Search the text for it."
        return answer

    return apply


Project.create_language_server_manager = create_language_server_manager
Retriever.find = find
Editor.rename_symbol = rename_symbol
TaskExecutor.Task.__init__ = task
Tool.apply_ex = apply_ex
TypeScript._create_tsserver_initialization_options = options
TypeScript.request_implementation = request_implementation
TypeScript.request_text_document_diagnostics = request_text_document_diagnostics
Pyright.request_text_document_diagnostics = python_diagnostics
for tool in (FindReferencingSymbolsTool, FindImplementationsTool):
    tool.apply = opening(tool.apply)

if __name__ == "__main__":
    from serena.cli import top_level

    sys.argv[0] = "serena"
    sys.exit(top_level())
