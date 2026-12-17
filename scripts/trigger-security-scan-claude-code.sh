#!/bin/bash
# trigger-security-scan-claude-code.sh
# Daily security scan. Called by launchd at 5:15 AM.
#
# 1. Mechanical scan (scripts/security_scan, plain Python, read-only on the machine):
#    snapshot + diff against the approved baseline -> cache/security-scan/raw/.
#    Capped at SECURITY_SCAN_STEP_TIMEOUT_SECONDS; output goes to logs/security-scan/mechanical-<date>.log.
# 2. Guard setup: the trust files are copied to cache/security-scan/guard/run-<timestamp>/ with
#    their sha256, and baseline.json + approvals.log are made read-only (0444).
# 3. Review agent (recurring/security-scan.md): explains findings, grows the FAQ and watch
#    list, writes briefs_security/, and decides whether to ping Telegram.
# 4. `security_scan verify-agent-writes` restores any trust file the agent broke, writes a
#    guard report, and the trigger alerts. A trap puts the original file modes back on every path.
#
# - bash stays the job's main program and python runs as a child: under launchd the
#   Full Disk Access grant (needed to read the privacy-permission databases) follows the
#   job's main program, which is why every job here is bash-rooted.
# - A failed or hung mechanical scan alerts once and the agent still runs, so the brief
#   reports the failure instead of the job going silent. Exit 3 = no usable baseline.

set -uo pipefail
. "$(dirname "$0")/cc-job-lib.sh"

JOB_NAME="security-scan"
JOB_MODEL="claude-opus-5-5"
# Ceiling for the mechanical scan; its own total budget (security_scan/config.py,
# SCAN_TOTAL_BUDGET_SECONDS + SCAN_REPORT_RESERVE_SECONDS) stays below this.
SECURITY_SCAN_STEP_TIMEOUT_SECONDS=600
GUARD_STEP_TIMEOUT_SECONDS=120
SECURITY_DIR="$WORKSPACE/security"
GUARDED_FILES="baseline.json indicators.json SECURITY-FAQ.md approvals.log"
READ_ONLY_DURING_AGENT="baseline.json approvals.log"

paused_until_guard "$JOB_NAME"
cd "$WORKSPACE"

MECHANICAL_LOG_DIR="$WORKSPACE/logs/$JOB_NAME"
MECHANICAL_LOG="$MECHANICAL_LOG_DIR/mechanical-$(_today).log"
mkdir -p "$MECHANICAL_LOG_DIR"
scan_python() { env PYTHONPATH="$WORKSPACE/scripts" /usr/bin/python3 -m security_scan "$@"; }

scan_rc=0
{
  echo "[$(_timestamp)] mechanical scan starting"
  run_with_timeout "$SECURITY_SCAN_STEP_TIMEOUT_SECONDS" "$JOB_NAME" -- scan_python scan || scan_rc=$?
  echo "[$(_timestamp)] scanner exit code: $scan_rc"
} >>"$MECHANICAL_LOG" 2>&1

if [ "$scan_rc" -ne 0 ] && [ "${RUN_WITH_TIMEOUT_FIRED:-0}" -eq 0 ]; then
  cc_alert "$JOB_NAME" "$scan_rc" "mechanical scan failed or found no usable baseline; the review agent will report it (see logs/$JOB_NAME/)"
fi

# --- guard setup: back up the trust files and write-protect the two the agent must never touch ---
GUARD_DIR="$WORKSPACE/cache/$JOB_NAME/guard/run-$(_timestamp)"
mkdir -p "$GUARD_DIR"
SAVED_MODES=""
for name in $GUARDED_FILES; do
  if [ -f "$SECURITY_DIR/$name" ]; then
    cp -p "$SECURITY_DIR/$name" "$GUARD_DIR/$name"
  fi
done
( cd "$GUARD_DIR" && ls | grep -v '^SHA256SUMS$' | xargs shasum -a 256 > SHA256SUMS 2>/dev/null ) || true

restore_guarded_modes() {
  local entry name mode
  for entry in $SAVED_MODES; do
    name="${entry%%:*}"
    mode="${entry#*:}"
    [ -e "$SECURITY_DIR/$name" ] && chmod "$mode" "$SECURITY_DIR/$name"
  done
  SAVED_MODES=""
}
trap restore_guarded_modes EXIT
for name in $READ_ONLY_DURING_AGENT; do
  if [ -f "$SECURITY_DIR/$name" ]; then
    SAVED_MODES="$SAVED_MODES $name:$(stat -f '%Lp' "$SECURITY_DIR/$name")"
    chmod 0444 "$SECURITY_DIR/$name"
  fi
done

# --- review agent ---
cc_rc=0
run_cc_job "$JOB_NAME" "$JOB_MODEL" "recurring/security-scan.md" \
  "briefs_security/security-scan-*.md" || cc_rc=$?

# --- guard check: restore anything the agent broke, then put modes back ---
guard_rc=0
run_with_timeout "$GUARD_STEP_TIMEOUT_SECONDS" "$JOB_NAME" -- \
  scan_python verify-agent-writes --backup "$GUARD_DIR" || guard_rc=$?
restore_guarded_modes
if [ "$guard_rc" -ne 0 ]; then
  cc_alert "$JOB_NAME" "$guard_rc" "agent-write guard restored security files the review agent changed; see $GUARD_DIR/guard-report.md"
fi

if [ "$guard_rc" -ne 0 ]; then
  exit "$guard_rc"
fi
exit "$cc_rc"
