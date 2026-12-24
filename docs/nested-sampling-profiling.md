# Nested sampling: profiling

## What is instrumented

Both `polychord_wsclean.py` and `polychord_r2d2.py` time each likelihood stage
with `time.perf_counter()`. Each evaluation's `metrics.json` (and the aggregated
`summary.json`) gets a `timing` block:

| Field | Meaning |
|---|---|
| `simulate_seconds` | Wall time for the MeqTrees `docker run` that produces `sim.ms` (container start + RIME simulation, not split further) |
| `convert_seconds` | R2D2 only: wall time for the MS -> `.mat` conversion in the rank's simulate worker |
| `image_container_seconds` | Wall time for the imaging round trip: a `docker run` for WSClean, one request to this rank's R2D2 worker for R2D2 |
| `image_binary_seconds` | WSClean only: the imaging child's own elapsed time, from `wait4()` in the rank's `wsclean-zygote` (before 29 August 2026, from `/usr/bin/time -v`, quantised to 10ms - see [the zygote doc](nested-sampling-wsclean-zygote.md)) |
| `metrics_seconds` | Wall time for `compute_image_metrics()` (FITS read + numpy) |
| `started_epoch`, `ended_epoch` | Wall-clock epochs the evaluation began and finished at, stamped by `mark_evaluation_start()` and `write_evaluation_record()`. Not a stage: they are the interval the stages sat inside, and they are what separates the time spent in PolyChord from the time spent idle below. A run that predates them has them reconstructed at read time from the mtime of this file - see `backfill_busy_seconds()` |

`image_container_overhead_seconds` (container round trip minus binary time)
exists only for WSClean, the only path that reports the two separately.

`summary.json` also gets a run-level `profiling` block: each field above summed
across every evaluation, plus:

- `accounted_worker_seconds` - sum of every stage total.
- `accounted_seconds` - the same value, only for serial runs (`NS_MPI_PROCS=1`).
- `polychord_overhead_seconds` = `total_wall_seconds - accounted_seconds`:
  PolyChord outside likelihood calls (slice-sampling bookkeeping, live points, I/O
  to `chains/`). Serial runs only, because concurrent ranks' worker-seconds cannot
  be subtracted from rank 0's wall time.
- `busy_worker_seconds` and `busy_wall_seconds` - the evaluation intervals summed,
  and the same intervals unioned (wall clock with *any* evaluation in flight).
  `evaluation_busy_seconds()` clamps both to the segment this wall clock covers, so
  a resumed run's adopted records cannot count twice.

## Running the profiler

The instrumentation runs automatically. `./ri tui` shows this table for the
selected run (`enter`, then `l` loops health, log, and profile), and the HTML
report carries it per run page. From the shell, for a completed run:

```bash
./ri profile results/nested-sampling/wsclean-vlaa-<UTC timestamp>
./ri profile results/nested-sampling/wsclean-vlaa-<UTC timestamp> --json
./ri profile results/nested-sampling/r2d2-vlaa-<UTC timestamp> --r2d2-phases
```

The profiler only reads `summary.json`; older runs without a `profiling` block
must be re-run.

`--phases` groups WSClean's beam-fit lines by operation even when the log switches
between arcseconds and milliarcseconds.

### How the printed shares are computed

`profiling_breakdown()` in `scripts/lib/nested_sampling/common.py` turns the raw
sums into the table, for both the CLI and the HTML report's "Profiling (where the
run's time went)" section. It adds:

- **A per-evaluation column** - each stage total over the number of evaluations
  that recorded it.
- **A single share denominator that works at any MPI process count** - the run's
  *worker-time budget*, `total_wall_seconds x mpi_procs`, so the top-level rows
  always come to 100%.
