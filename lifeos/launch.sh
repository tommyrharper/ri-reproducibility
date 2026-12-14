#!/bin/sh
# A launch container's command: ./ri in its own process group, so stopping the
# container stops the whole search and its traps remove the sidecars.
trap 'kill -TERM -- "-$pid" 2>/dev/null; wait "$pid"' TERM INT
setsid "$@" &
pid=$!
wait "$pid"
