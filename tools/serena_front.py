"""The MCP server a seat starts in place of Serena: each call names its checkout, and Serena sees only a confined view of it."""

import contextlib
import json
import os
import pwd
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import safe_rename  # noqa: E402
import serena_room as room  # noqa: E402
import serena_settings  # noqa: E402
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
DIAGNOSTICS = "get_diagnostics_for_file"
LIMIT = 300  # seconds: Serena itself gives up on a call after 240, so silence past this means it is stuck
READS = 60  # seconds for TypeScript to read a checkout's settings files, which took 1 on the largest checkout tried
IDLE = 600  # seconds without a call after which a Serena is stopped; the next call starts it again
ENDS = 5  # seconds for a Serena that has closed its output to end
LANGUAGES = {
    "typescript": {".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"},
    "python": {".py", ".pyi"},
}
CHECKOUT = {"type": "string", "description": "The full path of the checkout to work in. In a build, that is the build's worktree."}
STATE = "/tmp/serena"  # inside the view, where /tmp is empty and in memory
TYPESCRIPT = f"{STATE}/language_servers/static/TypeScriptLanguageServer/ts-lsp/node_modules/typescript"
INSTRUCTIONS = """Serena knows which definition each use of a name in the code belongs to. It is best for a function, method, class or type that you can name: find_symbol says where it is defined, find_referencing_symbols says what uses it, find_implementations says what implements it, and get_symbols_overview says what a large file holds.
Name the checkout in every call, by its full path. In a build, that is the build's worktree. Give the other paths from there.
Give find_referencing_symbols the name path, such as ClassName/methodName, and the file that defines it. To follow calls further, ask again about each function it returns.
Line numbers in Serena's answers start at 0, so add 1 before you report or open a line.
The first answer in a large project can take a few minutes. Wait for it.
An empty or short answer can mean that the file is outside the project's settings or that the name was not resolved. Check it with a text search before you rely on it."""
SETTINGS = {
    "projects": [],
    "web_dashboard": False,
    "gui_log_window": False,
    "tool_timeout": 240,
    "default_max_tool_answer_chars": 35_000,
    "ls_specific_settings": {"typescript": {"indexing_timeout": 240}},  # after Serena's own 30 seconds it answers from a project that is half loaded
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
        DIAGNOSTICS,
        RENAME,
    ],
    "tool_description_overrides": {
        DIAGNOSTICS: "Gets the errors, warnings and hints in one TypeScript, JavaScript or Python file, grouped by file, severity and symbol. "
        "The language server checks the file before it answers. If it couldn't check the file, the call fails and says why."
    },
    "single_project": True,
    "structured_tool_output": False,  # which would send every answer twice
}


class Refused(Exception):
    """Why a call wasn't passed on, or wasn't answered; its text goes to the agent."""


class Ended(Exception):
    """The session ended while a call was being got ready, so there is nobody to answer."""


class Again(Refused):
    """Serena ended without doing anything, because its TypeScript server had gone since the last call."""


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


def languages(root, files):
    ends = {os.path.splitext(f)[1] for f in files}
    found = [name for name, own in LANGUAGES.items() if own & ends]
    if not found:
        raise Refused(f"{root} has no TypeScript, JavaScript or Python file, so there is nothing to look up")
    return found


def unreadable(rules, paths):
    """The first rule that keeps the agent from reading files in one of these folders."""
    rules = [(line, rule) for line, rule in rules if rule.startswith("Read")]
    return next(iter(safe_rename.denied(rules, [f"{p}/a file of this checkout" for p in paths]).values()), None)


