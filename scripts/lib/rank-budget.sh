# shellcheck shell=bash  # sourced, so no shebang
# Clamp rank count to memory; reservations prevent concurrent overcommit.
# Source this, then call `ns_budget_ranks <requested> <memory> <label>`, where
# <memory> is MB per rank, or `SHARED+PER` for a run whose ranks share SHARED MB.
# NS_RANK_BUDGET_DIR and NS_AVAILABLE_MB override state for checks.
# ponytail: a fixed MB-per-rank measured on one host, not a live measurement.
# Re-measure after a material change to the imaging stack's resident set.

# shellcheck source=scripts/lib/site.sh
. "$(dirname "${BASH_SOURCE[0]}")/site.sh"

# Rounded-up warm-worker RSS estimates from this repo's images. R2D2's pool
# parent loads the checkpoints once and forks every rank's worker from it, so
# the run pays them once (SHARED) and each rank only its own working set
# (docs/csd3-speed.md, round 18). On a balanced multi-socket job it loads one
# copy per NUMA node (R2D2_WEIGHTS_PER_NODE): 6.8GB peak on two, still inside
# SHARED (round 106). Under onnx each node also gets its own ~3.5GB of session
# weights (round 149), ~14GB on two: past SHARED, but that only happens on
# balanced multi-socket jobs, whose memory (e.g. 256GB for 76 ranks) never
# clamps the rank count.
NS_R2D2_SHARED_MB="${NS_R2D2_SHARED_MB:-8000}"
NS_R2D2_MB_PER_RANK="${NS_R2D2_MB_PER_RANK:-600}"
# R2D2_RUNTIME=onnx: each worker's ONNX Runtime buffers add ~0.4GB of heap,
# 0.83GB a rank against torch's 0.34 at 38 ranks (round 143).
NS_R2D2_ONNX_MB_PER_RANK="${NS_R2D2_ONNX_MB_PER_RANK:-1000}"
# `SHARED+PER` for R2D2 under the R2D2_RUNTIME in force when it is called.
ns_r2d2_mb() {
  case "${R2D2_RUNTIME:-torch}" in
    onnx) printf '%s\n' "${NS_R2D2_SHARED_MB}+${NS_R2D2_ONNX_MB_PER_RANK}" ;;
    *) printf '%s\n' "${NS_R2D2_SHARED_MB}+${NS_R2D2_MB_PER_RANK}" ;;
  esac
}
# shellcheck disable=SC2034  # read by the scripts that source this
NS_R2D2_MB="$(ns_r2d2_mb)"
NS_WSCLEAN_MB_PER_RANK="${NS_WSCLEAN_MB_PER_RANK:-200}"

# Left free for the OS, the page cache and the non-worker parts of a run.
NS_RANK_BUDGET_HEADROOM_MB="${NS_RANK_BUDGET_HEADROOM_MB:-4096}"
# How long a reservation counts for. Long enough for containers to start,
# torch to import and the first evaluations to reach a steady resident set;
# short enough that a later run is sized from MemAvailable instead.
NS_RANK_BUDGET_RESERVE_SECONDS="${NS_RANK_BUDGET_RESERVE_SECONDS:-60}"

# MB that <ranks> ranks of <memory> (`PER` or `SHARED+PER`) need.
ns_mb_for_ranks() {
  local ranks="$1" memory="$2" shared=0
  case "${memory}" in *+*) shared="${memory%%+*}" memory="${memory#*+}" ;; esac
  printf '%s\n' "$((shared + ranks * memory))"
}

_ns_available_mb() {
  if [ -n "${NS_AVAILABLE_MB:-}" ]; then
    printf '%s\n' "${NS_AVAILABLE_MB}"
    return 0
  fi
  # A job's limit, where the site has one, not what the node has free.
  if site_memory_mb; then
    return 0
  fi
  if [ -r /proc/meminfo ]; then
    awk '/^MemAvailable:/ { print int($2 / 1024); found = 1 } END { exit !found }' /proc/meminfo
    return
  fi
  # No memory source means no clamping.
  return 1
}

