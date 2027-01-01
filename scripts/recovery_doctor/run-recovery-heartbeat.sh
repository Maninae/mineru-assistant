#!/bin/bash
# run-recovery-heartbeat.sh: launchd entry point of the KeepAlive heartbeat.
#
# Here python3 REPLACES bash (exec): launchd sends SIGTERM to the job's main program only, and
# the clean-shutdown marker depends on the heartbeat receiving it.
WORKSPACE="${MINERU_HOME:-$HOME/.mineru}"
export PYTHONPATH="${PYTHONPATH:-$WORKSPACE/scripts}"
cd "$WORKSPACE" || exit 1
exec /usr/bin/python3 -m recovery_doctor heartbeat
