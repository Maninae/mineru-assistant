# Running a second install on the same Mac

Two assistants (each with its own Telegram bot, daemon, workspace, Keychain namespace, launchd labels, and ports) can run side by side under ONE macOS user. The separation is organisational: each install acts only on its own state by default. It is not a secrecy boundary; both run as the same user and can read each other's files.

## The supported layout

Each install is its own root. The first profile created in a root owns it.

| Path | What it is |
|------|------------|
| `<root>` | `MINERU_HOME` for this install, e.g. `~/.assistant-two` (any absolute path; never inside another install) |
| `<root>/profiles/<name>/` | the private profile: `profile.yaml`, `connectors.yaml`, `landline.json`, memory, briefs |
| `<root>/engine` | symlink to the engine checkout's `engine/` (created by `profile init`) |
| everything else | rendered or linked by `mineru profile install --target <root> --apply` |

`profile init` in an empty root writes `workspace_absolute: <root>` and `runtime_root: shared`, picks a `webapp_port` and `browser_port` no other install on the machine claims, writes neutral starter values for the `user_*` / `persona_*` extras the templates need, and writes the daemon's `landline.json` (Keychain account and label prefix = the profile name). Later profiles created inside the same root keep their own `profiles/<name>/` workspace instead.

## Standing one up

Run these in a terminal, with the engine checkout's `mineru` (e.g. `<engine-checkout>/.venv/bin/mineru`).

1. Scaffold and install (`setup` runs `profile init`, then `profile install --apply`, then prints the Keychain checklist):

   ```
   export MINERU_HOME="$HOME/.assistant-two"
   mkdir -p "$MINERU_HOME"
   mineru setup \
     --name two \
     --persona "Two" \
     --owner-new-handle two-owner \
     --owner-new-display "Owner Name" \
     --owner-new-telegram 123456789 \
     --timezone America/Los_Angeles \
     --no-input
   ```

2. Edit `$MINERU_HOME/profiles/two/connectors.yaml` (replace every `REPLACE_ME__*`) and the starter extras in `profile.yaml`. Optional keys:
   - `google_account: someone@example.com` pins every `gog-firewall` call (see below);
   - `claude_config_dir: /Users/<you>/.claude-two` gives this install its own Claude Code config (see below).

   Then re-render: `mineru profile install --target "$MINERU_HOME" --apply`.

3. Keychain items, under the profile's account (`keychain_account`, here `two`). The human creates the bot with BotFather and types each value; nothing is written to disk:

   ```
   security add-generic-password -a two -s telegram-bot-token -w -U
   security add-generic-password -a two -s telegram-chat-id -w -U
   mineru access sync --profile two --apply
   ```

   `-w` with no value prompts for it. `access sync` writes the Telegram allowlist (`telegram-allowed-chat-ids`). The web app's passphrase and Web Push slots are `two-webapp-passphrase-hash` / `two-webpush-vapid-private` (`app-deploy/` has the helpers).

4. Google (optional): `gog auth add someone@example.com` once, by the human. The token store is shared, so after this step BOTH installs need their account pinned (the first install too, if it uses gog).

5. Load the jobs you want. Rendered plists are in `$MINERU_HOME/launchd/`, labelled `com.two.*`:

   ```
   cp "$MINERU_HOME/launchd/com.two.telegram-daemon.plist" ~/Library/LaunchAgents/
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.two.telegram-daemon.plist
   ```

   Repeat for `webapp`, `health-watchdog`, `daemon-watchdog`, and any scheduled job. Jobs listed in `cron.yaml` use `mineru cron install`.

## What each install gets from where

| Value | Plists (daemon, jobs, watchdog) | Web app plist | `<root>/.claude/settings.json` |
|-------|------|------|------|
| `MINERU_HOME`, `MINERU_KEYCHAIN_ACCOUNT`, `MINERU_INJECT_QUEUE_DIR` | yes | home only | yes |
| `MINERU_BROWSER_PORT`, `MINERU_BROWSER_PID_FILE` | yes | yes | yes |
| `LAUNCHD_LABEL_PREFIX` (with dot) | daemon | yes | yes |
| `GOG_ACCOUNT` | when `google_account` is set | no | when set |
| `CLAUDE_CONFIG_DIR` | when `claude_config_dir` is set | no | never (Claude Code ignores it there) |
| `PATH` | `<root>/bin` first | inherited | inherited |

- `.claude/settings.json` is merged, not overwritten: the engine sets its own `env` keys and never removes anything else. Claude Code applies a project file's `env` once the folder is trusted, so accept the trust prompt on the first interactive `claude` run in the root.
- Interactive sessions keep the shell's `PATH`, so a bare `msearch` may resolve to the first install's `~/.local/bin` link. The charter files call tools by full path (`<root>/bin/...`); do the same by hand.
- A script started with no `MINERU_KEYCHAIN_ACCOUNT` while `MINERU_HOME` names a non-default root warns on stderr before falling back to `mineru`.

## Claude Code config (`claude_config_dir`)

Without it, both installs share `~/.claude`: the same login, global instructions, and personal skills. With it:

- the daemon and every job plist export `CLAUDE_CONFIG_DIR`, and the daemon also gets `LANDLINE_CC_PROJECT_DIR` (where its transcripts live under that dir);
- the root's `.claude/settings.json` gains `claudeMdExcludes: ["<home>/.claude/**"]`, so the parent-folder walk from the root cannot load the first user's `~/.claude/CLAUDE.md` or rules;
- interactive sessions must be launched with it set: `CLAUDE_CONFIG_DIR="/Users/<you>/.claude-two" claude` (an alias works). Project settings cannot set it.
- Log in once inside that config: run `claude` with the variable set and complete `/login`. Claude Code's own docs cover where credentials are stored for a non-default config dir.

## Shared per macOS user (cannot be separated)

| Shared thing | Consequence |
|------|------|
| Messages database (`~/Library/Messages/chat.db`) | One Apple ID's texts. `profile init` sets `imessage_enabled: false` when another install exists; flip it only if that is intended. |
| Login Keychain | One keychain; installs are separated by account name only. |
| `gog` token store | Every authorized Google account is visible to both; pin with `google_account`. |
| TCC grants (Full Disk Access, Automation, Screen Recording) | Granted per binary, so both installs share them. |
| Claude Code login | Shared unless `claude_config_dir` is set. |
| `~/.local/bin` links | Point at whichever install created them. |

## Verify isolation afterwards

```
plutil -lint "$MINERU_HOME"/launchd/*.plist
plutil -extract EnvironmentVariables json -o - "$MINERU_HOME/launchd/com.two.telegram-daemon.plist"
cat "$MINERU_HOME/.claude/settings.json"
grep -rl "$HOME/.mineru" "$MINERU_HOME"/*.md "$MINERU_HOME"/launchd "$MINERU_HOME"/prompts   # expect nothing
MINERU_HOME="$MINERU_HOME" MINERU_BROWSER_PORT=<browser_port> "$MINERU_HOME/bin/browser" action=status
launchctl list | grep com.two.
```

The engine test `tests/test_two_root_isolation.py` builds two roots through the CLI and checks the same properties.
