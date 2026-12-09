# Architecture

This repository holds the files that define the OpenRig teams, the code that lays those teams out
on screen, the tools that keep them running, and the relay that carries the workflow engine's
agent steps into OpenRig's queue. OpenRig runs each team as a rig of Claude Code seats in tmux, and
herdr is the terminal view that shows every seat. The design decisions behind it live in the vault,
in the OpenRig team project note (decisions 5 to 21) and the Workflow upkeep project note (decision
80).

## The shape

Four kinds of thing live here.

The **team files** are data. Each file in `rigs/` is an OpenRig RigSpec for one team: a program,
a board's projects in no program, or the service owners. Its pods are one per project or domain,
plus a program manager's pod in a program's team, and each pod's seats carry the seat's role,
working folder, permission policy, denied tools and declared herdr name
(`env: {AGENT_NAME: <name>}`). The folders in `agents/` define each kind of agent (Workflow engine
decision 49, Work system decision 28): Operator, the program manager, the project manager and the
service owner for seats, and the builder, reviewer, investigator and specialist for workers. For
the OpenRig trial, the OpenRig team's pod also has a builder and a reviewer seat, which queued work
starts and the build workflow in `workflows/build.yaml` routes to. Each folder holds the kind's agent spec, its role text and its own Claude settings file. A spec can hold
several profiles, so the program manager has one per program and the service owner one per domain.
OpenRig reads a team file when one of its seats is created, which happens at first use, one seat at a
time (README, "Creating a seat at first use"); nothing in this repository runs them.

This diagram shows how the team files become running seats. OpenRig's daemon reads them when a
team is brought up, launches each seat as Claude Code in its own tmux session, and records the
queue and every seat in one SQLite file; herdr shows each seat in a tile attached to that session.

```mermaid
flowchart TB
  subgraph repo["This repository"]
    direction LR
    rigs["rigs/*.yaml<br/>team files"]
    agents["agents/<br/>seat kinds and role text"]
    startup["rigs/startup/*.md<br/>startup files"]
  end
  subgraph dev["dev container"]
    direction TB
    daemon["OpenRig daemon"]
    seats["Seats<br/>Claude Code in tmux sessions"]
    herdr["herdr<br/>terminal view"]
  end
  db[("~/.openrig/openrig.sqlite<br/>queue and seat records")]
  repo -->|"read at rig up"| daemon
  daemon <-->|"launches seats; seats call<br/>rig queue and rig send"| seats
  seats ---|"one tile per seat,<br/>attached to its tmux session"| herdr
  daemon -->|"writes"| db
  classDef file fill:#1f4e79,stroke:#9cc3e6,color:#ffffff
  classDef proc fill:#385723,stroke:#a9d18e,color:#ffffff
  classDef store fill:#7f4f00,stroke:#ffd966,color:#ffffff
  class rigs,agents,startup file
  class daemon,seats,herdr proc
  class db store
```

The **team-view step** is code, still to be built (OpenRig team decision 14). It makes each team's
herdr space look the way the team files say it should: one workspace per team, the seats' tiles
in tabs of at most four with readable names, and every agent tile named with its declared name.
It reads the team files and herdr's current state, works out what is missing, and asks herdr and
OpenRig to make the changes. It runs after every power-on and whenever a team's view is needed,
and running it twice changes nothing the second time.

The planned step has five parts, shown below: two readers, a pure planner, an executor, and the
command that runs them (in the table under "The pieces").

```mermaid
flowchart TB
  rigs["rigs/*.yaml"] -->|"read"| tr["team reader"]
  hc["herdr CLI"] -->|"JSON snapshot"| hr["herdr reader"]
  tr -->|"teams"| pl["planner, pure"]
  hr -->|"snapshot"| pl
  pl -->|"actions"| ex["executor"]
  ex -->|"commands"| clis["herdr CLI and rig CLI"]
  classDef file fill:#1f4e79,stroke:#9cc3e6,color:#ffffff
  classDef proc fill:#385723,stroke:#a9d18e,color:#ffffff
  class rigs,hc,clis file
  class tr,hr,pl,ex proc
```

