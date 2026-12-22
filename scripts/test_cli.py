#!/usr/bin/env python3
"""Self-check ./ri argument dispatch, environment precedence, and help output."""

import argparse
import importlib.machinery
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "ri"

spec = importlib.util.spec_from_loader(
    "ri", importlib.machinery.SourceFileLoader("ri", str(CLI_PATH))
)
ri = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ri)

failures = []


def check(what, expected, actual):
    if actual == expected:
        print(f"ok   {what}")
    else:
        print(f"FAIL {what}: expected {expected!r}, got {actual!r}", file=sys.stderr)
        failures.append(what)


def plan(*argv):
    args = ri.build_parser().parse_args(argv)
    if args.handler is ri.do_record and args.command[:1] == ["--"]:
        args.command = args.command[1:]
    return args.handler(args)


with tempfile.TemporaryDirectory() as _fake_bin:
    (Path(_fake_bin) / "sbatch").write_text("#!/bin/sh\n")
    (Path(_fake_bin) / "sbatch").chmod(0o755)
    _path = f"{_fake_bin}:{os.environ['PATH']}"
    _base = {k: v for k, v in os.environ.items() if k not in ("SLURM_JOB_ID", "NS_SBATCH")}
    check(
        "a search leaves as a job only where the site submits: CSD3 outside a job, unless NS_SBATCH=0",
        [False, False, True, False, False],
        [ri.site_submits({**_base, "RI_SITE": "local", "PATH": _path}),
         ri.site_submits({**_base, "RI_SITE": "csd3"}),
         ri.site_submits({**_base, "RI_SITE": "csd3", "PATH": _path}),
         ri.site_submits({**_base, "RI_SITE": "csd3", "PATH": _path, "SLURM_JOB_ID": "1"}),
         ri.site_submits({**_base, "RI_SITE": "csd3", "PATH": _path, "NS_SBATCH": "0"})],
    )

check(
    "search --device reaches the R2D2 run script",
    {"R2D2_DEVICE": "cuda"},
    plan("search", "r2d2", "--device", "cuda")[0],
)

check(
    "search flags become NS_* overrides",
    {"NS_NLIVE": "8", "NS_METRIC": "-snr", "NS_MPI_PROCS": "1"},
    plan("search", "wsclean", "--nlive", "8", "--metric=-snr", "--mpi-procs", "1")[0],
)

check(
    "search --nodes reaches the run script",
    {"NS_NODES": "2"},
    plan("search", "r2d2", "--nodes", "2")[0],
)

check(
    "search --mgain reaches the run script",
    {"NS_WSCLEAN_MGAIN": "0.9"},
    plan("search", "wsclean", "--mgain", "0.9")[0],
)

check(
    "search --niter reaches the run script",
    {"NS_WSCLEAN_NITER": "100"},
    plan("search", "wsclean", "--niter", "100")[0],
)

check(
    "search --retries 0 reaches the run script",
    {"NS_RETRIES": "0"},
    plan("search", "wsclean", "--retries", "0")[0],
)

check(
    "search --stall-timeout 0 reaches the run script",
    {"NS_STALL_TIMEOUT": "0"},
    plan("search", "wsclean", "--stall-timeout", "0")[0],
)

check(
    "search --tune/--no-tune become 1/0, with a budget",
    ({"NS_WSCLEAN_TUNE": "1", "NS_WSCLEAN_TUNE_BUDGET": "12"}, {"NS_WSCLEAN_TUNE": "0"}),
    (plan("search", "wsclean", "--tune", "--tune-budget", "12")[0],
     plan("search", "wsclean", "--no-tune")[0]),
)

check(
    "search --synchronous/--no-synchronous become 1/0",
    ({"NS_SYNCHRONOUS": "1"}, {"NS_SYNCHRONOUS": "0"}),
    (plan("search", "wsclean", "--synchronous")[0],
     plan("search", "wsclean", "--no-synchronous")[0]),
)


check(
    "search --keep-measurement-sets/--no-... become 1/0",
    ({"NS_KEEP_MEASUREMENT_SETS": "1"}, {"NS_KEEP_MEASUREMENT_SETS": "0"}),
    (plan("search", "wsclean", "--keep-measurement-sets")[0],
     plan("search", "wsclean", "--no-keep-measurement-sets")[0]),
)


check(
    "unset flags leave the environment alone",
    {},
    plan("search", "r2d2")[0],
)

