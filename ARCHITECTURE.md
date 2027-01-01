# Architecture

This repository holds the files that define the OpenRig teams and the tools that keep them
running. OpenRig runs each team as a rig of Claude Code seats in tmux, and herdr is the terminal view that shows every seat. The design decisions
behind it live in the vault, in the OpenRig team project note (decisions 5 to 17, 21 and 23) and the
Workflow upkeep project note (decision 80).

## The shape

Two kinds of thing live here.

The **team files** are data. Each file in `rigs/` is an OpenRig RigSpec for one team: a program,
a board's projects in no program, or the service owners. Its pods are one per project or domain,
plus a program manager's pod in a program's team, and each pod's seats carry the seat's role,
working folder, permission policy, denied tools and declared herdr name
(`env: {AGENT_NAME: <name>}`). The folders in `agents/` define each kind of agent (Workflow engine
decision 49, Work system decision 28): Operator, the program manager, the project manager and the
service owner for seats, and the builder, reviewer, investigator and specialist for workers. Every
pod whose project builds code also has its own builder and reviewer seat, borrowed by no other
project, so builds in different projects run at the same time. Queued work starts them, and the
build workflow in `workflows/build.yaml` routes to them (Workflow engine decisions 51 and 52). The
builder runs on Codex under a filesystem policy, and the reviewer runs on Claude Sonnet. Each folder holds the kind's agent spec, its role text and its own Claude settings file. A spec can hold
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

The **operational tools** keep a running team safe. The first is the database backup (OpenRig
team decision 15). OpenRig's queue is the only record of open work between agents (Workflow
engine decision 31), and it lives in one SQLite file, `~/.openrig/openrig.sqlite`. Every hour a
systemd user timer on the host runs `tools/openrig_backup.py`, which copies that file with
SQLite's online backup while the daemon keeps writing, checks the copy, compresses it, and keeps
48 hours of copies in `~/.openrig/backups/db/`. It syncs the compressed copy to the disk before
renaming it into place, and the folder after, so that a power cut can't leave the newest copy
empty or short once the old ones are gone. It runs on the host, not in a container, because
nothing has to be installed for it there, and because a container would have to relabel the live
OpenRig folder for SELinux. A copy of the script and its units is installed from a merged
commit, so the timer never runs whatever branch a checkout happens to be on.

This diagram follows one hourly run, including what happens when a copy fails its check or a sync fails.

```mermaid
flowchart TB
  timer["systemd user timer<br/>hourly, on the host"] -->|"runs"| script["tools/openrig_backup.py"]
  db[("~/.openrig/openrig.sqlite<br/>live database")]
  script -->|"SQLite online backup,<br/>opened read-only"| db
  db -->|"copied into"| partial["unfinished .partial copy"]
  partial -->|"integrity check"| ok{{"Copy passes?"}}
  ok -->|"no"| fail["Delete its own<br/>unfinished files;<br/>exit 1, prune nothing"]
  ok -->|"yes"| xz["compress with xz"]
  xz --> filesync["sync the compressed file"]
  filesync -->|"fails"| fail
  filesync -->|"rename"| copy[("~/.openrig/backups/db/<br/>openrig-#lt;UTC#gt;.sqlite.xz")]
  copy --> foldersync["sync the folder"]
  foldersync -->|"fails"| fail
  foldersync -->|"succeeds"| prune["remove copies older than 48 hours"]
  classDef proc fill:#385723,stroke:#a9d18e,color:#ffffff
  classDef store fill:#7f4f00,stroke:#ffd966,color:#ffffff
  classDef bad fill:#7b2020,stroke:#f4b183,color:#ffffff
  class timer,script,partial,xz,filesync,foldersync,prune,ok proc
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

When the only seats still down are Codex seats waiting at a hook review, rigs-up asks
`codex app-server` once for the home folder's hooks (`hooks/list`, at most 30 seconds, writing
nothing). If it names a new or changed hook, rigs-up finishes the restart without those seats and
tells the person which hooks to review and what to run afterwards. If Codex can't tell, rigs-up
waits and fails at the deadline as before.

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
  wait --> hooks{{"Only Codex seats at a<br/>hook review left, and<br/>Codex names an<br/>unreviewed hook?"}}
  hooks -->|"no, not all up"| wait
  hooks -->|"no, all up"| tell["Queue task to<br/>Operator's address<br/>from rig config"]
  hooks -->|"yes: name the<br/>hooks and seats"| tell
  tell --> h{{"herdr already running?"}}
  h -->|"no"| exec["exec herdr"]
  h -->|"yes"| leave["Done; herdr<br/>left as it is"]
  classDef proc fill:#385723,stroke:#a9d18e,color:#ffffff
  classDef bad fill:#7b2020,stroke:#f4b183,color:#ffffff
  classDef ext fill:#1f4e79,stroke:#9cc3e6,color:#ffffff
  class login,enter ext
  class ps,other,start,kernel,up,wait,hooks,tell,h,exec,leave proc
  class fail bad
```