# The whole read-decide-reserve in ns_budget_ranks has to be atomic against
# another run doing the same thing. flock(1) isn't stock on macOS, so fall
# back to an mkdir spinlock - mkdir is atomic on any POSIX filesystem. A
# stale lock (holder SIGKILLed) is pruned by checking the PID it recorded,
# same as a stale reservation below.
_ns_lock() {
  local dir="$1" lockdir="${1}/.lock.d" holder
  if command -v flock >/dev/null 2>&1; then
    exec 9>"${dir}/.lock"
    flock 9
    return
  fi
  while ! mkdir "${lockdir}" 2>/dev/null; do
    holder="$(cat "${lockdir}/pid" 2>/dev/null || true)"
    if [ -n "${holder}" ] && ! kill -0 "${holder}" 2>/dev/null; then
      rm -rf "${lockdir}"
      continue
    fi
    sleep 0.05
  done
  echo "$$" >"${lockdir}/pid"
}

_ns_unlock() {
  local dir="$1"
  if command -v flock >/dev/null 2>&1; then
    exec 9>&-
  else
    rm -rf "${dir}/.lock.d"
  fi
}

# Match host-visible ranks and `mpirun` processes by their
# `--output-dir`; anchor the path so run-name prefixes do not match. Sidecars
# use `--fifo-dir` and are excluded because they outlive killed runs.
ns_run_process_pattern() {
  printf 'polychord_[a-z0-9_]*\.py .*--output-dir %s( |$)' "$1"
}

# Kill `$1`'s processes on this node, except any the site says must outlive
# them (site_keeps_process: a multi-node search's step launcher).
ns_kill_run_ranks() {
  local pid
  for pid in $(pgrep -f "$(ns_run_process_pattern "$1")"); do
    site_keeps_process "${pid}" || kill -9 "${pid}" 2>/dev/null || true
  done
}

# Whether a job drives `$1`: a scheduler job the site holds for it, or ranks
# on this host. Check both path spellings because callers may use a symlink;
# a not-yet-created output directory cannot be live.
ns_run_is_live() {
  local dir="$1" real
  site_run_queued "${dir}" && return 0
  pgrep -f "$(ns_run_process_pattern "${dir}")" >/dev/null 2>&1 && return 0
  [ -d "${dir}" ] || return 1
  real="$(cd "${dir}" && pwd -P)"
  [ "${real}" = "${dir}" ] && return 1
  pgrep -f "$(ns_run_process_pattern "${real}")" >/dev/null 2>&1
}

# A run killed with SIGKILL leaves its worker pools (start-sidecars.sh)
# running, each R2D2 one holding ~3.4GB of warm worker per rank that nothing
# will ever free, so the next run is sized against - or refused for - memory
# a dead run is sitting on. A scheduler's job cgroup makes this moot;
# on a shared box it is the same debris as a stale reservation above.
#
# A pool is leaked when its run has no ranks *and* the shell that started it
# is gone. Neither alone is enough: the ranks are dead between retries while
# the launcher waits to start them again, and the launcher can be SIGKILLed
# while the ranks it started carry on (they are mpirun's children, not its).
# Pid reuse only ever makes this skip a pool, never take a live one, which is
# the direction to be wrong in.
#
# Reads `<pgid><TAB><launcher pid><TAB><run dir>` per pool so the rule can be
# checked without any pool running.
_ns_dead_pools() {
  local pgid launcher run_dir
  while IFS=$'\t' read -r pgid launcher run_dir; do
    case "${pgid}" in
      '' | *[!0-9]*) continue ;;
    esac
    if [ -n "${run_dir}" ] && ns_run_is_live "${run_dir}"; then
      continue
    fi
    case "${launcher}" in
      '' | *[!0-9]*) printf '%s\n' "${pgid}"; continue ;;
    esac
    kill -0 "${launcher}" 2>/dev/null || printf '%s\n' "${pgid}"
  done
}

