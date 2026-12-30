"""Stands in for bwrap and the Serena it would run: notes how it was started, then speaks the protocol."""

import json
import os
import signal
import sys
import time
from pathlib import Path

here = Path(__file__).parent
own = sys.argv[1:]
split = own.index("--")
flags, command = own[:split], own[split + 1 :]
GIVEN = ("--file", "--ro-bind-data")
given = {
    flags[n + 2]: json.loads(os.read(int(flags[n + 1]), 10**6))
    for n, f in enumerate(flags)
    if f in GIVEN
}
flags = ["FD" if n and flags[n - 1] in GIVEN else f for n, f in enumerate(flags)]
reads = command[0] == "node"  # TypeScript, asked about the settings files
with (here / ("reads" if reads else "starts")).open("a") as log:
    log.write(
        json.dumps(
            {
                "flags": flags,
                "command": command,
                "given": given,
                "env": dict(os.environ),
                "pid": os.getpid(),
                "group": os.getsid(0),
                "ignored": [s.name for s in signal.Signals if signal.getsignal(s) == signal.SIG_IGN],
            }
        )
        + "\n"
    )
if reads:
    with (here / "listing").open("wb") as log:
        log.write(sys.stdin.buffer.read())
    if (here / "stuck").exists():
        time.sleep(60)
    if (here / "broken").exists():
        sys.stderr.buffer.write((here / "broken").read_bytes())
        sys.exit(5)
    facts = here / "facts"
    print(facts.read_text() if facts.exists() else '{"names": {}, "read": [], "settings": []}')
    sys.exit()


def say(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


for line in sys.stdin:
    m = json.loads(line)
    with (here / "heard").open("a") as log:
        log.write(line)
    if "id" not in m:
        continue
    n, params = m["id"], m["params"]
    if (here / "mute").exists():
        continue
    if m["method"] == "tools/list":
        if (here / "listed").exists():
            say({"id": n, **json.loads((here / "listed").read_text())})
            continue
        if (here / "fail").exists():
            sys.exit(4)
        tools = [
            {
                "name": "find_symbol",
                "description": "d",
                "inputSchema": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                },
            },
            {"name": "bare", "inputSchema": {"type": "object", "properties": {}}},
        ]
        say({"id": n, "result": {"tools": tools}})
    elif m["method"] == "tools/call":
        do = params["arguments"].get("do")
        if do == "again" and (here / "again").exists():
            (here / "again").unlink()
            sys.exit(70)
        if do == "again always":
            sys.exit(70)
        if do == "stop":
            sys.exit(3)
        if do == "close":
            os.close(1)
            time.sleep(60)
        if do == "hang":
            time.sleep(60)
        if do == "wait":
            (here / "waiting").touch()
            while not (here / "go").exists():
                time.sleep(0.01)
            (here / "done").touch()
        if do == "noise":
            print("not json\n[1]\n", flush=True)
            say({"method": "notifications/message", "params": {}})
            say({"id": n, "method": "roots/list"})
            say({"id": n - 1, "result": "an old answer"})
        if do == "deaf":
            say({"id": n, "result": {"content": [{"type": "text", "text": "last words"}]}})
            os.close(0)
            time.sleep(60)
        if do == "error":
            say({"id": n, "error": {"code": -1, "message": "no"}})
            continue
        say(
            {
                "id": n,
                "result": {
                    "content": [{"type": "text", "text": f"did {do} é"}],
                    "isError": False,
                },
            }
        )
    else:
        say({"id": n, "result": {}})
