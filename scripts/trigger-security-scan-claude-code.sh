#!/bin/bash
# trigger-security-scan-claude-code.sh
# Daily security scan. Called by launchd at 5:15 AM.
#
# 1. Mechanical scan (scripts/security_scan, plain Python, read-only on the machine):
#    snapshot + diff against the approved baseline -> cache/security-scan/raw/.
#    Capped at SECURITY_SCAN_STEP_TIMEOUT_SECONDS; output goes to logs/security-scan/mechanical-<date>.log.
# 1b. Intent evidence (security_scan intent-evidence, plain Python, read-only, no model): for each
#    finding, the commits, owner messages, and install records that might account for it ->
#    cache/security-scan/evidence/. Never blocks the scan: on any failure the file says
#    "unavailable: <error class>" and the run carries on. The agent may read it, never write it.
# 2. Guard setup: the trust files are copied to cache/security-scan/guard/run-<timestamp>/ with
#    their sha256, and baseline.json + approvals.log are made read-only (0444).
#    Then threat research: a separate search-only `claude` call (fixed prompt, no scan data, no file or
#    shell tools) whose sanitized output lands in cache/security-scan/research/<date>.md.
# 3. Review agent (recurring/security-scan.md), run headless as the restricted
#    `security-scan-reviewer` agent: --permission-mode dontAsk + an allowlist (read its inputs,
#    write only today's brief and Telegram text, append to the FAQ and watch list, run only
#    scripts/security-scan-tool.sh). No Agent and no web tools. Never bypassPermissions.
# 4. `security_scan verify-agent-writes` restores any trust file the agent broke, writes a
#    guard report, and the trigger alerts. A trap puts the original file modes back on every path.
# 5. The trigger sends its own line first whenever today's raw report needs attention (computed
#    before the agent starts, from counts and finding ids only; Sundays also count standing items),
#    on every path, the EXIT trap included. Then, only if the guard passed, the agent's Telegram
#    text (sanitized, capped, plain text).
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

# A previous run killed mid-step must not leave the trust files read-only: reset at the START.
for name in baseline.json approvals.log; do
  [ -f "$WORKSPACE/security/$name" ] && chmod u+w "$WORKSPACE/security/$name"
done
# first-seen.json decides what counts as new; it is guarded like the baseline during the agent step.
FIRST_SEEN_FILE="$WORKSPACE/cache/$JOB_NAME/first-seen.json"
[ -f "$FIRST_SEEN_FILE" ] && chmod u+w "$FIRST_SEEN_FILE"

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

GUARD_DIR="$WORKSPACE/cache/$JOB_NAME/guard/run-$(_timestamp)"
mkdir -p "$GUARD_DIR"

# --- the trigger's own verdict, computed before the agent runs: the agent can neither suppress nor shape it ---
ATTENTION_FILE="$GUARD_DIR/attention-line.txt"
ATTENTION_SENT=0
# A message that never went out is a failed run (EX_TEMPFAIL), never a silent exit 0.
DELIVERY_FAILED=0
DELIVERY_FAILED_EXIT=75
attention_rc=0
scan_python attention-line --out "$ATTENTION_FILE" >>"$MECHANICAL_LOG" 2>&1 || attention_rc=$?
if [ "$attention_rc" -ne 0 ] && [ "$attention_rc" -ne 3 ]; then
  printf 'Security scan %s: needs attention. The attention check itself failed (exit %s); see logs/%s/.\n' \
    "$(_today)" "$attention_rc" "$JOB_NAME" > "$ATTENTION_FILE"
fi
deliver_attention_line() {
  if [ "$ATTENTION_SENT" -ne 0 ] || [ ! -s "$ATTENTION_FILE" ]; then
    return 0
  fi
  ATTENTION_SENT=1
  # shellcheck disable=SC2086
  if ! $DELIVER_BIN --plain-file "$ATTENTION_FILE"; then
    DELIVERY_FAILED=1
    echo "[$(_timestamp)] attention line delivery failed"
  fi
}