# One row from a pool process's pgid and command line, or none if the command
# line is no longer a pool shell's. pgrep matches a worker's subshell before it
# execs `wsclean-zygote` or `python3 ...`; read after the exec, the last word
# was taken for the run directory - one with no ranks and no `.launcher.pid` -
# and the live pool was killed (round 154: a raced search lost its pool while
# the other's 56 workers were starting).
_ns_pool_row() {
  local pgid="$1" args="$2" fifo_dir launcher
  fifo_dir="${args##* }"
  [[ "${fifo_dir}" =~ /\.[a-z0-9]*-workers$ ]] || return 0
  launcher="$(cat "${fifo_dir%/*}/.launcher.pid" 2>/dev/null || true)"
  printf '%s\t%s\t%s\n' "${pgid}" "${launcher}" "${fifo_dir%/*}"
}

# Every pool on the host: the pool's shell names its FIFO directory, which is
# `<run dir>/.<worker>-workers`, as its last argument, and start-sidecars.sh
# leaves the launcher's pid in `<run dir>/.launcher.pid`.
_ns_pool_table() {
  local pid pgid args
  for pid in $(pgrep -f -- '/\.[a-z0-9]*-workers$' 2>/dev/null); do
    read -r pgid args < <(ps -ww -o pgid=,args= -p "${pid}" 2>/dev/null) || continue
    _ns_pool_row "${pgid}" "${args}"
  done | sort -u
}

ns_reap_leaked_sidecars() {
  local dead pgid
  dead="$(_ns_pool_table | _ns_dead_pools | sort -u)"
  [ -n "${dead}" ] || return 0
  # Said out loud: this is another run's wreckage being removed.
  # shellcheck disable=SC2086  # pgids cannot contain whitespace
  echo "NOTE: killing worker pool(s) left behind by a run that is gone," \
    "which were holding memory against this run: process group(s)" ${dead} >&2
  for pgid in ${dead}; do
    kill -KILL -- "-${pgid}" 2>/dev/null || true
  done
}

# Echoes the rank count to use. Never more than requested, never less than 1.
ns_budget_ranks() {
  local requested="$1" memory="$2" label="$3" shared mb_per_rank
  local dir="${NS_RANK_BUDGET_DIR:-${TMPDIR:-/tmp}/ri-ns-rank-budget-$(id -u)}"
  local available reserved=0 budget affordable now entry pid expiry mb

  # Before the read, so the memory a dead run is still holding is counted as
  # free rather than clamping this run down to fit around it.
  ns_reap_leaked_sidecars

  # No memory reading (neither /proc/meminfo nor vm_stat, i.e. a platform
  # this hasn't been taught) means no clamp: the guard is a safety net on
  # the hosts that can support it, not a hard dependency.
  if ! available="$(_ns_available_mb)"; then
    printf '%s\n' "${requested}"
    return 0
  fi

  mkdir -p "${dir}"
  _ns_lock "${dir}"

  now="$(date +%s)"
  for entry in "${dir}"/*; do
    [ -f "${entry}" ] || continue
    pid="${entry##*/}"
    if [ "${pid}" = ".lock" ]; then
      continue
    fi
    # Not our own: this run's reservation is replaced below, and counting it
    # here would have a second call shrink the run on the strength of what
    # its first call already set aside.
    if [ "${pid}" = "$$" ]; then
      continue
    fi
    if ! kill -0 "${pid}" 2>/dev/null; then
      rm -f "${entry}"
      continue
    fi
    read -r expiry mb <"${entry}" || continue
    if [ "${now}" -ge "${expiry}" ]; then
      rm -f "${entry}"
      continue
    fi
    reserved=$((reserved + mb))
  done

  shared="$(ns_mb_for_ranks 0 "${memory}")"
  mb_per_rank="$(($(ns_mb_for_ranks 1 "${memory}") - shared))"
  budget=$((available - reserved - NS_RANK_BUDGET_HEADROOM_MB - shared))
  affordable=$((budget / mb_per_rank))

  if [ "${affordable}" -lt "${requested}" ]; then
    if [ "${affordable}" -lt 1 ]; then
      # One rank does not fit, so there is nothing to run that would not be
      # sampling the OOM killer instead of the algorithm.
      echo "FATAL: not enough free memory for a single ${label} rank:" \
        "${available}MB available, ${reserved}MB reserved by other runs," \
        "${NS_RANK_BUDGET_HEADROOM_MB}MB headroom, ${shared}MB shared and" \
        "${mb_per_rank}MB per rank needed." \
        "Sidecars left by a dead run were already removed, so this is memory" \
        "something live is holding: wait for the other runs to finish," \
        "or see ./ri health." >&2
      _ns_unlock "${dir}"
      return 1
    fi
    # Said out loud: a run that quietly used fewer cores than asked for would
    # be its own surprise, and this is the line that explains a slow run.
    echo "NOTE: ${label} ranks ${requested} -> ${affordable}" \
      "(${available}MB available, ${reserved}MB reserved by other runs," \
      "${shared}MB shared + ${mb_per_rank}MB per rank)" >&2
    requested="${affordable}"
  fi

  printf '%s %s\n' "$((now + NS_RANK_BUDGET_RESERVE_SECONDS))" \
    "$(ns_mb_for_ranks "${requested}" "${memory}")" >"${dir}/$$"
  _ns_unlock "${dir}"

  printf '%s\n' "${requested}"
}

