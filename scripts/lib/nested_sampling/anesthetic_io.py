#!/usr/bin/env python3
from __future__ import annotations

import atexit
import json
import math
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from common import PARAMETER_TEX_LABELS

REPO_ROOT = Path(__file__).resolve().parents[3]
NESTED_SAMPLING_DIR = REPO_ROOT / "results" / "nested-sampling"


def _similar_run_dirs(name: str) -> list[str]:
    if not NESTED_SAMPLING_DIR.is_dir():
        return []
    scored = []
    for run in (p.name for p in NESTED_SAMPLING_DIR.iterdir() if p.is_dir()):
        common = 0
        for a, b in zip(name, run):
            if a != b:
                break
            common += 1
        if common >= 8 or name.rstrip("0123456789") == run or run.startswith(name[:16]):
            scored.append((common, run))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [f"results/nested-sampling/{run}" for _, run in scored[:5]]


def find_chain_root(target: Path) -> Path:
    target = target.expanduser().resolve()

    if not target.exists() and not Path(str(target) + "_dead-birth.txt").is_file():
        suggestions = _similar_run_dirs(target.name)
        hint = ""
        if suggestions:
            hint = " Did you mean:\n  " + "\n  ".join(suggestions)
        raise SystemExit(f"Path does not exist: {target}{hint}")

    if target.is_file():
        name = target.name
        for suffix in (
            "_dead-birth.txt",
            "_phys_live-birth.txt",
            "_dead.txt",
            "_equal_weights.txt",
            ".stats",
            ".paramnames",
            ".txt",
        ):
            if name.endswith(suffix):
                return target.with_name(name[: -len(suffix)])
        raise SystemExit(f"Unrecognized chain file: {target}")

    if target.is_dir():
        chains_dir = target / "chains" if (target / "chains").is_dir() else target
        dead = sorted(chains_dir.glob("*_dead-birth.txt"))
        if len(dead) == 1:
            return dead[0].with_name(dead[0].name[: -len("_dead-birth.txt")])
        if len(dead) > 1:
            names = ", ".join(p.name for p in dead)
            raise SystemExit(f"Multiple chain roots in {chains_dir}: {names}")
        raise SystemExit(f"No *_dead-birth.txt under {chains_dir}")

    dead = Path(str(target) + "_dead-birth.txt")
    if dead.is_file():
        return target
    raise SystemExit(f"No nested-sampling chains at {target}")


@contextmanager
def hide_empty_phys_live_birth(chain_root: Path) -> Iterator[None]:
    path = Path(str(chain_root) + "_phys_live-birth.txt")
    aside = path.with_name(path.name + ".empty")
    moved = False
    if path.is_file() and path.stat().st_size == 0:
        try:
            path.rename(aside)
            moved = True
        except OSError:
            moved = False
    try:
        yield
    finally:
        if moved and aside.is_file() and not path.exists():
            aside.rename(path)


def _resolve_source_run_dir(run_dir: Path, entry: Any) -> Path:
    repo_root = run_dir.parents[2]
    siblings_dir = run_dir.parent
    name = entry.get("name") if isinstance(entry, dict) else str(entry)
    path = entry.get("path") if isinstance(entry, dict) else None

    for base, value in ((repo_root, path), (siblings_dir, name)):
        if value and (candidate := base / value).is_dir():
            return candidate.resolve()
    raise SystemExit(
        f"Cannot resolve merged_from source run {entry!r} under {repo_root} or {siblings_dir}"
    )


def whole_rows(data: bytes) -> bytes:
    """The fully written rows of a chain file.

    A live run's last row can be torn, and numpy rejects the whole file for it."""
    lines = data.split(b"\n")
    lines.pop()  # the tail after the last newline: empty, or a row mid-write
    rows = [line for line in lines if line.strip()]
    if not rows:
        return b""
    width = len(rows[0].split())
    return b"\n".join(row for row in rows if len(row.split()) == width) + b"\n"


def _copy_chain_files(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for path in sorted(src.iterdir()):
        if not path.is_file():
            continue
        data = path.read_bytes()
        # Only the tables: .stats, .paramnames and .prior_info are not rows of
        # numbers, and nothing appends to them mid-run.
        (dst / path.name).write_bytes(
            whole_rows(data) if path.suffix == ".txt" else data
        )


def _scratch_dir(prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix))
    atexit.register(shutil.rmtree, path, ignore_errors=True)
    return path


def snapshot_chains(run_dir: Path) -> Path:
    """Copy a run's chains aside, and return the run directory to read instead.

    PolyChord is still writing them, and the viewer writes .paramnames beside them."""
    run_dir = Path(run_dir)
    if not (run_dir / "chains").is_dir():
        raise SystemExit(f"No chains/ under {run_dir} yet; the run has not written any.")
    snapshot = _scratch_dir("ri-live-run-") / run_dir.name
    _copy_chain_files(run_dir / "chains", snapshot / "chains")
    for name in ("summary.json", "parameter-space.json"):
        if (path := run_dir / name).is_file():
            (snapshot / name).write_bytes(path.read_bytes())
    return snapshot


def snapshot_chain_root(chain_root: Path) -> Path:
    """The same copy, addressed by chain root rather than run directory."""
    snapshot = _scratch_dir("ri-live-chains-")
    _copy_chain_files(chain_root.parent, snapshot)
    return snapshot / chain_root.name


