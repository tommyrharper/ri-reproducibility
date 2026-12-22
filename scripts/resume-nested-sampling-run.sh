#!/usr/bin/env bash
# Resume an interrupted nested-sampling run.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

# shellcheck source=scripts/lib/progress-bar.sh
. "${REPO_ROOT}/scripts/lib/progress-bar.sh"
# shellcheck source=scripts/lib/rank-budget.sh
. "${REPO_ROOT}/scripts/lib/rank-budget.sh"

if [ "${1:-}" = "--self-check" ]; then
  TMP="$(mktemp -d)"
  trap 'rm -rf "${TMP}"' EXIT
  FAKE_RUN="$(cd "${TMP}" && pwd)/r2d2-selfcheck"
  mkdir -p "${FAKE_RUN}/chains"
  echo "NS_ALGORITHM=r2d2" > "${FAKE_RUN}/run.env"
  echo '{}' > "${FAKE_RUN}/summary.json"

  ns_run_is_live "${FAKE_RUN}" && { echo "FAIL: nothing is running, so the guard must not fire"; exit 1; }

  printf 'import time\ntime.sleep(30)\n' > "${TMP}/polychord_r2d2.py"
  python3 "${TMP}/polychord_r2d2.py" --output-dir "${FAKE_RUN}" --nlive 50 &
  FAKE_PID=$!
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    ns_run_is_live "${FAKE_RUN}" && break
    sleep 0.2
  done
  ns_run_is_live "${FAKE_RUN}" || { echo "FAIL: a live rank on this run must be seen"; exit 1; }
  ns_run_is_live "${FAKE_RUN%-selfcheck}" && { echo "FAIL: a prefix of the run directory must not match"; exit 1; }

  if OUT="$(bash "$0" "${FAKE_RUN}" 2>&1)"; then
    echo "FAIL: resuming a live run must refuse, got: ${OUT}"
    exit 1
  fi
  case "${OUT}" in
    *"still running"*) ;;
    *) echo "FAIL: the refusal must say why, got: ${OUT}"; exit 1 ;;
  esac

  kill "${FAKE_PID}" 2>/dev/null || true
  wait "${FAKE_PID}" 2>/dev/null || true

  SHORT_RUN="${TMP}/wsclean-selfcheck"
  mkdir -p "${SHORT_RUN}"
  printf 'NS_ALGORITHM=wsclean\nNS_MPI_PROCS=8\n' >"${SHORT_RUN}/run.env"
  # No SIFs there, so the run script the resume execs into stops at its
  # image check rather than starting a search - whether or not this host
  # has apptainer.
  export SIF_DIR="${TMP}/no-images" APPTAINER=/bin/true NS_IMAGES_FROM_DOCKER=0
  export NS_RANK_BUDGET_DIR="${TMP}/budget"

  OUT="$(NS_AVAILABLE_MB=4900 bash "$0" "${SHORT_RUN}" 2>&1 || true)"
  case "${OUT}" in
    *"Resuming wsclean-selfcheck (wsclean, 0 evaluations already done, 4 ranks)"*) ;;
    *) echo "FAIL: resume must re-clamp the recorded rank count, got: ${OUT}"; exit 1 ;;
  esac

  if ! grep -q '^20.*Z resumed at 0 evaluations$' "${SHORT_RUN}/restarts.log"; then
    echo "FAIL: a resume must record its downtime, got:" \
      "$(cat "${SHORT_RUN}/restarts.log" 2>/dev/null)"
    exit 1
  fi

  if OUT="$(NS_AVAILABLE_MB=1 bash "$0" "${SHORT_RUN}" 2>&1)"; then
    echo "FAIL: resuming with no memory for a rank must refuse, got: ${OUT}"
    exit 1
  fi
  case "${OUT}" in
    *"not enough free memory"*) ;;
    *) echo "FAIL: the refusal must say why, got: ${OUT}"; exit 1 ;;
  esac
  if [ "$(wc -l <"${SHORT_RUN}/restarts.log" | tr -d ' ')" != 1 ]; then
    echo "FAIL: a refused resume must record nothing, got:" \
      "$(cat "${SHORT_RUN}/restarts.log")"
    exit 1
  fi

  COUNT_RUN="${TMP}/wsclean-counted"
  mkdir -p "${COUNT_RUN}/evaluations/eval-0001-a" \
           "${COUNT_RUN}/evaluations/eval-0002-b" \
           "${COUNT_RUN}/evaluations/eval-0003-c"
  printf 'NS_ALGORITHM=wsclean\nNS_MPI_PROCS=1\n' >"${COUNT_RUN}/run.env"
  echo '{}' >"${COUNT_RUN}/evaluations/eval-0001-a/metrics.json"
  echo '{}' >"${COUNT_RUN}/evaluations/eval-0002-b/metrics.json"
  echo '{}' >"${COUNT_RUN}/evaluations/eval-0004-d.json"

  OUT="$(NS_AVAILABLE_MB=4900 bash "$0" "${COUNT_RUN}" 2>&1 || true)"
  case "${OUT}" in
    *"(wsclean, 3 evaluations already done, 1 rank)"*) ;;
    *) echo "FAIL: resume must count scored evaluations, got: ${OUT}"; exit 1 ;;
  esac
  case "${OUT}" in
    *"is missing - ./ri images import"*) ;;
    *) echo "FAIL: the run script must refuse to start without its SIFs, got: ${OUT}"; exit 1 ;;
  esac

  echo '{ "evaluations": [] }' >"${COUNT_RUN}/summary.json"
  OUT="$(NS_NO_BUILD=1 NS_AVAILABLE_MB=4900 bash "$0" "${COUNT_RUN}" 2>&1 || true)"
  case "${OUT}" in
    *"already finished"*) ;;
    *) echo "FAIL: a finished run must not be resumed, got: ${OUT}"; exit 1 ;;
  esac
  printf '{\n  "evaluations": [\n    {\n      "eval_id": 1,\n      "para' \
    >"${COUNT_RUN}/summary.json"
  OUT="$(NS_NO_BUILD=1 NS_AVAILABLE_MB=4900 bash "$0" "${COUNT_RUN}" 2>&1 || true)"
  case "${OUT}" in
    *"already finished"*)
      echo "FAIL: a torn summary must not count as finished, got: ${OUT}"; exit 1 ;;
  esac
  case "${OUT}" in
    *"half-written summary.json"*"3 evaluations already done"*) ;;
    *) echo "FAIL: the resume must say it is rewriting the summary, got: ${OUT}"; exit 1 ;;
  esac
  rm -f "${COUNT_RUN}/summary.json"

  echo 'csd3 x/y' >"${COUNT_RUN}/.pulled-from"
  OUT="$(bash "$0" "${COUNT_RUN}" 2>&1 || true)"
  case "${OUT}" in
    *"./ri remote --site csd3 -- resume wsclean-counted"*) ;;
    *) echo "FAIL: a pulled run must be resumed where it came from, got: ${OUT}"; exit 1 ;;
  esac

  echo "resume-nested-sampling-run self-check passed"
  exit 0
