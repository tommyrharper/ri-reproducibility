#!/usr/bin/env python3
"""Cheap PolyChord search over WSClean failure-prone point-source runs."""

from __future__ import annotations

import argparse
import json
import math
import os
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from common import (
    polychord_nfail,
    DEFAULT_SUPER_RESOLUTION,
    DEFAULT_WSCLEAN_AUTO_THRESHOLD,
    DEFAULT_WSCLEAN_MGAIN,
    DEFAULT_WSCLEAN_NITER,
    FAILURE_OBJECTIVE,
    OOM_KILLED,
    WORKER_DIED,
    WorkerDied,
    ZYGOTE_COMMAND,
    abort_on_exception,
    abort_run,
    adopt_completed_evaluations,
    clean_convergence_from,
    cube_like_from_theta,
    cube_to_params,
    evidence_record,
    PolyChordFinish,
    chains_base_dir,
    start_chains_mirror,
    finished_run_records,
    pack_finished_run,
    encode_finished_records,
    start_record_packer,
    stop_record_packer,
    post_run_line,
    post_run_phase,
    gathered_window_fit_stats,
    compute_image_metrics,
    extra_sources,
    image_dim,
    image_pixel_size_arcsec,
    is_infrastructure_failure,
    load_evaluations_from_dir,
    load_parameter_space,
    mark_evaluation_start,
    mpi_rank,
    params_key,
    pin_rank_cpu,
    prewarm,
    prune_run_artefacts,
    salvage_evaluation_logs,
    prior_vector,
    resolve_metric,
    self_check_fits_reader,
    self_check_image_pixel_size,
    self_check_lazy_numpy,
    self_check_metric_resolution,
    self_check_chains_mirror,
    self_check_polychord_finish,
    self_check_parameter_space,
    self_check_parameter_toggle,
    self_check_evidence_record,
    self_check_profiling,
    self_check_resume_adoption,
    self_check_source_offset,
    self_check_spectral_window,
    self_check_worker_pool_connect,
    self_check_cpu_pinning,
    self_check_abort_on_exception,
    self_check_worker_timeout,
    sidecar_command,
    zygote_run,
    zygote_worker,
    simulate_measurement_set,
    simulate_worker,
    rescore_evaluations,
    stable_seed,
    summarize_profiling,
    window_fit_summary_line,
    write_evaluation_record,
    write_json_atomic,
    write_polychord_paramnames,
    write_records_in_background,
)


# WSClean's settings as this search runs it untuned. `robust` None is natural
# weighting; `auto_mask` 0 is no mask.
BASELINE_SETTINGS: dict[str, Any] = {
    "robust": None,
    "auto_threshold": DEFAULT_WSCLEAN_AUTO_THRESHOLD,
    "mgain": DEFAULT_WSCLEAN_MGAIN,
    "gain": 0.1,
    "auto_mask": 0.0,
    "multiscale": False,
}
# The knobs the tuning loop moves: (low, high, first step, multiplicative).
TUNE_KNOBS: dict[str, tuple[float, float, float, bool]] = {
    "robust": (-2.0, 2.0, 0.5, False),
    "auto_threshold": (0.1, 10.0, 2.0, True),
    "mgain": (0.3, 0.95, 0.1, False),
    "gain": (0.02, 0.4, 2.0, True),
    "auto_mask": (1.0, 10.0, 1.5, False),
}
# Sweeps that may fail to improve, each halving the steps, before it stops.
TUNE_REFINEMENTS = 3


def tune_enabled() -> bool:
    return os.environ.get("NS_WSCLEAN_TUNE", "0") not in ("", "0")


def tune_budget() -> int:
    return int(os.environ.get("NS_WSCLEAN_TUNE_BUDGET") or 24)


def tune_starts() -> list[dict[str, Any]]:
    """The baseline, then defaults.toml's `[[wsclean_tune_start]]` over it."""
    from common import load_defaults

    starts = [BASELINE_SETTINGS]
    for entry in load_defaults().get("wsclean_tune_start", []):
        unknown = set(entry) - set(BASELINE_SETTINGS)
        if unknown:
            raise SystemExit(f"FATAL: [[wsclean_tune_start]] has unknown keys {sorted(unknown)}")
        starts.append({**BASELINE_SETTINGS, **entry})
    return starts