The **operational tools** keep a running team safe. The first is the database backup (OpenRig
team decision 15). OpenRig's queue is the only record of open work between agents (Workflow
engine decision 31), and it lives in one SQLite file, `~/.openrig/openrig.sqlite`. Every hour a
systemd user timer on the host runs `tools/openrig_backup.py`, which copies that file with
SQLite's online backup while the daemon keeps writing, checks the copy, compresses it, and keeps
48 hours of copies in `~/.openrig/backups/db/`. It runs on the host, not in a container, because
nothing has to be installed for it there, and because a container would have to relabel the live
OpenRig folder for SELinux. A copy of the script and its units is installed from a merged
commit, so the timer never runs whatever branch a checkout happens to be on.

This diagram follows one hourly run, including what happens when a copy fails its check.

```mermaid
flowchart TB
  timer["systemd user timer<br/>hourly, on the host"] -->|"runs"| script["tools/openrig_backup.py"]
  db[("~/.openrig/openrig.sqlite<br/>live database")]
  script -->|"SQLite online backup,<br/>opened read-only"| db
  db -->|"copied into"| partial["unfinished .partial copy"]
  partial -->|"integrity check"| ok{{"Copy passes?"}}
  ok -->|"no"| fail["Delete its own<br/>unfinished files;<br/>exit 1, prune nothing"]
  ok -->|"yes"| xz["compress with xz"]
  xz -->|"rename"| copy[("~/.openrig/backups/db/<br/>openrig-#lt;UTC#gt;.sqlite.xz")]
  copy -->|"after a good copy"| prune["remove copies older than 48 hours"]
  classDef proc fill:#385723,stroke:#a9d18e,color:#ffffff
  classDef store fill:#7f4f00,stroke:#ffd966,color:#ffffff
  classDef bad fill:#7b2020,stroke:#f4b183,color:#ffffff
  class timer,script,partial,xz,prune,ok proc
  class db,copy store
  class fail bad
```

The second is `rigs-up` (OpenRig team decision 17), the one command that restarts everything after a power loss.
It brings every team back in the only order that works: OpenRig first, then the kernel without
its stopped advisor, then a wait until every seat is up, and herdr last, because a herdr tile whose
seat isn't up fails instead of waiting. It judges what to start and when it's done from OpenRig's
own record of each seat, `rig ps --nodes -A --json`, including which seats were stopped on
purpose and which were recorded but never started.
A restore brings back every seat of a rig, even one stopped on purpose, so before it rigs-up
restores each rig with a down seat itself when that rig has a seat to start fresh (OpenRig team
decision 21): any seat whose context was over 100,000 tokens, read from
`rig ps --nodes -A --json --full`, and any seat stopped on purpose. It runs
`rig up <rig> --existing --fresh` with those seats and stops the ones stopped on purpose again,
and `rig start --last` then leaves that rig as it is, refusing to restore a rig with live
sessions. When the daemon isn't answering, it starts it first with `rig daemon start`, so the
sizes can be read.
So it holds no list of teams or seats, and
running it twice starts nothing the second time. herdr is started only when
`herdr status server --json` doesn't report `"running": true`;
a running herdr is left alone rather than given another client. At login, the desktop autostart
entry `autostart/rigs-up.desktop` opens a Ghostty window that runs it, so after a power-off nothing
has to be typed.

This diagram follows rigs-up from login to herdr, with each decision it makes from `rig ps`.