check(
    # No image build in front of it: the SIFs are whatever `./ri images
    # import` last made, and the run script refuses to start without them.
    "a search runs its script and nothing else",
    [["scripts/run-nested-sampling-r2d2.sh"]],
    plan("search", "r2d2")[1],
)

check(
    "--then runs a second search after the first",
    [
        ["scripts/run-nested-sampling.sh"],
        ["env", "OUTPUT_DIR=", "scripts/run-nested-sampling-r2d2.sh"],
    ],
    plan("search", "wsclean", "--then", "r2d2")[1],
)

check(
    # Plot first: the report's comparisons page collects the figures on disk,
    # so a report built before the plot would not show it.
    "--plot and --report follow a --then pair, in that order",
    [
        ["scripts/run-nested-sampling.sh"],
        ["env", "OUTPUT_DIR=", "scripts/run-nested-sampling-r2d2.sh"],
        ["uv", "run", "scripts/plot-merged-likelihood-compare.py", "--last"],
        ["scripts/generate-report.sh"],
    ],
    plan("search", "wsclean", "--then", "r2d2", "--plot", "--report")[1],
)

check(
    "--report without --plot leaves the plotting out",
    [["scripts/run-nested-sampling.sh"], ["scripts/generate-report.sh"]],
    plan("search", "wsclean", "--report")[1],
)

check(
    "neither flag changes a plain search",
    [["scripts/run-nested-sampling.sh"]],
    plan("search", "wsclean")[1],
)

# --output-dir names the first search's directory. The second has to claim its
# own, or it would be pointed at a directory the first one has just finished in.
check(
    "a chained search does not inherit --output-dir",
    ["results/nested-sampling/x", ""],
    [
        plan("search", "wsclean", "--then", "r2d2", "--output-dir",
             "results/nested-sampling/x")[0]["OUTPUT_DIR"],
        plan("search", "wsclean", "--then", "r2d2", "--output-dir",
             "results/nested-sampling/x")[1][-1][1].split("=", 1)[1],
    ],
)

check(
    "benchmark --mpi-procs reaches benchmark",
    [["uv", "run", "scripts/bench.py", "run", "wsclean",
      "--preset", "default", "--repeat", "1", "--mpi-procs", "16"]],
    plan("bench", "run", "wsclean", "--mpi-procs", "16")[1],
)

check(
    "benchmark --omp-threads reaches benchmark",
    [["uv", "run", "scripts/bench.py", "run", "r2d2",
      "--preset", "default", "--repeat", "1", "--omp-threads", "4"]],
    plan("bench", "run", "r2d2", "--omp-threads", "4")[1],
)

check(
    "search --enable-param/--disable-param join into NS_*_PARAMS",
    {"NS_ENABLE_PARAMS": "source_offset_fraction", "NS_DISABLE_PARAMS": "channel_count,observation_minutes"},
    plan(
        "search", "wsclean", "--enable-param", "source_offset_fraction",
        "--disable-param", "channel_count", "--disable-param", "observation_minutes",
    )[0],
)

check(
    "params lists the parameter space",
    ({}, [["uv", "run", "scripts/list-parameter-space.py"]]),
    plan("params"),
)

check(
    "params --enable-param/--disable-param preview the same override",
    {"NS_DISABLE_PARAMS": "source_offset_fraction"},
    plan("params", "--disable-param", "source_offset_fraction")[0],
)

check(
    "runs passes its selectors through",
    ({}, [["uv", "run", "scripts/nested-sampling-runs.py", "--incomplete", "--json"]]),
    plan("runs", "--incomplete", "--json"),
)

check(
    "runs with no selectors lists everything",
    ({}, [["uv", "run", "scripts/nested-sampling-runs.py"]]),
    plan("runs"),
)

check(
    "health with no arguments leaves the run choice to the script",
    ({}, [["uv", "run", "scripts/nested-sampling-health.py"]]),
    plan("health"),
)

check(
    "health passes a run name and its thresholds through",
    ({}, [["uv", "run", "scripts/nested-sampling-health.py",
           "r2d2-vlaa-20260827T101500Z", "--stale-seconds", "30.0", "--json"]]),
    plan("health", "r2d2-vlaa-20260827T101500Z", "--stale-seconds", "30", "--json"),
)

check(
    "health --all asks about every run",
    ({}, [["uv", "run", "scripts/nested-sampling-health.py", "--all"]]),
    plan("health", "--all"),
)

check(
    "health --monitor passes the redraw interval through",
    ({}, [["uv", "run", "scripts/nested-sampling-health.py",
           "--monitor", "--interval", "10.0"]]),
    plan("health", "--monitor", "--interval", "10"),
)

