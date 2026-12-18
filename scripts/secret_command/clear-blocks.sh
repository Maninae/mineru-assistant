#!/bin/bash
# Lift every /secret bad-token block by hand (they also expire on their own after 15 minutes).
# Usage: ~/.mineru/scripts/secret_command/clear-blocks.sh      Docs: CLAUDE.md beside this file. bash 3.2.
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd -P)"
ENGINE_ROOT="$(dirname "$(dirname "$SCRIPT_DIR")")"
cd "$ENGINE_ROOT" || exit 1
PYTHONPATH="$ENGINE_ROOT:$ENGINE_ROOT/scripts" exec /usr/bin/python3 -m secret_command.clear_blocks "$@"