# The EXIT trap goes in BEFORE research, so a kill at any later point still sends the line above.
# finish_agent_step is defined further down; until then there is no agent step to finish.
# The line goes out FIRST: launchd SIGKILLs 20 s after SIGTERM, and the guard step can take longer.
on_trigger_exit() {
  local exit_code=$?
  deliver_attention_line
  if declare -F finish_agent_step >/dev/null; then
    finish_agent_step
  fi
  if [ "$exit_code" -eq 0 ] && [ "$DELIVERY_FAILED" -ne 0 ]; then
    exit_code=$DELIVERY_FAILED_EXIT
  fi
  exit "$exit_code"
}
trap on_trigger_exit EXIT
trap 'exit 143' TERM INT HUP

# --- intent evidence: records that might explain each finding (plain code, read-only, bounded). A failure or
# timeout never blocks or weakens the scan: the file then says "unavailable: <error class>" and the run goes on.
# Today's earlier output is set aside (kept) first, so a failed re-run cannot leave the earlier run's evidence. ---
EVIDENCE_TIMEOUT_SECONDS="${SECURITY_SCAN_EVIDENCE_TIMEOUT_SECONDS:-150}"
EVIDENCE_DIR="$WORKSPACE/cache/$JOB_NAME/evidence"
EVIDENCE_FILE="$EVIDENCE_DIR/intent-evidence__date=$(_today).json"
# Never follow a link here (`-L` is tested first): one could point onto a removable volume.
evidence_fingerprint() {
  local parent
  for parent in "$WORKSPACE/cache" "$WORKSPACE/cache/$JOB_NAME"; do
    [ -L "$parent" ] && printf 'link %s -> %s\n' "${parent#"$WORKSPACE"/}" "$(readlink "$parent")"
  done
  if [ -L "$EVIDENCE_DIR" ]; then
    printf 'link evidence -> %s\n' "$(readlink "$EVIDENCE_DIR")"
    return 0
  fi
  [ -d "$EVIDENCE_DIR" ] || { echo "absent evidence"; return 0; }
  /usr/bin/find "$EVIDENCE_DIR" -type f -print0 2>/dev/null | sort -z | xargs -0 /usr/bin/shasum -a 256 2>/dev/null \
    | sed "s#$WORKSPACE/##"
  /usr/bin/find "$EVIDENCE_DIR" -type l -print0 2>/dev/null | sort -z \
    | while IFS= read -r -d '' link_path; do printf 'link %s -> %s\n' "${link_path#"$WORKSPACE"/}" "$(readlink "$link_path")"; done
}
# A linked evidence folder would be written through and could hide a rewrite: set it aside (kept), start real.
if [ -L "$EVIDENCE_DIR" ]; then
  mv "$EVIDENCE_DIR" "$GUARD_DIR/evidence-folder-link-set-aside"
fi
for earlier_evidence in "$EVIDENCE_FILE" "${EVIDENCE_FILE%.json}.md"; do
  if [ -L "$earlier_evidence" ] || [ -e "$earlier_evidence" ]; then
    mv "$earlier_evidence" "$GUARD_DIR/previous-$(basename "$earlier_evidence")"
  fi
done
evidence_rc=0
run_with_timeout "$EVIDENCE_TIMEOUT_SECONDS" "$JOB_NAME-evidence" -- scan_python intent-evidence \
  >>"$MECHANICAL_LOG" 2>&1 || evidence_rc=$?
trap 'exit 143' TERM INT HUP
# A link that appeared during the step (folder or file) is set aside again: never written through, never hashed blind.
if [ -L "$EVIDENCE_DIR" ]; then
  mv "$EVIDENCE_DIR" "$GUARD_DIR/evidence-folder-link-set-aside-after-step"
fi
if [ -L "$EVIDENCE_FILE" ]; then
  mv "$EVIDENCE_FILE" "$GUARD_DIR/evidence-symlink-set-aside"
fi
# The fallback never writes through a linked cache/ or cache/security-scan/ (the step itself refuses those too).
if [ ! -s "$EVIDENCE_FILE" ] && [ ! -L "$WORKSPACE/cache" ] && [ ! -L "$WORKSPACE/cache/$JOB_NAME" ] \
   && [ ! -L "$EVIDENCE_DIR" ]; then
  evidence_error="Exit$evidence_rc"
  [ "${RUN_WITH_TIMEOUT_FIRED:-0}" -ne 0 ] && evidence_error="Timeout"
  mkdir -p "$EVIDENCE_DIR"
  ( umask 077
    printf '{"schema": 1, "date": "%s", "status": "unavailable", "error_class": "%s", "findings": []}\n' \
      "$(_today)" "$evidence_error" > "$EVIDENCE_FILE" )
