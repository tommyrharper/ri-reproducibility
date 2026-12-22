# Tuning WSClean at every evaluation

So that R2D2 is compared with WSClean at its best settings, not at one fixed
set, a WSClean search can tune WSClean inside each evaluation. Off by default.

## The switch

| Flag | `defaults.toml` | Meaning | Default |
|---|---|---|---|
| `--tune` / `--no-tune` | `NS_WSCLEAN_TUNE` | Tune WSClean at every evaluation | `0` |
| `--tune-budget` | `NS_WSCLEAN_TUNE_BUDGET` | Most WSClean runs per evaluation | `24` |

Off, an evaluation is what it always was: same WSClean command, same record.
A run records the switch in its `run.env` only when on, so `./ri resume` never
tunes a run that started untuned, whatever `defaults.toml` says by then.

Use it with `--metric common_beam_rms_jy` (the launch warns otherwise), and
run the R2D2 search it is compared with on the same metric.

## Why the metric has to change

`total_rms_jy` compares the restored image with a one-pixel truth, so a
narrower restoring beam scores better whatever the deconvolution did: over 262
points and 42 settings, uniform weighting won 254 times. A tuner on that metric
only learns to narrow the beam.

`common_beam_rms_jy` takes the model image (WSClean's `recon-model.fits`;
R2D2's output is already one), convolves it with a Gaussian of
`COMMON_BEAM_FWHM_PIXELS` (3 pixels, the array's nominal beam), and takes the
RMS against the true sources drawn with the same Gaussian at their exact
sub-pixel positions. Both imagers, and every WSClean setting, are judged at one
resolution. Every record carries it, tuned or not.

## The loop

One simulation, then on that Measurement Set (`tune_settings()` in
`polychord_wsclean.py`):

1. The untuned settings, then each `[[wsclean_tune_start]]` entry in
   `defaults.toml`.
2. From the best of those, a compass search: one knob at a time, each way,
   keeping any improvement, halving the steps after a sweep with none. Knobs:
   Briggs robustness, `-auto-threshold`, `-mgain`, `-gain`, `-auto-mask`, and
   `-multiscale` on or off (`TUNE_KNOBS`).
3. Stop at the budget, or after three refinements find nothing.

The lowest objective goes to PolyChord, so the search maximises WSClean's
best, not its untuned, result. The settings never become search dimensions.
A run that fails is skipped; the evaluation fails only if every run does.

There is no randomness, because PolyChord needs the likelihood to be a
function of the point: two searches over the same 238 points produced
identical per-run scores at all of them.

A tuned record keeps the winner's image, logs and command where an untuned
record keeps its only ones, and adds `tuning.settings` (the winner) and
`tuning.objectives` (every run's score in order, `null` for a failed run).
Timings are sums over the runs. `summary.json` gains `wsclean_tuning`.

## What it buys and costs

Measured on this branch's default space (32 pixels, 20 ranks, 238 points,
budget 48, then 24):

| Runs so far | Median score / untuned | Share of the 48-run gain |
|---|---|---|
| 1 (untuned) | 1.00 | 0% |
| 2 | 0.274 | 82% |
| 6 (all starts) | 0.247 | 93% |
| 12 | 0.241 | 96% |
| 24 | 0.230 | 98.5% |
| 48 | 0.229 | 100% |

Tuning cuts the median `common_beam_rms_jy` 4.3-fold (0.0073 to 0.0017) and the
worst point 7-fold (0.080 to 0.011, at budget 24). The start list takes most of it; the local search wins at
231 of 238 points but adds only the last 7%. Past 24 runs there is 1.5% left,
which is why the budget is 24.

Cost: a tuned WSClean run takes ~0.25 s (deeper cleaning than the untuned
0.09 s), so 24 runs add ~6 s to an evaluation. The 238-point probe ran at 7.3
evaluations/s untuned, 1.7 at budget 24 and 0.8 at 48.

To re-measure after changing the space, run a short search with a large
budget and read `tuning.objectives` from its `summary.json`.

## Sharp edges

- `[[wsclean_tune_start]]` is read at each start and resume, and is not
  recorded per run beyond `summary.json`: do not edit it while a tuned run is
  unfinished.
- The start list was chosen greedily on an older single-source probe; the
  table above is its check on the current space.
- About 0.5% of tuned WSClean runs fail and are skipped. Their logs are not
  kept.
- `defaults.toml` feeds the `meqtrees` image hash, so editing the switch
  there needs the SIF rebuilt or pushed like any other edit to that file;
  `--tune` does not.