fi

RUN="${1:-}"
if [ -z "${RUN}" ]; then
  echo "usage: $0 <run directory or name>" >&2
  echo "       ./ri runs lists what there is to resume" >&2
  exit 2
fi

# Resolve path or bare name printed by `./ri runs`.
if [ -d "${RUN}" ]; then
  RUN_DIR="$(cd "${RUN}" && pwd)"
elif [ -d "results/nested-sampling/${RUN}" ]; then
  RUN_DIR="$(cd "results/nested-sampling/${RUN}" && pwd)"
else
  echo "FATAL: no such run: ${RUN}" >&2
  echo "       ./ri runs lists what there is to resume" >&2
  exit 1
fi

# A run `./ri pull` copied here: its search, and anything it has written
# since, is at the site it came from.
if [ -f "${RUN_DIR}/.pulled-from" ]; then
  read -r _from _ <"${RUN_DIR}/.pulled-from"
  echo "FATAL: ${RUN_DIR##*/} is a copy pulled from ${_from}; resume it there:" >&2
  echo "       ./ri remote --site ${_from} -- resume ${RUN_DIR##*/}" >&2
  exit 1
fi

if ns_run_is_live "${RUN_DIR}"; then
  echo "FATAL: ${RUN_DIR##*/} is still running, so there is nothing to resume." >&2
  echo "       A second job over the same checkpoint would corrupt both." >&2
  echo "       Watch it instead:  ./ri health ${RUN_DIR##*/}" >&2
  exit 1
fi