fi
echo "[$(_timestamp)] intent evidence exit code: $evidence_rc" >>"$MECHANICAL_LOG"
# Held in memory: re-checked just before the review agent starts, so a rewrite during research is caught.
EVIDENCE_FINGERPRINT_AFTER_STEP="$(evidence_fingerprint)"

# --- threat research: a separate search-only call (WebSearch, no WebFetch) BEFORE the review. Fixed prompt (only a date filled
# in, no scan data), no settings sources, no file or shell tools, empty working folder. Its stdout
# is sanitized into cache/security-scan/research/<date>.md; a failure writes a note, never blocks. ---
RESEARCH_TIMEOUT_SECONDS="${SECURITY_SCAN_RESEARCH_TIMEOUT_SECONDS:-900}"
RESEARCH_HOME="$WORKSPACE/cache/$JOB_NAME/research-home"
mkdir -p "$RESEARCH_HOME"
research_rc=0
if scan_python research-setup --settings-out "$GUARD_DIR/research-settings.json" \
     --args-out "$GUARD_DIR/research-args.txt" --prompt-out "$GUARD_DIR/research-prompt.txt" >>"$MECHANICAL_LOG" 2>&1; then
  RESEARCH_ARGS=()
  while IFS= read -r research_arg || [ -n "$research_arg" ]; do
    [ -n "$research_arg" ] && RESEARCH_ARGS+=("$research_arg")
  done < "$GUARD_DIR/research-args.txt"
  CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 run_with_timeout "$RESEARCH_TIMEOUT_SECONDS" "$JOB_NAME-research" -- \
    _cc_job_run_in "$RESEARCH_HOME" "$CC_BIN" "${RESEARCH_ARGS[@]}" --model "$JOB_MODEL" --print \
    "$(cat "$GUARD_DIR/research-prompt.txt")" > "$GUARD_DIR/research-raw.txt" 2>>"$MECHANICAL_LOG" || research_rc=$?
else
  research_rc=1
fi
trap 'exit 143' TERM INT HUP
echo "[$(_timestamp)] research step exit code: $research_rc" >>"$MECHANICAL_LOG"
scan_python research-capture --raw "$GUARD_DIR/research-raw.txt" --exit-code "$research_rc" >>"$MECHANICAL_LOG" 2>&1 || true

# --- guard setup: back up the trust files and write-protect the two the agent must never touch ---
SAVED_MODES=""
# The hashes live in this shell (never only on disk): the agent cannot change what the guard expects.
file_sha() { if [ -f "$1" ]; then /usr/bin/shasum -a 256 "$1" | cut -d' ' -f1; else echo absent; fi; }
GUARD_EXPECT_ARGS=()
GUARD_EXPECTED_LINES=""
guard_expected_hash() { echo "$GUARD_EXPECTED_LINES" | awk -v n="$1" '$1 == n {print $2}'; }
for name in $GUARDED_FILES; do
  GUARD_EXPECTED_LINES="$GUARD_EXPECTED_LINES
$name $(file_sha "$SECURITY_DIR/$name")"
  GUARD_EXPECT_ARGS+=(--expect "$name=$(file_sha "$SECURITY_DIR/$name")")
  if [ -f "$SECURITY_DIR/$name" ]; then
    cp -p "$SECURITY_DIR/$name" "$GUARD_DIR/$name"
  fi
done

