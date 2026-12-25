"""The MCP server a seat starts in place of Serena: each call names its checkout, and Serena sees only a confined view of it."""

import json
import os
import pwd
import queue
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import safe_rename  # noqa: E402
import serena_support as support  # noqa: E402

HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
PYTHON = HOME / ".local/share/uv/tools/serena-agent/bin/python"
CACHE = HOME / ".cache/uv"
IGNORE = HOME / ".config/git/ignore"
PARTS = (  # what the view holds of the home folder, read-only: Serena, the Pythons it and Pyright run on, and uvx, which starts Pyright
    HOME / ".local/share/uv/tools/serena-agent",
    HOME / ".local/share/uv/python",
    HOME / ".local/bin/uv",
    HOME / ".local/bin/uvx",
)
VERSIONS = ("2025-06-18", "2024-11-05")
RENAME = "rename_symbol"
LIMIT = 300  # seconds: Serena itself gives up on a call after 240, so silence past this means it is stuck
ENDS = 5  # seconds for a Serena that has closed its output to end
LANGUAGES = {
    "typescript": {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"},
    "python": {".py", ".pyi"},
}
CHECKOUT = {"type": "string", "description": "The full path of the checkout to work in. In a build, that is the build's worktree."}
STATE = "/tmp/serena"  # inside the view, where /tmp is empty and in memory
SETTINGS = {
    "projects": [],
    "web_dashboard": False,
    "gui_log_window": False,
    "tool_timeout": 240,
    "trusted_project_path_patterns": [],  # so a link out of the checkout isn't followed, and no program of the checkout's own is started
    "project_serena_folder_location": f"{STATE}/project",
}
CONTEXT = {
    "description": "lookups and rename",
    "prompt": "",
    "excluded_tools": [],
    "included_optional_tools": [],
    "fixed_tools": [
        "get_symbols_overview",
        "find_symbol",
        "find_referencing_symbols",
        "find_implementations",
        "find_declaration",
        "get_diagnostics_for_file",
        RENAME,
    ],
    "tool_description_overrides": {},
    "single_project": True,
}


class Refused(Exception):
    """Why a call wasn't passed on, or wasn't answered; its text goes to the agent."""


class Malformed(Exception):
    """A message that isn't the protocol's."""


def checkout(path):
    """The real path of the checkout named, git's shared folder for it, and whether it is a linked worktree."""
    if not isinstance(path, str) or not os.path.isabs(path):
        raise Refused("name the checkout by its full path, such as /home/me/project")
    real = os.path.realpath(path)
    if not os.path.isdir(real):
        raise Refused(f"there is no folder {path}")

    def ask(what):
        return support.git(real, "rev-parse", "--path-format=absolute", what).rstrip("\n")

    try:
        top, own, common = ask("--show-toplevel"), ask("--git-dir"), ask("--git-common-dir")
    except support.RenameError as e:
        raise Refused(f"{path} isn't in a git checkout: {e}") from e
    if top != real:
        raise Refused(f"{path} is a folder inside a checkout. Name the checkout itself, {top}, and give paths from there")
    return real, os.path.realpath(common), os.path.realpath(own) != os.path.realpath(common)


def languages(root):
    files = support.git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    ends = {os.path.splitext(f)[1] for f in files}
    found = [name for name, own in LANGUAGES.items() if own & ends]
    if not found:
        raise Refused(f"{root} has no TypeScript, JavaScript or Python file, so there is nothing to look up")
    return found


def unreadable(rules, paths):
    """The first rule that keeps the agent from reading files in one of these folders."""
    rules = [(line, rule) for line, rule in rules if rule.startswith("Read")]
    return next(iter(safe_rename.denied(rules, [f"{p}/a file of this checkout" for p in paths]).values()), None)


def in_memory(value):
    """A file that exists only as an open descriptor. JSON is also YAML, which Serena reads."""
    fd = os.memfd_create("given")
    os.write(fd, json.dumps(value).encode())
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


def view(root, common, linked, fds):
    """The start of the command that runs Serena in a view that holds only what is named here. FDS are its settings, context and project."""
    if not (bwrap := shutil.which("bwrap")):
        raise Refused("bwrap is missing from PATH")
    if not PYTHON.exists():
        raise Refused(f"Serena isn't installed: there is no {PYTHON}")
    # A signal that reaches bwrap would end the view, and a rename in it half done. Ignoring one is passed on to what is started.
    command = ["/usr/bin/env", f"--ignore-signal={','.join(s.name[3:] for s in safe_rename.STOPS)}", bwrap, "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    for name in ("bin", "sbin", "lib", "lib64"):
        command += ["--symlink", f"usr/{name}", f"/{name}"]
    for part in map(str, ("/usr", "/etc/ld.so.cache", "/etc/alternatives", *PARTS, HERE)):
        command += ["--ro-bind", part, part]
    command += ["--overlay-src", str(CACHE), "--tmp-overlay", str(CACHE)]  # uvx writes here before it starts Pyright
    command += ["--ro-bind-try", str(IGNORE), str(IGNORE)]  # what git leaves out of a text search for this user
    if root:
        command += ["--ro-bind", common, common, "--bind" if linked else "--ro-bind", root, root]
    command += ["--dir", f"{STATE}/project", "--ro-bind", str(HOME / ".config/serena/language_servers"), f"{STATE}/language_servers"]
    for fd, name in zip(fds, ("serena_config.yml", "context.yml", "project/project.yml")):
        command += ["--file", str(fd), f"{STATE}/{name}"]
    return [*command, "--remount-ro", "/", "--unshare-pid", "--unshare-net", "--die-with-parent", "--chdir", root or "/tmp", "--"]


class Serena:
    """One Serena and the calls waiting for it.

    Its thread starts it and lives as long as it does, because the kernel ends the view with the thread that started it.
    """

    def __init__(self, front, root=None, common=None, linked=False, inode=None):
        self.front, self.place, self.inode = front, (root, common, linked), inode
        self.jobs, self.lock, self.p, self.n = queue.Queue(), threading.Lock(), None, 0
        self.languages, self.renaming = [], False
        self.thread = threading.Thread(target=self.work, daemon=True)
        self.thread.start()

    def start(self, languages):
        root, fds = self.place[0], [in_memory(SETTINGS), in_memory(CONTEXT)]
        try:
            if root:
                fds.append(in_memory({"project_name": "checkout", "language_servers": languages}))
            command = [*view(*self.place, fds), str(PYTHON), "-I", str(HERE / "serena_adapter.py"), "start-mcp-server"]
            command += ["--context", f"{STATE}/context.yml", *(["--project", root] if root else [])]
            command += ["--agent-interface", "tools", "--enable-web-dashboard", "false"]
            env = {
                "PATH": f"{HOME}/.local/bin:/usr/bin",
                "HOME": str(HOME),
                "LANG": "C.UTF-8",
                "SERENA_HOME": STATE,
                "SERENA_USAGE_REPORTING": "false",
                "UV_OFFLINE": "1",
                "UV_TOOL_DIR": f"{STATE}/uv",  # uvx writes here too
            }
            # Its own session, so a Ctrl-C at the agent's terminal can't end it in the middle of a rename.
            self.p = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=fds, start_new_session=True)
        finally:
            for fd in fds:
                os.close(fd)
        if self.front.ending:
            self.kill()
        self.languages = languages
        self.ask("initialize", {"protocolVersion": VERSIONS[0], "capabilities": {}, "clientInfo": {"name": "serena-front", "version": "1"}})
        self.send({"method": "notifications/initialized"})

    def send(self, message):
        # Serena never answers a message it can't read, so one that it couldn't read fails here instead.
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False, allow_nan=False).encode() + b"\n")
        self.p.stdin.flush()

    def ask(self, method, params):
        self.n += 1
        limit = threading.Timer(LIMIT, self.kill)
        limit.start()
        try:
            self.send({"id": self.n, "method": method, "params": params})
            for line in self.p.stdout:
                try:
                    said = json.loads(line)
                except ValueError:
                    continue
                if isinstance(said, dict) and said.get("id") == self.n and "method" not in said:
                    return {k: said[k] for k in ("result", "error") if k in said}
        except BrokenPipeError:
            pass
        finally:
            limit.cancel()
        try:
            code = self.p.wait(ENDS)
        except subprocess.TimeoutExpired:
            self.kill()
            code = self.p.wait()
        raise Refused(f"Serena stopped during this call (exit code {code}). The next call starts it again")

    def kill(self):
        if self.p:
            self.p.kill()

    def run(self, method, params, languages):
        if self.p and set(languages) - set(self.languages):
            self.kill()
            self.p.wait()
        if self.p is None or self.p.poll() is not None:
            self.start(languages)
        with self.lock:
            if self.front.ending:
                raise Refused("nothing changed: the session is ending")
            self.renaming = params.get("name") == RENAME
        try:
            return self.ask(method, params)
        finally:
            self.renaming = False

    def work(self):
        while job := self.jobs.get():
            asked, method, params, languages, answer = job
            if self.front.ending or asked in self.front.cancelled:
                continue
            try:
                answer(asked, self.run(method, params, languages))
            except (Refused, OSError, ValueError) as e:
                answer(asked, e)
        if self.p:
            self.kill()
            self.p.wait()

    def end(self):
        """Stop at once, unless a rename is being made: that is let finish, so no checkout is left half renamed."""
        self.jobs.put(None)
        with self.lock:
            if not self.renaming:
                self.kill()