def wsclean_settings_args(settings: dict[str, Any]) -> list[str]:
    """The baseline renders as the argv every untuned run has used."""
    return [
        "-mgain", f"{settings['mgain']:g}",
        "-auto-threshold", f"{settings['auto_threshold']:.6f}",
        *(["-weight", "natural"] if settings["robust"] is None
          else ["-weight", "briggs", f"{settings['robust']:g}"]),
        *([] if settings["gain"] == BASELINE_SETTINGS["gain"] else ["-gain", f"{settings['gain']:g}"]),
        *(["-auto-mask", f"{settings['auto_mask']:g}"] if settings["auto_mask"] else []),
        *(["-multiscale"] if settings["multiscale"] else []),
    ]


def _moved(settings: dict[str, Any], knob: str, direction: int, step: float) -> dict[str, Any] | None:
    """`settings` one step along `knob`, or None where there is nowhere to go."""
    if knob == "multiscale":
        return {**settings, knob: not settings[knob]} if direction > 0 else None
    low, high, _, multiplicative = TUNE_KNOBS[knob]
    value = settings[knob]
    if knob == "robust" and value is None:
        if direction > 0:
            return None
        value = high  # natural sits just past the top of the Briggs range
    if knob == "auto_mask" and not value:
        # Off: the only move is on, at WSClean's customary 3 sigma.
        return {**settings, knob: 3.0} if direction > 0 else None
    moved = value * step ** direction if multiplicative else value + direction * step
    if knob == "auto_mask" and moved < max(low, settings["auto_threshold"]):
        moved = 0.0  # a mask below the stopping threshold masks nothing
    else:
        moved = min(high, max(low, moved))
    moved = float(f"{moved:.4g}")
    return None if moved == settings[knob] else {**settings, knob: moved}


def tune_settings(
    score: Callable[[dict[str, Any]], float | None],
    starts: list[dict[str, Any]],
    budget: int,
) -> list[tuple[dict[str, Any], float | None]]:
    """Minimise `score` in at most `budget` calls; every call made, in order.

    The starts, then a compass search from the best of them: one knob at a
    time, each way, keeping any improvement, and halving the steps after a
    sweep that found none. No randomness: PolyChord needs the likelihood to be
    a function of the point, so the same point must tune the same way.
    `score` returns None for settings that failed.
    """
    trace: list[tuple[dict[str, Any], float | None]] = []
    seen: set[str] = set()
    best: dict[str, Any] | None = None
    best_value = float("inf")

    def attempt(settings: dict[str, Any]) -> bool:
        nonlocal best, best_value
        key = json.dumps(settings, sort_keys=True)
        if key in seen or len(trace) >= budget:
            return False
        seen.add(key)
        value = score(settings)
        trace.append((settings, value))
        if value is None or value >= best_value:
            return False
        best, best_value = settings, value
        return True

    for start in starts:
        attempt(start)
    steps = {knob: spec[2] for knob, spec in TUNE_KNOBS.items()}
    refinements = 0
    while best is not None and len(trace) < budget and refinements <= TUNE_REFINEMENTS:
        improved = False
        for knob in ("multiscale", *TUNE_KNOBS):
            for direction in (1, -1):
                candidate = _moved(best, knob, direction, steps.get(knob, 0.0))
                if candidate is not None and attempt(candidate):
                    improved = True
                    break
        if not improved:
            steps = {knob: math.sqrt(step) if TUNE_KNOBS[knob][3] else step / 2
                     for knob, step in steps.items()}
            refinements += 1
    return trace


