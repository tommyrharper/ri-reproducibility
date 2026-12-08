#!/usr/bin/env bash
# CSD3's hooks, through the shared functions that call them. Needs uv, no Slurm.
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export REPO_ROOT RI_SITE=csd3
# shellcheck source=scripts/lib/rank-budget.sh
. "${REPO_ROOT}/scripts/lib/rank-budget.sh"
unset SLURM_JOB_ID SLURM_MEM_PER_NODE SLURM_MEM_PER_CPU SLURM_CPUS_ON_NODE NS_AVAILABLE_MB

# Slurm's three spellings of the job's memory.
[ "$(SLURM_MEM_PER_NODE=8000 _ns_available_mb)" = 8000 ]
[ "$(SLURM_MEM_PER_CPU=3420 SLURM_CPUS_ON_NODE=4 _ns_available_mb)" = 13680 ]
_whole_node="$(SLURM_MEM_PER_NODE=0 _ns_available_mb || true)"
[ "${_whole_node:-1}" != 0 ]

# A login node is shared; a job's node is the run's.
site_shared_host || { echo "FAIL: outside a job is a login node"; exit 1; }
SLURM_JOB_ID=7 site_shared_host && { echo "FAIL: inside a job the node is the run's"; exit 1; }
[ "$(site_job_json)" = null ]
[ "$(SLURM_JOB_ID=7 SLURM_JOB_NODELIST='cpu-q-[1-2]' site_job_json)" = '{"id": "7", "nodelist": "cpu-q-[1-2]", "mem_per_node_mb": ""}' ]

_dir="$(mktemp -d)"
trap 'rm -rf "${_dir}"' EXIT
_run="${_dir}/wsclean-vlaa-20260101T000001Z"
mkdir -p "${_run}" "${_dir}/bin"

# A queued or running Slurm job named after the run makes it live from the
# login node, where pgrep sees nothing; the job itself is not its own rival.
printf '#!/bin/sh\ncase "$*" in *"-n wsclean-vlaa-20260101T000001Z "*) echo 4242 ;; esac\n' >"${_dir}/bin/squeue"
chmod +x "${_dir}/bin/squeue"
PATH="${_dir}/bin:${PATH}" ns_run_is_live "${_run}" \
  || { echo "FAIL: a Slurm job named after the run must make it live"; exit 1; }
PATH="${_dir}/bin:${PATH}" ns_run_is_live "${_run}-other" \
  && { echo "FAIL: another run's job must not make this one live"; exit 1; }
PATH="${_dir}/bin:${PATH}" SLURM_JOB_ID=4242 ns_run_is_live "${_run}" \
  && { echo "FAIL: the run's own job must not count as a rival"; exit 1; }

# The kill takes the run's ranks and spares its srun, which has to live to
# end the step on the other nodes.
# Not sleep: uutils' multi-call sleep refuses to run as `srun`.
ln -s "$(command -v bash)" "${_dir}/bin/srun"
bash -c 'exec -a "polychord_r2d2.py --output-dir $1" sleep 60' sh "${_run}" &
_rank_pid=$!
bash -c 'exec -a "srun -n 2 polychord_r2d2.py --output-dir $1" "$2" -c "exec 2>/dev/null; sleep 60; :"' sh "${_run}" "${_dir}/bin/srun" &
_srun_pid=$!
sleep 0.5
ns_kill_run_ranks "${_run}"
wait "${_rank_pid}" 2>/dev/null || true
kill -0 "${_rank_pid}" 2>/dev/null && { echo "FAIL: ns_kill_run_ranks left a rank"; kill "${_rank_pid}" "${_srun_pid}"; exit 1; }
kill -0 "${_srun_pid}" 2>/dev/null || { echo "FAIL: ns_kill_run_ranks killed srun"; exit 1; }
pkill -P "${_srun_pid}"; wait "${_srun_pid}" 2>/dev/null || true

# A multi-node search: the allocation's nodes, and the two srun prefixes.
SLURM_JOB_NUM_NODES=1 site_node_hosts 2 >/dev/null 2>&1 && { echo "FAIL: one node cannot serve --nodes 2"; exit 1; }
[ "$(SLURM_JOB_NUM_NODES=3 SLURM_JOB_NODELIST='cpu-q-[1-3]' site_node_hosts 2 | paste -sd,)" = cpu-q-1,cpu-q-2 ]
SLURM_JOB_CPUS_PER_NODE='76(x2)' site_on_nodes cpu-q-2,cpu-q-3
case "${SITE_ON_NODES[*]}" in
  *"srun --overlap --export=ALL --nodes 2 --ntasks-per-node 1 --cpus-per-task 76 --mem 0 --cpu-bind none --nodelist cpu-q-2,cpu-q-3") ;;
  *) echo "FAIL: site_on_nodes, got: ${SITE_ON_NODES[*]}"; exit 1 ;;
esac
site_rank_launcher cpu-q-1,cpu-q-2 39
case "${SITE_RANK_LAUNCHER[*]}" in
  *"srun --overlap --export=ALL --mpi=pmix --kill-on-bad-exit=1 --nodelist cpu-q-1,cpu-q-2 --nodes 2 --ntasks-per-node 39 --overcommit --mem 0 --cpu-bind none") ;;
  *) echo "FAIL: site_rank_launcher, got: ${SITE_RANK_LAUNCHER[*]}"; exit 1 ;;
esac

# ./ri's scheduler flags reach sbatch as its own variables.
mkdir -p "${_dir}/sbatch"
# shellcheck disable=SC2016  # for the fake sbatch's own sh
printf '#!/bin/sh\necho "$SBATCH_ACCOUNT $SBATCH_PARTITION $SBATCH_TIMELIMIT $SBATCH_QOS ${NS_SLURM_GPUS:-} ${NS_SLURM_SOCKETS:-}" >"%s/env"\n' "${_dir}" >"${_dir}/sbatch/sbatch"
chmod +x "${_dir}/sbatch/sbatch"
# shellcheck source=scripts/lib/defaults.sh
( . "${REPO_ROOT}/scripts/lib/defaults.sh"
  export PATH="${_dir}/sbatch:${PATH}" OUTPUT_DIR="${_run}" XDG_CACHE_HOME="${_dir}/cache"
  site_submits || { echo "FAIL: a login node submits"; exit 1; }
  # Each in its own shell, as each run is: site_submit exports for sbatch.
  ( RI_JOB_ACCOUNT=P-CPU RI_JOB_QOS=intr site_submit "${_run}" wsclean 200 true >/dev/null )
  [ "$(cat "${_dir}/env")" = "P-CPU icelake 01:00:00 intr  " ] || { echo "FAIL: flags to sbatch, got: $(cat "${_dir}/env")"; exit 1; }
  ( RI_JOB_ACCOUNT=P-CPU NS_MPI_PROCS=8 site_submit "${_run}" r2d2 8000+600 true >/dev/null )
  [ "$(cat "${_dir}/env")" = "P-CPU icelake 12:00:00  0 2" ] || { echo "FAIL: a sized R2D2 job takes two sockets, got: $(cat "${_dir}/env")"; exit 1; }
  ( RI_JOB_ACCOUNT=P-GPU R2D2_DEVICE=cuda site_submit "${_run}" r2d2 8000+600 true >/dev/null )
  [ "$(cat "${_dir}/env")" = "P-GPU ampere 12:00:00  1 " ] || { echo "FAIL: a GPU job asks for one on ampere, got: $(cat "${_dir}/env")"; exit 1; }
)
echo "csd3 hooks self-check passed"
