# scripts/recovery_doctor/: what happens after the Mac comes back

Two launchd jobs. `<prefix>.recovery-doctor` (RunAtLoad) runs once per login and exits at once unless this boot is new or the chat daemon crashed. `<prefix>.recovery-heartbeat` (KeepAlive) bounds when the Mac died, catches SIGTERM as the clean-shutdown marker, notices daemon crashes, and optionally writes WIP snapshot refs.

**Python 3.9, stdlib only**, run by `/usr/bin/python3`. Imports `health_watchdog` (bounded subprocesses, plist schedules, missed-run signals, pause files) and `security_scan.redaction`. No per-install literals: everything an install differs in is in `config/recovery-doctor.json` (starter: `engine/config/recovery-doctor.example.json`).

## Run it

```bash
RECOVERY_DRY_RUN=1 PYTHONPATH=scripts /usr/bin/python3 -m recovery_doctor                          # what would this login do
PYTHONPATH=scripts /usr/bin/python3 -m recovery_doctor --boot-time '2026-12-30 05:41' \
  --last-heartbeat '2026-12-30 05:38' --now '2026-12-30 08:00'                                     # rehearse an outage (always dry)
RECOVERY_DRY_RUN=1 PYTHONPATH=scripts /usr/bin/python3 -m recovery_doctor wip-snapshot             # which worktrees are dirty
python3 -m recovery_doctor app-state --app NAME --set 'queue={"on": true, "name": "x"}'            # record an app's state
```

## Flow (`recovery.py`)

evidence, class, **claim the event**, preconditions, services, apps, catch-up plan, scan, brief + Telegram line + inject file, then the late jobs.

| Module | Role |
|---|---|
| `settings.py` | limits, config parsing (a bad entry is dropped and reported) |
| `files.py` | atomic writes, tolerant reads, flock |
| `classification.py` | pure: `none`, `planned_restart`, `unclean_power`, `kernel_panic`, `daemon_crash` |
| `evidence.py` | boot uuid, wtmp, panic reports, last sign of life, previous-boot record |
| `heartbeat.py` | the KeepAlive loop |
| `launchd_table.py` | `launchctl list` rows, kickstart |
| `preconditions.py` | network, Tailscale, volumes; the serve config |
| `services.py` | probe, one kickstart per boot |
| `app_state.py` | foreground apps: state file, one start command, report-only flags |
| `catch_up.py` / `catch_up_runner.py` | pure decisions / collecting and running |
| `transcripts.py` / `interrupted_work.py` | transcript facts / who resumes what |
| `ledger_hook.py` | Claude Code SubagentStart + SubagentStop hook (standalone) |
| `git_worktrees.py` / `wip_snapshot.py` | discovery, dirt, fsck (read-only) / snapshot refs |
| `report.py` / `delivery.py` | texts (pure) / Telegram line and inject file |

## Invariants

- **Once per event.** `last-boot.json` is written before the first action. A doctor that dies half-way is not repeated on the same boot; the next boot widens its catch-up window back to the unfinished event. The first run ever, and a run while paused, only record the boot.
- **One way out.** The doctor itself sends one line through `deliver-output.py`, to every surface that is on; it counts as sent once one surface took it. When Telegram failed and only the web chat has it (the web app may not be up to push after an outage), the remaining attempts repeat it on Telegram alone. Jobs and apps it starts may send their own usual messages to the operator.
- **Catch-up is default-deny.** It needs the allowlist, an open window, no sign of life since the slot, and a script + instruction file that neither sends to someone else nor deletes (`REFUSAL_PATTERNS`). `NEVER_CATCH_UP_SUFFIXES` cannot be allowed by config. An unreadable script is a refusal. The pattern check is a second lock, not proof: read a job before allowlisting it.
- **Resume is default-allow, for the main session's own background agents only.** `[no-auto-resume]` in any prompt the agent got, or a send/delete tool call in its transcript, makes it report-only. The doctor never resumes anything itself.
- **No restart loops.** Each service gets one kickstart per boot, claimed on disk first. `kickstart -k` only with `restart_if_unresponsive`. Repeated daemon crashes are handled at most every 30 min, and that wait doubles with each one (reset after a quiet day). A crash during a long recovery is picked up when it ends.
- **A deliberate pause wins.** The heartbeat records which scheduled jobs are unloaded, because a reboot loads them all again. More than half unloaded (or the heartbeat itself unloaded by hand) means: no app, no late job, no dispatched turn. A job unloaded alone is not caught up. A pause carries over when the recovery itself is cut off by another outage. Pauses are checked again before each late job.
- **Nothing is dispatched offline.** A failed turn still uses up the inject file, so the report waits for the chat and model hosts, then falls back to an ordinary inject. The brief is the doctor's own copy.
- **The Tailscale app binary needs `TAILSCALE_BE_CLI=1`** outside a terminal (`preconditions.run_tool`); a check from a shell does not show the failure.
- **`tailscale up` with no flags, once, only from state `Stopped`.** Any flag makes the CLI compare against saved settings and possibly refuse.
- **Never open a path under /Volumes.** Mounts are read from `/sbin/mount`; worktrees there and symlinked folders are skipped (a removable-volume permission dialog hangs background jobs).
- **Snapshots never touch the worktree, the index, HEAD, or a branch**, run no hooks, and live only under `refs/wip/`. Files named like secrets are left out, large rewrites are stored hourly, and nothing is stored with under 50 GB free (pruned snapshots stay in the object store for two weeks). They contain untracked files: `git push --mirror` would publish them.
- **The hook always exits 0 and prints nothing.** Exit 2 on SubagentStop would keep the subagent running. It stores no prompts or answers.
- **Transcript text never enters the unattended turn**: it carries agent ids and times only, capped; descriptions live in the brief.
- **Transcript text is data.** `report.one_line` redacts it, strips `<`, `>` and backticks, and caps it before it enters the brief.
- **Every child process has a deadline** (`run_with_deadline`). The catch-up budget keeps the whole run under the health watchdog's 3 h hung-job limit.
- **The inject queue must sit inside `MINERU_HOME`.** An inherited `MINERU_INJECT_QUEUE_DIR` from another install is ignored, so a rehearsal in a scratch home cannot reach the live session.
- **A dry run writes nothing**, and faked evidence forces a dry run.

## Evidence notes

- A boot is identified by `kern.bootsessionuuid`; `kern.boottime` moves with clock corrections.
- Clean or not: in `last -y shutdown reboot`, a clean restart has a "shutdown time" row directly below its "reboot time" row. The SIGTERM marker decides only when wtmp has no row for this boot.
- Daemon crash: the heartbeat sees a new pid whose label's last exit status is neither 0 nor SIGTERM. A restart through bootout/bootstrap reads 0.
- The SubagentStart payload has ids and cwd only, and the agent's files are usually not on disk yet, so the doctor takes description, shape, and the opt-out from the transcript folder at scan time. SubagentStart also fires when an agent is resumed.
- App state file: `{"updated", "logged_in", "mode", "<flag>": true | {"on": true, ...}}`. Only `logged_in: false` prevents a start; flags are only reported.

## State (`cache/recovery/`) and tests

`heartbeat`, `previous-boot.json`, `clean-shutdown`, `daemon-crash.json`, `last-boot.json`, `subagents.jsonl` (+ `.1`), app state files. Tests: `pytest tests/test_recovery_doctor_*.py` (fake clocks and launchd; git tests use scratch repositories). Run them with `/usr/bin/python3` too: launchd uses 3.9, and a 3.9-only failure passes on the venv.
