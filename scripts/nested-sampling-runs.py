#!/usr/bin/env python3
"""List nested-sampling runs and print resume commands."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from functools import cache
from pathlib import Path

NESTED_SAMPLING_DIR = Path("results/nested-sampling")

RUN_COMMAND = re.compile(r"polychord_\w+\.py\s.*?--output-dir\s+(\S+)")


def running_run_dirs(ps_output: str | None = None) -> set[str]:
    if ps_output is None:
        try:
            ps_output = subprocess.run(
                ["ps", "-eo", "args="], capture_output=True, text=True, check=True,
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            return set()
    running = {match.group(1).rstrip("/") for line in ps_output.splitlines()
               if (match := RUN_COMMAND.search(line))}
    running.update(str((NESTED_SAMPLING_DIR / name).resolve()) for name in queued_job_names()
                   if (NESTED_SAMPLING_DIR / name).is_dir())
    return running


def queued_job_names() -> set[str]:
    """The runs this site's scheduler holds a job for: their ranks are on a
    node ps cannot see (scripts/lib/sites.py)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
    from sites import queued_jobs

    return set(queued_jobs())


def read_run_env(run_dir: Path) -> dict[str, str]:
    """run.env, or before the job has written it, the settings it was submitted with."""
    for name in ("run.env", SUBMITTED_SETTINGS):
        try:
            text = (run_dir / name).read_text()
        except OSError:
            continue
        return {key.strip().removeprefix("export ").strip(): raw.strip().strip("'").replace("'\\''", "'")
                for key, raw in (line.split("=", 1) for line in text.splitlines() if "=" in line)}
    return {}


def read_parameter_space(run_dir: Path) -> list[dict[str, object]]:
    """The box the run actually searched, written by polychord_*.py at startup."""
    try:
        space = json.loads((run_dir / "parameter-space.json").read_text())
    except (OSError, ValueError):  # absent, or caught mid-write
        return []
    return space if isinstance(space, list) else []


# summary.json is mostly its `evaluations` array (tens of MB), but writers put
# these fields above it, so read only the head. ~1.7 kB has always sufficed.
SUMMARY_HEAD = 1 << 16
SUMMARY_FIELDS = ("metric", "parameter_space")

_DECODER = json.JSONDecoder()


def read_summary(run_dir: Path) -> dict[str, object]:
    """SUMMARY_FIELDS from summary.json, the only record for legacy and merged runs.

    Falls back to a full parse if the head lacks them: slow, never wrong."""
    try:
        with open(run_dir / "summary.json", encoding="utf-8", errors="replace") as f:
            head = f.read(SUMMARY_HEAD)
    except OSError:
        return {}
    # Same-named fields inside `evaluations` belong to one evaluation.
    if (bulk := head.find('"evaluations"')) > 0:
        head = head[:bulk]
    found: dict[str, object] = {}
    for key in SUMMARY_FIELDS:
        match = re.search(r'"%s"\s*:\s*' % key, head)
        if not match:
            continue
        try:
            found[key], _ = _DECODER.raw_decode(head, match.end())
        except ValueError:  # caught mid-write, or a value the head cut short
            pass
    if len(found) == len(SUMMARY_FIELDS):
        return found
    try:
        summary = json.loads((run_dir / "summary.json").read_text())
    except (OSError, ValueError):  # absent, or caught mid-write
        return found
    return summary if isinstance(summary, dict) else found


