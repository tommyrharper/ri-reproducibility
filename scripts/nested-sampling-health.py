#!/usr/bin/env python3
"""Report run health and forecast; see ``docs/run-health.md``."""

from __future__ import annotations

import argparse
import bisect
import calendar
import json
import math
import os
import re
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

NESTED_SAMPLING_DIR = Path("results/nested-sampling")

RANK_COMMAND = re.compile(r"\S*python[\d.]*\s+\S*polychord_\w+\.py\b")

# A worker pool's shell names its FIFO directory, `<run dir>/.<worker>-workers`,
# as its last argument (start-sidecars.sh, and the same rule in rank-budget.sh).
POOL_COMMAND = re.compile(r"/\.[a-z0-9]+-workers$")

RUN_SCRIPT_COMMAND = re.compile(r"run-nested-sampling[\w-]*\.sh\b")

ERROR_LINE = re.compile(r"Traceback|Error|Exception|FATAL", re.IGNORECASE)

FAILURE_OBJECTIVE_MARKER = '"objective": 100.0'

WALL_SECONDS_PATTERN = re.compile(r'"wall_seconds":\s*([0-9.eE+-]+)')
PEAK_MEMORY_PATTERN = re.compile(r'"peak_memory_bytes":\s*([0-9.eE+-]+)')

DEFAULT_STALE_SECONDS = 600.0

SPIN_IDLE_SECONDS = 60.0

RATE_WINDOW = 50
RATE_WINDOW_DIVISOR = 10
RATE_WINDOW_MAX_SECONDS = 1800.0
RATE_DIVERGENCE_FACTOR = 2.0

MIN_RATE_SPAN_SECONDS = 1.0

RECENT_FAILURE_FRACTION = 0.5

HISTORY_BUCKETS = 20
HISTORY_LEVELS = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
HISTORY_EMPTY = "\u00b7"

STALL_GAP_FACTOR = 10.0
STALL_COST_FACTOR = 3.0
MIN_STALL_GAP_SECONDS = 2.0

STALL_WATCHDOG_POLL_SECONDS = 60.0

RESTART_STAMP_SECONDS = 1.0

RETRY_RESET_SECONDS = 1800.0

HEADROOM_MB = 4096

PAGED_OUT_MB = 200

MEMORY_STALL_PERCENT = 5.0

DISK_SAMPLE = 20

TERMINATION_EVIDENCE_RATIO = 1.2e-4


def _clock_seconds(field: str) -> float | None:
    match = re.fullmatch(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+(?:\.\d+)?)", field.strip())
    if not match:
        return None
    days, hours, minutes, seconds = match.groups()
    return (
        float(days or 0) * 86400
        + float(hours or 0) * 3600
        + float(minutes) * 60
        + float(seconds)
    )


