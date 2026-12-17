# scripts/security_scan/ — Daily Security Scan (mechanical half)

A launchd job (`<prefix>.security-scan`, daily 5:15) runs `scripts/trigger-security-scan-claude-code.sh`: this package scans the machine read-only, diffs the snapshot against an owner-approved baseline, evaluates a watch list of known-bad traces, and writes a raw report; then a review agent (`engine/recurring/security-scan.md.template`) explains the findings, researches new threats, and decides whether to ping Telegram; then a guard (`verify-agent-writes`) restores any trust file the agent changed against the rules.

**Python 3.9 only, stdlib only.** launchd runs it under `/usr/bin/python3`: no `X | None`, no `match`, `typing.Optional/List/Dict`. Imports are absolute from `scripts/` (`from security_scan.x import y`), same as `health_watchdog`. After any edit: `for f in $(find scripts/security_scan -name '*.py'); do /usr/bin/python3 -m py_compile "$f"; done`.

## Commands

`SCAN` = `PYTHONPATH=$MINERU_HOME/scripts /usr/bin/python3 -m security_scan`.

| Command | What it does | Who runs it |
|---|---|---|
| `SCAN init [--force-reinit --note "why"]` | Seeds `security/SECURITY-FAQ.md` and `security/indicators.json` from `engine/security/` if absent, scans, and CREATES `baseline.json` (with its integrity header) plus the first `approvals.log` line. Refuses if a baseline exists unless `--force-reinit` with a note. The only creator of a baseline. | The owner, once at install (or to rebuild) |
| `SCAN scan` | Collects, writes the snapshot and raw report. Never writes the baseline or seeds anything. Exit 0 with findings; 3 when the baseline is missing/unusable (report = one critical finding, nothing compared). | The trigger |
| `SCAN pending` | Lists approvable findings vs the newest snapshot. | Anyone |
| `SCAN approve --id <id>... \| --all --note "why"` | Folds findings into the baseline, restamps the integrity header, appends `approvals.log`, appends the note to the FAQ's "Owner-confirmed notes". `--all` skips indicator matches; collector errors and baseline-integrity findings cannot be approved. | The owner (the agent only in an interactive session when told to) |
| `SCAN inspect <finding-id>` | Read-only investigation of one finding in today's raw report, without a shell: file facts, sha256, signature, owning package/app/formula, git log, redacted plist, live processes, snapshot history. Id must match `^[a-z]-[0-9a-f]{12}$` and exist in today's report. | The review agent |
| `SCAN check-indicators [--only-new-since YYYY-MM-DD]` | Evaluates watch-list entries against the machine now (sanitized output). | The review agent, after adding entries |
| `SCAN verify-agent-writes --backup <dir>` | After the agent step: compares the trust files with the run's backup, restores violations, writes `guard-report.json/.md`, exits 1 if anything was restored. | The trigger |

Optional per-install config `$MINERU_HOME/config/security-scan.json`: `project_roots` (default `~/Developer` and `$MINERU_HOME`), `project_walk_max_depth` (default 5); env `MINERU_SECURITY_SCAN_ROOTS` (path-separated) overrides the roots.

## Trust model: who may write which file, and what enforces it

| File | Allowed writers | Enforced by |
|---|---|---|
| `security/baseline.json` | `init` (create), `approve` (change). Never `scan`, never the agent. | Integrity header (per-section item counts) + `approvals.log` recording the sha256 of every baseline `init`/`approve` wrote: any other edit, deletion, emptying, or removed section is a CRITICAL finding on the next scan. During the agent step the file is 0444 and `verify-agent-writes` restores it if it changed. |
| `security/approvals.log` | `init`, `approve` (append-only JSON lines: date, event, ids, note, baseline sha256, section counts) | Missing log = critical; 0444 + byte comparison during the agent step |
| `security/indicators.json` | Seeded by `init`; the agent may only ADD valid entries | Missing/malformed during `scan` = critical (engine seed list used in memory, nothing written); guard restores the file if an existing entry was removed or changed or an addition is invalid |
| `security/SECURITY-FAQ.md` | Seeded by `init`; the agent appends under "Threats to watch for" and "Proposed by the agent (unconfirmed)"; only `approve --note` writes "Owner-confirmed notes" | Guard restores the file if the confirmed section changed or any existing line was removed |
| `cache/security-scan/` | The scanner (snapshots, raw reports: newest 30 dates; first-seen dates), the trigger (guard backups: newest 30 runs), the agent (Telegram text) | Old files go to the Trash via `trash` |