def listed(root):
    """The files git lists, tracked or not, as paths from ROOT."""
    return sorted(set(support.git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")) - {""})


def ignored(root):
    """The files git ignores that TypeScript could take in, as paths from ROOT.

    TypeScript's patterns pass over node_modules, and over a folder whose name starts with a dot. Git names a folder it ignores
    as one, so only the others are looked through.
    """
    found = []
    for f in support.git(root, "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory").split("\0"):
        if not f.endswith("/"):
            found.append(f)
        elif enters(os.path.basename(f[:-1])):
            for folder, inside, files in os.walk(os.path.join(root, f[:-1])):
                inside[:] = filter(enters, inside)
                found += [os.path.relpath(os.path.join(folder, name), root) for name in files]
    return sorted(f for f in found if os.path.splitext(f)[1] in LANGUAGES["typescript"])


def enters(folder):
    """Whether TypeScript's patterns look into a folder of this name."""
    return folder != "node_modules" and not folder.startswith(".")


def stamp(path):
    """What changes when a file is written or replaced; None when there is none."""
    try:
        s = os.stat(path)
    except OSError:
        return None
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns


def in_memory(value):
    """A file that exists only as an open descriptor. JSON is also YAML, which Serena reads."""
    fd = os.memfd_create("given")
    os.write(fd, json.dumps(value).encode())
    os.lseek(fd, 0, os.SEEK_SET)
    return fd


def view(root, common, linked, fds, shown=()):
    """The start of the command that runs a program in a view that holds only what is named here.

    FDS are Serena's settings, context and project. SHOWN are pairs of a settings file of the checkout and what to show in its place.
    """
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
    for path, fd in shown:
        # Data for a file that has gone would make an empty one in the checkout. A bind of the file onto itself fails instead.
        command += ["--ro-bind", path, path, "--ro-bind-data", str(fd), path]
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
        self.reader = None
        self.taken, self.size = None, None  # its place among the laptop's Serenas
        self.languages, self.renaming = [], False
        self.shown, self.covered = {}, {}  # the copies Serena is to see, and which file on disk each one covers
        self.listing, self.read = None, {}  # what git said and what each file read looked like, when the settings were last read
        self.thread = threading.Thread(target=self.work, daemon=True)
        self.thread.start()

    def facts(self, files):
        """What TypeScript makes of the checkout's settings files, asked in a view that can't write."""
        root, common, _ = self.place
        command = [*view(root, common, False, ()), "node", str(HERE / "typescript_settings.cjs"), root, TYPESCRIPT]
        given = "\0".join(files).encode("utf-8", "surrogateescape")
        self.reader = subprocess.Popen(command, env={"PATH": "/usr/bin"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        if self.front.ending:
            self.kill()
        try:
            out, said = self.reader.communicate(given, READS)
        except subprocess.TimeoutExpired as e:
            self.reader.kill()
            self.reader.communicate()
            raise Refused(f"reading the checkout's TypeScript settings took over {READS} seconds") from e
        if self.front.ending:
            raise Ended
        if code := self.reader.returncode:
            raise Refused(f"the checkout's TypeScript settings can't be read: {said.decode(errors='replace').strip() or f'node ended with {code}'}")
        return json.loads(out)

    def settings(self, languages, files):
        """Work out what to show in place of the checkout's settings files. False when that isn't what a running Serena was shown."""
        if "typescript" not in languages:
            same = not self.shown
            self.shown, self.covered, self.listing = {}, {}, None
            return same
        root = self.place[0]
        unseen = ignored(root)
        if self.listing == (files, unseen) and all(stamp(f) == was for f, was in self.read.items()):
            return True
        paths = [f for f in files if not os.path.islink(os.path.join(root, f))]
        full = [os.path.join(root, f) for f in paths]
        # Looked at before they are read, so that one replaced meanwhile is seen as changed at the next call. Which files will be
        # read is only known afterwards: these are the ones read last time, and every one that settings can be kept in.
        before = {f: stamp(f) for f in [*self.read, *(f for f in full if f.endswith(".json"))]}
        # With no settings file there is nothing to widen, so TypeScript isn't asked.
        asks = any(os.path.basename(f) in serena_settings.NAMES for f in full)
        facts = self.facts(paths) if asks else {"read": [], "settings": [], "names": {}}
        # TypeScript isn't given a linked settings file, but what is under it still belongs to that package and not to the one above.
        linked = [os.path.join(root, f) for f in set(files) - set(paths) if os.path.basename(f) in serena_settings.NAMES]
        shown = serena_settings.widened(root, [*full, *linked], [os.path.join(root, f) for f in unseen], facts)
        self.listing = files, unseen
        self.read = {f: before[f] if f in before else stamp(f) for f in facts["read"]}
        # Git replaces a file rather than writing into it, and that uncovers the real one, even when the text is the same.
        covered = {f: before[f][:2] for f in shown if before[f]}
        same = (shown, covered) == (self.shown, self.covered)
        self.shown, self.covered = shown, covered
        return same

    def stop(self):
        """End Serena and give its place back."""
        if self.p:
            self.kill()
            self.p.wait()
        if self.taken is not None:
            os.close(self.taken)
            self.taken = None

    def start(self, languages, files, given_up):
        if self.place[0] and self.taken is None:
            self.size = room.kind(sum(os.path.splitext(f)[1] in LANGUAGES["typescript"] for f in files))
            self.taken = room.take(self.size, given_up)
            if self.taken is None:
                raise Ended
        root, fds = self.place[0], [in_memory(SETTINGS), in_memory(CONTEXT)]
        shown = []
        try:
            if root:
                fds.append(in_memory({"project_name": "checkout", "language_servers": languages}))
            for path, value in self.shown.items():
                shown.append((path, in_memory(value)))
            command = [*view(*self.place, fds, shown), str(PYTHON), "-I", str(HERE / "serena_adapter.py"), "start-mcp-server"]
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
            if root:
                env["TYPESCRIPT_MEMORY"] = str(room.MEMORY[self.size])
            # Its own session, so a Ctrl-C at the agent's terminal can't end it in the middle of a rename.
            self.p = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=[*fds, *(fd for _, fd in shown)], start_new_session=True)
        finally:
            for fd in [*fds, *(fd for _, fd in shown)]:
                os.close(fd)
        # A rename that is being asked again is one being made, so the end waits for it here as it does anywhere else.
        if self.front.ending and not self.renaming:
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
        raise (Again if code == support.AGAIN else Refused)(f"Serena stopped during this call (exit code {code}). The next call starts it again")

    def kill(self):
        for p in (self.p, self.reader):
            if p:
                p.kill()

    def run(self, asked, method, params, languages, files):
        given_up = lambda: self.front.ending or asked in self.front.cancelled
        if self.p is None or self.p.poll() is not None:  # it has ended, or it couldn't be started
            self.stop()  # before the settings are read, which can take a minute that another call would wait
        same = self.settings(languages, files)
        if self.p is None or self.p.poll() is not None or set(languages) - set(self.languages) or not same:
            self.stop()
            self.start(languages, files, given_up)
        with self.lock:
            if self.front.ending:
                raise Refused("nothing changed: the session is ending")
            self.renaming = params.get("name") == RENAME
        try:
            return self.ask(method, params)
        except Again:  # it keeps its place, so a rename that is asked again can't be left waiting for one
            self.start(languages, files, given_up)
            return self.ask(method, params)
        finally:
            self.renaming = False

    def next(self):
        """The next call, or None at the end. A Serena that waits for one too long, or whose place somebody wants, is stopped meanwhile."""
        since = time.monotonic()
        while self.taken is not None:
            with contextlib.suppress(queue.Empty):
                return self.jobs.get(timeout=room.LOOK)
            if self.p is None or self.p.poll() is not None or time.monotonic() - since > IDLE:
                self.stop()
            elif time.monotonic() - since > room.KEEP:
                try:
                    if room.wanted(self.size):
                        with room.leaving(self.size) as mine:
                            if mine:
                                self.stop()
                except OSError:  # the folder can't be read any more, so nobody could ask for this place again
                    self.stop()
        return self.jobs.get()

    def work(self):
        while job := self.next():
            asked, method, params, languages, files, answer = job
            if self.front.ending or asked in self.front.cancelled:
                continue
            try:
                answer(asked, self.run(asked, method, params, languages, files))
            except Ended:
                continue
            except (Refused, room.Full, support.RenameError, OSError, ValueError) as e:
                answer(asked, e)
        self.stop()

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
        own.jobs.put((asked, "tools/list", {}, [], [], self.answer_list))
        own.jobs.put(None)

    def call(self, asked, name, arguments):
        path = arguments.pop("checkout", None)
        root, common, linked = checkout(path)
        rules = support.asking(self.agent)
        if rule := unreadable(rules, [os.path.normpath(path), root, common]):
            raise Refused(f"this seat may not read {root} ({rule})")
        if name == RENAME and not linked:
            raise Refused(f"nothing changed: {root} is a main checkout, and renames are only made in a worktree")
        file = arguments.get("relative_path")
        if name == DIAGNOSTICS and isinstance(file, str) and Path(file).suffix not in set().union(*LANGUAGES.values()):
            raise Refused(f"{file} wasn't checked: Serena checks only TypeScript, JavaScript and Python files")
        files = listed(root)
        found, place = languages(root, files), (root, common, linked, os.stat(root).st_ino)
        own = self.serenas.get(root)
        if own and (*own.place, own.inode) != place:  # removed and made again: the old view still shows the old folder
            own.jobs.put(None)
            own = None
        if not own:
            own = self.serenas[root] = self.serena(*place)
        own.jobs.put((asked, "tools/call", {"name": name, "arguments": arguments, "_meta": support.meta(rules)}, found, files, self.answer))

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
            self.say(asked, {"result": {"protocolVersion": version, "capabilities": {"tools": {}}, "serverInfo": {"name": "serena", "version": "2.1.0"}, "instructions": INSTRUCTIONS}})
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
