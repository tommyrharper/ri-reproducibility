# shellcheck shell=bash  # sourced, so no shebang
# Start sidecars for `docker exec`; export NS_SIDECARS. Requires REPO_ROOT.
# API: start_sidecars, sidecar_launch, sidecar_wait; `--` replaces sleep.
SIDECAR_NAMES=()
_SIDECAR_PIDS=()
_SIDECAR_COMMANDS=()
_SIDECAR_JSON=""

# Shared host /dev/shm dir for in-flight Measurement Sets, so containers avoid
# copying between private tmpfses. Off when host /dev/shm is unwritable.
if [ -z "${NS_SCRATCH_DIR:-}" ] && [ -w /dev/shm ]; then
  NS_SCRATCH_DIR="/dev/shm/ri-ns-scratch-$$"
  mkdir -p "${NS_SCRATCH_DIR}"
fi
export NS_SCRATCH_DIR="${NS_SCRATCH_DIR:-}"

# Backgrounded: waiting on `docker rm` costs ~0.4s (8% of wall clock) after
# results are on disk. It outlives this shell and finishes.
_sidecar_remove() {
  if [ "${#SIDECAR_NAMES[@]}" -gt 0 ]; then
    docker rm --force "${SIDECAR_NAMES[@]}" >/dev/null 2>&1 &
  fi
  if [ -n "${NS_SCRATCH_DIR:-}" ]; then
    # Root-owned leftovers must not fail a successful search.
    rm -rf "${NS_SCRATCH_DIR}" 2>/dev/null || true
  fi
}

sidecar_launch() {
  local platform="$1" image="$2" name
  local -a args=() command=(sleep infinity)
  shift 2
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "--" ]; then
      shift
      command=("$@")
      break
    fi
    args+=("$1")
    shift
  done
  name="ri-ns-sidecar-$$-${#SIDECAR_NAMES[@]}"
  SIDECAR_NAME="${name}"
  # Owning run, for rank-budget.sh's leak rule: this shell's pid can die while
  # the run lives on, so the pid alone got live containers reaped. Without
  # OUTPUT_DIR (self-check) the pid rule applies.
  local -a label=()
  if [ -n "${OUTPUT_DIR:-}" ]; then
    label=(--label "ri.run-dir=${OUTPUT_DIR}")
  fi
  # bash 3.2 (macOS) errors on empty arrays under `set -u`; `${a[@]+"${a[@]}"}`
  # guards that, and cannot wrap a slice, hence a separate array.
  local -a entrypoint_args=()
  if [ "${#command[@]}" -gt 1 ]; then
    entrypoint_args=("${command[@]:1}")
  fi
  local -a scratch_args=()
  if [ -n "${NS_SCRATCH_DIR:-}" ]; then
    # Also in the env so the simulator builds in place and renames instead of
    # copying - see scratch_root_for() in simulate_point_source_ms.py.
    scratch_args=(-v "${NS_SCRATCH_DIR}:${NS_SCRATCH_DIR}" -e "NS_SCRATCH_DIR=${NS_SCRATCH_DIR}")
  fi
  local -a run=(
    docker run --detach --rm --name "${name}"
    ${label[@]+"${label[@]}"}
    --network none
    --shm-size 512m
    --platform "${platform}"
    -v "${REPO_ROOT}:${REPO_ROOT}"
    ${scratch_args[@]+"${scratch_args[@]}"}
    ${args[@]+"${args[@]}"}
    --entrypoint "${command[0]}" "${image}" ${entrypoint_args[@]+"${entrypoint_args[@]}"}
  )
  # For sidecar_restore. %q-quoted string since bash has no array of arrays;
  # the eval only ever sees this shell's own quoting.
  _SIDECAR_COMMANDS+=("$(printf '%q ' "${run[@]}")")
  "${run[@]}" >/dev/null &
  _SIDECAR_PIDS+=("$!")
  SIDECAR_NAMES+=("${SIDECAR_NAME}")
  _SIDECAR_JSON="${_SIDECAR_JSON}${_SIDECAR_JSON:+,}\"${image}\":\"${SIDECAR_NAME}\""
  # Exported now so callers can build commands while containers start.
  export NS_SIDECARS="{${_SIDECAR_JSON}}"
  # EXIT does not fire on uncaught signals; a leaked R2D2 sidecar holds ~33.7GB
  # against later runs' memory budget. Double cleanup is harmless.
  trap '_sidecar_remove' EXIT
  trap '_sidecar_remove; exit 130' INT
  trap '_sidecar_remove; exit 143' TERM
}

# Restore gone containers before retry; workers recreate over bind-mounted FIFOs.
sidecar_restore() {
  local i restarted=0
  for i in "${!SIDECAR_NAMES[@]}"; do
    if [ "$(docker inspect --format '{{.State.Running}}' "${SIDECAR_NAMES[$i]}" 2>/dev/null)" = "true" ]; then
      continue
    fi
    echo "sidecar_restore: ${SIDECAR_NAMES[$i]} is gone, starting it again" >&2
    # A container the daemon still records keeps the name despite `--rm`.
    docker rm --force "${SIDECAR_NAMES[$i]}" >/dev/null 2>&1 || true
    eval "${_SIDECAR_COMMANDS[$i]}" >/dev/null &
    _SIDECAR_PIDS+=("$!")
    restarted=1
  done
  if [ "${restarted}" = 1 ]; then
    sidecar_wait
  fi
}

