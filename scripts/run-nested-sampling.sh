#!/usr/bin/env bash
# Run the WSClean x VLA.A PolyChord nested-sampling search.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_ROOT}"

# shellcheck source=scripts/lib/defaults.sh
source "${REPO_ROOT}/scripts/lib/defaults.sh"
# shellcheck source=scripts/lib/progress-bar.sh
source "${REPO_ROOT}/scripts/lib/progress-bar.sh"

ns_require_sifs "${MEQTREES_SIF}" "${WSCLEAN_SIF}" "${POLYCHORD_SIF}"
ns_warn_stale_wsclean_sif "${WSCLEAN_SIF}"

# Inside a Slurm job this is the allocation, not the node. GNU nproc honours OMP_NUM_THREADS,
# which CSD3's login environment exports as 1 and sbatch carries into the job.
HOST_CPUS="$(env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc)"
# shellcheck source=scripts/lib/rank-budget.sh
. "${REPO_ROOT}/scripts/lib/rank-budget.sh"
# shellcheck source=scripts/lib/run-config.sh
. "${REPO_ROOT}/scripts/lib/run-config.sh"
if [ -n "${OUTPUT_DIR:-}" ]; then
  ns_refuse_live_run "${OUTPUT_DIR}"
  mkdir -p "${OUTPUT_DIR}"
  OUTPUT_DIR="$(cd "${OUTPUT_DIR}" && pwd)"
  ns_refuse_unmounted_run "${OUTPUT_DIR}"
else
  OUTPUT_DIR="$(ns_claim_run_dir "${REPO_ROOT}/results/nested-sampling" wsclean-vlaa-)"
fi
ns_warn_file_quota "${OUTPUT_DIR}" "${NS_NLIVE}" "${NS_NUM_REPEATS}" "${NS_MAX_NDEAD}"
# With a scheduler the search leaves here: a job runs this script again inside its allocation,
# where the cores and memory below are the job's (site_launch, scripts/lib/site.sh).
export OUTPUT_DIR
site_launch "${OUTPUT_DIR}" wsclean "${NS_WSCLEAN_MB_PER_RANK}" scripts/run-nested-sampling.sh
ns_use_patched_wsclean_sif "${HOST_CPUS}"
if [ -z "${NS_MPI_PROCS:-}" ]; then
  if [ "${NS_NLIVE}" -lt "${HOST_CPUS}" ]; then
    NS_MPI_PROCS="${NS_NLIVE}"
  else
    NS_MPI_PROCS="${HOST_CPUS}"
  fi
  NS_MPI_PROCS="$(ns_budget_ranks "${NS_MPI_PROCS}" "${NS_WSCLEAN_MB_PER_RANK}" wsclean)"
else
  ns_budget_warn_if_over "${NS_MPI_PROCS}" "${NS_WSCLEAN_MB_PER_RANK}" wsclean
fi

write_run_config "${OUTPUT_DIR}" wsclean
# One FIFO pair per rank per worker kind, under the run directory so the
# pools and the ranks - all bound to REPO_ROOT - see them at the same path.
SIMULATE_FIFO_DIR="${OUTPUT_DIR}/.simulate-workers"
WSCLEAN_FIFO_DIR="${OUTPUT_DIR}/.wsclean-workers"
rm -rf "${SIMULATE_FIFO_DIR}" "${WSCLEAN_FIFO_DIR}"
mkdir -p "${SIMULATE_FIFO_DIR}" "${WSCLEAN_FIFO_DIR}"
for ((rank = 0; rank < NS_MPI_PROCS; rank++)); do
  mkfifo "${SIMULATE_FIFO_DIR}/${rank}.in" "${SIMULATE_FIFO_DIR}/${rank}.out"
  mkfifo "${WSCLEAN_FIFO_DIR}/${rank}.in" "${WSCLEAN_FIFO_DIR}/${rank}.out"
done

