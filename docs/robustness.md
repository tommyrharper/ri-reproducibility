# Robustness

What a nested-sampling run does when something breaks: what it scores, what it
retries, what it restarts, and what it leaves for a human. See
[nested-sampling.md](nested-sampling.md) for how to start a run and
[run-health.md](run-health.md) for reading one that is going.

## Infrastructure failures are not failure modes

A failed evaluation scores `FAILURE_OBJECTIVE` (`100.0`), which PolyChord
maximizes against a real `total_rms_jy` of ~0.008 - so a failure becomes the
most interesting point in the search. That is deliberate: failure modes are
what these runs look for.

It is only correct when the *algorithm* failed. A worker the host's OOM killer
took says nothing about R2D2, and scoring it would report a parameter region as
catastrophic when what failed was the machine.

| What happened | What the run does |
|---|---|
| The tool ran and exited non-zero | `FAILURE_OBJECTIVE` - a failure mode, scored |
| The tool was killed by SIGKILL | Retried, then the run stops - never scored |
| A worker died mid-request | Retried, then the run stops - never scored |
| A worker stopped answering | Its meqserver is replaced, or it is killed - never scored |

The SIGKILL row is the OOM killer. The zygote reports a signal-killed child as
`128 + signal` (`docker/wsclean/src/zygote.cpp`), so without its own rule an
OOM-killed WSClean would return 137 and be scored. `is_infrastructure_failure()`
in `common.py` classifies it with `WORKER_DIED` instead. Nothing in this pipeline
sends an imager SIGKILL; a crash the imager chose - SIGSEGV, SIGABRT, a non-zero
exit - is still scored, because that *is* a failure mode.

R2D2 does not need the rule: `r2d2_serve.py` runs `imager.py` in-process, so the
OOM killer takes the worker, which is the "worker died" row. An allocation
failure the worker catches (`torch` raising) still arrives as exit 1 and is
scored, so do not run at the edge of memory: see `NS_R2D2_MAX_RANKS`.

A dead worker's `simulate.stderr.log` keeps whatever the last attempt's worker
wrote, usually a traceback, with the `FATAL: simulate worker gave no reply` line
appended after it.

With a scratch tmpfs every log is written there, so before the run aborts
`salvage_evaluation_logs()` moves the dead evaluation's logs beside its
record; the scratch goes with the job.

A dead worker is retried against a freshly started one, waiting longer each
time (`WORKER_RETRY_DELAYS` in `common.py`, ~51s in total). That is usually
enough, because its own death releases the memory. If it still cannot run, the
run stops, because no likelihood is honest: a high one makes the sampler chase
the OOM killer, and a low one carves a hole out of the corner where the real
failure modes live.

## A missing R2D2 checkpoint set

R2D2 exits non-zero without its pretrained checkpoints, which is scored
`FAILURE_OBJECTIVE` - so the run would not stop but report the broken imager as
its best discovery. Measured: an 8-rank search in a fresh worktree scored 55 of
55 that way and terminated at `logZ = 99.93`.

`ns_refuse_missing_checkpoints` checks for them before the run directory is
claimed:

```console
$ ./ri search r2d2
FATAL: no R2D2 checkpoints in /.../checkpoints/R2D2_A1
       Without them every evaluation fails, and a failed evaluation scores
       FAILURE_OBJECTIVE, which PolyChord maximizes - so the search would not
       stop, it would report the broken imager as its best discovery.
       Get them with:  ./ri fetch-checkpoints
       Extract so that /.../checkpoints/R2D2_A1/R2D2_UNet_N<k>.ckpt exists.
       Set CHECKPOINTS_DIR to look somewhere else - a worktree does not
       share the checkpoints of the checkout it was made from.
```

`checkpoints/*` is gitignored, so a worktree starts without them.
`CHECKPOINTS_DIR` is where to look and `R2D2_CKPT_NAME` is which set - both from
`defaults.toml`, both overridable, and the same two the imager is given. It
checks only that *some* checkpoint is there; the imager says which realisations a
run needs. `./ri health` still names the fault for a run that started before the
checkpoints went away.

## When MeqTrees stops answering

MeqTrees deadlocks with its `meqserver` roughly once every 2,000 to 5,000
evaluations. The worker stays alive, the predict never completes, and no reply
is written, so nothing watching for a death sees it.

No run reaches a meqserver any more: `point_source_visibilities()` computes
the predict analytically ([csd3-speed.md](csd3-speed.md)), and only
`self_check_analytic_predict()` still runs MeqTrees. What is below describes the
machinery that self-check still uses.

