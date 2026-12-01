#!/bin/bash
# Restart the Mineru Telegram daemon (Landline).
#
# Thin wrapper: exports Mineru's environment and delegates to the Landline
# repo's deploy/restart.sh, which runs the same gates as the old in-tree
# script (compile-check, import gate, full pytest suite, continuation write,
# launchctl bootout/bootstrap).
#
# Usage:
#   $MINERU_HOME/bin/restart-daemon.sh                       # full gates
#   $MINERU_HOME/bin/restart-daemon.sh --skip-tests          # fast iteration
#   $MINERU_HOME/bin/restart-daemon.sh "custom continuation" # message Claude sees
#
# All four LANDLINE_* seams are env-overridable (defaults derive from
# MINERU_HOME / LAUNCHD_LABEL_PREFIX); export them yourself to point at a
# non-default workspace, sibling repo, or launchd label.
set -euo pipefail

export LANDLINE_WORKSPACE="${LANDLINE_WORKSPACE:-${MINERU_HOME:-$HOME/.mineru}}"
export LANDLINE_REPO="${LANDLINE_REPO:-$HOME/Developer/claude-landline}"
# Label prefix: LAUNCHD_LABEL_PREFIX (with trailing dot) wins, then
# MINERU_LAUNCHD_PREFIX (no dot), then the framework default. Both are
# exported by the daemon plist and the install's .claude/settings.json, so
# a second install restarts ITS daemon, never the first install's.
if [ -n "${LAUNCHD_LABEL_PREFIX:-}" ]; then
  _label_prefix="$LAUNCHD_LABEL_PREFIX"
elif [ -n "${MINERU_LAUNCHD_PREFIX:-}" ]; then
  _label_prefix="${MINERU_LAUNCHD_PREFIX}."
else
  _label_prefix="com.mineru."
  _default_home="$HOME/.mineru"
  if [ -n "${MINERU_HOME:-}" ] && [ "${MINERU_HOME%/}" != "$_default_home" ]; then
    echo "warning: restart-daemon.sh: no LAUNCHD_LABEL_PREFIX / MINERU_LAUNCHD_PREFIX set while MINERU_HOME=$MINERU_HOME; falling back to com.mineru. (the default install's daemon)" >&2
  fi
fi
export LANDLINE_LABEL="${LANDLINE_LABEL:-${_label_prefix}telegram-daemon}"
export LANDLINE_PLIST="${LANDLINE_PLIST:-$HOME/Library/LaunchAgents/${LANDLINE_LABEL}.plist}"

exec "$LANDLINE_REPO/deploy/restart.sh" "$@"
