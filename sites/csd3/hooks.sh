# shellcheck shell=bash  # sourced by scripts/lib/site.sh
# CSD3's answers to the hooks (sites/CONTRACT.md): a run is a Slurm job, in an
# environment that stays off /home, on one node or several. docs/cluster.md.
# shellcheck source=sites/csd3/slurm.sh
. "${BASH_SOURCE[0]%/*}/slurm.sh"

site_submits() { ns_should_submit; }

site_submit() {
  local run_dir="$1" kind="$2" memory="$3"
  shift 3
  # ./ri's --account, --partition, --time and --qos, as sbatch reads them.
  [ -z "${RI_JOB_ACCOUNT:-}" ] || export SBATCH_ACCOUNT="${RI_JOB_ACCOUNT}"
  [ -z "${RI_JOB_PARTITION:-}" ] || export SBATCH_PARTITION="${RI_JOB_PARTITION}"
  [ -z "${RI_JOB_TIME:-}" ] || export SBATCH_TIMELIMIT="${RI_JOB_TIME}"
  [ -z "${RI_JOB_QOS:-}" ] || export SBATCH_QOS="${RI_JOB_QOS}"
  if [ "${kind}" != r2d2 ]; then
    ns_submit_run "${run_dir}" "${memory}" "$@"
    return
  fi
  if [ "${R2D2_DEVICE}" = cuda ]; then
    NS_SLURM_GPUS=1
  elif [ "${NS_MPI_PROCS:-0}" -ge 4 ]; then
    # A sized CPU job spreads over both sockets, so the pool's per-socket
    # copies switch on: +37% on sapphire (round 111), +26% on icelake (round 250).
    export NS_SLURM_SOCKETS="${NS_SLURM_SOCKETS:-2}"
  fi
  # The job gets --mpi-procs CPUs; the root's rank goes on top (round 186).
  if [ "${R2D2_DEVICE}" = cpu ] && [ -n "${NS_MPI_PROCS:-}" ]; then
    export NS_R2D2_ROOT_RANK_EXTRA="${NS_R2D2_ROOT_RANK_EXTRA:-1}"
  fi
  NS_SLURM_GPUS="${NS_SLURM_GPUS:-0}" ns_submit_run "${run_dir}" "${memory}" "$@"
}

site_enter_job() { ns_enter_job_env "$@"; }

# Inside a job the cgroup limit is what the OOM killer enforces, and
# MemAvailable on a shared node says nothing about it. Slurm spells the limit
# per node (--mem) or per core (the partition default, and what a whole-node
# --exclusive job gets); `--mem 0`, the whole node, defers to MemAvailable.
site_memory_mb() {
  if [ -n "${SLURM_MEM_PER_NODE:-}" ] && [ "${SLURM_MEM_PER_NODE}" != 0 ]; then
    printf '%s\n' "${SLURM_MEM_PER_NODE}"
    return 0
  fi
  if [ -n "${SLURM_MEM_PER_CPU:-}" ]; then
    printf '%s\n' "$((SLURM_MEM_PER_CPU * ${SLURM_CPUS_ON_NODE:-$(env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc)}))"
    return 0
  fi
  return 1
}

# A login node: its administrators allow a few CPUs (docs/cluster.md).
site_shared_host() { [ -z "${SLURM_JOB_ID:-}" ]; }

site_job_id() { printf '%s\n' "${SLURM_JOB_ID:-}"; }

site_job_json() {
  [ -n "${SLURM_JOB_ID:-}" ] || { echo null; return 0; }
  printf '{"id": "%s", "nodelist": "%s", "mem_per_node_mb": "%s"}\n' \
    "${SLURM_JOB_ID}" "${SLURM_JOB_NODELIST:-}" "${SLURM_MEM_PER_NODE:-}"
}

# The ranks are on a compute node whose processes the login node cannot see,
# so a run is also live while a job named after it (slurm.sh) is queued.
site_run_queued() {
  command -v squeue >/dev/null 2>&1 || return 1
  squeue -h -u "${USER:-$(id -un)}" -n "${1##*/}" -o %i 2>/dev/null \
    | awk -v me="${SLURM_JOB_ID:-}" '$1 != me' | grep -q .
}

# A multi-node search's ranks are one srun step started with
# --kill-on-bad-exit: left alive, srun sees its rank die and ends the step on
# every node within seconds, but an srun killed with its ranks never does, and
# the other nodes' ranks outlive it (round 322).
site_keeps_process() { [ "$(ps -o comm= -p "$1" 2>/dev/null)" = srun ]; }

site_node_hosts() {
  if [ "${SLURM_JOB_NUM_NODES:-1}" -lt "$1" ]; then
    echo "FATAL: --nodes $1 needs a Slurm allocation of $1 nodes; this one has ${SLURM_JOB_NUM_NODES:-1}" >&2
    return 1
  fi
  ns_expand_hostlist "${SLURM_JOB_NODELIST}" "$1"
}

_site_host_count() { tr ',' '\n' <<<"$1" | grep -c .; }

# A step's CPUs are what it asks for, so each node's command asks for the
# node's share of the job; the job's own -c is dropped, as srun refuses two.
site_on_nodes() {
  # shellcheck disable=SC2034  # read by the caller
  SITE_ON_NODES=(
    env -u SLURM_CPUS_PER_TASK -u SLURM_TRES_PER_TASK
    srun --overlap --export=ALL --nodes "$(_site_host_count "$1")" --ntasks-per-node 1
    --cpus-per-task "${SLURM_JOB_CPUS_PER_NODE%%[(,]*}" --mem 0 --cpu-bind none --nodelist "$1"
  )
}

# Across nodes the ranks are a Slurm step, wired up by PMIx: the image's Open
# MPI cannot start ranks on another node itself (round 287). Each rank is its
# own container, so Open MPI's single-copy (CMA) cannot cross between them,
# and the image's PMIx locks its shared store in a way the host's Slurm PMIx
# refuses; both are switched to what works.
site_rank_launcher() {
  # shellcheck disable=SC2034  # read by the caller
  SITE_RANK_LAUNCHER=(
    env -u SLURM_CPUS_PER_TASK -u SLURM_TRES_PER_TASK
    OMPI_MCA_btl_vader_single_copy_mechanism=none PMIX_MCA_gds=hash
    srun --overlap --export=ALL --mpi=pmix --kill-on-bad-exit=1
    --nodelist "$1" --nodes "$(_site_host_count "$1")"
    --ntasks-per-node "$2" --overcommit --mem 0 --cpu-bind none
  )
}