sidecar_wait() {
  local pid
  for pid in ${_SIDECAR_PIDS[@]+"${_SIDECAR_PIDS[@]}"}; do
    wait "${pid}"
  done
  _SIDECAR_PIDS=()
}

start_sidecars() {
  local platform="$1" image
  shift
  for image in "$@"; do
    sidecar_launch "${platform}" "${image}"
  done
  sidecar_wait
}

# `bash scripts/lib/start-sidecars.sh --self-check` - checks isolated container
# arguments and NS_SIDECARS mapping with a stub `docker`.
if [ "${BASH_SOURCE[0]}" = "$0" ] && [ "${1:-}" = "--self-check" ]; then
  set -euo pipefail
  REPO_ROOT="${REPO_ROOT:-$(pwd)}"
  _log="$(mktemp)"
  # SC2329 is shellcheck 0.11's name for SC2317; both for mixed runner images.
  # shellcheck disable=SC2317,SC2329  # called indirectly, by sidecar_launch below
  docker() { printf '%s\n' "$*" >>"${_log}"; }
  sidecar_launch linux/amd64 img:a -v /sock:/sock
  sidecar_launch linux/amd64 img:b
  sidecar_launch linux/amd64 img:c -- sh -c 'echo hi' sh /some/dir
  sidecar_wait
  grep -q -- '-v /sock:/sock --entrypoint sleep img:a infinity' "${_log}"
  grep -q -- '--entrypoint sleep img:b infinity' "${_log}"
  grep -q -- 'img:b.*/sock' "${_log}" && {
    echo "FAIL: img:a's -v flag leaked into img:b"; exit 1
  }
  grep -q -- "--entrypoint sh img:c -c echo hi sh /some/dir" "${_log}"
  # Every container gets the MS scratch tmpfs or the imager cannot open it.
  if [ -n "${NS_SCRATCH_DIR}" ]; then
    [ "$(grep -c -- "-v ${NS_SCRATCH_DIR}:${NS_SCRATCH_DIR}" "${_log}")" = 3 ] \
      || { echo "FAIL: the scratch mount did not reach all three containers"; exit 1; }
    # The simulator reads its destination from this environment variable.
    [ "$(grep -c -- "-e NS_SCRATCH_DIR=${NS_SCRATCH_DIR}" "${_log}")" = 3 ] \
      || { echo "FAIL: NS_SCRATCH_DIR did not reach all three containers"; exit 1; }
  fi
  [ "${NS_SIDECARS}" = '{"img:a":"ri-ns-sidecar-'"$$"'-0","img:b":"ri-ns-sidecar-'"$$"'-1","img:c":"ri-ns-sidecar-'"$$"'-2"}' ]
  # Without OUTPUT_DIR, the pid rule in rank-budget.sh applies.
  grep -q -- 'ri.run-dir' "${_log}" && { echo "FAIL: labelled with no OUTPUT_DIR"; exit 1; }
  # With one, the label stops rank-budget.sh reaping a live run's containers.
  : >"${_log}"
  OUTPUT_DIR=/some/run sidecar_launch linux/amd64 img:d
  sidecar_wait
  grep -q -- '--label ri.run-dir=/some/run' "${_log}"

  # Restore keeps retries from execing into a dead container; live ones stay.
  SIDECAR_NAMES=()
  _SIDECAR_PIDS=()
  _SIDECAR_COMMANDS=()
  _SIDECAR_JSON=""
  _gone=""
  docker() {
    printf '%s\n' "$*" >>"${_log}"
    if [ "$1" = inspect ]; then
      case " $* " in *" ${_gone} "*) return 1 ;; esac
      echo true
    fi
  }
  OUTPUT_DIR=/some/run sidecar_launch linux/amd64 img:e -v /sock:/sock
  OUTPUT_DIR=/some/run sidecar_launch linux/amd64 img:f
  sidecar_wait
  : >"${_log}"
  sidecar_restore
  grep -q -- 'run --detach' "${_log}" && {
    echo "FAIL: restarted a sidecar that was still running"; exit 1
  }
  _gone="${SIDECAR_NAMES[1]}"
  : >"${_log}"
  sidecar_restore 2>/dev/null
  grep -q -- "run --detach --rm --name ${SIDECAR_NAMES[1]} .*--entrypoint sleep img:f" "${_log}" \
    || { echo "FAIL: a sidecar that is gone was not started again"; exit 1; }
  grep -q -- 'img:e' "${_log}" && {
    echo "FAIL: restarted the sidecar that was still running"; exit 1
  }
  rm -f "${_log}"
  echo "start-sidecars self-check passed"
fi