restore_guarded_modes() {
  local entry name mode
  for entry in $SAVED_MODES; do
    name="${entry%%:*}"
    mode="${entry#*:}"
    [ -e "$SECURITY_DIR/$name" ] && chmod "$mode" "$SECURITY_DIR/$name"
  done
  SAVED_MODES=""
  if [ -n "$FIRST_SEEN_MODE" ] && [ -e "$FIRST_SEEN_FILE" ]; then
    chmod "$FIRST_SEEN_MODE" "$FIRST_SEEN_FILE"
  fi
  FIRST_SEEN_MODE=""
}
FIRST_SEEN_MODE=""
FIRST_SEEN_SHA="$(file_sha "$FIRST_SEEN_FILE")"
if [ -f "$FIRST_SEEN_FILE" ]; then
  cp -p "$FIRST_SEEN_FILE" "$GUARD_DIR/first-seen.json"
  FIRST_SEEN_MODE="$(stat -f '%Lp' "$FIRST_SEEN_FILE")"
  chmod 0444 "$FIRST_SEEN_FILE"
fi
for name in $READ_ONLY_DURING_AGENT; do
  if [ -f "$SECURITY_DIR/$name" ]; then
    SAVED_MODES="$SAVED_MODES $name:$(stat -f '%Lp' "$SECURITY_DIR/$name")"
    chmod 0444 "$SECURITY_DIR/$name"
  fi
done

# --- code and config fingerprint (second layer behind the allowlist), kept in memory ---
# Shell tools only, so a neutered Python package cannot hide its own change. Bytecode is
# excluded (running the wrapper legitimately writes __pycache__).
fingerprint_code_and_config() {
  ls -la "$WORKSPACE/cache/paused-jobs" 2>/dev/null | awk '{print "paused-jobs", $1, $5, $NF}' | grep -v ' \.\.\?$'
  local item
  for item in scripts/security_scan scripts/health_watchdog scripts/security-scan-tool.sh \
              scripts/trigger-security-scan-claude-code.sh scripts/cc-job-lib.sh recurring/security-scan.md \
              .claude/agents .claude/settings.json .claude/settings.local.json config/security-scan.json \
              cache/security-scan/agent-home cache/security-scan/first-seen.json; do
    if [ -e "$WORKSPACE/$item" ]; then
      /usr/bin/find -L "$WORKSPACE/$item" -type f ! -name '*.pyc' ! -path '*/__pycache__/*' -print0 2>/dev/null \
        | sort -z | xargs -0 /usr/bin/shasum -a 256 2>/dev/null | sed "s#$WORKSPACE/##"
    else
      echo "absent $item"
    fi
  done
  # Links themselves (find without -L lists them, not their targets): a link repointed to a target with
  # identical bytes would pass the content hashes above. In a real install security/, briefs_security/,
  # scripts/* and .claude/agents/* are links.
  for item in security briefs_security scripts .claude; do
    [ -e "$WORKSPACE/$item" ] || [ -L "$WORKSPACE/$item" ] || continue
    /usr/bin/find "$WORKSPACE/$item" -type l -print0 2>/dev/null | sort -z \
      | while IFS= read -r -d '' link_path; do
          printf 'link %s -> %s\n' "${link_path#"$WORKSPACE"/}" "$(readlink "$link_path")"
        done
  done
}
# The agent's empty working folder exists before the first fingerprint, so its creation is not a change.
AGENT_HOME="$WORKSPACE/cache/$JOB_NAME/agent-home"
mkdir -p "$AGENT_HOME"
# Intent evidence changed between its step and now (nothing in this run writes it): never show it to the reviewer.
# The SAME fingerprint string is compared here and becomes part of the agent-step baseline below, so a change
# after this comparison shows up as a code-and-config change after the agent step (no race between the two).
EVIDENCE_AT_REVIEW="$(evidence_fingerprint)"
if [ "$EVIDENCE_AT_REVIEW" != "$EVIDENCE_FINGERPRINT_AFTER_STEP" ]; then
  diff <(echo "$EVIDENCE_FINGERPRINT_AFTER_STEP") <(echo "$EVIDENCE_AT_REVIEW") > "$GUARD_DIR/evidence-changed-before-review.txt" 2>&1
  # The whole folder goes aside (kept, never deleted): files planted beside today's must not reach the reviewer.
  # Nothing is moved or written through a linked cache/ or cache/security-scan/: that layout is already reported by the
  # alert below and by the agent-step fingerprint, and the reviewer's evidence then cannot be trusted either way.
  if [ ! -L "$WORKSPACE/cache" ] && [ ! -L "$WORKSPACE/cache/$JOB_NAME" ]; then
    if [ -L "$EVIDENCE_DIR" ] || [ -e "$EVIDENCE_DIR" ]; then
      mv "$EVIDENCE_DIR" "$GUARD_DIR/evidence-set-aside"
    fi
  fi
  [ ! -L "$WORKSPACE/cache" ] && [ ! -L "$WORKSPACE/cache/$JOB_NAME" ] && ( umask 077
    mkdir -p "$EVIDENCE_DIR"
    printf '{"schema": 1, "date": "%s", "status": "unavailable", "error_class": "TamperedBeforeReview", "findings": []}\n' \
      "$(_today)" > "$EVIDENCE_FILE"
    printf '# Intent evidence, %s\n\nStatus: intent evidence unavailable: `TamperedBeforeReview`\n' "$(_today)" \
      > "${EVIDENCE_FILE%.json}.md" )
  cc_alert "$JOB_NAME" 1 "CRITICAL: the intent evidence changed after its step and before the review; it was set aside (see $GUARD_DIR/evidence-changed-before-review.txt)"
  EVIDENCE_AT_REVIEW="$(evidence_fingerprint)"
