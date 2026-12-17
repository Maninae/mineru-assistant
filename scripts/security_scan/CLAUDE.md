# scripts/security_scan/ — Daily Security Scan (mechanical half)

A launchd job (`<prefix>.security-scan`, daily 5:15) first runs this package: read-only collectors snapshot the machine, the snapshot is diffed against an owner-approved baseline, a watch list of known-bad traces is evaluated, and a raw report is written. Then a review agent (`engine/recurring/security-scan.md.template`) explains every finding, researches new threats, grows the FAQ and watch list, and decides whether to ping Telegram.

**Python 3.9 only, stdlib only.** launchd runs it under `/usr/bin/python3`: no `X | None`, no `match`, `typing.Optional/List/Dict`. Imports are absolute from `scripts/` (`from security_scan.x import y`), same as `health_watchdog`. After any edit: `for f in $(find scripts/security_scan -name '*.py'); do /usr/bin/python3 -m py_compile "$f"; done`.

## Run it

```bash
PYTHONPATH=$MINERU_HOME/scripts /usr/bin/python3 -m security_scan scan        # what the trigger runs
PYTHONPATH=$MINERU_HOME/scripts /usr/bin/python3 -m security_scan pending     # what differs from the baseline
PYTHONPATH=$MINERU_HOME/scripts /usr/bin/python3 -m security_scan approve --id <finding-id> --note "why"
MINERU_HOME=~/scratch/x PYTHONPATH=scripts /usr/bin/python3 -m security_scan scan   # dry workspace for testing
```

`scan` exits 0 even with findings (non-zero only if it could not run). Optional per-install config `$MINERU_HOME/config/security-scan.json`: `project_roots` (default `~/Developer` and `$MINERU_HOME`), `project_walk_max_depth` (default 5); env `MINERU_SECURITY_SCAN_ROOTS` (path-separated) overrides the roots.

## Architecture

```
__main__.py              CLI: scan | pending | approve; ends with os._exit (a stuck thread cannot block exit)
scan_pipeline.py         seed templates -> shared context -> collectors -> snapshot -> baseline -> findings -> report -> retention
   ├── machine_context.py     shared state handed to collectors (process table, sockets, project walk, results so far)
   ├── process_inventory.py   ps -> pid:executable; codesign -> signer class; version-folder normalization for identity
   ├── socket_table.py        netstat -anv (all users' sockets, no sudo) -> rows; bind scope; ephemeral ports
   ├── project_tree.py        ONE bounded walk of the project roots (agent files, .git/config, .env, venvs)
   ├── collector_runner.py    each unit of work in a daemon thread under a deadline; hang/crash -> error
   ├── collectors/            one module per collector, `collect(context) -> CollectorResult`; registry + order in __init__.py
   ├── indicator_checks.py    the eight watch-list check types
   ├── diffing.py             baseline vs snapshot -> findings (pure)
   ├── baseline_store.py      create / seed-new-collector / approve (pure; approve is the only path that changes approved items)
   ├── report_markdown.py     raw report JSON -> Markdown (pure)
   ├── workspace_files.py     paths, atomic writes, template seeding, retention via the `trash` CLI
   ├── agent_config_parsing.py / agent_tree_hashing.py   hooks, MCP, VS Code tasks; skill-folder hashing
   ├── bounded_io.py          bounded commands (health_watchdog.subprocess_deadline), hashing, bounded reads
   ├── model.py               item / finding shapes and enums
   └── config.py              every deadline, limit, path rule, and closed constant set
```

| Collector | Identity (what makes a finding) | High when new/changed |
|---|---|---|
| network_listeners | protocol, executable, port (high ports = `ephemeral`), scope | bound to LAN/all interfaces |
| persistence | launchd plists (3 dirs), crontab lines, privileged helpers, system extensions | always |
| shell_startup | rc file hashes; remote-execution lines | always |
| ssh_remote_access | authorized key fingerprints, ssh config hash, private key modes, remote-access ports | new key, port open |
| agent_configuration | hooks, status line, MCP servers, plugin hooks/marketplaces, Cursor rules, folder-open tasks, setup.js; skills/commands/agents/plugins (review) | hooks, MCP, repo files |
| git_remotes | remote host/owner | review |
| python_startup_hooks | `.pth` name + sha256 (only files with `import` lines) | always |
| platform_posture | SIP, Gatekeeper, FileVault, firewall, stealth, macOS version, admins, auto-login, guest, XProtect | a protection now off |
| tailscale_state | served ports, SSH, shields-up, self tags, peers (node id) | serve ports, SSH on |
| public_exposure | port answering on own global IPv6 / LAN IPv4 | Tailscale-served ports |
| processes | network-facing executable + signer; hidden-home executables; deleted executables | unsigned, ad hoc outside Homebrew, hidden-home |
| outbound_connections | executable with established outbound TCP | review |
| credential_files | path -> mode (contents never read) | review (violations are high) |
| privacy_grants | TCC db + service + client (+ target) -> auth | FDA / Accessibility / Screen / Input allowed |
| installed_software | apps (signer fact), brew formulae/casks/taps, global npm, browser extensions; versions info-only | review |
| network_settings | DNS servers, proxies, /etc/hosts, /etc/resolver, trust overrides | always |
| auth_events | none (counts change daily): today-scoped violations only | XProtect threat, Gatekeeper block |
| known_bad_indicators | `security/indicators.json`, runs last | every match is `critical` |