@cache
def default_parameter_space() -> list[dict[str, object]]:
    """defaults.toml's box, for a run that died before recording its own.

    It may have changed since the run, so callers must flag it as borrowed."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent / "lib" / "nested_sampling"))
        from common import load_parameter_space

        return load_parameter_space()
    except Exception:  # a listing must survive anything defaults.toml does
        return []


def summary_evaluation_count(run_dir: Path) -> int | None:
    """The run's own count, out of summary.json's head, or None if absent.

    A converged run holds one directory per evaluation - 71k of them after six
    hours - and stat-ing them all took `./ri runs` past ten minutes on Lustre.
    Summaries written before this field fall back to the scan below."""
    try:
        with open(run_dir / "summary.json", encoding="utf-8", errors="replace") as f:
            head = f.read(SUMMARY_HEAD)
    except OSError:
        return None
    if (bulk := head.find('"evaluations"')) > 0:
        head = head[:bulk]
    match = re.search(r'"evaluation_count"\s*:\s*(\d+)', head)
    return int(match.group(1)) if match else None


def logged_evaluation_count(run_dir: Path) -> int | None:
    """Scored evaluations from the run's own log, or None if it has none yet.

    One line per scored evaluation, so one sequential read against a stat per
    evaluation directory: 214s of stats over 13k evaluations on Lustre, where
    the log is milliseconds. Matched the directory scan exactly on the 13k and
    71k runs it was measured against."""
    try:
        with open(run_dir / "run.log", "rb") as log:
            return sum(1 for line in log if b'"eval_id"' in line)
    except OSError:
        return None


def count_evaluations(run_dir: Path) -> int:
    """How many evaluations this run has actually scored.

    os.scandir rather than Path.glob: this is the busiest loop in a listing -
    one stat per evaluation directory, thousands of them on a long run - and
    glob spends as much again building a Path for every entry it walks."""
    counted = summary_evaluation_count(run_dir)
    if counted is None:
        counted = logged_evaluation_count(run_dir)
    if counted is not None:
        return counted
    try:
        # Records are eval-*.json (round 92) or, before, eval-*/metrics.json;
        # a kept evaluation's dir sits beside its record, so count names.
        with os.scandir(run_dir / "evaluations") as entries:
            names = {e.name.removesuffix(".json") for e in entries if e.name.startswith("eval-")
                     and (e.name.endswith(".json")
                          or os.path.exists(os.path.join(e.path, "metrics.json")))}
    except OSError:  # no evaluations directory yet
        return 0
    # And those a resume packed into records.jsonl (round 93), a name a line,
    # or a multi-node run appended to its records.<host>.jsonl (round 290).
    for path in [*(run_dir / "evaluations").glob("records.*.jsonl"), run_dir / "evaluations" / "records.jsonl"]:
        try:
            with open(path, "rb") as pack:
                names.update(line.partition(b"\t")[0].decode(errors="replace")
                             for line in pack if line.endswith(b"\n"))
        except OSError:
            pass
    return len(names)


# A finished run's count never changes, and taking it is a stat per evaluation: kept by run name,
# trusted while summary.json is unchanged (pruning rewrites it).
def counts_file() -> Path:
    return NESTED_SAMPLING_DIR / ".evaluation-counts.json"


def load_counts() -> dict:
    try:
        counts = json.loads(counts_file().read_text())
    except (OSError, ValueError):
        return {}
    return counts if isinstance(counts, dict) else {}


def save_counts(counts: dict) -> None:
    tmp = counts_file().with_name(f".evaluation-counts.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(counts))
        os.replace(tmp, counts_file())
    except OSError:  # a read-only checkout still lists, just slower
        tmp.unlink(missing_ok=True)


def finished_count(run_dir: Path, kept: dict, counts: dict) -> int:
    try:
        stat = (run_dir / "summary.json").stat()
    except OSError:
        return count_evaluations(run_dir)
    key = [stat.st_mtime_ns, stat.st_size]
    old = kept.get(run_dir.name)
    count = old[2] if isinstance(old, list) and len(old) == 3 and old[:2] == key else count_evaluations(run_dir)
    counts[run_dir.name] = [*key, count]
    return count


# Written by slurm.sh at submission, before the job starts: a queued run has only this.
SUBMITTED_SETTINGS = ".job-settings.env"
RUN_ARTIFACTS = ("run.env", "run.log", "summary.json", "evaluations", "chains", SUBMITTED_SETTINGS)


def summary_is_complete(run_dir: Path) -> bool:
    try:
        with open(run_dir / "summary.json", "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 64))
            return f.read().decode("utf-8", "replace").rstrip().endswith("}")
    except OSError:
        return False


RUN_ID_TS_RE = re.compile(r"(\d{8}T\d{6}Z)$")


def started_at(run_dir: Path) -> float:
    match = RUN_ID_TS_RE.search(run_dir.name)
    if match:
        try:
            return datetime.strptime(
                match.group(1), "%Y%m%dT%H%M%SZ"
            ).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    try:
        return run_dir.stat().st_mtime
    except OSError:
        return 0.0


def format_started(started: float, now: float | None = None) -> str:
    now = time.time() if now is None else now
    day = date.fromtimestamp(started)
    today = date.fromtimestamp(now)
    if day == today:
        label = "today"
    elif day == today - timedelta(days=1):
        label = "yesterday"
    else:
        label = time.strftime(
            "%a %d %b" if day.year == today.year else "%d %b %Y",
            time.localtime(started),
        )
    age = max(0.0, now - started)  # a stamp from the future is a skewed clock
    if age < 90:
        ago = "just now"
    elif age < 3600:
        ago = f"{int(age // 60)}m ago"
    elif age < 86400:
        ago = f"{int(age // 3600)}h ago"
    else:
        ago = f"{int(age // 86400)}d ago"
    return f"{label} {time.strftime('%H:%M', time.localtime(started))} ({ago})"


def describe(run_dir: Path, running: set[str], kept: dict, counts: dict) -> dict[str, object]:
    run_env = read_run_env(run_dir)
    space = read_parameter_space(run_dir)
    if not run_env.get("NS_METRIC") or not space:
        # summary.json can be tens of MB, so read it only as a fallback.
        summary = read_summary(run_dir)
        if not run_env.get("NS_METRIC") and isinstance(summary.get("metric"), str):
            run_env = {**run_env, "NS_METRIC": summary["metric"]}
        if not space and isinstance(summary.get("parameter_space"), list):
            space = summary["parameter_space"]
    # A run that died early recorded no box; show defaults.toml, flagged.
    from_defaults = not space
    if from_defaults:
        space = default_parameter_space()
    algorithm = run_env.get("NS_ALGORITHM") or run_dir.name.split("-", 1)[0]
    complete = summary_is_complete(run_dir)
    evaluations = finished_count(run_dir, kept, counts) if complete else count_evaluations(run_dir)
    resumable = any((run_dir / "chains").glob("*.resume"))
    submitted_only = not any((run_dir / a).exists() for a in RUN_ARTIFACTS if a != SUBMITTED_SETTINGS)
    if complete:
        status = "complete"
    elif str(run_dir.resolve()) in running:
        status = "queued" if submitted_only else "running"
    elif submitted_only:
        status = "not started"
    else:
        status = "resumable" if resumable else "incomplete"
    started = started_at(run_dir)
    return {
        "name": run_dir.name,
        "path": str(run_dir),
        "started": datetime.fromtimestamp(started, timezone.utc).isoformat(),
        "started_label": format_started(started),
        "algorithm": algorithm,
        "status": status,
        "evaluations": evaluations,
        "settings": run_env,
        "parameter_space": space,
        # True only when defaults.toml stands in for a box the run never wrote.
        "parameter_space_from_defaults": from_defaults and bool(space),
    }


def find_runs(running: set[str] | None = None) -> list[dict[str, object]]:
    if not NESTED_SAMPLING_DIR.is_dir():
        return []
    # One ps for the whole listing; one per run dominated its cost.
    if running is None:
        running = running_run_dirs()
    runs = sorted([d for d in NESTED_SAMPLING_DIR.iterdir() if d.is_dir() and any((d / artifact).exists() for artifact in RUN_ARTIFACTS)], key=lambda d: (started_at(d), d.name), reverse=True)
    kept, counts = load_counts(), {}
    described = [describe(d, running, kept, counts) for d in runs]
    if counts != kept:
        save_counts(counts)
    return described


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incomplete", action="store_true",
                        help="only the runs that stopped before finishing")
    parser.add_argument("--json", action="store_true", help="raw JSON instead of a table")
    args = parser.parse_args(argv)

    runs = find_runs()
    live = [r for r in runs if r["status"] == "running"]
    queued = [r for r in runs if r["status"] == "queued"]
    never = [r for r in runs if r["status"] == "not started"]
    unfinished = [r for r in runs if r["status"] in ("resumable", "incomplete")]
    if args.incomplete:
        runs = unfinished + never

    if args.json:
        print(json.dumps(runs, indent=2))
        return 0

    if not runs:
        where = "unfinished runs" if args.incomplete else "runs"
        print(f"No {where} under {NESTED_SAMPLING_DIR}/.")
        return 0

    width = max(len(str(r["name"])) for r in runs)
    evals = max(len("EVALS"), *(len(str(r["evaluations"])) for r in runs))
    print(f"{'RUN'.ljust(width)}  {'ALGORITHM':<9}  {'STATUS':<10}  "
          f"{'EVALS':>{evals}}  STARTED")
    for run in runs:
        print(
            f"{str(run['name']).ljust(width)}  {str(run['algorithm']):<9}  "
            f"{str(run['status']):<10}  {run['evaluations']:>{evals}}  "
            f"{run['started_label']}"
        )

    if live:
        print(f"\n{len(live)} run{'' if len(live) == 1 else 's'} still going. Check on it with:")
        for run in live:
            print(f"  ./ri health {run['name']}")
    if queued:
        print(f"\n{len(queued)} run{'' if len(queued) == 1 else 's'} waiting for Slurm to start "
              f"{'it' if len(queued) == 1 else 'them'}; `./ri health` works once it starts.")
    if never:
        print(f"\n{len(never)} run{'' if len(never) == 1 else 's'} submitted but never started "
              "(no job in the queue). Submit again with ./ri search, or delete:")
        for run in never:
            print(f"  rm -r {run['path']}")
    if unfinished:
        count = len(unfinished)
        print(f"\n{count} run{'' if count == 1 else 's'} stopped before finishing.")
        for status, lead in (
            ("resumable", "Continue where it left off, keeping every evaluation already done:"),
            ("incomplete", "No checkpoint, so the sampler starts over, "
                           "reusing the evaluations already scored:"),
        ):
            group = [r for r in unfinished if r["status"] == status]
            if group:
                print(lead)
                for run in group:
                    print(f"  ./ri resume {run['name']}")
    return 0


def self_check() -> None:
    import contextlib
    import io
    import shutil
    import tempfile

    global NESTED_SAMPLING_DIR, running_run_dirs, queued_job_names
    saved = NESTED_SAMPLING_DIR
    # Never the scheduler of whatever host runs this suite.
    queued_job_names = lambda: set()  # noqa: E731
    try:
        with tempfile.TemporaryDirectory() as tmp:
            NESTED_SAMPLING_DIR = Path(tmp)

            def score(eval_dir: Path) -> None:
                eval_dir.mkdir(parents=True)
                (eval_dir / "metrics.json").write_text("{}")

            done = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260101T000000Z"
            score(done / "evaluations" / "eval-0001-a")
            (done / "summary.json").write_text("{}")

            stopped = NESTED_SAMPLING_DIR / "wsclean-vlaa-20260102T000000Z"
            score(stopped / "evaluations" / "eval-0001-b")
            score(stopped / "evaluations" / "eval-0002-c")
            (stopped / "evaluations" / "eval-0003-d").mkdir()
            # A round-92 record, with the dir of what it keeps beside it: one.
            (stopped / "evaluations" / "eval-0004-e.json").write_text("{}")
            (stopped / "evaluations" / "eval-0004-e").mkdir()
            # Packed (round 93): one also a file, one only packed, one torn.
            (stopped / "evaluations" / "records.jsonl").write_text(
                'eval-0004-e\t{}\neval-0005-f\t{}\neval-0006-g\t{"ev')
            (stopped / "chains").mkdir()
            (stopped / "chains" / "wsclean_vlaa.resume").write_text("")
            (stopped / "run.env").write_text(
                "NS_ALGORITHM=wsclean\nNS_MPI_PROCS=7\nNS_METRIC='total_rms_jy - snr'\n"
            )
            (stopped / "parameter-space.json").write_text(
                '[{"name": "channel_count", "min": 1, "max": 8, "kind": "integer"}]'
            )

            runs = {r["name"]: r for r in find_runs(running=set())}
            assert runs[done.name]["status"] == "complete", runs[done.name]
            # A finished run's count is kept, and taken again once its summary.json changes.
            score(done / "evaluations" / "eval-0002-a")
            assert {r["name"]: r for r in find_runs(running=set())}[done.name]["evaluations"] == 1
            (done / "summary.json").write_text("{ }")
            assert {r["name"]: r for r in find_runs(running=set())}[done.name]["evaluations"] == 2
            assert runs[stopped.name]["status"] == "resumable", runs[stopped.name]
            assert runs[stopped.name]["evaluations"] == 4, runs[stopped.name]
            assert runs[stopped.name]["algorithm"] == "wsclean"
            assert runs[stopped.name]["settings"]["NS_METRIC"] == "total_rms_jy - snr"
            assert runs[stopped.name]["settings"]["NS_MPI_PROCS"] == "7"
            assert runs[stopped.name]["parameter_space"] == [
                {"name": "channel_count", "min": 1, "max": 8, "kind": "integer"}]
            # A recorded box is never relabelled as borrowed.
            assert runs[stopped.name]["parameter_space_from_defaults"] is False

            # Submitted but not started: slurm.sh's settings file is all there is.
            pending = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260104T000000Z"
            pending.mkdir()
            (pending / SUBMITTED_SETTINGS).write_text(
                "export NS_METRIC=total_rms_jy\nexport NS_NLIVE=500\nexport R2D2_DEVICE=cpu\n")
            queued = {r["name"]: r for r in find_runs(running={str(pending.resolve())})}[pending.name]
            assert queued["status"] == "queued", queued
            assert queued["algorithm"] == "r2d2", queued
            assert queued["settings"]["NS_NLIVE"] == "500", queued["settings"]
            gone = {r["name"]: r for r in find_runs(running=set())}[pending.name]
            assert gone["status"] == "not started", gone
            # Once the job writes run.env it is running, then the usual states.
            (pending / "run.env").write_text("NS_ALGORITHM=r2d2\nNS_NLIVE=500\n")
            started = {r["name"]: r for r in find_runs(running={str(pending.resolve())})}[pending.name]
            assert started["status"] == "running", started
            shutil.rmtree(pending)

            bare = NESTED_SAMPLING_DIR / "r2d2-vlaa-20260103T000000Z"
            bare.mkdir()
            (bare / "run.env").write_text("NS_ALGORITHM=r2d2\n")
            for rank in range(7):
                (bare / "evaluations" / f"eval-0001-{rank}").mkdir(parents=True)
            bare_run = {r["name"]: r for r in find_runs(running=set())}[bare.name]
            assert bare_run["status"] == "incomplete", bare_run
            assert bare_run["evaluations"] == 0, bare_run
            assert bare_run["parameter_space"] == default_parameter_space(), bare_run
            assert bare_run["parameter_space_from_defaults"] is True, bare_run
            (bare / "parameter-space.json").write_text('[{"name": "torn"')
            torn_space = {r["name"]: r for r in find_runs(running=set())}[bare.name]
            assert torn_space["parameter_space"] == default_parameter_space(), (
                "a torn file must not break listing")
            assert torn_space["parameter_space_from_defaults"] is True, torn_space
            (bare / "parameter-space.json").unlink()

            # A legacy or merged run has neither run.env nor parameter-space.json,
            # but the summary it finished with names the metric and the box.
            legacy = NESTED_SAMPLING_DIR / "r2d2-vlaa-merged-20251231T000000Z"
            legacy.mkdir()
            (legacy / "summary.json").write_text(json.dumps({
                "metric": "total_rms_jy",
                "parameter_space": [{"name": "observation_minutes", "min": 4.0, "max": 10.0}],
            }))
            legacy_run = {r["name"]: r for r in find_runs(running=set())}[legacy.name]
            assert legacy_run["settings"]["NS_METRIC"] == "total_rms_jy", legacy_run
            assert legacy_run["parameter_space"] == [
                {"name": "observation_minutes", "min": 4.0, "max": 10.0}], legacy_run
            # run.env still wins where it has an answer of its own.
            (legacy / "run.env").write_text("NS_METRIC=snr\n")
            assert {r["name"]: r for r in find_runs(running=set())
                    }[legacy.name]["settings"]["NS_METRIC"] == "snr"
            # Fields are read from above `evaluations`, ignoring decoys inside it.
            bulky = NESTED_SAMPLING_DIR / "r2d2-vlaa-bulky-20251230T000000Z"
            bulky.mkdir()
            (bulky / "summary.json").write_text(json.dumps({
                "metric": "off_source_rms_jy",
                "parameter_space": [{"name": "channel_count", "min": 1, "max": 8}],
                "evaluations": [{"metric": "decoy", "parameter_space": "decoy"}
                                ] * 20000,
            }, indent=2))
            assert (bulky / "summary.json").stat().st_size > 4 * SUMMARY_HEAD
            bulky_run = {r["name"]: r for r in find_runs(running=set())}[bulky.name]
            assert bulky_run["settings"]["NS_METRIC"] == "off_source_rms_jy", bulky_run
            assert bulky_run["parameter_space"] == [
                {"name": "channel_count", "min": 1, "max": 8}], bulky_run
            assert bulky_run["parameter_space_from_defaults"] is False, bulky_run
            # Only the head is read, so the bulk below it is never parsed.
            assert set(read_summary(bulky)) == set(SUMMARY_FIELDS), sorted(read_summary(bulky))
            # Fields below `evaluations` still found by a full parse.
            (bulky / "summary.json").write_text(json.dumps({
                "evaluations": [{"n": i} for i in range(20000)],
                "metric": "trailing_metric",
            }, indent=2))
            trailing = {r["name"]: r for r in find_runs(running=set())}[bulky.name]
            assert trailing["settings"]["NS_METRIC"] == "trailing_metric", trailing
            shutil.rmtree(bulky)

            # A torn summary must not break listing any more than a torn space does.
            (legacy / "run.env").unlink()
            (legacy / "summary.json").write_text('{"metric": "tot')
            torn = {r["name"]: r for r in find_runs(running=set())}[legacy.name]
            assert torn["settings"] == {}, torn
            # Nothing recorded at all falls back to defaults.toml, flagged.
            assert torn["parameter_space"] == default_parameter_space(), torn
            assert torn["parameter_space_from_defaults"] is True, torn
            shutil.rmtree(legacy)

            order = [r["name"] for r in find_runs(running=set())]
            assert order == [bare.name, stopped.name, done.name], order
            assert bare_run["started"] == "2026-01-03T00:00:00+00:00", bare_run
            assert bare_run["started_label"] == format_started(
                started_at(bare)), bare_run
            hand = NESTED_SAMPLING_DIR / "keep-this-one"
            hand.mkdir()
            (hand / "run.env").write_text("NS_ALGORITHM=r2d2\n")
            os.utime(hand, (0, datetime(2026, 1, 4, tzinfo=timezone.utc).timestamp()))
            assert [r["name"] for r in find_runs(running=set())][0] == hand.name

            noon = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc).timestamp()
            def label(offset_seconds: float) -> str:
                return format_started(noon - offset_seconds, noon)
            assert label(0).startswith("today "), label(0)
            assert label(0).endswith("(just now)"), label(0)
            assert label(2 * 3600).endswith("(2h ago)"), label(2 * 3600)
            assert label(20 * 60).endswith("(20m ago)"), label(20 * 60)
            midnight = datetime.fromtimestamp(noon).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp()
            assert label(noon - midnight + 60).startswith("yesterday "), \
                label(noon - midnight + 60)
            assert label(30 * 86400).endswith("(30d ago)"), label(30 * 86400)
            assert "2026" not in label(30 * 86400), label(30 * 86400)
            assert "2025" in label(400 * 86400), label(400 * 86400)
            assert label(-3600).endswith("(just now)"), label(-3600)

            (hand / "run.env").unlink()
            hand.rmdir()

            stray = NESTED_SAMPLING_DIR / "notes-20260103T000001Z"
            stray.mkdir()
            (stray / "scratch.txt").write_text("not a run\n")
            assert stray.name not in {r["name"] for r in find_runs(running=set())}
            for artifact in ("run.env", "run.log", "summary.json",
                             "evaluations", "chains"):
                target = stray / artifact
                target.mkdir() if artifact in ("evaluations", "chains") \
                    else target.write_text("")
                assert stray.name in {r["name"] for r in find_runs(running=set())}, \
                    artifact
                target.rmdir() if target.is_dir() else target.unlink()
            (stray / "scratch.txt").unlink()
            stray.rmdir()

            live = {str(stopped.resolve())}
            by_name = {r["name"]: r for r in find_runs(running=live)}
            assert by_name[stopped.name]["status"] == "running", by_name[stopped.name]
            assert by_name[done.name]["status"] == "complete", by_name[done.name]
            assert by_name[bare.name]["status"] == "incomplete", by_name[bare.name]

            assert {r["name"]: r for r in find_runs(running={str(done.resolve())})
                    }[done.name]["status"] == "complete"

            # One ps per listing, not per run directory.
            saved_running, calls = running_run_dirs, []
            running_run_dirs = lambda ps_output=None: (calls.append(1), live)[1]
            try:
                counted = find_runs()
            finally:
                running_run_dirs = saved_running
            assert len(counted) > 1, counted
            assert calls == [1], (len(calls), len(counted))

            rank = f"python3 /opt/ri-nested-sampling/polychord_r2d2.py --output-dir {stopped.resolve()} --nlive 50"
            ps_output = "\n".join([
                rank,
                f"mpirun --allow-run-as-root -np 16 {rank}",
                f"python3 /repo/scripts/lib/nested_sampling/r2d2_serve.py --fifo-dir {done.resolve()}/.r2d2-workers",
                "python3 /repo/scripts/nested-sampling-health.py",
            ])
            assert running_run_dirs(ps_output) == {str(stopped.resolve())}, running_run_dirs(ps_output)

            neighbour = f"{stopped.resolve()}-2"
            assert running_run_dirs(
                f"python3 polychord_r2d2.py --output-dir {stopped.resolve()}/ --nlive 5\n"
                f"python3 polychord_r2d2.py --output-dir {neighbour} --nlive 5"
            ) == {str(stopped.resolve()), neighbour}

            saved_running = running_run_dirs
            running_run_dirs = lambda ps_output=None: live
            try:
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    assert main([]) == 0
            finally:
                running_run_dirs = saved_running
            text = out.getvalue()
            assert "1 run still going" in text, text
            assert f"./ri health {stopped.name}" in text, text
            assert f"./ri resume {stopped.name}" not in text, text
            assert "1 run stopped before finishing." in text, text
            assert f"./ri resume {bare.name}" in text, text
            assert "starts over" in text, text
            assert "Continue where it left off" not in text, text

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                assert main([]) == 0
            text = out.getvalue()
            continue_at, over_at = (text.index("Continue where it left off"),
                                    text.index("starts over"))
            assert continue_at < text.index(f"./ri resume {stopped.name}") < over_at, text
            assert over_at < text.index(f"./ri resume {bare.name}"), text
            assert f"{bare.name:<29}  r2d2       incomplete      0  " in text, text
            assert text.index("STARTED") < text.index(bare.name), text
            for run_dir in (bare, stopped, done):
                assert format_started(started_at(run_dir)) in text, run_dir
            assert text.index(bare.name) < text.index(stopped.name) < \
                text.index(done.name), text

            whole = (done / "summary.json").read_text()
            (done / "summary.json").write_text('{\n  "evaluations": [\n    {\n      "eval')
            torn_run = {r["name"]: r for r in find_runs(running=set())}[done.name]
            assert torn_run["status"] == "incomplete", torn_run
            (done / "summary.json").write_text(whole)
            assert {r["name"]: r for r in find_runs(running=set())
                    }[done.name]["status"] == "complete"
    finally:
        NESTED_SAMPLING_DIR = saved
    print("nested-sampling-runs self-check passed")


if __name__ == "__main__":
    if os.environ.get("NESTED_SAMPLING_RUNS_SELF_CHECK") == "1":
        self_check()
    else:
        sys.exit(main())