fi
FINGERPRINT_BEFORE="$(fingerprint_code_and_config)
$EVIDENCE_AT_REVIEW"
PAUSE_FILE="$WORKSPACE/cache/paused-jobs/$JOB_NAME.until"
PAUSE_EXISTED_BEFORE=0
[ -e "$PAUSE_FILE" ] && PAUSE_EXISTED_BEFORE=1

# --- finishing the agent step: runs exactly once, on the normal path AND from the EXIT trap ---
# (a SIGTERM or timeout kill must not skip verification). Order: code/config fingerprint,
# trust-file guard, file modes, alerts.
AGENT_STEP_STARTED=0
AGENT_STEP_FINISHED=0
cc_rc=0
fingerprint_rc=0
guard_rc=0
finish_agent_step() {
  if [ "$AGENT_STEP_STARTED" -ne 1 ] || [ "$AGENT_STEP_FINISHED" -ne 0 ]; then
    restore_guarded_modes
    return 0
  fi
  AGENT_STEP_FINISHED=1
  local after expected name
  after="$(fingerprint_code_and_config)
$(evidence_fingerprint)"
  if [ "$FINGERPRINT_BEFORE" != "$after" ]; then
    fingerprint_rc=1
    diff <(echo "$FINGERPRINT_BEFORE") <(echo "$after") > "$GUARD_DIR/code-and-config-changes.txt" 2>&1
    # Restore the trust files from backups whose hash matches the in-memory value, without Python.
    for name in $GUARDED_FILES; do
      expected="$(guard_expected_hash "$name")"
      if [ "$expected" != "absent" ] && [ "$(file_sha "$SECURITY_DIR/$name")" != "$expected" ] \
         && [ "$(file_sha "$GUARD_DIR/$name")" = "$expected" ]; then
        chmod u+w "$SECURITY_DIR/$name" 2>/dev/null
        cp -p "$GUARD_DIR/$name" "$SECURITY_DIR/$name"
      fi
    done
    if [ "$FIRST_SEEN_SHA" != "absent" ] && [ "$(file_sha "$FIRST_SEEN_FILE")" != "$FIRST_SEEN_SHA" ] \
       && [ "$(file_sha "$GUARD_DIR/first-seen.json")" = "$FIRST_SEEN_SHA" ]; then
      chmod u+w "$FIRST_SEEN_FILE" 2>/dev/null
      cp -p "$GUARD_DIR/first-seen.json" "$FIRST_SEEN_FILE"
    fi
    # A history file that did not exist before the agent step was planted during it: set it aside.
    if [ "$FIRST_SEEN_SHA" = "absent" ] && { [ -e "$FIRST_SEEN_FILE" ] || [ -L "$FIRST_SEEN_FILE" ]; }; then
      mv "$FIRST_SEEN_FILE" "$GUARD_DIR/first-seen-created-during-agent-step.json"
    fi
    # A pause file that appeared during the agent step would silently skip the next run: set it aside.
    if [ "$PAUSE_EXISTED_BEFORE" -eq 0 ] && [ -e "$PAUSE_FILE" ]; then
      mv "$PAUSE_FILE" "$GUARD_DIR/pause-file-created-during-agent-step.until"
    fi
    cc_alert "$JOB_NAME" 1 "CRITICAL: code, instructions, agent definitions, settings, or pause files changed outside the allowed paths during the agent step; see $GUARD_DIR/code-and-config-changes.txt"
  fi
  run_with_timeout "$GUARD_STEP_TIMEOUT_SECONDS" "$JOB_NAME" -- \
    scan_python verify-agent-writes --backup "$GUARD_DIR" "${GUARD_EXPECT_ARGS[@]}" || guard_rc=$?
  restore_guarded_modes
  if [ "$guard_rc" -ne 0 ]; then
    cc_alert "$JOB_NAME" "$guard_rc" "agent-write guard restored security files the review agent changed; see $GUARD_DIR/guard-report.md"
  fi
  trap - TERM INT HUP
  return 0
}