# Warn, but obey: an explicit NS_MPI_PROCS is the caller saying they know
# better than the guard, and that is theirs to decide.
ns_budget_warn_if_over() {
  local requested="$1" memory="$2" label="$3"
  local available needed
  ns_reap_leaked_sidecars
  _ns_available_mb >/dev/null 2>&1 || return 0
  available="$(_ns_available_mb)"
  needed="$(ns_mb_for_ranks "${requested}" "${memory}")"
  if [ "${needed}" -gt "$((available - NS_RANK_BUDGET_HEADROOM_MB))" ]; then
    echo "WARNING: ${label} was asked for ${requested} ranks," \
      "~${needed}MB, with only ${available}MB available." \
      "An evaluation the OOM killer takes is never scored, so this costs the" \
      "run rather than the result: the attempt is retried against a fresh" \
      "worker and then the run stops, to be picked up with ./ri resume" \
      "- see docs/robustness.md." >&2
  fi
}

# `bash scripts/lib/rank-budget.sh --self-check` - the arithmetic, the
# clamp, the refusal, and that a reservation is both seen by the next caller
# and ignored once its owner is gone.
if [ "${BASH_SOURCE[0]}" = "$0" ] && [ "${1:-}" = "--self-check" ]; then
  set -euo pipefail
  # A plain machine's hooks, whichever site this runs on; a site checks its
  # own through these functions (sites/csd3/test-hooks.sh).
  unset _RI_SITE_HOOKS
  RI_SITE=local
  . "$(dirname "${BASH_SOURCE[0]}")/site.sh"
  NS_RANK_BUDGET_DIR="$(mktemp -d)"
  export NS_RANK_BUDGET_DIR
  NS_RANK_BUDGET_HEADROOM_MB=4096

  if _ns_self_check_mb="$(_ns_available_mb)"; then
    [ "${_ns_self_check_mb}" -gt 0 ]
  fi

  # A site's own figure wins over MemAvailable.
  [ "$(site_memory_mb() { echo 8000; }; NS_AVAILABLE_MB='' _ns_available_mb)" = 8000 ]

  export NS_AVAILABLE_MB=40960
  clear_reservations() { rm -f "${NS_RANK_BUDGET_DIR}"/[0-9]*; }

  ns_reap_leaked_sidecars() { :; }

  [ "$(R2D2_RUNTIME=onnx ns_r2d2_mb)" = "${NS_R2D2_SHARED_MB}+${NS_R2D2_ONNX_MB_PER_RANK}" ]
  [ "$(R2D2_RUNTIME=torch ns_r2d2_mb)" = "${NS_R2D2_SHARED_MB}+${NS_R2D2_MB_PER_RANK}" ]

  [ "$(ns_budget_ranks 8 3400 r2d2)" = 8 ]
  [ "$(awk '{print $2}' "${NS_RANK_BUDGET_DIR}/$$")" = 27200 ]
  [ "$(ns_budget_ranks 8 3400 r2d2)" = 8 ]
  clear_reservations

  [ "$(ns_budget_ranks 20 3400 r2d2 2>/dev/null)" = 10 ]
  clear_reservations

  NS_AVAILABLE_MB=5000 ns_budget_ranks 8 3400 r2d2 >/dev/null 2>&1 && {
    echo "FAIL: 8 ranks of 3400MB granted against 5000MB free"; exit 1
  }
  clear_reservations

  printf '%s %s\n' "$(($(date +%s) + 60))" 27200 >"${NS_RANK_BUDGET_DIR}/${PPID}"
  [ "$(ns_budget_ranks 8 3400 r2d2 2>/dev/null)" = 2 ]
  clear_reservations

  printf '%s %s\n' "$(($(date +%s) + 60))" 27200 >"${NS_RANK_BUDGET_DIR}/999999"
  [ "$(ns_budget_ranks 8 3400 r2d2)" = 8 ]
  [ ! -f "${NS_RANK_BUDGET_DIR}/999999" ]
  clear_reservations

  printf '%s %s\n' "$(($(date +%s) - 1))" 27200 >"${NS_RANK_BUDGET_DIR}/${PPID}"
  [ "$(ns_budget_ranks 8 3400 r2d2)" = 8 ]
  [ ! -f "${NS_RANK_BUDGET_DIR}/${PPID}" ]
  clear_reservations

  [ "$(printf '4242\t999999\t\n4343\t%s\t\n' "$$" | _ns_dead_pools)" = 4242 ]
  [ "$(printf '4242\t\t\n' | _ns_dead_pools)" = 4242 ]
  [ -z "$(printf 'notapgid\t999999\t\nsomething-else\n' | _ns_dead_pools)" ]
  [ -z "$(printf '' | _ns_dead_pools)" ]
  [ "$(_ns_pool_row 4242 'sh -c loop sh /r/run-1/.wsclean-workers')" = "$(printf '4242\t\t/r/run-1')" ]
  [ -z "$(_ns_pool_row 4242 'wsclean-zygote')" ] \
    || { echo "FAIL: a worker that has just exec'd was read as a pool"; exit 1; }
  [ -z "$(_ns_pool_row 4242 'python3 /opt/s.py --serve --fifo /r/run-1/.simulate-workers/3')" ] \
    || { echo "FAIL: a worker's FIFO path was read as a pool"; exit 1; }
  # A multi-node pool serves `.<pool>-workers/<host>`, and its run's
  # .launcher.pid is a pid on the first node, so on any other node it would
  # read as dead and the live pool would be reaped (round 289).
  [ -z "$(_ns_pool_row 4242 'sh -c loop sh /r/run-1/.r2d2-workers/cpu-q-126')" ] \
    || { echo "FAIL: a multi-node pool was read as a reapable pool"; exit 1; }

  # The orphaned run: launcher pid gone, run directory that still has ranks.
  # Reaping these is what would kill the search - so a live run wins over the
  # pid. A real process with the real command line, because this is what pgrep
  # has to see, spelled the way a rank spells it.
  _orphan_dir="$(mktemp -d)"
  _orphan_run="${_orphan_dir}/wsclean-vlaa-20260101T000001Z"
  mkdir -p "${_orphan_run}"
  [ "$(printf '4242\t999999\t%s\n' "${_orphan_run}" | _ns_dead_pools)" = 4242 ]
  printf 'import time\ntime.sleep(30)\n' >"${_orphan_dir}/polychord_wsclean.py"
  python3 "${_orphan_dir}/polychord_wsclean.py" --output-dir "${_orphan_run}" --nlive 50 &
  _orphan_pid=$!
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    ns_run_is_live "${_orphan_run}" && break
    sleep 0.2
  done
  ns_run_is_live "${_orphan_run}" \
    || { echo "FAIL: a live rank on this run must be seen"; kill "${_orphan_pid}"; exit 1; }
  [ -z "$(printf '4242\t999999\t%s\n' "${_orphan_run}" | _ns_dead_pools)" ] \
    || { echo "FAIL: a live run's pool was offered up for killing"
         kill "${_orphan_pid}"; exit 1; }
  [ "$(printf '4242\t999999\t%s\n' "${_orphan_run}-other" | _ns_dead_pools)" = 4242 ] \
    || { echo "FAIL: a dead run's pool must still be reaped"
         kill "${_orphan_pid}"; exit 1; }
  kill "${_orphan_pid}" 2>/dev/null || true
  wait "${_orphan_pid}" 2>/dev/null || true

  # A job the site holds for the run makes it live, with no rank on this host.
  ( site_run_queued() { [ "${1##*/}" = wsclean-vlaa-20260101T000001Z ]; }
    ns_run_is_live "${_orphan_run}" || { echo "FAIL: a queued job must make its run live"; exit 1; }
    ns_run_is_live "${_orphan_run}-other" && { echo "FAIL: another run's job must not make this one live"; exit 1; }
    : )

  # The kill takes the run's ranks, and spares what the site says to keep.
  bash -c 'exec -a "polychord_r2d2.py --output-dir $1" sleep 60' sh "${_orphan_run}" &
  _rank_pid=$!
  bash -c 'exec -a "polychord_r2d2.py --output-dir $1" sleep 60' sh "${_orphan_run}" &
  _kept_pid=$!
  sleep 0.5
  ( site_keeps_process() { [ "$1" = "${_kept_pid}" ]; }; ns_kill_run_ranks "${_orphan_run}" )
  wait "${_rank_pid}" 2>/dev/null || true
  kill -0 "${_rank_pid}" 2>/dev/null && { echo "FAIL: ns_kill_run_ranks left a rank"; kill "${_rank_pid}" "${_kept_pid}"; exit 1; }
  kill -0 "${_kept_pid}" 2>/dev/null || { echo "FAIL: ns_kill_run_ranks killed a process the site keeps"; exit 1; }
  kill "${_kept_pid}"; wait "${_kept_pid}" 2>/dev/null || true
  rm -rf "${_orphan_dir}"

  # Shared memory is paid once: 40960 - 4096 headroom - 8000 shared = 28864,
  # 72 ranks of 400, where 3400 a rank would allow 10.
  [ "$(ns_mb_for_ranks 3 8000+400)" = 9200 ]
  [ "$(ns_mb_for_ranks 3 400)" = 1200 ]
  [ "$(ns_budget_ranks 100 8000+400 r2d2 2>/dev/null)" = 72 ]
  [ "$(awk '{print $2}' "${NS_RANK_BUDGET_DIR}/$$")" = 36800 ]
  clear_reservations
  NS_AVAILABLE_MB=12000 ns_budget_ranks 1 8000+400 r2d2 >/dev/null 2>&1 && {
    echo "FAIL: one rank granted when the shared 8000MB does not fit"; exit 1
  }
  clear_reservations
  [ -n "$(ns_budget_warn_if_over 2 40000+1 r2d2 2>&1)" ]

  ns_budget_warn_if_over 8 3400 r2d2 2>/dev/null
  [ -n "$(ns_budget_warn_if_over 20 3400 r2d2 2>&1)" ]
  [ -z "$(ns_budget_warn_if_over 2 3400 r2d2 2>&1)" ]

  rm -rf "${NS_RANK_BUDGET_DIR}"
  echo "rank-budget self-check passed"
fi