- **The run in two halves, split at `evaluating (sum of the above)`.** Above that
  line is what happened inside a likelihood evaluation; below it, the time no
  evaluation was running in, measured from the evaluation intervals:

  | Row | What it is | What moves it |
  |---|---|---|
  | harness (Python around the stages) | Worker-seconds inside an evaluation but outside its timed stages: this repo's own Python between the subprocess calls. A stage in all but name, so it sits with them | Harness code only |
  | PolyChord (no evaluation in flight) | Wall clock during which no rank was inside an evaluation, charged to every worker because not one of them could spend it. PolyChord's own sampling and `chains/` I/O, plus the run's start-up and shutdown | Nothing on the harness side. [PolyChord costs microseconds a call at every `nlive`](nested-sampling-throughput.md#polychord-itself-costs-microseconds-a-call-at-every-nlive), so on a run of any length this is the per-run constant, not the sampler |
  | idle (waiting on other workers) | What is left once PolyChord is taken out: workers waiting while other workers were still evaluating, i.e. load imbalance, since an evaluation's cost varies with the point drawn | `--mpi-procs` against `--nlive` - a bigger run keeps more evaluations in flight, which is why [utilisation rises with run size](nested-sampling-throughput.md#a-bigger-run-is-a-more-efficient-run) |

  A run archived before the epochs were stamped is split from its file mtimes (next
  item), and keeps one combined row only when those are not available.
- **The intervals of a run that never stamped any**, from
  `backfill_busy_seconds()`. Each `metrics.json` is written once, at the end of its
  evaluation, so its mtime is the interval's end and the stage totals its length.
  Against a run carrying both, this is within 0.5% of the stamped numbers. It is
  refused, with a note saying why, where it would invent a timeline:

  - **A record whose evaluation directory has gone.** Its time would be charged to
    PolyChord.
  - **mtimes that cannot be a timeline**, as after a restore or a batch rewrite.
    The giveaway is more imaging worker-seconds than fit in the wall clock the
    mtimes claim (`busy_wall x workers < busy_worker`), as in five of this repo's
    earliest runs.

  A reconstructed interval is the timed stages only, so those runs carry no
  `harness` row.
- **Stage labels naming the actual imager** - "wsclean container" or "r2d2
  container", from the summary's `algorithm`.

### How the report ties those shares back to the wall clock

Worker-seconds exceed wall time by `mpi_procs`. Dividing stage totals by
`mpi_procs` gives the report's `wall clock` column (omitted for serial runs),
and `evaluating + PolyChord + idle = worker-time / workers = wall clock`.
`render_profiling()` in `scripts/lib/generate_report.py` charts these proportions
as one average-worker lane per rank; imaging is coloured, other rows grey.

`--r2d2-phases` splits R2D2's image stage into the worker's model-update and
residual timings (median milliseconds per evaluation, and call counts). A
41-evaluation run measured 7219.7 ms/evaluation for model updates (25 calls)
against 80.1 ms/evaluation for residuals.

### What the two halves show

A 4-rank (3 workers) `--nlive 10 --max-ndead 40` run, 370 evaluations over
7.14s of wall clock (21.4s of worker-time):

| Row | Total | Per eval | Share |
|---|---:|---:|---:|
| WSClean container (total) | 17.7s | 48ms | 82.5% |
| MeqTrees simulate | 2.10s | 6ms | 9.8% |
| Metrics computation | 305ms | 1ms | 1.4% |
| harness (Python around the stages) | 53ms | 143us | 0.2% |
| **evaluating (sum of the above)** | **20.1s** | **54ms** | **94.0%** |
| PolyChord (no evaluation in flight) | 58ms | | 0.3% |
| idle (waiting on other workers) | 1.22s | | 5.7% |

So the time outside an evaluation is not the sampler: PolyChord and this harness
together are 0.5% of the run, and 92% of what is not imaging is workers waiting on
each other, which `--mpi-procs` and `--nlive` move.

`wsclean` itself is at its floor for this problem size: 0.035s inversion + 0.023s
prediction + 0.008s deconvolution per evaluation, by its own report, and ~0.018s of
process startup. Moving `-temp-dir` to `/dev/shm` changes nothing measurable, and
`-j 4` buys ~5ms but multiplies threads by the rank count and makes the gridding sum
order, and so the image, non-deterministic.

### The PolyChord ranks run with one BLAS thread each

`numpy`'s bundled OpenBLAS spawns one busy-waiting thread per host CPU in every
process that touches it. On this 20-CPU host the default 8 ranks carried ~160 of
them and burnt ~10 cores, though the largest BLAS call here is a norm over a 128x128
image. Every stage inflated under MPI: `metrics_seconds` averaged 0.28s per
evaluation on 8 ranks against 0.005s on one.

Both run scripts therefore pass `OMP_NUM_THREADS=1` and `OPENBLAS_NUM_THREADS=1` to
the PolyChord container. Over 3 runs each, the default 8-rank run went 8.25s ->
5.26s (-36%) and its summed metrics computation 11.3s -> 1.3s. The sidecars do not
need it: the MeqTrees image's system `numpy` spawns no BLAS threads, and `wsclean`
runs `-j 1`.

Single-rank is ~3% *slower* with the pin (10.95s -> 11.28s, interleaved A/B),
because the spinning threads kept cores out of idle states.

`log(Z)` and every objective are unchanged. `sigma_res` moves in its last bit, since
a single-threaded `np.linalg.norm` reduces in a different order; that also makes it
reproducible across hosts with different CPU counts.

### The compiled TDL forest is reused across evaluations

`Compile.compile_file()` was ~0.034s of every evaluation, and its forest does not
depend on the Measurement Set's shape: layout and phase centre are fixed
(`write_makems_config()`), and the `VisDataMux` reads the time and frequency axes per
request. So `run_meqtrees_predict()` keys a process-level cache on the generated
`.tdlconf` text without its `ms_sel.msname` line, and on a hit calls
`point_to_measurement_set()`, which re-points the `MSSelector`, instead of
recompiling.

`MSSelector._select_new_ms()` resets the output-column option that
`_define_forest()` set to `DATA`. The reuse path has to re-assert it, or the sinks
quietly write `CORRECTED_DATA` and `DATA` comes back all zeros with no error.
`simulate_point_source_ms.py --self-check` guards that: it predicts three MS shapes
off one cached forest and off three fresh compiles and asserts equal `DATA`.

Over three single-rank runs each: 16.9s -> 13.2s (-22%), the simulate stage down 39%
(9.0s -> 5.5s, since a reuse also skips the compile's MS-metadata reads). The 8-rank
default went 9.1s to 8.4s (-8%, with only ~5 evaluations per rank). Images, metrics,
file trees and `log(Z)` were identical.

### The `makems` skeleton is cached per MS shape

`makems` is ~0.05s of every simulate. `StartFreq`/`StepFreq` move exactly six
`SPECTRAL_WINDOW` columns (`CHAN_FREQ`, `CHAN_WIDTH`, `EFFECTIVE_BW`, `RESOLUTION`,
`REF_FREQUENCY`, `TOTAL_BANDWIDTH`) and nothing else, verified by comparing every
column of every subtable. `make_ms_skeleton()` in `simulate_point_source_ms.py`
therefore keys a cache on the `makems.cfg` text without those two lines, and on a hit
copies the cached skeleton inside `/dev/shm` (~0.002s) and rewrites the six columns.
Only `observation_minutes` and `channel_count` reach the key, so the parameter space
has 20 distinct shapes.

The cache is a directory in `/dev/shm`, not a dict per process, so the eight
`--serve` workers in one sidecar share it: a default run makes 41 evaluations over
~12 shapes, ~5 per rank, and per-process caches missed on most. Entries are staged in
a scratch directory and `rename`d into place under `sha256(key)`, so a concurrent
worker sees a complete entry or none, and the loser of a race drops its copy.

Over six interleaved A/B pairs of the default 8-rank run: summed simulate
worker-seconds 5.38s -> 4.68s (-13%, 6/6 pairs), end to end 3.65s -> 3.38s (-7%, 5/6
pairs), with every metric and `log(Z)` identical.

#### The image ships every skeleton, so no run calls `makems`

A miss puts ~0.11s of fresh `makems` on the sampler's critical path, and building the
shapes in the workers' background threads still left ~7 misses in a default 8-rank
run. All 20 shapes cost ~1.2s and ~18MB, so the meqtrees image builds them at `docker
build` time (`simulate_point_source_ms.py --prebuild-skeletons` into
`/opt/ms-skeletons`), and `skeleton_dir()` prefers that directory when it exists. It
is writable, so a shape the image lacks is built and published there at runtime.
`common.py` and `defaults.toml` are `--mount=type=bind`ed for that build step, so the
shapes come from the one `[[parameter_space]]` and the runtime image carries only the
three simulate-side scripts.

The MS name is part of the cache key, so entries must be prebuilt under the name a
real evaluation uses (`sim.ms`). `self_check_skeleton_prebuild()` guards that: it
prebuilds a few shapes and asserts a real `make_ms_skeleton()` call hits the cache.

Over 40 interleaved A/B pairs of the default 8-rank run (with the TaQL
`WEIGHT`/`SIGMA` change in the same arm): end to end 3.148s -> 2.955s (-6.1%, -0.193s
+/- 0.029s, 33/40 pairs), summed simulate worker-seconds 2.73s -> 1.89s (-31%), zero
cache misses against seven, objectives bit-identical.

An unbaked image's cache lives in `/dev/shm`, so the sidecars keep `--shm-size 512m`;
docker's 64MB default is only about 3x what 20 skeletons need.

`simulate_point_source_ms.py --self-check` guards the rewrite formula: it asserts a
patched cache hit matches a fresh `makems` run column for column. Run it in the
meqtrees image:

```bash
docker run --rm --network none ri-reproducibility/meqtrees:kern-10 --self-check
```

Over three single-rank runs each: 19.8s -> 16.9s (-15%), the simulate stage down 26%
(12.2s -> 9.0s), outputs identical. `copytree(..., symlinks=True)` matters here:
`makems` leaves `vis.DATA`, `vis.uvw` and `vis.flg` as symlinks into the tiled storage
manager files, and copying them as regular files leaves stale duplicates of the
visibilities in every evaluation directory.

### Sidecar commands go through one long-lived `sh` per rank

`docker exec` costs ~0.033s on this host, a third of the `wsclean` binary's own
~0.107s. So `sidecar_shell()` in `common.py` `docker exec -i`s one `sh` into the
rank's sidecar on first use, and `sidecar_run()` sends it one line per evaluation,
`cd <eval_dir> && <cmd> >stdout.log 2>stderr.log; echo $?`, and reads the exit code
back (~0.0003s). Arguments are `shlex.quote`d, the command's own output goes to the log
files so it cannot be mistaken for a reply, and a shell that dies without answering is
dropped from the cache.

WSClean container overhead went from 0.78s to 0.18s over 19 evaluations, the profiled
run from 7.88s to 7.04s (medians of three, -10.6%) and a 4-rank 54-evaluation run from
14.0s to 13.4s. Outputs are identical; only the recorded `commands.wsclean` changes, to
the in-container command.

### The simulate sidecar is a long-lived worker process

A per-evaluation `docker exec` of `simulate_point_source_ms.py` spent ~0.45s of its
~0.7s on startup: 0.10s of Python plus numpy/casacore imports, 0.14s of Timba imports,
0.04s starting a meqserver and ~0.10s reaping it.

`simulate_point_source_ms.py --serve` therefore reads one JSON request per stdin line,
`{"argv": [...], "stdout": path, "stderr": path}`, and replies with `{"returncode":
int}` on its original stdout, with fds 1 and 2 pointed at the request's log files
meanwhile. `simulate_worker()` in `common.py` starts one per rank on first use; a worker
that dies without replying is dropped from the cache so the next evaluation starts a
fresh one.

The predict is in-process too: `run_meqtrees_predict()` runs the same
`TDLOptions`/`Compile.compile_file`/job sequence as `meqtree-pipeliner.py`, against a
meqserver that survives between requests. `mqs.get_error_log()` flushes, so each request
sees only its own errors. They are printed with `!r`, not `str()`: Timba's DMI record
`__str__` is still py2 (`string.join`) and its `AttributeError` would hide the real
error.

A simulate dropped from 0.62s to ~0.18s, the profiled single-rank run from 16.8s to
7.7s (-54%) and a 4-rank 54-evaluation run from 25.2s to 13.7s (-45%), with identical
metrics, `log(Z)` and file sets.

`serve()` starts its meqserver before it reads its first request. Started lazily inside
`meqserver_session()`, the ~0.3s of Timba imports plus server startup landed inside
evaluation one on every rank at once. Over 9 interleaved pairs the default 8-rank run
went 4.52s -> 4.11s (-9%, 9/9), bit-identical.

That warm-up runs under `redirect_fds(os.devnull)`: Timba prints to fd 1 while it
starts, and fd 1 is the reply pipe, so its chatter would reach `json.loads` ahead of the
first `{"returncode": ...}`. `--self-check` sends a worker one invalid request and
asserts its stdout is a single JSON line.

#### The workers are started by the container, not by the ranks

A worker started eagerly still cannot answer for ~0.5s (eight at once: ~0.11s of
`docker exec`, ~0.07s of interpreter and imports, ~0.11s of meqserver, the rest the
first TDL compile and predict), and the rank that launched it asks for its first
evaluation ~0.2s later.

So the ranks no longer launch them. `run-nested-sampling.sh` creates one
`<rank>.in`/`<rank>.out` FIFO pair per rank under `<output-dir>/.simulate-workers`, and
the meqtrees sidecar's *container command* (`sidecar_launch ... -- sh -c ...`, in place
of `sleep infinity`) spawns one `simulate_point_source_ms.py --serve --fifo <base>` per
pair. `common._connect_shell_started_worker()` opens that pair, and `FifoWorker` presents
the same `.stdin`/`.stdout`/`.terminate()` surface as a `subprocess.Popen`. The FIFOs
reach across containers because both bind-mount `REPO_ROOT`.

It has to be the container's command: a `docker exec` cannot be issued until `docker run`
has returned, and retrying `docker exec --detach` gained only 0.06s end to end over 14
pairs, against 0.15s for this. Under `--fifo` the worker also compiles the forest and
runs one throwaway predict before it opens its request pipe (`warm_forest()`); on the
stdin path it does not, because the rank is already waiting. The price is that
`HOST_CPUS`, which sets how many pairs to make, must be read before the sidecars launch
(see "`HOST_CPUS` comes from `nproc`, not from the daemon" below).

On the default 8-rank run the eight `eval_id == 1` `simulate_seconds` records go from
0.18-0.41s to 0.05-0.11s against a ~0.05s steady state, `total_wall_seconds` from ~2.4s
to ~1.8s, and end to end 3.40s to 3.25s (-4.4%, 20 of 24 interleaved pairs), with
bit-identical chains and metrics.

Three sharp edges:

- Opening a FIFO blocks until the other end opens, so both sides must open the request
  pipe first and the reply pipe second, or the run hangs with no error.
  `self_check_serve_fifo()` fails if `serve()`'s two opens are swapped.
- The rank's side opens with `O_NONBLOCK`, which reports "no reader yet" (`ENXIO`)
  instead of blocking. It retries for 10s, then starts its own worker, so a missing or
  broken pool costs latency, not the run.
- Timba registers `stop_default_mqs()` with `atexit`, but CPython joins non-daemon
  threads, including octopussy's event thread, *before* it runs `atexit` handlers, so
  leaving meqserver teardown to `atexit` hangs at exit forever.
  `stop_meqserver_session()` calls it explicitly, as `meqtree-pipeliner.py` does.

### The Measurement Set is built in tmpfs

`makems` and casacore `fsync` on nearly every table write, so on the bind-mounted repo
`makems` spent ~75% of its time in `jbd2_log_wait_commit`, waiting for ext4 journal
commits. The cost is fixed, not data volume: 0.54s for a 1-time-sample, 1-channel MS,
0.55s for the largest this parameter space produces, and 0.046s on tmpfs.

`simulate_point_source_ms.py`'s `main()` therefore builds everything (`makems.cfg`, the
unpacked `VLAA_ANT` table, the MS, the predict and the noise fill) inside a
`tempfile.TemporaryDirectory(dir="/dev/shm")`, then moves the result to the real output
path in one go (~1MB, ~2ms). Every artifact still lands in the evaluation directory,
including `makems.log`, `meqtree-pipeliner.log` and `point_source_forest.tdlconf`; the
last two are absent for a source at the phase centre, which runs no predict (see
[nested-sampling-throughput.md](nested-sampling-throughput.md)).

