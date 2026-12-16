#!/usr/bin/env bash
# Run the R2D2 x VLA.A PolyChord nested-sampling search.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

# shellcheck source=scripts/lib/defaults.sh
source "${REPO_ROOT}/scripts/lib/defaults.sh"
# shellcheck source=scripts/lib/progress-bar.sh
source "${REPO_ROOT}/scripts/lib/progress-bar.sh"

# FIFO setup needs rank count first. Use Docker's CPU count when `nproc` would
# describe a host larger than the Docker VM.
if command -v nproc >/dev/null 2>&1; then
  HOST_CPUS="$(nproc)"
else
  HOST_CPUS="$(docker info --format '{{.NCPU}}' 2>/dev/null || sysctl -n hw.ncpu)"
fi
# Rank count drives memory use; rank-budget.sh clamps it to available memory.
# shellcheck source=scripts/lib/rank-budget.sh
. "${REPO_ROOT}/scripts/lib/rank-budget.sh"
if [ -z "${NS_MPI_PROCS:-}" ]; then
  if [ "${NS_NLIVE}" -lt "${HOST_CPUS}" ]; then
    NS_MPI_PROCS="${NS_NLIVE}"
  else
    NS_MPI_PROCS="${HOST_CPUS}"
  fi
  # R2D2 throughput plateaus well below one rank per core; see
  # docs/nested-sampling-throughput.md.
  if [ "${NS_MPI_PROCS}" -gt "${NS_R2D2_MAX_RANKS}" ]; then
    NS_MPI_PROCS="${NS_R2D2_MAX_RANKS}"
  fi
  NS_MPI_PROCS="$(ns_budget_ranks "${NS_MPI_PROCS}" "${NS_R2D2_MB_PER_RANK}" r2d2)"
else
  # Honoured, but warned: an overcommitted run fails silently.
  ns_budget_warn_if_over "${NS_MPI_PROCS}" "${NS_R2D2_MB_PER_RANK}" r2d2
fi

if [ -z "${R2D2_OMP_THREADS:-}" ]; then
  R2D2_OMP_THREADS="$(( (HOST_CPUS + NS_MPI_PROCS - 1) / NS_MPI_PROCS ))"
  if [ "${R2D2_OMP_THREADS}" -lt 1 ]; then
    R2D2_OMP_THREADS=1
  fi
fi
R2D2_INTEROP_THREADS="${R2D2_INTEROP_THREADS:-0}"

# shellcheck source=scripts/lib/run-config.sh
. "${REPO_ROOT}/scripts/lib/run-config.sh"
ns_refuse_missing_checkpoints "${CHECKPOINTS_DIR}" "${R2D2_CKPT_NAME}"
# Claim the default only after guards, so refused runs leave no empty result;
# named directories may exist, but not while a job is still in them.
if [ -n "${OUTPUT_DIR:-}" ]; then
  ns_refuse_live_run "${OUTPUT_DIR}"
  mkdir -p "${OUTPUT_DIR}"
  # Normalize once so containment and recorded paths are consistent.
  OUTPUT_DIR="$(cd "${OUTPUT_DIR}" && pwd)"
  ns_refuse_unmounted_run "${OUTPUT_DIR}"
else
  OUTPUT_DIR="$(ns_claim_run_dir "${REPO_ROOT}/results/nested-sampling" r2d2-vlaa-)"
fi
# Written first so an interrupted run can still be resumed exactly.
write_run_config "${OUTPUT_DIR}" r2d2
# FIFOs must be on the REPO_ROOT bind mount all containers share.
SIMULATE_FIFO_DIR="${OUTPUT_DIR}/.simulate-workers"
R2D2_FIFO_DIR="${OUTPUT_DIR}/.r2d2-workers"
rm -rf "${SIMULATE_FIFO_DIR}" "${R2D2_FIFO_DIR}"
mkdir -p "${SIMULATE_FIFO_DIR}" "${R2D2_FIFO_DIR}"
for ((rank = 0; rank < NS_MPI_PROCS; rank++)); do
  mkfifo "${SIMULATE_FIFO_DIR}/${rank}.in" "${SIMULATE_FIFO_DIR}/${rank}.out"
  mkfifo "${R2D2_FIFO_DIR}/${rank}.in" "${R2D2_FIFO_DIR}/${rank}.out"
done

