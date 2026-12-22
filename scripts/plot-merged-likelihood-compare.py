#!/usr/bin/env python3
"""Compare two runs' likelihoods: the latest comparable R2D2 and WSClean pair, or any two named."""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib" / "nested_sampling"))

# One panel per process instead: BLAS threads only spin on arrays this small.
for _var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

from anesthetic_io import (  # noqa: E402
    NESTED_SAMPLING_DIR,
    find_chain_root,
    keep_ticks_off_panel_edges,
    load_nested_samples,
    weight_by_likelihood,
)

FALLBACK_PARAMS = [
    "log10_dynamic_range",
    "observation_minutes",
    "channel_count",
    "start_frequency_hz",
    "channel_width_hz",
]
OUT_OVERLAY = REPO_ROOT / "reports" / "merged-r2d2-wsclean-likelihood.png"
OUT_SIDE = REPO_ROOT / "reports" / "merged-r2d2-wsclean-likelihood-side-by-side.png"
# Every pair ever plotted, each under its own name, so the report can show the
# lot. The two fixed names above stay the merged pair latex/notes.tex includes.
GALLERY_DIR = REPO_ROOT / "reports" / "likelihood-comparisons"
PLOT_KW = {"kind": "kde", "ncompress": False}
# One colour per imager wherever it is drawn, so the two overlay panels differ
# only in which posterior is on top.
COLORS = {"WSClean": "C0", "R2D2": "C1"}
IMAGERS = {"wsclean": "WSClean", "r2d2": "R2D2"}
# How a run was executed, not what it searched: two runs differing only in
# seed, rank count or synchronicity are still directly comparable, so the
# effort part of the key is these three and not the whole polychord block.
EFFORT_FIELDS = ("nlive", "num_repeats", "max_ndead")
# A summary carries every evaluation and runs to hundreds of MB, but the
# run-level fields all sit ahead of them, so only the head is ever read.
SUMMARY_HEAD = 1 << 16


def read_summary_head(summary_path: Path) -> dict:
    """A summary's run-level fields, without reading its evaluations."""
    with open(summary_path, encoding="utf-8", errors="replace") as f:
        head = f.read(SUMMARY_HEAD)
    # Past the start of `evaluations` a field belongs to one evaluation rather
    # than to the run, so the head stops there and is closed back up.
    cut = head.find('"evaluations"')
    text = head if cut < 0 else head[:cut].rstrip().rstrip(",") + "}"
    try:
        parsed = json.loads(text)
    except ValueError:  # caught mid-write, or a run-level value the head cut short
        return {}
    return parsed if isinstance(parsed, dict) else {}


def compare_key(summary: dict, effort: bool = False) -> str:
    polychord = summary.get("polychord") or {}
    return json.dumps(
        {
            "vla_config": summary.get("vla_config"),
            "metric": summary.get("metric"),
            "parameter_space": summary.get("parameter_space"),
            **({field: polychord.get(field) for field in EFFORT_FIELDS} if effort else {}),
        },
        sort_keys=True,
    )


def parameter_space(run_dir: Path) -> list[dict]:
    space = read_summary_head(run_dir / "summary.json").get("parameter_space") if (run_dir / "summary.json").is_file() else None
    if space is None and (path := run_dir / "parameter-space.json").is_file():
        space = json.loads(path.read_text())
    return [spec for spec in space or [] if "name" in spec]


def has_chains(path: Path) -> bool:
    """Same two layouts find_chain_root accepts: a chains/ directory, or loose
    PolyChord files in the run directory itself."""
    return (path / "chains").is_dir() or any(path.glob("*_dead-birth.txt"))


def candidate_runs(merged_only: bool = True) -> list[tuple[Path, dict]]:
    found = []
    for path in NESTED_SAMPLING_DIR.glob("*-vlaa-merged-*" if merged_only else "*-vlaa-*"):
        summary_path = path / "summary.json"
        if not path.is_dir() or not summary_path.is_file() or not has_chains(path):
            continue
        summary = read_summary_head(summary_path)
        if summary.get("algorithm") not in {"r2d2", "wsclean"}:
            continue
        if merged_only and not summary.get("merged_from"):
            continue
        found.append((path, summary))
    return found


