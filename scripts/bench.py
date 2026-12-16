#!/usr/bin/env python3
"""Throughput per commit, machine and settings: append a row, print the table.

Rows live in `benchmarks.jsonl` at the repository root, one JSON object per
line, appended by every search that finishes. Reading groups them and reports
a median with a robust standard-error estimate, so one long-tail run cannot
dominate a group's result. See docs/nested-sampling-benchmarks.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shlex
import shutil
import signal
import statistics
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib" / "nested_sampling"))

from common import backfill_busy_seconds, profiling_breakdown  # noqa: E402

LEDGER = REPO_ROOT / "benchmarks.jsonl"
NESTED_SAMPLING_DIR = REPO_ROOT / "results" / "nested-sampling"

# run.env keys that change a run's cost. NS_SEED is out (randomised per run,
# would make every search its own group); retry/stall keys cost nothing.
# Image ids are in because a rebuild changes the binary at the same commit.
WORKLOAD_KEYS = (
    "NS_NLIVE", "NS_NUM_REPEATS", "NS_MAX_NDEAD", "NS_METRIC", "NS_MPI_PROCS",
    "NS_IMAGE_DIM",
    "NS_SYNCHRONOUS", "NS_WSCLEAN_MGAIN", "NS_WSCLEAN_NITER", "NS_WSCLEAN_LOG_TIME",
    "NS_KEEP_MEASUREMENT_SETS", "WSCLEAN_TARGET_CPU",
    "R2D2_OMP_THREADS", "R2D2_INTEROP_THREADS",
    "NS_IMAGER_IMAGE_ID", "NS_MEQTREES_IMAGE_ID", "NS_POLYCHORD_IMAGE_ID",
)

LABEL_WIDTH = 28  # the longest stage name, indented, plus a space
COLUMN_WIDTH = 15  # "0.4656 ±0.0027" is the widest cell the metrics stage makes


# --- recording ---------------------------------------------------------------


def git(*args: str, default: str = "") -> str:
    try:
        done = subprocess.run(["git", "-C", str(REPO_ROOT), *args],
                              capture_output=True, text=True, check=False)
    except OSError:
        return default
    return done.stdout.strip() if done.returncode == 0 else default


def machine_id() -> str:
    """Stable host id, unlike a hostname, so one machine keeps one history."""
    raw = ""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw:
            break
    if not raw and sys.platform == "darwin":
        found = subprocess.run(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True, text=True, check=False).stdout
        for line in found.splitlines():
            if "IOPlatformUUID" in line and '"' in line:
                raw = line.rsplit('"', 2)[-2]
                break
    return hashlib.sha256((raw or platform.node()).encode()).hexdigest()[:8]


def available_cpu_count() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def read_run_env(run_dir: Path) -> dict[str, str]:
    # write_run_config quotes with printf %q; same unquoting as
    # scripts/nested-sampling-runs.py.
    try:
        text = (run_dir / "run.env").read_text()
    except OSError:
        return {}
    values = {}
    for name, raw in (line.split("=", 1) for line in text.splitlines() if "=" in line):
        try:
            parsed = shlex.split(raw, comments=False, posix=True)
        except ValueError:
            parsed = [raw.strip()]
        values[name.strip()] = parsed[0] if parsed else ""
    return values


def presets() -> dict[str, dict[str, dict[str, Any]]]:
    with open(REPO_ROOT / "defaults.toml", "rb") as handle:
        return tomllib.load(handle).get("benchmark", {})


def preset_settings(name: str, imager: str) -> dict[str, str]:
    defined = presets()
    if name not in defined:
        raise SystemExit(f"no [benchmark.{name}] in defaults.toml; have: "
                         f"{', '.join(sorted(defined)) or 'none'}")
    settings = defined[name].get(imager)
    if not settings:
        raise SystemExit(f"no [benchmark.{name}.{imager}] in defaults.toml")
    return {key: str(value) for key, value in settings.items()}


def preset_for(run_env: dict[str, str], imager: str) -> str:
    """Match the whole run.env (not just grouping keys), so a preset can pin the seed."""
    for name, per_imager in presets().items():
        want = per_imager.get(imager) or {}
        if want and all(str(value) == run_env.get(key)
                        for key, value in want.items()):
            return name
    return "custom"


def resolve_run(raw: str) -> Path:
    target = Path(raw).expanduser()
    if not target.exists() and (NESTED_SAMPLING_DIR / raw).is_dir():
        return NESTED_SAMPLING_DIR / raw
    return target.resolve()


def row_for(run_dir: Path) -> dict[str, Any] | None:
    """One ledger row, or None with a reason; best effort, never fails the run."""
    def skip(why: str) -> None:
        print(f"benchmark: not recording {run_dir.name}: {why}", file=sys.stderr)

    if not run_dir.is_dir():
        return skip("no such run directory")
    if NESTED_SAMPLING_DIR not in run_dir.parents:
        return skip(f"outside {NESTED_SAMPLING_DIR.relative_to(REPO_ROOT)}")
    if (run_dir / "restarts.log").exists():
        # Wall clock covers one segment but evals cover all: bogus throughput.
        return skip("it restarted or was resumed")
    try:
        summary = json.loads((run_dir / "summary.json").read_text())
    except (OSError, ValueError):
        return skip("no whole summary.json - it did not finish")

    breakdown = profiling_breakdown(backfill_busy_seconds(summary),
                                    summary.get("algorithm"))
    wall, evals = breakdown["total_wall_seconds"], breakdown["evals"]
    if not wall or not evals:
        return skip("its summary.json carries no profiling block")
    busy_wall = breakdown.get("busy_wall_seconds")

    imager = summary.get("algorithm") or "unknown"
    run_env = read_run_env(run_dir)
    settings = {key: value for key, value in run_env.items() if key in WORKLOAD_KEYS}
    per_eval = breakdown["subtotal_per_eval_seconds"]
    peak_memory = max(
        (float((record.get("metrics") or {}).get("peak_memory_bytes", 0.0))
         or float(record.get("peak_memory_bytes", 0.0))
         for record in summary.get("evaluations", [])
         if (record.get("metrics") or {}).get("peak_memory_bytes")
         or record.get("peak_memory_bytes")),
        default=0.0,
    )
    return {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commit": git("rev-parse", "--short=7", "HEAD") or "unknown",
        # The ledger itself does not count as dirty.
        "dirty": any(not line.endswith(LEDGER.name)
                     for line in git("status", "--porcelain").splitlines()),
        "machine": machine_id(),
        "host": platform.node(),
        "imager": imager,
        "preset": preset_for(run_env, imager),
        "run": run_dir.name,
        "evals": evals,
        "wall_s": round(wall, 3),
        "evals_per_s": round(evals / wall, 4),
        "busy_wall_s": round(busy_wall, 3) if busy_wall else None,
        "idle_fraction": round(max(0.0, 1.0 - busy_wall / wall), 4)
        if busy_wall else None,
        "ms_per_eval": round(per_eval * 1000.0, 4) if per_eval else None,
        "peak_memory_mb": round(peak_memory / (1024.0 ** 2), 1) if peak_memory else None,
        "stages_ms": {row["key"]: round(row["per_eval_seconds"] * 1000.0, 4)
                      for row in breakdown["rows"] if row["per_eval_seconds"]},
        "settings": settings,
    }


def do_record(args: argparse.Namespace) -> int:
    if os.environ.get("NS_BENCH_RECORD") == "0":
        print("benchmark: warm-up run, not recorded", file=sys.stderr)
        return 0
    row = row_for(resolve_run(args.run))
    if row is None:
        return 0
    # One short appended line, so concurrent writers do not tear rows.
    with LEDGER.open("a") as handle:
        handle.write(json.dumps(row) + "\n")
    print(f"benchmark: {row['commit']}{'+' if row['dirty'] else ''} "
          f"{row['imager']} {row['preset']} {row['evals_per_s']:.1f} evals/s "
          f"-> {LEDGER.name}")
    return 0


# --- running -----------------------------------------------------------------


def arm_for(attempt: int, arms: list[str]) -> str:
    """Attempt 0 is the unrecorded warm-up on the first arm, keeping arms balanced."""
    return arms[max(0, attempt - 1) % len(arms)]


def do_run(args: argparse.Namespace) -> int:
    """Run a preset's search via ./ri search (already built), which records itself."""
    env = {**os.environ, **preset_settings(args.preset, args.imager)}
    if args.allow_oversubscription:
        env["NS_MPI_OVERSUBSCRIBE"] = "1"
    if args.mpi_procs is not None:
        env["NS_MPI_PROCS"] = str(args.mpi_procs)
    if args.omp_threads is not None:
        env["R2D2_OMP_THREADS"] = str(args.omp_threads)
    # Alternate arms run by run: host drift exceeds most effects.
    setting, arms = (args.interleave[0], args.interleave[1:]) if args.interleave else (None, [None])
    command = ["./ri", "search", args.imager, "--no-build"]
    # Unrecorded warm-up: a cold first run is 8-16% faster from power budget
    # (docs/nested-sampling-power-limit.md).
    for attempt in range(args.repeat * len(arms) + 1):
        if setting:
            env[setting] = arm_for(attempt, arms)
        warm_up = {"NS_BENCH_RECORD": "0"} if attempt == 0 else {}
        process = subprocess.Popen(command, cwd=REPO_ROOT,
                                   env={**env, **warm_up},
                                   start_new_session=True)
        try:
            returncode = process.wait(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            print(f"benchmark: timeout after {args.timeout}s; stopping run",
                  file=sys.stderr)
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            return 124
        if returncode:
            return returncode
    return 0


# --- reading -----------------------------------------------------------------


def load_rows() -> list[dict[str, Any]]:
    try:
        text = LEDGER.read_text()
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                # A torn row costs that row, not the file.
                print(f"benchmark: skipping unreadable line in {LEDGER.name}",
                      file=sys.stderr)
    return rows


def commit_order() -> dict[str, int]:
    """Commit -> commit time. Keyed on 7 chars: rows use --short=7, %h may be longer."""
    order = {}
    for line in git("log", "--format=%h %ct", "--all").splitlines():
        short, _, when = line.partition(" ")
        order[short[:7]] = int(when)
    return order


def group_key(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (row["imager"], row["preset"], row["machine"],
            json.dumps(row.get("settings", {}), sort_keys=True))


def plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def stat(values: list[float]) -> tuple[float, float | None]:
    """Median and IQR-based standard error, robust to long-tail timings."""
    if len(values) < 2:
        return statistics.median(values), None
    q1, q3 = statistics.quantiles(values, n=4, method="inclusive")[::2]
    return statistics.median(values), 0.93 * (q3 - q1) / len(values) ** 0.5


def number(value: float, digits: int = 4) -> str:
    # Avoid %g's exponent form for large values (14190 -> 1.419e+04).
    return f"{value:.0f}" if abs(value) >= 10 ** digits else f"{value:.{digits}g}"


def cell(values: list[float]) -> str:
    if not values:
        return ""
    median, error = stat(values)
    return number(median) if error is None else f"{number(median)} ±{number(error, 2)}"


def delta(new: list[float], old: list[float]) -> str:
    """Percent change, starred when medians differ by >2 combined standard errors."""
    if not new or not old:
        return ""
    new_mean, new_error = stat(new)
    old_mean, old_error = stat(old)
    if not old_mean:
        return ""
    change = (new_mean - old_mean) / old_mean * 100.0
    spread = ((new_error or 0.0) ** 2 + (old_error or 0.0) ** 2) ** 0.5
    star = "*" if spread and abs(new_mean - old_mean) > 2 * spread else ""
    return f"{change:+.1f}%{star}"


def series(rows: list[dict[str, Any]], path: tuple[str, ...]) -> list[float]:
    values = []
    for row in rows:
        value: Any = row
        for step in path:
            value = (value or {}).get(step) if isinstance(value, dict) else None
        if isinstance(value, (int, float)):
            values.append(float(value))
    return values


def print_group(key: tuple[str, str, str, str], rows: list[dict[str, Any]],
                columns: int, order: dict[str, int]) -> None:
    imager, preset, machine, settings_json = key
    settings = json.loads(settings_json)
    host = rows[-1].get("host") or "?"
    print(f"{imager} · {preset} · machine {machine} ({host})")
    print("  " + "  ".join(f"{name.removeprefix('NS_').lower()}={value}"
                           for name, value in sorted(settings.items())))
    print()

    by_commit: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        label = row["commit"] + ("+" if row.get("dirty") else "")
        by_commit.setdefault(label, []).append(row)
    # Newest first; unknown commits fall back to measurement time.
    labels = sorted(by_commit,
                    key=lambda label: (order.get(label.rstrip("+")[:7], 0),
                                       max(r["at"] for r in by_commit[label])),
                    reverse=True)[:columns]

    def line(label: str, cells: list[str]) -> None:
        # Space-joined so a full-width cell stays separated.
        print((f"{label:<{LABEL_WIDTH}}"
               + " ".join(f"{text:<{COLUMN_WIDTH - 1}}" for text in cells)).rstrip())

    line("", [f"{label}" for label in labels])
    line("", [max(by_commit[label], key=lambda r: r["at"])["at"][5:10]
              for label in labels])
    line("", [f"n={len(by_commit[label])}" for label in labels])

    def row_for_path(label: str, path: tuple[str, ...]) -> None:
        # Skip fields no row has (older rows lack busy wall and idle fraction).
        cells = [cell(series(by_commit[c], path)) for c in labels]
        if any(cells):
            line(label, cells)

    row_for_path("evals/s", ("evals_per_s",))
    line("Δ evals/s", [delta(series(by_commit[new], ("evals_per_s",)),
                            series(by_commit[old], ("evals_per_s",)))
                       for new, old in zip(labels, labels[1:])])
    row_for_path("ms/eval", ("ms_per_eval",))
    row_for_path("busy wall s", ("busy_wall_s",))
    row_for_path("idle fraction", ("idle_fraction",))
    row_for_path("peak memory MB", ("peak_memory_mb",))
    stages: list[str] = []
    for row in rows:
        stages += [key for key in row.get("stages_ms", {}) if key not in stages]
    for stage in stages:
        row_for_path("  " + stage, ("stages_ms", stage))
    row_for_path("evals", ("evals",))
    print()


def do_table(_args: argparse.Namespace | None = None) -> int:
    rows = load_rows()
    if not rows:
        print(f"No rows in {LEDGER.name} yet.\n"
              "Every search that finishes adds one; ./ri bench run wsclean "
              "runs the controlled one.")
        return 0
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(group_key(row), []).append(row)
    width = shutil.get_terminal_size((100, 24)).columns
    columns = max(2, (width - LABEL_WIDTH) // COLUMN_WIDTH)
    order = commit_order()
    print(f"{LEDGER.name}: {plural(len(rows), 'row')}, "
          f"{plural(len(grouped), 'group')}\n")
    # Presets first: regressions are judged on controlled runs.
    for key in sorted(grouped, key=lambda k: (k[1] == "custom", -len(grouped[k]))):
        print_group(key, grouped[key], columns, order)
    return 0


# --- self-check --------------------------------------------------------------


def self_check() -> None:
    global LEDGER

    assert machine_id() == machine_id(), "machine id must be stable"
    assert len(machine_id()) == 8, machine_id()

    median, error = stat([10.0, 12.0])
    assert median == 11.0 and abs(error - 0.657) < 1e-3, (median, error)
    assert stat([10.0]) == (10.0, None)
    four = stat([10.0, 11.0, 11.0, 12.0])[1]
    assert four is not None and four < error, (four, error)
    assert stat([100.0, 100.0, 100.0, 1000.0])[0] == 100.0
    # A cell that exactly fills its column must not run into the next one.
    assert len(cell([0.4656, 0.4600])) < COLUMN_WIDTH, cell([0.4656, 0.4600])

    assert [arm_for(n, ["A", "B"]) for n in range(5)] == ["A", "A", "B", "A", "B"]
    assert [arm_for(n, [None]) for n in range(3)] == [None, None, None]

    assert delta([12.0], [10.0]) == "+20.0%", delta([12.0], [10.0])
    assert delta([10.0], []) == "", "a missing side has no delta"
    assert not delta([12.0], [10.0]).endswith("*")
    assert delta([12.0, 12.1], [10.0, 10.1]).endswith("*")
    assert not delta([10.0, 1000.0], [1.0, 100.0]).endswith("*")

    assert series([{"stages_ms": {"simulate": 3.0}}], ("stages_ms", "simulate")) == [3.0]
    assert series([{"stages_ms": {}}], ("stages_ms", "simulate")) == []
    assert series([{"ms_per_eval": None}], ("ms_per_eval",)) == []

    defined = presets()
    assert "default" in defined, defined
    for imager in ("wsclean", "r2d2"):
        settings = preset_settings("default", imager)
        assert preset_for(settings, imager) == "default", settings
        assert preset_for({**settings, "NS_NLIVE": "999"}, imager) == "custom"
        throughput = preset_settings("throughput", imager)
        assert throughput["NS_SYNCHRONOUS"] == "0", throughput
        assert preset_for(throughput, imager) == "throughput", throughput
        production = preset_settings("production", imager)
        assert production["NS_NLIVE"] == "150", production
        assert production["NS_NUM_REPEATS"] == "15", production
        assert production["NS_MAX_NDEAD"] == "-1", production
        assert production["NS_SYNCHRONOUS"] == "0", production
        assert preset_for(production, imager) == "production", production
    # Extra unpinned keys (NS_MPI_PROCS is host-derived) must not break a match.
    assert preset_for({**preset_settings("default", "wsclean"),
                       "NS_MPI_PROCS": "3"}, "wsclean") == "default"
    assert preset_for({}, "wsclean") == "custom"

    timeout = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                               start_new_session=True)
    try:
        try:
            timeout.wait(timeout=0.01)
            raise AssertionError("timeout self-check child finished unexpectedly")
        except subprocess.TimeoutExpired:
            os.killpg(timeout.pid, signal.SIGTERM)
            timeout.wait(timeout=5)
    finally:
        if timeout.poll() is None:
            os.killpg(timeout.pid, signal.SIGKILL)
            timeout.wait()

    guard = argparse.ArgumentParser()
    for probe, expected in ((["NS_WSCLEAN_MGAIN", "0.8", "0.9"], True),
                            (["NS_SEED", "1", "2"], False)):
        try:
            validate_run(guard, argparse.Namespace(
                repeat=1, timeout=None, interleave=probe, mpi_procs=None,
                allow_oversubscription=False))
            accepted = True
        except SystemExit:
            accepted = False
        assert accepted is expected, probe

    import tempfile

    with tempfile.TemporaryDirectory() as raw:
        env_dir = Path(raw) / "env"
        env_dir.mkdir()
        (env_dir / "run.env").write_text("NS_METRIC=total_rms_jy\\ -\\ 0.5\\ *\\ snr\n")
        assert read_run_env(env_dir)["NS_METRIC"] == "total_rms_jy - 0.5 * snr"

        run = Path(raw) / "wsclean-vlaa-20260101T000000Z"
        run.mkdir()
        assert row_for(run) is None, "a run outside results/nested-sampling"

        ledger, LEDGER = LEDGER, Path(raw) / "benchmarks.jsonl"
        try:
            LEDGER.write_text(json.dumps({
                "at": "2026-01-01T00:00:00Z", "commit": "aaaaaaa", "dirty": False,
                "machine": "1234abcd", "host": "h", "imager": "wsclean",
                "preset": "default", "run": "r", "evals": 100, "wall_s": 1.0,
                "evals_per_s": 100.0, "ms_per_eval": 140.0,
                "peak_memory_mb": 256.0,
                "stages_ms": {"simulate": 40.0}, "settings": {"NS_NLIVE": "8"},
                "busy_wall_s": 0.9, "idle_fraction": 0.1,
            }) + "\nnot json\n")
            rows = load_rows()
            assert len(rows) == 1, rows
            do_table()
        finally:
            LEDGER = ledger

    print("OK: benchmark ledger")


def validate_run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject oversubscription and interleaved settings outside WORKLOAD_KEYS,
    which would file both arms in one cell."""
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be greater than 0")
    if args.interleave and args.interleave[0] not in WORKLOAD_KEYS:
        # Image ids are derived from the build, not settable.
        settable = [key for key in WORKLOAD_KEYS if not key.endswith("_IMAGE_ID")]
        parser.error(f"--interleave {args.interleave[0]} is not one of the "
                     f"settings the ledger groups by: {', '.join(settable)}")
    ranks = [args.mpi_procs] if args.mpi_procs is not None else []
    if args.interleave and args.interleave[0] == "NS_MPI_PROCS":
        try:
            ranks += [int(value) for value in args.interleave[1:]]
        except ValueError:
            parser.error("interleaved NS_MPI_PROCS values must be whole numbers")
    if any(rank < 1 for rank in ranks):
        parser.error("MPI worker counts must be at least 1")
    # Open MPI reports this as a slot error minutes into a probe otherwise.
    available = available_cpu_count()
    if ranks and not args.allow_oversubscription and max(ranks) > available:
        parser.error(f"MPI worker count cannot exceed {available} available "
                     "CPU slots without --allow-oversubscription")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-check", action="store_true", help=argparse.SUPPRESS)
    subs = parser.add_subparsers(metavar="<command>")

    record = subs.add_parser("record", help="append one row for a finished run")
    record.add_argument("run", help="run directory or its name")
    record.set_defaults(handler=do_record)

    run = subs.add_parser("run", help="run a preset's controlled search")
    run.add_argument("imager", choices=("wsclean", "r2d2"))
    run.add_argument("--preset", default="default")
    run.add_argument("--repeat", type=int, default=1)
    run.add_argument("--timeout", type=float, metavar="SECONDS",
                     help="stop the whole benchmark, including its process tree, after this time")
    run.add_argument("--mpi-procs", type=int, metavar="N",
                     help="override MPI worker count for rank-scaling probes")
    run.add_argument("--omp-threads", type=int, metavar="N",
                     help="override per-rank R2D2 OpenMP/BLAS threads")
    run.add_argument("--interleave", nargs=3, metavar=("SETTING", "A", "B"),
                     help="alternate one workload setting between two values; "
                          "--repeat is per arm")
    run.add_argument("--allow-oversubscription", action="store_true",
                     help="allow MPI counts above CPU affinity for explicit probes")
    run.set_defaults(handler=do_run)

    args = parser.parse_args()
    if getattr(args, "handler", None) is do_run:
        validate_run(parser, args)

    if args.self_check:
        self_check()
        return 0
    return getattr(args, "handler", do_table)(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        # `./ri bench | head` is normal; point stdout at /dev/null so the exit
        # flush does not raise again.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
