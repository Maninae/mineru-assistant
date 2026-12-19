# scripts/security_scan/ — Daily Security Scan (mechanical half)

A launchd job (`<prefix>.security-scan`, daily 5:15) runs `scripts/trigger-security-scan-claude-code.sh`. In order:
1. This package scans the machine read-only, diffs the snapshot against an owner-approved baseline, evaluates a watch list of known-bad traces, and writes a raw report.
1b. The intent-evidence step (`SCAN intent-evidence`, plain code, no model) gathers, for each finding, the records that might account for it and writes `cache/security-scan/evidence/intent-evidence__date=<date>.json` (+ `.md`). See "Intent evidence" below.
2. A separate search-only research call (`research_step.py`, fixed prompt `research_prompt.md`, no scan data, WebSearch only) writes sanitized notes to `cache/security-scan/research/<date>.md`. Then a review agent (`engine/recurring/security-scan.md.template`) explains the findings and adds new threats from those notes. It runs as the restricted `security-scan-reviewer` agent and writes a brief plus, when warranted, a Telegram text.
3. The trigger checks the agent's writes: a code and config fingerprint, then `verify-agent-writes`.
4. Whenever today's raw report needs attention, the trigger sends its own fixed line (computed before the agent ran). Then, only if both checks pass, it delivers the agent's sanitized Telegram text as plain text.

**Python 3.9 only, stdlib only.** launchd runs it under `/usr/bin/python3`: no `X | None`, no `match`, `typing.Optional/List/Dict`. Imports are absolute from `scripts/` (`from security_scan.x import y`), same as `health_watchdog`. After any edit: `for f in $(find scripts/security_scan -name '*.py'); do /usr/bin/python3 -m py_compile "$f"; done`.

## Commands