The third is `job-pane` (Work system decision 29), the one command for a job pane. Every job a seat
runs, a build, a check, a rehearsal or a commit, runs in a labelled pane in its team's shared
`jobs` tabs in herdr, and `job-pane` does the eight steps that took by hand: it finds the team's
workspace from the seat's rig, picks the tab and pane by the build loop's layout rule under a lock
on its own file, labels the pane `<seat>: <item> <job>`, waits for the shell prompt, and types the
command through `tee` into a log, ending with an `AGENT-EXIT-<token> rc=<code>` line. Once that line
is in the log, the pane's shell exits and herdr closes the pane, whether or not anyone is waiting. A
pane whose log couldn't take the line stays. `start`
returns a handle at once, `wait` reports the job finished, the pane gone or the wait timed out, and
can run again from a new process with the same handle, `close` closes only the caller's own panes,
and `run` does all three and exits with the job's code. For the engine, `--seat` names the owning
seat and `--expect-sha256` refuses a script whose private copy doesn't match its hash, before any
pane opens. Seats and the engine run the installed copy, so they all take the same lock.
A plain job acts as the seat that started it, with that seat's `OPENRIG_SESSION_NAME` and
`OPENRIG_NODE_ID` in its environment, and a job run with `--agent` doesn't.
The job's command runs inside `bwrap`, which can write only in the folders of one list for all
seats, unless the job is started with `--write` or `--no-limits`. The log and the end line are
written outside, so they work whatever the job may touch.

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
an `AGENT-EXIT` line. The pane closes itself as soon as that line is in the log, the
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
  Ow->>Ow: the pane has closed itself, so record the result from the log
  Ow->>Q: note on the row, then close or park it
  Ow-->>Op: rig send nudge: a decision, a break, or done with proof
  Op->>U: only what needs the user