with tempfile.TemporaryDirectory() as tui_tmp:
    # ./ri tui runs a binary named for the sources it was built from, so point
    # those sources somewhere writable rather than at the real tui/.
    saved_tui = ri.TUI_DIR, ri.TUI_BUILD_DIR
    ri.TUI_DIR = tui_tmp
    ri.TUI_BUILD_DIR = str(Path(tui_tmp) / ".build")
    for name, body in (("main.go", "package main\n"), ("go.mod", "module ri-tui\n"),
                       ("go.sum", ""), ("notes.txt", "not an input to the build\n")):
        (Path(tui_tmp) / name).write_text(body)

    binary = ri.tui_binary()
    check(
        "tui builds the Go module in tui/ when it has not been built yet",
        ({}, [["mkdir", "-p", ri.TUI_BUILD_DIR],
              ["go", "-C", "tui", "build", "-o", binary, "."],
              ["find", ri.TUI_BUILD_DIR, "-name", "ri-tui-*",
               "!", "-name", Path(binary).name, "-delete"],
              [binary]]),
        plan("tui"),
    )

    Path(ri.TUI_BUILD_DIR).mkdir()
    Path(binary).touch()
    check(
        "tui runs the built binary without going near the Go toolchain",
        ({}, [[binary]]),
        plan("tui"),
    )

    (Path(tui_tmp) / "main.go").write_text("package main\n// edited\n")
    check("an edited source is a different binary, so the stale one is not run",
          False, ri.tui_binary() == binary)
    edited = ri.tui_binary()
    (Path(tui_tmp) / "notes.txt").write_text("still not an input\n")
    check("a file the build does not read does not change the binary",
          edited, ri.tui_binary())

    ri.TUI_DIR, ri.TUI_BUILD_DIR = saved_tui

check(
    "health sends a run and --all together rather than picking one",
    ({}, [["uv", "run", "scripts/nested-sampling-health.py", "somerun", "--all"]]),
    plan("health", "somerun", "--all"),
)

check(
    "resume passes the run through and nothing else",
    ({}, [["scripts/resume-nested-sampling-run.sh", "r2d2-vlaa-20260827T101500Z"]]),
    plan("resume", "r2d2-vlaa-20260827T101500Z"),
)

check(
    "search and resume --account/--partition/--time/--qos reach the site's submit hook",
    ({"RI_JOB_ACCOUNT": "PROJ-CPU", "RI_JOB_PARTITION": "sapphire", "RI_JOB_TIME": "12:00:00",
      "RI_JOB_QOS": "intr"},) * 2,
    (plan("search", "r2d2", "--account", "PROJ-CPU", "--partition", "sapphire",
          "--time", "12:00:00", "--qos", "intr")[0],
     plan("resume", "r2d2-vlaa-20260827T101500Z", "--account", "PROJ-CPU",
          "--partition", "sapphire", "--time", "12:00:00", "--qos", "intr")[0]),
)

check(
    "report selectors become the script's variables",
    {"LAST": "1", "FORCE": "1"},
    plan("report", "--last", "1", "--force")[0],
)

check(
    "the boolean report selectors stay out when not asked for",
    {},
    plan("report")[0],
)

check(
    # The summaries are written on the host because finding a run in progress
    # reads its process table, which the rendering container does not have.
    "report --live writes the live summaries before the report is built",
    ({"LIVE": "1"},
     [["uv", "run", "scripts/live_runs.py"], ["scripts/generate-report.sh"]]),
    plan("report", "--live"),
)

check(
    "serve overrides only what was asked for",
    ({"REPORT_PORT": "9000"}, [["scripts/serve-report.sh"]]),
    plan("serve", "--port", "9000"),
)

check(
    "serve with no flags leaves the environment alone",
    {},
    plan("serve")[0],
)

check(
    "self-check with no target runs every set",
    [["scripts/self-check.sh", "all"]],
    plan("self-check")[1],
)

check(
    "self-check takes one set at a time",
    [["scripts/self-check.sh", "simulate"]],
    plan("self-check", "simulate")[1],
)

check(
    "self-check reaches the r2d2 imaging worker's own set",
    [["scripts/self-check.sh", "r2d2-serve"]],
    plan("self-check", "r2d2-serve")[1],
)

check(
    "self-check reaches the wsclean fork server's own set",
    [["scripts/self-check.sh", "zygote"]],
    plan("self-check", "zygote")[1],
)