```mermaid
flowchart TB
  login["Desktop login:<br/>autostart entry"] -->|"Ghostty runs<br/>~/.local/bin/rigs-up"| enter["rigs-up on the host"]
  enter -->|"distrobox enter dev"| ps["rigs-up in dev<br/>reads rig ps,<br/>after rig daemon start<br/>if it is silent"]
  ps --> other{{"Daemon silent, or a seat<br/>outside the kernel down?"}}
  other -->|"yes"| start["rig up --existing --fresh<br/>for seats over 100K or stopped,<br/>stop those again,<br/>then rig start --last"]
  other -->|"no"| kernel{{"A kernel seat down?"}}
  start --> kernel
  kernel -->|"yes"| up["rig up kernel --existing<br/>input from /dev/null"]
  kernel -->|"no"| wait["Wait until every seat<br/>not stopped on purpose<br/>or never started<br/>is running and ready"]
  up --> wait
  wait -->|"time runs out"| fail["Exit 1, naming the step;<br/>herdr not started"]
  wait -->|"rig queue create"| tell["Queue task to<br/>Operator's address<br/>from rig config"]
  tell --> h{{"herdr already running?"}}
  h -->|"no"| exec["exec herdr"]
  h -->|"yes"| leave["Done; herdr<br/>left as it is"]
  classDef proc fill:#385723,stroke:#a9d18e,color:#ffffff
  classDef bad fill:#7b2020,stroke:#f4b183,color:#ffffff
  classDef ext fill:#1f4e79,stroke:#9cc3e6,color:#ffffff
  class login,enter ext
  class ps,other,start,kernel,up,wait,tell,h,exec,leave proc
  class fail bad
```

The third is `job-pane` (Work system decision 29), the one command for a job pane. Every job a seat
runs, a build, a check, a rehearsal or a commit, runs in a labelled pane in its team's shared
`jobs` tabs in herdr, and `job-pane` does the eight steps that took by hand: it finds the team's
workspace from the seat's rig, picks the tab and pane by the build loop's layout rule under a lock
on its own file, labels the pane `<seat>: <item> <job>`, waits for the shell prompt, and types the
command through `tee` into a log, ending with an `AGENT-EXIT-<token> rc=<code>` line. `start`
returns a handle at once, `wait` reports the job finished, the pane gone or the wait timed out, and
can run again from a new process with the same handle, `close` closes only the caller's own panes,
and `run` does all three and exits with the job's code. For the engine, `--seat` names the owning
seat and `--expect-sha256` refuses a script whose private copy doesn't match its hash, before any
pane opens. Seats and the engine run the installed copy, so they all take the same lock.

The **relay** is code, still to be built (OpenRig team decision 19). The workflow engine keeps the
record of every job in its own PostgreSQL database, and OpenRig's queue is how a seat hears about
work. The relay joins the two. When the engine sends an agent a step, it writes an outbox entry in
the same transaction, and the relay turns that entry into exactly one OpenRig row. When the seat
closes the row, the relay reads the answer from it and hands the engine a receipt. It only
translates in both directions. The engine creates every job and decides what happens next, and the
relay decides nothing.

It is the one piece here written in TypeScript (OpenRig team decision 18). It runs as a long-lived
program on the laptop, inside the `dev` container, because the `rig` command and OpenRig's daemon
live there. A systemd user unit on the host starts it through `distrobox enter dev -- node ...` at
login and restarts it on failure, so nothing has to be typed after a power loss. Its database
password reaches it as a systemd encrypted credential bound to the laptop's host key and TPM, so it
starts while the password vault is still locked. It connects as the engine's narrow `engine_inbox`
login, which can read the outbox, update the relay's own four fields on an entry, and add rows to
the engine's inbox, and nothing else.

This diagram follows one outbox entry from the engine to a seat and the receipt back.