def _parse_ps_rows(lines: list[str]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for line in lines:
        fields = line.split(None, 6)
        if len(fields) < 7 or not fields[0].isdigit():
            continue
        pid, ppid, state, etime, cpu, rss, args = fields
        rows.append({
            "pid": int(pid),
            "ppid": int(ppid) if ppid.isdigit() else 0,
            "alive": state[:1] != "Z",
            "elapsed_seconds": _clock_seconds(etime),
            "cpu_seconds": _clock_seconds(cpu),
            "rss_mb": int(rss) // 1024 if rss.isdigit() else 0,
            "args": args,
        })
    return rows


def process_table() -> list[dict[str, object]]:
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,state=,etime=,time=,rss=,args="],
            capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return _parse_ps_rows(out.splitlines())


def queued_jobs() -> dict[str, str]:
    """Run name -> job state for the jobs this site's scheduler holds.

    A site that submits names a job after its run directory, and the job's
    processes are on a node this host cannot see (scripts/lib/sites.py).
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
    from sites import queued_jobs as site_queued_jobs

    return site_queued_jobs()


def meminfo_mb(key: str) -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith(f"{key}:"):
                return int(line.split()[1]) // 1024
    except OSError:
        return _meminfo_mb_macos(key) if sys.platform == "darwin" else None
    except (ValueError, IndexError):
        return None


def _sysctl(name: str) -> str | None:
    try:
        return subprocess.run(["sysctl", "-n", name], capture_output=True,
                               text=True, check=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _vm_stat_pages() -> dict[str, int] | None:
    try:
        out = subprocess.run(["vm_stat"], capture_output=True, text=True,
                              check=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    pages = {}
    for line in out.splitlines():
        name, sep, rest = line.partition(":")
        digits = rest.strip().rstrip(".")
        if sep and digits.isdigit():
            pages[name.strip()] = int(digits)
    return pages


def _meminfo_mb_macos(key: str) -> int | None:
    if key == "MemTotal":
        total = _sysctl("hw.memsize")
        return int(total) // 1024 // 1024 if total and total.isdigit() else None
    if key == "MemAvailable":
        pages, page_size = _vm_stat_pages(), _sysctl("hw.pagesize")
        if not pages or not page_size or not page_size.isdigit():
            return None
        free_pages = sum(pages.get(k, 0) for k in
                          ("Pages free", "Pages inactive", "Pages speculative"))
        return free_pages * int(page_size) // 1024 // 1024
    if key in ("SwapTotal", "SwapFree"):
        usage = _sysctl("vm.swapusage")
        match = usage and re.search(
            rf"{'total' if key == 'SwapTotal' else 'free'}\s*=\s*([\d.]+)([MG])", usage)
        if not match:
            return None
        value, unit = float(match.group(1)), match.group(2)
        return int(value * 1024) if unit == "G" else int(value)
    return None


def load_average() -> tuple[float, float, float] | None:
    try:
        return os.getloadavg()
    except (OSError, AttributeError):
        return None


def pressure(resource: str) -> dict[str, float] | None:
    try:
        line = next(row for row in
                    Path(f"/proc/pressure/{resource}").read_text().splitlines()
                    if row.startswith("some "))
    except (OSError, StopIteration):
        return None
    fields = dict(f.split("=", 1) for f in line.split()[1:] if "=" in f)
    try:
        return {k: float(fields[k]) for k in ("avg60", "avg300")}
    except (KeyError, ValueError):
        return None


def swap_mb(pids: list[int]) -> dict[int, int]:
    swapped: dict[int, int] = {}
    for pid in pids:
        try:
            for line in Path(f"/proc/{pid}/status").read_text().splitlines():
                if line.startswith("VmSwap:"):
                    swapped[pid] = int(line.split()[1]) // 1024
                    break
        except (OSError, ValueError, IndexError):
            continue
    return swapped


def read_run_env(run_dir: Path) -> dict[str, str]:
    try:
        text = (run_dir / "run.env").read_text()
    except OSError:
        return {}
    return {name.strip(): raw.strip().strip("'").replace("'\\''", "'")
            for line in text.splitlines() if "=" in line
            for name, raw in [line.split("=", 1)]}


def summary_is_complete(run_dir: Path) -> bool:
    try:
        with open(run_dir / "summary.json", "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 64))
            tail = f.read().decode("utf-8", "replace").rstrip()
            return tail.rpartition("\n")[2] in ("}", "{}")
    except OSError:
        return False


def stage(run_dir: Path) -> str:
    if summary_is_complete(run_dir):
        return "finished"
    chains = run_dir / "chains"
    if any(chains.glob("*.resume")):
        return "sampling"
    if any(chains.glob("*_phys_live.txt")):
        return "generating initial live points"
    return "starting up"


def _bucket(times: list[float],
            values: list[float]) -> tuple[list[float], float] | None:
    if len(times) < 2 * HISTORY_BUCKETS:
        return None
    span = times[-1] - times[0]
    if span < HISTORY_BUCKETS * MIN_RATE_SPAN_SECONDS:
        return None
    width = span / HISTORY_BUCKETS
    sums = [0.0] * HISTORY_BUCKETS
    for when, value in zip(times, values):
        sums[min(HISTORY_BUCKETS - 1, int((when - times[0]) / width))] += value
    return sums, width


def history(times: list[float]) -> dict[str, object] | None:
    binned = _bucket(times, [1.0] * len(times))
    if binned is None:
        return None
    sums, width = binned
    counts = [int(c) for c in sums]  # _bucket sums floats; these are tallies
    peak = max(counts)
    return {
        # Scaled to the run's own peak: it answers "what changed".
        "bar": "".join(HISTORY_EMPTY if c == 0
                       else HISTORY_LEVELS[(c * len(HISTORY_LEVELS) - 1) // peak]
                       for c in counts),
        "low_per_minute": min(counts) * 60 / width,
        "high_per_minute": peak * 60 / width,
        "bucket_seconds": width,
    }


def occupancy(times: list[float], costs: list[float | None],
              procs: int) -> dict[str, object] | None:
    if procs <= 0 or not any(c is not None for c in costs):
        return None
    binned = _bucket(times, [c or 0.0 for c in costs])
    if binned is None:
        return None
    seconds, width = binned
    # Clamped: an evaluation counts in the slice it finished in, though part of
    # its cost fell in the one before.
    fractions = [min(s / (width * procs), 1.0) for s in seconds]
    return {
        "bar": "".join(HISTORY_EMPTY if f == 0 else
                       HISTORY_LEVELS[min(int(f * len(HISTORY_LEVELS)),
                                          len(HISTORY_LEVELS) - 1)]
                       for f in fractions),
        "low_fraction": min(fractions),
        "high_fraction": max(fractions),
        "ranks": procs,
        "bucket_seconds": width,
    }


def _evaluation_bytes(eval_dir: Path) -> int:
    """An evaluation's dir and, from round 92, the record file beside it."""
    try:
        record = os.stat(f"{eval_dir}.json").st_blocks * 512
    except OSError:
        record = 0
    return _dir_bytes(eval_dir) + record


def _dir_bytes(path: Path) -> int:
    total = 0
    stack = [path]
    while stack:
        try:
            entries = list(os.scandir(stack.pop()))
        except OSError:
            continue  # swept, or being written as this walks
        for entry in entries:
            try:
                total += entry.stat(follow_symlinks=False).st_blocks * 512
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
            except OSError:
                continue
    return total


def free_bytes(path: Path) -> tuple[int, int] | None:
    try:
        fs = os.statvfs(path)
    except (OSError, AttributeError):
        return None
    return fs.f_bavail * fs.f_frsize, fs.f_blocks * fs.f_frsize


class Evaluation(NamedTuple):
    when: float
    failed: bool
    path: Path
    wall_seconds: float | None
    peak_memory_bytes: float | None


# Lustre reads are latency-bound, not CPU-bound: a fixed pool, never sized
# from the core count (login nodes have a few CPUs to share).
RECORD_READ_THREADS = 32

ENDED_EPOCH_PATTERN = re.compile(r'"ended_epoch":\s*([0-9.eE+-]+)')


def packed_records(evaluations: Path) -> dict[str, tuple[float, str]]:
    """{name: (when it ended, record text)} from evaluations/records.jsonl,
    and before it a multi-node run's records.<host>.jsonl (round 290),
    without a torn last line if a killed writer left one."""
    packed = {}
    for path in [*sorted(evaluations.glob("records.*.jsonl")), evaluations / "records.jsonl"]:
        try:
            data = path.read_bytes()
            fallback = path.stat().st_mtime
        except OSError:
            continue
        for line in data[:data.rfind(b"\n") + 1].decode(errors="replace").splitlines():
            name, tab, text = line.partition("\t")
            if tab:
                ended = ENDED_EPOCH_PATTERN.search(text)
                packed[name] = (float(ended.group(1)) if ended else fallback, text)
    return packed


def evaluation_scan(run_dir: Path, procs: int = 0,
                    checkpoint: float | None = None) -> dict[str, object]:
    evaluations = run_dir / "evaluations"
    records: list[Evaluation] = []
    wedged_lines = 0
    # A record is eval-*.json beside the dir of what the evaluation keeps
    # (round 92), or eval-*/metrics.json in runs from before; a dir with
    # neither is in flight, or a leftover the next run will sweep.
    try:
        listed = list(os.scandir(evaluations))
    except OSError:
        listed = []
    flat = {e.name.removesuffix(".json") for e in listed
            if e.name.startswith("eval-") and e.name.endswith(".json")}
    dirs = {e.name for e in listed if e.name.startswith("eval-") and e.is_dir()}
    # Records packed into records.jsonl (round 93) by a finish or a resume:
    # a `name<TAB>record` line each, timed by the record's own end.
    packed = packed_records(evaluations)

    def _read(name: str) -> tuple[Evaluation | None, int]:
        entry = evaluations / name
        metrics = evaluations / f"{name}.json" if name in flat else entry / "metrics.json"
        record = None
        try:
            if name in packed and name not in flat:
                when, text = packed[name]
            else:
                when, text = metrics.stat().st_mtime, metrics.read_text()
        except OSError:
            pass  # in flight, or a leftover the next run will sweep
        else:
            cost = WALL_SECONDS_PATTERN.search(text)
            peak = PEAK_MEMORY_PATTERN.search(text)
            record = Evaluation(
                when, FAILURE_OBJECTIVE_MARKER in text, entry,
                float(cost.group(1)) if cost else None,
                float(peak.group(1)) if peak else None)
        if name not in dirs:
            return record, 0
        try:
            return record, len((entry / "meqserver-wedged.log").read_text().splitlines())
        except OSError:
            return record, 0

    # Threaded like common.py's record reader: serially, a cold Lustre
    # record cost ~34ms here, so a 20k-record live run took minutes to
    # report; 32 threads bring it under 1ms a record (round 116).
    names = flat | dirs | packed.keys()
    directories = len(names)
    with ThreadPoolExecutor(RECORD_READ_THREADS) as pool:
        for record, wedged in pool.map(_read, names):
            if record is not None:
                records.append(record)
            wedged_lines += wedged
    records.sort()
    times = [r.when for r in records]
    failed = sum(1 for r in records if r.failed)
    recent_failed = (sum(1 for r in records[-RATE_WINDOW:] if r.failed)
                     if len(records) >= RATE_WINDOW else None)
    gaps = [b - a for a, b in zip(times, times[1:])]
    threshold = MIN_STALL_GAP_SECONDS
    if gaps:
        threshold = max(threshold, STALL_GAP_FACTOR * statistics.median(gaps))
    imaging_costs = [r.wall_seconds for r in records if r.wall_seconds is not None]
    if imaging_costs:
        threshold = max(threshold, STALL_COST_FACTOR * statistics.median(imaging_costs))
    # Restart downtime is excluded from stall gaps and rates. Match one second
    # early: restart stamps are whole seconds, mtimes fractional.
    downtime = restart_times(run_dir)
    explained = [gap > threshold
                 and any(start - RESTART_STAMP_SECONDS <= t <= start + gap for t in downtime)
                 for start, gap in zip(times, gaps)]
    stalls = [gap for gap, skip in zip(gaps, explained)
              if gap > threshold and not skip]
    down_seconds = sum(gap for gap, skip in zip(gaps, explained) if skip)

    def _elapsed(lo: int) -> float:
        if len(times) - lo < 2:
            return 0.0
        return (times[-1] - times[lo]
                - sum(gap for gap, skip in zip(gaps[lo:], explained[lo:]) if skip))

    span = _elapsed(0)

    # Compare completed-evaluation rates over bounded evaluation/time windows;
    # idle checks cover stalls after the last completed evaluation.
    recent_rate, slowdown, recent_span = None, None, None
    window = max(RATE_WINDOW, len(times) // RATE_WINDOW_DIVISOR)
    if len(times) >= 2 * window:
        recent_times = times[-window:]
        # Capped, but never below RATE_WINDOW evaluations.
        cutoff = times[-1] - RATE_WINDOW_MAX_SECONDS
        capped = [t for t in recent_times if t >= cutoff]
        if len(capped) >= RATE_WINDOW:
            recent_times = capped
        # Through _elapsed so downtime comes out of this window as out of the span.
        recent_span = _elapsed(len(times) - len(recent_times))
        overall_rate = len(times) * 60 / span if span > 0 else None
        if recent_span > 0 and overall_rate:
            recent_rate = len(recent_times) * 60 / recent_span
            slowdown = overall_rate / recent_rate if recent_rate > 0 else None

    # Median cost handles parameter-dependent evaluation time.
    def _median(rows: list[Evaluation], field: str) -> float | None:
        seen = [v for v in (getattr(r, field) for r in rows) if v is not None]
        return statistics.median(seen) if seen else None

    # Occupancy is total imaging time / running time, excluding restart gaps.
    def _duty(rows: list[Evaluation], elapsed: float) -> float | None:
        if len(rows) < 2 or elapsed < MIN_RATE_SPAN_SECONDS:
            return None
        return sum(r.wall_seconds for r in rows if r.wall_seconds is not None) / elapsed

    cost, recent_cost = _median(records, "wall_seconds"), None
    # Peak memory varies with sampled parameters and drives rank budgeting.
    peak_memory = _median(records, "peak_memory_bytes")
    recent_peak_memory = None
    busy_ranks, recent_busy_ranks = _duty(records, span), None
    if span >= MIN_RATE_SPAN_SECONDS and len(gaps) >= 2 * RATE_WINDOW:
        recent_cost = _median(records[-RATE_WINDOW:], "wall_seconds")
        recent_peak_memory = _median(records[-RATE_WINDOW:], "peak_memory_bytes")
        # +1: RATE_WINDOW records span RATE_WINDOW - 1 gaps.
        recent_busy_ranks = _duty(records[-RATE_WINDOW:],
                                  _elapsed(len(gaps) + 1 - RATE_WINDOW))

    # Sample across the run: parameter-dependent sizes drift as sampling narrows;
    # deterministic strides keep unchanged readings stable.
    stride = max(1, len(records) // DISK_SAMPLE)
    sample = [r.path for r in records[::stride]]
    per_evaluation = (statistics.mean(_evaluation_bytes(where) for where in sample)
                      if sample else None)
    rate = (len(times) * 60 / span if span >= MIN_RATE_SPAN_SECONDS else None)

    # A resume loses evaluations after the checkpoint: they are re-imaged over
    # different proposals (see docs/run-health.md, "at risk").
    banked = bisect.bisect_right(times, checkpoint) if checkpoint else len(times)
    at_risk_seconds = None
    if checkpoint and len(times) > banked:
        # To the last evaluation, not now, minus downtime, so a stopped run's
        # figure does not grow.
        at_risk_seconds = (times[-1] - checkpoint
                           - sum(gap for start, gap, skip in zip(times, gaps, explained)
                                 if skip and start >= checkpoint))

    return {
        "completed": len(times),
        "completed_by_checkpoint": banked,
        "at_risk": len(times) - banked if checkpoint else 0,
        "at_risk_seconds": at_risk_seconds,
        "in_flight": directories - len(times),
        "failed": failed,
        "last_activity_seconds": time.time() - times[-1] if times else None,
        "span_seconds": span,
        "downtime_seconds": down_seconds,
        "recent_failed": recent_failed,
        "evals_per_minute": rate,
        "recent_evals_per_minute": recent_rate,
        "recent_span_seconds": recent_span,
        "seconds_per_evaluation": cost,
        "recent_seconds_per_evaluation": recent_cost,
        "peak_memory_bytes": peak_memory,
        "recent_peak_memory_bytes": recent_peak_memory,
        "busy_ranks": busy_ranks,
        "recent_busy_ranks": recent_busy_ranks,
        "bytes_per_evaluation": per_evaluation,
        "disk_bytes": per_evaluation * len(times) if per_evaluation else None,
        "disk_bytes_per_hour": (per_evaluation * rate * 60
                                if per_evaluation and rate else None),
        "history": history(times),
        "occupancy": occupancy(times, [r.wall_seconds for r in records], procs),
        "slowdown_factor": slowdown,
        "stall_threshold_seconds": threshold,
        "stall_count": len(stalls),
        "stall_seconds": sum(stalls),
        "stall_fraction": sum(stalls) / span if span > 0 else 0.0,
        "meqserver_wedges": wedged_lines,
    }


def restarts(run_dir: Path) -> list[str]:
    try:
        return [line for line in
                (run_dir / "restarts.log").read_text(errors="replace").splitlines()
                if line.strip()]
    except OSError:
        return []


def restart_stamp(line: str) -> float | None:
    try:
        return calendar.timegm(time.strptime(line.split()[0], "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, IndexError):
        return None


def restart_times(run_dir: Path) -> list[float]:
    return [when for when in map(restart_stamp, restarts(run_dir)) if when is not None]


def restart_budget(run_dir: Path, retries: int | None,
                   lines: list[str], now: float) -> dict[str, int] | None:
    if retries is None:
        return None
    try:
        boundary = (run_dir / "run.env").stat().st_mtime
    except OSError:
        return None
    used = 0
    for line in lines:
        when = restart_stamp(line)
        if when is None:
            continue
        if " resumed " in line:
            # `./ri resume` starts its own run_with_retries at attempt 0.
            used, boundary = 0, when
            continue
        if when - boundary >= RETRY_RESET_SECONDS:
            used = 0
        used, boundary = used + 1, when
    # The running attempt earns its reset once it clears the window: the loop
    # checks elapsed time before the budget.
    if now - boundary >= RETRY_RESET_SECONDS:
        used = 0
    return {"limit": retries, "used": min(used, retries),
            "left": max(retries - used, 0)}


def log_tail(run_dir: Path) -> dict[str, object] | None:
    path = run_dir / "run.log"
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            # Room for every rank's traceback (one crash: 15 in 18KB).
            handle.seek(max(0, handle.tell() - 65536))
            lines = [line.strip() for line in
                     handle.read().decode("utf-8", "replace").splitlines() if line.strip()]
    except OSError:
        return None
    if not lines:
        return None
    errors = [line for line in lines if ERROR_LINE.search(line)]
    line = errors[-1] if errors else lines[-1]
    return {"line": line, "occurrences": lines.count(line), "is_error": bool(errors)}


def dead_points(run_dir: Path) -> tuple[int, float | None]:
    for path in (run_dir / "chains").glob("*_dead-birth.txt"):
        try:
            return sum(1 for _ in path.open()), path.stat().st_mtime
        except OSError:
            return 0, None
    return 0, None


def dead_points_now(dead: int, completed: int, banked: int) -> int:
    since = completed - banked
    if dead <= 0 or banked <= 0 or since <= 0:
        return dead
    return dead + round(since * dead / banked)


def _setting(run_env: dict[str, str], key: str) -> int | None:
    raw = run_env.get(key, "")
    return int(raw) if raw.lstrip("-").isdigit() else None


def total_ranks(run_env: dict[str, str]) -> int | None:
    """The search's ranks: run.env's NS_MPI_PROCS is per node, and NS_NODES is
    there only when above 1 (round 288), so a 2 x 38 run is 76, not 38."""
    procs = _setting(run_env, "NS_MPI_PROCS")
    return procs * max(_setting(run_env, "NS_NODES") or 1, 1) if procs else None


def sampler_stats(run_dir: Path) -> dict[str, object] | None:
    for path in (run_dir / "chains").glob("*.stats"):
        try:
            text = path.read_text()
        except OSError:
            return None
        found: dict[str, object] = {}
        # Global evidence; per-cluster ones below are `log(Z_1)` etc.
        match = re.search(r"^log\(Z\)\s*=\s*(\S+)\s*\+/-\s*(\S+)", text, re.MULTILINE)
        if match:
            try:
                found["log_z"] = float(match.group(1))
                found["log_z_error"] = float(match.group(2))
            except ValueError:
                pass
        for key in ("ndead", "nlive", "nlike"):
            hit = re.search(rf"^\s*{key}:\s*(\d+)", text, re.MULTILINE)
            if hit:
                found[key] = int(hit.group(1))
        return found or None
    return None


def live_loglikelihoods(run_dir: Path) -> list[float]:
    for path in (run_dir / "chains").glob("*_phys_live.txt"):
        try:
            return [float(line.split()[-1]) for line in path.read_text().splitlines()
                    if line.strip()]
        except (OSError, ValueError, IndexError):
            return []
    return []


def evidence_forecast(run_dir: Path, stats: dict[str, object] | None,
                      nlive: int | None, max_ndead: int | None,
                      ndead_now: int | None = None) -> dict[str, object] | None:
    if not stats or "ndead" not in stats or not nlive:
        return None
    ndead = int(stats["ndead"])
    if max_ndead is not None and max_ndead > 0:
        total, estimated = max_ndead, False
    else:
        live = live_loglikelihoods(run_dir)
        # Before the first e-fold the live set is still the prior, so the
        # forecast would be a constant, nlive*ln(1/ratio).
        if "log_z" not in stats or not live or ndead < nlive:
            return None
        # Shifted by the peak before exponentiating so the mean cannot overflow.
        peak = max(live)
        log_z_live = (-ndead / nlive + peak
                      + math.log(sum(math.exp(x - peak) for x in live) / len(live)))
        remaining = nlive * (log_z_live - float(stats["log_z"])
                             - math.log(TERMINATION_EVIDENCE_RATIO))
        total, estimated = ndead + max(0, round(remaining)), True
    now = ndead if ndead_now is None else max(ndead, min(ndead_now, total))
    return {
        "total_dead_points": total,
        "dead_points": ndead,
        "dead_points_now": now,
        "fraction": min(1.0, now / total) if total > 0 else None,
        "estimated": estimated,
    }


def run_processes(run_dir: Path, processes: list[dict[str, object]]) -> list[dict[str, object]]:
    marker = str(run_dir.resolve())
    mine = own_process_tree(processes)
    return [p for p in processes if p["alive"] and marker in str(p["args"])
            and int(p["pid"]) not in mine]


def supervised(owned: list[dict[str, object]],
               processes: list[dict[str, object]]) -> bool | None:
    pools = [p for p in owned if POOL_COMMAND.search(str(p["args"]))]
    if not pools:
        return None
    alive = {int(p["pid"]): p for p in processes if p["alive"]}
    # A pool's shell sits under the `Apptainer runtime parent` its exec left
    # behind, and that under the run script; the shell's own subshells are one
    # hop further down. A run script that is gone leaves the pool on init or
    # a subreaper, which is not a run script.
    for pool in pools:
        pid = int(pool.get("ppid", 0) or 0)
        for _ in range(4):
            parent = alive.get(pid)
            if parent is None:
                break
            if RUN_SCRIPT_COMMAND.search(str(parent["args"])):
                return True
            pid = int(parent.get("ppid", 0) or 0)
    return False


def own_process_tree(processes: list[dict[str, object]]) -> set[int]:
    parents = {int(p["pid"]): int(p.get("ppid", 0) or 0) for p in processes}
    tree, pid = set(), os.getpid()
    while pid > 1 and pid not in tree:
        tree.add(pid)
        pid = parents.get(pid, 0)
    return tree


def _cpu_seconds(pid: int) -> float | None:
    try:
        # comm may contain spaces and brackets, so skip past the last ") ";
        # from `state` on, utime and stime are fields 11 and 12.
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def _cpu_seconds_from_ps(pids: list[int]) -> dict[int, float]:
    if not pids:
        return {}
    try:
        out = subprocess.run(
            ["ps", "-o", "pid=,time=", "-p", ",".join(str(p) for p in pids)],
            capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return {}
    sampled = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit():
            seconds = _clock_seconds(fields[1])
            if seconds is not None:
                sampled[int(fields[0])] = seconds
    return sampled


def cpu_busy_fractions(pids: list[int]) -> dict[int, float]:
    if not pids:
        return {}
    fine = {pid: _cpu_seconds(pid) for pid in pids}
    if all(v is not None for v in fine.values()):
        # /proc resolves to a percent, so a second is a long enough sample.
        before, interval = fine, 1.0
    else:
        # `ps` counts whole seconds, so sample long enough to beat rounding.
        before, interval = _cpu_seconds_from_ps(pids), 5.0
    time.sleep(interval)
    after = ({pid: _cpu_seconds(pid) for pid in pids} if interval == 1.0
             else _cpu_seconds_from_ps(pids))
    fractions = {}
    for pid in pids:
        start, end = before.get(pid), after.get(pid)
        if start is not None and end is not None:
            fractions[pid] = (end - start) / interval
    return fractions


def spinning_ranks(ranks: list[dict[str, object]], busy: dict[int, float]) -> int:
    return sum(1 for rank in ranks if busy.get(int(rank["pid"]), 0.0) > 0.95)


def is_local_run(run_dir: Path) -> bool:
    return run_dir.resolve().parent == NESTED_SAMPLING_DIR.resolve()


def resume_target(run_dir: Path) -> str:
    return run_dir.name if is_local_run(run_dir) else str(run_dir.resolve())


def describe(run_dir: Path, processes: list[dict[str, object]],
             stale_seconds: float, busy: dict[int, float] | None = None,
             swapped: dict[int, int] | None = None,
             memory_stall_pct: float | None = None,
             jobs: dict[str, str] | None = None) -> dict[str, object]:
    run_env = read_run_env(run_dir)
    dead, checkpoint_time = dead_points(run_dir)
    checkpoint_age = time.time() - checkpoint_time if checkpoint_time else None
    scan = evaluation_scan(run_dir, total_ranks(run_env) or 0,
                           checkpoint_time)
    owned = run_processes(run_dir, processes)
    ranks = [p for p in owned if RANK_COMMAND.match(str(p["args"]))]
    watched = supervised(owned, processes)
    effective_busy = dict(busy or {})
    job = (queued_jobs() if jobs is None else jobs).get(run_dir.resolve().name)
    spinning = spinning_ranks(ranks, effective_busy)
    # RSS double-counts shared pages, but workers hold separate model copies,
    # so the sum is close; overcounting is safe for "can another run fit".
    resident_mb = sum(int(p["rss_mb"]) for p in owned)
    cores_busy = sum(effective_busy.get(int(p["pid"]), 0.0) for p in owned)
    # Not hoisted into main like `busy`: no sample interval to share.
    if swapped is None:
        swapped = swap_mb([int(p["pid"]) for p in owned])
    swapped_mb = sum(swapped.get(int(p["pid"]), 0) for p in owned)
    # More on disk than in memory means it must page back in before working.
    # Self-relative, not a GB threshold: healthy workers keep ~70MB of cold
    # pages swapped, which costs nothing.
    paged_out = [p for p in owned
                 if swapped.get(int(p["pid"]), 0) > max(int(p["rss_mb"]), PAGED_OUT_MB)]
    tail = log_tail(run_dir)
    restarted = restarts(run_dir)
    idle = scan["last_activity_seconds"]
    complete = summary_is_complete(run_dir)

    # Finished and dead runs both stop writing, while new runs may not have
    # written yet. `watched` is the startup signal: the worker pools are up
    # before the ranks and stay up between self-healed restarts, for as long
    # as the run script is alive.
    run_stage = stage(run_dir)
    if complete:
        status = "finished"
    elif ranks:
        status = "stalled" if idle is not None and idle > stale_seconds else "healthy"
    elif job == "PENDING":
        status = "queued"
    elif job is not None:
        # The job is running on a compute node whose processes this login
        # node cannot see; the run directory is on the shared filesystem, so
        # what it has written says whether the run is moving.
        status = ("starting" if run_stage == "starting up"
                  else "stalled" if idle is not None and idle > stale_seconds
                  else "healthy")
    elif watched is not None:
        # Anything already in `chains/` means a self-heal restart, not a fresh
        # start.
        status = "starting" if run_stage == "starting up" else "restarting"
    else:
        status = "stopped"

    # Only for a run still going: a stopped run's remaining points are lost.
    stats = sampler_stats(run_dir)
    forecast = None
    if status in ("healthy", "stalled", "starting", "restarting"):
        forecast = evidence_forecast(
            run_dir, stats, _setting(run_env, "NS_NLIVE"),
            _setting(run_env, "NS_MAX_NDEAD"),
            dead_points_now(int(stats["ndead"]), int(scan["completed"]),
                            int(scan["completed_by_checkpoint"]))
            if stats and "ndead" in stats else None)
    if forecast and float(scan["span_seconds"] or 0) >= MIN_RATE_SPAN_SECONDS:
        # Dead points per second, not evaluations: sampler efficiency between
        # them changes as the search moves.
        now = int(forecast["dead_points_now"])
        left = int(forecast["total_dead_points"]) - now
        rate = now / float(scan["span_seconds"])
        forecast["hours_remaining"] = left / rate / 3600 if rate > 0 else None

    warnings: list[str] = []
    completed = int(scan["completed"])
    failed = int(scan["failed"])
    if completed and failed == completed:
        warnings.append(
            "every evaluation scored FAILURE_OBJECTIVE - the search is exploring a "
            "broken imager, not the parameter space"
        )
    elif failed and failed * 2 >= completed:
        warnings.append(
            f"{failed} of {completed} evaluations scored FAILURE_OBJECTIVE, which "
            "PolyChord maximizes - the run is chasing its own failures"
        )
    # An imager that breaks part-way stays under the overall ratio for hours.
    elif scan["recent_failed"] is not None \
            and int(scan["recent_failed"]) >= RECENT_FAILURE_FRACTION * RATE_WINDOW:
        warnings.append(
            f"{scan['recent_failed']} of the last {RATE_WINDOW} evaluations scored "
            f"FAILURE_OBJECTIVE against {failed} of {completed} over the whole run "
            "- the imager broke part-way through, and the search is now feeding on it"
        )
    if status == "stalled":
        # Say when `_ns_stall_watchdog` will act. Silent for runs whose
        # run.env predates NS_STALL_TIMEOUT: guessing the default would mislead.
        timeout = _setting(run_env, "NS_STALL_TIMEOUT")
        due = ""
        if timeout == 0:
            due = ("; --stall-timeout 0 turned the stall watchdog off, "
                   "so nothing will end this")
        elif timeout and idle is not None:
            # The watchdog polls, so its kill lands within one poll of the
            # timeout; only past that is the watchdog presumed gone.
            if idle < timeout:
                due = ("; the stall watchdog kills and restarts it in "
                       f"{format_elapsed(timeout - idle)}")
            elif idle <= timeout + STALL_WATCHDOG_POLL_SECONDS:
                due = f"; the {timeout}s stall watchdog is due to kill and restart it"
            else:
                due = f"; past its {timeout}s stall watchdog, which has not killed it"
        warnings.append(
            f"no evaluation has landed in {idle:.0f}s while {len(ranks)} ranks "
            f"are still running" + due
        )
    if status == "stopped":
        # run.log answers "why"; older runs have none, hence the plain form.
        ending = ""
        if tail:
            copies = int(tail["occurrences"])
            ending = (f'; run.log ends "{tail["line"]}"'
                      + (f" (x{copies} ranks)" if copies > 1 else ""))
        # "sampling" means a .resume file exists; without one the sampler
        # starts over, reusing scored evaluations via the point cache.
        warnings.append(
            f"stopped before finishing{ending}; "
            + (f"continue it with ./ri resume {resume_target(run_dir)}"
               if run_stage == "sampling" else
               "it has no checkpoint, so the sampler starts over - "
               f"./ri resume {resume_target(run_dir)} reuses the evaluations "
               "already scored and drops the rest")
        )
    # Killed while writing its summary: it needs a rewrite, not a continuation.
    if status == "stopped" and (run_dir / "summary.json").exists():
        warnings.append(
            "its summary.json is half written, so no report, merge or profile can "
            f"read this run - ./ri resume {resume_target(run_dir)} rewrites it from "
            "the evaluations already on disk"
        )
    # The shared TensorRT server dying leaves a GPU search right but at CPU
    # speed (14.9 against 100 evals/s in round 219), and nothing but the rate
    # shows it. The pool parent records it in r2d2-engine.txt.
    if status != "finished":
        engine = run_dir / "r2d2-engine.txt"
        fallback = next((line for line in (engine.read_text(errors="replace").splitlines()
                                           if engine.is_file() else [])
                         if line.startswith("fallback:")), None)
        if fallback:
            warnings.append(
                f"the shared TensorRT server is gone ({fallback[len('fallback: '):]}), so "
                "every forward runs on the CPU at a fraction of the GPU rate; stopping it "
                f"and running ./ri resume {resume_target(run_dir)} starts a new server"
            )
    # A run whose shell was killed keeps going and keeps looking healthy - the
    # one thing it has lost is invisible in every other number here, and only
    # shows up as the crash it never came back from.
    if watched is False:
        warnings.append(
            "the shell that started this run is gone - the run is still going inside "
            "its containers, but nothing is left to restart it if it dies (./ri resume "
            f"{resume_target(run_dir)} after it does) or to remove the sidecars when it stops"
        )
    # All but one (rank 0 is PolyChord's administrator), and only once nothing
    # has landed: a healthy run's spin count swings from 1 to 15 between
    # phases, but no working phase goes a minute with nothing completed.
    if ranks and spinning >= max(1, len(ranks) - 1) and idle is not None \
            and idle > SPIN_IDLE_SECONDS:
        warnings.append(
            f"{spinning} of {len(ranks)} ranks are burning CPU and nothing has "
            f"completed in {idle:.0f}s - the signature of every rank spinning in "
            "one MPI collective"
        )
    # Throughput dips are shown, not warned on: they heal themselves (see
    # docs/run-health.md, "activity"). A tenth, not less: a few percent is
    # ordinary cost spread; the deadlock this catches cost 23-27%.
    if float(scan["stall_fraction"]) > 0.10:
        warnings.append(
            f"{scan['stall_fraction']:.0%} of running time lost to gaps over "
            f"{scan['stall_threshold_seconds']:.0f}s"
        )
    # Warn only while the kernel reports memory stalls; None (no PSI) warns
    # unconditionally. The swapped total stays on `resources` either way.
    if paged_out and (memory_stall_pct is None or memory_stall_pct >= MEMORY_STALL_PERCENT):
        worst = max(paged_out, key=lambda p: swapped.get(int(p["pid"]), 0))
        one = len(paged_out) == 1
        warnings.append(
            f"{len(paged_out)} of this run's {len(owned)} processes "
            f"{'is' if one else 'are'} mostly on disk rather than in memory "
            f"({'' if one else 'worst: '}"
            f"{format_gb(swapped.get(int(worst['pid']), 0) * 1024 ** 2)} swapped against "
            f"{format_gb(int(worst['rss_mb']) * 1024 ** 2)} resident) - the host squeezed "
            "the run, and a paged-out worker reads itself back from disk before it can "
            "image, which costs evaluation time rather than failing"
            + (f"; the host spent {memory_stall_pct:.0f}% of the last five minutes "
               "stalled on memory" if memory_stall_pct is not None else "")
        )
    # Only active runs can exhaust space; compare free space with their horizon.
    space = free_bytes(run_dir)
    per_hour = scan["disk_bytes_per_hour"]
    disk_hours = None
    if space is not None and per_hour \
            and status in ("healthy", "starting", "restarting", "stalled"):
        disk_hours = space[0] / float(per_hour)
        # Use checkpoint forecast when available; otherwise use elapsed age.
        left_hours = (float(forecast["hours_remaining"])
                      if forecast and forecast.get("hours_remaining") else None)
        horizon = (left_hours if left_hours is not None
                   else float(scan["span_seconds"] or 0) / 3600)
        if disk_hours < horizon:
            warnings.append(
                f"{space[0] / 1024 ** 3:.0f}GB free is ~{format_hours(disk_hours)} at this "
                f"run's {float(per_hour) / 1024 ** 3:.1f}GB/hour, against "
                + (f"~{format_hours(horizon)} still to run" if left_hours is not None
                   else f"a run already {format_hours(horizon)} old")
                + " - nothing here prunes evaluations, so the run ends on ENOSPC "
                  "unless space is made"
            )

    return {
        "name": run_dir.name,
        "path": str(run_dir),
        "algorithm": run_env.get("NS_ALGORITHM") or run_dir.name.split("-", 1)[0],
        "status": status,
        "stage": run_stage,
        "settings": run_env,
        "ranks": len(ranks),
        "supervised": watched,
        "ranks_spinning": spinning,
        "processes": len(owned),
        "resident_mb": resident_mb,
        "swapped_mb": swapped_mb,
        "processes_paged_out": len(paged_out),
        "cores_busy": round(cores_busy, 1),
        "host_cores": os.cpu_count(),
        "disk_free_bytes": space[0] if space is not None else None,
        "disk_hours_remaining": disk_hours,
        "dead_points": dead,
        "checkpoint_age_seconds": checkpoint_age,
        "sampler": stats,
        "forecast": forecast,
        "log_tail": tail,
        "restarts": restarted,
        # Only for a run that can still crash: a stopped run's "0 left" would
        # read as why it stopped.
        "restart_budget": (restart_budget(run_dir, _setting(run_env, "NS_RETRIES"),
                                          restarted, time.time())
                           if status in ("healthy", "stalled", "starting", "restarting") else None),
        "warnings": warnings,
        **scan,
        # A rank with scratch builds its evaluation in /dev/shm and puts
        # nothing on the run directory until it is scored (docs/csd3-speed.md,
        # round 14), so a live run has no directories to count. Little's law
        # does it instead: imaging seconds per elapsed second is the number of
        # evaluations held at once. Live runs only - a dead run's leftover
        # directories are the count.
        "in_flight": (max(int(scan["in_flight"]),
                          round(float(scan["recent_busy_ranks"] or scan["busy_ranks"] or 0)))
                      if ranks or job == "RUNNING" else scan["in_flight"]),
        "flying": bool(ranks) or job == "RUNNING",
    }


def host_report() -> dict[str, object]:
    warnings = []
    memory = meminfo_mb("MemAvailable")
    if memory is not None and memory < HEADROOM_MB:
        warnings.append(
            f"{memory}MB available is below the {HEADROOM_MB}MB headroom rank-budget.sh "
            "keeps free; a new run will refuse to size itself"
        )
    # Memory and io pressure: what the shortage costs. cpu pressure is normal
    # on a host run at every core busy.
    memory_pressure = pressure("memory")
    io_pressure = pressure("io")
    memory_stall = memory_pressure["avg300"] if memory_pressure else None
    if memory_stall is not None and memory_stall >= MEMORY_STALL_PERCENT:
        warnings.append(
            f"the host spent {memory_stall:.0f}% of the last five minutes stalled on "
            "memory - runs here are waiting on pages rather than on their imager, and "
            "the fix is fewer ranks or fewer concurrent runs, not a faster imager"
        )
    space = free_bytes(NESTED_SAMPLING_DIR if NESTED_SAMPLING_DIR.exists() else Path("."))
    swap_total = meminfo_mb("SwapTotal")
    swap_free = meminfo_mb("SwapFree")
    return {
        "available_mb": memory,
        "memory_pressure": memory_pressure,
        "io_pressure": io_pressure,
        "memory_stall_percent": memory_stall,
        "total_mb": meminfo_mb("MemTotal"),
        "swap_total_mb": swap_total,
        # Never warned on: used swap may be days old. The per-run paged_out
        # warning is the actionable one.
        "swap_used_mb": (swap_total - swap_free
                         if swap_total is not None and swap_free is not None else None),
        "disk_free_bytes": space[0] if space is not None else None,
        "disk_total_bytes": space[1] if space is not None else None,
        "cores": os.cpu_count(),
        "load_average": load_average(),
        "warnings": warnings,
    }


# --- rendering ---------------------------------------------------------------


# Colour only the status word and warnings, so they stand out. Bold too, for
# palettes where a colour is hard to see.
GREEN, YELLOW, RED, CYAN = "32", "33", "31", "36"
STATUS_COLORS = {"healthy": GREEN, "finished": GREEN, "starting": CYAN,
                 "restarting": CYAN, "queued": CYAN, "stalled": RED, "stopped": RED}


def use_color() -> bool:
    return (sys.stdout.isatty() and not os.environ.get("NO_COLOR")
            and os.environ.get("TERM") != "dumb")


def paint(text: str, code: str | None) -> str:
    return f"\033[1;{code}m{text}\033[0m" if code and use_color() else text


def format_gb(value: float) -> str:
    return (f"{value / 1024 ** 3:.1f}GB" if value >= 1024 ** 3
            else f"{value / 1024 ** 2:.0f}MB")


def format_elapsed(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return format_hours(seconds / 3600)


def format_hours(hours: float) -> str:
    if hours >= 24:
        return f"{int(hours // 24)}d {int(hours % 24)}h"
    return f"{int(hours)}h{int(hours % 1 * 60):02d}m"


def format_clock(hours: float, now: float | None = None) -> str:
    now = time.time() if now is None else now
    end = now + hours * 3600
    # Full date, not tm_yday, which repeats yearly.
    same_day = time.localtime(end)[:3] == time.localtime(now)[:3]
    return time.strftime("%H:%M" if same_day else "%a %H:%M", time.localtime(end))


def render(run: dict[str, object]) -> None:
    # Never HEALTHY over warnings: it is the only status that is a claim, so it
    # becomes RUNNING. The count mirrors the exit status.
    warnings = list(run["warnings"])
    headline = str(run["status"])
    color = STATUS_COLORS.get(headline)
    if warnings:
        if headline == "healthy":
            headline = "running"
        headline += f" - {len(warnings)} warning{'' if len(warnings) == 1 else 's'}"
        # Amber for any warning headline not already red.
        if color != RED:
            color = YELLOW
    print(f"{run['name']}  {run['algorithm']}  {paint(headline.upper(), color)}")
    settings = run["settings"]
    assert isinstance(settings, dict)
    ranks = f"{run['ranks']} ranks"
    if total := total_ranks(settings):
        ranks += f" of {total}"
        if (_setting(settings, "NS_NODES") or 1) > 1:
            # pgrep sees this node's ranks only.
            ranks += f" on {settings['NS_NODES']} nodes"
    if run["ranks_spinning"]:
        ranks += f", {run['ranks_spinning']} busy-waiting"

    idle = run["last_activity_seconds"]
    rate = run["evals_per_minute"]
    slowdown = run["slowdown_factor"]
    # "past" because nlive is the checkpoint cadence, not the jump size (see
    # docs/run-health.md). Only for a run still going.
    next_update = ""
    if run["status"] in ("healthy", "stalled", "starting", "restarting") \
            and settings.get("NS_NLIVE", "").isdigit() \
            and run["checkpoint_age_seconds"] is not None:
        next_update = f", next past ~{int(run['dead_points']) + int(settings['NS_NLIVE'])}"
    lines = [
        # Only for another checkout's run, which could share this one's name.
        *([("path", str(run["path"]))]
          if not is_local_run(Path(str(run["path"]))) else []),
        # Always with its age: PolyChord writes it only every ~nlive points.
        ("stage", f"{run['stage']}, {run['dead_points']} dead points"
                  + (f" as of {format_elapsed(float(run['checkpoint_age_seconds']))} ago"
                     f"{next_update}"
                     if run["checkpoint_age_seconds"] is not None else "")),
        # What a restart would redo (see docs/run-health.md, "at risk"). Not a
        # warning: nothing can be done about it.
        *([("at risk", f"{run['at_risk']} evaluations scored since that checkpoint"
                       + (f", {format_elapsed(float(run['at_risk_seconds']))} of imaging "
                          "a restart would redo"
                          if run["at_risk_seconds"] else ""))]
          if int(run["at_risk"] or 0) and run["status"] != "finished" else []),
        # With no ranks left, unfinished evaluations are abandoned, not in flight.
        ("progress", f"{run['completed']} evaluations, {run['in_flight']} "
                     + ("in flight" if run.get("flying", run["ranks"]) else "abandoned")),
        ("activity", "nothing yet" if idle is None else
                     f"last evaluation {format_elapsed(float(idle))} ago"
                     + (f", {rate:.1f}/min over {format_elapsed(float(run['span_seconds']))}"
                        if rate else "")
                     # The span is running time, so name the downtime.
                     + (f" + {format_elapsed(float(run['downtime_seconds']))} stopped"
                        if rate and float(run["downtime_seconds"] or 0) >= 1 else "")
                     # Only when pace has changed materially. Labelled in time:
                     # the window is a share of the run.
                     + (f" ({run['recent_evals_per_minute']:.1f}/min over the last "
                        f"{format_elapsed(float(run['recent_span_seconds']))})"
                        if slowdown is not None and (
                            float(slowdown) > RATE_DIVERGENCE_FACTOR
                            or float(slowdown) < 1 / RATE_DIVERGENCE_FACTOR) else "")),
    ]
    past = run["history"]
    if past:
        assert isinstance(past, dict)
        lines.append(("history",
                      (f"{past['bar']}  {past['low_per_minute']:.0f}-"
                       f"{past['high_per_minute']:.0f}/min per "
                       f"{format_elapsed(float(past['bucket_seconds']))} slice")))
    cost = run["seconds_per_evaluation"]
    if cost is not None:
        # As a percentage of the ranks the run was given, clamped: an
        # evaluation is banked at the moment it finished while its cost was
        # spent before that, so a window can hold more imaging seconds than it
        # had rank-seconds to spend and the raw ratio would print "23 of 16".
        procs = total_ranks(settings) or (str(run["ranks"]) or "")
        def _busy(value: object) -> str:
            if value is None or not str(procs).isdigit() or int(procs) <= 0:
                return ""
            return f", ranks {min(float(value) / int(procs), 1.0):.0%} busy"
        recent_cost = run["recent_seconds_per_evaluation"]
        changed = ""
        if recent_cost is not None and (
                not (1 / RATE_DIVERGENCE_FACTOR < float(recent_cost) / cost
                     < RATE_DIVERGENCE_FACTOR)
                or _busy(run["recent_busy_ranks"]) != _busy(run["busy_ranks"])):
            changed = (f"  (last {RATE_WINDOW}: {float(recent_cost):.1f}s"
                       f"{_busy(run['recent_busy_ranks']).replace(' ranks', '')})")
        lines.append(("imaging", f"{float(cost):.1f}s per evaluation"
                                 + _busy(run["busy_ranks"]) + changed))
    # Absolute scale, unlike `history`: a full bar is every rank imaging.
    used = run["occupancy"]
    if used:
        assert isinstance(used, dict)
        lines.append(("occupancy",
                      (f"{used['bar']}  {float(used['low_fraction']):.0%}-"
                       f"{float(used['high_fraction']):.0%} of "
                       f"{used['ranks']} ranks busy per "
                       f"{format_elapsed(float(used['bucket_seconds']))} slice")))
    # The result, plus calls per dead point: the sampler's own efficiency.
    stats = run["sampler"]
    if stats and "log_z" in stats:
        per_dead = ""
        if stats.get("ndead") and stats.get("nlike"):
            calls = round(int(stats["nlike"]) / int(stats["ndead"]))
            per_dead = (f", {calls} likelihood call{'' if calls == 1 else 's'} "
                        "per dead point")
        lines.append((
            "sampler",
            (f"logZ = {float(stats['log_z']):.3f} "
             f"+/- {float(stats['log_z_error']):.3f}{per_dead}")))
    # The denominator a `--max-ndead -1` search otherwise lacks.
    ahead = run["forecast"]
    if ahead:
        assert isinstance(ahead, dict)
        about = "~" if ahead["estimated"] else ""
        left = ahead.get("hours_remaining")
        # Marked separately: with --max-ndead only the carried-forward count is estimated.
        now = int(ahead["dead_points_now"])
        carried = "~" if now != int(ahead["dead_points"]) else ""
        # The carried-forward count can overtake an estimate from an old
        # checkpoint; say so rather than print "~100% done" on a live run.
        if ahead["estimated"] and float(ahead["fraction"] or 0) >= 1.0:
            age = run["checkpoint_age_seconds"]
            lines.append(("forecast",
                          f"past its ~{ahead['total_dead_points']} dead-point estimate"
                          + (f", set by the checkpoint {format_elapsed(float(age))} ago"
                             if age is not None else "")
                          + " and revised by the next one"))
        else:
            lines.append(("forecast",
                          f"{about}{float(ahead['fraction']):.0%} done, "
                          f"{carried}{now} of {about}{ahead['total_dead_points']} dead points"
                          + (f", {about}{format_hours(float(left))} left "
                             f"({about}{format_clock(float(left))})" if left else "")))
    lines.append(("ranks", ranks))
    # Only for a run still holding something: what the next run must fit around.
    if run["processes"]:
        cores = run["host_cores"]
        lines.append(("resources",
                      f"{int(run['resident_mb']) / 1024:.1f}GB resident"
                      + (f" (+{format_gb(int(run['swapped_mb']) * 1024 ** 2)} swapped out)"
                         if run["swapped_mb"] else "")
                      + f" over {run['processes']} processes"
                      + (f", {run['cores_busy']:.1f}"
                         + (f" of {cores}" if cores else "")
                         + " cores busy" if run["cores_busy"] else "")))
    # Per-rank imager peak, checked against rank-budget.sh's MB-per-rank so a
    # footprint drift shows before an OOM kill. Recent value only when it has
    # moved materially; normally it is flat.
    peak = run["peak_memory_bytes"]
    if peak:
        across = ""
        if procs := total_ranks(settings):
            across = (f", {format_gb(float(peak) * procs)} across "
                      f"{procs} rank{'' if procs == 1 else 's'}")
        recent_peak = run["recent_peak_memory_bytes"]
        moved = ""
        if recent_peak is not None and not (
                1 / RATE_DIVERGENCE_FACTOR < float(recent_peak) / float(peak)
                < RATE_DIVERGENCE_FACTOR):
            moved = f"  (last {RATE_WINDOW}: {format_gb(float(recent_peak))})"
        lines.append(("memory", f"{format_gb(float(peak))} peak imager memory"
                                + across + moved))
    # Disk only accumulates, so show its write rate and time left.
    if run["disk_bytes"]:
        per_hour = run["disk_bytes_per_hour"]
        remaining = run["disk_hours_remaining"]
        lines.append(("disk",
                      f"{format_gb(float(run['disk_bytes']))} written"
                      + (f", +{format_gb(float(per_hour))}/hour" if per_hour else "")
                      + (f", {float(remaining):.0f}h of space left at that rate"
                         if remaining is not None else "")))
    # Self-heals and manual resumes have different budgets, so list apart.
    events = list(run["restarts"])
    healed = [e for e in events if " resumed " not in e]
    resumed = [e for e in events if " resumed " in e]
    # Exhaustion shows while healthy; the stopped warning covers the crash.
    budget = run.get("restart_budget")
    budget_note = ""
    if budget:
        if not budget["left"]:
            # No resume command yet: the crash has not happened.
            budget_note = (f"; {budget['used']} of {budget['limit']} used, so the next "
                           "crash stops the run until someone resumes it")
        elif not budget["used"]:
            budget_note = (f"; {budget['left']} of {budget['limit']} left, the budget "
                           "handed back by an attempt that has run over "
                           f"{format_elapsed(RETRY_RESET_SECONDS)}")
        else:
            budget_note = f"; {budget['left']} of {budget['limit']} left"
    for label, kind, these, note in (("restarts", "self-healed restart", healed,
                                      budget_note),
                                     ("resumes", "manual resume", resumed, "")):
        if these:
            lines.append((label, f"{len(these)} {kind}{'' if len(these) == 1 else 's'}, "
                                 f"last {these[-1]}{note}"))
    lines += [
        ("failures", f"{run['failed']} scored FAILURE_OBJECTIVE"
                     + (f" ({run['recent_failed']} of the last {RATE_WINDOW})"
                        if run["recent_failed"] else "")
                     + f", {run['meqserver_wedges']} meqserver wedges recovered"),
        ("stalls", (f"{run['stall_count']} gaps over "
                    f"{run['stall_threshold_seconds']:.0f}s, {run['stall_seconds']:.0f}s = "
                    f"{run['stall_fraction']:.1%} of running time")),
    ]
    for label, value in lines:
        print(f"  {label:<9} {value}")
    for warning in run["warnings"]:
        print(f"  {paint('WARNING', YELLOW)}   {warning}")


def render_host(host: dict[str, object]) -> None:
    print("host")
    memory = host["available_mb"]
    total = host["total_mb"]
    print(f"  {'memory':<9} " + ("unknown (not Linux)" if memory is None
                                 else f"{int(memory) / 1024:.1f}GB available"
                                      + (f" of {int(total) / 1024:.1f}GB" if total else "")
                                      + f", {HEADROOM_MB / 1024:.0f}GB reserved as headroom"))
    swap_total = host["swap_total_mb"]
    if swap_total and host["swap_used_mb"] is not None:
        print(f"  {'swap':<9} {int(host['swap_used_mb']) / 1024:.1f}GB of "
              f"{int(swap_total) / 1024:.1f}GB used")
    # The coarse "is the host full" reading; pressure below refines it.
    load = host["load_average"]
    if load is not None:
        cores = host["cores"]
        print(f"  {'load':<9} " + " / ".join(f"{v:.1f}" for v in load)
              + (f" against {cores} cores" if cores else "")
              + " (1m / 5m / 15m)")
    # Omitted without PSI (macOS) rather than a permanent "unknown".
    memory_pressure, io_pressure = host["memory_pressure"], host["io_pressure"]
    if memory_pressure or io_pressure:
        def _psi(name: str, values: dict[str, float] | None) -> str:
            return (f"{name} {values['avg60']:.1f}% / {values['avg300']:.1f}%"
                    if values else f"{name} unknown")
        print(f"  {'pressure':<9} {_psi('memory', memory_pressure)}, "
              f"{_psi('io', io_pressure)} of wall clock stalled (1m / 5m)")
    space = host["disk_free_bytes"]
    print(f"  {'disk':<9} " + ("unknown" if space is None
                               else f"{float(space) / 1024 ** 3:.0f}GB free of "
                                    f"{float(host['disk_total_bytes']) / 1024 ** 3:.0f}GB"))
    for warning in host["warnings"]:
        print(f"  {paint('WARNING', YELLOW)}   {warning}")


def started_at(run_dir: Path) -> str:
    match = re.search(r"(\d{8}T\d{6}Z)$", run_dir.name)
    return match.group(1) if match else run_dir.name


# Any of these marks a run directory; the rest cover runs older than `run.env`.
RUN_ARTIFACTS = ("run.env", "run.log", "summary.json", "evaluations", "chains")


def is_run_directory(path: Path) -> bool:
    return any((path / artifact).exists() for artifact in RUN_ARTIFACTS)


def run_directories() -> list[Path]:
    if not NESTED_SAMPLING_DIR.is_dir():
        return []
    return sorted((d for d in NESTED_SAMPLING_DIR.iterdir()
                   if d.is_dir() and is_run_directory(d)),
                  key=started_at, reverse=True)


def live_run_directories(processes: list[dict[str, object]],
                         jobs: dict[str, str] | None = None) -> list[Path]:
    live = {Path(match.group(1)) for p in processes
            if RANK_COMMAND.search(str(p["args"]))
            for match in [re.search(r"--output-dir\s+(\S+)", str(p["args"]))]
            if match and Path(match.group(1)).is_dir()}
    # ponytail: a job's run is looked for under results/ only; a named
    # --output-dir elsewhere is not listed until it has ranks here.
    live.update(NESTED_SAMPLING_DIR / name for name in (queued_jobs() if jobs is None else jobs)
                if (NESTED_SAMPLING_DIR / name).is_dir())
    return sorted(live, key=started_at, reverse=True)


def default_directories(processes: list[dict[str, object]] | None = None,
                        jobs: dict[str, str] | None = None) -> list[Path]:
    live = live_run_directories(processes or [], jobs)
    if live:
        return live
    runs = run_directories()
    if not runs:
        raise SystemExit(f"Nothing running, and no runs under {NESTED_SAMPLING_DIR}/.")
    return runs[:1]


def resolve(name: str | None,
            processes: list[dict[str, object]] | None = None) -> Path:
    """Resolve path or run name, preferring local runs over live host runs."""
    if name:
        candidate = Path(name)
        if not candidate.is_dir():
            candidate = NESTED_SAMPLING_DIR / name
        if not candidate.is_dir():
            for run in live_run_directories(processes or []):
                if run.name == name:
                    return run
            raise SystemExit(f"No such run: {name}")
        # Not a run, rather than a stopped one. Process-list runs skip this check.
        if not is_run_directory(candidate):
            raise SystemExit(
                f"Not a nested-sampling run: {candidate}\n"
                f"       Nothing here that a run leaves behind "
                f"({', '.join(RUN_ARTIFACTS)}). `./ri runs` lists the runs.")
        return candidate
    return default_directories(processes)[0]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", nargs="?", metavar="RUN",
                        help="run directory, or the name this report prints - "
                             "including a run another checkout started, while "
                             "it is still running (default: every run "
                             "still running anywhere on this host, whichever "
                             "checkout started it, else this checkout's "
                             "newest run)")
    parser.add_argument("--all", action="store_true",
                        help="every run on disk under this checkout")
    parser.add_argument("--stale-seconds", type=float, default=DEFAULT_STALE_SECONDS,
                        help="a live run silent for this long is stalled "
                             "(default: %(default)s)")
    parser.add_argument("--json", action="store_true", help="raw JSON instead of a report")
    parser.add_argument("--monitor", action="store_true",
                        help="redraw in place every --interval instead of "
                             "printing once and exiting (Ctrl-C to stop)")
    parser.add_argument("--interval", type=float, default=5.0,
                        help="seconds between redraws under --monitor "
                             "(default: %(default)s)")
    args = parser.parse_args(argv)

    if args.all and args.run:
        parser.error("--all takes no run argument")

    if not args.monitor:
        return report_once(args)

    try:
        while True:
            sys.stdout.write("\033[2J\033[H")
            report_once(args)
            sys.stdout.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def report_once(args: argparse.Namespace) -> int:
    processes = process_table()
    jobs = queued_jobs()
    if args.all:
        directories = run_directories()
    elif args.run:
        directories = [resolve(args.run, processes)]
    else:
        directories = default_directories(processes, jobs)
    # One sample interval for every run being reported, not one each: only a
    # run with live processes is sampled at all, and there is rarely more than
    # one. A report over finished runs costs nothing. Everything the run owns
    # rather than only its ranks, because the ranks wait while the imager
    # workers do the work - sampling only the ranks measures the waiting.
    busy = cpu_busy_fractions(
        [int(p["pid"]) for d in directories for p in run_processes(d, processes)])
    # Before the runs, not after: the host's memory-pressure reading is what
    # decides whether a run's paged-out pages are costing it anything.
    host = host_report()
    runs = [describe(d, processes, args.stale_seconds, busy,
                     memory_stall_pct=host["memory_stall_percent"], jobs=jobs)
            for d in directories]

    if args.json:
        print(json.dumps({"runs": runs, "host": host}, indent=2))
    else:
        for run in runs:
            render(run)
            print()
        render_host(host)

    unhealthy = any(r["warnings"] for r in runs) or bool(host["warnings"])
    return 1 if unhealthy else 0


def self_check() -> None:
    import contextlib
    import io
    import shutil
    import tempfile

    def io_capture(report: dict[str, object]) -> str:
        sink = io.StringIO()
        with contextlib.redirect_stdout(sink):
            render(report)
        return sink.getvalue()

    global NESTED_SAMPLING_DIR, process_table, cpu_busy_fractions, meminfo_mb, \
        pressure, use_color, queued_jobs
    saved = NESTED_SAMPLING_DIR
    now = time.time()
    # No Slurm job anywhere unless a block below says otherwise: the real one
    # would ask the scheduler of whatever host runs this suite.
    queued_jobs = lambda: {}  # noqa: E731

    def write_eval(run: Path, index: int, mtime: float, objective: float = 0.008,
                   wedges: int = 0, wall_seconds: float | None = None,
                   peak_memory_bytes: float | None = None) -> None:
        # The round-92 layout: a record file, and a dir only for what is kept.
        eval_dir = run / "evaluations" / f"eval-{index:04d}-abc"
        eval_dir.parent.mkdir(parents=True, exist_ok=True)
        metrics = eval_dir.with_name(eval_dir.name + ".json")
        body: dict[str, object] = {"eval_id": index, "objective": objective}
        if wall_seconds is not None or peak_memory_bytes is not None:
            metric_values: dict[str, float] = {}
            if wall_seconds is not None:
                metric_values["wall_seconds"] = wall_seconds
            if peak_memory_bytes is not None:
                metric_values["peak_memory_bytes"] = peak_memory_bytes
            body["metrics"] = metric_values
        metrics.write_text(json.dumps(body, indent=2))
        os.utime(metrics, (mtime, mtime))
        if wedges:
            eval_dir.mkdir()
            (eval_dir / "meqserver-wedged.log").write_text(
                "".join(f"attempt {i + 1}: no reply to the predict in 3.0s\n"
                        for i in range(wedges)))

    try:
        # Resolved: runs match processes via `run_dir.resolve()`, and macOS
        # temp dirs sit behind the /var -> /private/var symlink.
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = str(Path(raw_tmp).resolve())
            NESTED_SAMPLING_DIR = Path(tmp)

            # Real `ps`, since BSD and GNU formats differ: a moved column fails
            # here instead of silently reporting nothing.
            table = process_table()
            mine = [p for p in table if p["pid"] == os.getpid()]
            assert len(mine) == 1, f"{len(mine)} rows for pid {os.getpid()}"
            assert mine[0]["alive"] and int(mine[0]["rss_mb"]) > 0, mine
            # Real /proc VmSwap, checked for this process (pins the field) and
            # the first with over 1MB out (pins the kB-to-MB divide).
            def vmswap_kb(pid: int) -> int | None:
                try:
                    status = Path(f"/proc/{pid}/status").read_text()
                except OSError:
                    return None
                for line in status.splitlines():
                    if line.startswith("VmSwap:"):
                        return int(line.split()[1])
                return None

            for pid in [os.getpid()] + [int(p["pid"]) for p in table]:
                kb = vmswap_kb(pid)
                if kb is not None:
                    assert swap_mb([pid]) == {pid: kb // 1024}, (pid, kb)
                    if kb > 1024:
                        break
            # A pid gone since the process table is absent, not zero or a raise.
            assert swap_mb([]) == {} and swap_mb([-1]) == {}

            # The ppid column: else the tool counts itself as part of a run.
            assert {os.getpid(), os.getppid()} <= own_process_tree(table)

            # `./ri health <run>` names the run in its own args: the tool must
            # not count itself. Not created, or later globs would see a run.
            named = NESTED_SAMPLING_DIR / "named-by-argument"
            marker = str(named.resolve())
            self_named = [
                {"pid": os.getpid(), "ppid": os.getppid(), "alive": True,
                 "elapsed_seconds": 1.0, "cpu_seconds": 1.0, "rss_mb": 50,
                 "args": f"python3 nested-sampling-health.py {marker}"},
                {"pid": os.getppid(), "ppid": 1, "alive": True,
                 "elapsed_seconds": 1.0, "cpu_seconds": 1.0, "rss_mb": 50,
                 "args": f"ri health {marker}"},
            ]
            assert run_processes(named, self_named) == []
            stranger = {"pid": -7, "ppid": 1, "alive": True, "elapsed_seconds": 1.0,
                        "cpu_seconds": 1.0, "rss_mb": 3300,
                        "args": f"python3 r2d2_serve.py --fifo-dir {marker}/.r2d2-workers"}
            assert run_processes(named, self_named + [stranger]) == [stranger]

            # A run whose shell was SIGKILLed keeps going - the ranks are
            # mpirun's children, not the shell's - and loses only the thing no
            # other number here can see: `run_with_retries`. The pool shell's
            # ancestors are searched for a run script rather than checked for
            # pid 1, because a reparented orphan lands on whatever subreaper
            # the session has; the `Apptainer runtime parent` in between is
            # what apptainer exec leaves behind.
            client = {"pid": -8, "ppid": -7, "alive": True, "elapsed_seconds": 1.0,
                      "cpu_seconds": 1.0, "rss_mb": 5,
                      "args": f"/usr/bin/sh -c for fifo in ... sh {marker}/.wsclean-workers"}
            starter = {"pid": -7, "ppid": -9, "alive": True, "elapsed_seconds": 1.0,
                       "cpu_seconds": 1.0, "rss_mb": 5,
                       "args": "Apptainer runtime parent: wsclean.sif"}
            shell = {"pid": -9, "ppid": 1, "alive": True, "elapsed_seconds": 1.0,
                     "cpu_seconds": 1.0, "rss_mb": 5,
                     "args": "bash scripts/run-nested-sampling.sh"}
            assert supervised([client], [client, starter, shell]) is True
            assert supervised([client], [client, starter]) is False
            assert supervised([client], [client, shell]) is False
            assert supervised([client], [client, starter, {**shell, "alive": False}]) is False
            assert supervised([client], [client, starter, {**shell, "args": "systemd --user"}]) is False
            # Nothing to ask of a run with no pool: a stopped run has none,
            # and answering False there would warn about every finished run.
            rank_only = {**stranger, "args": f"python3 polychord_wsclean.py --output-dir {marker}"}
            assert supervised([rank_only], [rank_only, shell]) is None

            # `[[dd-]hh:]mm:ss` in every form ps prints it.
            assert _clock_seconds("00:12") == 12
            assert _clock_seconds("01:02:03") == 3723
            assert _clock_seconds("2-01:00:00") == 176400
            assert _clock_seconds("12:34.56") == 754.56
            assert _clock_seconds("wat") is None

            # A live run: ranks running, evaluations landing.
            live = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T000000Z"
            (live / "chains").mkdir(parents=True)
            (live / "chains" / "r2d2_vlaa.resume").write_text("")
            (live / "chains" / "r2d2_vlaa_dead-birth.txt").write_text("a\nb\nc\n")
            (live / "run.env").write_text("NS_ALGORITHM=r2d2\nNS_MPI_PROCS=4\nNS_NLIVE=4\n")
            for i in range(4):
                write_eval(live, i + 1, now - 40 + i * 0.5)
            (live / "evaluations" / "eval-0005-inflight").mkdir()
            ranks = [{"pid": 100 + i, "alive": True, "elapsed_seconds": 100.0,
                      "cpu_seconds": 20.0, "rss_mb": 10,
                      "args": f"python3 polychord_r2d2.py --output-dir {live.resolve()}"}
                     for i in range(4)]

            # mpirun carries the whole rank command line in its own arguments
            # and is not a rank.
            not_ranks = [
                {"pid": 90, "alive": True, "elapsed_seconds": 100.0, "cpu_seconds": 1.0,
                 "rss_mb": 5,
                 "args": f"mpirun -np 4 python3 polychord_r2d2.py --output-dir {live.resolve()}"},
                # The pool's apptainer: no run directory, so no run memory.
                {"pid": 91, "ppid": 89, "alive": True, "elapsed_seconds": 100.0,
                 "cpu_seconds": 1.0, "rss_mb": 5,
                 "args": "Apptainer runtime parent: r2d2.sif"},
                # Supervising shell: no run directory, so no run memory.
                {"pid": 89, "ppid": 1, "alive": True, "elapsed_seconds": 100.0,
                 "cpu_seconds": 1.0, "rss_mb": 5,
                 "args": "bash scripts/run-nested-sampling-r2d2.sh"},
                # Pool imager: not a rank; its --fifo-dir path still carries
                # run memory, so footprint scans all matching processes.
                {"pid": 92, "ppid": 91, "alive": True, "elapsed_seconds": 100.0,
                 "cpu_seconds": 90.0, "rss_mb": 3300,
                 "args": f"python3 r2d2_serve.py --fifo-dir {live.resolve()}/.r2d2-workers"},
            ]
            # A ten-minute-old checkpoint while evaluations land: the count
            # must show its age.
            os.utime(live / "chains" / "r2d2_vlaa_dead-birth.txt", (now - 600, now - 600))
            report = describe(live, not_ranks + ranks, DEFAULT_STALE_SECONDS)
            assert report["status"] == "healthy", report
            assert 590 < float(report["checkpoint_age_seconds"]) < 620, report
            aged = io_capture(report)
            assert "3 dead points as of 10m00s ago" in aged, aged
            # ...and the floor it next moves past (nlive 4).
            assert "next past ~7" in aged, aged
            assert report["completed"] == 4 and report["in_flight"] == 1, report
            assert report["dead_points"] == 3, report

            # Packed records (round 93) are completed, not in flight, even
            # with a kept dir beside one; timed by ended_epoch; torn tail ignored.
            with tempfile.TemporaryDirectory() as packed_tmp:
                packed = Path(packed_tmp)
                (packed / "evaluations" / "eval-0002-b").mkdir(parents=True)
                (packed / "evaluations" / "records.jsonl").write_text(
                    'eval-0001-a\t{"objective": 0.5, "timing": {"ended_epoch": 1000.0}}\n'
                    'eval-0002-b\t{"objective": 100.0, "timing": {"ended_epoch": 1010.0}}\n'
                    'eval-0003-c\t{"objec')
                write_eval(packed, 4, now)
                scanned = evaluation_scan(packed)
                assert scanned["completed"] == 3 and scanned["in_flight"] == 0, scanned
                assert scanned["failed"] == 1 and scanned["span_seconds"] == now - 1000.0, scanned
            assert report["ranks"] == 4 and report["failed"] == 0, report
            assert report["warnings"] == [], report
            # Clean run: HEALTHY. With warnings: never HEALTHY.
            assert aged.splitlines()[0].endswith("  HEALTHY"), aged
            warned = io_capture({**report, "warnings": ["a"]})
            assert warned.splitlines()[0].endswith("  RUNNING - 1 WARNING"), warned
            assert "HEALTHY" not in warned, warned
            plural = io_capture({**report, "warnings": ["a", "b"]})
            assert plural.splitlines()[0].endswith("  RUNNING - 2 WARNINGS"), plural
            # STALLED keeps its word and only gains the count.
            stalled = io_capture({**report, "status": "stalled", "warnings": ["a"]})
            assert stalled.splitlines()[0].endswith("  STALLED - 1 WARNING"), stalled
            # Colour on a terminal only; io_capture's StringIO is a pipe.
            class _Tty(io.StringIO):
                def isatty(self) -> bool:
                    return True

            saved_env = dict(os.environ)
            try:
                os.environ.pop("NO_COLOR", None)
                os.environ["TERM"] = "xterm"
                with contextlib.redirect_stdout(_Tty()):
                    assert use_color()
                    os.environ["TERM"] = "dumb"
                    assert not use_color(), "TERM=dumb still coloured"
                    os.environ["TERM"] = "xterm"
                    os.environ["NO_COLOR"] = "1"
                    assert not use_color(), "NO_COLOR ignored"
                os.environ.pop("NO_COLOR")
                with contextlib.redirect_stdout(io.StringIO()):
                    assert not use_color(), "coloured a non-terminal"
            finally:
                os.environ.clear()
                os.environ.update(saved_env)

            plain = use_color
            use_color = lambda: True
            try:
                lit = io_capture({**report, "warnings": ["a"]})
                assert f"\033[1;{YELLOW}mRUNNING - 1 WARNING\033[0m" in lit, repr(lit)
                # Only the WARNING label, so the sentence still greps.
                assert f"  \033[1;{YELLOW}mWARNING\033[0m   a\n" in lit, repr(lit)
                assert f"\033[1;{GREEN}mHEALTHY\033[0m" in io_capture(report)
                assert f"\033[1;{CYAN}mSTARTING\033[0m" in io_capture(
                    {**report, "status": "starting"})
                assert f"\033[1;{CYAN}mRESTARTING\033[0m" in io_capture(
                    {**report, "status": "restarting"})
                # Red stays red...
                assert f"\033[1;{RED}mSTALLED - 1 WARNING\033[0m" in io_capture(
                    {**report, "status": "stalled", "warnings": ["a"]})
                # ...and green turns amber under a warning.
                assert f"\033[1;{YELLOW}mFINISHED - 1 WARNING\033[0m" in io_capture(
                    {**report, "status": "finished", "warnings": ["a"]})
            finally:
                use_color = plain
            assert "\033[" not in io_capture(report), repr(io_capture(report))
            # Same run with its shell killed: healthy, one warning.
            orphaned = describe(live, [p for p in not_ranks if p["pid"] != 89] + ranks,
                                DEFAULT_STALE_SECONDS)
            assert orphaned["status"] == "healthy" and orphaned["supervised"] is False
            assert len(orphaned["warnings"]) == 1, orphaned["warnings"]
            assert "./ri resume r2d2-vlaa-20260101T000000Z" in orphaned["warnings"][0]

            # The imager worker is 3.3GB of the run and none of its ranks:
            # 4 ranks at 10MB, mpirun at 5MB, worker 3300.
            assert report["processes"] == 6, report
            assert report["resident_mb"] == 3345, report
            assert "3.3GB resident over 6 processes" in aged, aged
            # CPU is sampled over the same processes, so a busy worker shows as
            # a busy core even while every rank sits in a collective.
            with_cpu = io_capture(describe(live, not_ranks + ranks,
                                           DEFAULT_STALE_SECONDS, {92: 0.9}))
            assert "0.9 of " in with_cpu and "cores busy" in with_cpu, with_cpu

            # Nothing swapped adds nothing to the line.
            assert report["swapped_mb"] == 0 and report["processes_paged_out"] == 0, report
            assert "swapped out" not in aged, aged

            def with_swap(pages: dict[int, int]) -> dict[str, object]:
                return describe(live, not_ranks + ranks, DEFAULT_STALE_SECONDS,
                                None, pages)

            # Summed over all owned processes; outside pids do not count.
            spread = with_swap({92: 1000, 100: 100, 999: 5000})
            assert spread["swapped_mb"] == 1100, spread
            assert "3.3GB resident (+1.1GB swapped out) over 6 processes" \
                in io_capture(spread), io_capture(spread)

            # 3000MB out against 3300MB resident: not mostly on disk.
            partly = with_swap({92: 3000})
            assert partly["processes_paged_out"] == 0, partly
            assert not any("on disk" in w for w in partly["warnings"]), partly

            # ...3400MB out is the parked worker this exists for.
            parked = with_swap({92: 3400})
            assert parked["processes_paged_out"] == 1, parked
            assert ("1 of this run's 6 processes is mostly on disk rather than in "
                    "memory (3.3GB swapped against 3.2GB resident)"
                    in io_capture(parked)), io_capture(parked)

            # ...but warns only while the kernel reports memory stalls; the
            # swapped total stays on the resources line.
            def parked_at(stall: float | None) -> dict[str, object]:
                return describe(live, not_ranks + ranks, DEFAULT_STALE_SECONDS,
                                None, {92: 3400}, memory_stall_pct=stall)

            quiet = parked_at(0.02)
            assert quiet["processes_paged_out"] == 1, quiet
            assert not any("on disk" in w for w in quiet["warnings"]), quiet
            assert "+3.3GB swapped out" in io_capture(quiet), io_capture(quiet)
            # At the threshold it warns, quoting the measurement.
            stalling = parked_at(MEMORY_STALL_PERCENT)
            assert any("on disk" in w for w in stalling["warnings"]), stalling
            assert "stalled on memory" in io_capture(stalling), io_capture(stalling)
            assert f"{MEMORY_STALL_PERCENT:.0f}% of the last five minutes" \
                in io_capture(stalling), io_capture(stalling)
            # Just under it is quiet, so the comparison is a real one.
            assert not any("on disk" in w
                           for w in parked_at(MEMORY_STALL_PERCENT - 0.1)["warnings"])

            # PAGED_OUT_MB floor: small ranks' cold pages are not a warning.
            trivial = with_swap({pid: 100 for pid in range(100, 104)})
            assert trivial["swapped_mb"] == 400, trivial
            assert trivial["processes_paged_out"] == 0, trivial
            assert not any("on disk" in w for w in trivial["warnings"]), trivial

            # Two of them, and the loudest is the one named.
            both = with_swap({92: 3400, 90: 900})
            assert both["processes_paged_out"] == 2, both
            assert ("2 of this run's 6 processes are mostly on disk rather than in "
                    "memory (worst: 3.3GB swapped" in io_capture(both)), io_capture(both)

            # Forecast: nlive 50, flat likelihood; ln(1/1.2e-4) = 9.03 e-folds
            # gives 451 dead points, 200 done.
            fc = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260101T000100Z"
            (fc / "chains").mkdir(parents=True)
            (fc / "chains" / "w.resume").write_text("")
            (fc / "chains" / "w_dead-birth.txt").write_text("x\n" * 200)
            (fc / "chains" / "w.stats").write_text(
                "Global evidence:\n"
                "log(Z)       =   0.000000000000000E+000 +/-   0.201075706705112E-002\n"
                "log(Z_1)     =  -0.900000000000000E+001 +/-   0.1E-002 (Still Active)\n"
                " ndead:           200\n nlive:            50\n nlike:          4800\n")
            (fc / "chains" / "w_phys_live.txt").write_text(
                "  0.1  0.000000000000000E+000\n" * 50)
            (fc / "run.env").write_text(
                "NS_ALGORITHM=wsclean\nNS_MPI_PROCS=4\nNS_NLIVE=50\nNS_MAX_NDEAD=-1\n")
            for i in range(60):
                write_eval(fc, i + 1, now - 12000 + i * (12000 / 59))
            fc_ranks = [{"pid": 200 + i, "alive": True, "elapsed_seconds": 12000.0,
                         "cpu_seconds": 20.0, "rss_mb": 10,
                         "args": f"python3 polychord_wsclean.py --output-dir {fc.resolve()}"}
                        for i in range(4)]
            # The per-cluster `log(Z_1)` must not be read as the global one.
            stats = sampler_stats(fc)
            assert stats == {"log_z": 0.0, "log_z_error": 0.00201075706705112,
                             "ndead": 200, "nlive": 50, "nlike": 4800}, stats
            report = describe(fc, fc_ranks, DEFAULT_STALE_SECONDS)
            ahead = report["forecast"]
            assert ahead["total_dead_points"] == 451, ahead
            assert ahead["estimated"] is True, ahead
            # 251 dead points left at the 200-per-12000s this run has managed.
            assert 4.1 < float(ahead["hours_remaining"]) < 4.3, ahead
            shown = io_capture(report)
            # 4800 calls over 200 dead points.
            assert "logZ = 0.000 +/- 0.002, 24 likelihood calls per dead point" in shown, shown
            # Checkpoint newer than every evaluation: nothing carried, no tilde.
            assert report["completed_by_checkpoint"] == 60, report
            # Nothing at risk, so no line.
            assert report["at_risk"] == 0 and report["at_risk_seconds"] is None, report
            assert "at risk" not in shown, shown
            assert ahead["dead_points_now"] == 200, ahead
            assert "~44% done, 200 of ~451 dead points, ~4h11m left" in shown, shown
            # Matched as a shape (minute boundaries); day name optional since
            # four hours from the real clock may be tomorrow.
            assert re.search(r"~4h11m left \(~(?:[A-Z][a-z]{2} )?\d\d:\d\d\)", shown), shown
            # Wednesday noon, in a week with no DST transition anywhere.
            noon = time.mktime((2026, 6, 10, 12, 0, 0, 0, 0, -1))
            assert format_clock(1.5, noon) == "13:30", format_clock(1.5, noon)
            # Past midnight the day name appears.
            assert format_clock(20, noon) == "Thu 08:00", format_clock(20, noon)
            assert format_clock(24 * 8, noon) == "Thu 12:00", format_clock(24 * 8, noon)
            # No wait is today.
            assert re.fullmatch(r"\d\d:\d\d", format_clock(0.0)), format_clock(0.0)

            # Carry the count past the checkpoint: 50 evaluations bought 200
            # dead points, so 10 more are worth 40. Rounded (truncation pins a
            # slow run), and no division by zero at either end.
            assert dead_points_now(200, 60, 49) == 245, dead_points_now(200, 60, 49)
            assert dead_points_now(200, 60, 50) == 240, dead_points_now(200, 60, 50)
            assert dead_points_now(0, 60, 50) == 0
            assert dead_points_now(200, 60, 0) == 200
            assert dead_points_now(200, 60, 60) == 200
            os.utime(fc / "chains" / "w_dead-birth.txt", (now - 2000, now - 2000))
            carried = describe(fc, fc_ranks, DEFAULT_STALE_SECONDS)
            assert carried["completed_by_checkpoint"] == 50, carried
            # Ten landed in the 2000s since the checkpoint.
            assert carried["at_risk"] == 10, carried
            assert abs(float(carried["at_risk_seconds"]) - 2000) < 1, carried
            assert ("at risk   10 evaluations scored since that checkpoint, 33m20s "
                    "of imaging a restart would redo" in io_capture(carried)), io_capture(carried)
            assert carried["dead_points"] == 200, carried
            assert carried["forecast"]["dead_points_now"] == 240, carried["forecast"]
            # The total uses the checkpoint's ndead, matching its log(Z).
            assert carried["forecast"]["total_dead_points"] == 451, carried["forecast"]
            # 211 left at the 240-per-12000s the carried count implies.
            assert 2.8 < float(carried["forecast"]["hours_remaining"]) < 3.0, carried
            assert ("~53% done, ~240 of ~451 dead points, ~2h55m left"
                    in io_capture(carried)), io_capture(carried)

            # --max-ndead: exact total, no tilde; the carried count keeps one.
            (fc / "run.env").write_text(
                "NS_ALGORITHM=wsclean\nNS_MPI_PROCS=4\nNS_NLIVE=50\nNS_MAX_NDEAD=300\n")
            capped = describe(fc, fc_ranks, DEFAULT_STALE_SECONDS)
            assert capped["forecast"]["total_dead_points"] == 300, capped["forecast"]
            assert capped["forecast"]["estimated"] is False, capped["forecast"]
            assert "80% done, ~240 of 300 dead points, 0h50m left" in io_capture(capped)
            # ...and a carried count stops at a hard total: 100% is the truth.
            os.utime(fc / "chains" / "w_dead-birth.txt", (now - 11000, now - 11000))
            past = describe(fc, fc_ranks, DEFAULT_STALE_SECONDS)
            assert past["forecast"]["dead_points_now"] == 300, past["forecast"]
            assert past["forecast"]["fraction"] == 1.0, past["forecast"]
            assert "100% done, ~300 of 300 dead points" in io_capture(past), io_capture(past)

            # An estimated total at 100% is false: say the run is past its
            # estimate instead.
            (fc / "run.env").write_text(
                "NS_ALGORITHM=wsclean\nNS_MPI_PROCS=4\nNS_NLIVE=50\nNS_MAX_NDEAD=-1\n")
            overshot = describe(fc, fc_ranks, DEFAULT_STALE_SECONDS)
            assert overshot["forecast"]["total_dead_points"] == 451, overshot["forecast"]
            assert overshot["forecast"]["estimated"] is True, overshot["forecast"]
            assert overshot["forecast"]["fraction"] == 1.0, overshot["forecast"]
            shown = io_capture(overshot)
            assert re.search(r"forecast +past its ~451 dead-point estimate, set by the "
                             r"checkpoint \d+h\d\dm ago and revised by the next one",
                             shown), shown
            assert "% done" not in shown, shown
            # A stopped run gets no forecast.
            stopped_shown = io_capture(describe(fc, [], DEFAULT_STALE_SECONDS))
            assert "forecast" not in stopped_shown, stopped_shown
            os.utime(fc / "chains" / "w_dead-birth.txt", (now, now))

            # Inside the first e-fold there is no estimate.
            (fc / "chains" / "w.stats").write_text(
                "log(Z)       =   0.000000000000000E+000 +/-   0.2E-002\n"
                " ndead:            20\n nlive:            50\n nlike:           480\n")
            (fc / "run.env").write_text(
                "NS_ALGORITHM=wsclean\nNS_MPI_PROCS=4\nNS_NLIVE=50\nNS_MAX_NDEAD=-1\n")
            early = describe(fc, fc_ranks, DEFAULT_STALE_SECONDS)
            assert early["forecast"] is None, early["forecast"]
            # ...but logZ still shows.
            assert "logZ = 0.000" in io_capture(early)

            # A run with no chains at all says nothing rather than guessing.
            assert sampler_stats(live) is None, sampler_stats(live)
            assert live_loglikelihoods(live) == []
            assert describe(live, ranks, DEFAULT_STALE_SECONDS)["forecast"] is None

            # Disk: exhaustion ends a run, and nothing reserves it.
            bulky = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T000200Z"
            (bulky / "evaluations").mkdir(parents=True)
            (bulky / "run.env").write_text("NS_ALGORITHM=r2d2\n")
            # Sizes shrink over the run, so a tail sample would read 8KB
            # against a 68KB average: hence the stride.
            for i in range(40):
                eval_dir = bulky / "evaluations" / f"eval-{i:04d}-abc"
                # A Measurement Set is a directory: the walk must recurse.
                (eval_dir / "point.ms").mkdir(parents=True)
                (eval_dir / "point.ms" / "table.dat").write_bytes(
                    b"\0" * ((128 if i < 20 else 8) * 1024))
                metrics = eval_dir / "metrics.json"
                metrics.write_text(json.dumps({"eval_id": i, "objective": 0.008}))
                landed = now - 3600 + i * 60
                os.utime(metrics, (landed, landed))
            bulky_ranks = [{"pid": 200, "alive": True, "elapsed_seconds": 100.0,
                            "cpu_seconds": 20.0, "rss_mb": 10,
                            "args": f"python3 polychord_r2d2.py "
                                    f"--output-dir {bulky.resolve()}"}]
            report = describe(bulky, bulky_ranks, DEFAULT_STALE_SECONDS)
            truth = _dir_bytes(bulky / "evaluations")
            assert truth > 2 * 1024 ** 2, truth  # the payload, or the walk missed it
            estimate = float(report["disk_bytes"])
            assert abs(estimate - truth) < 0.1 * truth, (estimate, truth)

            # free_bytes stubbed: the arithmetic is under test. No forecast, so
            # judged against the 39-minute age: 4h is fine, 18m warns.
            per_hour = float(report["disk_bytes_per_hour"])
            real_free = globals()["free_bytes"]
            try:
                globals()["free_bytes"] = lambda _p: (int(per_hour * 4), 400 * 1024 ** 3)
                short = describe(bulky, bulky_ranks, DEFAULT_STALE_SECONDS)
                globals()["free_bytes"] = lambda _p: (int(per_hour * 0.3), 400 * 1024 ** 3)
                tight = describe(bulky, bulky_ranks, DEFAULT_STALE_SECONDS)
                globals()["free_bytes"] = lambda _p: (500 * 1024 ** 3, 900 * 1024 ** 3)
                roomy = describe(bulky, bulky_ranks, DEFAULT_STALE_SECONDS)
                # A stopped run reports what it wrote and projects nothing.
                globals()["free_bytes"] = lambda _p: (int(per_hour * 4), 400 * 1024 ** 3)
                done = describe(bulky, [], DEFAULT_STALE_SECONDS)
            finally:
                globals()["free_bytes"] = real_free
            assert 3.9 < float(short["disk_hours_remaining"]) < 4.1, short
            assert not any("ENOSPC" in w for w in short["warnings"]), short["warnings"]
            assert "of space left at that rate" in io_capture(short)
            aged = [w for w in tight["warnings"] if "ENOSPC" in w]
            assert len(aged) == 1, tight["warnings"]
            assert "against a run already 0h39m old" in aged[0], aged[0]
            assert not any("ENOSPC" in w for w in roomy["warnings"]), roomy["warnings"]
            assert done["status"] == "stopped" and done["disk_hours_remaining"] is None, done
            ended = io_capture(done)
            assert "of space left" not in ended, ended
            # Megabytes, not "0.0GB".
            assert "MB written" in ended, ended

            # A forecast replaces the age: 4h of space is fine 12m from the end,
            # not 40h from it. Stubbed totals derive from the run's own span.
            span = float(short["span_seconds"])
            real_forecast = globals()["evidence_forecast"]

            def _forecast_of(hours: float):
                return lambda *_a, **_k: {
                    "dead_points": 100, "dead_points_now": 100,
                    "total_dead_points": 100 + round(hours * 3600 * 100 / span),
                    "fraction": 0.5, "estimated": True,
                }
            try:
                globals()["free_bytes"] = lambda _p: (int(per_hour * 4), 400 * 1024 ** 3)
                globals()["evidence_forecast"] = _forecast_of(0.2)
                brief = describe(bulky, bulky_ranks, DEFAULT_STALE_SECONDS)
                globals()["evidence_forecast"] = _forecast_of(40.0)
                lengthy = describe(bulky, bulky_ranks, DEFAULT_STALE_SECONDS)
            finally:
                globals()["free_bytes"] = real_free
                globals()["evidence_forecast"] = real_forecast
            assert 0.1 < float(brief["forecast"]["hours_remaining"]) < 0.3, brief
            assert not any("ENOSPC" in w for w in brief["warnings"]), brief["warnings"]
            enospc = [w for w in lengthy["warnings"] if "ENOSPC" in w]
            assert len(enospc) == 1, lengthy["warnings"]
            assert "against ~1d 16h still to run" in enospc[0], enospc[0]

            # A stopped run quotes run.log for why.
            assert log_tail(live) is None
            # A real MPI crash: every rank raises the same thing; the count is
            # the diagnosis.
            crash = "TypeError: _connect_shell_started_worker() missing 1 required argument"
            (live / "run.log").write_text(
                "ndead: 40\n"
                # Past the read window, so the tail is genuinely sought to.
                + "chatter\n" * 9000
                + "".join(f"Traceback (most recent call last):\n  frame\n{crash}\n"
                          for _ in range(15))
                + "mpirun detected that one process exited\n"
            )
            found = log_tail(live)
            assert found["line"] == crash, found
            assert found["occurrences"] == 15, found
            stopped_report = describe(live, [], 5.0)
            assert stopped_report["status"] == "stopped"
            assert any("TypeError" in w and "(x15 ranks)" in w and "./ri resume" in w
                       for w in stopped_report["warnings"]), stopped_report

            # One rank alone is not reported as every rank.
            (live / "run.log").write_text(f"chatter\n{crash}\nmpirun: exiting\n")
            assert log_tail(live)["occurrences"] == 1
            assert not any("ranks)" in w for w in describe(live, [], 5.0)["warnings"])

            # No traceback: report the last line.
            (live / "run.log").write_text("ndead: 113  logZ = -1.2\n\n")
            quiet_exit = log_tail(live)
            assert quiet_exit["line"] == "ndead: 113  logZ = -1.2", quiet_exit
            assert quiet_exit["is_error"] is False, quiet_exit

            # A run from before run.log existed still gets the resume line.
            (live / "run.log").unlink()
            resumable = describe(live, [], 5.0)["warnings"]
            assert any("./ri resume" in w for w in resumable), resumable
            assert any("continue it with" in w for w in resumable), resumable

            # Without a .resume file, `./ri resume` starts the sampler over,
            # so it must not say "continue it".
            (live / "chains" / "r2d2_vlaa.resume").rename(live / "chains" / "held")
            fresh = describe(live, [], 5.0)
            assert fresh["stage"] != "sampling", fresh["stage"]
            restart = [w for w in fresh["warnings"] if "./ri resume" in w]
            assert len(restart) == 1, fresh["warnings"]
            assert "no checkpoint, so the sampler starts over" in restart[0], restart[0]
            assert "continue it with" not in restart[0], restart[0]
            (live / "chains" / "held").rename(live / "chains" / "r2d2_vlaa.resume")
            assert any("continue it with" in w
                       for w in describe(live, [], 5.0)["warnings"])

            # Self-healed restarts are healthy but must be visible.
            assert "restarts" not in io_capture(describe(live, ranks, 5.0))
            (live / "restarts.log").write_text(
                "2026-08-28T09:00:00Z exit 1 after 40 dead points\n"
                "2026-08-28T11:00:00Z exit 1 after 91 dead points\n"
            )
            healed = describe(live, ranks, 5.0)
            assert len(healed["restarts"]) == 2, healed["restarts"]
            # Not warned on: that would exit nonzero for a fine run.
            assert not any("restart" in w for w in healed["warnings"]), healed["warnings"]
            shown = io_capture(healed)
            assert ("restarts  2 self-healed restarts, last 2026-08-28T11:00:00Z "
                    "exit 1 after 91 dead points") in shown, shown
            (live / "restarts.log").unlink()

            # Remaining NS_RETRIES budget. Fixtures are relative to `now`: the
            # reset window and the current attempt's age decide it.
            def budget_report(retries: str, entries: list[tuple[float, str]],
                              age: float) -> str:
                (live / "run.env").write_text(
                    f"NS_ALGORITHM=r2d2\nNS_MPI_PROCS=4\nNS_NLIVE=4\n{retries}")
                # run.env's mtime is the first attempt's start.
                os.utime(live / "run.env", (now - age, now - age))
                (live / "restarts.log").write_text("".join(
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ago))
                    + f" {what}\n" for ago, what in entries))
                return io_capture(describe(live, ranks, 5.0))

            crash = "exit 1 after 40 evaluations"
            # run.env without NS_RETRIES: the budget is unknown, say nothing.
            def restarts_line(text: str) -> str:
                return [line for line in text.splitlines()
                        if line.strip().startswith("restarts ")][0]

            silent = restarts_line(budget_report("", [(600, crash)], 1000))
            assert "self-healed restart," in silent, silent
            assert " left" not in silent and " used," not in silent, silent

            # Two restarts inside the reset window spend `--retries 2`.
            spent = budget_report("NS_RETRIES=2\n", [(900, crash), (600, crash)], 1000)
            assert ("2 of 2 used, so the next crash stops the run until someone "
                    "resumes it") in spent, spent
            # Still not a warning.
            assert not any("crash stops the run" in w
                           for w in describe(live, ranks, 5.0)["warnings"])

            half = budget_report("NS_RETRIES=2\n", [(600, crash)], 1000)
            assert "; 1 of 2 left" in half, half
            assert "next crash" not in half, half

            # The current attempt cleared the reset window: budget back.
            back = budget_report("NS_RETRIES=2\n", [(4000, crash)], 5000)
            assert ("; 2 of 2 left, the budget handed back by an attempt that has "
                    "run over 30m00s") in back, back

            # Only one of three counts: the attempt before it outlived the
            # reset window.
            long_lived = budget_report(
                "NS_RETRIES=2\n", [(9500, crash), (5000, crash), (600, crash)], 10000)
            assert "3 self-healed restarts" in long_lived, long_lived
            assert "; 1 of 2 left" in long_lived, long_lived

            # `./ri resume` starts a fresh budget, shown on the restarts line only.
            continued = budget_report("NS_RETRIES=2\n", [
                (900, crash), (800, "resumed at 40 evaluations"), (600, crash)], 1000)
            assert "; 1 of 2 left" in continued, continued
            assert "resumes   1 manual resume" in continued, continued
            assert "manual resume, last 2" in continued.replace(
                "; 1 of 2 left", ""), continued
            assert continued.count(" of 2 left") == 1, continued

            # An unstamped line is not a restart and spends no budget.
            (live / "restarts.log").write_text(
                "not a stamp at all\n"
                + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600))
                + f" {crash}\n")
            garbled = describe(live, ranks, 5.0)
            assert garbled["restart_budget"]["used"] == 1, garbled["restart_budget"]
            stamps = restart_times(live)
            assert len(stamps) == 1 and abs(stamps[0] - (now - 600)) <= 1, stamps

            # No budget for a stopped run.
            assert describe(live, [], 5.0)["restart_budget"] is None
            assert describe(live, ranks, 5.0)["restart_budget"] is not None
            (live / "restarts.log").unlink()
            (live / "run.env").write_text(
                "NS_ALGORITHM=r2d2\nNS_MPI_PROCS=4\nNS_NLIVE=4\n")

            # A stale mtime is a stall only while ranks run.
            assert describe(live, [], 5.0)["status"] == "stopped"
            assert describe(live, ranks, 5.0)["status"] == "stalled"

            # A stalled run says when the watchdog acts (~38s idle vs 7200s).
            def stall_warning(env: str) -> str:
                (live / "run.env").write_text(env)
                found = [w for w in describe(live, ranks, 5.0)["warnings"]
                         if "no evaluation has landed" in w]
                assert len(found) == 1, found
                return found[0]

            base = "NS_ALGORITHM=r2d2\nNS_MPI_PROCS=4\nNS_NLIVE=4\n"
            waiting = stall_warning(base + "NS_STALL_TIMEOUT=7200\n")
            assert "stall watchdog kills and restarts it in 1h59m" in waiting, waiting
            # 0 means off, not "any moment now".
            off = stall_warning(base + "NS_STALL_TIMEOUT=0\n")
            assert "turned the stall watchdog off" in off, off
            assert "kills and restarts" not in off, off
            # No recorded timeout: silent.
            silent = stall_warning(base)
            assert "watchdog" not in silent, silent
            # Within one poll past the deadline: "due", never a negative countdown.
            imminent = stall_warning(base + "NS_STALL_TIMEOUT=10\n")
            assert "the 10s stall watchdog is due to kill and restart it" in imminent, imminent
            assert "-" not in imminent.split("landed")[1], imminent
            (live / "run.env").write_text(base)

            # Long past the timeout: no watchdog is left to kill it.
            hung = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260102T000100Z"
            write_eval(hung, 1, now - 4000)
            (hung / "run.env").write_text(base + "NS_STALL_TIMEOUT=120\n")
            hung_ranks = [dict(ranks[0], pid=200, args=(
                f"python3 polychord_r2d2.py --output-dir {hung.resolve()}"))]
            abandoned = describe(hung, hung_ranks, 5.0)
            assert abandoned["status"] == "stalled", abandoned["status"]
            stuck = [w for w in abandoned["warnings"] if "no evaluation has landed" in w]
            assert "past its 120s stall watchdog, which has not killed it" in stuck[0], stuck
            shutil.rmtree(hung)
            # A run SIGKILLed a second ago is stopped, not starting, however
            # recent its writes.
            just_died = describe(live, [], 600.0)
            assert just_died["status"] == "stopped", just_died
            assert any("./ri resume" in w for w in just_died["warnings"]), just_died
            # ...and no ranks *yet* is neither. A worker pool under a live run
            # script is the run saying it has started, and every second of
            # that used to headline STOPPED and offer `./ri resume` on a run
            # that was fine. The mtimes here are already past stale_seconds,
            # so only the pool can tell the two apart. `live` already has
            # evaluations and a checkpoint (RESTARTING, a self-heal
            # mid-search); a run with nothing of its own written yet is a
            # genuine first start (STARTING) and the case the whole rule
            # exists for.
            exec_client = [p for p in not_ranks if p["pid"] in (91, 92)]
            launcher = [p for p in not_ranks if p["pid"] == 89]
            restarting = describe(live, exec_client + launcher, 5.0)
            assert restarting["status"] == "restarting", restarting
            assert not any("./ri resume" in w for w in restarting["warnings"]), restarting
            assert io_capture(restarting).splitlines()[0].endswith("  RESTARTING"), \
                restarting
            fresh = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260106T000000Z"
            fresh.mkdir()
            (fresh / "run.env").write_text("NS_ALGORITHM=r2d2\nNS_MPI_PROCS=4\n")
            fresh_client = [dict(p, args=str(p["args"]).replace(str(live.resolve()),
                                                                 str(fresh.resolve())))
                            for p in exec_client]
            # An R2D2 search spends minutes here while its workers load their
            # models, with no chains/ of its own yet - the STARTING case.
            starting = describe(fresh, fresh_client + launcher, 5.0)
            assert starting["status"] == "starting", starting
            assert io_capture(starting).splitlines()[0].endswith("  STARTING"), starting
            # Without the client it never got going: resume it.
            dead_start = describe(fresh, launcher, 5.0)
            assert dead_start["status"] == "stopped", dead_start
            assert any("./ri resume" in w for w in dead_start["warnings"]), dead_start
            # On a login node the job is on a compute node whose processes
            # this host cannot see, so the queue is what says the run is going,
            # and what it has written to the shared filesystem says how well.
            try:
                queued_jobs = lambda: {live.name: "RUNNING"}  # noqa: E731
                remote = describe(live, [], 5.0)
                assert remote["status"] == "stalled", remote
                assert not any("./ri resume" in w for w in remote["warnings"]), remote
                assert describe(live, [], 1e9)["status"] == "healthy"
                assert default_directories([]) == [live]
                queued_jobs = lambda: {live.name: "PENDING"}  # noqa: E731
                queued = describe(live, [], 5.0)
                assert queued["status"] == "queued", queued
                assert queued["warnings"] == [], queued
                assert io_capture(queued).splitlines()[0].endswith("  QUEUED"), queued
                queued_jobs = lambda: {fresh.name: "RUNNING"}  # noqa: E731
                assert describe(fresh, [], 5.0)["status"] == "starting"
                # The job asking is the run itself, never a sign it is queued.
                assert describe(live, [], 5.0)["status"] == "stopped"
            finally:
                queued_jobs = lambda: {}  # noqa: E731
            shutil.rmtree(fresh)
            # Only a live run says where the count moves next.
            assert "next past ~7" in io_capture(describe(live, ranks, 5.0))
            assert "next past" not in io_capture(describe(live, [], 5.0))
            # ...not a finished one.
            (live / "summary.json").write_text("{}")
            assert describe(live, [], 5.0)["status"] == "finished"
            assert describe(live, [], 5.0)["warnings"] == []
            assert "next past" not in io_capture(describe(live, [], 5.0))

            # Half a summary.json is stopped, not finished. Both real tears:
            # mid-token, and after an evaluation's "}" (fools an "ends with }" test).
            for half in ('{\n  "evaluations": [\n    {\n      "eval',
                         '{\n  "evaluations": [\n    {\n      "eval_id": 1\n    }'):
                (live / "summary.json").write_text(half)
                torn = describe(live, [], 5.0)
                assert torn["status"] == "stopped", torn
                assert torn["stage"] != "finished", torn["stage"]
                assert any("summary.json is half written" in w and "./ri resume" in w
                           for w in torn["warnings"]), torn["warnings"]
            # ...a whole one is finished.
            (live / "summary.json").write_text("{}")
            assert describe(live, [], 5.0)["warnings"] == []
            # A dead TensorRT server is said while the run is not finished,
            # and only then.
            (live / "r2d2-engine.txt").write_text(
                "trt: 25 plans\nshared: one server, 19 lanes\n"
                "fallback: server exited (139) at 2026-10-28T10:00:00, CPU U-Net from here\n")
            assert describe(live, [], 5.0)["warnings"] == []
            (live / "summary.json").unlink()
            assert any("TensorRT server is gone (server exited (139)" in w and "./ri resume" in w
                       for w in describe(live, [], 5.0)["warnings"])
            (live / "r2d2-engine.txt").write_text("trt: 25 plans\nshared: one server, 19 lanes\n")
            assert not any("TensorRT" in w for w in describe(live, [], 5.0)["warnings"])
            (live / "r2d2-engine.txt").unlink()
            (live / "summary.json").write_text("{}")
            (live / "summary.json").unlink()
            # No summary at all: no half-written line.
            assert not any("half written" in w
                           for w in describe(live, [], 5.0)["warnings"])

            # Spinning ranks vs ranks waiting on their imager.
            working = {int(r["pid"]): 0.4 for r in ranks}
            spinning = {int(r["pid"]): 0.999 for r in ranks}
            assert spinning_ranks(ranks, spinning) == 4
            assert spinning_ranks(ranks, working) == 0
            # Unsampled (exited between samples) is not spinning.
            assert spinning_ranks(ranks, {}) == 0
            # Spinning alone is not a fault while evaluations still land.
            assert describe(live, ranks, DEFAULT_STALE_SECONDS, spinning)["warnings"] == []
            assert describe(live, ranks, DEFAULT_STALE_SECONDS, working)["warnings"] == []
            # Gone quiet: a deadlock, flagged before the stale threshold.
            quiet = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T010000Z"
            (quiet / "chains").mkdir(parents=True)
            for i in range(4):
                write_eval(quiet, i + 1, now - 300 + i * 0.5)
            quiet_ranks = [dict(r, args=str(r["args"]).replace(str(live.resolve()),
                                                               str(quiet.resolve())))
                           for r in ranks]
            report = describe(quiet, quiet_ranks, DEFAULT_STALE_SECONDS, spinning)
            assert report["status"] == "healthy", report  # not yet stale...
            assert any("burning CPU" in w for w in report["warnings"]), report
            # One rank still working is PolyChord's usual shape, not a deadlock.
            all_but_one = {**working, int(ranks[0]["pid"]): 0.999}
            assert describe(quiet, quiet_ranks, DEFAULT_STALE_SECONDS,
                            all_but_one)["warnings"] == []

            # A real spinner and an idle process in one interval. Bar 0.5, not
            # 0.95, so a loaded host cannot fail it.
            assert cpu_busy_fractions([]) == {}
            spinner = subprocess.Popen([sys.executable, "-c", "while True: pass"])
            try:
                sampled = cpu_busy_fractions([spinner.pid, os.getpid()])
            finally:
                spinner.kill()
                spinner.wait()
            assert sampled.get(spinner.pid, 0) > 0.5, sampled
            assert sampled.get(os.getpid(), 1) < 0.5, sampled

            # A run that has gone serial: still landing evaluations, so never
            # idle long enough to look stalled, but at a fraction of its own
            # throughput. Every other check here passes it.
            collapsed = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T020000Z"
            (collapsed / "chains").mkdir(parents=True)
            (collapsed / "chains" / "r2d2_vlaa.resume").write_text("")
            # 200s healthy, 720s collapsed, last evaluation seconds old.
            stamp = now - (200 + 60 * 12) - 5
            for i in range(200):          # the healthy phase, one a second
                stamp += 1
                write_eval(collapsed, i + 1, stamp)
            # A skewed 8,8,8,24 cycle so mean (12s) and median (8s) differ.
            for i in range(60):
                stamp += 24 if i % 4 == 3 else 8
                write_eval(collapsed, 201 + i, stamp)
            collapsed_ranks = [dict(r, args=str(r["args"]).replace(str(live.resolve()),
                                                                   str(collapsed.resolve())))
                               for r in ranks]
            report = describe(collapsed, collapsed_ranks, DEFAULT_STALE_SECONDS, spinning)
            # Not stalled: something landed seconds ago.
            assert report["status"] == "healthy", report
            assert float(report["last_activity_seconds"]) < SPIN_IDLE_SECONDS, report
            # Both rates are evaluations over time, so they divide (median of
            # gaps would claim twelvefold).
            assert abs(float(report["recent_evals_per_minute"]) - 5.1) < 0.2, report
            assert abs(float(report["evals_per_minute"]) - 17.0) < 0.2, report
            assert abs(float(report["slowdown_factor"]) - 3.3) < 0.2, report
            # The window reports its span: fifty of the cycle is ten minutes.
            assert abs(float(report["recent_span_seconds"]) - 600) < 2, report
            # Shown, never warned on.
            assert not any("throughput" in w for w in report["warnings"]), report

            # The imager's side: it got 4x faster while arrivals got 5x slower,
            # so ranks went idle (the live R2D2 search's real shape).
            idle = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T025900Z"
            (idle / "chains").mkdir(parents=True)
            (idle / "chains" / "r2d2_vlaa.resume").write_text("")
            (idle / "run.env").write_text("NS_MPI_PROCS=8\n")
            stamp = now - (150 * 2 + 60 * 10) - 5
            for i in range(150):
                stamp += 2
                # One 1s outlier: the cost must be a median.
                write_eval(idle, i + 1, stamp, wall_seconds=1.0 if i == 0 else 20.0,
                           peak_memory_bytes=1024.0 ** 3)
            for i in range(60):
                stamp += 10
                # 4x the footprint over the tail: the drift to catch.
                write_eval(idle, 151 + i, stamp, wall_seconds=5.0,
                           peak_memory_bytes=4 * 1024.0 ** 3)
            serial = describe(idle, [], DEFAULT_STALE_SECONDS)
            assert float(serial["seconds_per_evaluation"]) == 20.0, serial
            assert float(serial["recent_seconds_per_evaluation"]) == 5.0, serial
            # 3281 imaging s over 898 wall s = 3.65 of 8 ranks; last 50: 250
            # over 490. A ratio of medians would say 125% and 50%.
            assert abs(float(serial["busy_ranks"]) - 3.654) < 0.01, serial
            assert abs(float(serial["recent_busy_ranks"]) - 0.510) < 0.01, serial
            # With scratch a live run leaves no directory for an evaluation it
            # is holding, so the count comes from the duty instead; a stopped
            # run's is still its leftover directories.
            assert serial["in_flight"] == 0 and "0 abandoned" in io_capture(serial), serial
            flying = describe(idle, [], 1e9, jobs={idle.resolve().name: "RUNNING"})
            assert flying["in_flight"] == 1 and "1 in flight" in io_capture(flying), flying
            rendered_idle = io_capture(serial)
            assert "20.0s per evaluation, ranks 46% busy" in rendered_idle, rendered_idle
            assert "(last 50: 5.0s, 6% busy)" in rendered_idle, rendered_idle
            # As a shape: an early 44.9s slice banks 22 x 20s, more than 8
            # ranks had (the clamp); a late one 4 x 5s.
            used = serial["occupancy"]
            assert used is not None, serial
            assert used["bar"][0] == HISTORY_LEVELS[-1], used
            assert used["bar"][-1] == HISTORY_LEVELS[0], used
            assert abs(float(used["high_fraction"]) - 1.0) < 0.01, used
            assert abs(float(used["low_fraction"]) - 0.0625) < 0.01, used
            assert "6%-100% of 8 ranks busy per 44s slice" in rendered_idle, rendered_idle
            # Peak memory: a median (the mean would be 1.9GB), times the ranks,
            # with the drifted recent window alongside.
            assert float(serial["peak_memory_bytes"]) == 1024.0 ** 3, serial
            assert float(serial["recent_peak_memory_bytes"]) == 4 * 1024.0 ** 3, serial
            assert ("memory    1.0GB peak imager memory, 8.0GB across 8 ranks"
                    "  (last 50: 4.0GB)") in rendered_idle, rendered_idle
            # Absolute scale: half occupancy draws half-height bars.
            half = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T025700Z"
            (half / "chains").mkdir(parents=True)
            (half / "run.env").write_text("NS_MPI_PROCS=8\n")
            for i in range(200):
                write_eval(half, i + 1, now - 3600 + i * 2, wall_seconds=8.0,
                           peak_memory_bytes=2 * 1024.0 ** 3)
            flat_memory = describe(half, [], DEFAULT_STALE_SECONDS)
            steady = flat_memory["occupancy"]
            assert set(steady["bar"]) == {HISTORY_LEVELS[4]}, steady
            assert abs(float(steady["high_fraction"]) - 0.5) < 0.01, steady
            # A flat footprint prints once: the recent window is measured but
            # withheld.
            assert float(flat_memory["recent_peak_memory_bytes"]) == 2 * 1024.0 ** 3, \
                flat_memory
            assert ("memory    2.0GB peak imager memory, 16.0GB across 8 ranks\n"
                    in io_capture(flat_memory)), io_capture(flat_memory)
            # A multi-node run.env records NS_MPI_PROCS per node (round 288):
            # 4 on each of 2 nodes is the same 8 ranks, not 4 always busy.
            (half / "run.env").write_text("NS_MPI_PROCS=4\nNS_NODES=2\n")
            spread = describe(half, [], DEFAULT_STALE_SECONDS)
            assert spread["occupancy"] == steady, spread["occupancy"]
            assert ("16.0GB across 8 ranks\n" in io_capture(spread)
                    and "0 ranks of 8 on 2 nodes" in io_capture(spread)), io_capture(spread)
            # A run whose rank count is not recorded has no denominator, so it
            # gets no shape rather than one drawn against a guess.
            (half / "run.env").write_text("")
            no_procs = describe(half, [], DEFAULT_STALE_SECONDS)
            assert no_procs["occupancy"] is None
            # ...and no rank multiple.
            assert "memory    2.0GB peak imager memory\n" in io_capture(no_procs), \
                io_capture(no_procs)

            # All evaluations in one millisecond: no occupancy, as no rate.
            burst = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T025800Z"
            (burst / "chains").mkdir(parents=True)
            for i in range(100):
                write_eval(burst, i + 1, now - 3600 + i * 0.005, wall_seconds=13.0)
            flat = describe(burst, [], DEFAULT_STALE_SECONDS)
            # No peak memory recorded: no line, not a zero.
            assert flat["peak_memory_bytes"] is None, flat
            assert "memory" not in io_capture(flat), io_capture(flat)
            assert flat["busy_ranks"] is None, flat
            assert "% busy" not in io_capture(flat), io_capture(flat)
            rendered = io_capture(report)
            # Both rates in the same units, the recent one labelled by span.
            assert "17.0/min over 15m19s" in rendered, rendered
            assert "5.0/min over the last 10m00s" in rendered, rendered
            # The collapse as a shape: full early slices, empty late ones.
            past = report["history"]
            assert past is not None, report
            assert past["bar"][0] == HISTORY_LEVELS[-1], past
            assert past["bar"][-1] in HISTORY_LEVELS[:2] + HISTORY_EMPTY, past
            assert len(past["bar"]) == HISTORY_BUCKETS, past
            assert past["high_per_minute"] > 10 * past["low_per_minute"], past
            assert "/min per" in rendered, rendered
            # A steady run draws a flat line.
            flat = history([now + i for i in range(4 * HISTORY_BUCKETS)])
            assert set(flat["bar"]) == {HISTORY_LEVELS[-1]}, flat
            # An empty slice is marked, not rounded down to "slow".
            holed = history([now + i * 0.1 for i in range(3 * HISTORY_BUCKETS)]
                            + [now + 1000])
            assert HISTORY_EMPTY in holed["bar"], holed
            # Too few evaluations for a shape.
            assert history([now + i for i in range(HISTORY_BUCKETS)]) is None
            assert history([now] * 100) is None  # no span, no bins

            # Killed inside its opening batch: the span is mtime granularity,
            # so no rate or history rather than nonsense like "6176.5/min".
            batch = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260101T040000Z"
            (batch / "chains").mkdir(parents=True)
            for i in range(4 * HISTORY_BUCKETS):
                write_eval(batch, i + 1, now - 3600 + i * 0.005)
            burst = describe(batch, [], DEFAULT_STALE_SECONDS)
            assert burst["completed"] == 4 * HISTORY_BUCKETS, burst
            assert burst["evals_per_minute"] is None, burst
            assert burst["history"] is None, burst
            assert "/min" not in io_capture(burst), io_capture(burst)
            # ...but a second's span reports both.
            for i in range(4 * HISTORY_BUCKETS):
                write_eval(batch, 1000 + i, now - 3600 + i * 1.0)
            fast = describe(batch, [], DEFAULT_STALE_SECONDS)
            assert fast["evals_per_minute"] is not None, fast
            assert fast["history"] is not None, fast

            # Abandoned on a dead run, in flight on a live one.
            assert "0 abandoned" in io_capture(burst), io_capture(burst)
            assert "in flight" in io_capture(describe(live, ranks, 5.0))

            # Broke part-way: 50 failures after 400 good is 11% overall, under
            # the whole-run bar.
            broke = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T030000Z"
            (broke / "chains").mkdir(parents=True)
            for i in range(400):
                write_eval(broke, i + 1, now - 500 + i)
            for i in range(RATE_WINDOW):
                write_eval(broke, 401 + i, now - 100 + i, objective=100.0)
            report = describe(broke, [], DEFAULT_STALE_SECONDS)
            assert report["failed"] == 50 and report["completed"] == 450, report
            assert report["recent_failed"] == RATE_WINDOW, report
            assert any("broke part-way through" in w for w in report["warnings"]), report
            assert "(50 of the last 50)" in io_capture(report), io_capture(report)
            # ...and a healthy window says nothing.
            healthy_window = describe(collapsed, [], DEFAULT_STALE_SECONDS)
            assert healthy_window["recent_failed"] == 0, healthy_window
            assert not any("broke part-way" in w for w in healthy_window["warnings"])
            # A run holding its pace prints one rate, not two.
            steady = describe(live, ranks, DEFAULT_STALE_SECONDS, working)
            assert "over the last" not in io_capture(steady), io_capture(steady)
            # Too few evaluations: no ratio.
            assert describe(live, ranks, DEFAULT_STALE_SECONDS)["slowdown_factor"] is None

            # The window is capped in wall clock too, or "recent" stops being
            # recent on a long run.
            def evenly_spaced(name: str, count: int, spacing: float) -> Path:
                run = NESTED_SAMPLING_DIR / name
                (run / "chains").mkdir(parents=True)
                for i in range(count):
                    eval_dir = run / "evaluations" / f"eval-{i:05d}-a"
                    eval_dir.mkdir(parents=True)
                    metrics = eval_dir / "metrics.json"
                    metrics.write_text("{}")
                    when = now - (count - i) * spacing
                    os.utime(metrics, (when, when))
                return run

            # A tenth spans 2000s; the cap trims it to 1800s (90 evaluations).
            long_run = evenly_spaced("r2d2-vlaa-20260101T035000Z", 1000, 20.0)
            capped = describe(long_run, [], DEFAULT_STALE_SECONDS)
            assert abs(float(capped["recent_span_seconds"]) - 1800) < 40, capped

            # The floor outranks the cap: at one a minute the window keeps 60.
            slow_run = evenly_spaced("r2d2-vlaa-20260101T040000Z", 600, 60.0)
            floored = describe(slow_run, [], DEFAULT_STALE_SECONDS)
            assert abs(float(floored["recent_span_seconds"]) - 3540) < 120, floored

            # A broken imager: every count healthy, every point worthless.
            poisoned = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260102T000000Z"
            (poisoned / "chains").mkdir(parents=True)
            for i in range(3):
                write_eval(poisoned, i + 1, now - 3 + i, objective=100.0)
            report = describe(poisoned, [], DEFAULT_STALE_SECONDS)
            assert report["failed"] == 3, report
            assert any("broken imager" in w for w in report["warnings"]), report
            # Three evaluations is not a window.
            assert report["recent_failed"] is None, report
            # It died before PolyChord's main loop, which no count shows.
            assert report["stage"] == "starting up", report

            # Ranks finish in batches, so the median gap is ~0 and every
            # inter-batch gap would be a stall; the cost floor prevents that.
            batched = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T015000Z"
            (batched / "chains").mkdir(parents=True)
            for batch in range(11):
                for rank in range(8):
                    write_eval(batched, batch * 8 + rank + 1,
                               now - 300 + batch * 14 + rank * 0.005,
                               wall_seconds=14.0)
            burst = describe(batched, [], DEFAULT_STALE_SECONDS)
            # 3 x the 14s an evaluation costs, not 10 x the 0.005s median gap.
            assert abs(float(burst["stall_threshold_seconds"]) - 42.0) < 0.1, burst
            assert burst["stall_count"] == 0, burst
            assert burst["stall_fraction"] == 0.0, burst
            assert not any("lost to gaps" in w for w in burst["warnings"]), burst
            # ...but a minute's silence is still a stall.
            write_eval(batched, 200, now - 300 + 11 * 14 + 60, wall_seconds=14.0)
            wedged = describe(batched, [], DEFAULT_STALE_SECONDS)
            assert wedged["stall_count"] == 1, wedged

            # Ten evaluations 1s apart then a 20s hole: threshold 10s.
            stalled = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260103T000000Z"
            (stalled / "chains").mkdir(parents=True)
            for i in range(10):
                write_eval(stalled, i + 1, now - 40 + i)
            write_eval(stalled, 11, now - 11, wedges=1)
            report = describe(stalled, [], DEFAULT_STALE_SECONDS)
            assert report["stall_threshold_seconds"] == 10.0, report
            assert report["stall_count"] == 1, report
            assert abs(float(report["stall_seconds"]) - 20) < 0.1, report
            assert abs(float(report["stall_fraction"]) - 20 / 29) < 0.01, report
            assert report["meqserver_wedges"] == 1, report
            assert any("of running time lost" in w for w in report["warnings"]), report
            # The fraction is of running time, and says so.
            assert "stalls    1 gaps over 10s, 20s = 69.0% of running time" \
                in io_capture(report), io_capture(report)

            # A restart inside the hole means down, not stalled. Stamps are
            # UTC, as progress-bar.sh writes them.
            def _restart_at(run: Path, when: float) -> None:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
                (run / "restarts.log").write_text(
                    f"{stamp} exit 137 after 25 dead points\n")

            _restart_at(stalled, now - 20)
            healed = describe(stalled, [], DEFAULT_STALE_SECONDS)
            assert healed["stall_count"] == 0, healed
            assert healed["stall_seconds"] == 0, healed
            assert not any("of running time lost" in w for w in healed["warnings"]), healed
            # Downtime leaves the rates too: 29s minus a 20s stop is 9s.
            assert abs(float(healed["downtime_seconds"]) - 20) < 0.1, healed
            assert abs(float(healed["span_seconds"]) - 9) < 0.1, healed
            assert abs(float(healed["evals_per_minute"]) - 11 * 60 / 9) < 1, healed
            assert (f" + {format_elapsed(float(healed['downtime_seconds']))} stopped"
                    in io_capture(healed)), io_capture(healed)
            # A `./ri resume` stamp counts the same downtime but prints as a
            # manual resume, not a self-heal.
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 20))
            (stalled / "restarts.log").write_text(
                f"{stamp} resumed at 10 evaluations\n")
            by_hand = describe(stalled, [], DEFAULT_STALE_SECONDS)
            assert abs(float(by_hand["downtime_seconds"]) - 20) < 0.1, by_hand
            assert by_hand["stall_count"] == 0, by_hand
            printed = io_capture(by_hand)
            assert f"resumes   1 manual resume, last {stamp} resumed at 10" in printed, printed
            assert "self-healed" not in printed, printed
            # Both kinds of hole: 15s of stall over 27s running is 56%, not
            # 32% of wall clock. Kept apart, as one stamp excuses any gap it
            # touches.
            both = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260103T002000Z"
            (both / "chains").mkdir(parents=True)
            for i in range(10):
                write_eval(both, i + 1, now - 100 + i)
            write_eval(both, 11, now - 71)
            write_eval(both, 12, now - 68)
            write_eval(both, 13, now - 53)
            _restart_at(both, now - 71)
            mixed = describe(both, [], DEFAULT_STALE_SECONDS)
            assert abs(float(mixed["downtime_seconds"]) - 20) < 0.1, mixed
            assert abs(float(mixed["span_seconds"]) - 27) < 0.1, mixed
            assert mixed["stall_count"] == 1, mixed
            assert abs(float(mixed["stall_seconds"]) - 15) < 0.1, mixed
            assert abs(float(mixed["stall_fraction"]) - 15 / 27) < 0.01, mixed
            assert "15s = 55.6% of running time" in io_capture(mixed), io_capture(mixed)

            # At risk since a 60s-old checkpoint: 14s of imaging, not 35s of
            # wall clock, as downtime is dropped.
            risky = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260103T002500Z"
            (risky / "chains").mkdir(parents=True)
            birth = risky / "chains" / "w_dead-birth.txt"
            birth.write_text("x\n" * 20)
            os.utime(birth, (now - 60, now - 60))
            for i in range(5):
                write_eval(risky, i + 1, now - 90 + i)   # before the checkpoint
            for i in range(5):
                write_eval(risky, i + 6, now - 50 + i)   # ...and after it
            write_eval(risky, 11, now - 25)              # a 20s stop inside the window
            _restart_at(risky, now - 45)
            exposed = describe(risky, [], DEFAULT_STALE_SECONDS)
            assert exposed["completed_by_checkpoint"] == 5, exposed
            assert exposed["at_risk"] == 6, exposed
            assert abs(float(exposed["at_risk_seconds"]) - 14) < 0.1, exposed
            assert ("at risk   6 evaluations scored since that checkpoint, 14s of "
                    "imaging a restart would redo" in io_capture(exposed)), io_capture(exposed)
            # Without the restart the same window is the full 35s.
            (risky / "restarts.log").unlink()
            whole_window = describe(risky, [], DEFAULT_STALE_SECONDS)
            assert abs(float(whole_window["at_risk_seconds"]) - 35) < 0.1, whole_window
            # A finished run has nothing to redo.
            (risky / "summary.json").write_text("{}\n")
            done_now = describe(risky, [], DEFAULT_STALE_SECONDS)
            assert done_now["status"] == "finished" and done_now["at_risk"] == 6, done_now
            assert "at risk" not in io_capture(done_now), io_capture(done_now)
            (risky / "summary.json").unlink()
            # No checkpoint: nothing at risk (the stopped warning covers it).
            birth.unlink()
            fresh_start = describe(risky, [], DEFAULT_STALE_SECONDS)
            assert fresh_start["at_risk"] == 0, fresh_start
            assert fresh_start["at_risk_seconds"] is None, fresh_start
            assert "at risk" not in io_capture(fresh_start), io_capture(fresh_start)

            # A restart outside the gap excuses nothing.
            _restart_at(stalled, now - 5)
            assert describe(stalled, [], DEFAULT_STALE_SECONDS)["stall_count"] == 1
            (stalled / "restarts.log").unlink()

            # A whole-second stamp often reads just before the gap it explains
            # (a real run missed by 90ms).
            edge = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260103T003000Z"
            (edge / "chains").mkdir(parents=True)
            whole = float(int(now)) - 60      # an exact second, as a stamp is
            for i in range(10):               # a second apart, so threshold 10s
                write_eval(edge, i + 1, whole - 10 + i + 0.09)
            write_eval(edge, 11, whole + 19)  # ...and then a 20s hole
            _restart_at(edge, whole - 1)      # the truncation of whole - 1 + 0.09
            assert describe(edge, [], DEFAULT_STALE_SECONDS)["stall_count"] == 0
            # Only the truncation is forgiven.
            _restart_at(edge, whole - 3)
            assert describe(edge, [], DEFAULT_STALE_SECONDS)["stall_count"] == 1

            # At WSClean's pace the floor keeps jitter from being stalls.
            fast = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260103T010000Z"
            (fast / "chains").mkdir(parents=True)
            for i in range(20):
                write_eval(fast, i + 1, now - 10 + i * 0.033)
            fast_report = describe(fast, [], DEFAULT_STALE_SECONDS)
            assert fast_report["stall_threshold_seconds"] == MIN_STALL_GAP_SECONDS
            assert fast_report["stall_count"] == 0, fast_report

            # Host swap, against the real /proc/meminfo: reported and never
            # warned on, because swap in use may date from days ago and cost
            # nothing since - what is actionable is whose pages are out there,
            # and that is the per-run warning above. The line is suppressed
            # entirely on a host with no swap rather than printing 0.0 of 0.0.
            host = host_report()
            with_swap_host = dict(host, swap_total_mb=32768, swap_used_mb=5222)
            rendered_host = io.StringIO()
            with contextlib.redirect_stdout(rendered_host):
                render_host(with_swap_host)
            assert "swap      5.1GB of 32.0GB used" in rendered_host.getvalue(), \
                rendered_host.getvalue()
            no_swap_host = dict(host, swap_total_mb=0, swap_used_mb=0)
            rendered_host = io.StringIO()
            with contextlib.redirect_stdout(rendered_host):
                render_host(no_swap_host)
            assert "swap" not in rendered_host.getvalue(), rendered_host.getvalue()
            # SwapTotal minus SwapFree, in that direction: reporting the free
            # half as "used" would read as a host under pressure on an idle
            # one, and as an idle one under pressure.
            real = host_report()
            total, free = meminfo_mb("SwapTotal"), meminfo_mb("SwapFree")
            assert real["swap_total_mb"] == total, real
            assert real["swap_used_mb"] == (None if total is None or free is None
                                            else total - free), (real, total, free)

            # Real /proc/pressure on Linux; None without PSI (macOS, pre-4.20).
            live_psi = pressure("memory")
            if Path("/proc/pressure/memory").exists():
                assert live_psi is not None and set(live_psi) == {"avg60", "avg300"}, live_psi
                assert all(0.0 <= v <= 100.0 for v in live_psi.values()), live_psi
            assert pressure("no-such-resource") is None

            calm = {"avg60": 0.0, "avg300": 0.02}
            thrashing = {"avg60": 40.0, "avg300": 30.0}
            quiet_host = dict(host, memory_pressure=calm, io_pressure=calm,
                              memory_stall_percent=calm["avg300"])
            rendered_host = io.StringIO()
            with contextlib.redirect_stdout(rendered_host):
                render_host(quiet_host)
            assert "pressure  memory 0.0% / 0.0%, io 0.0% / 0.0% of wall clock stalled" \
                in rendered_host.getvalue(), rendered_host.getvalue()
            # No PSI drops the line.
            rendered_host = io.StringIO()
            with contextlib.redirect_stdout(rendered_host):
                render_host(dict(host, memory_pressure=None, io_pressure=None,
                                 memory_stall_percent=None))
            assert "pressure" not in rendered_host.getvalue(), rendered_host.getvalue()

            # Load, against the core count; never warned on (every core busy
            # by design).
            rendered_host = io.StringIO()
            with contextlib.redirect_stdout(rendered_host):
                render_host(dict(host, load_average=(19.24, 17.8, 16.05), cores=20))
            assert "load      19.2 / 17.8 / 16.1 against 20 cores (1m / 5m / 15m)" \
                in rendered_host.getvalue(), rendered_host.getvalue()
            assert not any("load" in w for w in host["warnings"]), host
            # No core count still leaves three readable numbers.
            rendered_host = io.StringIO()
            with contextlib.redirect_stdout(rendered_host):
                render_host(dict(host, load_average=(1.0, 2.0, 3.0), cores=None))
            assert "load      1.0 / 2.0 / 3.0 (1m / 5m / 15m)" \
                in rendered_host.getvalue(), rendered_host.getvalue()
            # No load average: dropped, like pressure.
            rendered_host = io.StringIO()
            with contextlib.redirect_stdout(rendered_host):
                render_host(dict(host, load_average=None))
            assert "\n  load" not in rendered_host.getvalue(), rendered_host.getvalue()
            live_load = load_average()
            assert live_load is not None and len(live_load) == 3, live_load
            assert all(v >= 0.0 for v in live_load), live_load
            assert host_report()["load_average"] is not None

            original_pressure = pressure
            try:
                pressure = lambda r: thrashing if r == "memory" else calm  # noqa: E731
                thrashed = host_report()
                assert thrashed["memory_stall_percent"] == 30.0, thrashed
                assert any("30% of the last five minutes stalled on memory" in w
                           for w in thrashed["warnings"]), thrashed
                pressure = lambda r: calm  # noqa: E731
                assert not any("stalled on memory" in w
                               for w in host_report()["warnings"])
                # No PSI is not "no pressure": nothing is claimed either way.
                pressure = lambda r: None  # noqa: E731
                assert host_report()["memory_stall_percent"] is None
            finally:
                pressure = original_pressure

            # Resolution: a bare name, a path, and the newest by default.
            assert resolve(live.name) == live
            assert resolve(str(stalled)) == stalled
            # Newest by stamp, not name: `wsclean-*` sorts after `r2d2-*`.
            assert resolve(None).name == fast.name
            newest = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260104T000000Z"
            newest.mkdir()
            # Died before its first evaluation: run.env still makes it a run.
            (newest / "run.env").write_text("NS_ALGORITHM=r2d2\n")
            assert resolve(None).name == newest.name
            assert [d.name for d in run_directories()][0] == newest.name

            # A non-run directory is neither listed nor resolved.
            stray = NESTED_SAMPLING_DIR / "notes-20260104T000001Z"
            stray.mkdir()
            (stray / "scratch.txt").write_text("not a run\n")
            assert not is_run_directory(stray)
            assert stray not in run_directories(), run_directories()
            assert resolve(None).name == newest.name, resolve(None).name
            try:
                resolve(str(stray))
            except SystemExit as error:
                assert "Not a nested-sampling run" in str(error), error
            else:
                assert False, "resolved a directory with nothing a run leaves"
            # Any one marker suffices. Spelled out, not looped over
            # RUN_ARTIFACTS, so deleting an entry fails here.
            for artifact in ("run.env", "run.log", "summary.json",
                             "evaluations", "chains"):
                target = stray / artifact
                target.mkdir() if artifact in ("evaluations", "chains") \
                    else target.write_text("")
                assert is_run_directory(stray), artifact
                assert resolve(str(stray)) == stray, artifact
                shutil.rmtree(target) if target.is_dir() else target.unlink()
                assert not is_run_directory(stray), artifact
            shutil.rmtree(stray)
            # But a run with ranks outranks every newer one that has none:
            # `live` is the oldest directory here and the only one running, and
            # it is the run the report exists to be about. `ranks` carry its
            # --output-dir; `processes` (a bare `sh`) carry nobody's.
            processes = [{"pid": 4242, "alive": True, "elapsed_seconds": 1.0,
                          "cpu_seconds": 0.0, "rss_mb": 0, "args": "sh"}]
            assert resolve(None, ranks).name == live.name
            assert resolve(None, processes).name == newest.name
            # Ranks, not every process carrying the run directory: a killed
            # run's pool workers outlive it holding ~3.4GB each, and
            # defaulting to a dead run because it leaked them would show
            # the wrong run for exactly as long as nobody reaped them.
            leftover = [p for p in not_ranks if "r2d2_serve.py" in str(p["args"])]
            assert leftover and resolve(None, leftover).name == newest.name
            # Two live runs: the newer wins.
            also_live = [dict(ranks[0], pid=777,
                              args=f"python3 polychord_r2d2.py --output-dir {newest.resolve()}")]
            assert resolve(None, ranks + also_live).name == newest.name
            # ...and both are reported by default, newest first: they share
            # the host's memory.
            assert [d.name for d in default_directories(ranks + also_live)] == \
                [newest.name, live.name], default_directories(ranks + also_live)
            # Nothing running: just the newest run.
            assert [d.name for d in default_directories(processes)] == [newest.name]
            # A live run in another checkout is reported too, with its path.
            # Outside NESTED_SAMPLING_DIR so globs here miss it.
            with tempfile.TemporaryDirectory() as raw_other:
                other_checkout = str(Path(raw_other).resolve())
                foreign = Path(other_checkout) / "r2d2-vlaa-20260105T000000Z"
                foreign.mkdir()
                abroad = [dict(ranks[0], pid=778,
                               args=f"python3 polychord_r2d2.py --output-dir {foreign}")]
                assert default_directories(abroad) == [foreign], \
                    default_directories(abroad)
                assert [d.name for d in default_directories(ranks + abroad)] == \
                    [foreign.name, live.name], default_directories(ranks + abroad)
                # Only a foreign run gets a `path` line.
                here = describe(live, ranks, DEFAULT_STALE_SECONDS)
                assert "\n  path " not in io_capture(here), io_capture(here)
                there = io_capture({**here, "path": str(foreign)})
                assert f"\n  path      {foreign}\n" in there, there
                # Its bare name resolves back, though `foreign` is empty: the
                # not-a-run guard applies only to filesystem candidates.
                assert resolve(foreign.name, abroad) == foreign
                # No prefix matches; an unknown name is an error.
                for miss in (foreign.name[:-1], foreign.name):
                    try:
                        resolve(miss, abroad if miss == foreign.name[:-1] else ranks)
                    except SystemExit:
                        pass
                    else:
                        assert False, f"resolved {miss!r} with nothing to match"
                # A local run wins its name over a live foreign namesake.
                twin = [dict(ranks[0], pid=780,
                             args=f"python3 polychord_r2d2.py "
                                  f"--output-dir {Path(other_checkout) / live.name}")]
                (Path(other_checkout) / live.name).mkdir()
                assert resolve(live.name, twin) == live

                # `./ri resume` takes a bare name only for local runs, so
                # foreign runs get their path.
                assert resume_target(live) == live.name, resume_target(live)
                assert resume_target(foreign) == str(foreign.resolve()), \
                    resume_target(foreign)
                stopped_abroad = describe(foreign, [], DEFAULT_STALE_SECONDS)
                assert stopped_abroad["status"] == "stopped", stopped_abroad
                assert f"./ri resume {foreign.resolve()}" in stopped_abroad["warnings"][0], \
                    stopped_abroad["warnings"]
                # The orphaned-launcher warning too.
                away = [dict(q, args=str(q["args"]).replace(str(live.resolve()),
                                                            str(foreign.resolve())))
                        for q in [r for r in not_ranks if r["pid"] != 89] + ranks]
                orphan_abroad = describe(foreign, away, DEFAULT_STALE_SECONDS)
                assert orphan_abroad["supervised"] is False, orphan_abroad
                assert f"./ri resume {foreign.resolve()} after it does" \
                    in orphan_abroad["warnings"][0], orphan_abroad["warnings"]
            # mpirun carries --output-dir too and is not a rank, but it does
            # count: a run that has started and has
            # no ranks yet is a run, and on an R2D2 search that is minutes of
            # sixteen workers loading ~3.4GB models each. Leaving it off the
            # default report is what makes another session's "12GB available"
            # have no owner. The cost is that a run whose ranks have all gone
            # is listed for as long as its client takes to exit, where it
            # headlines STARTING or RESTARTING rather than STOPPED -
            # sub-second, against minutes of a healthy run being invisible.
            assert default_directories(not_ranks) == [live], \
                default_directories(not_ranks)
            # Sidecar workers still do not count.
            assert default_directories(leftover) == [newest]
            # A rank whose directory was deleted is dropped.
            gone = [dict(ranks[0], pid=779,
                         args=f"python3 polychord_r2d2.py --output-dir {tmp}/deleted")]
            assert default_directories(gone) == [newest]
            # An explicit run still wins over both.
            assert resolve(fast.name, ranks).name == fast.name
            shutil.rmtree(newest)

            # And the whole thing renders and scores. Into a sink, because what
            # is checked is that both forms run and reach the right exit status,
            # not what they print. The host is stubbed healthy: whether the
            # machine running the check happens to be short of memory is not
            # what is under test.
            import contextlib
            import io

            original_memory, original_table = meminfo_mb, process_table
            original_cpu = cpu_busy_fractions
            try:
                meminfo_mb = lambda key: HEADROOM_MB * 2  # noqa: E731
                with contextlib.redirect_stdout(io.StringIO()):
                    assert main(["--all", "--json"]) == 1
                # `live` scores 0 only with its ranks in the process table.
                process_table = lambda: ranks
                # Skip the real CPU sample's sleep for fake pids.
                cpu_busy_fractions = lambda pids: {}
                with contextlib.redirect_stdout(io.StringIO()):
                    assert main([live.name]) == 0
                # No argument: the running run, not the newer finished `fast`.
                sink = io.StringIO()
                with contextlib.redirect_stdout(sink):
                    main([])
                assert sink.getvalue().startswith(live.name), sink.getvalue()
                # Two live runs: two blocks, newest first, one host block.
                second = [dict(ranks[0], pid=778,
                               args="python3 polychord_wsclean.py "
                                    f"--output-dir {fast.resolve()}")]
                process_table = lambda: ranks + second  # noqa: E731
                sink = io.StringIO()
                with contextlib.redirect_stdout(sink):
                    main([])
                headlines = [line.split()[0] for line in sink.getvalue().splitlines()
                             if line and not line[0].isspace()]
                assert headlines == [fast.name, live.name, "host"], sink.getvalue()
            finally:
                meminfo_mb = original_memory
                process_table = original_table
                cpu_busy_fractions = original_cpu
    finally:
        NESTED_SAMPLING_DIR = saved
    print("nested-sampling-health self-check passed")


if __name__ == "__main__":
    if os.environ.get("NESTED_SAMPLING_HEALTH_SELF_CHECK") == "1":
        self_check()
    else:
        sys.exit(main())