## Invariants

- **Read-only on the machine.** No sudo, no kill, no deletes, no config changes, nothing that can raise a password or privacy prompt (`sfltool dumpbtm`, prompting `profiles` variants, `systemsetup`, `osascript` to System Events are never called). Writes go only to `$MINERU_HOME/security/` and `$MINERU_HOME/cache/security-scan/`.
- **Nothing can hang the scan.** Every command runs through `run_with_deadline` (TERM, KILL, abandon); every collector and each shared-context step runs in a daemon thread under a deadline. A hung, crashed, or failed collector is a `collector_error` finding and its section is marked incomplete (no `removed` findings for it that day).
- **Identity never contains volatile values.** No PIDs, no ephemeral ports, no rotating addresses, versions collapsed in paths, versions and mtimes in `info` (shown, never compared). Two back-to-back runs must be quiet; if they are not, fix identity, not the baseline.
- **Observational collectors do not report `removed`** (`report_removed=False`: listeners, processes, outbound, exposure): a program not running at 5:15 is not news.
- **No secrets stored.** Credential files: presence, mode, size, mtime only. MCP servers: env KEY names, argument hash, URL without query. Hook commands are stored (bounded) because the reviewer must read them.
- **No per-install literals** in this package, its templates, or tests (the engine leak gates scan them). Snapshots show home as `~`.

## Trust rules: who writes which file

| File | Written by | How |
|---|---|---|
| `security/baseline.json` | first `scan` (creation); `scan` may add a section for a collector the baseline has never had; otherwise ONLY `approve` | `approve` is run by the owner, or by the agent in an interactive session when the owner says so; never by the scheduled job |
| `security/indicators.json` | seeded from `engine/security/indicators.json.template`; then the review agent ADDS entries | never removed or weakened without the owner |
| `security/SECURITY-FAQ.md` | seeded from `engine/security/SECURITY-FAQ.md.template`; then the review agent appends/amends | never deleted |
| `cache/security-scan/` | the scanner (snapshots + raw reports, newest 30 dates; first-seen dates) | old files go to the Trash via `trash` |

`approve --all` never includes indicator matches (they need `--id`); collector errors cannot be approved. `security/` is a private user-data dir: the installer links it into the profile (`DEFAULT_USER_DATA_DIRS`), never into the engine.

## Adding a collector

1. `collectors/<name>.py` with `collect(context) -> CollectorResult`; build items with `model.make_item` (deterministic `id`, compared `facts`, display-only `info`, `alert_high` when new/changed deserves `high`), and violations with `make_violation`. Run commands only via `bounded_io.run_command`; record unreadable sub-sources in `failed_sources`.
2. Register it in `collectors/__init__.py` (order matters if it reads another collector's items); add a deadline override in `config.py` if it needs more than 60 s.
3. Parser tests in `tests/test_security_scan_parsers.py` on captured, generic output; then run two real scans back to back and make sure the second is quiet.

## Adding an indicator check type

1. `check_<type>(check, context) -> List[str]` in `indicator_checks.py` (evidence strings; raise `IndicatorCheckError` for a malformed check), and add it to `CHECKS`.
2. List it in the `_comment` of `engine/security/indicators.json.template` (the agent reads that list) and in the review instructions if needed; test it in `tests/test_security_scan_indicators.py`.

## Known limits

- Observational collectors (listeners, processes, outbound) only see what runs at scan time, so the first week brings `added` findings for programs that were simply not running on day one; once approved they stay quiet (absence is never reported).
- Login/background items are not collected (needs an admin prompt). Root-owned sockets are visible via netstat, but codesign of some root daemons may report `unknown`.
- Public exposure is tested from the Mac itself: it shows what a socket is bound to, not whether the router lets traffic in.
- `auth_events` patterns are heuristic (macOS log wording changes between releases); it reports counts and samples for the agent to read.
