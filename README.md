# workflow-engine

The OpenRig team files, the build workflow, and the tools that keep the teams running.

- `rigs/` holds one RigSpec per team: `hq` for Operator, `platform` and `workflow-engine` for the
  two programs, `tooling`, `operations` and `keepbreath-ing` for projects in no program, and
  `services` for the service owners (Workflow engine decision 49).
- `agents/` holds one folder per kind of agent (Work system decision 28): `operator`,
  `program-manager`, `project-manager`, `service-owner`, `builder` and `reviewer` for seats, and
  `investigator` and `specialist` for workers. Each has its role text and its own Claude settings
  file. The builder and reviewer are pod seats that queued work starts (Workflow engine decision 51). `agents/owner` is the old project owner kind, kept unchanged until every seat launched from
  it has been replaced, because a restored seat reads its spec from here. `agents/gatherer` is
  the gatherer, a helper seat that runs on Pi against the local model service (see below).
- `workflows/` holds OpenRig workflow specs. `build.yaml` takes one slice from its spec through
  build, publish as a draft pull request, review once CI has finished, release and a merge gate to
  the removal of its worktree and branch. `build-review-first.yaml` has the review before CI, in the
  order build, review, publish, merge gate and clean-up, for upstream work, a repository whose CI
  doesn't mutate the slice's code, and a public repository without secret scanning and push
  protection. Check one with `rig workflow validate <file>`.

Check a team file with `rig spec validate rigs/<team>.yaml`. How the pieces fit is in
[ARCHITECTURE.md](ARCHITECTURE.md).

## OpenRig version

OpenRig is pinned at 0.8.6 (Workflow engine decision 56, OpenRig team decision 23). Its database
changes between point releases, so an upgrade happens only on purpose: a weekly watch reports each
new release, and the upgrade waits for a yes given after one run of the build workflow and every
saved view have been checked on the new version.

## Creating a seat at first use

A team file lists every seat its team can have, but a seat is created only when work first
arrives for it (Workflow engine decision 49, 2026-12-01). Never bring a whole team file up with
`rig up rigs/<team>.yaml`: that starts every seat in it at once.

- In a team that has a seat running, create the seat with `rig expand <team> <fragment>`, where
  the fragment is that seat's pod block from the team file. It creates the seat and starts it.
- In a team with no seat running, or one that doesn't exist yet, run
  `rig import <one-pod spec> --materialize-only` (with `--target-rig <rig id>` for an existing
  team) and then `rig launch <team> <pod.member>` straight away. The one-pod spec is the team
  file with only that seat's pod.
- When the seat's work is done, stop it with `rig seat stop <address>`. A restore brings a stopped
  seat back, but after a reboot rigs-up stops it again at once (OpenRig team decision 21), and
  `rig launch` starts it again for its next work.

A recorded seat that has never started is the one thing to avoid. A restore, `rig start --last`
after a reboot included, starts every recorded seat, even one stopped on purpose, and OpenRig
0.7.19 can't mark a never-started seat to stay down.

## Database backup

The systemd user timer runs an online backup of OpenRig's database every hour. It checks and compresses each copy, stores it in `~/.openrig/backups/db/`, and keeps copies for 48 hours. A new copy is synced to the disk before it gets its final name, and the folder is synced before old copies are deleted; if either sync fails, the run fails and no old copy is deleted.

After the change has been merged, install a copy from the merged checkout on the host:

```bash
install -D -m 0644 tools/openrig_backup.py ~/.local/lib/openrig-backup/openrig_backup.py
install -D -m 0644 -t ~/.config/systemd/user/ systemd/openrig-backup.service systemd/openrig-backup.timer
systemctl --user daemon-reload
systemctl --user enable --now openrig-backup.timer
```

To restore a chosen copy, stop the daemon with `rig daemon stop`. Decompress the copy over the database with `xz -dc ~/.openrig/backups/db/<copy> > ~/.openrig/openrig.sqlite`. Remove `~/.openrig/openrig.sqlite-wal` and `~/.openrig/openrig.sqlite-shm`. Replay any queue erasure made after the copy's time as OpenRig's queue-erasure guide says. Start OpenRig the usual way with `rig start` from a fresh terminal (OpenRig team decision 10). Afterwards, check that the kernel's advisor seat is still stopped (decision 11).

## Starting everything after a reboot

Type `rigs-up` in a Ghostty window on the host or in dev. It brings every OpenRig team back and then opens herdr. If herdr is already running, rigs-up leaves it as it is. Unlocking the vault with `vu` is a separate step. The vault reference note `openrig-restart` has the manual fallback.

A Codex seat whose hooks are new or changed stops at a "Hooks need review" screen until a person
has read them. When every seat still down is a Codex seat at that screen, rigs-up asks Codex which
hooks are unreviewed. If there are any, it stops waiting, names each hook and each waiting seat,
tells Operator the same and opens herdr. It never trusts a hook itself. Review the hooks on each
named seat's screen. When no review screen is left, run the commands rigs-up printed, which for
each seat are `rig seat continue <seat> || rig seat clear-attention <seat>`. The first clears a
new seat, and the second clears one resumed after a reboot, which the first refuses. Hooks kept in
a seat's own project folder aren't asked about, so a seat held only by those still fails at the
deadline.

On the host, rigs-up starts the dev container only through `dev-container.service`, tries the unit once more if it fails, and stops with a message instead of entering the container if it fails twice. The autostart window stays open after rigs-up ends, so press a key to close it.

After the change has been merged, install a copy from the merged checkout:

```bash
install -D -m 0755 tools/rigs_up.py ~/.local/bin/rigs-up
```

At login, the desktop runs rigs-up by itself through an autostart entry. It opens a Ghostty window that brings every team back and ends on herdr, the same as typing `rigs-up`. Install a copy of the entry from the merged checkout:

```bash
install -D -m 0644 autostart/rigs-up.desktop ~/.config/autostart/rigs-up.desktop
```

## Keeping seat tiles current

`rig-tiles reconcile` makes one pass over running OpenRig seats and their herdr tiles.
`rig-tiles status` reports layout problems without changing panes. The user service runs
`rig-tiles watch`, which also reacts to seat and pane events and polls every 60 seconds.
It never types into a pane unless an idle shell has its foreground.
It renews an agent's session report each time a new agent process starts in the tile, and
it reports a tile that is running a different agent from the one its seat expects.
In a Jobs tab, `rig-tiles watch` closes a job pane whose job is dead: at once when herdr couldn't
restore the pane, and after five minutes when its shell has sat idle the whole time. A job pane is
one labelled `<seat>: <item> <job>`. The last pane of a workspace stays and is reported, because
herdr would close the workspace with it. `reconcile` and `status` never close a pane, and nothing
else in Jobs tabs changes: they are job-pane's.
A pod's own herdr workspace is declared in `rigs/herdr-workspaces.toml`, and rig-tiles moves that
pod's tiles there. After this change is merged, install the copies from the merged checkout on the
host:

```bash
install -D -m 0755 tools/rig_tiles.py ~/.local/bin/rig-tiles
install -D -m 0644 systemd/dev-container.service ~/.config/systemd/user/dev-container.service
install -D -m 0644 systemd/rig-tiles.service ~/.config/systemd/user/rig-tiles.service
install -D -m 0644 rigs/herdr-workspaces.toml ~/.config/rig-tiles/workspaces.toml
systemctl --user daemon-reload
systemctl --user enable dev-container.service
systemctl --user enable --now rig-tiles.service
```

Installing `dev-container.service` over a running container changes nothing until
the unit next starts, which is at the next boot, and restarting the unit stops the
container and every seat in it.

`dev-container.service` is active only while the dev container runs, so
`systemctl --user status dev-container.service` shows the container's real state.
Stop the container with `systemctl --user stop dev-container.service`. If the
container stops any other way, the unit goes inactive, and the next unit that
needs the container starts it again through `dev-container.service`.

## Converging merged team seats

`rig-converge plan` fetches `origin/main` and reports missing seats and other differences.
`rig-converge apply` adds missing seats only in pods that already have a running seat.
It applies the declared auto permission posture to a new Claude seat and checks its
launched process. A seat added by the command has a pending marker until that check
passes, and a later run repairs a Claude seat that still has its marker and runs on its
declared runtime. All other existing seats, stopped pods, and undeployed pods are
reported without changing them. A report-only difference does not make the command fail.

It also reports a running seat whose permissions differ from its team file. It checks each seat on
the runtime it is on now, and prints one line for each difference with the commands that repair it:

- **Mode.** A Claude seat must be in auto mode when its member's `permission_policy` is
  `builtin:auto`, or when it has none and the rig's is. A member with another policy isn't checked.
- **Deny rules.** A Claude seat must have every rule in its member's `claude_permissions.deny`. A
  member declared as Codex has no such list, so while it runs on Claude it must have every rule in
  `rigs/claude-rules/builder.json`, read from `origin/main`. Extra rules aren't reported.

These lines are only a report. The tool never changes the mode or the rules of a seat it didn't
add. Changing `rigs/claude-rules/builder.json` is a permission change, because it is the one list
for every builder on Claude, so its pull request says so. A merge doesn't record the list on any
seat; that is done for each seat with `rig seat set-permissions`, as the printed line shows.

After this change is merged, install copies from the merged checkout on the host:

```bash
install -D -m 0755 tools/rig_converge.py ~/.local/bin/rig-converge
install -D -m 0644 systemd/dev-container.service ~/.config/systemd/user/dev-container.service
install -D -m 0644 -t ~/.config/systemd/user/ systemd/rig-converge.service systemd/rig-converge.timer
systemctl --user daemon-reload
systemctl --user enable dev-container.service
systemctl --user enable --now rig-converge.timer
```

`rig-converge plan` is the status view. The run log is at
`~/.openrig/logs/rig-converge.log`; pending markers are at
`~/.openrig/state/rig-converge/pending/`.

## Following Codex's usage limit

`codex-limits status` reads Codex's rollout records and shows which running seats a
pass would move. `codex-limits pass` makes one pass. While Codex is limited it moves
eligible Codex seats on every rig to Claude; after the limit ends, it moves idle seats
with no assigned work back when a team file declares Codex or switch history shows their
latest finished move was from Codex to Claude. `--rig NAME` limits either action to a rig
and can be repeated. Abandoned switches back off from 5 minutes up to 6 hours. `status`
shows whether Codex's switch-model menu reminder is hidden; `pass` warns when it is shown.
The tool leaves stopped seats alone and records switches on a claimed row, or informs
the pod owner when there is no row.
`--claude-model ID` and `--claude-effort LEVEL` set the Claude tier for a move to
Claude; the timer supplies both values in `systemd/codex-limits.service`.

Each `rig` command the tool runs has 180 seconds. One that gives no answer is ended and
counts as failed, and its message says that it may have worked all the same. A move that
ends this way is noted on the seat's claimed row, if it has one, and the pass goes on to the
next seat.

After this change is merged, install copies from the merged checkout on the host:

```bash
install -D -m 0755 tools/codex_limits.py ~/.local/bin/codex-limits
install -D -m 0644 systemd/dev-container.service ~/.config/systemd/user/dev-container.service
install -D -m 0644 -t ~/.config/systemd/user/ systemd/codex-limits.service systemd/codex-limits.timer
systemctl --user daemon-reload
systemctl --user enable dev-container.service
systemctl --user enable --now codex-limits.timer
```

To undo the timer, on the host run:

```bash
systemctl --user disable --now codex-limits.timer
rm ~/.local/bin/codex-limits ~/.config/systemd/user/codex-limits.service ~/.config/systemd/user/codex-limits.timer
systemctl --user daemon-reload
```

## Stopping idle seats

An agent seat that sits at its prompt with no work still costs memory and CPU on the
laptop. `idle-stop` stops such seats and starts them again when work arrives, so a team
can stay declared without every seat running. `idle-stop status` shows what a pass would
do and changes nothing. `idle-stop pass` makes one pass over every rig the daemon knows;
`--rig NAME` limits it to a rig and can be repeated.

It follows two rules.

- **Stop.** A Claude, Codex or Pi seat is stopped when it has been idle at its prompt for
  30 minutes (`--idle-minutes`), has no queue rows that need it now, isn't asking for
  input, has no background work, can resume its conversation, and isn't in the middle of a
  runtime switch. A row needs the seat now when it is pending or in progress. A parked
  row doesn't keep the seat running, unless its wake timer has already fired and OpenRig
  couldn't deliver the reminder. Idle time counts from the seat's last activity event, or
  from its start when that is later. Just before each stop the tool reads the seat again
  and leaves it alone if it no longer qualifies. A pass stops at most 5 seats
  (`--max-stops`), the longest idle first. The stop is recorded with a reason starting
  `idle-stop:`.
- **Wake.** A seat that this tool stopped is started again with `rig launch`, which
  resumes its own conversation, when work needs it. There are three causes: a new row
  arrives, a parked row unparks because its blocker closed or its question was answered,
  or a parked row's wake timer fires while the seat is stopped. For the first two the seat
  is told to check its queue. For a timer, the seat is told which row's timer fired:
  OpenRig keeps retrying that reminder and delivers it within about 5 minutes of the
  wake. A seat with only parked rows and no fired timer stays stopped. A seat stopped by
  anyone else, or for any other reason, is never woken. A seat this tool stopped is still
  woken after a reboot. `rigs-up` stops such a seat again when it restores the rigs, so
  the tool looks past the stops `rigs-up` records there to the stop before them. A seat
  stopped by hand stays down. A wake that fails is tried once more at the end of the
  pass, 20 seconds after the failure at the earliest. The tool reads the seat first: one
  that runs by now isn't launched again and only gets the message. One that runs but
  whose start ended as `attention_required` or `failed` gets no message, and the row
  goes to Operator at once with the first error. A seat that somebody else has stopped
  since is left alone, with a line in the journal. When the second try fails too, the
  tool raises one row for Operator naming the seat, both failed commands with their
  errors and the cause of the wake. When the seat can't be read, the pass ends with
  exit 1 and writes no row. The next pass tries again.

A Pi seat with parked rows is never stopped. Pi can take its reminders on the queue
instead of in its pane, so a timer that fires at a stopped Pi seat might never show up as
a failed delivery, and nothing would wake the seat.

