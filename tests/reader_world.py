"""A throwaway home for the reader: allowed and denied folders, stand-in programs and workers,
and a stand-in for Moonshot.

The stand-in bwrap runs the command unconfined, so the checks that the server makes itself are
what these cases test. The case with the real bwrap is in test_ask.py.
"""

import json
import os
from pathlib import Path
import secrets
import shutil
import site
import socket
import ssl
import string
import subprocess
import sys
import tarfile
import threading

from tools import secret_text

ROOT = Path(__file__).resolve().parents[1]
ALPHANUMERIC = string.ascii_letters + string.digits
MARK = "[held back: possible secret]"

BWRAP = r'''
import os, sys
TWO = {"--ro-bind", "--ro-bind-try", "--bind", "--symlink"}
ONE = {"--tmpfs", "--proc", "--dev", "--chdir"}
args, env, at = sys.argv[1:], dict(os.environ), 0
while at < len(args) and args[at].startswith("--"):
    flag = args[at]
    if flag == "--clearenv":
        env = {k: v for k, v in env.items() if k in KEPT}
    if flag == "--setenv":
        env[args[at + 1]] = args[at + 2]
        at += 3
        continue
    if flag == "--chdir":
        os.chdir(args[at + 1])
    at += 3 if flag in TWO else 2 if flag in ONE else 1
command = args[at:]
if command[0] == "/usr/bin/python3":
    command[0] = SERVER_PYTHON
os.execvpe(command[0], command, env)
'''

WORKER = r'''
"""A stand-in for claude and kimi: it does the steps the case wrote for it."""
import http.client, json, os, socket, ssl, stat, subprocess, sys, time
from pathlib import Path

kind = Path(sys.argv[0]).name
home = Path(os.environ["HOME"])
if kind == "claude":
    config = json.loads(sys.argv[sys.argv.index("--mcp-config") + 1])
    prompt = sys.stdin.read()
    # What the instructions' file holds is kept apart from what came on standard input.
    named = sys.argv.index("--system-prompt-file") if "--system-prompt-file" in sys.argv else None
    system_file = sys.argv[named + 1] if named else None
else:
    config = json.loads(Path(".mcp.json").read_text())
    prompt = Path(sys.argv[sys.argv.index("--file") + 1]).read_text()
    system_file = None
server = config["mcpServers"]["reader"]
plan = json.loads((home / "plans.json").read_text())[kind]
seen = {"argv": sys.argv[1:], "prompt": prompt, "env": sorted(os.environ), "cwd": os.getcwd(),
        "mode": stat.S_IMODE(os.stat(os.getcwd()).st_mode), "server": [server["command"], *server["args"]],
        "above": stat.S_IMODE(os.stat("..").st_mode), "results": [], "pid": os.getpid(),
        "system_file": system_file, "system": Path(system_file).read_text() if system_file else None,
        "system_mode": stat.S_IMODE(os.stat(system_file).st_mode) if system_file else None}

held = []

def proxy():
    host, port = os.environ["HTTPS_PROXY"].removeprefix("http://").rsplit(":", 1)
    return host, int(port)

def fetch(method, url, headers=None, body="", read=True):
    """One request as Kimi would make it: through the proxy, trusting the certificate named."""
    name, _, path = url.removeprefix("https://").partition("/")
    context = ssl.create_default_context(cafile=os.environ["NODE_EXTRA_CA_CERTS"])
    client = http.client.HTTPSConnection(*proxy(), context=context, timeout=60)
    client.set_tunnel(name, 443)
    body = b"q" * body if isinstance(body, int) else body.encode()
    headers = {k: v.replace("{proxy}", os.environ["HTTPS_PROXY"]) for k, v in (headers or {}).items()}
    try:
        client.request(method, "/" + path, body or None, headers)
        got = client.getresponse()
        if not read:
            # Left half read, and open.
            seen.setdefault("half", []).append(len(got.read(4)))
            held.extend([client, got])
            return [got.status, 4]
        return [got.status, len(got.read())]
    except (OSError, http.client.HTTPException) as error:
        return [type(error).__name__, 0]

def distrust(name):
    client = socket.create_connection(proxy())
    client.sendall(f"CONNECT {name}:443 HTTP/1.1\r\n\r\n".encode())
    client.recv(100)
    try:
        ssl.create_default_context().wrap_socket(client, server_hostname=name)
    except OSError:
        pass

def save():
    # Written whole, then renamed: a case may read it while the worker still runs.
    part = home / f"{kind}.{os.getpid()}.part"
    part.write_text(json.dumps(seen))
    part.replace(home / f"{kind}.json")

save()
process = None
number = 0

def rpc(method, params):
    global process, number
    if process is None:
        process = subprocess.Popen([server["command"], *server["args"]], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, text=True)
    number += 1
    process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": number, "method": method, "params": params}) + "\n")
    process.stdin.flush()
    return json.loads(process.stdout.readline())

for step in plan:
    if step[0] == "call":
        reply = rpc("tools/call", {"name": step[1], "arguments": step[2]})["result"]
        seen["results"].append([step[1], reply["isError"], reply["content"][0]["text"]])
        save()
    elif step[0] == "connect":
        # A second connection, with the first left open.
        seen.setdefault("held", []).append(process.pid)
        first, process = process, None
    elif step[0] == "linger":
        # A program of its own that holds a connection open and never ends it.
        client = ("import socket,sys,time; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); "
                  "s.sendall(b'{\"id\":1,\"method\":\"ping\"}\\n'); s.recv(100); print('up', flush=True); time.sleep(60)")
        lingering = subprocess.Popen([sys.executable, "-c", client, server["args"][-1]],
                                     stdout=subprocess.PIPE, text=True, start_new_session=True)
        seen["linger"] = [lingering.pid, lingering.stdout.readline().strip()]
        save()
    elif step[0] == "block":
        # Puts a folder where the socket was, which a plain removal can't take away.
        os.unlink(server["args"][-1])
        os.mkdir(server["args"][-1])
    elif step[0] == "fetch":
        seen.setdefault("fetched", []).append(fetch(*step[1:]))
        save()
    elif step[0] == "distrust":
        distrust(step[1])
    elif step[0] == "proxy":
        seen["proxy"] = [os.environ.get(k) for k in ("HTTPS_PROXY", "NODE_USE_ENV_PROXY", "NODE_EXTRA_CA_CERTS")]
        save()
    elif step[0] == "spawn":
        seen["child"] = subprocess.Popen(["sleep", "60"]).pid
        save()
    elif step[0] == "sleep":
        time.sleep(step[1])
    elif step[0] == "say":
        print(step[1], flush=True)
    elif step[0] == "complain":
        print(step[1], file=sys.stderr, flush=True)
    elif step[0] == "exit":
        sys.exit(step[1])
    elif step[0] == "crash":
        os.kill(os.getpid(), 9)
if kind == "claude":
    print(json.dumps({"type": "result", "total_cost_usd": 0.01, "result": "done"}))
'''