`security/` is a private user-data dir: the installer links it into the profile (`DEFAULT_USER_DATA_DIRS`), never into the engine.

## Architecture

```
__main__.py              CLI (table above); ends with os._exit so a stuck collector thread cannot block exit
scan_pipeline.py         init | scan: baseline check -> shared context -> collectors (one time budget) -> snapshot -> findings -> report
   ├── machine_context.py     shared state for collectors (process table, sockets, project walk, results, budget)
   ├── collector_runner.py    each step in a daemon thread under min(deadline, remaining budget); hang/crash/skip -> error
   ├── collectors/            one module per collector, `collect(context) -> CollectorResult`; registry + order in __init__.py
   ├── process_inventory.py   ps -> pid:executable; codesign -> signer class; version-folder normalization for identity
   ├── socket_table.py        netstat -anv (all users' sockets, no sudo) -> rows; bind scope; ephemeral ports
   ├── project_tree.py        ONE bounded walk of the project roots (agent files, .git/config, .env, venvs)
   ├── referenced_scripts.py  the local scripts hook commands and launchd jobs execute -> hashed items
   ├── indicator_checks.py    the eight watch-list check types and their required fields
   ├── diffing.py             baseline vs snapshot -> findings (pure)
   ├── baseline_store.py      create (init) / approve (pure)
   ├── baseline_integrity.py  integrity header, approvals.log, integrity findings
   ├── report_payload.py      raw report JSON (source of truth)
   ├── report_markdown.py     JSON -> Markdown view: fixed notice, untrusted data only inside code spans in a BEGIN/END region
   ├── investigation.py       `inspect` (argument lists only, sanitized output)
   ├── live_indicator_check.py  `check-indicators`
   ├── agent_write_guard.py   `verify-agent-writes`
   ├── faq_sections.py        FAQ section parsing; the owner-note writer
   ├── redaction.py           the ONE redaction function for commands, argv, URLs, env values
   ├── untrusted_text.py      the ONE sanitizer for anything rendered or printed; safe finding-id alphabet
   ├── home_paths.py          home shown as `~` in every snapshot field, ids included
   ├── removable_volumes.py / local_walk.py   never touch /Volumes; walk and glob without following symlinks
   ├── bounded_io.py          bounded commands (health_watchdog.subprocess_deadline), guarded hashing and reads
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
| git_remotes | remote host/owner | review | |
| python_startup_hooks | `.pth` name + sha256 (only files with `import` lines) | always | |
| platform_posture | SIP, Gatekeeper, FileVault, firewall, stealth, macOS version, admins, auto-login, guest, XProtect | a protection now off | SIP/Gatekeeper/FileVault/firewall off, auto-login, guest, admin member without user record (high); stealth off (review) |
| tailscale_state | served ports, SSH, shields-up, self tags, peers (node id) | serve ports, SSH on | Funnel enabled; node-level serve on 443 |
| public_exposure | port answering on own global IPv6 / LAN IPv4 | Tailscale-served ports | any port answering on a global IPv6 address |
| processes | network-facing executable + signer; hidden-home executables; deleted executables | unsigned, ad hoc outside Homebrew, hidden-home | runs from /tmp, ~/Downloads, /Users/Shared; runs from a removable volume (review) |
| outbound_connections | executable with established outbound TCP | review | |
| credential_files | path -> mode (contents never read) | review | readable by group/others |
| privacy_grants | TCC db + service + client (+ target) -> auth | FDA / Accessibility / Screen / Input allowed | |
| installed_software | apps (signer fact), brew formulae/casks/taps, global npm, browser extensions; versions info-only | review | |
| network_settings | DNS servers, proxies, /etc/hosts, /etc/resolver, trust overrides | always | |
| auth_events | none (counts change daily) | | XProtect threat / Gatekeeper block (high), failed SSH/login (review), scoped to the day |
| known_bad_indicators | `security/indicators.json`, runs last | every match is `critical` | watch list unusable (critical) |

## Invariants

- **Read-only on the machine.** No sudo, no kill, no deletes, no config changes, nothing that can raise a password or privacy prompt (`sfltool dumpbtm`, prompting `profiles` variants, `systemsetup`, `osascript` to System Events are never called). Writes go only to `$MINERU_HOME/security/` (by `init`/`approve`) and `$MINERU_HOME/cache/security-scan/`.
- **Never touch a removable volume.** Nothing under `/Volumes/` is stat'ed, listed, opened, hashed, or code-signed, including through symlinks (`removable_volumes.lands_on_removable_volume` decides from path strings and link text). Walks and globs never follow symlinks (`local_walk`). Programs found there are recorded by path string only.
- **Nothing can hang the scan.** Every command runs through `run_with_deadline` (TERM, KILL, abandon); every step runs in a daemon thread under min(its deadline, what is left of `SCAN_TOTAL_BUDGET_SECONDS`). Budget + reserve stay below the trigger's `SECURITY_SCAN_STEP_TIMEOUT_SECONDS` (a test checks). Skipped or failed steps are collector errors and the partial report is still written.
- **Identity never contains volatile values.** No PIDs, no ephemeral ports, no rotating addresses, version folders collapsed in paths, versions and mtimes in `info`. Two back-to-back runs must be quiet; if they are not, fix identity, not the baseline.
- **Observational collectors do not report `removed`** (listeners, processes, outbound, exposure).
- **No secrets stored.** Every stored command line, argv, URL, plist env value, rc line, crontab line, and key option goes through `redaction.redact_text`, with a digest of the original kept for comparison. MCP servers keep only the launcher basename, runtime-fetch flag, package/script when unambiguous, env KEY names, redacted URL, and an argument digest. Credential files: presence, mode, size, mtime only.
- **Untrusted text never shapes output.** Everything from the machine or the web is rendered through `untrusted_text` (single line, no backticks or control characters, capped with a hash suffix) inside code spans in the report's BEGIN/END region, and sanitized in CLI and log output. Finding ids are always `<letter>-<12 hex>`.
- **Home shown as `~`** in every snapshot field, identities included (`home_paths.tildify_value`).
- **No per-install literals** in this package, its templates, or tests (the engine leak gates scan them).

## Adding a collector

1. `collectors/<name>.py` with `collect(context) -> CollectorResult`; build items with `model.make_item` (deterministic `id`, compared `facts`, display-only `info`, `alert_high` when new/changed deserves `high`) and violations with `make_violation`. Run commands only via `bounded_io.run_command`; read files only via `bounded_io` helpers or `removable_volumes.safe_is_*`; store command text only through `redaction`.
2. Register it in `collectors/__init__.py` (order matters if it reads another collector's items); add a deadline override in `config.py` if it needs more than 60 s, keeping it under the total budget.
3. Parser tests in `tests/test_security_scan_parsers.py` on captured, generic output; then `init` and two real scans back to back in a scratch workspace: the second must be quiet.

## Adding an indicator check type

1. `check_<type>(check, context) -> List[str]` in `indicator_checks.py` (evidence strings; raise `IndicatorCheckError` for a malformed check); add it to `CHECKS` and its required fields to `REQUIRED_CHECK_FIELDS` (the agent-write guard validates additions against it).
2. List it in the `_comment` of `engine/security/indicators.json.template` (the agent reads that list); test it in `tests/test_security_scan_indicators.py`.

## Known limits

- Observational collectors only see what runs at scan time, so the first week brings `added` findings for programs that were simply not running on the `init` day; once approved they stay quiet.
- Login/background items are not collected (needs an admin prompt). Codesign of some root daemons may report `unknown`.
- Public exposure is tested from the Mac itself: it shows what a socket is bound to, not whether the router lets traffic in.
- `auth_events` patterns are heuristic (macOS log wording changes between releases).
- The guard compares files after the agent step; it cannot stop the agent from reading files or from sending a Telegram message. Telegram delivery stays governed by the instruction file.