def latest_comparable_pair(merged_only: bool = True) -> tuple[Path, dict, Path, dict]:
    """The newest R2D2 and WSClean run that searched the same space the same way.

    Run directory names carry a UTC timestamp, so newest is the largest name.
    """
    groups: dict[str, dict[str, list[tuple[Path, dict]]]] = defaultdict(
        lambda: {"r2d2": [], "wsclean": []}
    )
    for path, summary in candidate_runs(merged_only):
        key = compare_key(summary, effort=not merged_only)
        groups[key][summary["algorithm"]].append((path, summary))

    pairs = []
    for sides in groups.values():
        if not sides["r2d2"] or not sides["wsclean"]:
            continue
        r2d2 = max(sides["r2d2"], key=lambda item: item[0].name)
        wsclean = max(sides["wsclean"], key=lambda item: item[0].name)
        pairs.append((max(r2d2[0].name, wsclean[0].name), r2d2, wsclean))
    if not pairs:
        raise SystemExit(
            "No comparable {}R2D2 + WSClean pair (need matching vla_config, "
            "metric and parameter_space{})".format(
                "merged " if merged_only else "",
                "" if merged_only else ", and matching nlive, num_repeats and max_ndead",
            )
        )
    _, r2d2, wsclean = max(pairs, key=lambda item: item[0])
    return r2d2[0], r2d2[1], wsclean[0], wsclean[1]


def imager(run_dir: Path) -> str:
    """From the summary, or the chain files' name: a merged run has no chains, a copy from another machine no summary."""
    summary = run_dir / "summary.json"
    name = read_summary_head(summary).get("algorithm") if summary.is_file() else None
    name = name or find_chain_root(run_dir).name.split("_")[0]
    return IMAGERS.get(name, name)


def named_pair(first: Path, second: Path) -> list[tuple[str, Path]]:
    """Each run with its label, WSClean first: the imager, or the run's name when both used the same one."""
    for path in (first, second):
        if not path.is_dir():
            raise SystemExit(f"No run at {path}")
    if first.name == second.name:
        raise SystemExit("Name two different runs")
    pair = sorted(((imager(path), path) for path in (first, second)),
                  key=lambda item: (list(COLORS).index(item[0]) if item[0] in COLORS else len(COLORS), item[1].name))
    if pair[0][0] == pair[1][0]:
        pair = [(path.name, path) for _, path in pair]
    return pair


def gallery_paths(first: Path, second: Path) -> tuple[Path, Path]:
    """This pair's own names, so plotting a later pair does not overwrite it."""
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", f"{first.name}-vs-{second.name}")
    return GALLERY_DIR / f"{stem}.png", GALLERY_DIR / f"{stem}-side-by-side.png"


