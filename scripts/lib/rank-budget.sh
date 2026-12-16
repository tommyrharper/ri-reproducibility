# shellcheck shell=bash  # sourced, so no shebang
# Clamp rank count to memory; reservations prevent concurrent overcommit.
# Source this, then call `ns_budget_ranks <requested> <MB per rank> <label>`.
# NS_RANK_BUDGET_DIR and NS_AVAILABLE_MB override state for checks.
# ponytail: fixed MB-per-rank measured on one host; re-measure if the imaging
# stack's resident set changes.

# Rounded-up warm-worker RSS estimates from this repo's images.
NS_R2D2_MB_PER_RANK="${NS_R2D2_MB_PER_RANK:-3500}"
NS_WSCLEAN_MB_PER_RANK="${NS_WSCLEAN_MB_PER_RANK:-200}"

# Left free for the OS, the page cache and the non-worker parts of a run.
NS_RANK_BUDGET_HEADROOM_MB="${NS_RANK_BUDGET_HEADROOM_MB:-4096}"
# Reservation lifetime: until the run's RSS is steady, so later runs size
# from MemAvailable instead.
NS_RANK_BUDGET_RESERVE_SECONDS="${NS_RANK_BUDGET_RESERVE_SECONDS:-60}"

_ns_available_mb() {
  if [ -n "${NS_AVAILABLE_MB:-}" ]; then
    printf '%s\n' "${NS_AVAILABLE_MB}"
    return 0
  fi
  if [ -r /proc/meminfo ]; then
    awk '/^MemAvailable:/ { print int($2 / 1024); found = 1 } END { exit !found }' /proc/meminfo
    return
  fi
  # macOS: containers live in Docker's VM, so use its memory, not the host's.
  if command -v docker >/dev/null 2>&1; then
    _ns_docker_available_mb
    return
  fi
  return 1
}

# Sum `docker stats` human sizes ("3.6GiB") in MB; separate for the self-check.
_ns_mem_string_to_mb() {
  awk '
    function to_mb(v,   n) {
      n = v + 0
      if (v ~ /TiB$/) return n * 1024 * 1024
      if (v ~ /GiB$/) return n * 1024
      if (v ~ /MiB$/) return n
      if (v ~ /KiB$/) return n / 1024
      return n / 1024 / 1024  # bare bytes
    }
    { sum += to_mb($1) }
    END { printf "%d\n", sum }
  '
}

_ns_docker_available_mb() {
  local total_bytes used_mb
  total_bytes="$(docker info --format '{{.MemTotal}}' 2>/dev/null)"
  [ -n "${total_bytes}" ] && [ "${total_bytes}" -gt 0 ] 2>/dev/null || return 1
  used_mb="$(docker stats --no-stream --format '{{.MemUsage}}' 2>/dev/null \
    | awk -F' / ' '{ print $1 }' | _ns_mem_string_to_mb)"
  [ -n "${used_mb}" ] || used_mb=0
  printf '%d\n' "$(( total_bytes / 1024 / 1024 - used_mb ))"
}

# Makes read-decide-reserve atomic across runs. macOS lacks flock(1), so fall
# back to an mkdir spinlock, pruned when its recorded pid is dead.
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

# Match host-visible ranks, `mpirun` and `docker exec` processes by their
# `--output-dir`; anchor the path so run-name prefixes do not match. Sidecars
# use `--fifo-dir` and are excluded because they outlive killed runs.
ns_run_process_pattern() {
  printf 'polychord_[a-z0-9_]*\.py .*--output-dir %s( |$)' "$1"
}

# Whether a job drives `$1`. Check both path spellings because callers may use
# a symlink; a not-yet-created output directory cannot be live.
ns_run_is_live() {
  local dir="$1" real
  pgrep -f "$(ns_run_process_pattern "${dir}")" >/dev/null 2>&1 && return 0
  [ -d "${dir}" ] || return 1
  real="$(cd "${dir}" && pwd -P)"
  [ "${real}" = "${dir}" ] && return 1
  pgrep -f "$(ns_run_process_pattern "${real}")" >/dev/null 2>&1
}

