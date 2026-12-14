#!/bin/sh
# A launch container's command: ./ri in its own process group, so stopping the
# container stops the whole search. The container dies with this script, so on
# TERM it waits for every process in the group: the run scripts' traps are
# what remove the sidecars. dash's kill takes no `--`.
trap 'kill -TERM -"$pid" 2>/dev/null; while kill -0 -"$pid" 2>/dev/null; do sleep 1; done' TERM INT
setsid "$@" &
pid=$!
wait "$pid"