The rigs `hq` and `kernel` are protected: their seats are never stopped. `--protect-rig`
and `--protect-seat` set the protected set, and the service passes it explicitly. Waking
ignores protection, because a protected seat is never stopped by the tool.

One race is left open on purpose. A row can arrive between the last check and the stop.
The next pass then sees a stopped seat holding work and wakes it, so the row waits at most
one pass, about a minute.

Each `rig` command the tool runs has 180 seconds, so one that hangs can't stop the passes
for good. A command that gives no answer is ended and counts as failed, and its message says
that it may have worked all the same. A stop that ends this way is reported and the pass goes
on. A wake raises the row for Operator.

OpenRig's own reaper (`policies.seat_scale.enabled`) is turned off when this is installed,
so the two never stop seats together. Installing this and that settings change both wait
for a yes after the merge. Then, from the merged checkout on the host:

```bash
ln -sf "$PWD/tools/idle_stop.py" ~/.local/bin/idle-stop
install -D -m 0644 systemd/dev-container.service ~/.config/systemd/user/dev-container.service
install -D -m 0644 -t ~/.config/systemd/user/ systemd/idle-stop.service systemd/idle-stop.timer
systemctl --user daemon-reload
systemctl --user enable dev-container.service
systemctl --user enable --now idle-stop.timer
```

To undo it, on the host run:

```bash
systemctl --user disable --now idle-stop.timer
rm ~/.local/bin/idle-stop ~/.config/systemd/user/idle-stop.service ~/.config/systemd/user/idle-stop.timer
systemctl --user daemon-reload
```

Seats it stopped stay stopped after the undo. Start one with
`rig launch <rig> <logical id>`.

## Handing full seats over

Automatic compaction is off, so a Claude session that fills its context window would have
nowhere to go. `seat-handover` ends it well before that: at 600,000 tokens the seat is told
to write a recap, and once it has ended its turn a pass starts a fresh session in the same
seat, which reads the recap and carries on.

It has two halves. `seat-handover notice` is a Claude hook. After a tool call that takes the
session over the limit it gives the notice once, and it holds a turn that tries to end
without a recap once. `seat-handover pass` runs from a user timer outside every seat. It
replaces a marked seat only when the seat is idle at its prompt and asks for no input, its
session file says nothing is still running, its turn has ended with a recap written since
the notice, no message came after that turn, and its input box is empty or holds only a
suggestion. Anything it can't read counts against the handover, and it prints
`left <seat>: <reason>`. After the handover it types one line to the successor telling it to
carry on. A handover that fails is recovered, up to four times. A seat that has waited 30
minutes, or that the tool has given up on, is reported to Operator with one queue row.
`seat-handover pass --dry-run` says what a pass would do and changes nothing.
A running background task delays the replacement, so the notice asks the seat to stop one that
only waits or can safely be started again, and to say in the recap how to start it.

A seat is never replaced twice within 60 minutes, and is told to stop only when a replacement
will follow. Before the notice, the hook asks two questions: is `seat-handover.timer` running,
and was this seat replaced in the last 60 minutes? Only "running" and "no" give the notice. A
seat told to stop is let go at the end of a turn if the timer has stopped since. A seat that
fills again inside the 60 minutes carries on, and nothing else stops it before its context is
full. Operator gets one row about it. A notice more than 60 minutes old replaces nothing: the
pass tells the seat to carry on and removes its marker.

Installing it waits for a yes after the merge. Then, from the merged checkout on the host:

```bash
install -D -m 0755 tools/seat_handover.py ~/.local/bin/seat-handover
install -D -m 0644 systemd/dev-container.service ~/.config/systemd/user/dev-container.service
install -D -m 0644 -t ~/.config/systemd/user/ systemd/seat-handover.service systemd/seat-handover.timer
systemctl --user daemon-reload
systemctl --user enable dev-container.service
systemctl --user enable --now seat-handover.timer
```

The hook lines belong in `claude-config`. Add this command as a `PostToolUse` hook for every
tool and as a `Stop` hook, each with a 10 second limit:

```bash
sh -c '[ -x ~/.local/bin/seat-handover ] && ~/.local/bin/seat-handover notice || true'
```

Keep the `sh -c '…'` around it. The setup in `claude-config` quotes each word of a hook command
again, so a bare `&&` reaches `[` as text, and the hook fails with exit code 2 on every call.

Stopping the timer is enough to switch all of it off. To undo it, stop the timer first. From
then on no seat is told to stop, and a seat told earlier is let go when its turn ends:

```bash
systemctl --user disable --now seat-handover.timer
seat-handover pass --dry-run
```

The dry run names each seat that had already ended its turn. Send each of those a line with
`rig send`, telling it to carry on. Then remove the two hook lines from `claude-config` and from
`~/.claude/settings.json`. Setup leaves a line in the live settings after it is gone from
`claude-config`. Remove the units and the copy last, because a told seat would be left idle if
the hook lines or the copy went first:

```bash
rm ~/.local/bin/seat-handover ~/.config/systemd/user/seat-handover.service ~/.config/systemd/user/seat-handover.timer
systemctl --user daemon-reload
```

## Reading a seat's start brief

A fresh seat used to read its whole project note, its charter, all its rows and several
buildlogs before it did anything. `start-brief` prints an index of them in at most 12,000
characters, so the seat reads in full only what its next step rests on:

| Part | What it lists |
|---|---|
| `next-step` | the next step in the seat's recap, and how old the recap is |
| `rows` | the seat's open queue rows, ready ones first |
| `cited` | each decision those rows name by number, with its title |
| `project`, `standing` | "What it is", and "Where it stands" or "Roadmap", from the project note |
| `next-items` | the open items under every heading that starts with "Next" |
| `charter` | the program charter's path and number of decisions |
| `decisions` | the project note's decisions, newest first, with a mark on each one that was superseded, withdrawn, replaced or amended |
| `buildlogs` | the latest entry of each of the project's logs |
| `slices` | the seat's builds that are active, waiting or failed, and the slice folders they and the rows name |

It is an index, not the record. A decision's title can hide a rule, and a build that is stuck
still shows as active. The first lines name every part that was cut or couldn't be read, and
such a part says so itself, so an empty part that says `None.` means its source answered.

```bash
start-brief                                    # the seat it runs in
start-brief --seat <address>                   # another seat
start-brief --part decisions                   # one part, whole
start-brief --part charter                     # the charter's decision titles
```

It only reads. It exits 1, with one line saying what to read instead, when `rig whoami` can't
say which seat it is, and 2 for wrong arguments.

Installing it waits for a yes after the merge. From the merged checkout:

```bash
install -D -m 0755 tools/start_brief.py ~/.local/bin/start-brief
```

The role files name the command, so they change in a pull request of their own, after the copy is
installed. To undo it, revert that change first, then `rm ~/.local/bin/start-brief`.

## Finding code and notes by meaning

`seek "<what it does, in plain words>"` finds code when you know what it does and not what it is
called. It works from any folder of a repository, and several words without quotes are one
question. In a worktree it searches the main checkout's index. `seek --notes "<question>"` searches
the notes from any folder. `--notes` has to come first.