check(
    "smoke with no target runs both imagers",
    [["scripts/smoke-test-wsclean.sh"], ["scripts/smoke-test-r2d2.sh"]],
    plan("smoke")[1],
)

check(
    "--native builds the host-optimized WSClean",
    ({"WSCLEAN_TARGET_CPU": "native"}, [["scripts/build.sh", "wsclean"]]),
    plan("build", "wsclean", "--native"),
)

check(
    "images import/export dispatch to the SIF script, patch-wsclean to its own",
    ([["scripts/images.sh", "export"]], [["scripts/images.sh", "import", "/x"]],
     [["scripts/patch-wsclean-sif.sh"]], [["scripts/patch-wsclean-sif.sh", "/x.sif"]]),
    (plan("images", "export")[1], plan("images", "import", "/x")[1],
     plan("images", "patch-wsclean")[1], plan("images", "patch-wsclean", "/x.sif")[1]),
)

check(
    "link commands go to scripts/link.py whole, flags and all",
    [(True, ["uv", "run", "scripts/link.py", "pull", "--all"]),
     (False, ["uv", "run", "scripts/link.py", "remote", "--", "search", "wsclean", "--nlive", "8"]), None],
    [ri.link_command(["-n", "pull", "--all"]),
     ri.link_command(["remote", "--", "search", "wsclean", "--nlive", "8"]), ri.link_command(["runs"])],
)

check(
    "equivalence dispatches, and --rescore scores once with no retry or ledger row",
    ([["uv", "run", "scripts/equivalence.py", "check", "r1", "--json"]],
     {"NS_RESCORE": "x.jsonl", "NS_RETRIES": "0", "NS_BENCH_RECORD": "0"}),
    (plan("equivalence", "check", "r1", "--json")[1], plan("search", "wsclean", "--rescore", "x.jsonl")[0]),
)

check(
    "images sif/push and site dispatch",
    ([["scripts/images.sh", "sif", "r2d2", "wsclean"]], [["scripts/images.sh", "push", "csd3"]],
     ["scripts/lib/sites.py", "--show", "--json"]),
    (plan("images", "sif", "r2d2", "wsclean")[1], plan("images", "push", "csd3")[1],
     plan("site", "--json")[1][0][-3:]),
)

check(
    "search without --native leaves WSCLEAN_TARGET_CPU alone",
    False,
    "WSCLEAN_TARGET_CPU" in plan("search", "wsclean")[0],
)

check(
    "host-side analysis goes through uv",
    [["uv", "run", "scripts/profile-nested-sampling-run.py", "results/x", "--json"]],
    plan("profile", "results/x", "--json")[1],
)

check(
    "profile --phases reaches the profiler",
    [["uv", "run", "scripts/profile-nested-sampling-run.py", "results/x", "--phases"]],
    plan("profile", "results/x", "--phases")[1],
)

check(
    "profile --over-time reaches the profiler",
    [["uv", "run", "scripts/profile-nested-sampling-run.py", "results/x", "--over-time"]],
    plan("profile", "results/x", "--over-time")[1],
)

check(
    "profile --r2d2-phases reaches the profiler",
    [["uv", "run", "scripts/profile-nested-sampling-run.py", "results/x", "--r2d2-phases"]],
    plan("profile", "results/x", "--r2d2-phases")[1],
)

check(
    "bench with no subcommand prints the table",
    ({}, [["uv", "run", "scripts/bench.py"]]),
    plan("bench"),
)

check(
    "bench run measures the imager",
    [["uv", "run", "scripts/bench.py", "run", "wsclean",
      "--preset", "default", "--repeat", "3"]],
    plan("bench", "run", "wsclean", "--repeat", "3")[1],
)

check(
    "bench run passes an interleaved setting through",
    [["uv", "run", "scripts/bench.py", "run", "wsclean",
      "--preset", "default", "--repeat", "3",
      "--interleave", "NS_WSCLEAN_MGAIN", "0.8", "0.9"]],
    plan("bench", "run", "wsclean", "--repeat", "3",
         "--interleave", "NS_WSCLEAN_MGAIN", "0.8", "0.9")[1],
)

check(
    "benchmark allows explicit oversubscription probes",
    [["uv", "run", "scripts/bench.py", "run", "wsclean",
      "--preset", "default", "--repeat", "1", "--mpi-procs", "21",
      "--allow-oversubscription"]],
    plan("bench", "run", "wsclean", "--mpi-procs", "21",
         "--allow-oversubscription")[1],
)