def some(count):
    """Random characters, with a letter and a digit among the first ones."""
    return "k7" + "".join(secrets.choice(ALPHANUMERIC) for _ in range(count - 2))


def private_key():
    done = subprocess.run(
        ["openssl", "genpkey", "-algorithm", "ed25519"],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def fakes():
    """One fake of each kind that case 14 names, as (the secret, the line or lines it stands in)."""
    values = {
        "github": "ghp_" + some(36),
        "anthropic": f"sk-ant-api03-{some(93)}AA",
        "aws": "AKIA" + "".join(secrets.SystemRandom().sample("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", 16)),
        "password": some(24),
        "bearer": some(48),
    }
    key = private_key()
    lines = {
        "github": f"got {values['github']} from the server",
        "anthropic": f"key {values['anthropic']} loaded",
        "aws": f"id {values['aws']} in use",
        "private key": key,
        "password": f"DB_PASSWORD={values['password']}",
        "bearer": f"Authorization: Bearer {values['bearer']}",
    }
    values["private key"] = key.splitlines()[1]
    return values, lines


def certificate(folder, *names, authority=None):
    """A certificate and its key for these names, signed by itself or by the authority."""
    key, shown = folder / f"{names[0]}.key", folder / f"{names[0]}.pem"
    # Settings of its own: what a machine's add by default differs from one to the next.
    if authority:
        hosts = ",".join(f"DNS:{name}" for name in names)
        extensions = (f"basicConstraints = critical,CA:FALSE\nsubjectAltName = {hosts}\n"
                      "subjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid\n")
    else:
        extensions = ("basicConstraints = critical,CA:TRUE\nkeyUsage = critical,keyCertSign\n"
                      "subjectKeyIdentifier = hash\n")
    settings = folder / f"{names[0]}.cnf"
    settings.write_text(f"[req]\nprompt = no\ndistinguished_name = name\nx509_extensions = shown\n"
                        f"[name]\nCN = {names[0]}\n[shown]\n{extensions}")
    command = ["openssl", "req", "-x509", "-config", str(settings), "-newkey", "ec",
               "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "1",
               "-keyout", str(key), "-out", str(shown)]
    if authority:
        command += ["-CA", str(authority[1]), "-CAkey", str(authority[0])]
    subprocess.run(command, check=True, capture_output=True)
    return key, shown


class Moonshot:
    """A server with TLS on the loopback that writes down each request it gets.

    ``replies`` maps a path to a function of (request, connection) that answers it; any other
    path gets a 200 with the path as its body.
    """

    def __init__(self, key, shown):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(shown, key)
        self.context = context
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.requests, self.replies, self.connections, self.asked = [], {}, [], []
        self.closed = threading.Semaphore(0)
        self.threads = [threading.Thread(target=self.serve, daemon=True)]
        self.threads[0].start()

    def connect(self, host, register):
        """What stands in for the way out's TCP connection to a host."""
        self.asked.append(host)
        connection = socket.socket()
        register(connection)
        connection.connect(("127.0.0.1", self.port))
        return connection

    def serve(self):
        while True:
            try:
                plain, _ = self.listener.accept()
            except OSError:
                return
            thread = threading.Thread(target=self.handle, args=(plain,), daemon=True)
            self.threads.append(thread)
            thread.start()

    def handle(self, plain):
        try:
            with self.context.wrap_socket(plain, server_side=True) as connection:
                self.connections.append(connection)
                with connection.makefile("rb") as reader:
                    while line := reader.readline():
                        method, path, _ = line.decode().split(" ")
                        headers = []
                        while (header := reader.readline().decode().rstrip("\r\n")):
                            name, _, value = header.partition(":")
                            headers.append((name, value.strip()))
                        length = dict((n.lower(), v) for n, v in headers).get("content-length", 0)
                        request = {"method": method, "path": path, "headers": headers,
                                   "body": reader.read(int(length))}
                        self.requests.append(request)
                        reply = self.replies.get(path, plainly)
                        if reply(request, connection) is False:
                            break
        except OSError:
            pass
        finally:
            self.closed.release()

    def close(self):
        self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()
        for connection in self.connections:
            try:
                socket.socket.shutdown(connection, socket.SHUT_RDWR)
            except OSError:
                pass
        for thread in self.threads:
            thread.join(5)


def answered(status=200, body=b"", headers=()):
    def reply(_request, connection):
        lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}", *(f"{n}: {v}" for n, v in headers)]
        connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)

    return reply


