# SPDX-License-Identifier: GPL-3.0-or-later
"""Starts Serena 2.1.0 with five parts replaced; takes Serena's own arguments.

This file loads and changes Serena's code, so it is under Serena's licence: see serena_adapter.LICENSE.
"""

import math
import os
import sys
import threading
import time
from importlib.metadata import version
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import serena_support as support  # noqa: E402

if version("serena-agent") != "2.1.0":
    sys.exit("serena-adapter: this was written for Serena 2.1.0, and another version is installed")

from serena.code_editor import LanguageServerCodeEditor as Editor  # noqa: E402
from serena.symbol import LanguageServerSymbolRetriever as Retriever  # noqa: E402
from serena.task_executor import TaskExecutor  # noqa: E402
from serena.tools import Tool  # noqa: E402
from solidlsp.language_servers.typescript_language_server import TypeScriptLanguageServer as TypeScript  # noqa: E402

CALL = threading.local()
stock_find = Retriever.find
stock_task = TaskExecutor.Task.__init__
stock_apply = Tool.apply_ex
stock_options = TypeScript._create_tsserver_initialization_options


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
        at = self._find_unique_symbol(name_path, relative_path).location
        return ls.request_rename_symbol_edit(relative_file_path=relative_path, line=at.line, column=at.column, new_name=new_name)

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
    """Serena's own, which also keeps the asking agent's rules that came with the call, for the task it queues."""
    meta = None if mcp_ctx is None else mcp_ctx.request_context.meta
    CALL.asker = (meta or {}).get(support.ASKER)
    return stock_apply(self, log_call, catch_exceptions, mcp_ctx, **kwargs)


def options(self):
    """Without this, a half-loaded second server answers renames while the project loads."""
    stock = stock_options(self)
    return {**stock, "tsserver": {**stock.get("tsserver", {}), "useSyntaxServer": "never"}}


Retriever.find = find
Editor.rename_symbol = rename_symbol
TaskExecutor.Task.__init__ = task
Tool.apply_ex = apply_ex
TypeScript._create_tsserver_initialization_options = options

if __name__ == "__main__":
    from serena.cli import top_level

    sys.argv[0] = "serena"
    sys.exit(top_level())