Timba's `wait=True` means wait *indefinitely*, and PolyChord keeps every rank in
the same collective, so one deadlock would stop the whole run. Three bounds
prevent that, each shorter than the one outside it:

| Bound | Where | What it does when it expires |
|---|---|---|
| `predict_wait_seconds()` (3-21s) | `common.py`, sent as `--predict-wait-seconds` | The worker kills its own meqserver, starts a fresh one (~0.2s) and retries. The rank never learns anything happened. |
| `simulate_reply_timeout()` (36-98s) | `common.py` | The rank kills the worker, drops its pooled FIFO slot and retries against a rank-started one. |
| `WORKER_RETRY_DELAYS` (5 attempts) | `common.py` | `WORKER_DIED`: the run stops rather than scoring a host fault. |

If the worker's own bound ever exceeds the rank's, every deadlock costs a killed
worker, so `scripts/test_watchdogs.py` asserts the order holds, and CI runs it.

### Both simulate bounds scale with the Measurement Set

The predict is linear in time samples: 0.04s at NTimes=9, 1.42s at 897, 1.88s at
1200 (the most `integration_seconds` can ask for), near enough flat in channels,
and ~2x that on a loaded 20-rank host. A flat 3s bound took a slow predict for a
wedged one on every attempt and every resume, so one point in the parameter
space ended the search for good.

`predict_wait_seconds(n_times)` is `3.0 + 10 x 0.0015 x n_times`, an order of
magnitude over the idle measurement at every shape.

`simulate_reply_timeout(n_times)` adds up what the worker does with a request: a
30s base for the FIFO round trip, the noise and the DATA column, the makems
skeleton at its measured 0.0022s per time sample with the same contention margin,
and the two predict bounds the worker may spend. So the rank always waits longer
than it allows the worker, even when one of the two is retuned: 36s at the small
end, 98s at 1200 time samples.

The base allows for a real makems, because a search that moves `declination_deg`
or `integration_seconds` changes the skeleton cache key on every draw, and an
evaluation runs makems unless an earlier one at its declination and integration
was at least as long (`make_ms()`, [CSD3 speed](csd3-speed.md)).

Do not read `timing.simulate_seconds` in `metrics.json` as this quantity: it is
measured around the whole of `simulate_measurement_set()`, so it also carries the
scratch `rmtree` or, without scratch, the evaluation directory's creation on
Lustre, which can take tens of seconds ([CSD3 speed](csd3-speed.md) round 14).

Only a worker that really has died pays for this: five attempts at the largest
shape is ~9 minutes before the run gives up. A bound that is too tight ends the
search; one that is too loose costs one rank some minutes, once.

The rank sizes both, from `evaluation_time_samples(params)`, and sends the
worker's as `--predict-wait-seconds`. The worker cannot size it itself: it sees
neither the shape it is about to be handed nor the 19 ranks it competes with,
and `common.py` is deliberately not in the meqtrees runtime image. Passing it on
the argv rather than in the request JSON keeps the command recorded in
`metrics.json` a thing that reproduces the evaluation. A worker run straight
from the CLI with no `--predict-wait-seconds` keeps the 3s default.

`scripts/test_watchdogs.py` asserts the ladder at every shape in the parameter
space, and that each bound stays at least 3x the predict measured at that shape.

The first layer absorbs nearly all of it: two full 20-rank runs recovered 8
deadlocks between them with no gap above 2s. Without it the same shape lost
23-27% of wall clock to the layer below.

An evaluation that hit one leaves a `meqserver-wedged.log` and nothing else
marks it. One line means the worker fixed itself; two for the same evaluation
means it could not and the worker exited rather than replying - deliberately,
because an exit status would come back as a failed evaluation and the search
would start chasing a wedged meqserver instead of the algorithm.

```bash
R=$(ls -1dt results/nested-sampling/wsclean-* | head -1)
cat "$R"/evaluations/*/meqserver-wedged.log 2>/dev/null | wc -l
```

Burning ranks are not the symptom: a rank blocked in a collective spins whether
its peer is wedged or imaging perfectly normally, so the count on its own says
nothing - [run-health.md](run-health.md) has the measurements.