def self_check_tuning() -> None:
    assert wsclean_settings_args(BASELINE_SETTINGS) == [
        "-mgain", f"{DEFAULT_WSCLEAN_MGAIN:g}", "-auto-threshold", "3.000000", "-weight", "natural"]
    target = {"robust": 0.25, "auto_threshold": 0.7, "mgain": 0.65, "gain": 0.1, "auto_mask": 0.0}
    calls: list[dict[str, Any]] = []

    def bowl(settings: dict[str, Any]) -> float | None:
        calls.append(settings)
        if settings["multiscale"]:
            return None  # a failed run is skipped, never the winner
        robust = 2.0 if settings["robust"] is None else settings["robust"]
        return sum((value - target[knob]) ** 2
                   for knob, value in {**settings, "robust": robust}.items() if knob in target)

    starts = [BASELINE_SETTINGS, {**BASELINE_SETTINGS, "robust": 0.0, "auto_threshold": 0.5}]
    trace = tune_settings(bowl, starts, 40)
    assert [settings for settings, _ in trace[:2]] == starts, trace[:2]
    assert len(trace) == len(calls) <= 40, len(trace)
    assert len({json.dumps(settings, sort_keys=True) for settings in calls}) == len(calls), "a setting ran twice"
    scores = [value for _, value in trace if value is not None]
    assert min(scores) < 0.2 * min(scores[:2]), (min(scores), scores[:2])
    assert tune_settings(bowl, starts, 40) == trace, "tuning must be deterministic"
    assert len(tune_settings(bowl, starts, 5)) == 5
    assert tune_settings(lambda settings: None, starts, 9) == [(start, None) for start in starts]
    # A mask may not sit below the threshold it is meant to clean down to.
    masked = {**BASELINE_SETTINGS, "auto_mask": 3.0}
    assert _moved(masked, "auto_mask", -1, 1.5)["auto_mask"] == 0.0
    assert _moved(BASELINE_SETTINGS, "robust", 1, 0.5) is None
    assert _moved(BASELINE_SETTINGS, "robust", -1, 0.5)["robust"] == 1.5


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--meqtrees-image", default=os.environ.get("MEQTREES_IMAGE", "ri-reproducibility/meqtrees:kern-10"))
    parser.add_argument("--wsclean-image", default=os.environ.get("WSCLEAN_IMAGE", "ri-reproducibility/wsclean:v3.7"))
    parser.add_argument("--nlive", type=int, default=8)
    parser.add_argument("--num-repeats", type=int, default=2)
    parser.add_argument("--max-ndead", type=int, default=12)
    parser.add_argument("--seed", type=int, default=41)
    parser.add_argument("--metric", default="total_rms_jy", help="Objective metric: badness, a raw metric name, or an expression over metric names")
    parser.add_argument("--platform", default=os.environ.get("DOCKER_DEFAULT_PLATFORM", "linux/arm64"))
    return parser.parse_args()


