# shellcheck shell=bash  # sourced, so no shebang
# The seam between the shared code and one machine (sites/CONTRACT.md).
#
# Each hook below is a plain machine's answer: no scheduler, one node, the
# whole host is the run's. sites/<site>/hooks.sh replaces the ones that
# differ there. Shared code calls these and never a scheduler itself
# (scripts/lint-seam.sh).
[ -z "${_RI_SITE_HOOKS:-}" ] || return 0
_RI_SITE_HOOKS=1
: "${REPO_ROOT:=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
if [ -z "${RI_SITE:-}" ]; then
  RI_SITE="$(uv run --no-project --python ">=3.11" python "${REPO_ROOT}/scripts/lib/sites.py" --name)" || exit 1
  export RI_SITE
fi

# --- launch: where a run starts ----------------------------------------------

# Whether a run started in this shell leaves as a scheduler job.
site_submits() { return 1; }

# site_submit <run dir> <wsclean|r2d2|bench> <memory> <command...>
# Queues the command as that job; <memory> as rank-budget.sh spells it.
site_submit() {
  echo "FATAL: site ${RI_SITE} has no scheduler to submit to" >&2
  return 1
}

# site_enter_job <run dir> <command...>
# Inside a job this shell did not submit, re-execs the command in the job's
# own environment. Returns where there is nothing to enter.
site_enter_job() { :; }

# site_launch <run dir> <wsclean|r2d2> <memory> <command...>
# Every search and resume passes through here once its run directory is
# claimed: the run leaves as a job, or carries on in this shell.
site_launch() {
  local run_dir="$1"
  if site_submits; then
    site_submit "$@" || { rmdir "${run_dir}" 2>/dev/null; exit 1; }
    exit 0
  fi
  shift 3
  site_enter_job "${run_dir}" "$@"
}

# --- resources ---------------------------------------------------------------

# MB this run may use, where the site knows better than /proc/meminfo (a
# job's limit). Fails to defer to MemAvailable.
site_memory_mb() { return 1; }

# Whether this shell shares its host with other users (a login node), so
# nothing started here may take the machine's cores.
site_shared_host() { return 1; }

# --- jobs --------------------------------------------------------------------

# The scheduler job this shell is in; empty outside one.
site_job_id() { :; }

# The same, as a JSON value for a run's manifest.
site_job_json() { echo null; }

# site_run_queued <run dir>
# A job for the run is queued or running where this host cannot see its
# processes. The job asking is not its own rival.
site_run_queued() { return 1; }

# site_keeps_process <pid>
# One of a run's processes that has to outlive a kill of its ranks.
site_keeps_process() { return 1; }

# --- nodes: one search over several ------------------------------------------

# site_node_hosts <count>: that many of this job's nodes, one per line.
site_node_hosts() {
  echo "FATAL: --nodes $1: site ${RI_SITE} runs a search on one node" >&2
  return 1
}

# site_on_nodes <hosts,comma,separated>
# Fills SITE_ON_NODES with the prefix that runs the command after it once on
# each host, with that node's CPUs.
# shellcheck disable=SC2034  # read by the caller
site_on_nodes() { SITE_ON_NODES=(); return 1; }

# site_rank_launcher <hosts,comma,separated> <ranks per node>
# Fills SITE_RANK_LAUNCHER with the prefix that starts the MPI ranks on them.
# shellcheck disable=SC2034  # read by the caller
site_rank_launcher() { SITE_RANK_LAUNCHER=(); return 1; }

if [ -f "${REPO_ROOT}/sites/${RI_SITE}/hooks.sh" ]; then
  # shellcheck disable=SC1090  # which file is the site's to say
  . "${REPO_ROOT}/sites/${RI_SITE}/hooks.sh"
fi