If a wedge ever gets past all three bounds, one of them has a bug, and
`./ri health` reports it as ranks burning CPU with nothing completing. To
localise it by hand: the stuck evaluation is the old `evaluations/eval-*`
directory with no `metrics.json` and two zero-byte simulate logs, and the rank
waiting on it is the one holding that worker's FIFO pair open, so
`ls -l /proc/<pid>/fd` matched against `.simulate-workers/<n>` names the
worker. The deadlock itself is that worker and its `meqserver` child both
parked in `futex_wait_queue_me` at 0% CPU.

## A run that dies restarts itself

`run_with_retries` in `scripts/lib/progress-bar.sh` wraps the run and restarts
it in place, up to `--retries` times (default 2). The restart is an ordinary
resume: same `OUTPUT_DIR`, PolyChord reads its own `.resume` file and the
evaluations already on disk are adopted.

**It only retries an attempt that made forward progress**, measured in
evaluations that attempt actually scored. A deterministic code bug, a missing
image or a bad parameter space all fail before one is scored, so they stop
immediately. Dead points would not do as the measure: PolyChord writes `chains/`
only every `nlive` of them, so the count is frozen in between.

An evaluation directory with no `metrics.json` was in flight when the run died
and does not count; the next attempt deletes it. So is one whose `metrics.json`
does not parse, which is what a rank killed mid-write leaves behind:
`read_evaluation_record` skips it with a `WARNING: ignoring unreadable` line.
Records are written `metrics.json.partial` and renamed into place, so only runs
from before that have any.