def evaluate(
    params: dict[str, Any],
    args: argparse.Namespace,
    eval_dir: Path,
    eval_id: int,
    objective_from_metrics: Callable[[dict[str, float]], float],
) -> dict[str, Any]:
    # Lets the profiler separate PolyChord time from idle time.
    mark_evaluation_start()
    sim_start = time.perf_counter()
    ms_path, sim_cmd, sim_error = simulate_measurement_set(params, eval_dir, args.meqtrees_image, args.platform)
    simulate_seconds = time.perf_counter() - sim_start
    # Dead worker is a host failure, never scored.
    if sim_error is not None and sim_error.returncode == WORKER_DIED:
        raise WorkerDied(f"simulate worker died on evaluation {eval_id} ({eval_dir})")
    if sim_error is not None:
        return write_evaluation_record(eval_dir, {
            "eval_id": eval_id,
            "params": params,
            "objective": FAILURE_OBJECTIVE,
            "error": f"simulation failed with exit {sim_error.returncode}",
            "paths": {"eval_dir": str(eval_dir)},
            "commands": {"simulate": sim_cmd},
            "timing": {"simulate_seconds": simulate_seconds},
        })

    # R2D2 sizes its pixels from the data; WSClean has to be told. Reading the
    # figure the simulator recorded keeps the two imaging the same sky - see
    # image_pixel_size_arcsec() in common.py.
    # Everything below is written beside the MS: tmpfs scratch when the run
    # has one, which publish_evaluation_scratch() empties at scoring.
    work_dir = ms_path.parent
    simulation = json.loads((work_dir / "simulation.json").read_text())
    if "max_proj_baseline_lambda" not in simulation["observation"]:
        raise SystemExit(
            "FATAL: simulation.json has no observation.max_proj_baseline_lambda - "
            "rebuild the meqtrees image (scripts/build.sh meqtrees), it bakes in a stale simulator"
        )
    scale_arcsec = image_pixel_size_arcsec(simulation["observation"]["max_proj_baseline_lambda"])

    wsclean_dir = work_dir / "wsclean"
    wsclean_dir.mkdir()
    wsclean_stdout = work_dir / "wsclean.stdout.log"
    wsclean_stderr = work_dir / "wsclean.stderr.log"
    image_path = wsclean_dir / "recon-image.fits"
    dirty_path = wsclean_dir / "recon-dirty.fits"
    residual_dirty_path = wsclean_dir / "recon-residual.fits"
    want_sigma_res = "sigma_res" in getattr(args, "metric", "")
    tune = tune_enabled()
    timing = {"simulate_seconds": simulate_seconds, "image_container_seconds": 0.0,
              "image_binary_seconds": 0.0}
    # One entry per WSClean run. A tuned run writes `try-*` and is renamed to
    # `recon-*` only if it is the best so far, so the paths below hold the winner.
    best: dict[str, Any] = {}
    first: dict[str, Any] = {}

    def image_once(settings: dict[str, Any]) -> float | None:
        name = "try" if tune else "recon"
        stdout = work_dir / "wsclean.try.stdout.log" if tune else wsclean_stdout
        stderr = work_dir / "wsclean.try.stderr.log" if tune else wsclean_stderr
        cmd = [
            *sidecar_command(args.wsclean_image),
            "-name",
            str(wsclean_dir / name),
            "-temp-dir",
            str(wsclean_dir),
            "-size",
            str(image_dim()),
            str(image_dim()),
            "-scale",
            f"{scale_arcsec:.6g}asec",
            "-niter",
            str(DEFAULT_WSCLEAN_NITER),
            *wsclean_settings_args(settings),
            "-pol",
            "I",
            "-j",
            "1",
            "-no-update-model-required",
            *([] if want_sigma_res else ["-no-dirty"]),
            # Avoids WSClean's unused CORRECTED_DATA probe; see the cost-model doc.
            "-data-column",
            "DATA",
            # Timestamps make wsclean.stdout.log usable by `./ri profile --phases`.
            *(["-log-time", str(ms_path)]
              if os.environ.get("NS_WSCLEAN_LOG_TIME", "1") != "0" else []),
        ]
        # zygote wait4() supplies exact child wall time and peak RSS.
        run_result = zygote_run(args.wsclean_image, args.platform, work_dir, cmd, stdout, stderr)
        timing["image_container_seconds"] += run_result.wall_seconds
        timing["image_binary_seconds"] += run_result.binary_seconds
        if is_infrastructure_failure(run_result.returncode):
            killed = " was killed by the OOM killer" if run_result.returncode == OOM_KILLED else " died"
            raise WorkerDied(f"wsclean {ZYGOTE_COMMAND}{killed} on evaluation {eval_id} ({eval_dir})")
        attempt: dict[str, Any] = {"run_result": run_result, "cmd": cmd, "settings": settings}
        first.setdefault("attempt", attempt)
        if run_result.returncode != 0:
            attempt["error"] = f"wsclean failed with exit {run_result.returncode}"
            return None
        metrics_start = time.perf_counter()
        try:
            metrics = compute_image_metrics(
                wsclean_dir / f"{name}-image.fits",
                params["source_flux_jy"],
                run_result.wall_seconds,
                run_result.peak_memory_bytes,
                dirty_path=wsclean_dir / f"{name}-dirty.fits" if want_sigma_res else None,
                residual_dirty_path=wsclean_dir / f"{name}-residual.fits" if want_sigma_res else None,
                source_l_arcsec=params["source_l_arcsec"],
                source_m_arcsec=params["source_m_arcsec"],
                extra_sources=extra_sources(params),
                model_path=wsclean_dir / f"{name}-model.fits",
            )
            objective = objective_from_metrics(metrics)
            # Read now: retention later deletes most logs.
            metrics.update(clean_convergence_from(stdout))
        except Exception as exc:
            attempt["error"] = f"metric computation failed: {exc}"
            attempt["metric_failed"] = True
            return None
        finally:
            timing["metrics_seconds"] = timing.get("metrics_seconds", 0.0) + time.perf_counter() - metrics_start
        if not best or objective < best["objective"]:
            best.update(attempt, metrics=metrics, objective=objective)
            if tune:
                for made in wsclean_dir.glob("try-*"):
                    made.replace(wsclean_dir / made.name.replace("try-", "recon-", 1))
                stdout.replace(wsclean_stdout)
                stderr.replace(wsclean_stderr)
        return objective

    if tune:
        objectives = [None if value is None else float(f"{value:.6g}")
                      for _, value in tune_settings(image_once, tune_starts(), tune_budget())]
        for leftover in (*wsclean_dir.glob("try-*"), *work_dir.glob("wsclean.try.*")):
            leftover.unlink()
    else:
        image_once(BASELINE_SETTINGS)

    if not best:
        failed = first["attempt"]
        run_result = failed["run_result"]
        record = {
            "eval_id": eval_id,
            "params": params,
            "objective": FAILURE_OBJECTIVE,
            "error": failed["error"],
            "paths": {"eval_dir": str(eval_dir), "measurement_set": str(ms_path)},
            "timing": timing,
        }
        if failed.get("metric_failed"):
            record["paths"]["image"] = str(image_path)
        else:
            record["wall_seconds"] = run_result.wall_seconds
            record["peak_memory_bytes"] = run_result.peak_memory_bytes
            timing.pop("metrics_seconds", None)
        if tune:
            record["tuning"] = {"objectives": objectives}
        return write_evaluation_record(eval_dir, record)

    record = {
        "eval_id": eval_id,
        "params": params,
        "image_pixel_size_arcsec": scale_arcsec,
        "metrics": best["metrics"],
        "objective": best["objective"],
        "paths": {
            "eval_dir": str(eval_dir),
            "measurement_set": str(ms_path),
            "simulation_metadata": str(work_dir / "simulation.json"),
            "image": str(image_path),
            "dirty": str(dirty_path),
            "residual": str(residual_dirty_path),
        },
        "commands": {
            "simulate": sim_cmd,
            "wsclean": best["cmd"],
        },
        "timing": timing,
    }
    if tune:
        # The winner, and what every run scored in order (null: it failed), so
        # the budget can be judged from the records (docs/wsclean-tuning.md).
        record["tuning"] = {"settings": best["settings"], "objectives": objectives}
    return write_evaluation_record(eval_dir, record)