. "${REPO_ROOT}/scripts/lib/start-sidecars.sh"
# One simulate worker per rank; its loop starts it again when it dies or its rank closes the
# FIFO, and the rank reconnects (common.py). The pid file is how a rank kills a wedged one
# (FifoWorker.kill). The working tree is bound over the baked copy, so the run executes this
# checkout.
#
# Single quotes defer $1, ${fifo} and ${base} to the container's own sh.
# shellcheck disable=SC2016
sidecar_launch "${MEQTREES_SIF}" \
  --bind "${REPO_ROOT}/scripts/lib/nested_sampling:/opt/ri-nested-sampling" \
  -- sh -c '
  for fifo in "$1"/*.in; do
    [ -e "${fifo}" ] || continue
    base="${fifo%.in}"
    ( while :; do
        python3 /opt/ri-nested-sampling/simulate_point_source_ms.py \
          --serve --fifo "${base}" & echo $! >"${base}.pid"; wait $!
      done ) &
  done
  wait
' sh "${SIMULATE_FIFO_DIR}"
# The WSClean fork server, one per rank over a FIFO pair: a rank inside polychord.sif cannot
# start another SIF. The malloc tunables keep freed blocks in the heap, so each gridding pass
# reuses pages: ~6.5ms less kernel time per evaluation at 38 ranks (docs/csd3-speed.md, round
# 28). 2^62, not 1GB: WSClean sizes its buffers from the machine's RAM (47-110GB virtual on a
# CSD3 node), so at 1GB they were still mmapped per pass (round 41).
# shellcheck disable=SC2016
sidecar_launch "${WSCLEAN_SIF}" -- sh -c '
  for fifo in "$1"/*.in; do
    [ -e "${fifo}" ] || continue
    base="${fifo%.in}"
    ( while :; do
        GLIBC_TUNABLES=glibc.malloc.mmap_threshold=4611686018427387904:glibc.malloc.trim_threshold=4611686018427387904:glibc.malloc.top_pad=67108864 \
          wsclean-zygote <"${fifo}" >"${base}.out" & echo $! >"${base}.pid"; wait $!
      done ) &
  done
  wait
' sh "${WSCLEAN_FIFO_DIR}"

sidecar_binds
RUN_COMMAND=(
  env
  REPO_ROOT="${REPO_ROOT}"
  MEQTREES_IMAGE="${MEQTREES_SIF}"
  WSCLEAN_IMAGE="${WSCLEAN_SIF}"
  NS_MPI_PROCS="${NS_MPI_PROCS}"
  NS_IMAGE_DIM="${NS_IMAGE_DIM}"
  NS_MPI_OVERSUBSCRIBE="${NS_MPI_OVERSUBSCRIBE:-}"
  NS_SIMULATE_FIFO_DIR="${SIMULATE_FIFO_DIR}"
  NS_WSCLEAN_FIFO_DIR="${WSCLEAN_FIFO_DIR}"
  NS_SCRATCH_DIR="${NS_SCRATCH_DIR}"
  NS_ENABLE_PARAMS="${NS_ENABLE_PARAMS:-}"
  NS_DISABLE_PARAMS="${NS_DISABLE_PARAMS:-}"
  NS_SYNCHRONOUS="${NS_SYNCHRONOUS}"
  NS_RESCORE="${NS_RESCORE:+$(realpath "${NS_RESCORE}")}"
  NS_CHAINS_TMPFS="${NS_CHAINS_TMPFS:-1}"
  NS_KEEP_MEASUREMENT_SETS="${NS_KEEP_MEASUREMENT_SETS}"
  NS_WSCLEAN_MGAIN="${NS_WSCLEAN_MGAIN}"
  NS_WSCLEAN_NITER="${NS_WSCLEAN_NITER}"
  NS_WSCLEAN_TUNE="${NS_WSCLEAN_TUNE}"
  NS_WSCLEAN_TUNE_BUDGET="${NS_WSCLEAN_TUNE_BUDGET}"
  OMP_NUM_THREADS=1
  OPENBLAS_NUM_THREADS=1
  OMPI_MCA_pml=ob1
  # mpirun forks every rank itself. Inside a Slurm job Open MPI would read the job's task count
  # (one) as the slot count and refuse -np.
  OMPI_MCA_ras=^slurm
  OMPI_MCA_plm=^slurm
  "${APPTAINER}" exec --pwd "${REPO_ROOT}"
  "${SIDECAR_BINDS[@]}"
  --bind "${REPO_ROOT}/scripts/lib/nested_sampling:/opt/ri-nested-sampling"
  "${POLYCHORD_SIF}"
  mpirun
  --use-hwthread-cpus
  # Each rank pins itself and its two workers to one CPU (pin_rank_cpu() in
  # common.py); Open MPI's own per-socket binding would hide most CPUs from it.
  --bind-to none
  ${NS_MPI_OVERSUBSCRIBE:+--oversubscribe}
  -np "${NS_MPI_PROCS}"
  python3 /opt/ri-nested-sampling/polychord_wsclean.py
  --output-dir "${OUTPUT_DIR}"
  --meqtrees-image "${MEQTREES_SIF}"
  --wsclean-image "${WSCLEAN_SIF}"
  --nlive "${NS_NLIVE}"
  --num-repeats "${NS_NUM_REPEATS}"
  --max-ndead "${NS_MAX_NDEAD}"
  --seed "${NS_SEED}"
  --metric "${NS_METRIC}"
  --platform "${PLATFORM}"
)

scripts/record-environment.sh \
  --tool polychord \
  --image "${POLYCHORD_SIF}" \
  --config docs/nested-sampling.md \
  -- "${RUN_COMMAND[@]}"

mkdir -p "${OUTPUT_DIR}/evaluations"
run_with_retries "${NS_RETRIES}" "${OUTPUT_DIR}" "${NS_MAX_NDEAD}" "${NS_NLIVE}" -- "${RUN_COMMAND[@]}"

# One benchmarks.jsonl row per finished search (docs/nested-sampling-benchmarks.md).
# Best effort: never fail a finished run over it.
uv run scripts/bench.py record "${OUTPUT_DIR}" || true

# Pools first: once the ranks let go of the FIFOs their loops start workers again, which write
# pid files into the directory being removed.
_sidecar_remove
rm -rf "${SIMULATE_FIFO_DIR}" "${WSCLEAN_FIFO_DIR}"
echo "OK: nested-sampling output in ${OUTPUT_DIR}"
