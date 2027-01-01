"""A stand-in for `codex app-server` that answers hooks/list as codex-cli 0.178.0 does.

The test writes it into its own folder as `codex`, under the running interpreter. It lists the hooks of
$HOME/.codex/hooks.json, a plain list, and writes nothing there. Like the real one, it drops an answer still
owed when its input closes, and sends a message with no id.

FAKE_CODEX picks a fault: error, exit, noresult, notjson, notutf8, silent. FAKE_CODEX_LOG names a file that
gets one line per start, with the folders of the question and the process ids that must be gone afterwards.
"""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

fault = os.environ.get("FAKE_CODEX", "")


def note(**entry):
    with open(os.environ["FAKE_CODEX_LOG"], "a") as log:
        log.write(json.dumps(entry) + "\n")


def send(text):
    sys.stdout.buffer.write(text + b"\n")
    sys.stdout.buffer.flush()


def lines():
    data = b""
    while chunk := os.read(0, 65536):
        data += chunk
        while b"\n" in data:
            line, data = data.split(b"\n", 1)
            yield line


if sys.argv[1:] != ["app-server"]:
    sys.exit(f"unexpected arguments: {sys.argv[1:]}")
note(pid=os.getpid())

for line in lines():
    message = json.loads(line)
    if message.get("method") == "initialize":
        if fault == "exit":
            sys.exit(3)
        send(json.dumps({"id": message["id"], "result": {}}).encode())
        send(json.dumps({"method": "remoteControl/status/changed", "params": {}}).encode())
    if message.get("method") == "hooks/list":
        note(cwd=os.getcwd(), cwds=message["params"]["cwds"])
        if fault == "silent":
            note(pid=subprocess.Popen(["/bin/sleep", "600"]).pid)
            time.sleep(600)
        if select.select([0], [], [], 0.05)[0]:  # nothing more is sent, so readable means closed
            sys.exit(0)
        hooks = json.loads((Path(os.environ["HOME"]) / ".codex/hooks.json").read_text())
        answer = {"result": {"data": [{"cwd": message["params"]["cwds"][0], "hooks": hooks,
                                       "warnings": [], "errors": []}]}}
        if fault == "error":
            answer = {"error": {"code": -32603, "message": "the list failed"}}
        if fault == "noresult":
            answer = {}
        if fault == "notjson":
            send(b"not a line of JSON")
        if fault == "notutf8":
            send(b"\xff\xfe\xfa")
        send(json.dumps({"id": message["id"], **answer}).encode())
