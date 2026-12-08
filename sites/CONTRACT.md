# Sites

One branch runs on every machine. What differs between machines lives here,
and nowhere else.

- **Shared** (`ri`, `scripts/`, `docker/`, `tui/`, `defaults.toml`): what is
  searched and scored, and how a search runs on any Linux host with Apptainer.
- **A site** (`sites/<name>/`): one machine or cluster. `site.toml` holds its
  values, `hooks.sh` its scheduler, anything else is its own (`csd3/slurm.sh`).
- **The link** (`scripts/link.py`, a site's `[link]`): how one site reaches
  another. docs/sites.md.

`./ri site` prints which site this machine is and everything that follows from it.

## Which site

`RI_SITE` if set, else the site whose `hosts` pattern (a regex in its
`site.toml`) matches the hostname, else `local`: no folder, a plain machine.

## Settings

Later files win, the environment over all of them (`scripts/lib/sites.py`):

| file | holds |
| --- | --- |
| `defaults.toml` | the experiment: parameter space, metric, sampler, image size |
| `sites/defaults.toml` | how a run executes on a plain machine |
| `sites/<site>/site.toml` | how it executes there |

**A site file may not set a key `defaults.toml` has.** No machine can change
the experiment, so results from two sites are comparable by construction. To
make a setting per-machine, move it from `defaults.toml` to
`sites/defaults.toml`; `sites.py --self-check` (CI) enforces the rule.
Lower-case keys (`hosts`, `[link]`) are not settings and are not exported.

## Hooks

Shared code never names a scheduler (`scripts/lint-seam.sh`, CI). It calls the
functions in `scripts/lib/site.sh`, which answer for a plain machine;
`sites/<site>/hooks.sh` redefines the ones that differ. Each is documented
where it is defined. In short:

| hook | plain machine | CSD3 |
| --- | --- | --- |
| `site_submits`, `site_submit`, `site_enter_job` | run in this shell | sbatch from a login node; clean job environment |
| `site_memory_mb` | `/proc/meminfo` | the job's Slurm limit |
| `site_shared_host` | no | a login node |
| `site_job_id`, `site_job_json` | none | the Slurm job |
| `site_run_queued`, `site_keeps_process` | no | squeue by job name; spare `srun` |
| `site_node_hosts`, `site_on_nodes`, `site_rank_launcher` | one node only | the allocation's nodes, through `srun` |

Python reads a site's queue through `sites.queued_jobs()` (the site's
`queue.py`, if it has one) and calls a hook through `sites.hook()`.

## Adding a site

1. `sites/<name>/site.toml` with a `hosts` pattern; add only the values that
   differ from `sites/defaults.toml`.
2. If it has a scheduler: `hooks.sh` redefining the hooks above, and a
   `queue.py` with `queued_jobs() -> {run name: state}`.
3. If other machines should reach it: a `[link]` table (`ssh`, `repo`).
4. Its own checks beside it (`csd3/test-hooks.sh`), added to CI.

A hook a second site needs differently is a reason to change the hook, not to
add an `if` to shared code.
