#!/bin/bash
# secret_command/run.sh: the script behind Telegram `/secret` (Landline custom_commands). bash 3.2.
#
#   run.sh               list stored secret names
#   run.sh <name>        send a one-time link to the web app's store form
#
# The Python CLI (secret_command.cli) sends exactly one Telegram line and exits 0. Any other exit (it could
# not send, or it crashed before it could) gets one fallback alert here, so /secret is never silent. The
# fallback never repeats the argument: it might be a value typed in the wrong place.
# Runs from the engine root: `python3 -m` puts the cwd first on sys.path, and the daemon's cwd (the
# workspace) must never be able to shadow a module. A crash's exception class (never its message, which
# could quote the argument) goes to command.log.
# Docs: CLAUDE.md beside this file.

set -uo pipefail

WORKSPACE="${MINERU_HOME:-$HOME/.mineru}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
ENGINE_ROOT="$(dirname "$(dirname "$SCRIPT_DIR")")"
PYTHON_BIN="/usr/bin/python3"
DELIVER_BIN="${SECRET_COMMAND_DELIVER_BIN:-$ENGINE_ROOT/scripts/deliver-output.py}"

LOG_DIR="$WORKSPACE/logs/secret-command"

cd "$ENGINE_ROOT" || exit 1
cli_stderr="$(PYTHONPATH="$ENGINE_ROOT:$ENGINE_ROOT/scripts" "$PYTHON_BIN" -m secret_command.cli "$@" 2>&1 >/dev/null)"
cli_exit=$?
if [ "$cli_exit" -ne 0 ]; then
  crash_class="$(printf '%s\n' "$cli_stderr" | tail -n 1 | sed -nE 's/^([A-Za-z_][A-Za-z0-9_.]*(Error|Exception|Exit|Interrupt))(:.*)?$/\1/p')"
  mkdir -p "$LOG_DIR" && chmod 700 "$LOG_DIR"
  ( umask 077; printf '%s\tcrash\t-\texit=%s %s\n' "$(date +%Y-%m-%dT%H:%M:%S%z)" "$cli_exit" "${crash_class:-unknown}" >> "$LOG_DIR/command.log" )
  if ! "$PYTHON_BIN" "$DELIVER_BIN" --source secret-command --raw "⚠️ /secret failed before it could reply (exit $cli_exit). Log: $WORKSPACE/logs/secret-command/command.log" >/dev/null 2>&1; then
    echo "secret_command: ALERT FAILED (cli exit $cli_exit)" >&2
  fi
fi
exit "$cli_exit"