# --- same-day re-run: set aside (keep, never delete) today's earlier brief and Telegram text, so a silent
# agent cannot pass on the earlier run's output and the old "all clear" is never re-sent ---
TODAY_BRIEF_RELATIVE="briefs_security/security-scan-$(_today).md"
TODAY_TELEGRAM_FILE="$WORKSPACE/cache/$JOB_NAME/telegram/security-scan-telegram-$(_today).md"
for earlier_output in "$WORKSPACE/$TODAY_BRIEF_RELATIVE" "$TODAY_TELEGRAM_FILE"; do
  if [ -e "$earlier_output" ] || [ -L "$earlier_output" ]; then
    mv "$earlier_output" "$GUARD_DIR/previous-$(basename "$earlier_output")"
  fi
done

# --- review agent: restricted (dontAsk + allowlist + reviewer agent), never bypassPermissions ---
if scan_python agent-setup --settings-out "$GUARD_DIR/agent-settings.json" --args-out "$GUARD_DIR/cc-args.txt" \
     >>"$MECHANICAL_LOG" 2>&1; then
  AGENT_STEP_STARTED=1
  CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 CC_JOB_ARGS_FILE="$GUARD_DIR/cc-args.txt" CC_JOB_WORKDIR="$AGENT_HOME" \
    run_cc_job "$JOB_NAME" "$JOB_MODEL" "$WORKSPACE/recurring/security-scan.md" \
    "$TODAY_BRIEF_RELATIVE" || cc_rc=$?
  # run_with_timeout resets the signal traps when it returns; put ours back.
  trap 'exit 143' TERM INT HUP
else
  cc_rc=1
  cc_alert "$JOB_NAME" 1 "review agent not started: its restricted setup failed (see logs/$JOB_NAME/mechanical-$(_today).log)"
fi
finish_agent_step
deliver_attention_line

# --- delivery: the trigger (never the agent) sends the agent's Telegram text, sanitized and as plain text (no parse mode), only after both checks passed ---
# Only a successful agent step (this run's brief written, cc_rc 0) may speak; the attention line is separate.
if [ "$AGENT_STEP_STARTED" -eq 1 ] && [ "$cc_rc" -eq 0 ] && [ "$guard_rc" -eq 0 ] && [ "$fingerprint_rc" -eq 0 ] \
   && scan_python telegram-message --out "$GUARD_DIR/telegram-message.md" >>"$MECHANICAL_LOG" 2>&1; then
  # DELIVER_BIN may be a multi-word command.
  # shellcheck disable=SC2086
  if ! $DELIVER_BIN --plain-file "$GUARD_DIR/telegram-message.md"; then
    DELIVERY_FAILED=1
    echo "[$(_timestamp)] telegram delivery failed"
  fi
fi

if [ "$guard_rc" -ne 0 ]; then
  exit "$guard_rc"
fi
if [ "$fingerprint_rc" -ne 0 ]; then
  exit 1
fi
if [ "$DELIVERY_FAILED" -ne 0 ]; then
  cc_alert "$JOB_NAME" "$DELIVERY_FAILED_EXIT" "a security-scan message could not be delivered; see logs/$JOB_NAME/"
  exit "$DELIVERY_FAILED_EXIT"
fi
exit "$cc_rc"