A run writes records on a background thread per rank (`write_records_in_background`,
~50ms a record on CSD3's Lustre). A kill loses what the ranks had queued: a
record or two on a quiet RDS, but the flat writer falls behind as metadata load
rises (161 of 4,933 records lost at a moderately loaded kill, ~5,000 behind
under heavy load), where appending to `records.jsonl` lost none
(docs/csd3-speed.md, rounds 244-245 and 261). So the writer appends every
record to `records.jsonl` through one descriptor and creates no file per
record (round 264; `NS_RECORD_APPEND=0` for the flat writer, which takes its
backlog in one append once it falls behind, round 247, and
`NS_RECORD_COALESCE=0` on top of that for the oldest one). Each append takes
every line queued so far in one write (`NS_RECORD_BATCH=1`; `=0` for one write
per record), which leaves 8-15x fewer records queued under Lustre load at no
evals/s cost, and a 2-node kill -9 at 3,000 evaluations lost none (rounds
297-298). At 113 ranks the
flat writer's creates also convoy in Lustre's metadata server, ~40x the
writer time and a node load of ~200 on 112 CPUs, for ~2% evals/s (round 263).
That costs the archive, not the search: an async run (the
default) resumed from its checkpoint draws new points, so every evaluation
scored after the checkpoint is imaged again whether or not its record landed,
and none is adopted (rounds 242 and 246). A failed write re-raises on the rank's
own thread at its next record, and `abort_run` waits up to 30s for the queue.

### Half a `summary.json` is not a finished run

`summary.json` is written once, after PolyChord returns, and carries every
evaluation - hundreds of MB for a long R2D2 search - so a rank killed there could
leave a truncated file, which every reader would take for a finished run.

The write goes through `write_json_atomic` in `common.py`, so a run leaves either
no summary or a whole one; and "finished" means a *whole* summary, tested by the
last byte rather than by parsing it. A torn one reads as a run that stopped, and
`./ri resume` rewrites it without imaging anything.

### Where the checkpoint lives

PolyChord writes `chains/` on node tmpfs (`/dev/shm/ri-chains-*`), and a child of rank 0 mirrors it to `<run>/chains` every 2 s, with a blocking final sync before `summary.json` (round 227: a Lustre create can block 20-45 s, which used to stop the whole search). Only the `.resume` goes through a temp file and a rename; the text files are rewritten in place, because under load creates blocked 12 times in 1,211 and in-place rewrites never (round 229). A text file torn by a kill is rewritten at the next checkpoint, and a finished run's final sync completes before its `summary.json`. Everything that restarts or reads a run uses `<run>/chains`; a new attempt reseeds tmpfs from it. A kill loses at most the mirror's lag, normally 2 s, up to ~40 s when Lustre blocks its copy, and the evaluations in that window are adopted from the cache, not imaged again. `NS_CHAINS_TMPFS=0` writes straight to Lustre.

### One no-progress failure is retried anyway: an unreadable checkpoint

A rank killed part-way through writing `chains/*.resume` leaves a truncated
file, and PolyChord aborts reading it in Fortran before evaluation 1, which the
forward-progress guard alone would never get past.

The checkpoint is the one input a restart can change, so `run_with_retries`
moves it to `chains/*.resume.unreadable` and retries. `polychord_*.py` sets
`read_resume` off that file's existence, so the next attempt starts the sampler
from scratch and `adopt_completed_evaluations` replays every scored evaluation
out of the point cache without imaging any of them. Renamed rather than deleted,
because it is the only record of where the sampler had reached.

Only on evidence that the checkpoint is what broke - a gfortran runtime error
naming `read_write.F90` in the output of the attempt that just failed, not
anywhere in `run.log`, which accumulates across attempts. Not capped at one
recovery per run: a full disk tears every checkpoint it writes, and the retry
budget already bounds a fault that keeps coming back.

### Two things to know about a restarted run

- **It reuses the sidecar containers but not their pooled workers**, which
  exited on EOF when the dying ranks closed the FIFOs. Each rank waits out
  `_connect_shell_started_worker`'s 10s deadline and starts its own worker in
  the same sidecar - still one long-lived worker per rank, so the price is that
  one-off wait, not a per-evaluation penalty. A real killed WSClean search
  scored 216 evaluations/min over the 53 before the kill and 219/min over the
  34 after, with a 12.1s gap across the restart. Re-launching the pool would
  mean a second reader on a FIFO whose old worker may not have exited, and two
  readers split the messages.
- **It re-sizes itself.** The rank count in the command is what
  `ns_budget_ranks` could afford when the run *started*, and on a shared host
  that is not a fact about now - the common way a long search dies is another
  session's run growing into it, and replaying the number puts the restart
  straight back into the OOM killer, which does not fail the run: it scores
  `FAILURE_OBJECTIVE`, which PolyChord maximizes. So the count goes back
  through the memory guard before each restart and the run says `retry 1 of 2,
  re-sized to 4 ranks to fit the memory free now`. Only ever downwards, and
  clamping down is free: the checkpoint carries live points, not ranks. If not
  even one rank fits the run stops there rather than spending a restart to fail
  the same way.

Each restart appends to `restarts.log`, and `./ri health` shows the count and
the latest. Reported, not warned on - the run is fine right now - but whatever
killed it once will do it again.

### The budget is for a crash loop, not for the run's lifetime

An attempt that ran for `NS_RETRY_RESET_SECONDS` (1800) before dying hands the
retry budget back, so the count is of failures that keep coming straight back.
Otherwise a multi-day search that healed itself twice on day one would be out of
retries for the rest of the week. Half an hour is ~70x a single R2D2 evaluation,
so an attempt that clears it got past whatever killed the last one, and a retry
still has to have scored evaluations.

When the budget is gone the run says so in `run.log` rather than just stopping,
and `./ri health` reads that tail back. With `--retries 0` the first failure ends
the run.

### A clean exit that is not a result

PolyChord also ends a search when `nfail` consecutive replacements fail. It
exits 0 and writes normal-looking chains and a `summary.json`, so the only
trace is its `Warning, unable to proceed after N: failed spawn events` line.
Async searches with more workers than nlive hit it after the prior until round
337 raised `nfail` to nlive + workers (`polychord_nfail` in `common.py`; round
339 gave WSClean searches the same fix, as `--mpi-procs` above `--nlive` cut
them short too); a failure storm can still hit it. `run_with_retries` now looks for that line in the attempt's
output and writes `WARNING: PolyChord stopped early ...` to `run.log` and
stderr. It does not retry: the same guard would fire again.

## A run that hangs instead of dying

`run_with_retries` can only act on a run that *exits*. PolyChord calls the
likelihood from Fortran, so a single rank that stops answering leaves every other
rank blocked in a collective: every core busy, nothing landing, no exit status.
The in-worker timeouts only cover a worker that was *asked* for a reply.

`_ns_stall_watchdog` in `scripts/lib/progress-bar.sh` is the backstop. After
`--stall-timeout` seconds with no evaluation finishing it writes the reason into
`run.log` and kills the run, turning the hang into the crash `run_with_retries`
already handles. It runs with or without a terminal, for searches started under
`nohup`.

The kill is by command line rather than by the pid the run script holds: that
pid is `apptainer exec`, and the ranks are children of `mpirun`. `ns_run_process_pattern` builds the pattern, anchored on the
run's own `--output-dir` so another search on the host is untouched.
`ns_kill_run_ranks` spares `srun`, whose command line matches too: on a
multi-node search it is what ends the other nodes' ranks once it sees one
die (`--kill-on-bad-exit`), and an `srun` killed with them leaves those
ranks running (csd3-speed.md, round 322).

**The default is 7200s, deliberately far above anything legitimate.**
`IMAGING_REPLY_TIMEOUT` already lets a single evaluation take an hour, so
anything shorter would kill runs that machinery is still working on. Against
that, the widest gap measured over 6.3 hours of a live 16-rank R2D2 search was
23.5s. `--stall-timeout 0` disables it. The timeout is recorded in `run.env`,
so `./ri resume` replays it instead of reverting to the default, and it is what
lets `./ri health` say when a stalled run is due to be killed.

A restart adopts what the previous attempt evaluated **whether or not PolyChord
left a checkpoint**. Otherwise a restart before the first checkpoint would begin
at eval id 1 on top of the previous attempt's directories, which
`simulate_measurement_set` creates with `exist_ok=False`: one rank dies on
`FileExistsError` and the rest wait forever. Re-sampling from scratch costs
nothing: the same seed redraws the same prior points and the adopted cache
answers them without imaging. In an async run that holds only for the prior phase,
but PolyChord's first checkpoint lands within a few dozen evaluations of its end
(docs/csd3-speed.md, round 246).

The same hang is closed at its source too: the likelihood aborts the whole job
(`MPI_Abort`) on **any** unexpected exception, not only `WorkerDied`.

Outside the likelihood, `abort_on_exception()` wraps each rank's `main()`: any
exception, or a `SystemExit` with a non-zero code, aborts the job. A rank that
exits alone leaves the rest in `MPI_Finalize` or the next collective, which once
held 8 nodes for 16 minutes until the job's timeout (docs/csd3-speed.md, round
348).