```mermaid
flowchart TB
  pg[("Engine's PostgreSQL<br/>engine.outbox and engine.inbox")]
  subgraph laptop["Laptop"]
    direction TB
    unit["systemd user unit<br/>on the host"]
    subgraph dev["dev container"]
      direction TB
      relay["Relay<br/>TypeScript on Node 22"]
      buffer[("Buffer<br/>SQLite file on disk")]
      rig["rig CLI and<br/>OpenRig daemon"]
      seat["Owner seat"]
    end
  end
  unit -->|"starts it through distrobox,<br/>password as an encrypted credential"| relay
  pg -->|"LISTEN engine_outbox,<br/>then oldest entry first"| relay
  relay <-->|"rig queue create --id,<br/>later rig queue show --full"| rig
  rig <-->|"row and nudge out,<br/>closed row with its answer back"| seat
  relay -->|"receipt, synced write"| buffer
  buffer -->|"insert into engine.inbox,<br/>ON CONFLICT DO NOTHING"| pg
  classDef proc fill:#385723,stroke:#a9d18e,color:#ffffff
  classDef store fill:#7f4f00,stroke:#ffd966,color:#ffffff
  classDef ext fill:#1f4e79,stroke:#9cc3e6,color:#ffffff
  class unit,relay,rig proc
  class pg,buffer store
  class seat ext
```

The relay hears of a new entry at once through PostgreSQL's `LISTEN`, with a pass once a minute as
the backup for a missed notification. It takes entries oldest first with `FOR UPDATE SKIP LOCKED`,
so not even a second copy could deliver one twice. The row's id is the entry's own generated
`qitem-engine-<entry id>`, so a resend after a crash reuses the same id, and OpenRig returns the
stored row instead of making a second one. Everything it sends the engine goes first into a small
SQLite buffer on the laptop's disk, because the laptop loses power when its lid shuts, and the
buffer is how a receipt survives that. The delivery step sits behind one interface with two
operations, deliver an entry and read its outcome, so another channel can replace OpenRig's queue
without changing the rest.

## How work moves between seats

The user talks to one seat, Operator, `main-lead@hq`. Each active project has a project manager,
which runs that project's work, and each domain's running systems have a service owner. A program
manager keeps each program's charter and roadmap, and isn't on the path between them. Project
managers and service owners consult each other directly (Workflow engine decision 49). Requests
between seats travel on OpenRig's queue, addressed by OpenRig address and tagged with the project
and item, and a `rig send` nudge wakes the seat that owns a row. A stopped seat isn't woken by a
row, so whoever sends it work starts it first with `rig launch`. A manager doesn't do jobs in its
own session. Each job, whether a Codex build through the build loop, a test run, a CI rehearsal or
a review, runs in its own labelled pane in the team's shared `jobs` tabs in herdr, and ends with
an `AGENT-EXIT` line. Run with `job-pane run`, the pane closes as soon as that line appears, the
log keeps the whole output, and the manager records the result from it on the row, then nudges
Operator only for a decision, a break, or work done with proof.

This diagram follows one request from the user to a project manager's job pane and back.

```mermaid
sequenceDiagram
  actor U as User
  participant Op as Operator seat<br/>main-lead@hq
  participant Q as OpenRig queue
  participant Ow as Project manager seat
  participant J as Its job pane in<br/>the team's jobs tab
  U->>Op: a request
  Op->>Q: rig queue create, tagged project and item
  Q-->>Ow: nudge typed into the manager's terminal
  Ow->>Q: rig queue claim
  Ow->>J: start the job (Codex build, checks, rehearsal, review)
  J-->>Ow: AGENT-EXIT line with the exit code
  Ow->>Ow: job-pane closes the pane; record the result from the log
  Ow->>Q: note on the row, then close or park it
  Ow-->>Op: rig send nudge: a decision, a break, or done with proof
  Op->>U: only what needs the user
```

## The pieces