# Print leaked sidecars (~3.4GB each) from `<name><TAB><run dir>` lines. Dead
# if the pid in the name is gone, unless the labelled run is still live: a
# killed launcher can leave its search running. Pid reuse only skips, never reaps.
_ns_dead_sidecar_names() {
  local line name run_dir pid
  while IFS= read -r line; do
    name="${line%%$'\t'*}"
    run_dir=""
    [ "${line}" = "${name}" ] || run_dir="${line#*$'\t'}"
    pid="${name#ri-ns-sidecar-}"
    pid="${pid%%-*}"
    case "${pid}" in
      '' | *[!0-9]*) continue ;;
    esac
    if [ -n "${run_dir}" ] && ns_run_is_live "${run_dir}"; then
      continue
    fi
    kill -0 "${pid}" 2>/dev/null || printf '%s\n' "${name}"
  done
}

ns_reap_leaked_sidecars() {
  local dead
  command -v docker >/dev/null 2>&1 || return 0
  dead="$(docker ps --filter name=ri-ns-sidecar \
      --format '{{.Names}}\t{{.Label "ri.run-dir"}}' 2>/dev/null \
    | _ns_dead_sidecar_names)"
  [ -n "${dead}" ] || return 0
  # Never remove someone else's containers silently.
  # shellcheck disable=SC2086  # container names cannot contain whitespace
  echo "NOTE: removing sidecar container(s) left behind by a run that is gone," \
    "which were holding memory against this run:" ${dead} >&2
  # shellcheck disable=SC2086  # container names cannot contain whitespace
  docker rm --force ${dead} >/dev/null 2>&1 || true
}

# Echoes the rank count to use. Never more than requested, never less than 1.
ns_budget_ranks() {
  local requested="$1" mb_per_rank="$2" label="$3"
  local dir="${NS_RANK_BUDGET_DIR:-${TMPDIR:-/tmp}/ri-ns-rank-budget-$(id -u)}"
  local available reserved=0 budget affordable now entry pid expiry mb

  # Before the read, so a dead run's memory counts as free.
  ns_reap_leaked_sidecars

  # No memory reading means no clamp: a safety net, not a dependency.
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
    # Skip our own: it is replaced below, so counting it would shrink a rerun.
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

  budget=$((available - reserved - NS_RANK_BUDGET_HEADROOM_MB))
  affordable=$((budget / mb_per_rank))

  if [ "${affordable}" -lt "${requested}" ]; then
    if [ "${affordable}" -lt 1 ]; then
      echo "FATAL: not enough free memory for a single ${label} rank:" \
        "${available}MB available, ${reserved}MB reserved by other runs," \
        "${NS_RANK_BUDGET_HEADROOM_MB}MB headroom, ${mb_per_rank}MB needed per rank." \
        "Sidecars left by a dead run were already removed, so this is memory" \
        "something live is holding: wait for the other runs to finish," \
        "or see ./ri health." >&2
      _ns_unlock "${dir}"
      return 1
    fi
    # Explains an otherwise surprising slow run.
    echo "NOTE: ${label} ranks ${requested} -> ${affordable}" \
      "(${available}MB available, ${reserved}MB reserved by other runs," \
      "${mb_per_rank}MB per rank)" >&2
    requested="${affordable}"
  fi

  printf '%s %s\n' "$((now + NS_RANK_BUDGET_RESERVE_SECONDS))" \
    "$((requested * mb_per_rank))" >"${dir}/$$"
  _ns_unlock "${dir}"

  printf '%s\n' "${requested}"
}

# Warn, but obey an explicit NS_MPI_PROCS.
ns_budget_warn_if_over() {
  local requested="$1" mb_per_rank="$2" label="$3"
  local available
  ns_reap_leaked_sidecars
  _ns_available_mb >/dev/null 2>&1 || return 0
  available="$(_ns_available_mb)"
  if [ "$((requested * mb_per_rank))" -gt "$((available - NS_RANK_BUDGET_HEADROOM_MB))" ]; then
    echo "WARNING: ${label} was asked for ${requested} ranks," \
      "~$((requested * mb_per_rank))MB, with only ${available}MB available." \
      "An evaluation the OOM killer takes is never scored, so this costs the" \
      "run rather than the result: the attempt is retried against a fresh" \
      "worker and then the run stops, to be picked up with ./ri resume" \
      "- see docs/robustness.md." >&2
  fi
}