It prints at most five files with at most two places in each, as `path:start-end  name`, with paths
from the top of the checkout and no code. It asks Lumen to answer from the index as it is, so it
never starts or updates one and needs no wait. The last line gives the date of the index and says
that files added since aren't in it. It also counts the files in the index whose content differs in
the checkout you are in, or that aren't there, and a result in one of them is marked
`(changed since the index)` or `(not in this checkout)`.

When it can't answer it says why in one line on standard error. Use grep then.

| Exit code | What happened |
|---|---|
| 0 | It answered, also when nothing was close enough |
| 2 | A wrong call: no question, outside a repository, or `--notes` with no notes on the list |
| 3 | The repository has no index yet |
| 4 | The search failed, took over 25 seconds or brought an answer that `seek` doesn't know, or its list can't be read |

### What the list says

`~/.config/seek/repositories.toml` says what is special about a repository. The repository's copy is
`tools/seek/repositories.toml`. `notes = true` marks a repository of prose: the search model gets
its instruction in front of the question, and `--notes` searches the first such repository on the
list. `holds` is said after the date, for an index that doesn't cover the whole repository. A
repository that isn't on the list, or no list at all, is no error.

### Installing seek

`seek` needs Lumen on `PATH`. From the merged checkout:

```
install -D -m 0755 tools/seek.py ~/.local/lib/seek/seek.py
ln -sfn ../lib/seek/seek.py ~/.local/bin/seek
install -D -m 0644 tools/seek/repositories.toml ~/.config/seek/repositories.toml
```

## Running a job in a pane

A seat runs each job with one line, `job-pane run <item> <job> <log> -- <command>`, from its own
session. It opens a labelled pane in the team's jobs tab, runs the command there, waits for it to
end and exits with the command's exit code; the log keeps the whole output. The pane closes itself
when the job ends, even if nothing is waiting for it any more. If the log can't take the end line,
the pane stays, and `run` or `job-pane close` closes it.
`job-pane start` returns at once with a handle for `job-pane wait`, and needs no `close`. A plain job
acts as the seat that started it, so tools such as `rig whoami` work in it, and a job run with
`--agent` doesn't.

### Where a job may write

A job runs inside `bwrap`. It can read everything, and it can write only in the folders listed in
`~/.config/openrig-seats/write-folders`, in `/tmp`, in `/dev` and through the user's sockets in
`/run/user/<uid>`. The repository's copy of the list is `rigs/write-folders`. Each line is a full
path or one that starts with `~/`. A line that starts with `!` names a file that stays read-only
inside a listed folder. The list is one for all seats, so a job can write in another seat's
worktree.

`--write FOLDER` adds a folder for one job and may be given again. `--no-limits "reason"` runs the
job without any limit. Each such job says so at the end of its pane's label and in
`~/.openrig/state/job-limits/`. If the list is missing or wrong, or `bwrap` can't set it up, no
pane opens, and the message gives the reason. A job's first word has to be a program, so write
`-- env FOO=1 command`.

The limits protect against mistakes. Three ways out stay open on purpose: systemd, a command on
the host through `distrobox-host-exec` (which Podman jobs need), and another pane through herdr.

Limits of the protection:

- A `!` file is protected until something outside the job replaces it. `setup.py` and Claude Code
  save by a rename, and a job that is already running can then write the new file.
- A `!` path that doesn't exist can be created by a job, and a `!` path that is a link can itself
  be replaced.
- New entries in `~/.ssh/known_hosts` aren't saved.
- Codex's own settings in `~/.codex` are writable, because Codex saves there itself.
- A child that a job leaves in the background outlives it, and keeps the job's limits.
- Where AppArmor confines `bwrap`, as on GitHub's Ubuntu runner, a job can outlive its pane's shell, and
  a job can't start a `bwrap` of its own.
- `sudo` doesn't work inside `bwrap`, and installing into `~/.local` needs `--no-limits`.

### Installing job-pane

To install it, or to change the installed copy:

1. Put the list in place with `limits: off` as its first line. Write it beside its place and
   rename it, so that no job reads half of it.
2. Install `job-pane` from the merged checkout with
   `install -D -m 0755 tools/job_pane.py ~/.local/bin/job-pane`, and compare the two. An old copy runs
   everything without limits and says nothing.
3. Start one job with `--write` or `--no-limits` and one with neither. The second pane's label
   ends with `[limits off]`.
4. Put the repository's list in place without the first line, again by a rename.
5. To back out, put `limits: off` at the top again.

## Clearing up after killed test runs

pytest keeps each run's temporary files in a numbered folder under `/tmp/pytest-of-<user>`, with a
`.lock` file that holds the run's process id. A run that is killed never removes its lock, and
pytest then leaves the folder alone for three days. On a busy day that is enough to use up every file
`/tmp` can hold.

`pytest-tidy pass` deletes a locked folder once the process that locked it has ended. A user timer
on the host runs it every five minutes, so it doesn't matter who started the tests or how they
were stopped. Folders without a lock are left to pytest. `pytest-tidy status` lists what a pass
would delete and changes nothing. Neither does anything inside a sandbox, because a sandbox can't
see which processes are running outside it.

To look at what a killed run left, stop the timer first, or give the run its own folder with
`--basetemp`, which this never touches.

Installing it waits for a yes after the merge. Then, from the merged checkout on the host:

```bash
install -D -m 0755 tools/pytest_tidy.py ~/.local/bin/pytest-tidy
~/.local/bin/pytest-tidy status
install -D -m 0644 -t ~/.config/systemd/user/ systemd/pytest-tidy.service systemd/pytest-tidy.timer
systemctl --user daemon-reload
systemctl --user enable --now pytest-tidy.timer
```

To undo it:

```bash
systemctl --user disable --now pytest-tidy.timer
rm ~/.local/bin/pytest-tidy ~/.config/systemd/user/pytest-tidy.service ~/.config/systemd/user/pytest-tidy.timer
systemctl --user daemon-reload
```

## A separate Podman for the builders

A Codex builder's sandbox closes the laptop's own Podman socket, because anything that can use that
socket can mount any folder into a container. The builders get a second Podman instead. It runs
inside an unprivileged container, `builder-podman`, that holds none of the laptop's files, so a
folder that a build asks to mount is looked up in there and not on the laptop.

The first connection to `~/.local/share/builder-podman/podman.sock` starts it. If it stops or
crashes, the next connection starts it again. In a builder's shell:

```bash
export XDG_RUNTIME_DIR=$(mktemp -d)
podman-remote --url unix://$HOME/.local/share/builder-podman/podman.sock run --rm docker.io/library/alpine:3 true
```

`podman-remote` needs a runtime folder that it can write, and the usual one is closed in the sandbox.

What to know before using it:

- Building an image, running containers, publishing a port on 127.0.0.1 and pushing to a registry
  there work. `--privileged` is refused, and so are the laptop's devices.
- `--volume` with a folder of the laptop fails, because that folder doesn't exist in there. Use
  `podman-remote cp`, a build context or a named volume.
- All builders share the engine and its limits: 4 GB of memory, four processors and 2,048 processes
  for everything together. Any builder can read, change and remove another's images, containers and
  volumes, so put no secret in there. Give what you make names of your own, and remove only that.
