"""A throwaway home for the reader: allowed and denied folders, stand-in programs and workers.

The stand-in bwrap runs the command unconfined, so the checks that the server makes itself are
what these cases test. The case with the real bwrap is in test_ask.py.
"""

import json
import os
from pathlib import Path
import secrets
import shutil
import site
import string
import subprocess
import sys
import tarfile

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
import json, os, stat, subprocess, sys, time
from pathlib import Path

kind = Path(sys.argv[0]).name
home = Path(os.environ["HOME"])
if kind == "claude":
    config = json.loads(sys.argv[sys.argv.index("--mcp-config") + 1])
    prompt = sys.stdin.read()
else:
    config = json.loads(Path(".mcp.json").read_text())
    prompt = Path(sys.argv[sys.argv.index("--file") + 1]).read_text()
server = config["mcpServers"]["reader"]
plan = json.loads((home / "plans.json").read_text())[kind]
seen = {"argv": sys.argv[1:], "prompt": prompt, "env": sorted(os.environ), "cwd": os.getcwd(),
        "mode": stat.S_IMODE(os.stat(os.getcwd()).st_mode), "server": [server["command"], *server["args"]],
        "above": stat.S_IMODE(os.stat("..").st_mode), "results": [], "pid": os.getpid()}

def save():
    # Written whole, then renamed: a case may read it while the worker still runs.
    part = home / f"{kind}.part"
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