Per-simulate cost dropped from 1.12s to 0.55s standalone, the profiled run from 27.5s to
16.9s (-38%), and an 8-rank 41-evaluation run, whose ranks contended for one journal,
from 19.9s to 13.8s, with identical metrics and `log(Z)`.

Docker's default 64MB of `/dev/shm` is ~30x the largest MS here; a bigger parameter space
needs `--shm-size` on the sidecar. `SCRATCH_ROOT` falls back to the `tempfile` default
when `/dev/shm` is not writable.

### Each rank warms its sidecar attachments before the sampler starts

The first evaluation on a rank used to cost ~0.7s more than later ones, on every rank at
once, because PolyChord asks for all `nlive` initial live points together. It was four
startups in series inside `evaluate()`:

| Startup | Cost |
|---|---:|
| `simulate_point_source_ms.py --serve` worker (`docker exec`, Python, Timba, meqserver) | ~0.45s, now started eagerly by the worker itself |
| `astropy.io.fits` import, on the first metrics call | ~0.45s on 8 ranks, now gone - see below |
| `docker inspect` of each image's `ENTRYPOINT`, twice | ~0.05s |
| the WSClean sidecar's `sh` (`docker exec`) | ~0.03s |

`common.prewarm()` starts all of them in threads, so a rank pays the slowest instead of
the sum. `main()` calls it before `import pypolychord` and joins it immediately before
`run_polychord()`, so the rest overlaps the sampler's own setup. Nothing may touch a
sidecar between the call and the join: `_SIMULATE_WORKERS`, `_SIDECAR_SHELLS` and
`_IMAGE_ENTRYPOINTS` are plain dicts with no lock, and a lazy start racing the prewarm
thread would leave an orphaned worker.

**What is still left in evaluation one** is the prewarm join itself, which is the whole
critical path (see "The critical path is the simulate worker's warm-up, not the rank"
below). It needs the worker *ready* sooner, not started sooner: the remaining ~0.4s is
~0.07s of interpreter and imports, ~0.10s of meqserver and ~0.25s of first compile and
predict. Baking a ready-made Measurement Set into the image to skip the warm-up's
`makems` moved worker-ready time by nothing.

### FITS images are read without astropy

`from astropy.io import fits` was the largest per-rank startup left: ~0.45s when 8 ranks
import it at once, against ~0.07s for both sidecar startups together.

It only read a single-HDU, uncompressed, `BITPIX = -32` image and two header cards
(`CRPIX1`/`CRPIX2`), which `common.load_fits_2d()` now does directly. Anything outside
that shape (an integer or `BSCALE`/`BZERO`-scaled image, a short data block) raises
instead of being guessed at. astropy stays in the image for the self-check.

The trap is card parsing: a quoted value may contain the `/` that otherwise starts the
comment (`BUNIT = 'JY/BEAM '`), so `_fits_card_value()` closes the quote before cutting
the comment. `self_check_fits_reader()` (run by `POLYCHORD_WSCLEAN_SELF_CHECK=1`) checks
exactly that card against astropy.

All 16833 FITS files in this repo's results tree read the same as with astropy, pixels
and header values. Eight interleaved A/B pairs gave 3.91s -> 3.61s end to end on 8 ranks
(-7.8%, 8/8), with bit-identical `chains/wsclean_vlaa.stats` and metrics.

### Sidecar teardown does not block the run

The EXIT trap's `docker rm --force` of the three containers costs ~0.4s after every
result is on disk, so it is backgrounded (`... &`). After a `SIGKILL` of the run script
the containers survive, and `docker rm -f $(docker ps -q --filter
name=ri-ns-sidecar-)` clears them.

With the prewarm, over four interleaved A/B runs of the default 8-rank configuration,
the script went 5.15s -> 4.42s (-14%): roughly 0.5s from the prewarm and 0.2s from the
teardown. `total_wall_seconds` went 3.6s -> 2.8s, partly because the prewarm happens
before `run_start` and so leaves that window. Outputs were identical.