def read_chains_at(chain_root: Path):
    import warnings

    from anesthetic import read_chains

    def read(root: Path):
        with hide_empty_phys_live_birth(root):
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore",
                    message=r"loadtxt: input contained no data:.*_phys_live-birth\.txt",
                    category=UserWarning,
                )
                return read_chains(str(root))

    try:
        return read(chain_root)
    except ValueError:
        # A chain caught mid-write by a live run; retry on a copy without the
        # torn row.
        return read(snapshot_chain_root(chain_root))


def _mathtext_label(tex: str) -> str:
    tex = str(tex).strip()
    if tex.startswith("$") and tex.endswith("$") and len(tex) >= 2:
        return tex
    return f"${tex}$"


# Plotting raw Hz makes matplotlib add a 1e10 offset text that collides with
# the axis label, so plots read these in scaled units. A log-uniform parameter
# is flat only in its logarithm.
PLOT_UNITS = {
    "start_frequency_hz": (lambda hz: hz / 1e9, r"\nu_{\mathrm{start}}\,[\mathrm{GHz}]"),
    "channel_width_hz": (lambda hz: hz / 1e6, r"\Delta\nu\,[\mathrm{MHz}]"),
    "flux_ratio": (lambda ratio: ratio.map(math.log10), r"\mathrm{log}_{10}(S_{\mathrm{max}}/S_{\mathrm{min}})"),
}


def label_chain_samples(samples, param_names: list[str]):
    import numpy as np
    import pandas as pd

    new_tuples = []
    scales = {}
    for col in samples.columns:
        name = None
        if isinstance(col, tuple):
            if isinstance(col[0], (int, np.integer)):
                idx = int(col[0])
                if idx < len(param_names):
                    name = param_names[idx]
            elif col[0] in param_names:
                name = col[0]
        if name is not None:
            scale, tex = PLOT_UNITS.get(name, (None, PARAMETER_TEX_LABELS.get(name, name)))
            if scale is not None:
                scales[len(new_tuples)] = scale
            new_tuples.append((name, _mathtext_label(tex)))
        else:
            new_tuples.append(col)
    labelled = samples.copy()
    for i, scale in scales.items():
        labelled.isetitem(i, scale(labelled.iloc[:, i]))
    labelled.columns = pd.MultiIndex.from_tuples(new_tuples, names=samples.columns.names)
    return labelled


def weight_by_likelihood(samples):
    import numpy as np

    logL = np.squeeze(np.asarray(samples["logL"], dtype=float)).reshape(-1)
    weights = np.zeros(len(logL), dtype=float)
    finite = np.isfinite(logL)
    if not finite.any():
        weights[:] = 1.0
    else:
        shifted = logL[finite] - np.min(logL[finite])
        if np.max(shifted) > 0:
            weights[finite] = shifted
        else:
            weights[finite] = 1.0
    return samples.set_weights(weights)


# anesthetic's MaxNLocator(prune='both') still keeps ticks hugging a panel
# edge (+-15 on a +-16 range), whose labels then collide with the neighbour's.
def keep_ticks_off_panel_edges(grid, margin=0.05):
    from matplotlib.axes import Axes
    from matplotlib.ticker import FixedLocator, MaxNLocator

    for ax in grid.to_numpy().ravel():
        if not isinstance(ax, Axes):
            continue
        for axis, (lo, hi) in ((ax.xaxis, ax.get_xlim()), (ax.yaxis, ax.get_ylim())):
            pad = margin * (hi - lo)
            inner = MaxNLocator(3).tick_values(lo + pad, hi - pad)
            axis.set_major_locator(FixedLocator([t for t in inner if lo + pad <= t <= hi - pad]))


def spread_integers(samples, parameter_space: list[dict[str, Any]]):
    """Spread integer parameters over the interval cube_to_params() rounded to each.

    A KDE of the bare integers is a comb of stripes with spikes at both ends."""
    import numpy as np

    samples = samples.copy()
    names = [col[0] if isinstance(col, tuple) else col for col in samples.columns]
    rng = np.random.default_rng(0)  # seeded: the same run draws the same plot
    for spec in parameter_space:
        if spec.get("kind") != "integer" or spec.get("name") not in names:
            continue
        column = samples.columns[names.index(spec["name"])]
        values = samples[column].to_numpy(dtype=float)
        low = np.maximum(values - 0.5, spec["min"])
        high = np.minimum(values + 0.5, spec["max"])
        samples[column] = low + (high - low) * rng.random(len(values))
    return samples


def load_nested_samples(run_dir: Path):
    """A run's samples for plotting: integer parameters are spread, not exact."""
    run_dir = Path(run_dir).resolve()
    summary_path = run_dir / "summary.json"
    merged_from = None
    space: list[dict[str, Any]] = []
    if summary_path.is_file():
        summary = json.loads(summary_path.read_text())
        merged_from = summary.get("merged_from")
        space = summary.get("parameter_space") or []
    elif (space_path := run_dir / "parameter-space.json").is_file():
        space = json.loads(space_path.read_text())
    param_names = [str(spec["name"]) for spec in space if "name" in spec]

    if merged_from:
        from anesthetic.samples import merge_nested_samples

        source_dirs = [_resolve_source_run_dir(run_dir, entry) for entry in merged_from]
    else:
        source_dirs = [run_dir]
    samples = [read_chains_at(find_chain_root(source_dir)) for source_dir in source_dirs]
    if param_names:
        samples = [label_chain_samples(sample, param_names) for sample in samples]
    return spread_integers(merge_nested_samples(samples) if merged_from else samples[0], space)