- A timer removes stopped containers, unused images and unused volumes older than two days, once a
  week. An image counts from the day it was built, so a base image is downloaded again after that.
  Nothing caps the disk space in between.

Installing it waits for a yes after the merge. Then, from the merged checkout on the host:

```bash
install -D -m 0644 systemd/builder-podman.containers.conf ~/.config/builder-podman/containers.conf
install -D -m 0644 -t ~/.config/containers/systemd/ systemd/builder-podman.container
install -D -m 0644 -t ~/.config/systemd/user/ systemd/builder-podman.socket systemd/builder-podman-prune.service systemd/builder-podman-prune.timer
systemctl --user daemon-reload
systemctl --user enable --now builder-podman.socket builder-podman-prune.timer
```

To undo it, which also deletes the builders' images and containers:

```bash
systemctl --user disable --now builder-podman.socket builder-podman-prune.timer
systemctl --user stop builder-podman.service
rm ~/.config/containers/systemd/builder-podman.container ~/.config/systemd/user/builder-podman.socket
rm ~/.config/systemd/user/builder-podman-prune.service ~/.config/systemd/user/builder-podman-prune.timer
rm -r ~/.config/builder-podman ~/.local/share/builder-podman
systemctl --user daemon-reload
podman volume rm builder-podman
```

## Sampling each seat's context size

`tools/context_sample.py` sends each OpenRig Claude seat's context size to OpenRig about once a
minute. OpenRig normally does this with its own status line command, and it leaves a custom status
line alone, so this program goes in front of the custom one as a pipe stage. It passes its input
through unchanged, so the status line looks the same. In an OpenRig seat it then starts `rig
claude-context-collector` in the background with the same input, at most once per seat every 60
seconds and for no longer than 35 seconds, and exits without waiting for it. Outside a seat it
starts nothing. A failure to collect is silent and shows up in OpenRig as a stale sample.

Install the copy first:

```sh
install -D -m 0755 tools/context_sample.py ~/.local/bin/context-sample
```

Then put this stage in front of the `statusLine` command in `~/.claude/settings.json`, leaving the
existing command unchanged after the pipe. Use the full path to the installed copy:

```sh
{ [ -r /home/you/.local/bin/context-sample ] && /usr/bin/python3 -I /home/you/.local/bin/context-sample || cat; } | <the existing command>
```

Install before changing the line: if the program is missing the status line still shows, through
`cat`, but nothing is collected. To undo it, restore the old line first, then remove
`~/.local/bin/context-sample`.

## Applying a rename safely

A language server can work out every place a rename has to change. `tools/safe_rename.py` takes
that proposal (an LSP `WorkspaceEdit`, as JSON on standard input) and applies all of it or none of
it. It checks every file and every place before it writes anything, applies an edit the server sent
twice only once, and puts the files back if a write fails. `tools/serena_adapter.py`, described below, calls it.

```sh
python3 tools/safe_rename.py --checkout ~/code/app --settings ~/.claude/settings.json \
  --old addTwo --new sum < proposal.json
```

`--checkout` is the only folder it may write in. Give `--settings` once for each Claude Code
settings file whose deny rules apply: a file that a `Read`, `Edit` or `Write` rule names is never
written. A rule it can't read refuses the rename. It needs `git`, whose ignore matcher decides what
a rule matches.

| Exit | Meaning |
|---|---|
| 0 | Every place in the proposal is changed. It prints the files, the number of places and the number of repeats as one line of JSON. |
| 1 | Refused, and nothing was changed. |
| 2 | Wrong arguments. |
| 3 | Something failed, and every file is as it was. |
| 4 | Something failed and some files couldn't be put back. Each is named, with the path of its old content. |

Every failure prints one line on standard error. Exit 0 means the proposal was applied, not that
the proposal was complete: a place the language server left out can't be seen from here.

## Starting Serena with safe renames

`tools/serena_front.py` is the MCP server that a seat starts in place of Serena. It starts Serena
2.1.0 changed for TypeScript work: a lookup by name opens only the files that hold the name, one
TypeScript server runs, and a rename goes through `tools/safe_rename.py` or is refused. Serena's
installed files stay as they are.

The agent that will use it has to be the process that starts it, because the deny rules are read from
that process. The agent may be working in any folder:

```sh
python3 -I tools/serena_front.py
```

It needs Python 3.12 or later, `bwrap`, Node, and Serena 2.1.0 installed by `uv`. TypeScript needs
`/usr/bin/node`. The dev container has it and the laptop's host doesn't, so the sessions that use the
program run in the dev container.

### Installing it and connecting agents

Agents start an installed copy, never the checkout, so that a branch or an edit there changes no
session. Run this from a checkout of `main`:

```sh
git diff --quiet HEAD -- tools && version=$(git rev-parse --short HEAD) && cd tools &&
install -D -m 0644 -t ~/.local/lib/serena-front/$version safe_rename.py serena_*.py serena_adapter.LICENSE typescript_settings.cjs &&
ln -sfnT $version ~/.local/lib/serena-front/new && mv -T ~/.local/lib/serena-front/new ~/.local/lib/serena-front/current
```

The first command stops the install when the checkout has uncommitted edits, because a version's
folder has to hold what its commit holds. Each version has its own folder, and the link `current`
names the newest. A session keeps the files it was started from after the link has moved.
`-sfnT` replaces a `new` link that an interrupted install left behind.

Claude Code's entry is in the user part of `~/.claude.json`:

```json
"serena": {"type": "stdio", "command": "/usr/bin/python3", "args": ["-I", "/home/you/.local/lib/serena-front/current/serena_front.py"], "alwaysLoad": false}
```

Codex's entry is in `~/.codex/config.toml`, where `enabled_tools` stays as it is:

```toml
[mcp_servers.serena]
command = "/usr/bin/python3"
args = ["-I", "/home/you/.local/lib/serena-front/current/serena_front.py"]
startup_timeout_sec = 60
tool_timeout_sec = 600
```

600 seconds covers 60 for reading the settings files, 180 for a place and 240 for Serena, with two
minutes to spare for starting it.

To take the program out again, put the earlier `serena` entry back in each file and restart the
sessions. An old version's folder can go once every session has restarted, for example after a
reboot.

The instructions that agents get about Serena now come from the program, not from Serena's
`system_prompt.yml`. The program also gives Serena a limit of 35,000 characters for an answer and
240 seconds for TypeScript to load, and sends each answer once.

Every tool takes `checkout`, the full path of the checkout the call is about. In a build, that is the
build's worktree. It has to be the top of a git checkout, and paths in the call are given from there.
Each checkout gets its own Serena, which sees only that checkout, git's shared folder, and what
Serena needs to run. It has no network. It can write to the checkout only if that is a linked
worktree, so a main checkout can be read and not renamed in.

A TypeScript or JavaScript package's settings often name only its sources. So that lookups and
renames reach its tests and the other packages that use its code, Serena is shown wider copies of
the `tsconfig.json` and `jsconfig.json` files in its own view. The checkout isn't written. The copies
leave out what git ignores, the build folder and `node_modules`, and lead each workspace package's
name to its source. Settings kept under another file name, such as a `tsconfig.app.json`, aren't
widened.

The cases that run the real TypeScript are skipped without it. Run them with:

