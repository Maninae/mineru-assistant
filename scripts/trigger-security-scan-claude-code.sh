#!/bin/bash
# trigger-security-scan-claude-code.sh
# Daily security scan. Called by launchd at 5:15 AM.
#
# 1. Mechanical scan (scripts/security_scan, plain Python, read-only on the machine):
#    snapshot + diff against the approved baseline -> cache/security-scan/raw/.
#    Capped at SECURITY_SCAN_STEP_TIMEOUT_SECONDS; output goes to logs/security-scan/mechanical-<date>.log.
# 2. Review agent (recurring/security-scan.md): explains findings, grows the FAQ and watch
#    list, writes briefs_security/, and decides whether to ping Telegram.
#
# - bash stays the job's main program and python runs as a child: under launchd the
#   Full Disk Access grant (needed to read the privacy-permission databases) follows the
#   job's main program, which is why every job here is bash-rooted.
# - A failed or hung mechanical scan alerts once and the agent still runs, so the brief
#   reports the failure instead of the job going silent.

set -uo pipefail
. "$(dirname "$0")/cc-job-lib.sh"

JOB_NAME="security-scan"
JOB_MODEL="claude-opus-5-5"
# Ceiling for the mechanical scan; its own total budget (security_scan/config.py,
# SCAN_TOTAL_BUDGET_SECONDS + SCAN_REPORT_RESERVE_SECONDS) stays below this.
SECURITY_SCAN_STEP_TIMEOUT_SECONDS=600

paused_until_guard "$JOB_NAME"
cd "$WORKSPACE"

MECHANICAL_LOG_DIR="$WORKSPACE/logs/$JOB_NAME"
MECHANICAL_LOG="$MECHANICAL_LOG_DIR/mechanical-$(_today).log"
mkdir -p "$MECHANICAL_LOG_DIR"

scan_rc=0
{
  echo "[$(_timestamp)] mechanical scan starting"
  run_with_timeout "$SECURITY_SCAN_STEP_TIMEOUT_SECONDS" "$JOB_NAME" -- \
    env PYTHONPATH="$WORKSPACE/scripts" /usr/bin/python3 -m security_scan scan || scan_rc=$?
  echo "[$(_timestamp)] scanner exit code: $scan_rc"
} >>"$MECHANICAL_LOG" 2>&1

if [ "$scan_rc" -ne 0 ] && [ "${RUN_WITH_TIMEOUT_FIRED:-0}" -eq 0 ]; then
  cc_alert "$JOB_NAME" "$scan_rc" "mechanical scan failed; the review agent will report it (see logs/$JOB_NAME/)"
fi

set -e
run_cc_job "$JOB_NAME" "$JOB_MODEL" "recurring/security-scan.md" \
  "briefs_security/security-scan-*.md"