### The PolyChord container is a sidecar too

The run scripts start the PolyChord container detached alongside the two data-plane
sidecars and enter it with `docker exec mpirun ...`: ~0.03s, against ~0.7s of create,
start, wait and `--rm` teardown for a `docker run`.

**The manifest write moved into the gap.** `scripts/record-environment.sh` is ~0.4s of
`git` and `docker image inspect`, and runs between `sidecar_launch` and `sidecar_wait`.
`sidecar_launch` exports `NS_SIDECARS`, because the container names are known as soon as
the launches are issued. The `docker info` daemon check runs after the launches too, so
`launches-issued` is ~0.005s after script start instead of ~0.075s; `HOST_CPUS` has to
stay in front, because the FIFO pairs must exist first.

Over four interleaved A/B runs, the default 8-rank script went 6.82s -> 5.29s (-22%) and
single-rank 13.1s -> 12.2s (-7%), outputs identical.

Note which clock that is. `summary.json`'s `total_wall_seconds` is measured around
`run_polychord()` *inside* the container, so it does not see container startup or
teardown: it is 3.65s before and after. Anything that moves fixed setup cost has to be
measured end to end, with `time scripts/run-nested-sampling.sh`.

`run-nested-sampling-r2d2.sh` does the same. Over six interleaved A/B runs (8 ranks, 38
evaluations) its script time went from a 5.93s median to 5.68s, `total_wall_seconds`
unchanged at ~2.9s. The saving is smaller because another cost sets the floor. Stage
timestamps from inside `polychord_r2d2.py`:

| From script start | Stage |
|---:|---|
| ~0.1s | the three `sidecar_launch`es are issued |
| ~0.9s | the ranks are up, through `import pypolychord`, and call `warm()` |
| ~2.3s | `warm()` returns: the R2D2 worker has finished importing |
| ~4.7s | `run_polychord()` returns and the summary is written |

`warm()` blocks for ~1.4s, because `serve()` opens its pipes only after its imports. The
worker cannot be ready sooner than ~1.9s after the script starts: ~0.5s for the R2D2
container plus ~1.3s of imports (torch 0.89s, `utils` 0.31s of which lightning 0.07s,
torchmetrics 0.05s and scipy 0.06s). Shaving setup only makes the ranks wait longer; the
levers are the import itself and overlapping the wait with other work.

### The images ship byte-compiled, so no container needs a warm-up

The *first* Python process in a container cost far more than the next: the 8-rank
`mpirun python3` exec measured 0.99s cold against 0.22s warm. That was byte compilation.
`python:3.11-slim` ships no `.pyc` for most of the stdlib, and pip left `/opt/venv` with
`.pyc` whose recorded source mtimes no longer match after the image's `COPY`, so eight
ranks compiled the same modules and raced to write them (`docker diff` shows 60 `.pyc`
files after one import). It is not page cache: reading every file in `/opt/venv` first
leaves the exec at 0.91s.

So both images run `python3 -m compileall` at build time (`docker/polychord/Dockerfile`,
`docker/meqtrees/Dockerfile`). A fresh container's 8-rank import is then 0.22-0.26s, and
`sidecar_launch` lost the warm-up it used to run: `sidecars-ready` comes ~0.47s after
script start instead of ~0.70s. In the MeqTrees image, where Ubuntu ships its own `.pyc`,
it is cheap insurance.

Ten interleaved A/B pairs of the default 8-rank run: 3.31s -> 3.11s end to end (-6%,
9/10), outputs identical.

Also measured and rejected: warming the MeqTrees and WSClean sidecars (cold-vs-warm first
exec 0.17s vs 0.13s and 0.09s vs 0.08s, even before `compileall`), and warming with
`mpirun -np 8` (1.0s instead of 0.28s, no gain).

Also measured and rejected: **`wsclean -j 2` and above.** `-j 4` runs the imaging binary
in ~0.09s instead of ~0.11s on an idle host, but multi-threaded gridding changes the
summation order, so pixels differ at the float32 rounding level (~1e-7 on a peak of 1.0).
The objective is `off_source_rms_jy` ~ 8e-6, so that takes the whole sampler down a
different path. This repository is about reproducibility; `-j 1` stays.

#### The R2D2 image was left out, and it was the expensive one

`docker/r2d2/Dockerfile` got `compileall` later, though it mattered most there:
`python:3.10-slim-bookworm` ships 1483 stdlib `.py` and **zero** `.pyc`, the R2D2
checkout 48 `.py` and zero `.pyc`. The first process in a fresh container compiled every
stdlib module `import torch` reaches:

| | |
|---|---:|
| `import torch`, first process in a fresh container | 0.887s |
| `import torch`, second process in the same container | 0.615s |
| `docker diff` after one `import torch` | 222 entries |

Controls on a fresh container rule out page cache (`cat` over every file under `torch/`:
0.886s), the loader (`python3 -c pass` first: 0.893s; a `ctypes.CDLL` of
`libtorch_cpu.so`: 0.889s) and first-touch of memory (allocating and freeing 400MB:
0.888s).

With `RUN python3 -m compileall -q "/usr/local/lib/python${PYTHON_VERSION}"
/opt/r2d2/R2D2-RI/src || true` in the runtime stage, a fresh container imports torch in
0.64s and writes 3 diff entries. Ten interleaved pairs of the default 8-rank run
(`R2D2_IMAGE` picks the arm):

| | with `compileall` | without | wins |
|---|---:|---:|---:|
| end to end | 2.627s | 2.905s | 10/10 |
| `run_polychord` wall | 1.408s | 1.695s | 10/10 |
| pool ready, from script start | 1.619s | 1.908s | 10/10 |
| pool warm-up alone | 1.023s | 1.186s | 10/10 |

The warm-up's own 0.163s is the stdlib torch reaches; the rest of the 0.289s is
`r2d2_serve.py`'s imports before it. log(Z) (0.999287799533384E+002), parameters and
objectives are identical, and `peak_memory_bytes` moves *down* (283.0MB -> 280.6MB).

Check a new image with `docker run --rm --entrypoint sh <image> -c 'python3 -c
"import sysconfig;print(sysconfig.get_paths()[\"stdlib\"])"'` and count `.pyc`
under what it prints.

### `mpi_rank()` reads the launcher's environment first

`from mpi4py import MPI` initialises MPI, 0.24s each for eight ranks at once.
`prewarm()` needs the rank before anything else has touched MPI, to find its FIFO pair,
so `mpi_rank()` reads `OMPI_COMM_WORLD_RANK`, which OpenMPI's launcher exports, and only
falls back to `mpi4py`. The cost hid from `total_wall_seconds` and showed only end to end.

### MPI picks its transport by search unless it is told not to

`pypolychord` imports `mpi4py` lazily, so its `MPI_Init`, 0.25s on every one of eight
ranks, shows up as the first `run_polychord()` call being slow to reach its first
likelihood (a second call takes ~0.3ms). 0.19s of it is Open MPI opening the `cm` PML,
whose MTL framework has libfabric probe every provider it can find: `strace` shows 2796
`openat`s and 903 `clock_nanosleep`s, and `OMPI_MCA_pml=ob1` or `OMPI_MCA_pml=^ucx,cm`
takes `MPI_Init` to ~0.05s. This job never leaves one container and the search settles on
`ob1` over shared memory anyway, so both run scripts name it:

```
docker exec ... -e OMPI_MCA_pml=ob1 ...
```

Adding `-e OMPI_MCA_btl=self,vader` buys a further ~0.007s and was left out. Every chain
file and metric is bit-identical.

Forty interleaved A/B pairs: 3.205s -> 3.068s median, paired difference -0.136s +/-
0.029s, 29/40 pairs. The rank's `run_polychord()`-to-first-likelihood gap is 0.234-0.266s
without the setting and 0.022-0.053s with it.

An earlier 24-pair A/B read -0.007s, because both arms ran against a meqtrees image left
over from a reverted experiment, which masked the effect. **Rebuild every image the arms
depend on before an A/B, not just the one being changed**: builds skip on an unchanged
input hash, so it costs ~0.08s.

### The critical path is the simulate worker's warm-up, not the rank