## A worker that died while nobody was talking to it

A worker can also die *between* requests, and that is the common case: the biggest
resident process on this host is always an imager worker, an idle R2D2 one still
holds ~3.4GB, and the OOM killer takes it while its rank waits in a collective.
The next request is then written to a broken pipe, and a `BrokenPipeError` raised
inside a likelihood called from Fortran aborts the whole job.

`worker_send` in `common.py` is the counterpart to `worker_reply`: it reports a
failed write as "this worker is gone" instead of raising, and all three request
paths drop the worker and retry. A real search whose workers were killed at 10
evaluations finished with no restart.

## A rank that died mid-request

The pools outlive the ranks, and a rank SIGKILLed while its worker was
simulating leaves that worker still answering. The retry's rank connects to the
same FIFO pair and would read that reply as its own: an evaluation scored from a
`simulation.json` that was never written. So `sidecar_reset_workers`
(`scripts/lib/start-sidecars.sh`), called by `run_with_retries` before each
retry, kills every worker the pools' pid files name - with its children, the
meqserver a simulate worker drives - and the pools' loops start fresh ones on
empty pipes. The line saying how many it killed is teed into `run.log`.

## A worker pool that went away

When the whole *pool* is killed (its process group, which is what an OOM kill of
the pool's shell or a node reboot looks like) there is nowhere to start a
replacement worker, so the run dies as `WORKER_DIED`, and a retry needs the pool
started again first.

`sidecar_launch` in `scripts/lib/start-sidecars.sh` keeps each pool's own
`apptainer exec` command, and `sidecar_restore` - called before each retry -
starts any pool whose process group is gone again. Only missing pools are
touched, so an ordinary restart costs one `kill -0` each, and the line naming a
pool it had to start again is teed into `run.log`. Re-launching is safe because
the pools hold no run state.

A *reconnecting* rank gives up once `<rank>.pid` has named a dead process,
unreplaced, for `NS_POOL_GONE_SECONDS` (30s), rather than waiting the full
`NS_POOL_CONNECT_SECONDS` (300s, sized for 112 ranks warming up at once): a live
pool's loop rewrites the file the moment it spawns a worker. `sidecar_restore`
must not run on the left of a pipe, or the pool it starts never reaches the
launcher's `SIDECAR_PIDS` and outlives the run (round 101 of
`docs/csd3-speed.md`).

## Finding and resuming a run that stopped

A run writes `summary.json` only once PolyChord returns, so a run directory
without one stopped early. `./ri runs` is the list:

```console
$ ./ri runs
RUN                        ALGORITHM  STATUS      EVALS  STARTED
r2d2-vlaa-20260828T2054Z   r2d2       running      6882  today 21:54 (2h ago)
r2d2-vlaa-20260827T1015Z   r2d2       resumable     659  yesterday 11:15 (1d ago)
wsclean-vlaa-20260827T09Z  wsclean    complete     1706  yesterday 10:04 (1d ago)
r2d2-vlaa-20260827T0932Z   r2d2       incomplete      0  yesterday 09:32 (1d ago)

1 run still going. Check on it with:
  ./ri health r2d2-vlaa-20260828T2054Z

2 runs stopped before finishing.
Continue where it left off, keeping every evaluation already done:
  ./ri resume r2d2-vlaa-20260827T1015Z
No checkpoint, so the sampler starts over, reusing the evaluations already scored:
  ./ri resume r2d2-vlaa-20260827T0932Z
```

`STATUS` is `complete` when a whole `summary.json` is there, `running` when a
process is driving it, `resumable` when neither but a `.resume` file is, and
`incomplete` when the run stopped before checkpointing anything.
`./ri runs --incomplete` lists only the ones needing attention; `--json` is the
machine-readable form.

`STARTED` is that run's own UTC name read back as local time and an age, newest
first whichever imager it belongs to.

`EVALS` counts evaluations that were *scored*, the same number `./ri health`
calls `progress`. A directory with no `metrics.json` holds nothing and
`adopt_completed_evaluations` deletes it on resume.

`./ri resume <run>` continues it in place, with no flags: each run records what
it was started with in `run.env`, so a resume cannot silently become a
different search.

It **builds the images first**, exactly as `./ri search` does: a run executes the
code baked into them, and a resume is most often typed after a fix went into the
working tree. The builds cost ~0.05s each when nothing changed, and go in front of
the rank clamp so it reads the memory left after them. `--no-build` skips them,
for a working tree that has moved on and must not reach a run already in flight.

The one setting a resume does not replay verbatim is the rank count, for the
same reason a restart re-sizes:

```console
$ ./ri resume wsclean-vlaa-20260828T0221Z
NOTE: wsclean ranks 3 -> 1 (4400MB available, 0MB reserved by other runs, 200MB per rank)
Resuming wsclean-vlaa-20260828T0221Z (wsclean, 31 evaluations already done, 1 rank)
```

`--mpi-procs` on `./ri search` is still obeyed as typed and only warned about.

A live run is indistinguishable on disk from one that stopped, so liveness is
read from the process table, and `./ri resume` refuses a live one:

```console
$ ./ri resume r2d2-vlaa-20260828T2054Z
FATAL: r2d2-vlaa-20260828T2054Z is still running, so there is nothing to resume.
       A second job over the same checkpoint would corrupt both.
       Watch it instead:  ./ri health r2d2-vlaa-20260828T2054Z
```

The refusal lives in `./ri resume` rather than in each place that suggests one,
because the HTML report is a snapshot and can still offer it.

This covers every way a long run stops - the memory guard giving up, a Ctrl-C,
a reboot - not only the ones above. A fresh run has no resume file and starts
clean, so leaving checkpointing on costs nothing.

## `./ri self-check self-heal`

The end-to-end check of all of the above, and part of `./ri self-check`. It
starts a real WSClean search on a throwaway directory and breaks it six times,
in the six ways that recover through different machinery:

| Break | What has to happen |
|---|---|
| `SIGKILL` after 8 evaluations (fewer than `--nlive`, so before any checkpoint) | Restarts itself, records the kill, keeps the evaluations, writes `summary.json`, and `./ri health` says nothing on its headline |
| `SIGSTOP` on one rank | Only the stall watchdog can notice; run with `--stall-timeout 20` and a 2s poll so it costs a minute rather than two hours |
| `SIGKILL` on a search started with `--retries 0` | Does *not* recover on its own: `./ri health` must headline it `STOPPED` and name `./ri resume <run>`, and that command - taken from the report and typed verbatim - must continue the search rather than begin one, skipping a garbled `records.jsonl` line and truncating a torn last one first |
| `SIGKILL` on every worker in the pool | Costs nothing: absorbed inside the evaluation, so `restarts.log` is never written |
| `SIGKILL` on the pool's whole process group | Costs a restart: the run dies and `sidecar_restore` is what lets the retry fix it |
| A truncated `chains/*.resume`, then a truncated `summary.json`, on the finished run | `./ri resume` finishes both, keeps the torn checkpoint as `*.resume.unreadable`, and leaves the evaluation count unchanged - nothing imaged twice |

~5 minutes and ~0.6GB, so it is safe to run beside another search.

Fixtures cannot stand in for it: every bug found in this machinery so far passed
the fixtures and failed a real kill.