def self_check_failure_record_persistence() -> None:
    import subprocess
    import tempfile

    original_compute_metrics = globals()["compute_image_metrics"]
    original_zygote_run = globals()["zygote_run"]
    original_simulate = globals()["simulate_measurement_set"]
    original_sidecar_command = globals()["sidecar_command"]

    def failing_simulate(
        params: dict[str, Any],
        eval_dir: Path,
        meqtrees_image: str,
        platform: str,
    ) -> tuple[Path, list[str], subprocess.CalledProcessError]:
        eval_dir.mkdir(parents=True, exist_ok=False)
        return eval_dir / "sim.ms", ["simulate"], subprocess.CalledProcessError(7, ["simulate"])

    try:
        seen_wsclean_argv: list[list[str]] = []
        globals()["sidecar_command"] = lambda image, prefix=None: ["stub-wsclean"]
        globals()["simulate_measurement_set"] = failing_simulate
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = argparse.Namespace(meqtrees_image="meqtrees", platform="linux/arm64")
            record = evaluate({}, args, root / "eval-0001-deadbeef", 1, lambda metrics: 0.0)
            loaded = load_evaluations_from_dir(root)
            assert loaded == [record]
            assert loaded[0]["objective"] == FAILURE_OBJECTIVE
            assert loaded[0]["timing"]["simulate_seconds"] >= 0.0

        def successful_simulate(
            params: dict[str, Any],
            eval_dir: Path,
            meqtrees_image: str,
            platform: str,
        ) -> tuple[Path, list[str], None]:
            eval_dir.mkdir(parents=True, exist_ok=False)
            # evaluate() reads this for the cell size.
            (eval_dir / "simulation.json").write_text(
                json.dumps({"observation": {"max_proj_baseline_lambda": 1.0e5}})
            )
            return eval_dir / "sim.ms", ["simulate"], None

        def successful_wsclean(
            image: str,
            platform: str,
            workdir: Path,
            argv: list[str],
            stdout_path: Path,
            stderr_path: Path,
        ) -> argparse.Namespace:
            seen_wsclean_argv.append(argv)
            return argparse.Namespace(
                returncode=0, wall_seconds=2.0, peak_memory_bytes=4096, binary_seconds=1.5
            )

        def failing_metrics(*args: Any, **kwargs: Any) -> dict[str, float]:
            raise ValueError("bad fits")

        # OOM must raise, not score, or PolyChord maximises towards the host's
        # memory limit. See docs/robustness.md.
        def oom_killed_wsclean(
            image: str,
            platform: str,
            workdir: Path,
            argv: list[str],
            stdout_path: Path,
            stderr_path: Path,
        ) -> argparse.Namespace:
            return argparse.Namespace(
                returncode=OOM_KILLED, wall_seconds=2.0, peak_memory_bytes=0, binary_seconds=1.5
            )

        globals()["simulate_measurement_set"] = successful_simulate
        globals()["zygote_run"] = oom_killed_wsclean
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = argparse.Namespace(meqtrees_image="meqtrees", wsclean_image="wsclean", platform="linux/arm64")
            try:
                evaluate({"source_flux_jy": 1.0}, args, root / "eval-0003-deadbeef", 3, lambda metrics: 0.0)
            except WorkerDied:
                pass
            else:
                raise AssertionError("an OOM-killed wsclean must not be scored")
            assert load_evaluations_from_dir(root) == [], "an OOM kill must leave no record"

        globals()["zygote_run"] = successful_wsclean
        globals()["compute_image_metrics"] = failing_metrics
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            params = {"source_flux_jy": 1.0}
            args = argparse.Namespace(meqtrees_image="meqtrees", wsclean_image="wsclean", platform="linux/arm64")
            record = evaluate(params, args, root / "eval-0002-deadbeef", 2, lambda metrics: 0.0)
            assert "-no-dirty" in seen_wsclean_argv[0]
            loaded = load_evaluations_from_dir(root)
            assert loaded == [record]
            assert loaded[0]["objective"] == FAILURE_OBJECTIVE
            assert loaded[0]["timing"]["metrics_seconds"] >= 0.0

        # Tuned: the record and the files on disk are the best run's, not the last.
        def tuned_wsclean(
            image: str,
            platform: str,
            workdir: Path,
            argv: list[str],
            stdout_path: Path,
            stderr_path: Path,
        ) -> argparse.Namespace:
            seen_wsclean_argv.append(argv)
            weight = argv[argv.index("-weight") + 1:][:2]
            robust = float(weight[1]) if weight[0] == "briggs" else 2.0
            Path(argv[argv.index("-name") + 1] + "-image.fits").write_text(str(robust))
            stdout_path.write_text(str(robust))
            stderr_path.write_text("")
            return argparse.Namespace(
                returncode=1 if "-multiscale" in argv else 0,
                wall_seconds=2.0, peak_memory_bytes=4096, binary_seconds=1.5,
            )

        globals()["zygote_run"] = tuned_wsclean
        globals()["compute_image_metrics"] = (
            lambda image_path, *args, **kwargs: {"score": abs(float(image_path.read_text()) + 1.0)})
        seen_wsclean_argv.clear()
        os.environ["NS_WSCLEAN_TUNE"] = "1"
        os.environ["NS_WSCLEAN_TUNE_BUDGET"] = "30"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                args = argparse.Namespace(meqtrees_image="meqtrees", wsclean_image="wsclean", platform="linux/arm64")
                params = {"source_flux_jy": 1.0, "source_l_arcsec": 0.0, "source_m_arcsec": 0.0, "source_count": 1}
                record = evaluate(params, args, root / "eval-0004-deadbeef", 4,
                                  lambda metrics: metrics["score"])
                objectives = record["tuning"]["objectives"]
                assert len(objectives) == len(seen_wsclean_argv) <= 30, objectives
                assert None in objectives, "the stub fails every multiscale run"
                assert record["objective"] == min(o for o in objectives if o is not None) == 0.0, record
                assert record["tuning"]["settings"]["robust"] == -1.0, record["tuning"]
                assert record["timing"]["image_binary_seconds"] == 1.5 * len(objectives)
                eval_dir = root / "eval-0004-deadbeef"
                assert (eval_dir / "wsclean" / "recon-image.fits").read_text() == "-1.0"
                assert (eval_dir / "wsclean.stdout.log").read_text() == "-1.0"
                assert not [*eval_dir.rglob("try-*"), *eval_dir.glob("wsclean.try.*")]
        finally:
            del os.environ["NS_WSCLEAN_TUNE"], os.environ["NS_WSCLEAN_TUNE_BUDGET"]
    finally:
        globals()["compute_image_metrics"] = original_compute_metrics
        globals()["zygote_run"] = original_zygote_run
        globals()["simulate_measurement_set"] = original_simulate
        globals()["sidecar_command"] = original_sidecar_command