def plainly(request, connection):
    answered(body=request["path"].encode())(request, connection)


def repository(folder, name):
    git = folder / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "config").write_text(f'[remote "origin"]\n\turl = git@github.com:sh4i-yurei/{name}.git\n')
    return folder


def script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)


# Under mutation testing the programs a case starts import mutated files, which import mutmut,
# maybe from the user's own packages, and must not try to record which tests reach them. A
# script started by path is the module `__main__`, so no mutant of `tools.*` is ever active
# in it: only what a case calls in its own process is tried against mutants.
UNDER_MUTATION = """import os
if os.environ.get("MUTANT_UNDER_TEST") == "stats":
    os.environ["MUTANT_UNDER_TEST"] = ""
"""
KEPT = ("MUTANT_UNDER_TEST", "PYTHONPATH", "PYTHONUSERBASE")

# Stands in for the secret scanner where a case isn't about secrets: it reports a whole scan
# that found nothing, in a few milliseconds where the real one takes a fifth of a second.
CLEAN_SCAN = """#!/bin/sh
printf '{"scan":{"state":"complete","bytes_scanned":%d},"findings":[]}' "$(wc -c)"
"""


class World:
    def __init__(self, tmp_path, monkeypatch):
        self.home = tmp_path / "home"
        documents = self.home / "Documents"
        self.alpha = repository(documents / "alpha", "alpha")
        self.vault = repository(documents / "Second_Brain", "Second_Brain")
        for folder in ("10_Projects", "50_Personal"):
            (self.vault / folder).mkdir()
            (self.vault / folder / "note.md").write_text(f"note in {folder}\n")
        for denied in ("lockbox", "school_stuff"):
            (documents / denied).mkdir()
            (documents / denied / "kept.md").write_text("never read this line\n")
        (self.home / ".claude").mkdir()
        self.write("guide.md", "The gateway\nThe proxy listens on port 8080 by default.\nRestart it after a change.\n")
        self.scratch = tmp_path / "scratch"
        self.scratch.mkdir()
        bin_ = self.home / ".npm-global/bin"
        script(bin_ / "bwrap", f"SERVER_PYTHON = {sys.executable!r}\nKEPT = {KEPT!r}\n{BWRAP}")
        for name in ("claude", "kimi"):
            script(bin_ / name, WORKER)
        kimi = self.home / ".kimi-code"
        kimi.mkdir()
        (kimi / "config.toml").write_text('[models."kimi-code/k3.2-flash"]\n')
        program = self.home / ".local/share/workflow-engine/betterleaks-2.0.3/betterleaks"
        program.parent.mkdir(parents=True)
        program.write_text(CLEAN_SCAN)
        program.chmod(0o755)
        customize = tmp_path / "customize"
        customize.mkdir()
        (customize / "sitecustomize.py").write_text(UNDER_MUTATION)
        monkeypatch.setenv("PYTHONPATH", str(customize))
        monkeypatch.setenv("PYTHONUSERBASE", site.getuserbase())
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", f"{bin_}:{os.environ['PATH']}")
        monkeypatch.setenv("OPENRIG_SESSION_NAME", "openrig-team-builder@workflow-engine")
        monkeypatch.setattr(secret_text, "PROGRAM", program)
        monkeypatch.chdir(self.alpha)
        self.scanner = program

    def write(self, name, text, folder=None):
        path = (folder or self.alpha) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def plans(self, claude=(), kimi=()):
        (self.home / "plans.json").write_text(json.dumps({"claude": list(claude), "kimi": list(kimi)}))

    def seen(self, kind):
        path = self.home / f"{kind}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def state(self):
        return self.home / ".openrig/state/reader"

    def log(self):
        path = self.state() / "asks.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def answer(text, *citations, found=True):
    keys = ("path", "line", "contains")
    return ["call", "answer", {"found": found, "answer": text, "citations": [dict(zip(keys, c)) for c in citations]}]


def call(name, **arguments):
    return ["call", name, arguments]
