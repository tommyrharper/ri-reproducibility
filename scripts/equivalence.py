#!/usr/bin/env python3
"""Do two machines, images or commits score the same evaluation alike?

    equivalence.py record RUN [-n N] [-o FILE]   N of a run's evaluations -> FILE
    equivalence.py check RUN [--rtol X] [--json]  what a rescore of them got

`record` takes evaluations a finished run scored (its parameters, noise seed
and objective). `./ri search <imager> --rescore FILE` scores exactly those
again, with no sampler, and `check` compares the two. An evaluation is a pure
function of its parameters and seed, so the same numbers from another site,
SIF or commit mean it runs the same experiment; different ones say which
evaluations to look at.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RUNS = REPO_ROOT / "results" / "nested-sampling"
SCHEMA = 1


def run_dir(name: str) -> Path:
    path = Path(name) if Path(name).is_dir() else RUNS / name
    if not path.is_dir():
        sys.exit(f"no such run: {name}")
    return path


def pick(evaluations: list[dict], count: int) -> list[dict]:
    """`count` of them, evenly through the run: early points span the prior,
    late ones crowd the worst region, and a check wants both."""
    if count >= len(evaluations):
        return evaluations
    step = (len(evaluations) - 1) / max(count - 1, 1)
    return [evaluations[round(i * step)] for i in range(count)]


def record(args) -> int:
    run = run_dir(args.run)
    try:
        summary = json.loads((run / "summary.json").read_text())
    except (OSError, ValueError) as exc:
        sys.exit(f"{run.name} has no readable summary.json ({exc}): record a finished run")
    chosen = pick(sorted(summary["evaluations"], key=lambda e: e["eval_id"]), args.n)
    out = Path(args.output) if args.output else REPO_ROOT / "results" / "equivalence" / f"{run.name}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(json.dumps({"params": e["params"], "objective": e["objective"]}) + "\n"
                           for e in chosen))
    print(f"{len(chosen)} of {len(summary['evaluations'])} evaluations -> {out}")
    # The settings an evaluation depends on besides its parameters are the
    # run's to say; the metric is the one a rescore must be told.
    print(f"rescore: ./ri search {summary['algorithm']} --metric={summary['metric']} "
          f"--rescore {out}   (same NS_IMAGE_DIM, mgain and niter as {run.name}/run.env)")
    return 0


def compare(rows: list[dict], rtol: float) -> dict:
    worst, over = None, 0
    for row in rows:
        a, b = float(row["recorded"]), float(row["objective"])
        row["relative_difference"] = abs(a - b) / max(abs(a), abs(b), 1e-300)
        over += row["relative_difference"] > rtol
        if worst is None or row["relative_difference"] > worst["relative_difference"]:
            worst = row
    return {"schema": SCHEMA, "evaluations": len(rows), "rtol": rtol, "over_tolerance": over,
            "worst": worst, "equivalent": bool(rows) and over == 0}


def check(args) -> int:
    run = run_dir(args.run)
    rows = [json.loads(line) for path in sorted(run.glob("rescore-*.jsonl"))
            for line in path.read_text().splitlines() if line.strip()]
    if not rows:
        sys.exit(f"{run.name} holds no rescore-*.jsonl: it was not a --rescore run, or scored nothing")
    result = compare(rows, args.rtol)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        worst = result["worst"]
        print(f"{result['evaluations']} evaluations, {result['over_tolerance']} past rtol {args.rtol:g}; "
              f"worst relative difference {worst['relative_difference']:.3g} "
              f"(recorded {worst['recorded']!r}, now {worst['objective']!r})")
        print("EQUIVALENT" if result["equivalent"] else "DIFFERENT")
    return 0 if result["equivalent"] else 1


def self_check() -> None:
    assert pick(list(range(10)), 3) == [0, 4, 9] and pick([1, 2], 5) == [1, 2]
    same = compare([{"recorded": 1.0, "objective": 1.0}, {"recorded": -2.0, "objective": -2.0 - 1e-12}], 1e-9)
    assert same["equivalent"] and same["over_tolerance"] == 0, same
    off = compare([{"recorded": 1.0, "objective": 1.0}, {"recorded": 1.0, "objective": 1.1}], 1e-9)
    assert not off["equivalent"] and off["over_tolerance"] == 1 and off["worst"]["objective"] == 1.1, off
    assert not compare([], 1e-9)["equivalent"], "nothing compared is not equivalence"
    print("equivalence self-check passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-check"]:
        self_check()
        sys.exit(0)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("run")
    rec.add_argument("-n", type=int, default=20)
    rec.add_argument("-o", "--output")
    rec.set_defaults(go=record)
    chk = sub.add_parser("check")
    chk.add_argument("run")
    chk.add_argument("--rtol", type=float, default=1e-6)
    chk.add_argument("--json", action="store_true")
    chk.set_defaults(go=check)
    parsed = parser.parse_args()
    sys.exit(parsed.go(parsed))