# `bash scripts/lib/rank-budget.sh --self-check` - clamp, refusal, and
# reservations seen by the next caller and dropped once their owner is gone.
if [ "${BASH_SOURCE[0]}" = "$0" ] && [ "${1:-}" = "--self-check" ]; then
  set -euo pipefail
  NS_RANK_BUDGET_DIR="$(mktemp -d)"
  export NS_RANK_BUDGET_DIR
  NS_RANK_BUDGET_HEADROOM_MB=4096

  if _ns_self_check_mb="$(_ns_available_mb)"; then
    [ "${_ns_self_check_mb}" -gt 0 ]
  fi

  [ "$(printf '3.5GiB\n512MiB\n' | _ns_mem_string_to_mb)" = 4096 ]
  [ "$(printf '1024KiB\n' | _ns_mem_string_to_mb)" = 1 ]

  export NS_AVAILABLE_MB=40960
  clear_reservations() { rm -f "${NS_RANK_BUDGET_DIR}"/[0-9]*; }

  ns_reap_leaked_sidecars() { :; }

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

  [ "$(printf 'ri-ns-sidecar-999999-0\nri-ns-sidecar-%s-1\n' "$$" | _ns_dead_sidecar_names)" \
    = "ri-ns-sidecar-999999-0" ]
  [ "$(printf 'ri-ns-sidecar-999999-a1b2c3d4\n' | _ns_dead_sidecar_names)" \
    = "ri-ns-sidecar-999999-a1b2c3d4" ]
  [ -z "$(printf 'ri-ns-sidecar-notapid-0\nsomething-else\n' | _ns_dead_sidecar_names)" ]
  [ -z "$(printf '' | _ns_dead_sidecar_names)" ]

  # Orphaned run: dead launcher pid, live labelled run - the label wins.
  # Real process with a rank's argv, as pgrep sees it.
  _orphan_dir="$(mktemp -d)"
  _orphan_run="${_orphan_dir}/wsclean-vlaa-20260101T000001Z"
  mkdir -p "${_orphan_run}"
  [ "$(printf 'ri-ns-sidecar-999999-0\t%s\n' "${_orphan_run}" | _ns_dead_sidecar_names)" \
    = "ri-ns-sidecar-999999-0" ]
  printf 'import time\ntime.sleep(30)\n' >"${_orphan_dir}/polychord_wsclean.py"
  python3 "${_orphan_dir}/polychord_wsclean.py" --output-dir "${_orphan_run}" --nlive 50 &
  _orphan_pid=$!
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    ns_run_is_live "${_orphan_run}" && break
    sleep 0.2
  done
  ns_run_is_live "${_orphan_run}" \
    || { echo "FAIL: a live rank on this run must be seen"; kill "${_orphan_pid}"; exit 1; }
  [ -z "$(printf 'ri-ns-sidecar-999999-0\t%s\n' "${_orphan_run}" | _ns_dead_sidecar_names)" ] \
    || { echo "FAIL: a live run's sidecar was offered up for removal"
         kill "${_orphan_pid}"; exit 1; }
  [ "$(printf 'ri-ns-sidecar-999999-0\t%s\n' "${_orphan_run}-other" | _ns_dead_sidecar_names)" \
    = "ri-ns-sidecar-999999-0" ] \
    || { echo "FAIL: a dead run's labelled sidecar must still be reaped"
         kill "${_orphan_pid}"; exit 1; }
  kill "${_orphan_pid}" 2>/dev/null || true
  wait "${_orphan_pid}" 2>/dev/null || true
  rm -rf "${_orphan_dir}"

  ns_budget_warn_if_over 8 3400 r2d2 2>/dev/null
  [ -n "$(ns_budget_warn_if_over 20 3400 r2d2 2>&1)" ]
  [ -z "$(ns_budget_warn_if_over 2 3400 r2d2 2>&1)" ]

  rm -rf "${NS_RANK_BUDGET_DIR}"
  echo "rank-budget self-check passed"
fi