check(
    "bench record names the run to add",
    [["uv", "run", "scripts/bench.py", "record", "wsclean-vlaa-20260827T101500Z"]],
    plan("bench", "record", "wsclean-vlaa-20260827T101500Z")[1],
)

check(
    "nested plot subcommands dispatch",
    [["uv", "run", "scripts/anesthetic-gui.py", "results/x"]],
    plan("plot", "gui", "results/x")[1],
)

check(
    "plot likelihood compares the merged runs by default",
    [["uv", "run", "scripts/plot-merged-likelihood-compare.py"]],
    plan("plot", "likelihood")[1],
)

check(
    "plot likelihood --last reaches the plotting script",
    [["uv", "run", "scripts/plot-merged-likelihood-compare.py", "--last"]],
    plan("plot", "likelihood", "--last")[1],
)

check(
    "plot likelihood passes on the two runs it is given",
    [["uv", "run", "scripts/plot-merged-likelihood-compare.py", "results/a", "results/b"]],
    plan("plot", "likelihood", "results/a", "results/b")[1],
)

check(
    "plot gui --live asks for the run in progress",
    [["uv", "run", "scripts/anesthetic-gui.py", "--live"]],
    plan("plot", "gui", "--live")[1],
)

check(
    # Neither is dropped: refusing the pair is the viewer's job, and a silently
    # ignored run argument would plot a different run than the one named.
    "plot gui --live with a named run leaves both for the viewer to refuse",
    [["uv", "run", "scripts/anesthetic-gui.py", "--live", "results/x"]],
    plan("plot", "gui", "--live", "results/x")[1],
)

check(
    "record passes the recorded command through verbatim",
    [[
        "scripts/record-environment.sh", "--tool", "r2d2", "--image", "img:tag",
        "--", "docker", "run", "--rm", "img:tag",
    ]],
    plan("record", "--tool", "r2d2", "--image", "img:tag",
         "--", "docker", "run", "--rm", "img:tag")[1],
)

dry = subprocess.run(
    [sys.executable, str(CLI_PATH), "--dry-run", "search", "wsclean",
     "--seed", "7"],
    capture_output=True, text=True, check=True,
)
check(
    "--dry-run prints the environment with the command",
    "NS_SEED=7 scripts/run-nested-sampling.sh\n",
    dry.stdout,
)

def command_paths(parser, prefix=()):
    yield list(prefix)
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from command_paths(sub, (*prefix, name))


for path in command_paths(ri.build_parser()):
    result = subprocess.run(
        [sys.executable, str(CLI_PATH), *path, "--help"],
        capture_output=True, text=True, check=False,
    )
    label = " ".join(["./ri", *path, "--help"])
    check(f"{label} renders", (0, True), (result.returncode, bool(result.stdout)))

def load_script(name):
    path = REPO_ROOT / "scripts" / name
    loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(path))
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


with tempfile.TemporaryDirectory() as tmp:
    # Through a symlink on purpose: reproduces macOS's /var symlink, where a
    # stray resolve() on a bare run name once broke only macOS.
    real = Path(tmp) / "real"
    real.mkdir()
    runs_dir = Path(tmp) / "runs"
    runs_dir.symlink_to(real)

    named = Path(runs_dir) / "wsclean-vlaa-20260101T000000Z"
    named.mkdir()
    elsewhere = Path(runs_dir) / "elsewhere"
    elsewhere.mkdir()
    for script, resolver in (("profile-nested-sampling-run.py", "resolve_run"),
                             ("merge-nested-sampling-runs.py", "resolve_run_dir"),
                             ("bench.py", "resolve_run"),
                             ("anesthetic-gui.py", "resolve_target")):
        module = load_script(script)
        module.NESTED_SAMPLING_DIR = Path(runs_dir)
        resolve = getattr(module, resolver)
        wants_path = script == "anesthetic-gui.py"

        def resolved(raw):
            return resolve(Path(raw) if wants_path else raw)

        check(f"{script} resolves a bare run name", named, resolved(named.name))
        check(f"{script} keeps a path that exists", elsewhere.resolve(),
              resolved(str(elsewhere)))
        unknown = "/tmp/ri-no-such-run"
        check(f"{script} leaves an unknown path alone", Path(unknown).resolve(),
              resolved(unknown))

if failures:
    print(f"{len(failures)} check(s) failed", file=sys.stderr)
    sys.exit(1)
print("all checks passed")