| Piece | Responsibility | Interface | Depends on | How it fails | Must not |
|---|---|---|---|---|---|
| `rigs/*.yaml` | Define each team, its seats and each seat's herdr name | OpenRig RigSpec 0.2, checked with `rig spec validate` | `agents/` | `rig spec validate` names the bad field | hold secrets; name a seat outside herdr's rule `[a-z][a-z0-9_-]{0,31}` |
| `agents/` | Define each kind of agent, its role text and its Claude settings file | OpenRig agent specs | OpenRig's shared agent spec | `rig up` refuses a missing or invalid spec | carry one project's details; those go in the team file's startup file |
| Team reader (planned) | Turn the team files into a list of teams, each with its seats' sessions, labels and names | a function returning plain data | PyYAML | raises on a file that isn't valid YAML or lacks a field it needs | run a command, or read anything but `rigs/` |
| herdr reader (planned) | Take a snapshot of herdr: workspaces, tabs, panes, agent names, and which seat each tile attaches to | a function returning plain data | the `herdr` CLI's JSON output | raises when herdr can't be reached or answers in a shape it doesn't know | change anything in herdr |
| Planner (planned) | Compare the teams with the snapshot and list the actions that close the gap | a pure function, teams plus snapshot in, actions out | nothing | it can't fail at run time; a team it can't place is reported as an action that needs a person | call a command, read a file, or plan any change to a team's shared `jobs` tabs |
| Executor (planned) | Carry out the actions in order and report each result | a function taking the actions | the `herdr` and `rig` CLIs | stops at the first failed action, reports it and exits nonzero | close a pane, or carry out an action the planner didn't list |
| Command (planned) | Run the step for every team or one team, with a dry run that prints the plan | `team-view [--team <rig>] [--dry-run]` | all of the above | exit 0 when done or nothing to do, 1 when an action failed, 2 on bad input | prompt for input |
| `tools/openrig_backup.py` | Copy OpenRig's database, check the copy, compress it, keep it for 48 hours, and remove older copies after a good one | `openrig_backup.py [--db PATH] [--dest DIR] [--keep-hours N]`, run by `/usr/bin/python3` | Python's standard library only (`sqlite3`, `lzma`) | exit 1 with one line on standard error when the database can't be read or the copy fails its check, after deleting its own unfinished files; nothing is pruned after a failure; exit 2 on bad arguments | write to the live database, open it any way but read-only, or delete a file in the copies folder whose name isn't one of its own copies or unfinished files |
| `systemd/openrig-backup.service`, `.timer` | Run the backup hourly on the host, catching up on a missed hour | systemd user units, installed as copies under `~/.config/systemd/user/` | systemd's user manager, `/usr/bin/python3` | a failed run shows as a failed unit in `systemctl --user status` | run anything but the installed copy of the script |
| `tools/rigs_up.py` | Bring every OpenRig team back after a reboot, then open herdr unless it is already running | `rigs-up [--wait-seconds N] [--poll-seconds N]`, installed as a copy at `~/.local/bin/rigs-up` and run by `/usr/bin/python3` on the host or in dev | the `rig`, `herdr` and `distrobox` CLIs; Python's standard library | exit 1 with one line naming the step when the daemon doesn't answer or seats aren't up in time, before herdr starts, or when herdr can't be started; exit 2 on bad arguments | leave a seat OpenRig records as stopped on purpose running, attach another client to a running herdr, answer `rig up`'s fresh-session question, hold its own list of teams or seats, or change the team files |
| `tools/job_pane.py` | Open a labelled job pane in the team's jobs tabs, run one command in it with an end line, wait on it, and close it | `job-pane start\|run [--agent claude\|codex] [--cwd DIR] [--seat NAME@RIG] [--expect-sha256 HEX] ITEM JOB LOG -- COMMAND...`, `job-pane wait [--timeout-seconds N] HANDLE`, `job-pane close [--seat NAME@RIG] HANDLE`, installed as a copy at `~/.local/bin/job-pane` | the `herdr` CLI; Python's standard library | exit 1 with one line when herdr fails, closing any pane it opened; exit 2 on bad input or a refusal; exit 3 when a script's hash doesn't match | create a workspace, close another seat's pane, type a command before the shell prompt, or stop a job when a wait times out |
| `package.json`, `package-lock.json`, `tsconfig.json`, `stryker.config.json` | Pin the relay's toolchain: Node 22, TypeScript 6, Stryker, and every package at an exact version | npm's lockfile, `tsc --noEmit`, `node --test`, Stryker's tap runner | npm | `npm ci` refuses a lockfile that disagrees with `package.json`; `tsc` names the file and line of a type error | sit anywhere but the repository root, because the shared `javascript.yml` runs every step from there |
| `relay/` (planned) | Deliver each engine outbox entry as one OpenRig row, read the closed row's answer, and hand the engine a receipt through its inbox | a long-running program, `relay/src/` with its tests in `relay/test/`, started by a systemd user unit through `distrobox enter dev -- node ...` | Node 22 in `dev`; the `rig` CLI; the engine's PostgreSQL as `engine_inbox`; the engine's packet schemas pinned by commit | refuses to start against a schema version it wasn't built for; a failed create or read leaves the entry as it was and retries with the same id; an entry refused five times moves aside and Operator is told | write anywhere in the engine but its four outbox fields and the inbox, decide anything about a job, create a row without the entry's generated id, or use OpenRig's unpublished HTTP write routes |
| `autostart/rigs-up.desktop` | Run rigs-up at login in a Ghostty window | a desktop autostart entry, installed as a copy in `~/.config/autostart/` | the desktop's autostart, Ghostty (`-e`), `~/.local/bin/rigs-up` | if rigs-up fails, its window shows the failing step; if the entry is missing, nothing starts and `rigs-up` can be typed by hand | run anything but the installed `rigs-up` |

