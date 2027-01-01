#!/bin/bash
# run-recovery-doctor.sh: launchd entry point of the recovery doctor (at login, and kickstarted
# by the heartbeat process after a daemon crash).
#
# bash must stay the launchd job's running program: macOS privacy grants follow the job's main
# program, and the dated catch-up jobs run as children of this one. So python3 is a non-final
# command and bash waits for it.
WORKSPACE="${MINERU_HOME:-$HOME/.mineru}"
export PYTHONPATH="${PYTHONPATH:-$WORKSPACE/scripts}"
cd "$WORKSPACE" || exit 1
/usr/bin/python3 -m recovery_doctor run
rc=$?
exit "$rc"