```

## The pieces

| Piece | Responsibility | Interface | Depends on | How it fails | Must not |
|---|---|---|---|---|---|
| `rigs/*.yaml` | Define each team, its seats and each seat's herdr name | OpenRig RigSpec 0.2, checked with `rig spec validate` | `agents/` | `rig spec validate` names the bad field | hold secrets; name a seat outside herdr's rule `[a-z][a-z0-9_-]{0,31}` |
| `agents/` | Define each kind of agent, its role text and its Claude settings file | OpenRig agent specs | OpenRig's shared agent spec | `rig up` refuses a missing or invalid spec | carry one project's details; those go in the team file's startup file |
| `tools/openrig_backup.py` | Copy OpenRig's database, check the copy, compress it, keep it for 48 hours, and remove older copies after a good one | `openrig_backup.py [--db PATH] [--dest DIR] [--keep-hours N]`, run by `/usr/bin/python3` | Python's standard library only (`sqlite3`, `lzma`) | exit 1 with one line on standard error when the database can't be read, the copy fails its check, or the copy or its folder can't be synced, after deleting its own unfinished files; nothing is pruned after a failure, and after a failed folder sync the new copy stays; exit 2 on bad arguments | write to the live database, open it any way but read-only, or delete a file in the copies folder whose name isn't one of its own copies or unfinished files |
| `systemd/openrig-backup.service`, `.timer` | Run the backup hourly on the host, catching up on a missed hour | systemd user units, installed as copies under `~/.config/systemd/user/` | systemd's user manager, `/usr/bin/python3` | a failed run shows as a failed unit in `systemctl --user status` | run anything but the installed copy of the script |
| `tools/rigs_up.py` | Bring every OpenRig team back after a reboot, then open herdr unless it is already running | `rigs-up [--wait-seconds N] [--poll-seconds N]`, installed as a copy at `~/.local/bin/rigs-up` and run by `/usr/bin/python3` on the host or in dev | the `rig`, `herdr`, `distrobox` and `codex` CLIs; Python's standard library | exit 1 with one line naming the step when the daemon doesn't answer or seats aren't up in time, before herdr starts, or when herdr can't be started; exit 2 on bad arguments | leave a seat OpenRig records as stopped on purpose running, attach another client to a running herdr, answer `rig up`'s fresh-session question, trust a hook, hold its own list of teams or seats, or change the team files |
| `tools/rig_tiles.py`, `systemd/rig-tiles.service` | Keep one herdr pane for each declared seat in its pod tab, reattach running seats after an attach exits, and have the watch close job panes whose job is dead | `rig-tiles reconcile`, `rig-tiles watch`, `rig-tiles status`; the user service runs watch from the installed copy | `rig ps`, OpenRig's loopback `/nodes`, `/graph` and event endpoints, herdr's CLI and event socket; Python's standard library | a one-shot read or mutation failure exits nonzero; watch logs the error and retries on the next wake or poll | change Jobs tabs or job panes, except that the watch closes a dead job pane; close any other pane; start, stop or message seats; call `rig terminal open`; set tmux options |
| `tools/rig_converge.py`, `systemd/rig-converge.service`, `.timer` | Add missing seats to running pods from merged team files, and report other differences, such as a running seat whose permission mode or deny rules differ from what is declared (`rigs/claude-rules/builder.json` for a builder on Claude) | `rig-converge plan\|apply`; user timer runs apply every 15 minutes | `git`, `rig`, `tmux`, `/proc`, PyYAML | fetch or state-read failure exits 1; add and posture failures retain needs-action status for a later run | remove seats; change existing seats except the marked new seat's permission policy, stop, and fresh launch sequence, so mode and rule differences are only reported; start stopped unmarked seats; run `rig up` or `rig expand` |
| `tools/seat_handover.py`, `systemd/seat-handover.service`, `.timer` | Tell a Claude seat it has reached 600,000 tokens, and replace it with a fresh occupant once it has ended its turn with a recap | `seat-handover notice` as a `PostToolUse` and `Stop` hook; `seat-handover pass [--dry-run]` from a user timer; one marker file per seat and session under `$XDG_RUNTIME_DIR/seat-handover/` | `rig` (seat list, seat status, handover, capture, send, queue), `systemctl` (is the timer running), Claude Code's transcript and session files; Python's standard library | the notice stays silent and exits 0 on any problem; a pass leaves a seat it can't read and says why, recovers a failed handover, and reports a stuck one to Operator once | replace a seat mid-turn, without a fresh recap, with work still running or with unsent text in its input box; print or store that text; replace a seat twice in an hour; tell a seat to stop when nothing will replace it |
| `tools/start_brief.py` | Print a seat's start brief: an index of its next step, open rows, cited decisions, project note, buildlogs and builds, in at most 12,000 characters | `start-brief [--seat NAME@RIG] [--part NAME]`, installed as a copy at `~/.local/bin/start-brief` | `rig` (`whoami`, `queue list`, `workflow list`, `config get`), the vault's project notes and buildlogs, the seat's recap and slice folders; Python's standard library | exit 1 with one line when the seat can't be identified and 2 on bad arguments; a source that can't be read is named in the header and in its part, and the rest still prints | write or change anything; print a part that was cut or couldn't be read without saying so |
| `tools/job_pane.py` | Open a labelled job pane in the team's jobs tabs, run one command in it with an end line after which the pane closes itself, wait on it, and close one that stayed | `job-pane start\|run [--agent claude\|codex] [--cwd DIR] [--seat NAME@RIG] [--expect-sha256 HEX] [--write FOLDER]... [--no-limits REASON] ITEM JOB LOG -- COMMAND...`, `job-pane wait [--timeout-seconds N] HANDLE`, `job-pane close [--seat NAME@RIG] HANDLE`, installed as a copy at `~/.local/bin/job-pane` | the `herdr` CLI and `bwrap`; the list `~/.config/openrig-seats/write-folders`, whose copy is `rigs/write-folders`; Python's standard library | exit 1 with one line when herdr fails, closing any pane it opened, and with no pane when the list or `bwrap` fails; exit 2 on bad input or a refusal; exit 3 when a script's hash doesn't match | create a workspace, close another seat's pane, type a command before the shell prompt, stop a job when a wait times out, or run a job without limits unless `--no-limits` or the list's `limits: off` says so |
| `tools/pytest_tidy.py`, `systemd/pytest-tidy.service`, `.timer` | Delete the temporary folder of a pytest run whose process has ended without removing its lock | `pytest-tidy status\|pass [--root DIR]`; user timer runs pass on the host every five minutes, by `/usr/bin/python3` | pytest's folder names and `.lock` contents, `/proc`; Python's standard library | exit 1 and nothing deleted when it can't see every process, such as inside a sandbox; a folder it can't delete is named and the rest still go | delete a folder without a lock, or one whose lock names any running Python process of the same user |
| `systemd/builder-podman.container`, `.socket`, `.containers.conf`, `systemd/builder-podman-prune.service`, `.timer` | Give the Codex builders a Podman of their own, inside an unprivileged container that holds none of the laptop's files | the socket `~/.local/share/builder-podman/podman.sock`, used with `podman-remote --url`; a weekly timer clears up what is older than two days | the laptop's Podman and its Quadlet generator, systemd socket activation, the pinned `quay.io/podman/stable` image | a crash or a stop ends the containers in it, and the next connection starts it again; a container over the memory limit is ended and the rest carry on | mount a folder of the laptop, except its one settings file read-only; run privileged; be given the laptop's own Podman socket |
| `tools/gatherer.py` | Pull the gatherer's next row, number and cap read results, verify cited answers, and launch Pi with reads selected by the committed `agents/gatherer/reads.toml` | `take`, `cap`, `answer ID`, `fail ID`, `secret-check --path PATH`, `launch [--dry-run] -- PI COMMAND...`, run by `/usr/bin/python3` | the `rig` CLI, `git`, `bwrap`; Python's standard library | invalid read policy, a missing working folder or an unbound working folder refuses launch; `secret-check` refuses secret-named paths; `answer` refuses bad citations | read a denied folder, expose a secret-named file, claim a stuck-sweep row, or launch Pi outside `bwrap` |
| `tools/secret_text.py`, `agents/reader/secret-rules.toml` | Hold back keys, tokens and private keys in a text before a model gets it | `mask(texts)` from Python; `secret_text.py install [--archive FILE]`, run by `/usr/bin/python3` | Betterleaks 2.0.3, pinned by hash; Python's standard library | `mask` raises `Unchecked` when the scanner is missing, fails, takes over 10 seconds for one scan or gives an incomplete report, and returns `None` for a text over 32 MiB; `install` exits 1 with one line and leaves the installed program as it was | return a text the scanner didn't vouch for, print a held-back value, download anything outside `install`, install a program whose hash isn't the pinned one, or start the scanner with an option that contacts outside services |
| `tools/triage.py` | Turn a failed GitHub Actions run into the measured log, code and change page | `triage.py page OWNER/REPO RUN --checkout DIR [--attempt N]`; `added(reply, tree, page)` supplies requested files | Read-only `gh` run calls, `git` objects in the checkout, `secret_text.py`, Python's standard library | exit 1 with one stderr line and no page when the run, commit, log or secret check cannot provide a page; leave the checkout untouched | ask a model, fetch a commit, follow a tree link, read checkout files, print unchecked text, or leave a temporary tree behind |
| `tools/ask.py`, `agents/reader/workers.toml` | Answer a question from files: run one worker, or the default and then its fallback, and print the checked answer or `NOT ANSWERED` | `ask "question" [--in PATH]... [--worker NAME] [--stdin]`, `ask count`; a link at `~/.local/bin/ask` | `claude`, `kimi` or an OpenAI-compatible endpoint; `bwrap`, `git`, `openssl`, `reader_server.py`, `gatherer.py`, `secret_text.py`, `way_out.py`; Python's standard library | exit 1 with `NOT ANSWERED:` and the reason; exit 2 on bad arguments, settings or a `--in` path; a record that can't be written is a warning | give a worker a file, shell or web tool; give Kimi a network other than its way out; print an unchecked answer; send a question or piped text that holds a secret |
| `tools/reader_server.py` | All that a worker can reach: `search`, `read`, `files` and `answer` over the given roots, with every text checked for secrets and every citation checked against the file | a stdio MCP server, `reader_server.py CONFIG.json`, run inside `bwrap` with no network | `grep`, `find`, `gatherer.py`, `secret_text.py` | a refusal is the tool's answer, with the reason | write anywhere but its run's out folder; reach a path outside its roots or a secret-named file; give out a text the secret check didn't vouch for |
| `tools/way_out.py` | The one way out of Kimi's network: take a `CONNECT` to a host in its table, end the encryption, and pass on only the requests the table names | used by `ask.py`: an HTTPS proxy on a Unix socket, open for one run | `openssl`; Python's standard library | a refused request is a 4xx, a host that can't be reached is a 502; the last trouble is what `ask` names | pass on an unlisted host, method, path or header; connect to a host whose certificate doesn't check; write down anything that passes through |
| `agents/gatherer/pi/extensions/gatherer.ts` | Keep the gatherer on one row at a time inside Pi, and end every row with a checked answer or an honest failure | Pi 1.9.1 extension hooks (`input`, `context`, `tool_call`, `tool_result`, `tool_execution_end`, `agent_before_settle`, `agent_settled`, `session_before_compact`) and the `answer_row` tool | `gatherer.py`, started through one `node:child_process` runner with no shell | a context overflow, the tool limit or a fourth refused answer, refused by `gatherer.py` or by Pi's schema check, closes the row as `NOT ANSWERED:`; a provider error leaves it in progress and retries it once after 10 minutes | take a task from wake text, run two takes at once, let an earlier row's messages reach the model, or allow compaction |
| `autostart/rigs-up.desktop` | Run rigs-up at login in a Ghostty window | a desktop autostart entry, installed as a copy in `~/.config/autostart/` | the desktop's autostart, Ghostty (`-e`), `~/.local/bin/rigs-up` | if rigs-up fails, its window shows the failing step; if the entry is missing, nothing starts and `rigs-up` can be typed by hand | run anything but the installed `rigs-up` |
| `tools/context_sample.py` | Pass a status line's input through unchanged and, in an OpenRig seat, start OpenRig's context collector with a copy of it at most once a minute | a pipe stage in front of the `statusLine` command, installed as a copy at `~/.local/bin/context-sample` and run by `/usr/bin/python3 -I` | `rig claude-context-collector`, coreutils `timeout`; Python's standard library | a failure to collect is silent and leaves a stale sample in OpenRig; if the program is missing, the line's `cat` passes the input on | change or withhold the input, write to standard error, make the status line wait for the collector, or write a payload to disk |
| `tools/safe_rename.py` | Apply the rename a language server proposes completely, or change nothing: refuse protected files, apply a repeated edit once and undo a failed write | `safe_rename.py --checkout DIR --settings FILE [--settings FILE ...] --old NAME --new NAME`, with an LSP `WorkspaceEdit` on standard input; in place of the settings files, `--rules FILE` takes the rules already worked out; `serena_adapter.py` runs it that way through `serena_support.py`, and `serena_front.py` imports it to match and work out rules | `git`, whose ignore matcher decides what a deny rule matches; Python's standard library | exit 1 refused with nothing changed, 3 a write failed and every file is as it was, 4 a file couldn't be put back and is named with the path of its old content; exit 2 on bad arguments | change part of a rename, write outside the checkout, guess at a rule it can't read, or import Serena |
| `tools/serena_adapter.py` | Start Serena 2.1.0 with eleven parts replaced: a search by name that opens only files holding the name, one TypeScript server, a rename that goes through `safe_rename.py`, the clock that a rename's time limit is counted from, the tool call, to keep the asking agent's rules that come with it, the two lookup tools, which first open a file of every package that holds the name, the search for implementations, which asks once in each package that uses the name, TypeScript diagnostics, which wait for all three checks to answer, Python diagnostics, which ask Pyright so that a refusal isn't read as a clean file, and Serena's start on a checkout, whose failure is told to the agent and made again. The replaced tool call also puts an empty diagnostics answer into words. None of them gives an answer from a TypeScript server that has gone | `serena_adapter.py` with Serena's own arguments, run by Serena's own Python | Serena 2.1.0 as installed, `serena_support.py`, `serena_settings.py` | ends without starting Serena when another version is installed; with 70, having done nothing, when a call finds that its TypeScript server has gone, or that the agent has been told that Serena couldn't start; otherwise ends with Serena's exit code; a refused rename is the tool's answer and no file has changed | change Serena's installed files, write a renamed file itself, start another version of Serena, or be imported by a file that isn't GPL |
| `tools/serena_settings.py` | Work out what Serena is shown in place of a checkout's TypeScript settings files, so that it sees every file git lists, and which files to open so that TypeScript loads every package that holds a name | imported by `serena_front.py` and `serena_adapter.py` | Python's standard library only | none of its own: it decides from the facts it is given, and only looks on disk for where the settings files are | read a settings file, start a program or write anything |
| `tools/typescript_settings.cjs` | Say what TypeScript makes of a checkout's settings files, and which source each package name leads to | `node typescript_settings.cjs ROOT TYPESCRIPT`, with the files git lists on standard input, NUL-separated; JSON on standard output; `serena_front.py` runs it in a view that can't write | Node, TypeScript 5.9.3 | a settings file or `package.json` it can't read is left out; any other failure ends it with a non-zero code, and the front refuses the call with what it said | decide what Serena is shown, write a file or use the network |
| `tools/serena_room.py` | Limit how many Serenas run at once on the laptop, over every agent's front: the sizes of checkouts, the places, who waits for one and which idle Serena makes room | imported by `serena_front.py`, which decides when to take a place and give it back | locked files in `/run/user/<uid>/serena-front`; Python's standard library | a call that gets no place in 180 seconds is refused; a folder it can't use raises the system's error; a lock goes with the process that held it | start or stop a program |
| `tools/serena_support.py` | Find the files that hold a name, find the asking agent's deny rules, work out a whole rename, run `safe_rename.py` and word the answer | imported by `serena_adapter.py`, and by `serena_front.py`, which reads the rules outside Serena's view and sends them with each call | `git`, `/proc`, `safe_rename.py`; Python's standard library only | refuses the rename with one line that starts `nothing changed:` or carries the message of `git` or `safe_rename.py`; once files are written the answer starts with `Renamed` | import Serena, or read the rules of anyone but the asking agent |
| `tools/serena_front.py` | The MCP server a seat starts in place of Serena: ask which checkout each call means, start Serena for it in a private `bwrap` view where only a linked worktree can be written, show it wider copies of the checkout's TypeScript settings so that it sees the tests they leave out, take a place among the laptop's Serenas before starting one, stop one that is idle, give agents Serena's instructions, refuse diagnostics for a file that isn't code, and refuse renames in a main checkout | `serena_front.py`, started by the agent itself, speaking MCP on standard input and output. Agents start the installed copy, `~/.local/lib/serena-front/current/serena_front.py`, where `current` links to the folder of one version | `bwrap`, Serena 2.1.0 as installed, `uv`, `git`, `node`, `serena_settings.py`, `typescript_settings.cjs`, `serena_support.py`, `serena_room.py`, `safe_rename.py`; Python 3.12 or later and its standard library | a refused or failed call is the tool's answer, as an error, with the reason; a Serena that ends with 70 is started and asked once more; exit 0 when its input ends or a stop signal arrives, after a rename being made has finished | import the adapter or Serena, write to a checkout itself, or let Serena write anywhere but a linked worktree |
| `tools/helper.py`, `agents/helpers/web-reader.md` | Run one helper on one task: a short Claude session with no tools but its server's, and print the checked answer | `helper`, `helper web-reader "task"`; a link at `~/.local/bin/helper` | `claude`, `ask.py`, `secret_text.py`, `web_server.py`, the two research hooks when present; Python's standard library | exit 1 with the reason, 2 for a wrong or refused call, 3 when the time ran out; a log that can't be written is a warning | put the task anywhere it is read as a prompt; start on a task that holds a secret; leave a process behind |
| `tools/web_server.py` | All the web reader's session can reach: a fixed list of Firecrawl's tools, long results in parts, and an answer whose quotes are checked | a stdio MCP server, `web_server.py RUN` | Firecrawl's MCP server, `vault-run`; Python's standard library | a refused or failed call is the tool's answer, in plain words | pass on a tool that isn't listed; ask a scrape for anything but Markdown; let the key leave its memory; accept a quote that isn't on the page it names without saying so |
| `tools/seek.py`, `tools/seek/repositories.toml` | Find code or notes by meaning from Lumen's index as it is, and say which files in the index have changed since | `seek [--notes] "<question>"`, installed as a copy at `~/.local/lib/seek/` with a link `~/.local/bin/seek`, and the list at `~/.config/seek/repositories.toml` | Lumen's `stdio` server and its database under `~/.cache/lumen/`, Git, the search model on the workstation | one line on standard error that says to use grep, with exit 2 for a wrong call, 3 for a repository without an index and 4 for a failed search or an unreadable list | start or update an index, or write to Lumen's database; only `seek` and the index refresh read that database, and only to read |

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
- **Job tabs belong to the seats.** The step never creates or changes the shared tabs named `jobs`
  or `jobs N`, or the panes in them (Workflow upkeep decision 80), with one exception: the watch
  closes a job pane whose job is dead (OpenRig team decision 24). A seat's `job-pane` may create
  the next `Jobs N` tab and close that seat's own panes in these tabs, and no one else's.
- **Seats never get `HERDR_PANE_ID` or `HERDR_WORKSPACE_ID`.** With them, claude-config's
  herdr-name hook would rename every seat after its workspace.
- **Pinned tools.** Every dependency and CI action is pinned to an exact version or commit.
- **Operational tools use only the host's standard library.** The host has no Node, no Go and no
  extra Python packages, and a backup must run when other things are broken, so a tool here
  imports nothing outside Python's standard library.
- **Tests run as `python -m pytest` from the repository root.** No `pythonpath` setting and no
  `sys.path` edits in a conftest, because mutmut swaps in its own copy of `tools/` and either one
  makes every mutant look untested.