# Shared sidecars, so the daemon is not hit with a `docker run` per rank.
. "${REPO_ROOT}/scripts/lib/start-sidecars.sh"
# Workers start as the container command so their ~0.5-0.9s warm-up overlaps
# PolyChord startup. Keep `/checkpoints` stable: summaries and merge use it.
# Single quotes: $1, $2, ${fifo} are for the container's sh.
# shellcheck disable=SC2016
sidecar_launch "${PLATFORM}" "${MEQTREES_IMAGE}" -- sh -c '
  for fifo in "$1"/*.in; do
    [ -e "${fifo}" ] || continue
    python3 /opt/ri-nested-sampling/simulate_point_source_ms.py \
      --serve --fifo "${fifo%.in}" &
  done
  exec sleep infinity
' sh "${SIMULATE_FIFO_DIR}"
# Thread caps on the container: torch and finufft read them at import.
# PASSIVE stops libgomp spinning after tiny regions (27.7 -> 50.4 req/s); keep
# 2 threads. See docs/nested-sampling-profiling.md.
# shellcheck disable=SC2016
sidecar_launch "${PLATFORM}" "${R2D2_IMAGE}" \
  -v "${CHECKPOINTS_DIR}:/checkpoints:ro" \
  -e OMP_NUM_THREADS="${R2D2_OMP_THREADS}" \
  -e MKL_NUM_THREADS="${R2D2_OMP_THREADS}" \
  -e OPENBLAS_NUM_THREADS="${R2D2_OMP_THREADS}" \
  -e R2D2_INTEROP_THREADS="${R2D2_INTEROP_THREADS:-0}" \
  -e OMP_WAIT_POLICY=PASSIVE \
  -- sh -c '
  python3 "$2" --fifo-dir "$1" &
  exec sleep infinity
' sh "${R2D2_FIFO_DIR}" "${REPO_ROOT}/scripts/lib/nested_sampling/r2d2_serve.py"
# A sidecar too, so its ~0.7s `docker run` overlaps the others. Socket mount
# for ranks falling back to `docker exec`ing their own worker.
sidecar_launch "${PLATFORM}" "${POLYCHORD_IMAGE}" \
  -v "${DOCKER_SOCKET}:/var/run/docker.sock"
POLYCHORD_CONTAINER="${SIDECAR_NAME}"

# The launches above are backgrounded, so a dead daemon is reported here.
if ! docker info --format '{{.NCPU}}' >/dev/null 2>&1; then
  echo "FATAL: Docker daemon is not available" >&2
  exit 1
fi

RUN_COMMAND=(
  docker exec
  -w "${REPO_ROOT}"
  -e REPO_ROOT="${REPO_ROOT}"
  -e MEQTREES_IMAGE="${MEQTREES_IMAGE}"
  -e R2D2_IMAGE="${R2D2_IMAGE}"
  -e CHECKPOINTS_DIR="${CHECKPOINTS_DIR}"
  -e DOCKER_DEFAULT_PLATFORM="${PLATFORM}"
  -e NS_MPI_PROCS="${NS_MPI_PROCS}"
  -e NS_IMAGE_DIM="${NS_IMAGE_DIM}"
  -e NS_MPI_OVERSUBSCRIBE="${NS_MPI_OVERSUBSCRIBE:-}"
  -e NS_SIDECARS="${NS_SIDECARS}"
  -e NS_SIMULATE_FIFO_DIR="${SIMULATE_FIFO_DIR}"
  -e NS_SCRATCH_DIR="${NS_SCRATCH_DIR}"
  -e NS_R2D2_FIFO_DIR="${R2D2_FIFO_DIR}"
  -e NS_ENABLE_PARAMS="${NS_ENABLE_PARAMS:-}"
  -e NS_DISABLE_PARAMS="${NS_DISABLE_PARAMS:-}"
  -e NS_SYNCHRONOUS="${NS_SYNCHRONOUS}"
  -e NS_KEEP_MEASUREMENT_SETS="${NS_KEEP_MEASUREMENT_SETS}"
  # OpenBLAS otherwise spins a thread per host CPU in every rank, starving work.
  -e OMP_NUM_THREADS=1
  -e OPENBLAS_NUM_THREADS=1
  # Skips libfabric's provider scan in MPI_Init (0.25s -> 0.05s); ob1 is what
  # it picks anyway. See docs/nested-sampling-profiling.md.
  -e OMPI_MCA_pml=ob1
  -e OMPI_ALLOW_RUN_AS_ROOT=1
  -e OMPI_ALLOW_RUN_AS_ROOT_CONFIRM=1
  -e R2D2_OMP_THREADS="${R2D2_OMP_THREADS}"
  -e R2D2_INTEROP_THREADS="${R2D2_INTEROP_THREADS:-1}"
  "${POLYCHORD_CONTAINER}"
  mpirun
  --allow-run-as-root
  # Match Open MPI's slot units to `nproc`'s hardware-thread rank count.
  --use-hwthread-cpus
  ${NS_MPI_OVERSUBSCRIBE:+--oversubscribe}
  -np "${NS_MPI_PROCS}"
  python3 /opt/ri-nested-sampling/polychord_r2d2.py
  --output-dir "${OUTPUT_DIR}"
  --repo-root "${REPO_ROOT}"
  --meqtrees-image "${MEQTREES_IMAGE}"
  --r2d2-image "${R2D2_IMAGE}"
  --checkpoints-dir "${CHECKPOINTS_DIR}"
  --nlive "${NS_NLIVE}"
  --num-repeats "${NS_NUM_REPEATS}"
  --max-ndead "${NS_MAX_NDEAD}"
  --seed "${NS_SEED}"
  --metric "${NS_METRIC}"
  --platform "${PLATFORM}"
)

scripts/record-environment.sh \
  --tool polychord \
  --image "${POLYCHORD_IMAGE}" \
  --config docs/nested-sampling.md \
  -- "${RUN_COMMAND[@]}"

# Waited only now so the manifest write overlaps container startup.
sidecar_wait

mkdir -p "${OUTPUT_DIR}/evaluations"
run_with_retries "${NS_RETRIES}" "${OUTPUT_DIR}" "${NS_MAX_NDEAD}" "${NS_NLIVE}" -- "${RUN_COMMAND[@]}"

# Best effort: never fail a finished run. See docs/nested-sampling-benchmarks.md.
uv run scripts/bench.py record "${OUTPUT_DIR}" || true

rm -rf "${SIMULATE_FIFO_DIR}" "${R2D2_FIFO_DIR}"
echo "OK: nested-sampling R2D2 output in ${OUTPUT_DIR}"