`SCAN` = `PYTHONPATH=$MINERU_HOME/scripts /usr/bin/python3 -m security_scan`. `TOOL` = `$MINERU_HOME/scripts/security-scan-tool.sh` (the agent's only executable; validates its own arguments, runs the scanner from `/` with an emptied environment).

| Command | What it does | Who runs it |
|---|---|---|
| `SCAN init [--force-reinit --note '...']` | Seeds `security/SECURITY-FAQ.md` and `security/indicators.json` from `engine/security/` if absent, scans, appends the first `approvals.log` line, then writes `baseline.json` (integrity header included). Refuses if a baseline exists unless `--force-reinit` with a note. The only creator of a baseline. | The owner, once at install (or to rebuild) |
| `SCAN scan` | Collects, writes the snapshot and raw report. Never writes the baseline or seeds anything. Exit 0 with findings; 3 when the baseline is missing/unusable (one critical finding, nothing compared). | The trigger |
| `SCAN pending` / `TOOL pending` | Lists approvable findings from TODAY's snapshot of a completed scan. | Owner, agent |
| `SCAN approve --id <id>... \| --all --note '...'` | Appends `approvals.log` (sha256 of the exact new baseline bytes + hash chain), then replaces `baseline.json` atomically. Notes: letters, digits, spaces, `.`, `,`, `-` only. `--all` skips indicator matches; collector errors and integrity findings are never approvable. Reads only today's completed snapshot. | The owner only |
| `SCAN inspect <id>` / `TOOL inspect <id>` | Read-only investigation of one finding in today's raw report, no shell, no git: lstat facts (type, mode, owner, birth/mtime/ctime), capped sha256 of regular files only (O_NOFOLLOW, O_NONBLOCK, fstat re-check), code signature, installer package, app bundle / Homebrew formula, redacted plist, live processes, snapshot history. 60 s hard deadline. | The review agent |
| `SCAN check-indicators [--only-new-since YYYY-MM-DD]` / `TOOL ...` | Evaluates watch-list entries against the machine now; 180 s hard deadline. | The review agent |
| `SCAN agent-setup --settings-out F --args-out F` | Writes today's agent `--settings` JSON and CLI-argument file; refuses (non-zero) when a project `.claude/settings.json` sets permissions/hooks/... or an `env` block other than the installer's own or an agent definition or the wrapper is missing. | The trigger |
| `SCAN verify-agent-writes --backup DIR --expect <file>=<sha256>...` | Compares the trust files with hashes the trigger held in memory, restores what broke a rule, writes `guard-report.json/.md`; exit 1 if anything was wrong. | The trigger |
| `SCAN telegram-message --out F` | Sanitized, capped, link-free copy of the agent's Telegram text (or exit 1 if none); sent with `deliver-output.py --plain-file` (no parse mode). | The trigger |
| `SCAN intent-evidence` | For each finding in today's raw report, the commits, owner messages, and install records that might account for it (rules: "Intent evidence" below). Writes `cache/security-scan/evidence/intent-evidence__date=<today>.{json,md}` at 0600, newest 30 dates kept. Exit 1 when it could only write `status: unavailable` (error class only). | The trigger |
| `SCAN attention-line --out F` | The trigger's own one-line verdict from today's raw report, counts and finding ids only (`attention_summary.py`); exit 3 when nothing needs saying. Attention = a new critical/high finding ("new" = first day in its current state: history in `first-seen.json` is keyed by id plus a digest of the compared evidence, so a pending item that changes again is new again), any watch-list match, any standing critical finding, any collector error, or no completed comparison; Sundays also count standing items. Computed before the agent starts and always sent first, so the agent cannot silence it. A failed delivery of this line or the agent's text makes the trigger exit 75 after an alert attempt. | The trigger |

Optional per-install config `$MINERU_HOME/config/security-scan.json`: `project_roots` (default `~/Developer` and `$MINERU_HOME`), `project_walk_max_depth` (default 5); env `MINERU_SECURITY_SCAN_ROOTS` (path-separated) overrides the roots. Intent evidence: `evidence_repository_roots` (git repositories consulted, default the project roots), `evidence_transcripts_dir` (default `~/.claude/projects`), `evidence_owner_ledger_dir` (default `<workspace>/cache/owner-message-ledger`), `evidence_owner_messages` (default true). Trigger env `SECURITY_SCAN_EVIDENCE_TIMEOUT_SECONDS` (default 150).

## The review agent's sandbox

`run_cc_job` (`scripts/cc-job-lib.sh`) is called with `CC_JOB_ARGS_FILE` and `CC_JOB_WORKDIR` (both unset for every other job, which keep the legacy command line). The resulting invocation, run from `cache/security-scan/agent-home/`:

```
claude --agent security-scan-reviewer --setting-sources project --tools Read,Edit,Write,Bash \
  --permission-mode dontAsk --permission-prompts none --settings <guard dir>/agent-settings.json \
  --strict-mcp-config --no-session-persistence --model <model> --verbose --print "Read <workspace>/recurring/security-scan.md and execute the job."
```

- `dontAsk` + `--permission-prompts none`: anything not allowlisted is denied without a prompt.
- **Links in a real install.** `security/` and `briefs_security/` are links into `profiles/<name>/`, and `scripts/*` and `.claude/agents/*` are links into the engine checkout. A rule naming only the link path does not match, so every Read and Edit allow and every Edit deny is emitted for the path as written AND its resolved path (`path_forms`, component-wise resolver). The resolved engine locations (`scripts/**`, `engine/**`, the package, the agent definitions) are denied. Bash rules name only the workspace wrapper path, because the wrapper finds its workspace from the path it was invoked by. `agent-setup` refuses when an allowed location resolves onto a removable volume or outside the workspace and engine roots. The instruction file keeps workspace paths: verified with the real CLI in an installer-built workspace, Read, Write, and Edit all succeed through the link paths.
- The settings (`agent_permissions.py`) allow reading `security/**`, `cache/security-scan/**`, `briefs_security/**`, and the instruction file. Writes are limited to today's brief, today's Telegram text, the FAQ, and `indicators.json`. Bash is limited to `TOOL pending|inspect *|check-indicators [*]`. `Agent`, `WebSearch`, and `WebFetch` are absent from `--tools` and denied. Edits to the baseline, the approvals log, `scripts/**`, and `.claude/**` are denied, and `disableAllHooks` is set.
- **No memory across runs.** `autoMemoryEnabled: false`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` (set by the trigger for this invocation only), and a deny on Read/Edit under the user's `~/.claude/` (Claude Code otherwise auto-allows writes to its memory folder even in dontAsk). There is no pre-start check on a memory folder: Claude Code keys memory by the git root when the workspace is a repository, so such a check could not find it; the setting and the env var each disable memory on their own.
- **Research is a separate step.** Before the review, the trigger runs `claude --setting-sources= --tools WebSearch --permission-mode dontAsk --permission-prompts none --settings <research settings> --strict-mcp-config --no-session-persistence` from the empty `cache/security-scan/research-home/`, with `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`. Its prompt is `research_prompt.md` with only `{SINCE}` (today minus 14 days) filled in: no scan data and no workspace path. It can search but not fetch (no WebFetch, so no URL of its choosing, local addresses included); the queries are model-written and go to the search provider, and with no file or shell tools it has no machine data to put in them. Its settings deny WebFetch, Read, Edit, Write, Bash, and Agent, turn hooks and auto memory off, and exclude inherited CLAUDE.md files. `research-capture` sanitizes (untrusted_text per line) and caps its stdout. A failure or timeout (`SECURITY_SCAN_RESEARCH_TIMEOUT_SECONDS`, default 900) writes a one-line note and the review runs anyway.
- **Project settings.** `--setting-sources project` is required for project agents to load. It also means only `.claude/settings.json` applies (read from the starting folder, agent-home); `settings.local.json` is skipped. Probed with CLI 2.1.351 in a git repo: a git-root `settings.local.json` with a `Bash(touch:*)` allow, an `env` key, and a SessionStart hook had no effect under the production flags, while its `env` did apply once `local` was added to `--setting-sources`. So `agent-setup` refuses to start the agent when agent-home is not empty, or when `.claude/settings.json` in the workspace, agent-home, or the enclosing git root sets `permissions`, `hooks`, `apiKeyHelper`, `statusLine`, `enabledPlugins`, or `mcpServers`, or an `env` block other than the installer's own (`engine_env_check.py`: only the keys `mineru_cli/install/session_settings.py` renders, with path values equal to `<workspace>`, `<workspace>/cache/inject-queue`, `<workspace>/cache/browser-server.pid`, a numeric port, safe names, and `LAUNCHD_LABEL_PREFIX` = `MINERU_LAUNCHD_PREFIX.`; any other key or value refuses, naming the key). Those variables do not change what the agent can do: its only shell command is the wrapper, which runs `env -i` and derives `MINERU_HOME` from its own location, and the research call loads no settings at all (`--setting-sources=`). A `settings.local.json` is never a reason to refuse (the live install keeps permissions in one). Fingerprinted before/after the agent step: the workspace's own `.claude/settings.local.json`, and everything in agent-home (which must be empty). The git-root copy above the workspace is not fingerprinted; under `--setting-sources project` it has no effect on the agent.
- **No inherited instructions.** `claudeMdExcludes` lists every `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `.claude/CLAUDE.md`, and `.claude/rules/**` from agent-home up to `/` (literal and resolved paths), plus `~/.claude/CLAUDE.md` and `~/.claude/rules/**`, then `**/` catch-alls. The agent's only instructions are its definition and the job file.
- **Verified with the real CLI (2.1.351) in a scratch workspace.** The wrapper's `pending` ran. `touch` via Bash, editing `baseline.json`, writing outside the allowed paths, and reading other workspace files were denied, and WebFetch was unavailable to the main agent.

## Trust model: who may write which file, and what enforces it

| File | Allowed writers | Enforced by |
|---|---|---|
| `security/baseline.json` | `init` (create), `approve` (change). Never `scan`, never the agent. | **Allowlist**: no Edit permission for the agent, plus an explicit deny rule. **Guard**: 0444 during the agent step, and the live hash is compared with the in-memory value and restored from a hash-matched backup. **Scan**: integrity header plus approvals-log hash; a deleted, emptied, or edited file, or a removed section, is critical. |
| `security/approvals.log` | `init`, `approve` (append-only JSON lines with a running hash chain) | **Allowlist** (denied). **Guard**: 0444 plus in-memory hash. **Scan**: a missing log or broken chain is critical. |
| `security/indicators.json` | Seeded by `init`; the agent may only ADD valid entries | **Allowlist**: the agent may edit it. **Guard**: a removed or changed entry, or an invalid addition (unknown type or field, refused glob), restores the file. **Scan**: a missing or malformed list is critical, every missing seed id is critical, and the engine seeds are always evaluated from memory. |
| `security/SECURITY-FAQ.md` | Seeded by `init`; the agent appends under "Threats to watch for" and "Proposed by the agent (unconfirmed)"; only the interactive main session, on the owner's word, writes "Resolved on this Mac (owner-confirmed in session)" | **Allowlist**: the agent may edit it. **Guard**: a removed line restores the file. The "Resolved on this Mac" section must stay byte-identical (heading to the next `## ` heading or end of file) and in the same place among the `## ` headings, and no heading that normalizes (NFKC, zero-width characters dropped, whitespace collapsed, casefolded) to "resolved on this mac..." may be added at any level; otherwise the file is restored and alerted (`faq_resolved_section_changed`). An FAQ without the section stays valid, but the agent adding it is a violation. That section is context only, never grounds to downgrade a finding (instruction). Which of its own sections an appended line goes in is enforced by **instruction only**. Approvals that silence a finding are not stored here: each report renders "Owner-approved items and notes" from `approvals.log`. |
| `briefs_security/security-scan-<today>.md`, `cache/security-scan/telegram/security-scan-telegram-<today>.md` | The agent | **Allowlist** (today's names only). Before the agent starts, the trigger moves any existing copies for today into the run's guard folder as `previous-<name>` (kept), and the run succeeds only if this run writes today's exact brief name (else exit 64 and an alert), so a same-day re-run never passes on or re-sends an earlier run's output. Telegram text is sanitized and capped by the trigger and sent only when the guard and fingerprint pass. |
| `scripts/`, `recurring/security-scan.md`, `.claude/agents/`, `.claude/settings.json`, `.claude/settings.local.json`, `config/security-scan.json`, `cache/paused-jobs/`, `cache/security-scan/agent-home/` (kept empty) | The owner / installer | **Allowlist** (no Edit or Write for the agent, link and resolved forms). **Fingerprint**: the trigger hashes them in memory with shell tools before and after the agent step (following links, so the engine files themselves are hashed), and also records every link under `security`, `briefs_security`, `scripts`, and `.claude` with its target, so a repointed link is caught even when the new target has identical bytes; any change is a critical alert. Trust files are restored by the shell, and a pause file created during the step is set aside. |
| `cache/security-scan/first-seen.json` | `scan` only (history of when each finding was first seen in its current state; it decides "new" vs standing) | **Allowlist** (no Edit for the agent). **Guard**: 0444 during the agent step, in the in-memory fingerprint, restored from a hash-matched backup when changed (critical alert), mode put back afterwards. |
| `cache/security-scan/evidence/` | The intent-evidence step only | **Allowlist**: readable by the agent (under `cache/security-scan/**`), never writable; an explicit Edit deny as well. **Fingerprint**: the folder is in the trigger's before/after hash, taken after the step wrote today's file, so an agent edit is a critical alert and its Telegram text is not sent. Before the step, today's earlier files are set aside into the run's guard folder; a failed or timed-out step leaves an `unavailable` file written by the shell. |
| `cache/security-scan/` | Scanner (snapshots and raw reports, newest 30 dates; first-seen), trigger (guard backups, newest 30 runs; `research/<date>.md` from the research call's sanitized stdout), agent (Telegram text only) | **Allowlist** for the agent. Old files go to the Trash via `trash`. A future-dated snapshot or raw file is critical and never read as current. |

Guard limits, stated plainly:
- The guard can restore only from a backup whose hash matches the value the trigger held in memory.
- With no such backup, it cannot restore. Instead it writes `cache/security-scan/guard/UNRESTORED__<file>__<date>.json`, alerts, and every scan reports critical until the owner restores the file and deletes the marker.
- It runs from the trigger's `EXIT` trap, so a SIGTERM or timeout kill still verifies and restores.
- Every run starts by making the trust files writable again.

**Residual risk.** Same-user processes acting between scans, outside the agent step, are not stopped:
- One that rewrites the baseline AND appends a correctly chained log line is not detected. The chain proves the log was not edited in place, not who appended to it.
- One that edits `first-seen.json` (for example back-dating an `id|digest` entry) can turn a new high finding into a standing one, which silences it in the trigger's weekday line. The item still appears in the raw report, the agent's brief, and the Sunday status line, and a critical finding is counted every day regardless.

`security/` is a private user-data dir: the installer links it into the profile (`DEFAULT_USER_DATA_DIRS`), never into the engine. The agent definitions in `engine/claude-agents/` are linked into `<workspace>/.claude/agents/` by the install (`plan_engine_claude_agents`).

## Intent evidence

Plain rules, no model, read-only, no network, never runs git, bounded (100 s inside, 150 s trigger ceiling), and never stats, opens, or lists through a link onto a removable volume (every path check is lstat-only via `evidence_git_format.local_kind` / `resolved_local_path`). Evidence informs the reviewer and the owner; it NEVER approves, and the reviewer's instructions forbid it from downgrading a likely compromise, a watch-list match, a critical finding, or a failed collector, from dropping an approve command, or from making a `high`/`critical` finding `benign-explained` on its own.

| Grade (strongest first) | Source | How it can be forged (written next to every quote) |
|---|---|---|
| owner word | CORROBORATED: the Telegram daemon's own ledger `<workspace>/cache/owner-message-ledger/owner-messages__date=*.jsonl` (written just before dispatch, allowlisted chats, unlocked sessions only), trusted only while `<workspace>/landline.json` sets `owner_message_ledger_enabled: true` (the file, not the running daemon: a flag turned on without a daemon restart means lines in the folder were not written by it). The daemon skips forwarded and via-bot messages, never follows links, never blocks on the file lock. UNCORROBORATED: Claude Code transcripts (`<project>/<session>.jsonl`, never `subagents/`; strict field rules in `evidence_owner_messages.py`). With a ledger present, transcript Telegram turns are ignored. | An assistant session can produce a transcript turn of the owner's shape (restart continuation, headless `claude -p`), so transcript owner word never helps reach `explained`. Any program running as this user can append to the ledger (the reader drops repeated or decreasing message ids per chat, which stops only careless forgeries), so `explained` resists sweep-up commits and stray text, not a hostile session with a shell. The daemon's daily conversation log is NOT used (assistant replies land in the same file and it is deleted nightly). |
| commit history | The repository's own files (`evidence_git_format.py` + `evidence_git_objects.py`: refs, reflog tail, loose and pack-v2 objects with deltas, each checked against its id; delta depth carried across base lookups), only for repositories inside `evidence_repository_roots` | Commits may be made by an assistant session; commit and reflog times are author-controlled (back-dating works). Only an ESTABLISHED repository gives full coverage: one the evidence step recorded on an earlier day with the same git storage as now (device and inode of the `.git` entry, of the folder holding the objects, and of `objects/`, plus that folder's resolved path) (`evidence_repository_registry.py`, `known-repositories.json` in the evidence folder, refreshed each run by a bounded link-free walk of the evidence roots), whose root commit and first reflog line are not inside the window. Birth times are not used (`touch` sets them back). The workspace's automatic backup commits (`Daily backup: <date>`) never count, and the workspace is not a default evidence root. |
| install or system log | Homebrew `INSTALL_RECEIPT.json` (formula kegs, casks, files inside a keg), a LaunchAgents plist byte-identical to `<workspace>/launchd/<name>`, a skill-sync `manifest.json` | Plain files any program running as this user can edit; the sync manifest lives inside the folder it describes. Only a Homebrew receipt may ever help reach `explained`. |

- Applies only to file-provenance findings (`intent_evidence.APPLICABLE_SUBJECTS`: launchd and hook scripts, LaunchAgent plists, skills, commands, agent definitions, the user CLAUDE.md, `.pth` hooks, shell startup files, Homebrew formulae and casks). Everything else (machine state such as privacy grants, listeners, processes, hook or MCP configuration; indicator matches, collector errors, critical, integrity, removed, rule violations) is `unexplained` with `evidence_applies: false`.
- Window: from the write time of the last snapshot before the finding's `first_seen` (else midnight of the day before) to today's scan time plus 10 minutes. "Commits in the window" = reachable from HEAD but not from HEAD at the window start (reflog), else committer time. A file rewritten again after the scan has lost its earlier change time and is never counted as covered.
- Verdict: a commit shows WHAT happened, never that the owner asked (assistant sessions and jobs commit these repositories routinely, `git add -A` included). `explained` = a CORROBORATED owner go-ahead naming the item AND a record covering the whole change: commit history in an established repository (today's bytes equal HEAD, a non-automatic window commit changed the path, the approved bytes equal the version before; for a folder, the scanner's tree digest recomputed from git equals today's and the approved digest), or a Homebrew receipt for a newly ADDED package or file. Upgrades and changed files inside an existing keg version are never covered. `partly explained` = anything less, full commit coverage alone included. `unexplained` = nothing.
- Owner word: a message naming the changed thing by its full name (file name with extension, skill, formula; never a stem, "brew", or a repository name) counts up to 12 h before the change; an explicit go-ahead phrase only within 3 h of a known change time; a bare "ok"/"yes" never. A go-ahead counts toward `explained` only through a POSITIVE template that STARTS its sentence (optional lead-ins "yes / ok / please / lgtm / I / go ahead and", then "install / update / apply / ship / merge / approve / go ahead with / proceed with [the] NAME", or "NAME: approved") and ENDS right after it (only a short tail such as "change", "please", "now", "no worries"), when the message is a single line with no pasted or quoted text (a line ending in ":" or opening with a quote marker), no joke marker ("jk", "/s"), no warning word ("trojan", "backdoor"), and nothing in the WHOLE MESSAGE holds a question (any script's question mark, a modal or question word), a condition (if, unless, only, once), someone else's words (says, asked), a negation or retraction ("actually no", "nvm", "kidding"), a plan for later ("remind", "todo", "tomorrow"), an exclusion, a removal or inspection verb, or text outside Latin script, and no later message before the change withdraws it (one that names the item without approving it, or, within 2 h, holds a withdrawal word such as "cancel", "scrap that", "wait", even without the name). Missing a real go-ahead only leaves a finding `partly explained`, so the rules are deliberately conservative. Names that are everyday words (`COMMON_TERMS`) never count as naming the thing.
- Text: every quoted string goes through `intent_evidence_text` (untrusted_text cleaning, link defanging, leading markers stripped). A string is withheld whole when the scan's redaction would change it (one relaxation: `name: plain-word` prose such as "/secret: store", unless the name is password-like), or when it holds a personal number (SSN shape, card groups, 9+ joined digits) or a credential word. Owner excerpts are one sentence, at most 160 characters, and stay in the 0600 evidence file: the brief and Telegram text cite only time, channel, and corroboration. `suggested_note` (only for `explained`) is fixed words, short commit ids, and a date (never a scanned name).
- Tamper check: the trigger hashes the evidence folder right after the step and again just before the review; a change in between (the research call runs in that gap) sets the whole folder aside (kept in the run's guard folder; the repository registry goes with it, so every repository counts as new again the next day: the safe direction), writes `unavailable: TamperedBeforeReview` (json and md), and alerts. The same fingerprint string becomes part of the agent-step baseline, so a change after that check is a code-and-config change. The folder is fingerprinted without following links; an evidence folder (or `cache/`, `cache/security-scan/`) that is a link is refused by the writer; the trigger sets a linked evidence folder aside before the step and again right after it, and its fallback never writes through a link.
- Failure: any exception or timeout writes `status: unavailable` with the error class only; a failure on one finding (a hostile repository included) marks that finding and the run is `partial`. The scan, the attention line, and the review run exactly as before.

## Architecture

```
__main__.py              CLI (table above); ends with os._exit so an abandoned thread cannot block exit
scan_pipeline.py         init | scan: baseline check -> shared context -> collectors (one time budget) -> snapshot -> findings -> report
   ├── machine_context.py     shared state for collectors (process table, sockets, project walk, results, budget)
   ├── collector_runner.py    each step in a daemon thread under min(deadline, remaining budget); hang/crash/skip -> error
   ├── collectors/            one module per collector, `collect(context) -> CollectorResult`; registry + order in __init__.py
   ├── process_inventory.py   ps -> pid:executable; codesign -> signer class; Apple-daemon exemption; version-folder normalization
   ├── socket_table.py        netstat -anv (all users' sockets, no sudo) -> rows; bind scope; ephemeral ports
   ├── project_tree.py        ONE bounded walk of the project roots (agent files, .git/config, .env, venvs)
   ├── referenced_scripts.py  the local scripts hook commands and launchd jobs execute -> hashed items
   ├── indicator_checks.py    the eight watch-list check types, their fields, glob validation
   ├── diffing.py             baseline vs snapshot -> findings (pure)
   ├── baseline_store.py / baseline_integrity.py   create + approve (pure); header, approvals log + hash chain, integrity findings
   ├── report_payload.py / report_markdown.py      raw report JSON (source of truth) / Markdown view
   ├── investigation.py / live_indicator_check.py  `inspect`, `check-indicators`
   ├── agent_permissions.py / agent_write_guard.py / telegram_message.py   agent sandbox settings, post-run guard, delivery text
   ├── research_step.py + research_prompt.md   the search-only research call: settings, arguments, fixed prompt, output capture
   ├── attention_summary.py   the trigger's own counts-and-ids line (never depends on the agent)
   ├── intent_evidence_report.py / intent_evidence.py   intent-evidence step: payload, files, retention / per-finding rules and verdicts
   ├── evidence_git_format.py / evidence_git_objects.py / evidence_git_history.py   git file formats / a repository read without git / window commits and coverage
   ├── evidence_owner_messages.py / evidence_install_records.py / intent_evidence_text.py   owner word / installer records / quoting rules
   ├── evidence_repository_registry.py   which repositories existed on earlier days (established vs new)
   ├── faq_sections.py        FAQ section parsing
   ├── redaction.py           the ONE redaction function for commands, argv, URLs, env values
   ├── untrusted_text.py      the ONE sanitizer for anything rendered or printed; safe id and note alphabets
   ├── home_paths.py          home shown as `~` in every snapshot field, ids included
   ├── removable_volumes.py / local_walk.py   the removable-volume resolver; walk and glob without following symlinks
   ├── bounded_io.py          bounded commands (fixed cwd, minimal env, absolute paths), guarded hashing and reads
   ├── agent_config_parsing.py / agent_tree_hashing.py   hooks, MCP, VS Code tasks; skill-folder hashing
   ├── workspace_files.py     paths, atomic writes, template seeding (init only), retention
   ├── model.py               item / finding shapes and enums
   └── config.py              every deadline, budget, limit, port list, and closed constant set
```

| Collector | Identity (what makes a finding) | High when new/changed | Rule violations (every scan until approved) |
|---|---|---|---|
| network_listeners | protocol, executable, port (high ports = `ephemeral`), scope | bound to LAN/all interfaces | remote-access/dev service port on LAN/all interfaces (`config.EXPOSED_SERVICE_PORTS`) |
| persistence | launchd plist file path (3 dirs), crontab lines, privileged helpers, system extensions, scripts the plists run (review) | always | Apple-style label in user LaunchAgents; duplicate label; program on a removable volume (review); world-writable script |
| shell_startup | rc file hashes; remote-execution lines (redacted + digest) | always | |
| ssh_remote_access | authorized key fingerprint (+ options digest), ssh config hash, private key modes, remote-access ports | new key, changed options, port open | dangerous key options; readable private key |
| agent_configuration | hooks, status line, MCP servers, plugin hooks/marketplaces, Cursor rules, folder-open tasks, setup.js, scripts the hooks run; skills/commands/agents/plugins (review) | hooks and their scripts, MCP, repo files | `.github/setup.js` over 1 MB; world-writable hook script |
| git_remotes | remote host/owner (parsed from `.git/config`; git is never run) | review | |
| python_startup_hooks | `.pth` name + sha256 (only files with `import` lines) | always | |
| platform_posture | SIP, Gatekeeper, FileVault, firewall, stealth, macOS version, admins, auto-login, guest, XProtect | a protection now off | SIP/Gatekeeper/FileVault/firewall off, auto-login, guest, admin member without user record (high); stealth off (review) |
| tailscale_state | served ports, SSH, shields-up, self tags, peers (node id) | serve ports, SSH on | Funnel enabled; node-level serve on 443 |
| public_exposure | port answering on own global IPv6 / LAN IPv4 | Tailscale-served ports | any port answering on a global IPv6 address |
| processes | network-facing executable + signer; hidden-home executables; deleted executables | unsigned, ad hoc outside Homebrew, hidden-home, non-Apple binary under a system prefix | runs from /tmp, ~/Downloads, /Users/Shared; runs from a removable volume (review) |
| outbound_connections | executable with established outbound TCP | non-Apple binary under a system prefix | |
| credential_files | path -> mode (contents never read) | review | readable by group/others |
| privacy_grants | TCC db + service + client (+ target) -> auth | FDA / Accessibility / Screen / Input allowed | |
| installed_software | apps (signer fact), brew formulae/casks/taps, global npm, browser extensions; versions info-only | review | |
| network_settings | DNS servers, proxies, /etc/hosts, /etc/resolver, trust overrides | always | |
| auth_events | none (counts change daily) | | XProtect threat / Gatekeeper block (high), failed SSH/login (review), scoped to the day |
| known_bad_indicators | workspace watch list + any engine seed missing from it (from memory), runs last | every match is `critical` | watch list unusable; seed id missing (critical) |

## Invariants (what the code guarantees, and where it stops)

- **Read-only on the machine.** No sudo, no kill, no deletes, no config changes, nothing that can raise a password or privacy prompt (`sfltool dumpbtm`, prompting `profiles` variants, `systemsetup`, `osascript` to System Events are never called).
  - Writes go only to `$MINERU_HOME/security/` (by `init` and `approve`) and `$MINERU_HOME/cache/security-scan/`.
  - Never run `git`: a repo's own config can make it execute programs (`gpg.program`, fsmonitor).
- **External commands run safely.** Every child process:
  - runs by absolute path (never found through PATH), from `/`, with a fixed minimal environment (`PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`, `USER`);
  - runs under `run_with_deadline` (TERM, then KILL, then abandon a child stuck in the kernel);
  - in the case of `sqlite3`, gets `-init /dev/null`.
- **Removable volumes.** `is_on_removable_volume` decides from path text and symlink text:
  - it resolves components literally with lstat/readlink, applying `..` after links as the kernel does, and judges each resolved prefix with the `/System/Volumes/Data` firmlink stripped (so `/System/Volumes/Data/../Data/Volumes/x` is a volume);
  - it stops as soon as the resolved prefix is under `/Volumes` (internal system volumes such as `/System/Volumes/Preboot` are not removable), and treats loops and errors as removable.
  - Callers check it before any stat, open, list, hash, or codesign, so nothing resolving onto a removable volume is touched. Deciding does lstat path components that are not on a volume.
  - Walks and globs never follow symlinks (`local_walk`). Watch-list globs must have two or more literal components and cannot reach `/Volumes` or `/System/Volumes`.
- **Bounded, with one caveat.** Each scan step runs in a daemon thread under min(its deadline, what is left of `SCAN_TOTAL_BUDGET_SECONDS`), and budget plus reserve stay below the trigger's 600 s ceiling (a test checks).
  - A stuck or slow step is abandoned and reported, and the partial report is still written.
  - The caveat: a thread can only be abandoned between Python bytecodes. A C-level loop that never releases the interpreter (for example a backtracking regular expression) would block every thread. That is why watch-list matching is literal substring only and no untrusted pattern is ever compiled.
- **Executables are fully hashed.** Scripts and programs that hooks and launchd jobs run, and privileged helpers, are stream-hashed with no size cap (`sha256_of_executable`: regular files only, O_NOFOLLOW/O_NONBLOCK, never on a removable volume, 30 s per file); running out of time is a collector error, never a size-only pass. Other compared content keeps the 4 MB cap (`oversize:<size>`).
- **Identity never contains volatile values.** No PIDs, no ephemeral ports, no rotating addresses, version folders collapsed in paths, versions and mtimes in `info`. Two back-to-back runs must be quiet.
- **Observational collectors do not report `removed`** (listeners, processes, outbound, exposure).
  - Apple daemons are exempt from the network inventories only when the resolved path is under `config.SIP_PROTECTED_DAEMON_PREFIXES` AND codesign says Apple platform binary.
  - Anything else under those prefixes is reported `high`.
- **No secrets stored.** Every stored command line, argv, URL, plist env value, rc line, crontab line, and key option goes through `redaction` (at any length; see its docstring), with a digest of the original kept for comparison.
  - MCP servers keep the launcher basename, runtime-fetch flag, package/script when unambiguous, env KEY names, redacted URL, and an argument digest.
  - Credential files: presence, mode, size, mtime only.
  - Known gap: `-p <value>` is redacted only for database and login clients, because for most programs `-p` is a port or path.
- **Untrusted text never shapes output.** Everything from the machine or the web goes through `untrusted_text`: single line, no control, invisible, or Cf characters, no backticks or look-alikes, capped with a hash suffix. In the report's BEGIN/END region it sits inside code spans, and it is sanitized in CLI and log output. Finding ids are always `<letter>-<12 hex>`.
- **Home shown as `~`** in every snapshot field, identities included (`home_paths.tildify_value`).
- **No per-install literals** in this package, its templates, or tests (the engine leak gates scan them).

## Install (into a live workspace)

1. Merge the branch; re-run the install (hydrate). This links `scripts/security_scan`, `scripts/security-scan-tool.sh`, the trigger, `security/` (profile user-data), and `engine/claude-agents/*.md` into `.claude/agents/`, and renders `recurring/security-scan.md` and the launchd plist.
2. `mkdir -p <profile>/briefs_security logs/security-scan` (re-hydrate links `briefs_security`).
3. Confirm that no `.claude/settings.json` in the workspace, in `cache/security-scan/agent-home/` (keep that folder empty), or in the git repository root above the workspace sets any of `permissions`, `hooks`, `apiKeyHelper`, `statusLine`, `enabledPlugins`, `mcpServers`, and that any `env` block holds only what the installer writes (`MINERU_HOME`, `MINERU_PROFILE`, `MINERU_KEYCHAIN_ACCOUNT`, `MINERU_INJECT_QUEUE_DIR`, `MINERU_BROWSER_PORT`, `MINERU_BROWSER_PID_FILE`, `MINERU_LAUNCHD_PREFIX`, `LAUNCHD_LABEL_PREFIX`, and `GOG_ACCOUNT` when the profile pins one) with the installer's values. The trigger refuses to start the agent otherwise and names the offending key in `logs/security-scan/mechanical-<date>.log`. `.claude/settings.local.json` files may stay as they are.
4. `PYTHONPATH=$MINERU_HOME/scripts /usr/bin/python3 -m security_scan init`
5. Copy the rendered plist into `~/Library/LaunchAgents/` and `launchctl bootstrap gui/$(id -u) <plist>`. Requires Claude Code 2.1.259 or later (`--permission-prompts`).

## Adding a collector

1. `collectors/<name>.py` with `collect(context) -> CollectorResult`; build items with `model.make_item` (deterministic `id`, compared `facts`, display-only `info`, `alert_high` when new/changed deserves `high`) and violations with `make_violation`. Run commands only via `bounded_io.run_command`; read files only via `bounded_io` helpers or `removable_volumes.safe_is_*`; store command text only through `redaction`.
2. Register it in `collectors/__init__.py` (order matters if it reads another collector's items); add a deadline override in `config.py` if it needs more than 60 s, keeping it under the total budget.
3. Parser tests in `tests/test_security_scan_parsers.py` on captured, generic output; then `init` and two real scans back to back in a scratch workspace: the second must be quiet.

## Adding an indicator check type

1. `check_<type>(check, context) -> List[str]` in `indicator_checks.py` (evidence strings; raise `IndicatorCheckError` for a malformed check); add it to `CHECKS` and its required fields to `REQUIRED_CHECK_FIELDS` (the agent-write guard validates additions against it, and rejects unknown fields).
2. List it in the `_comment` of `engine/security/indicators.json.template` (the agent reads that list); test it in `tests/test_security_scan_indicators.py`.

## Known limits

- Observational collectors only see what runs at scan time, so the first week brings `added` findings for programs that were simply not running on the `init` day; once approved they stay quiet.
- Login/background items are not collected (needs an admin prompt). Codesign of some root daemons may report `unknown`.
- Public exposure is tested from the Mac itself: it shows what a socket is bound to, not whether the router lets traffic in.
- `auth_events` patterns are heuristic (macOS log wording changes between releases).
- Which FAQ section the agent appends to, and the quality of its judgments, are enforced by instruction only.
