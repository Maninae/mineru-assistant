# Architecture

How a running assistant is assembled from this engine and a private workspace. The README stays about using it; this file is about how it is built.

## Two repos, one install

A running assistant is two repos: this public engine and your private workspace.

```mermaid
graph LR
  E["mineru-assistant<br/>(public engine)<br/>CLI · services · {{VAR}} templates"]
  P["your workspace<br/>(private)<br/>profile · memory · secrets"]
  H(["mineru profile install"])
  R["MINERU_HOME (~/.mineru)<br/>engine symlinked · templates rendered · data linked"]
  E --> H
  P --> H
  H --> R
```

`mineru profile install` walks `engine/`, symlinks the runtime code into your `MINERU_HOME`, links your private data in, and renders every charter and prompt template from your profile's values (`{{PERSONA_NAME}}`, `{{USER_NAME}}`, `{{MEMORY_ROOT}}`, ...). Editing a rendered file is ephemeral; a lasting change goes to the engine template (generic) or a per-profile override (personal), then you re-install.

- **Engine / profile split**: one shared public engine, one private per-operator workspace. Personal data never enters this repo.
- **Multi-profile**: several independent assistants (yours, a family member's) run on one machine, each with its own persona, memory, secrets, and bot.
- **No hardcoded paths**: every per-host value resolves from `MINERU_HOME` (default `~/.mineru`); each connector reads its own `MINERU_*` variables next to the code it configures.
- **Starter jobs**: the recurring jobs under `engine/recurring/` are a generalizable set you keep, drop, or fork, not a fixed cron.

## Several installs on one Mac

Two installs under one macOS user each get their own root, and the install renders everything that names a root, an account, a label, or a port from that root's profile:

- `profile init` in an empty root makes the profile own it (`runtime_root: shared`), picks free `webapp_port` / `browser_port` values by scanning the other installs (`mineru_cli/profile/machine_census.py`), writes starter template extras and the daemon's `landline.json`, and links `<root>/engine`.
- Every launchd plist exports the install's browser port and pid file, puts `<root>/bin` first on `PATH`, and (when configured) `GOG_ACCOUNT` and `CLAUDE_CONFIG_DIR`; the daemon and web app also export the label prefix.
- `<root>/.claude/settings.json` (action kind `MERGE_SETTINGS`, `mineru_cli/install/session_settings.py`) gives interactive and headless sessions the same identity; engine keys are merged in, nothing else is touched.
- Scripts that still default to the `mineru` Keychain account warn when `MINERU_HOME` names another root (`lib/keychain_account.py`, `lib/keychain_account.sh`).

What stays shared (Messages, the login Keychain, the gog token store, TCC grants) and the step-by-step setup: [docs/second-install.md](docs/second-install.md).

The install verb was called `hydrate` before 2026-09-16; the old name still works as a hidden alias for about 90 days.

## Layout

| Path | What lives here |
|------|-----------------|
| `mineru_cli/` | CLI package: verbs, wrappers, profile resolution, install, cron |
| `browser/` | Playwright browser-automation server |
| `app/` | tailnet-only web UI, read-only except answer notes |
| `bin/`, `bin_shims/` | user-facing shell wrappers |
| `scripts/` | firewall, delivery, memory tooling, and other helpers |
| `lib/` | shared library modules; `lib/outbound/` sends every message to the owner (see its `CLAUDE.md`) |
| `engine/` | install input: `charter/` `prompts/` `recurring/` `launchd/` templates; `security/` seeds for the security scan's FAQ and watch list |
| `tests/`, `fixtures/` | pytest suite plus a public synthetic profile for the install rehearsal |

## Keeping the engine operator-agnostic

A hygiene test renders every shipped template against a synthetic profile and fails if a template hardcodes a personal string or leaves an unrendered `{{marker}}`. A companion gate scans the code, tests, and shipping configs the same way. To enforce your own values, list them one per line in `$MINERU_HOME/config/banned-literals.txt` (format: `engine/config/banned-literals.example.txt`); the gates read it automatically and the pytest header reports how many loaded. Extras can be passed as a comma-separated `MINERU_BANNED_LITERALS`.