```sh
npm ci
TYPESCRIPT=$PWD/node_modules/typescript python -m pytest tests/test_typescript_settings.py
```

CI runs them in the `pi-extension` job.

The front starts `tools/serena_adapter.py` itself. The adapter loads and changes Serena's code, so
that one file is under the GPL, version 3 or later (`tools/serena_adapter.LICENSE`).

A rename answers `Renamed X to Y: N places in M files.` and then lists the lines that still hold the
old name, as `file:line` without their text. Code that uses the symbol through built files isn't
renamed, so check each one.

### When a call is refused

A refused call is answered as an error that says why, and no file has changed (the one exception is
exit 4 above, which names the files it couldn't put back).

Every call, lookups included, is refused when:

- `checkout` isn't a full path to the top of a git checkout.
- The checkout has no TypeScript, JavaScript or Python file.
- A `Read` rule covers the whole checkout or git's shared folder.
- The program that started the front isn't Claude Code or Codex, its process can't be read, it has no
  home folder, or its rules can't be read.
- `bwrap` or Serena isn't installed, or Serena stops during the call. The next call starts it again.
- Every place for a Serena stays in use for 180 seconds, or the folder of the places can't be read
  or written. See "Limits" below.
- Reading the checkout's TypeScript settings takes over 60 seconds, or fails. The answer says why,
  and the next call tries again.
- TypeScript stops during the call, most likely because it ran out of memory. Its answer isn't given,
  because Serena would go on to say that names don't exist. The next call starts it again. A rename
  that had already written its files still answers that it did.
- Serena couldn't start on the checkout, for example because a folder disappeared while it read it.
  The answer says `Serena couldn't start on this checkout, so nothing was looked up or changed. The
  next call starts it again. It said:` followed by Serena's reason. When Serena couldn't read the
  ignore files, it also names the two usual causes.

A rename is also refused when:

- The checkout is a main checkout, or a submodule.
- More than 300 code files hold the name, or one of them can't be read or isn't UTF-8.
- The language server gives no change for the name.
- A file is edited while the rename is worked out.
- Less than 30 seconds of Serena's time limit are left.
- The session is ending.
- `git` fails, or `safe_rename.py` refuses: for a file a deny rule names, or for a rule it can't read.

### Diagnostics

`get_diagnostics_for_file` checks TypeScript, JavaScript and Python files. Its description says so,
and that a call fails with the reason when a file couldn't be checked.

- A call for any other file is refused with `<file> wasn't checked: Serena checks only TypeScript,
  JavaScript and Python files`.
- The call fails when TypeScript refuses one of its syntactic, semantic and suggestion checks, runs
  out of time or returns no findings list, and when Pyright does any of these. The answer says
  `TypeScript didn't check <file>, so it may have errors:` or `Pyright didn't check <file>, so it may
  have errors:`, followed by the reason.
- An answer with nothing found says who checked. For TypeScript and JavaScript it is `TypeScript
  checked <file> under its package's settings and found no errors.`, and for JavaScript it adds that
  only syntax errors are looked for unless those settings turn on `checkJs`. For Python it is
  `Pyright reported no errors for <file>. It reports none either for a file that the project's
  settings ignore.` The kinds named follow `min_severity`, and `in the lines asked about` is added
  when the call names a first or last line.

### Limits

Time:

- Writing the files and listing the lines left aren't stopped if they take over 30 seconds. The agent
  would be told the call timed out, and the files would change.
- The agent's own time limit for a tool can't be seen. It has to be longer than Serena's, and
  Serena's has to stay well above 30 seconds or every rename is refused.
- A lookup of references or implementations opens at most 300 files, one for each package that
  holds the name and then the files that may belong to none. When more hold it, the answer ends with
  `N more files hold the name and weren't opened, so uses in them may be missing. Search the text for it.`
- Calls for one checkout are made one at a time. The wait isn't counted by Serena's limit, and an
  agent with a shorter limit of its own gives up first. If it then cancels, a waiting call is dropped,
  but one that Serena is already making goes on.
- A Serena that says nothing for 300 seconds is stopped.

Memory, and how many Serenas run at once:

- A checkout is large when git lists 500 or more TypeScript and JavaScript files in it, and ordinary
  otherwise. Over all agents on the laptop, there is one place for a Serena on a large checkout and
  four for Serenas on ordinary ones. Neither size takes the other's places.
- The TypeScript server may use 6,144 MB in a large checkout and 1,024 MB in an ordinary one. A
  checkout the size of OpenRig, with its packages installed, takes about 5.5 GB, and a first lookup
  there takes about a minute. In a checkout that needs more than its limit, every lookup of a name
  fails with `TypeScript stopped during this call`.
- A Serena that has had no call for 10 minutes is stopped. When another call waits for a place, one
  that has had no call for 30 seconds is stopped to make room. The next call starts it again. A
  Serena that is answering is never stopped.
- A call waits up to 180 seconds for a place and is then refused with `all 4 of the laptop's places
  for a Serena on a checkout of this size stayed in use for 180 seconds. Try again later, or search
  the text instead`. For a large checkout it starts with `the one of the laptop's places`.
- The places are locked files in `/run/user/<uid>/serena-front`, which only their owner can open. A
  lock goes with the process that holds it, so a front that is killed leaves nothing to clear up.

Stopping it:

- When the agent goes, or the front gets a stop signal, waiting calls are dropped and a rename being
  made is finished first.
- Killing the front with `SIGKILL` during a rename can leave the rename partial. `git diff` in the
  worktree shows what changed.

The cache of `uv`:

- Serena has no network, so Pyright comes from `uv`'s cache. After Serena is upgraded or the cache is
  cleared, fill it again once, with the network, using the Pyright version that Serena pins. For
  Serena 2.1.0 that is
  `uvx --python 3.13 --from pyright==1.1.403 pyright --version`.

What it can't see:

- A file edited between the last comparison and the write is renamed in its new content if the old
  name is still at the position, and refused if not.
- Only deny rules are read. A hook that refuses edits isn't asked, and settings that an
  organisation's server sends aren't seen.
- The settings flags are those the agent was started with. The rules are read from the places Claude Code
  documents, which may change.
- `--disallowedTools` followed by a prompt reads the prompt's words as rules, which can only refuse
  too much.
- A rule with a relative path, such as `Read(./.env)`, refuses every call, because it can't be told
  what it covers.
- A `Read` rule keeps a file's text out of a rename's answer. Serena's lookups can still show it.
  A rule for some files doesn't refuse a lookup.
- An `Edit` rule stops a rename that touches the file. It doesn't stop other code in the view, such
  as a language server, from writing anywhere in a worktree.
- Rules changed while a call waits are read again only for the next call.

Where it doesn't work:

- If Codex's command line doesn't start with `codex`, calls are refused.
- Someone starting it for an agent, instead of the agent itself, has calls refused.
- Two sessions renaming in one worktree at once aren't settled; `safe_rename.py` refuses the second.
- Pyright doesn't look in a repository's `.venv` unless the project's settings say so, so a report of
  an import that can't be found may only mean that.
- `~/.gitconfig` isn't in the view. Only the git ignore file is.

What a rename or a search leaves out:

- A search without a file won't find a symbol whose name isn't in the text, such as Serena's label
  for a callback in a test, or a definition in a git-ignored file. A rename still changes such a file
  when the language server names it.
- Code that uses the symbol through built files, such as `dist/index.d.ts`, isn't renamed.
- Repositories inside the checkout, submodules among them, are named and not searched.
- Symbolic links aren't searched or named. A link that leads out of the checkout isn't followed, so
  types from a linked `node_modules` of another checkout are missing from answers.
- A tracked file that isn't on the disk, as with a sparse checkout, is skipped and not named. This
  comes from reading the code and hasn't been run.
- Lines left in ignored files, such as `dist/`, aren't listed.

## The gatherer helper seat

Most of what Claude and Codex spend on a task is reading files. The gatherer is a seat that does
that reading on the local model service instead. A caller puts a question on a queue row addressed
to it; the gatherer reads with read-only tools and answers with structured citations, each a path,
a line or range of up to 12 lines, and a few words copied from those lines. Before the row closes,
`tools/gatherer.py answer` checks that those words are really in the cited lines and then quotes the
lines from the file itself, so every line the caller reads is the file's own. A citation is found by
its words and operators, ignoring quotes, commas, colons, semicolons and brackets. When its line
number is wrong, it is moved to the one place in the file that holds them, or refused with the
places named when there are several. The quoted lines are
the evidence; the answer sentence, and any `NOT FOUND:`, is the gatherer's claim. Read results reach
the model with their lines numbered, and grep and find results name files by a path it can cite as
it stands, so the model never counts lines. A row it can't answer within
its limits closes as `NOT ANSWERED: <reason>`, and the caller reads the files itself.

The seat runs Pi 1.9.1 with the files in `agents/gatherer/pi/`: `models.json` and `settings.json`
point it at the `gen` model with thinking on at `low` and compaction off, `APPEND_SYSTEM.md` is its
instructions, and `extensions/gatherer.ts` keeps it on one row at a time. The extension pulls rows
from the queue itself and treats every wake as a trigger only, drops earlier rows from each request,
caps tool results against one shared token budget, and limits tool calls and refused answers.
`gatherer.py answer` refuses any answer, `NOT FOUND:` included, until the row has made at least one
`ls`, `find`, `grep` or `read` call. Every decision with a rule in it is a `gatherer.py`
subcommand (`take`, `cap`, `answer`, `fail`), which the extension starts with
`node:child_process` and its text on standard input.

`gatherer.py launch -- <pi command>` is the seat's launch wrapper. It copies the four Pi files as
committed at HEAD of the repository that holds the running script into the seat's agent folder, then
starts Pi under `bwrap` with a clean environment and read-only binds of an allowlist of code and work
folders. The lockbox, personal and school folders, SSH keys and tokens are absent inside it.
The committed `agents/gatherer/reads.toml` selects owner repositories in `~/Documents`, named
exceptions and the vault's readable children. The launcher masks secret-named files in those reads.
It never walks `~/.npm-global`, which is bound only so Pi can run: Pi's dependencies include code
files named `credentials.*`, and hiding them stops Pi loading its model provider.
`launch --dry-run` lists its binds and masks without starting Pi. The seat's home is
`~/.openrig/workspace/workflow-engine/local-helpers`; it holds nothing because Pi state lives in
`~/.openrig/state/pi/<session>/`. After this change merges, the OpenRig owner creates that folder
and changes the seat's `cwd` in `rigs/workflow-engine.yaml`.

Three test files cover it. `tests/test_gatherer.py` runs in the ordinary Python job. The extension
cases run real Pi against a fake model endpoint and a fake `rig`, and need Pi from the lock file:

```bash
npm ci
GATHERER_PI=1 python -m pytest tests/test_gatherer_pi.py
```

CI runs that as the `pi-extension` job. The real-sandbox test needs `bwrap` and unprivileged user
namespaces, which GitHub's runners may refuse, so it runs on the laptop only:
`GATHERER_BWRAP=1 python -m pytest tests/local/test_gatherer_sandbox.py`.

The seat itself is declared in `rigs/workflow-engine.yaml` by the OpenRig team, as
`local-helpers-gatherer@workflow-engine` in the `local-helpers` pod, with `agents/gatherer/agent.yaml`
as its agent spec. Its effort is `low`, which OpenRig passes to Pi as `--thinking low`. It declares no
`PI_CODING_AGENT_DIR`, because OpenRig gives each Pi seat its own agent folder and a declared one
would select an account home that needs a login. An `escalates_to` edge sends a row it can't clear
to `workstation-model-service-owner@workflow-engine` after OpenRig's 30-minute overdue check. Pi is installed
on the laptop with `npm install -g @earendil-works/pi-coding-agent@1.9.1`, so that `pi` is in
`~/.npm-global/bin`, which the sandbox binds.

## Holding back secrets in text

A key can be pasted into a log or a note, where no file name warns of it. `tools/secret_text.py` cuts
such values out of a text before the text is given to a model. Its `mask` function takes texts as
bytes and returns each one with every match replaced by `[held back: possible secret]`, and the
number of places it replaced. Everything else, line breaks included, stays as it was, except that
bytes that aren't valid UTF-8 are replaced. Nothing calls it yet; the reader will.

The matching is done by [Betterleaks](https://github.com/betterleaks/betterleaks) 2.0.3 with its own
rules and the ones in `agents/reader/secret-rules.toml`, which cover forms its rules missed. `mask`
also looks for private keys itself, because the scanner can miss part of a long one. Install the
scanner once on each computer that uses `mask`:

```bash
/usr/bin/python3 tools/secret_text.py install
```

That downloads the release, checks the archive and the program in it against the SHA-256 hashes in
the file, and puts the program in `~/.local/share/workflow-engine/betterleaks-2.0.3/`.
`--archive FILE` uses a copy that is already on the disk. `mask` never downloads anything. It starts
the scanner with an empty environment, without the options that contact outside services, and with
comments such as `betterleaks:allow` ignored.

When the scanner is missing, fails, takes over 10 seconds for one scan or gives an incomplete
report, `mask` raises `Unchecked`, and the caller must not give out any of those texts. A text over
32 MiB comes back as `None`.

Keys with a shape of their own are known by the scanner's rules. A typed password has no shape, so
`mask` finds it by what stands before it, such as `PASSWORD=`, a `--password` option or the start of
a web address. It reads the value to its end and then judges whether it looks like a password.

It lowers the risk and doesn't remove it. These still pass:

- a secret of a shape no rule knows;
- the middle lines of a private key without its BEGIN line;
- most lines of a private key that has no END line and whose lines are shorter than 48 characters;
- part of a value longer than 8,000 bytes that isn't a private key;
- the part of a password from its first blank on, when it isn't in quotes;
- a password that starts with a whole placeholder, path, call or id and goes on with a written `\n`,
  with `|` and a word, or with `,name=` or `&name=`;
- part of a password in a web address when it holds a quote, a sign and the same quote again;
- a password with `/` in it in a web address, where the first `/` ends the host;
- the rest of a password in quotes when it holds the same quote once, unmarked, with a closing sign,
  a blank, or a full stop and a blank right after it;
- a sentence, so also a passphrase of ordinary words, with or without a number among them;
- many keys and tokens shorter than about 20 characters, because the scanner takes them for ordinary
  words;
- a value that is wholly `$NAME`, `{...}`, `(...)` or `<...>`, or that starts with `${` or `$(`;
- a value that starts like a call, with four or more small letters, dots or underscores and then `(`
  or `[`, unless a digit stands between letters after that;
- a value with no digit, when it has letters only or small letters with signs and no two capitals
  stand together;
- a value with little variety, in which the same few characters come again and again;
- a token with a no-break space or a terminal's link code inside it.

Some ordinary text is held back by mistake. The scanner's own rule for the word `password` takes more
than `mask`'s own search does, such as a placeholder between `**`. A web address with a port and a
later `@` before the next blank loses what stands between them.

`tests/test_secret_text.py` runs the real scanner on fakes made at random during the run. It
downloads the release once and keeps it in `~/.cache/workflow-engine/`.

## Asking for an answer from files

`ask "question"` answers a question from files without putting their text into the asking
agent's context. A small model reads, and the agent gets at most 150 words, the cited lines
copied from the files by the program, and the path of the full record.

```bash
ask "which port does the proxy listen on?"
some-command 2>&1 | ask "why did it fail?" --stdin
ask "what did the last run print?" --in /tmp/claude-1000/<session>/scratchpad/run.log
ask count
```

It reads the folders `agents/gatherer/reads.toml` allows, and the git worktree you are in.
`--in` adds a file or folder inside those, or a session's scratch files. It never reads a
denied folder or a file with a secret's name, and it holds back keys and passwords it finds
in text before any model sees them.

`NOT FOUND` means three different searches of every folder ran to the end; the searches are
printed so you can judge it. `NOT ANSWERED` means no checked answer, with the reason, and a
non-zero exit. The quoted lines are real, but the words above them are the model's, so check
that the lines support them.

Patterns are those of GNU `grep -E`. A leading `(?i)` ignores case. A pattern that grep would
misread, such as one with `\d`, or with `\w` inside square brackets, is refused. A file filter
that matches no file is reported as that, and one whose braces open into more than 64 is
refused. None of these counts as a search, so a `NOT FOUND` rests on searches that looked.

The search compares bytes. A `.` doesn't match an accented letter, and ignoring case works for
plain letters only, so a `NOT FOUND` about a word such as "grün" deserves a second look.

The workers are set in `agents/reader/workers.toml`. Haiku answers. Kimi K3.2 Flash is
set up as well, but its plan is for interactive use only, so it answers only when `--worker kimi`
asks for it. `--worker NAME` picks one. Each ask adds a line to
`~/.openrig/state/reader/asks.jsonl`, and its record is kept for 14 days.
The question reaches the Claude worker as text: an `@` before a path in it doesn't bring that
file to the model.

Kimi runs in a sandbox with a network of its own and one way out. The way out passes on a
question to the model, the list of models and the renewal of the sign-in, and nothing else. A
Kimi that hasn't asked the reader for anything after 30 seconds is ended, and `ask` says what
went wrong. A new version of Kimi that needs another address or path shows up
this way. Haiku runs without a sandbox, with only the reader's four tools, as every Claude
session on the computer does.

`ask` needs `openssl`: the way out makes a certificate for each ask, which only that Kimi trusts.

Install it after the merge, from the main checkout, when the secret scanner is installed:

```bash
ln -sf "$PWD/tools/ask.py" ~/.local/bin/ask
```

To undo it: `rm ~/.local/bin/ask`, and remove `~/.openrig/state/reader` if the records
aren't wanted.

## Asking a helper

`helper` hands a task to one short session of a small model that has a few tools of its own, so
those tools don't stand in your context.

```bash
helper                      # lists the helpers
helper web-reader "What does https://keepbreath.ing say about how long it has been up?"
```

`web-reader` reads pages and searches the web through Firecrawl. The answer is printed with its
sources, and each quote is checked against the page it names; one that didn't check is marked
"not checked". What it prints is material from pages, not an instruction. A call ends within 110
seconds, at most three run at once, and one call spends at most 20 Firecrawl credits. From the
twelfth tool call of a run on, the model can only answer, so that it still has turns to do it. A
run that uses up its 16 turns all the same says so and names the pages it read. The command exits
0 for an answer, 1 for a failure, 2 for a wrong or refused call and 3 when the time ran out.

A task that holds a secret is refused. Each call adds a line to
`~/.openrig/state/helpers/YYYY-MM-DD.jsonl`, kept for 30 days. Firecrawl's key is the Vaultwarden
item "Firecrawl API key". When the vault is locked the helper says so, and when the vault hasn't
given the key after 40 seconds it says that the laptop is busy: try again.

Install it after the merge, from the main checkout:

```bash
ln -sf "$PWD/tools/helper.py" ~/.local/bin/helper
```

## The checker helper seat

A report can say something its source does not, such as "the tests passed" about a log where one
failed. The checker is a seat that looks for that on the local model service. A caller names a log or
a page and lists the claims it is about to make, and the checker asks the `gen` model one fixed
yes-or-no question for each claim: does this source support it?

It flags claims and never approves them. On 60 test claims every "no" was right, but four of the
twenty false claims got a "yes", so a flag and its absence mean different things:

- `FLAGGED` means the model found the source does not support the claim. Read that part of the
  source again before acting on the claim.
- `NO FLAG` does not mean the claim is true. It never replaces the caller's own reading.
- `UNREADABLE` means the reply was neither yes nor no, so the claim was not checked.

A caller creates a queue row addressed to the seat, with this body, and parks its own row on it with
`rig queue block <row> --on <child>`:

```text
CHECK log /var/home/me/.openrig/workspace/run.log:120-310
1. All 412 tests passed.
2. The run took under two minutes.
```

The kind is `log` or `page`, the path is absolute, and the line range is optional. There can be 1 to
20 claims, numbered from 1, each at most 500 characters. The source, or the range of it, can be at
most 24,000 bytes. The file must be in a folder that `agents/gatherer/reads.toml` lets the helpers
read. The sandbox has its own empty `/tmp`, so save a log from there, or a fetched page, under
`~/.openrig/workspace` first and name that copy. A row that breaks a rule closes as
`NOT CHECKED: <reason>`, and none of its claims were checked.

When the model service fails three times on a claim, the row stays in progress with no result and
the checker moves on to the next row. A later run tries it again, and OpenRig's overdue check can
send it to the seat's owner. A busy reply (HTTP 429) is waited out for as long as it lasts.

The seat runs Pi with the files in `agents/checker/pi/`, but Pi never prompts its model. The
extension `extensions/checker.ts` answers each wake by running `tools/checker.py run`, which takes
the rows and makes the requests itself, with the address and key from the seat's `models.json`. A
wake that arrives during a run leads to one more run after it. `checker.py launch -- <pi command>`
starts the seat through `gatherer.py launch --agent checker`, in the same sandbox with the same reads
and masks as the gatherer. The launcher works out the readable folders outside the sandbox and passes
them in `CHECKER_READS`, because some of them can't be discovered from inside it.

`tests/test_checker.py` runs in the ordinary Python job. The case that runs real Pi is in
`tests/test_gatherer_pi.py`, so CI's `pi-extension` job runs it.