def pyplot():
    """Imported on use, so choosing the runs - and its self-check - needs only
    the standard library."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    return plt


def legend_order(labels, colors=COLORS):
    """Labels in a fixed order, so the two overlay panels' legends match.

    Unrecognised labels go last, in their original order."""
    known = [name for name in colors if name in labels]
    return known + [name for name in labels if name not in colors]


def overlay(under, over, params, colors):
    """Both posteriors in one corner plot, `over` drawn on top of `under`.

    The top one hides the other where they overlap, hence a panel per order."""
    axes = under.plot_2d(params, label=under.label, color=colors[under.label], **PLOT_KW)
    over.plot_2d(axes, label=over.label, color=colors[over.label], **PLOT_KW)
    handles, labels = axes.iloc[-1, 0].get_legend_handles_labels()
    fig = axes.iloc[0, 0].figure
    if handles:
        by_label = dict(zip(labels, handles))
        ordered = legend_order(by_label, colors)
        # In the empty upper triangle, clear of the title.
        fig.legend([by_label[name] for name in ordered], ordered, loc="upper right", bbox_to_anchor=(0.99, 0.96))
    return panel(axes, len(params), f"{over.label} over {under.label}")


def corner(samples, params, color, title):
    axes = samples.plot_2d(params, label=title, color=color, **PLOT_KW)
    return panel(axes, len(params), title)


def panel(axes, n_params: int, title: str):
    """The figure as an image, an inch a parameter so the axis labels do not collide."""
    plt = pyplot()
    fig = axes.iloc[0, 0].figure
    keep_ticks_off_panel_edges(axes)
    fig.set_size_inches(*[max(6, n_params)] * 2)
    fig.suptitle(title)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150)
    plt.close(fig)
    buf.seek(0)
    return plt.imread(buf)


def side_by_side(images, targets: list[Path]) -> None:
    pyplot()
    from matplotlib.image import imsave
    import numpy as np

    joined = np.hstack(images)
    for path in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        imsave(path, joined)
        print(f"wrote {path}")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "runs", nargs="*", type=Path, metavar="RUN",
        help="two run directories to compare, whatever their settings. They may "
             "share an imager; only parameters both searched are drawn.",
    )
    parser.add_argument(
        "--last", action="store_true",
        help="the last two directly comparable runs, merged or not, instead of "
             "the merged ones only. Their sampler effort must match too, and "
             "the figures latex/notes.tex includes by name are left alone.",
    )
    args = parser.parse_args(argv)
    if len(args.runs) not in (0, 2) or (args.runs and args.last):
        parser.error("name two runs, or none")
    return args


def main(argv=None) -> None:
    args = parse_args(argv)
    if args.runs:
        pair = named_pair(*args.runs)
    else:
        r2d2_dir, summary, wsclean_dir, _ = latest_comparable_pair(merged_only=not args.last)
        pair = [("WSClean", wsclean_dir), ("R2D2", r2d2_dir)]
        print(f"metric: {summary.get('metric')}  vla: {summary.get('vla_config')}")
    colors = {label: color for (label, _), color in zip(pair, COLORS.values())}
    # Only the merged pair is the one latex/notes.tex includes, by the fixed names.
    fixed = not args.runs and not args.last
    gallery_overlay, gallery_side = gallery_paths(pair[0][1], pair[1][1])
    overlay_targets = [gallery_overlay] + ([OUT_OVERLAY] if fixed else [])
    side_targets = [gallery_side] + ([OUT_SIDE] if fixed else [])

    samples = []
    for label, path in pair:
        print(f"{label}: {path.name}")
        samples.append(weight_by_likelihood(load_nested_samples(path)))
        samples[-1].label = label
    first, second = samples
    searched = [spec["name"] for spec in parameter_space(pair[0][1])] or FALLBACK_PARAMS
    params = [name for name in searched if name in first.columns and name in second.columns]
    if len(params) < 2:
        raise SystemExit("Need at least two shared searched parameters to plot")

    with ProcessPoolExecutor(4) as pool:
        # Both draw orders, because the one on top hides the other where they overlap.
        overlays = [pool.submit(overlay, second, first, params, colors), pool.submit(overlay, first, second, params, colors)]
        corners = [pool.submit(corner, run, params, colors[run.label], run.label) for run in samples]
        side_by_side([job.result() for job in overlays], overlay_targets)
        side_by_side([job.result() for job in corners], side_targets)


def _self_check_head_and_pairing():
    import tempfile

    global NESTED_SAMPLING_DIR
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def run(name, algorithm, nlive, merged=False):
            path = root / name
            (path / "chains").mkdir(parents=True)
            summary = {"algorithm": algorithm, "vla_config": "VLA.A",
                       "metric": "total_rms_jy", "parameter_space": [{"name": "a"}],
                       "polychord": {"nlive": nlive, "num_repeats": 2, "max_ndead": -1,
                                     "seed": nlive},
                       "evaluations": [{"eval_id": 1}]}
            if merged:
                summary["merged_from"] = ["x"]
            (path / "summary.json").write_text(json.dumps(summary))

        run("wsclean-vlaa-20260101T000000Z", "wsclean", 8)
        run("r2d2-vlaa-20260102T000000Z", "r2d2", 8)
        # Newer, but no WSClean run shares its effort, so it is not the pair.
        run("r2d2-vlaa-20260103T000000Z", "r2d2", 125)

        # Drawing order flips between the two overlay panels; the legend's does not.
        assert legend_order(["R2D2", "WSClean"]) == ["WSClean", "R2D2"]
        assert legend_order(["WSClean", "R2D2"]) == ["WSClean", "R2D2"]
        assert legend_order(["R2D2", "Other"]) == ["R2D2", "Other"]

        head = read_summary_head(root / "r2d2-vlaa-20260102T000000Z" / "summary.json")
        assert head["polychord"]["nlive"] == 8, head
        assert "evaluations" not in head, head

        original, NESTED_SAMPLING_DIR = NESTED_SAMPLING_DIR, root
        try:
            r2d2_dir, _, wsclean_dir, _ = latest_comparable_pair(merged_only=False)
        finally:
            NESTED_SAMPLING_DIR = original
        assert r2d2_dir.name == "r2d2-vlaa-20260102T000000Z", r2d2_dir
        assert wsclean_dir.name == "wsclean-vlaa-20260101T000000Z", wsclean_dir
        overlay, side = gallery_paths(wsclean_dir, r2d2_dir)
        assert overlay.name == (
            "wsclean-vlaa-20260101T000000Z-vs-r2d2-vlaa-20260102T000000Z.png"
        ), overlay
        assert side.name.endswith("-side-by-side.png"), side

        for path in root.iterdir():
            (path / "chains" / f"{path.name.split('-')[0]}_vlaa_dead-birth.txt").touch()
        assert named_pair(r2d2_dir, wsclean_dir) == [("WSClean", wsclean_dir), ("R2D2", r2d2_dir)]
        later = root / "r2d2-vlaa-20260103T000000Z"
        assert named_pair(later, r2d2_dir) == [(r2d2_dir.name, r2d2_dir), (later.name, later)]


if __name__ == "__main__":
    if "--self-check" in sys.argv[1:]:
        _self_check_head_and_pairing()
        print("ok   plot-merged-likelihood-compare self-check")
    else:
        main()