Absolute timestamps from both sides of the FIFO, the rank's `prewarm()` and the `--serve
--fifo` worker, on a default 8-rank run (seconds from the run script starting; the worker
ran from the bind mount, so its imports are ~0.15s slower than the baked-in copy):

| Marker | When |
|---|---:|
| worker process enters `serve()` | 0.58-0.66 |
| worker's `meqserver_session()` returns | 0.69-0.88 |
| rank reaches `prewarm()`'s join | 0.76-0.93 |
| worker's `warm_forest()` returns, worker opens its FIFOs | **1.00-1.20** |
| rank's `simulate_worker()` returns | 1.00-1.20, to the millisecond |
| worker reads request one | 1.00-1.20, to the millisecond |

The rank spends 0.2-0.3s blocked in the join. So anything a rank does *before* the join is
free, and anything after it is not: `OMPI_MCA_pml=ob1` sits after it and is worth 0.136s.
Two attempts gained nothing and were dropped: paying PolyChord's one-time setup with a
throwaway `run_polychord()` before the join (-0.007s +/- 0.026s over 20 pairs), and opening
the worker's FIFOs before its warm-up (0.35s off the join, 0.00s end to end).

It also explains an apparent regression: `OMPI_MCA_pml=ob1` takes the eight `eval_id == 1`
`simulate_seconds` records from ~0.06s to ~0.14s. Nothing got slower: a rank that reaches
evaluation one earlier measures more of the wait. Steady state is ~0.05-0.06s in both.

The next lever is inside the worker: ~0.32s of `docker run` before its command starts,
~0.07s of interpreter and imports, ~0.10s of meqserver and ~0.25s of `warm_forest()`. Only
the last two are ours.

#### How much slack each branch of the startup has

Two independent branches converge before the first likelihood, and only the slower one is
on the clock. From `PS4='+[${EPOCHREALTIME}] ' bash -x` on the run script plus in-process
markers, seconds from the script starting:

| Branch | Steps | Ready at |
|---|---|---:|
| worker | `docker info` 0.045 -> `docker run -d` issued -> container command starts +0.26-0.35 -> worker ready +0.51 | **0.85-0.95** |
| rank | ... -> all three `docker run -d` return +0.30-0.53 (the manifest's 0.24-0.42s hides inside it) -> `docker exec` + `mpirun` + interpreter + imports +0.20-0.27 | 0.55-0.80 |

So the rank branch has 0.25-0.40s of slack, and the worker branch is what to attack. Inside
the worker's 0.51s: ~0.13s of interpreter and imports, ~0.15s of `meqserver_session()`,
~0.12s of `makems` and ~0.20s of TDL compile plus first predict.

The tail, from the last rank's `atexit` to `docker exec` returning, is 0.085s of CPython,
MPI and exec shutdown. Nothing in the repo runs during it.

#### Measured and rejected inside the worker's warm-up

- **Building the warm-up MS while the meqserver starts.** Two threads should have taken
  ~0.12s off, and did for the *fastest* worker only: across eight concurrent workers, time
  to ready went min 0.489 -> 0.413 but max 0.504 -> 0.508, and 30 interleaved end-to-end
  pairs read +0.020s +/- 0.030s. The eight workers contend (one alone is ready in
  0.35-0.40s against 0.50-0.54s), so reordering within one removes no work. Baking a
  ready-made MS into the image failed the same way.
- **Importing `mpi4py` eagerly, before `prewarm()`'s join.** `mpirun -np 8 python3 -c "from
  mpi4py import MPI"` costs 0.20s against 0.07s for `-c pass`, but the real run has only
  ~0.02s between the join and the first likelihood, and forcing the import early made
  first-likelihood 0.417 -> 0.447.
- **Further Open MPI MCA tuning.** On top of `OMPI_MCA_pml=ob1`, none of
  `btl=self,vader`, `osc=sm`, `coll=basic,libnbc,self`,
  `hwloc_base_binding_policy=none` or `rmaps_base_mapping_policy=slot` moves that command
  outside 0.19-0.22s.
- **Container `docker run` options.** `docker run --detach` to the command running is 0.26s
  minimal, with `--shm-size 512m` or with the repo bind mount, and 0.34s on the default
  bridge network. `--network none` is already in use; 0.26s is this host's rootless-Docker
  floor.

### Long-lived sidecar containers, one per image

`docker run` costs ~0.40s of create/start/teardown on this host, `docker exec` into a
running container ~0.03s. So the MeqTrees and WSClean sidecars each live for the whole run.
Both run scripts source `scripts/lib/start-sidecars.sh`, start them before the PolyChord
container and hand the names to every rank in `NS_SIDECARS`; `sidecar_container()` in
`common.py` starts one itself for any image not in there.

Each mounts `REPO_ROOT` at its own host path, so sidecar arguments are plain absolute paths.
`sidecar_command()` reads the image's `ENTRYPOINT` back with `docker inspect`, since neither
`docker exec` nor the sidecar shell applies it. Each evaluation runs in its own working
directory, so relative writes stay per-evaluation, except in the simulate worker, which runs
in `REPO_ROOT` and writes only absolute paths. Pre-started containers are removed by the run
script's `EXIT` trap, and any a rank started itself via `atexit`.

One container per image, not per rank, is what makes the start cheap: one `docker run` costs
~0.36s, but the 16 that 8 ranks x 2 images issued at once cost 1.3s, all in front of the
first evaluation. Eight `--serve` workers in one MeqTrees container, each with its own
meqserver, do not interfere. Over 3 runs each, the default 8-rank run went 5.44s -> 3.64s
(-33%), outputs identical.

WSClean's peak RSS comes from GNU `time -v` inside the container, which is exact, where the
old 0.2s `docker stats` sampler missed short peaks.

Together these took the profiled run from 43.5s to 27.5s (-37%), outputs identical. R2D2
gets the simulate half through the shared `simulate_measurement_set()`.

### The R2D2 MS-to-`.mat` convert runs in the MeqTrees sidecar

`polychord_r2d2.py` used to convert `sim.ms` to `r2d2_data.mat` with its own `docker run` of
the MeqTrees image per evaluation: 0.54-0.68s to reach a bare `python3 -c pass`, against
0.11-0.20s for a `docker exec` into the running sidecar. Through `sidecar_run()`,
`convert_seconds` fell from ~0.8s to 0.245-0.296s, with unchanged `.mat` files.

#### And then into the simulate worker itself

A `docker exec python3 ms_to_r2d2_mat.py` round trip is still 0.13-0.16s, of which the
conversion is 0.009-0.027s. The rest is the exec, the interpreter and ~0.10s of imports the
rank's simulate worker already holds. Converting inside that worker took 0.011-0.019s per
request after the first, with identical `.mat` fields. The simulate request itself now writes
the `.mat` (`--mat-path`), so there is no separate convert request.

### R2D2 imaging runs in a long-lived worker, not a container per evaluation

One `docker run` of the R2D2 image per evaluation cost ~2.1s warm, almost none of it
science: ~0.5s of container create/start and ~1.3s of `import torch` plus the R2D2 module
imports. (With the 5.6GB image not yet in page cache the first evaluations took 84s, 29s,
31s and 18s, so no timing taken there means anything.)

