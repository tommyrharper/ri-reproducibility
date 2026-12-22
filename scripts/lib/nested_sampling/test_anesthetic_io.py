#!/usr/bin/env python3
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

PARAM_NAMES = [
    "log10_dynamic_range",
    "observation_minutes",
    "channel_count",
    "start_frequency_hz",
    "channel_width_hz",
]

DEAD_BIRTH_ROWS = [
    "0.1 0.2 0.3 0.4 0.5 -1.0 -2.0",
    "0.2 0.3 0.4 0.5 0.6 -0.5 -1.5",
    "0.3 0.4 0.5 0.6 0.7 -0.2 -1.0",
    "0.4 0.5 0.6 0.7 0.8 -0.1 -0.9",
]


def _write_source(nested_dir: Path, run_id: str, with_paramnames: bool) -> None:
    chains = nested_dir / run_id / "chains"
    chains.mkdir(parents=True)
    (chains / f"{run_id}_dead-birth.txt").write_text("\n".join(DEAD_BIRTH_ROWS) + "\n")
    if with_paramnames:
        lines = [f"{name}\t{name}" for name in PARAM_NAMES]
        (chains / f"{run_id}.paramnames").write_text("\n".join(lines) + "\n")


def check_spread_integers() -> None:
    import numpy as np
    from anesthetic import NestedSamples
    from anesthetic_io import spread_integers

    # What cube_to_params() makes of a uniform cube: half-size bins at both ends.
    exact = np.round(1 + 7 * (np.arange(7000) + 0.5) / 7000)
    names = ["channel_count", "channel_width_hz"]
    data = np.column_stack([exact, exact])
    space = [{"name": "channel_count", "kind": "integer", "min": 1, "max": 8}, {"name": "channel_width_hz"}]
    for labels in (None, ["$n$", "$w$"]):
        frame = NestedSamples(data=data, columns=names, labels=labels, logL=np.arange(7000.0), logL_birth=-1.0)
        spread = spread_integers(frame, space)
        values = spread["channel_count"].to_numpy(dtype=float).ravel()
        assert values.min() >= 1 and values.max() <= 8, (values.min(), values.max())
        assert (np.abs(values - exact) <= 0.5).all()
        counts = np.histogram(values, bins=28, range=(1, 8))[0]
        assert counts.min() > 150 and counts.max() < 350, counts  # flat, 250 a bin
        assert (spread["channel_width_hz"].to_numpy().ravel() == exact).all()
        assert (frame["channel_count"].to_numpy().ravel() == exact).all(), "changed its input"
        assert list(spread.columns) == list(frame.columns)


def check_plot_units() -> None:
    import numpy as np
    from anesthetic import NestedSamples
    from anesthetic_io import label_chain_samples

    names = ["start_frequency_hz", "flux_ratio"]
    frame = NestedSamples(data=np.array([[1e9, 1.0], [2e9, 100.0]]), columns=names, labels=["$a$", "$b$"],
                          logL=[1.0, 2.0], logL_birth=-1.0)
    plotted = label_chain_samples(frame, names)
    assert plotted["start_frequency_hz"].to_numpy().ravel().tolist() == [1.0, 2.0]
    assert plotted["flux_ratio"].to_numpy().ravel().tolist() == [0.0, 2.0]


def main() -> None:
    check_spread_integers()
    check_plot_units()
    with tempfile.TemporaryDirectory() as tmp:
        repo_root = Path(tmp)
        nested_dir = repo_root / "results" / "nested-sampling"
        nested_dir.mkdir(parents=True)

        _write_source(nested_dir, "source-a", with_paramnames=False)
        _write_source(nested_dir, "source-b", with_paramnames=True)

        merged_dir = nested_dir / "merged-run"
        merged_dir.mkdir()
        (merged_dir / "summary.json").write_text(
            json.dumps(
                {
                    "merged_from": [
                        {"path": "results/nested-sampling/source-a"},
                        {"path": "results/nested-sampling/source-b"},
                    ],
                    "parameter_space": [{"name": name} for name in PARAM_NAMES],
                }
            )
        )

        from anesthetic_io import load_nested_samples, weight_by_likelihood

        samples = load_nested_samples(merged_dir)

        top_level_names = [c[0] if isinstance(c, tuple) else c for c in samples.columns]
        tex_labels = [c[1] for c in samples.columns if isinstance(c, tuple) and c[0] in PARAM_NAMES]
        for name in PARAM_NAMES:
            count = top_level_names.count(name)
            assert count == 1, f"expected exactly one {name!r} column, found {count}"
        for tex in tex_labels:
            assert str(tex).startswith("$") and str(tex).endswith("$"), tex

        like = weight_by_likelihood(samples)
        logL = like["logL"].to_numpy(dtype=float).reshape(-1)
        weights = like.get_weights()
        expected = logL - logL.min()
        assert abs(weights.sum() - expected.sum()) < 1e-9
        assert abs((weights / weights.max()) - (expected / expected.max())).max() < 1e-9

        import matplotlib

        matplotlib.use("Agg")
        # Anesthetic's triangular compression intermittently misnormalizes this small chain.
        axes = like.plot_2d(PARAM_NAMES[:2], kind="kde", ncompress=False)
        assert axes is not None

        print("OK: merged mismatched-.paramnames sources without duplicate columns")


if __name__ == "__main__":
    main()
