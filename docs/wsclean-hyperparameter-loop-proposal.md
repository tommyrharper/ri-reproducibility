# Proposal: tune WSClean's hyperparameters inside each evaluation

Goal: compare R2D2 with WSClean at WSClean's best hyperparameters, at every
point the search visits. Nothing here is implemented; it is a plan.

## Verdict

1. Score both imagers at a common resolution first (section 2). Under today's
   scoring a tuner is degenerate.
2. Then run a short fixed list of WSClean configurations on each evaluation's
   Measurement Set and give PolyChord the best score (section 3).
3. No adaptive optimiser. Four configurations already reach 97% of what a
   41-configuration grid reaches, and a fixed list keeps the likelihood
   deterministic.

## 1. Probe behind the numbers

262 evaluations of the current nine-dimension space (32 px, `--nlive 240`,
so nearly all prior samples), Measurement Sets kept, each re-imaged with 41 configurations: weighting
(natural, Briggs 0.5, 0, -0.5, uniform) x deconvolution (`-auto-threshold`
3 / 1 / 0.5, `-auto-mask` 3 or 1.5 with threshold 0.5, `-gain 0.2`,
`-mgain 0.6`, `-multiscale`), plus the R2D2 paper's recipe (Briggs 0,
multiscale, 2,000,000 iterations, threshold 0.5, mask 1.5, padding 2). 11,004
runs, all exit 0, scored with `compute_image_metrics`. The replayed baseline
reproduces the search's own objective exactly.

Limits: prior samples, not the high-badness tail a search ends in; one seed;
32 px; picking the best of 41 noisy scores is itself optimistic.

## 2. The scored product has to change first

| Score | What decides it | Best of 41 / baseline (median) |
| --- | --- | --- |
| Restored image vs one-pixel truth (WSClean today) | Restoring-beam area | 0.56 |
| Model image vs one-pixel truth (R2D2 today) | Source's sub-pixel offset | 0.96 |
| Model image at a common 3 px beam vs truth at the true position | Imaging quality | 0.68 |

- **Restored image.** Uniform weighting wins at 254 of the 262 points (the
  paper's recipe at the other 8), by a near-constant factor (0.46 to 0.59).
  Deconvolution settings move the score under 3%. `-beam-size` of one pixel alone gives 0.2. A tuner here
  learns "smallest beam" and the comparison with R2D2's model image stays
  unlike-for-like.
- **Model image vs one-pixel truth.** Rank correlation with the source's
  distance from the nearest pixel centre is 0.87: with `source_l_pixels` and
  `source_m_pixels` sampled continuously, a perfect image of a half-pixel
  source cannot score well. This applies to R2D2's score too (expected, not
  measured here).
- **Common beam.** Model image convolved with a fixed Gaussian (FWHM
  `2 * super_resolution` = 3 px), truth an analytic Gaussian of the source flux
  at its exact position, RMS of the difference. Hyperparameters now matter:
  best of 41 is 0.68 of baseline at the median and 0.13 at the 5th percentile,
  and the ten worst points before and after tuning share none. So tuning
  changes the failure map, which is the reason to do it.

Proposal: add this as a new metric, `common_beam_rms_jy`, computed for both
imagers. Existing metrics and archived runs are untouched; the
paper-reproduction baseline (`total_rms_jy`) stays available.

Open point: the residual is left out, so flux WSClean has not cleaned counts
against it. That is the same rule R2D2 is held to.

## 3. Architecture

```
PolyChord theta -> simulate once -> sim.ms
                     -> candidate 0 (today's fixed configuration) -> score
                     -> candidate 1 ... K-1                       -> score
                   objective = best score among candidates that ran
```

- **Objective.** `min` over candidates of the badness, inside
  `evaluate()` in `polychord_wsclean.py`. Hyperparameters are not PolyChord
  dimensions: PolyChord maximises badness and would find the worst ones.
- **Candidates.** An ordered `[[wsclean_candidate]]` list in `defaults.toml`
  (name plus weighting, threshold, mask, mgain, gain, multiscale), recorded in
  `summary.json` and hashed into the run identity so a resume never mixes
  lists. Same list, order and seed give the same likelihood; ties go to the
  lowest index.
- **Execution.** Sequential within the rank, through the existing zygote, each
  into its own `wsclean/<name>/`. One simulate serves all K.
- **Record.** `metrics.json` keeps top-level `metrics` as the winner's, so
  every reader works unchanged, and adds `candidates` (name, argv, metrics,
  seconds, exit code) and `best_candidate`. Candidate 0 is today's
  configuration, so each run also yields the untuned map with no second
  search.
- **Failures.** A candidate that exits non-zero or returns a non-finite image
  is recorded and skipped. All failed scores `FAILURE_OBJECTIVE`. A dead
  worker still raises `WorkerDied`. This matters: the paper's recipe diverged
  (scores up to 1e13) at 12 or more of 262 points.
- **Switch.** `./ri search wsclean --tune`, off by default until the first
  tuned run has been checked, then on.

### Candidate list

Chosen by greedy forward selection on the probe (minimise mean best-of-K under
the common-beam metric):

| K | Added | Share of the 41-grid gain |
| --- | --- | --- |
| 1 | Briggs 0, threshold 0.5, mgain 0.6 | 0.89 |
| 2 | Briggs -0.5, mask 1.5, threshold 0.5 | 0.93 |
| 3 | Briggs 0.5, multiscale | 0.96 |
| 4 | Briggs 0.5, threshold 0.5, mgain 0.6 | 0.97 |
| 5 | Briggs 0.5, mask 3, threshold 0.5 | 0.98 |

Start with today's configuration plus these five (K = 6). 36 different
configurations win somewhere, so no single setting replaces the loop, but the
gain saturates fast. After the first tuned run, read the win counts in the
tail and prune or extend; re-run the probe when the parameter space changes.

### Cost

Measured at 12 ranks: simulate 1.26 s, WSClean 0.17 s per evaluation. Deeper
candidates cost 1.2 to 2.2 times the baseline run in the replay. Scaled from
that, K = 6 is about 2.8 s against 1.43 s today: a search roughly twice as
long. All 41 would be about 11 s, comparable to one R2D2 evaluation (7.3 s imaging at 128 px, and R2D2 is
capped at 8 ranks). Time does not limit K; saturation does.

Not proposed until measured need: `-reuse-psf` / `-reuse-dirty` to share
gridding within a weighting, and a one-dimensional refinement on any knob that
later shows a sharp per-point optimum.

## 4. What the result means

The best candidate is picked using the ground truth, which an observer does
not have. The tuned score is therefore an upper bound on WSClean over the
list: strong evidence where R2D2 still loses to it, conservative where R2D2
wins.

## 5. Order of work

1. `common_beam_rms_jy` in `compute_image_metrics`, both imagers, with a
   self-check on a synthetic sub-pixel source.
2. Candidate list, the loop, the record and a self-check (best is picked, a
   failed candidate is skipped, all failed scores `FAILURE_OBJECTIVE`).
3. Report and plot: winning candidate and candidate-0 score per evaluation;
   candidate list editable on the LifeOS page.
