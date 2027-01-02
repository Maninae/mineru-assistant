# Scripts

Operational scripts and CLI tools.

## Structure

```
scripts/
├── script.py              ← Single-file utilities
├── script.sh
├── tool-name/             ← Multi-file tools (subdirectory)
│   ├── tool-name          ← Entry point
│   ├── *.py               ← Modules
│   ├── lib.py             ← Shared code
│   └── .venv/             ← Dependencies (if needed)
└── firewall/              ← Prompt injection firewall
```

## Current Scripts

| Script | Purpose |
|--------|---------|
| `build_contact_map.py` | Export macOS Contacts to JSON |
| `lookup_contact.py` | Resolve phone/email to contact name |
| `deliver-output.py` | Command line for `lib/outbound/`: send a brief, a line or a photo to every surface that is on (Telegram, web chat). Switch surfaces with `bin/outbound` |
| `outbound_copy.py` | Copy a message its sender already put on Telegram to the other surfaces (the daemon watchdog, `mineru telegram photo`) |
| `telegram_send_video.py` | Same surfaces, one video with a plain caption |
| `telegram_send_photo.py` | Same surfaces, one photo with an HTML caption (plain caption: `deliver-output.py --photo`) |
| `concat-memory.py` | Concatenate memory files for export |
| `collect-daily-sessions.sh` | List daily session files |

## Multi-File Tools

| Tool | Purpose | Entry Point |
|------|---------|-------------|
| `monarch/` | Monarch Money finance CLI | `bin/monarch` → `scripts/monarch/monarch` |
| `firewall/` | Prompt injection screening | Used by `bin/*-firewall` wrappers |
| `health_watchdog/` | 5-minute machine health checks (tccd, memory, hung jobs, missed runs) | `python3 -m health_watchdog` via `health_watchdog/run-health-watchdog.sh` |
| `recovery_doctor/` | After a reboot, power cut, or daemon crash: restart what is down, catch up allowlisted jobs, report interrupted work | `python3 -m recovery_doctor` via `recovery_doctor/run-recovery-doctor.sh` |
| `security_scan/` | Daily read-only security scan: snapshot, diff vs approved baseline, known-bad watch list | `python3 -m security_scan scan\|pending\|approve` via `trigger-security-scan-claude-code.sh` |

## Adding Scripts

- **Single-file**: Just add `scripts/my-script.py`
- **Multi-file**: Create `scripts/my-tool/` with entry point, then symlink from `bin/`

If a tool needs dependencies, create a `.venv` inside its subdirectory.
