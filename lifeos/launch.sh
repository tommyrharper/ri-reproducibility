#!/bin/sh
# Runs ./ri in its own process group so stopping the container stops the search.
# On TERM, wait for the group: the run scripts' traps remove the sidecars.
# dash's kill takes no `--`.
trap 'kill -TERM -"$pid" 2>/dev/null; while kill -0 -"$pid" 2>/dev/null; do sleep 1; done' TERM INT
setsid "$@" &
pid=$!
wait "$pid"