`scripts/lib/nested_sampling/r2d2_serve.py` is the R2D2 equivalent of the simulate side's
`--serve` worker: one process per rank inside a shared sidecar, one imaging job per JSON
request line (`{"argv": [...], "stdout": path, "stderr": path}` in, `{"returncode": int,
"peak_memory_bytes": int}` out). Upstream's `src/imager.py` keeps its whole body under `if
__name__ == "__main__"`, so each request re-runs it with `runpy.run_path(...,
run_name="__main__")`, and its imports come back from `sys.modules`.
`common.run_r2d2_imaging()` is the caller's half.

Measured without checkpoints, so both paths stop before the 25 UNet forward passes, at
`R2D2_OMP_THREADS=1`:

| Path | Per evaluation |
|---|---|
| `docker run` per evaluation | 2.08s, 2.15s, 2.15s |
| worker, first request on a rank | 1.49s |
| worker, steady state | 0.10s, 0.15s, 0.15s |

Two consequences of a worker holding a whole rank rather than one evaluation:

- `peak_memory_bytes` for R2D2 is the worker's own high-water RSS (`ru_maxrss`), a running
  maximum across a rank's evaluations.
- The checkpoints mount point stays `/checkpoints` rather than the host path, because
  `ckpt_path` is recorded in every run summary and compared by
  `merge-nested-sampling-runs.py`; a host path would stop runs from different checkouts
  merging. `data_file` and `output_path` are absolute host paths.

`r2d2_serve.py` runs from the repository bind mount, so editing it needs no image rebuild.

### R2D2 sizes its own torch thread pool, and ignored the env that limited it

Under the default 8 ranks the imaging step first took **29.1s per evaluation**, not 0.15s.
Upstream's `set_common_args()` in `src/utils/args.py` calls
`torch.set_num_threads(len(psutil.Process().cpu_affinity()))` unless `ncpus` is set, which
overrides `OMP_NUM_THREADS`, so 8 ranks ran ~160 compute threads on 20 cores.

Every per-evaluation `r2d2_config.yaml` therefore carries `ncpus: <R2D2_OMP_THREADS>`, and
the imaging log says `avaiable cpus 20, request cpus 2` instead of `avaiable cpus 20`. End
to end (`NS_MPI_PROCS=8`, 38 evaluations, identical parameters and objectives):

| | Wall clock | r2d2 per evaluation |
|---|---:|---:|
| `OMP_NUM_THREADS` only | 3m 06s, 3m 55s | 29.1s |
| plus `ncpus` | 8.4s, 8.4s | 0.56s |

The oversubscription cliff is sharp, and it is about ranks times threads. Without
checkpoints, at 8 ranks on this 20-CPU host: 1 thread 7.7s, 2 threads 8.4s, 4 threads 24.2s
(the 1-thread figure mostly measured spin-waiting; see "The imaging workers' OpenMP threads
sleep between requests" below). In three-repeat searches, seconds per evaluation were 8.12
at 2 threads, 7.43-7.45 at 3, 7.39 at 4, 7.62 at 7 and 7.72 at 8, so the automatic setting
rounds the per-rank CPU share up; four oversubscribes this host and stays an explicit
choice. The full sweep, and the rank/thread packing that supersedes it, is in
[speed](nested-sampling-speed.md).

### The R2D2 PoC warms its two workers before the sampler starts

Started lazily, both workers put ~2.3s of startup in front of evaluation one on every rank
at once (`simulate_seconds` ~0.58s against a ~0.045s median, `image_container_seconds`
~1.78s against ~0.19s). Spawning them early is enough, because the expensive imports happen
inside them while the rank is still in `import pypolychord` and PolyChord's own setup.

So `prewarm()` takes callables: R2D2 warms `simulate_worker()` and `r2d2_worker()`, WSClean
`simulate_worker()` and its `sh`, under the same rule that nothing touches a sidecar between
call and join. Measured (`NS_MPI_PROCS=8`, 38 evaluations, identical results, three runs
each):

| | Sampler wall clock | End to end |
|---|---:|---:|
| lazy worker start | 6.9s, 7.5s | 9.2s, 9.7s, 10.3s |
| prewarmed | 5.0s, 4.9s, 4.5s | 6.8s, 7.2s, 6.6s |

### Both R2D2 worker pools are started by their container, not by the ranks

As with the simulate workers (see "The workers are started by the container, not by the
ranks" above), the R2D2 run script creates `<output-dir>/.simulate-workers` and
`<output-dir>/.r2d2-workers` with one `<rank>.in`/`<rank>.out` pair each, and each sidecar's
own command serves them. The head start is everything the run does afterwards: the manifest,
the PolyChord container, `mpirun`, `import pypolychord` and PolyChord's setup. Measured as
above:

| | eval 1 `image_container_seconds` | eval 1 `simulate_seconds` | Sampler wall clock | End to end |
|---|---:|---:|---:|---:|
| ranks start both workers | ~2.0-2.7s | ~0.5-0.7s | 5.49s, 4.88s, 5.55s | 7.37s, 6.58s, 7.63s |
| containers start both pools | ~0.24-0.28s | ~0.05-0.07s | 2.58s, 2.49s, 2.28s | 5.65s, 5.51s, 5.14s |

Evaluation one is then indistinguishable from the steady state (imaging median 0.242s,
first-evaluation maximum 0.279s).

`r2d2_serve.py` takes its thread caps from the container's `docker run -e`, since torch and
finufft read them at import time. `_connect_shell_started_worker()` takes the name of the
environment variable holding its pool directory, so `simulate_worker()` and `r2d2_worker()`
share it, and both spawn their own worker if there is no pool.

#### The R2D2 pool forks from one warm-up instead of importing eight times

Eight interpreters importing torch at once contend: `import optimiser, utils` is
0.885-0.899s alone but 1.05-1.61s across eight, and the sampler waits for the slowest. So
`r2d2_serve.py --fifo-dir <dir>` imports once, then forks one child per pair in the
directory. Interleaved A/B (`NS_MPI_PROCS=8`, 38 evaluations, identical evaluation sets):

| | End to end |
|---|---:|
| one interpreter per rank | 5.37s, 5.12s, 5.53s, 5.44s, 5.18s |
| forked from one warm-up | 4.22s, 4.83s, 4.72s, 4.61s, 4.42s |

Median pairwise saving ~0.8s, ~15% of the run. The children also share the ~300MB of imports
copy-on-write, which is what makes the rank count cheap to raise.

A forked child starts a fresh `ru_maxrss` counter although it holds the parent's pages, so
the same request reported 196MB from a pool worker against 303MB. `serve_pool()` records the
warm-up's high-water mark before forking, and `peak_memory_bytes()` returns the larger of the
two. `self_check_serve_pool()` asserts that the warm-up runs exactly once for two workers and
that a 64MB allocation made only during it shows up in a child's reply.

### The three no-op image builds run concurrently

A no-op `docker build` is not free: buildkit still resolves the frontend and base metadata,
walks the `CACHED` steps and re-exports the manifest, 1.36-1.59s per image. Three in series
were ~4s in front of a ~4.5s run; run concurrently, in an interleaved A/B:

| | End to end |
|---|---:|
| builds in series | 8.10s, 8.13s, 8.76s, 8.23s |
| builds concurrent | 6.26s, 6.28s, 5.95s, 6.43s |

#### And then they do not run at all unless an input changed

`scripts/build.sh` hashes the files a build reads (the Dockerfile plus whatever it `COPY`s
or bind-mounts, with the platform and build args), records the hash in an `ri.build-inputs`
label on the image, and skips `docker build` when the tag already names an image carrying it.
`FORCE_BUILD=1` builds regardless.

| `scripts/build.sh <image>` | build | skip |
|---|---:|---:|
| r2d2 | 2.04s | 0.09s |
| meqtrees | 1.80s | 0.08s |
| polychord | 1.57s | 0.09s |
| wsclean | 2.46s | 0.08s |

Interleaved A/B of the whole command, with `FORCE_BUILD=1` as the always-build arm:

| | End to end |
|---|---:|
| always build | 5.80s, 5.39s, 5.40s |
| skip unchanged | 3.38s, 3.46s, 3.40s |

Two caveats. The input list is written out per image in `build.sh` and has to stay in step
with the Dockerfiles; `grep -n 'COPY\|--mount=type=bind' docker/*/Dockerfile` is the check.
And the hash does not cover what Docker's layer cache does not cover either (`apt-get`/`pip`
drift under a pinned base image, a moved upstream git ref); those need `FORCE_BUILD=1` or a
`docker rmi`.

#### Where the remaining R2D2 wall clock is, and why it is a floor

On a 4.55s end-to-end run (`NS_MPI_PROCS=8`, 38 evaluations), relative to the run script
starting:

| | |
|---|---:|
| ranks reach `main()` | 0.78s |
| `warm()` returns - the R2D2 worker is answering | 2.00s |
| `run_polychord` returns | 3.66s |
| script exits | 4.55s |

- **Worker readiness, ~2.0s**: 0.36s until the container's own `python3` starts and 1.24s of
  `import optimiser, utils` (0.877s of it `torch`), since cut to 1.10s (see "The imaging
  worker warms what `imager.py` imports, and no more" below). Everything else the script does
  before the first evaluation fits inside that window.
- **Sampler, ~1.7s, which is one rank's evaluations**: seven ranks with 5 evaluations and one
  with 7, at ~0.3s each (imaging ~0.25s, simulate ~0.05s, convert ~0.015s). The FIFO round
  trip is within 0.1% of nothing.

An imaging request is ~0.10s on an idle worker and ~0.25s at the real concurrency; the gap is
contention, not overhead.

On a later 2.63s run the R2D2 container's command starts 0.52s after the script and
`warm_imports` returns at 1.62s, while the ranks reach their first imaging request at ~0.95s
and block on the difference. Three attempts to spend that slack came to nothing:

- **Launching the R2D2 sidecar first** (8 pairs): pool ready 2.02s -> 1.98s, end to end 3.85s
  -> 3.84s.
- **Launching it first *and* waiting for its `docker run` before issuing the other two** (10
  pairs): `run_polychord` wall 1.630s -> 1.480s (10/10), end to end unchanged (2.821s ->
  2.829s). It only moves the rank's wait into the script's preamble: do not read the sampler
  wall clock on its own.
- **The transforms themselves.** At eight-way concurrency `finufft` `nthreads=1` and
  `nthreads=2` tie (0.058-0.067s per request), and `upsampfac=1.25` is *slower* (0.065s
  against 0.060s) and not bit-identical.

#### Pool readiness is 1:1 on the run's wall clock

A `time.sleep(0.25)` in front of `warm_imports()` in `serve_pool` takes end to end from 2.54s
to 2.80s, 6 pairs of 6. So a second off the pool's readiness is a second off the run, and a
second off anything else is worth only the slack that branch lacks. On a 2.35s run:

| | |
|---|---:|
| script starts | 0.00s |
| R2D2 sidecar's `docker run` issued | 0.17s |
| `sidecar_wait` returns, `docker exec` issued | 0.55s |
| ranks reach `main()` | 0.71-0.74s |
| ranks attached to the imaging pool | +0.001-0.009s |
| ranks attached to the simulate pool, `warm()` returns | 0.89-1.03s |
| R2D2 pool answers | ~1.55s |
| script exits | 2.35s |

The simulate attach is slower because that worker opens its pair after `meqserver` and
`warm_forest()`, but neither attach is the binding branch.

The sampler is linear in evaluations, ~0.32s + ~0.027s each (38 in 1.35s, 55 in 1.80s).

#### `HOST_CPUS` comes from `nproc`, not from the daemon

`HOST_CPUS` sets how many FIFO pairs to create, so it is read before the sidecars launch,
where the exchange rate above is 1:1. `docker info --format '{{.NCPU}}'` takes 0.038-0.064s
and `nproc` 0.001-0.004s, and the two cannot differ: every sidecar bind-mounts host paths, so
the daemon is always this host. The daemon-availability check runs after the launches.

The R2D2 sidecar's `docker run` is issued 0.065s earlier (median 0.164s -> 0.099s, 4 runs per
arm). End to end, over 37 interleaved pairs:

| | before | after |
|---|---:|---:|
| mean | 2.640s | 2.575s |
| median | 2.633s | 2.589s |

**-0.066s +-0.022s (t=2.98), 28 wins of 37**, though the first 14 pairs read +0.009s
+-0.027s. Per-pair spread is ~0.10s, so anything under ~0.1s needs 30+ pairs; measure a direct
proxy for what the change moves before starting the A/B.

### The operator norm is solved with Lanczos, not a power iteration

Superseded: the run now sets `target_dynamic_range`, so the operator norm is never computed
and this patch was removed, with its coarser upsampling grid ([csd3-speed.md](csd3-speed.md),
round 4). If it is ever needed again:

- Upstream's `MeasOp.get_op_norm` is a power iteration from an unseeded `torch.randn`. The
  spectrum is tightly clustered, so it took **39 to 305** operator applications, by luck of
  the start, for an answer accurate to ~1e-4 that differed from run to run. The slow tail was
  ~40% of the sampler wall clock, because a round costs its slowest rank.
- ARPACK Lanczos (`scipy.sparse.linalg.eigsh`, `k=1`, `ncv=8`) over the same operator took
  25-40 applications at `tol=1e-5` and cut the run from 4.63s to 3.62s (-22%, 5 pairs of 5).
- `tol=1e-3` was the last free step: 21.2 applications against 28.7, median error 2.9e-06, and
  -5.6% end to end (12 pairs of 12). At 1e-2 the error (4.9e-4) is worse than the power
  iteration's. A wider `ncv` buys nothing.
- Starting from the first eigenvector the worker converged on, instead of `ones`, took 14.3
  applications (max 17) and -21.6% of imaging worker-seconds (-1.7% end to end, 57 pairs).
  Always using the previous operator's ties on the mean but has a worse maximum (25). `randn`,
  Gaussian, low-passed, PSF and cosine starts did not help.
- `upsampfac=1.25` instead of 2.0 for these transforms only took 30% off the solve with the
  eigenvalue within 7.3e-08, and -0.094s end to end (20 of 24 pairs). Loosening `eps` bought
  almost nothing, since the FFT, not the spreading, is where the time is.

### Each measurement operator keeps its FINUFFT plans

`finufft`'s *simple* interface, which `pytorch_finufft` calls, builds a plan, sets the sampling
points and destroys it again on every transform, though the trajectory does not change.
`cProfile` of one warm request:

| | calls | tottime |
|---|---:|---:|
| `finufft` `Plan.__init__` (`makeplan`) | 61 | 0.014s |
| `finufft` `Plan.setpts` | 61 | 0.004s |
| `finufft` `Plan.execute` (the actual transform) | 61 | 0.033s |

`r2d2_serve.py`'s `patch_nufft_plans()` replaces `MeasOpPytorchFinufft._GA` and `._AtGt` with
versions that build one plan per (operator, transform type) on first use, with the same
`eps`/`isign`/`upsampfac`/`modeord`. It also drops the `torch.autograd.Function.apply` dispatch
and the input checks around each transform. A non-CPU device or a batch of more than one image
falls back to upstream.

| | forward+adjoint pair | warm imaging request |
|---|---:|---:|
| plan per transform (upstream) | 1.81ms | 0.069s |
| plan per operator | 1.25ms | 0.045s |

Interleaved A/B end to end, `NS_MPI_PROCS=8`, 10 pairs:

| | median | min | `image_container_seconds` (380 evaluations) |
|---|---:|---:|---|
| plan per transform | 3.352s | 3.162s | sum 53.5s, median 0.135s, max 0.359s |
| plan per operator | 3.063s | 2.983s | sum 37.7s, median 0.094s, max 0.324s |

9 of 10 pairs, median difference 0.324s (-8.6% end to end, -29% of the imaging worker-seconds),
with the same `log(Z) = 99.92878 +/- 0.06674` in all 20 runs. The win exceeds the 0.018s of
`makeplan`/`setpts` because the imaging pool is CPU-bound.

#### What a second of imaging worker time is worth end to end

A `time.sleep(0.020)` in front of the reply in `answer()`, over 6 pairs:

| | end to end | sampler wall |
|---|---:|---:|
| unchanged | 2.668s | 1.565s |
| +0.020s per imaging request | 2.916s | 1.749s |

That is +0.248s for +0.76 worker-seconds, a ratio of 0.33; the `upsampfac` change above gave
0.15. So a second of imaging worker time is worth 0.15-0.33 seconds of run. The ranks are not
barriered against each other: a rank's round is roughly half imaging and half simulate, and the
run ends when the rank that drew the most evaluations finishes.

Check `uptime` before believing an end-to-end A/B on this host: under another session's load 10
pairs read -0.007s +/- 0.072 for a change worth -0.094s, while the worker-seconds still showed
it.

#### The transforms are the same bits, but FINUFFT's type 1 is not always

On a real evaluation's operator (5616 sampling points on 128x128) the patched forward and
adjoint are bitwise equal to upstream. But FINUFFT's type 1 spreads onto the grid, and its
thread partitioning varies the summation order between two *identical* calls once the points are
sparse enough: ten `nufft2d1` calls at 200 points on 16x16 spread 4e-16 relative. Type 2 is
bitwise reproducible either way. So `--self-check`, whose operator is tiny, compares the forward
exactly and the adjoint at `rtol=1e-12`.

### The imaging workers' OpenMP threads sleep between requests, they do not spin

An imaging request that takes 0.068s solo took 0.158s inside a run, though 8 ranks at
`R2D2_OMP_THREADS=2` only ask for 16 of 20 CPUs. libgomp's default `OMP_WAIT_POLICY=ACTIVE`
spins each team's second thread after every parallel region, on a core the other workers want.
Measured with 8 forked pool workers each running 5 imaging requests:

| Threads per worker | Wait policy | Median request | Aggregate |
|---|---|---:|---:|
| 2 | ACTIVE (default) | 0.215s | 27.7 req/s |
| 2 | PASSIVE | 0.118s | 50.4 req/s |
| 2 | `GOMP_SPINCOUNT=0` | 0.123s | 47.8 req/s |
| 1 | ACTIVE | 0.092s | 50.0 req/s |
| 1 | PASSIVE | 0.097s | 43.0 req/s |
| 3 | PASSIVE | 0.221s | 27.0 req/s |
| 4 | PASSIVE | 0.429s | 13.2 req/s |

The R2D2 sidecar therefore gets `OMP_WAIT_POLICY=PASSIVE`, the portable spelling, alongside its
thread caps. Spinning at 1 thread matches passive at 2 because a 1-thread team has nothing to
spin; the UNet passes of a checkpointed run are the large parallel regions that want the second
thread. Above 2 the product exceeds the host and passive does not save it. Solo, passive is no
regression (0.072s against 0.078s).

Interleaved A/B, `NS_MPI_PROCS=8`, 38 evaluations, ten pairs over two batches:

| | Sampler wall clock (median of 10) | Imaging worker-seconds (median of 5) | End to end (median of 5) |
|---|---:|---:|---:|
| ACTIVE | 1.634s | 6.58s | 3.70s |
| PASSIVE | 1.318s | 4.93s | 3.52s |

10 of 10 pairs favour PASSIVE on sampler wall clock (-19%), 5 of 5 on imaging worker-seconds
(-25%) and 4 of 5 end to end (-5%), with identical results. An earlier 5-pair end-to-end test
called it a wash, because the power iteration's run-to-run spread hid it.

### The imaging worker warms what `imager.py` imports, and no more

Pool readiness is visible from the host: polling `os.open(fifo, O_WRONLY | O_NONBLOCK)` until it
stops raising `ENXIO` dates it. `warm_imports()` used a hand-copied `import optimiser, utils`,
which was both more and less than `imager.py` needs:

- **Less**: `create_meas_op` imports its NUFFT backend *inside the function*, so every worker
  imported `finufft` and `pytorch_finufft` on its own request one (0.165s against a 0.072s
  steady state).
- **More**: `utils/__init__.py` re-exports one name from each of its nine submodules, and two
  the imaging path does not use are the expensive ones: `utils.util_training` pulls `lightning`
  and `utils.noise` pulls `scipy.optimize`.

| after `import torch`, in the R2D2 image | |
|---|---:|
| `import utils` (the package `__init__`) | 0.335s |
| the seven submodules the imaging path uses, `__init__` bypassed | 0.209s |
| the two it does not (`noise`, `util_training`) | 0.127s |

`install_lazy_utils()` puts a module with a PEP 562 `__getattr__` in `sys.modules["utils"]`: a
name is resolved by walking the submodules in order until one defines it, with `noise` and
`util_training` last. The warm-up then runs `imager.py` itself through `runpy.run_path(...,
run_name="__warmup__")`, which executes exactly its import block, so there is no copy to drift.

Interleaved A/B, 8 pairs:

| | worker pool ready | end to end |
|---|---:|---:|
| before | 1.95 1.99 1.96 1.99 2.14 2.05 2.08 2.09 | 3.35 3.38 3.34 3.51 3.64 3.58 3.61 3.65 |
| after | 1.88 1.81 1.87 1.84 1.93 1.86 1.95 1.89 | 3.26 3.19 3.47 3.42 3.47 3.49 3.61 3.43 |

Readiness is 8 of 8, median -0.145s; end to end 6 wins, 1 tie, 1 loss, median -0.10s (~3%),
results identical. Pre-importing the NUFFT backend alone is worth nothing end to end on a warm
host. What is left of `import torch` (0.85-0.92s) is stock and cannot be disabled, so it is a
hard floor.

#### The ranks attach to the pool before the warm-up, not after

A rank attaches by write-opening `<rank>.in` (`ENXIO` until someone reads it) and read-opening
`<rank>.out` (blocks until someone writes it). The forked children do not exist until
`warm_imports()` has finished, so `serve_pool()` opens both ends of every pair itself, before
the warm-up, and holds them until that pair's child exits. `.out` is `O_RDWR`, which never blocks
on a FIFO. Eight attaches against a pool with `docker run` issued at t=0:

| | rank 7 attached at |
|---|---:|
| children open the FIFOs | 1.206 1.226 1.216 1.195 |
| the pool opens them before warming | 0.298 0.296 0.284 0.286 |

The rank uses the window for the rest of PolyChord's startup and evaluation one's simulate and
convert. Interleaved A/B, 11 completed pairs of 12:

| | End to end |
|---|---:|
| children open the FIFOs | 2.647 2.744 2.641 2.826 2.785 2.945 2.742 2.759 2.783 2.808 2.848 |
| the pool opens them first | 2.588 2.643 2.764 2.759 2.749 2.784 2.792 2.711 2.781 2.807 2.725 |

9 wins, 2 losses, median -0.048s (-1.7%), results identical.

It moves where the wait is *counted*: a rank that reaches evaluation one while the pool is still
importing measures the rest of the import as imaging, so `eval_id == 1`
`image_container_seconds` goes from 0.102s to 0.587s and summed imaging worker-seconds from
2.73s to 6.14s, while the steady state and the run are no slower.

Three FIFO details, each of which deadlocks or corrupts the run if it is got wrong:

- The children close every inherited end, their own included, before `answer()` re-opens the
  pair. With two processes holding a request pipe's read end, a request can go to the one that
  will not answer it.
- The parent holds both ends until the pair's child exits. Dropping the `.out` write end after
  the fork leaves a window with no writer, and a rank in `readline()` reads that as EOF, which
  the run reports as a dead worker, on the first request every time.
- The parent drops a pair's ends *as* its child exits, not at the end of the run, or a rank whose
  worker died would wait forever for a reply.

`self_check_serve_pool()` guards the property: its stand-in for `import torch` sleeps 0.5s, and
rank 0 must have opened *both* of its FIFOs before that sleep has finished.

#### An evaluation's MeqTrees predict can hang forever

Seen twice in ~25 runs on a shared host: `meqserver`'s `await_()`, a `threading.Event.wait()` with
no timeout, waits for a predict that never completes. The worker now gives up after
`predict_wait_seconds()` and the rank after `simulate_reply_timeout()`.

Sidecars use `--network none`, saving ~0.2s per container with identical results.
`docker/meqtrees/Dockerfile` also replaces Timba's 10s shutdown sleep with 0.1s polling while
preserving its ~200s SIGKILL ceiling; MS outputs stay identical.

### Five R2D2 Torch threads do not beat four

An interleaved `./ri bench run r2d2 --preset throughput --interleave R2D2_OMP_THREADS 5 6
--repeat 3` measured five threads at **0.7824 evaluations/second** and six at **0.7765
evaluations/second**, both below four threads' ~0.818. Peak worker memory stayed **3.47 GB**. The
default is unchanged.

### R2D2 inference backend alternatives are closed

The warmed 512x512 U-Net at three Torch threads takes 1.363 s with the default MKLDNN backend and
1.853 s without, so it must stay enabled. TorchScript tracing the same `.eval()` model takes 1.313
s against 1.324 s eager, with identical output, but its U-Net padding branches are
shape-dependent; the sub-percent gain does not justify a second model path.