The planner is pure so that every rule about what a team's space should look like can be tested
without herdr or OpenRig running, and so its mutants can be killed by ordinary tests.

## Rules every piece follows

- **The CLIs are the authority.** The step changes herdr only through the `herdr` CLI and OpenRig
  only through the `rig` CLI. It never writes herdr's `session.json`, tmux's environment or
  OpenRig's database.
- **A tile is mapped to its seat from herdr itself.** `herdr pane process-info --pane <id>` lists
  the tile's foreground processes. A tile showing a seat runs `rig terminal attach <session>` and a
  tmux client running `attach-session -t =<session>`, and the session name in those arguments is
  the seat's address. A tile whose seat isn't attached shows only a shell, such as `bash`, so it
  carries no seat name: the step reports it by its pane id and never guesses its seat.
- **A team that already has tiles is never reopened.** Once a team's tab has been renamed,
  `rig terminal open <rig>` no longer recognises the view and opens a duplicate workspace. The step
  opens a view only for a team with no tiles at all.
- **The seat's name comes from its team file.** The step reads `AGENT_NAME` from the seat's tmux
  session when it is set, and from the team file otherwise, because a running seat only gets a
  newly declared name at its next launch.
- **Job tabs belong to the seats.** The step never creates, changes or closes the shared tabs
  named `jobs` or `jobs N`, or any pane in them (Workflow upkeep decision 80). A seat's `job-pane`
  may create the next `Jobs N` tab and close that seat's own panes in these tabs, and no one else's.
- **Seats never get `HERDR_PANE_ID` or `HERDR_WORKSPACE_ID`.** With them, claude-config's
  herdr-name hook would rename every seat after its workspace.
- **Pinned tools.** Every dependency and CI action is pinned to an exact version or commit.
- **Operational tools use only the host's standard library.** The host has no Node, no Go and no
  extra Python packages, and a backup must run when other things are broken, so a tool in `tools/`
  imports nothing outside Python's standard library. The relay is the one exception. It is
  TypeScript, and it runs on Node inside `dev`, never on the host; only its systemd unit lives on
  the host.
- **Python tests run as `python -m pytest` from the repository root.** No `pythonpath` setting and
  no `sys.path` edits in a conftest, because mutmut swaps in its own copy of `tools/` and either one
  makes every mutant look untested.
- **TypeScript tests run as `node --test` from the repository root.** The relay's package files sit
  at the root beside the Python, because the shared `javascript.yml` takes no working folder. Its
  `tsconfig.json` includes only `relay/`, so the TypeScript checks and the coverage report never
  look at the Python, and pytest never looks at `relay/`.