# Complete, parseable summary means finished; partial summary is rebuilt from
# checkpoint and cached evaluations.
if [ -s "${RUN_DIR}/summary.json" ] \
  && python3 -c 'import json,sys; json.load(open(sys.argv[1]))' \
       "${RUN_DIR}/summary.json" >/dev/null 2>&1; then
  echo "Nothing to do: ${RUN_DIR##*/} already finished (it has a summary.json)."
  echo "Start a new search instead, or delete the summary to force a rerun."
  exit 0
fi
if [ -e "${RUN_DIR}/summary.json" ]; then
  echo "${RUN_DIR##*/} has a half-written summary.json, so it did not finish."
  echo "Resuming rewrites it from the evaluations already on disk."
fi

if [ ! -e "${RUN_DIR}/run.env" ]; then
  # Covers pre-run.env runs and directories that were never runs.
  echo "FATAL: ${RUN_DIR##*/} has no run.env, so its settings are unknown." >&2
  echo "       Resume it by hand with the flags it was started with:" >&2
  echo "       ./ri search <imager> --output-dir ${RUN_DIR}" >&2
  exit 1
fi

# Export run.env values as the same environment overrides flags produce.
set -a
# shellcheck disable=SC1091
. "${RUN_DIR}/run.env"
set +a
export OUTPUT_DIR="${RUN_DIR}"
# Tuning is recorded only when on, so a run without it resumes untuned
# whatever defaults.toml says now.
if ! grep -q '^NS_WSCLEAN_TUNE=' "${RUN_DIR}/run.env"; then
  export NS_WSCLEAN_TUNE=0
fi
# A run.env from before round 141 has no R2D2_RUNTIME and was torch; without
# this it would resume under the newer onnx default.
if [ "${NS_ALGORITHM}" = r2d2 ] && ! grep -q '^R2D2_RUNTIME=' "${RUN_DIR}/run.env"; then
  export R2D2_RUNTIME="${R2D2_RUNTIME:-torch}"
fi
# Likewise a TensorRT run.env from before round 215 without R2D2_TRT_SHARED
# ran per-worker engines, not the newer shared default.
if [ "${NS_ALGORITHM}" = r2d2 ] && ! grep -q '^R2D2_TRT_SHARED=' "${RUN_DIR}/run.env"; then
  export R2D2_TRT_SHARED="${R2D2_TRT_SHARED:-0}"
fi
# And one from before round 327 without R2D2_TRT_BATCH sent single forwards.
if [ "${NS_ALGORITHM}" = r2d2 ] && ! grep -q '^R2D2_TRT_BATCH=' "${RUN_DIR}/run.env"; then
  export R2D2_TRT_BATCH="${R2D2_TRT_BATCH:-1}"
fi

case "${NS_ALGORITHM}" in
  r2d2) RUN_SCRIPT="scripts/run-nested-sampling-r2d2.sh"
        MB_PER_RANK="$(ns_r2d2_mb)" ;;  # run.env may set R2D2_RUNTIME
  wsclean) RUN_SCRIPT="scripts/run-nested-sampling.sh"
        MB_PER_RANK="${NS_WSCLEAN_MB_PER_RANK}" ;;
  *)
    echo "FATAL: ${RUN_DIR}/run.env has an unknown NS_ALGORITHM=${NS_ALGORITHM}" >&2
    exit 1
    ;;
esac

# Re-clamp ranks against current memory; checkpoints resume safely with fewer
# ranks, but refuse before evaluation 1 if none fits.
if [ -n "${NS_MPI_PROCS:-}" ]; then
  # No `export`: `set -a` above already marked it, and reassigning keeps that.
  NS_MPI_PROCS="$(ns_budget_ranks "${NS_MPI_PROCS}" "${MB_PER_RANK}" "${NS_ALGORITHM}")"
fi

# Count scored evaluations; guard missing evaluations/ under `pipefail`.
DONE=0
if [ -d "${RUN_DIR}/evaluations" ]; then
  DONE="$(_ns_completed_evals "${RUN_DIR}")"
fi
if [ "${NS_MPI_PROCS:-}" = 1 ]; then RANKS="1 rank"; else RANKS="${NS_MPI_PROCS:-?} ranks"; fi
# Record downtime beside automatic retries; health excludes it.
printf '%s resumed at %s evaluations\n' \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${DONE}" >>"${RUN_DIR}/restarts.log"
echo "Resuming ${RUN_DIR##*/} (${NS_ALGORITHM}, ${DONE} evaluations already done," \
  "${RANKS})"
exec "${RUN_SCRIPT}"