def text(error):
    return str(error).encode("utf-8", "replace").decode()


class Front:
    """One agent's connection. AGENT is the process whose rules hold; OUT is where answers go."""

    def __init__(self, agent, out):
        self.agent, self.out, self.writing = agent, out, threading.Lock()
        self.serenas, self.started, self.cancelled, self.ending = {}, [], set(), False

    def say(self, asked, body):
        with self.writing:
            try:
                self.out.write(json.dumps({"jsonrpc": "2.0", "id": asked, **body}).encode() + b"\n")
                self.out.flush()
            except OSError:
                pass  # The agent has gone; the end of its input says so too.

    def fail(self, asked, code, message):
        self.say(asked, {"error": {"code": code, "message": text(message)}})

    def answer(self, asked, got):
        if isinstance(got, Exception):
            got = {"result": {"content": [{"type": "text", "text": text(got)}], "isError": True}}
        self.say(asked, got)

    def answer_list(self, asked, got):
        if isinstance(got, Exception):
            return self.fail(asked, -32603, got)
        for tool in got.get("result", {}).get("tools", []):
            schema = tool["inputSchema"]
            schema["properties"] = {"checkout": CHECKOUT, **schema["properties"]}
            schema["required"] = ["checkout", *schema.get("required", [])]
        self.say(asked, got)

    def serena(self, *place):
        self.started = [s for s in self.started if s.thread.is_alive()]
        self.started.append(Serena(self, *place))
        return self.started[-1]

    def list(self, asked):
        own = self.serena()
        own.jobs.put((asked, "tools/list", {}, [], self.answer_list))
        own.jobs.put(None)

    def call(self, asked, name, arguments):
        path = arguments.pop("checkout", None)
        root, common, linked = checkout(path)
        rules = support.asking(self.agent)
        if rule := unreadable(rules, [os.path.normpath(path), root, common]):
            raise Refused(f"this seat may not read {root} ({rule})")
        if name == RENAME and not linked:
            raise Refused(f"nothing changed: {root} is a main checkout, and renames are only made in a worktree")
        found, place = languages(root), (root, common, linked, os.stat(root).st_ino)
        own = self.serenas.get(root)
        if own and (*own.place, own.inode) != place:  # removed and made again: the old view still shows the old folder
            own.jobs.put(None)
            own = None
        if not own:
            own = self.serenas[root] = self.serena(*place)
        own.jobs.put((asked, "tools/call", {"name": name, "arguments": arguments, "_meta": support.meta(rules)}, found, self.answer))

    def take(self, message):
        asked, method, params = message.get("id"), message.get("method"), message.get("params", {})
        if method == "notifications/cancelled" and isinstance(params, dict) and isinstance(params.get("requestId"), (str, int)):
            self.cancelled.add(params["requestId"])
        if asked is None or method is None:
            return
        if not isinstance(asked, (str, int)):
            raise Malformed("the id is not a string or a number")
        if not isinstance(params, dict):
            raise Malformed("params is not an object")
        if method == "initialize":
            wanted = params.get("protocolVersion")
            version = wanted if wanted in VERSIONS else VERSIONS[0]
            self.say(asked, {"result": {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": {"name": "serena", "version": "2.1.0"}}})
        elif method == "ping":
            self.say(asked, {"result": {}})
        elif method == "tools/list":
            self.list(asked)
        elif method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments", {})
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise Malformed("a call needs a name and an object of arguments")
            try:
                self.call(asked, name, dict(arguments))
            except (Refused, support.RenameError, safe_rename.Refused, OSError, ValueError) as e:
                self.answer(asked, e)
        else:
            self.fail(asked, -32601, f"there is no method {method}")

    def serve(self, lines):
        for line in lines:
            message = None
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise Malformed("a message is one JSON object")
                self.take(message)
            except Malformed as e:
                asked = message.get("id") if isinstance(message, dict) else None
                self.fail(asked, -32600, e)
            except ValueError as e:
                self.fail(None, -32700, f"this isn't JSON: {e}")

    def end(self):
        self.ending = True
        for s in self.started:
            s.end()
        for s in self.started:
            s.thread.join()


def main():
    front = Front(os.getppid(), sys.stdout.buffer)

    def stop(*_):
        """End the input, as when the agent goes. Nothing is raised, so no signal at any time can cut a rename short."""
        with open(os.devnull) as nothing:
            os.dup2(nothing.fileno(), sys.stdin.fileno())

    for s in safe_rename.STOPS:
        signal.signal(s, stop)
    try:
        front.serve(sys.stdin.buffer)
    finally:
        front.end()


if __name__ == "__main__":
    main()
