#!/bin/bash
# Start the arena. Everything is tunable from the environment:
#
#   ARENA_PORT=8000            port uvicorn binds (NPM forwards to this)
#   ARENA_MATCH_INTERVAL=300   seconds between matches, on the wall clock
#   ARENA_MAX_PLAYERS=30       lobby capacity; a full lobby starts immediately
#   ARENA_MIN_PLAYERS=1        fewest confirmed players that still runs a match
#   ARENA_ADMIN_TOKEN=...      required to pin the test case; generated if unset
set -e
cd "$(dirname "$0")/server"
exec python3 -m uvicorn main:app \
  --host "${ARENA_HOST:-0.0.0.0}" \
  --port "${ARENA_PORT:-8000}" \
  --ws-ping-interval 20 --ws-ping-timeout 60 \
  "$@"