def main() -> None:
    args = parse_args()

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    evaluations_dir = output_dir / "evaluations"
    evaluations_dir.mkdir(exist_ok=True)
    # Before warm-up, where runs most often die, so a dead run still records
    # its box. Rank 0 only, or every rank races on the file.
    if mpi_rank() == 0:
        write_json_atomic(output_dir / "parameter-space.json", load_parameter_space())

    # Before `import pypolychord`, so the rank's pool attachments come up
    # while the sampler is still loading. Joined just below, right before the
    # first evaluation can ask for one.
    pin_rank_cpu()
    warm = prewarm(
        lambda: simulate_worker(args.meqtrees_image, args.platform),
        lambda: zygote_worker(args.wsclean_image),
    )

    import pypolychord
    from pypolychord.settings import PolyChordSettings

    objective_from_metrics, likelihood_framing = resolve_metric(args.metric)
    if tune_enabled() and "common_beam_rms_jy" not in args.metric:
        print(f"WARNING: NS_WSCLEAN_TUNE is on with --metric {args.metric!r}: without common_beam_rms_jy "
              "the tuning loop is rewarded for narrowing the restoring beam (docs/wsclean-tuning.md)", flush=True)

    # Objectives only: holding full records cost gigabytes per rank on resume.
    cache: dict[str, float] = {}
    scored = 0

    def prior(cube: np.ndarray) -> np.ndarray:
        params = cube_to_params(cube, track=True)
        return prior_vector(cube, params)

    def likelihood(theta: np.ndarray) -> tuple[float, list[float]]:
        nonlocal scored
        if finish.finished():
            return finish.discarded(), []
        # ponytail: theta values are rounded back to the documented parameter
        # space here; a later science run should keep integer/discrete handling
        # in one sampler-aware transform instead of this bridge.
        params = cube_to_params(cube_like_from_theta(theta))
        key = params_key(params)
        params["noise_seed"] = stable_seed(args.seed, key)
        key = params_key(params)
        if key not in cache:
            scored += 1
            eval_id = scored
            eval_dir = evaluations_dir / f"eval-{eval_id:04d}-{key}"
            try:
                record = evaluate(params, args, eval_dir, eval_id, objective_from_metrics)
            except WorkerDied as exc:
                # No honest likelihood exists for an evaluation the host never
                # ran, and any value invented here would steer the sampler.
                salvage_evaluation_logs(eval_dir)
                abort_run(str(exc))
            except (Exception, SystemExit):
                # Anything else is a bug in this file, and a bug here used to
                # hang the job rather than end it. PolyChord calls the
                # likelihood from Fortran, so the traceback unwinds this rank
                # only and every other rank waits forever in a collective that
                # never completes: every core busy, nothing landing, and
                # run_with_retries never even reached because nothing exited.
                salvage_evaluation_logs(eval_dir)
                abort_run(traceback.format_exc())
            cache[key] = float(record["objective"])
            print(json.dumps({"eval_id": eval_id, "objective": record["objective"], "params": params}), flush=True)
        return cache[key], []

    settings = PolyChordSettings(len(load_parameter_space()), 0)
    settings.base_dir = str(chains_base_dir(output_dir))
    settings.file_root = "wsclean_vlaa"
    settings.nlive = args.nlive
    settings.num_repeats = args.num_repeats
    settings.max_ndead = args.max_ndead
    settings.nfail = polychord_nfail(args.nlive)
    settings.seed = args.seed
    settings.synchronous = os.environ.get("NS_SYNCHRONOUS", "0") != "0"
    # Checkpoint long runs; `--output-dir <interrupted run>` resumes, while a
    # fresh run without a resume file starts clean.
    resume_path = output_dir / "chains" / f"{settings.file_root}.resume"
    settings.write_resume = True
    settings.read_resume = resume_path.exists()
    # Always adopt: a retry can die before any resume file, and continuing ids
    # avoids directory collisions.
    done = scored = adopt_completed_evaluations(evaluations_dir, cache)
    if done:
        where = (f"resuming from {resume_path}" if settings.read_resume
                 else "no checkpoint to resume from, re-sampling from the cache")
        print(f"{where}, {done} evaluations already done", flush=True)
    settings.feedback = 1

    if mpi_rank() == 0:  # one writer: rank 0's mirror seeds tmpfs from it, and another
        # rank's truncating rewrite once seeded an empty file (round 229)
        write_polychord_paramnames(output_dir / "chains", settings.file_root)
    warm()
    if os.environ.get("NS_RESCORE"):
        rescore_evaluations(
            Path(os.environ["NS_RESCORE"]), output_dir,
            lambda params, eval_dir, eval_id: evaluate(params, args, eval_dir, eval_id, objective_from_metrics))
        return
    run_start, run_started_epoch = time.monotonic(), time.time()
    write_records_in_background()
    packer = start_record_packer(evaluations_dir) if mpi_rank() == 0 else None
    mirror = start_chains_mirror(output_dir, Path(settings.base_dir))
    finish = PolyChordFinish()
    output = pypolychord.run_polychord(likelihood, len(load_parameter_space()), 0, settings, prior, finish.dumper)
    total_wall_seconds = time.monotonic() - run_start
    finish.close()
    if mirror is not None:
        mirror.stop()  # before summary.json: a finished run's chains are all on Lustre
    stop_record_packer(packer)
    # Collective, as is the one below, so every rank calls both before rank 0 goes on alone.
    all_evaluations = finished_run_records(evaluations_dir)
    window_fit_stats = gathered_window_fit_stats()

    if all_evaluations is not None:
        best = max(all_evaluations, key=lambda item: item["objective"]) if all_evaluations else None
        mpi_procs = int(os.environ.get("NS_MPI_PROCS", "1"))
        summary = {
            "algorithm": "wsclean",
            "vla_config": "VLA.A",
            "run_type": "nested-sampling run",
            "metric": args.metric,
            "likelihood_framing": likelihood_framing,
            "polychord": {
                "nlive": args.nlive,
                "num_repeats": args.num_repeats,
                "max_ndead": args.max_ndead,
                "seed": args.seed,
                "mpi_procs": mpi_procs,
                # Profiling numbers are unreadable without this.
                "synchronous": settings.synchronous,
            },
            "wsclean_fixed_hyperparameters": {
                "niter": DEFAULT_WSCLEAN_NITER,
                "mgain": DEFAULT_WSCLEAN_MGAIN,
                "auto_threshold": DEFAULT_WSCLEAN_AUTO_THRESHOLD,
                "image_dim": image_dim(),
                # `-scale` varies per evaluation; see each record's image_pixel_size_arcsec.
                "super_resolution": DEFAULT_SUPER_RESOLUTION,
            },
            **({"wsclean_tuning": {"budget": tune_budget(), "starts": tune_starts()}}
               if tune_enabled() else {}),
            "parameter_space": load_parameter_space(),
            # Before the bulk, so a listing reads it out of the head rather
            # than stat-ing every evaluation directory.
            "evaluation_count": len(all_evaluations),
            "evaluations": all_evaluations,
            "worst_evaluation": best,
            "total_wall_seconds": total_wall_seconds,
            "evidence": evidence_record(output),
            "profiling": summarize_profiling(all_evaluations, total_wall_seconds, mpi_procs, run_started_epoch),
            "spectral_window_fitting": window_fit_stats,
        }
        # Rank-based, so it can only run now that every evaluation is scored.
        # Mutates the records the summary embeds, so summary.json never names
        # an image this just deleted.
        started = time.monotonic()
        prune_run_artefacts(evaluations_dir, all_evaluations)
        started = post_run_phase("prune", started)
        summary_path = output_dir / "summary.json"
        # Atomic: every reader treats a run with a summary.json as finished,
        # so half of one is a finished run nobody can report on, merge or
        # resume. See write_json_atomic().
        encoded = encode_finished_records()
        write_json_atomic(summary_path, summary, list(encoded.values()))
        started = post_run_phase("summary", started)
        pack_finished_run(evaluations_dir, encoded)
        post_run_phase("pack", started)
        print(post_run_line())
        print(window_fit_summary_line(window_fit_stats))
        print(f"wrote {summary_path}")


if __name__ == "__main__":
    if os.environ.get("POLYCHORD_WSCLEAN_SELF_CHECK") == "1":
        self_check_metric_resolution()
        self_check_parameter_space()
        self_check_parameter_toggle()
        self_check_spectral_window()
        self_check_lazy_numpy()
        self_check_fits_reader()
        self_check_image_pixel_size()
        self_check_source_offset()
        self_check_profiling()
        self_check_evidence_record()
        self_check_polychord_finish()
        self_check_chains_mirror()
        self_check_failure_record_persistence()
        self_check_tuning()
        self_check_resume_adoption()
        self_check_abort_on_exception()
        self_check_worker_timeout()
        self_check_worker_pool_connect()
        self_check_cpu_pinning()
        print("metric resolution self-check passed")
    else:
        abort_on_exception(main)
