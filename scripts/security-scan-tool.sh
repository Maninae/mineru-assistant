#!/bin/bash
# security-scan-tool.sh — the ONLY executable the security-scan review agent may run.
#
# Accepted forms (anything else is rejected with exit 2, before Python starts):
#   security-scan-tool.sh pending
#   security-scan-tool.sh inspect <finding-id>                 id: [a-z]-[0-9a-f]{12}
#   security-scan-tool.sh check-indicators [--only-new-since YYYY-MM-DD]
#
# - Arguments are validated here with fixed patterns, so the agent's Bash permission rule
#   (a prefix match on this script's path) does not have to be perfect.
# - The scanner runs from / with an emptied environment (env -i): nothing the agent's
#   session exports (PYTHONPATH, DYLD_*, GIT_*) reaches it. MINERU_HOME is derived from
#   this script's own location (<workspace>/scripts/), never taken from the caller.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
WORKSPACE_FROM_LOCATION="$(cd "$(dirname "$0")/.." && pwd)"

reject() {
  echo "security-scan-tool: rejected: $1" >&2
  exit 2
}

case "$#" in
  1) [ "$1" = "pending" ] || [ "$1" = "check-indicators" ] || reject "unknown command" ;;
  2) [ "$1" = "inspect" ] || [ "$1" = "check-indicators" ] || reject "unknown command"
     if [ "$1" = "inspect" ]; then
       [[ "$2" =~ ^[a-z]-[0-9a-f]{12}$ ]] || reject "finding id must be <letter>-<12 hex>"
     else
       reject "check-indicators takes no argument or --only-new-since YYYY-MM-DD"
     fi ;;
  3) [ "$1" = "check-indicators" ] && [ "$2" = "--only-new-since" ] || reject "unknown command"
     [[ "$3" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || reject "date must be YYYY-MM-DD" ;;
  *) reject "wrong number of arguments" ;;
esac

cd / || exit 1
exec /usr/bin/env -i \
  PATH=/usr/bin:/bin:/usr/sbin:/sbin \
  HOME="$HOME" \
  LANG=C LC_ALL=C TERM=dumb \
  MINERU_HOME="$WORKSPACE_FROM_LOCATION" \
  PYTHONPATH="$SCRIPT_DIR" \
  /usr/bin/python3 -m security_scan "$@"
