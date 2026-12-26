"""The ri-reproducibility page: runs, the parameter space, new searches here and on CSD3 (README.md)."""

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
import tomllib
from datetime import UTC, datetime
from glob import glob
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP = Path(__file__).parent
REPO = Path(os.environ.get("RI_REPO", APP.parent))
STATE = Path(os.environ.get("LIFEOS_STATE", "/state"))
IMAGE = os.environ.get("RI_IMAGE", "ri-lifeos:local")
HOME = os.environ.get("HOME", "/root")
SOCKET = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock").removeprefix("unix://")
RESULTS = REPO / "results" / "nested-sampling"
REPORT = REPO / "reports" / "nested-sampling-report"
CSD3_REPORT = STATE / "csd3-report"  # a copy of CSD3's, readable while CSD3 is not
CSD3_RUNS = STATE / "csd3-runs.json"  # the last list read, likewise
CSD3_CHAINS = STATE / "csd3-chains"  # of the CSD3 runs compared here
COMPARISONS = REPO / "reports" / "likelihood-comparisons"  # where ./ri plot likelihood writes
DEFAULTS = REPO / "defaults.toml"
MASTER = STATE / "csd3.sock"  # the ssh master log_in opens
MAX_BODY = 1 << 20
NAME = re.compile(r"^[A-Za-z0-9][\w.-]*$")
# ./ri search's flags this page sets, all of the form --flag=value
FLAGS = {"nlive", "num-repeats", "max-ndead", "seed", "metric", "mpi-procs", "niter", "mgain", "tune-budget", "retries",
         "stall-timeout", "omp-threads"}  # fmt: skip
SLURM = {"account", "partition", "time", "qos", "nodes", "device"}
VALUE = re.compile(r"^[\w.:+\-*/() ]{1,80}$")
SETTINGS = ("NS_NLIVE", "NS_NUM_REPEATS", "NS_MAX_NDEAD", "NS_SEED", "NS_METRIC", "NS_MPI_PROCS", "NS_NODES")


class Refused(Exception):
    pass


def read(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


def ri(*args: str, timeout: float = 60, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["./ri", *args], cwd=REPO, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})})  # fmt: skip


def stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


# --- runs on this server ---------------------------------------------------

runs_cache: dict = {"at": 0.0, "runs": None, "error": ""}
runs_lock = threading.Lock()


def trim(run: dict) -> dict:
    return {
        "name": run["name"],
        "algorithm": run.get("algorithm") or "",
        "status": run.get("status") or "",
        "evaluations": run.get("evaluations") or 0,
        "started": run.get("started") or "",
        "settings": {k: v for k, v in (run.get("settings") or {}).items() if k in SETTINGS},
        "space": [{k: p.get(k) for k in ("name", "min", "max")} for p in run.get("parameter_space") or []],
    }


def refresh_runs() -> None:
    try:
        done = ri("runs", "--json", timeout=120)
        if done.returncode:
            raise Refused(done.stderr.strip()[-500:] or f"./ri runs exited {done.returncode}")
        runs_cache.update(runs=[trim(r) for r in json.loads(done.stdout)], error="")
    except (Refused, ValueError, subprocess.TimeoutExpired) as e:
        runs_cache["error"] = str(e)
    finally:
        runs_cache["at"] = time.time()
        runs_lock.release()


def runs(fresh: bool = False) -> dict:
    """./ri runs --json, at most 10 s old; later reads run in the background."""
    if (fresh or time.time() - runs_cache["at"] > 10) and runs_lock.acquire(blocking=False):
        if runs_cache["runs"] is None or fresh:
            refresh_runs()
        else:
            threading.Thread(target=refresh_runs, daemon=True).start()
    elif fresh or runs_cache["runs"] is None:
        with runs_lock:  # a read under way in another request
            pass
    return {"runs": runs_cache["runs"] or [], "error": runs_cache["error"]}


summaries: dict = {}
SUMMARY_FIELDS = ("metric", "polychord", "worst_evaluation", "total_wall_seconds")
SUMMARY_END = 1 << 16


def summary_ends(path: Path) -> dict:
    """SUMMARY_FIELDS from either side of `evaluations`, hundreds of MB; the whole file when they are not there."""
    try:
        with path.open("rb") as f:
            head = f.read(SUMMARY_END).decode(errors="replace")
        end = tail(path, SUMMARY_END)
        first = json.loads(head[: head.index('"evaluations"')].rstrip().rstrip(",") + "}")
        s = first | json.loads("{" + end[end.index('"worst_evaluation"') :])
        return {k: s[k] for k in SUMMARY_FIELDS}
    except (OSError, ValueError, KeyError):
        s = read(path, {})
        return {k: s.get(k) for k in SUMMARY_FIELDS}


def summary(name: str) -> dict | None:
    """The finished run's headline numbers, read once per change."""
    path = RESULTS / name / "summary.json"
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if summaries.get(name, (None,))[0] != mtime:
        summaries[name] = (mtime, summary_ends(path))
    return summaries[name][1]


def tail(path: Path, size: int = 6000) -> str:
    try:
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, 2) - size))
            return f.read().decode(errors="replace")
    except OSError:
        return ""


def detail(name: str) -> dict:
    if not NAME.match(name) or not (RESULTS / name).is_dir():
        raise Refused(f"no run {name}")
    try:  # its report, as ./ri health prints it, so this page says what the terminal does
        health = ri("health", str(RESULTS / name), timeout=30, env={"NO_COLOR": "1"}).stdout
    except subprocess.TimeoutExpired:
        health = ""
    return {
        "run": next((r for r in runs()["runs"] if r["name"] == name), {"name": name}),
        "health": health,
        "summary": summary(name),
        "log": tail(RESULTS / name / "run.log"),
        "report": (REPORT / f"{name}.html").is_file(),
    }


# --- launches: ./ri in a container of its own, so it outlives this one ------

launches_lock = threading.Lock()


def launches() -> list[dict]:
    """What this page started, newest first, with each local container's state."""
    with launches_lock:
        known = read(STATE / "launches.json", [])
    ps = subprocess.run(["docker", "ps", "-a", "--filter", "label=ri.lifeos", "--format", "{{json .}}"],
                        capture_output=True, text=True, timeout=20)  # fmt: skip
    state = {}
    for line in ps.stdout.splitlines():
        c = json.loads(line)
        state[c["Names"]] = {"state": c["State"], "status": c["Status"]}
    for launch in known:
        if launch.get("container"):
            launch.update(state.get(launch["container"], {"state": "gone", "status": ""}))
    return known


def record(launch: dict) -> None:
    with launches_lock:
        known = [launch, *read(STATE / "launches.json", [])]
        for old in known[30:]:  # ponytail: the last 30 are kept, which is plenty to look back on
            if old.get("container"):
                subprocess.run(["docker", "rm", "-f", old["container"]], capture_output=True)
        write(STATE / "launches.json", known[:30])


def start(kind: str, name: str, args: list[str]) -> dict:
    container = f"ri-{kind}-{name}"
    mounts = [str(REPO), SOCKET, f"{HOME}/.local/share/uv", f"{HOME}/.cache/uv", f"{HOME}/.cache/ri", "/nix/store", "/tmp", "/dev/shm"]
    cmd = ["docker", "run", "-d", "--name", container, "--label", f"ri.lifeos={kind}", "--pid", "host",
           "--privileged",  # Apptainer mounts its images; Docker here is rootless, so this is still only the owner
           "--log-opt", "max-size=20m", "--log-opt", "max-file=1",  # a progress bar redraws for days
           "-w", str(REPO), "-e", f"HOME={HOME}", "-e", f"DOCKER_HOST=unix://{SOCKET}",
           "-e", "OMPI_ALLOW_RUN_AS_ROOT=1", "-e", "OMPI_ALLOW_RUN_AS_ROOT_CONFIRM=1",  # root here is the owner
           "-e", f"RI_SITE={os.environ.get('RI_SITE', '')}",  # a container's hostname matches no site
           # the rank budget the owner's own shells keep, so searches started here and there share it
           "-e", "NS_RANK_BUDGET_DIR=/tmp/ri-ns-rank-budget-1000",
           *[a for m in mounts for a in ("-v", f"{m}:{m}")], IMAGE, "/app/launch.sh", "./ri", *args]  # fmt: skip
    done = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise Refused(done.stderr.strip()[-500:])
    launch = {"kind": kind, "name": name, "where": "local", "container": container, "args": args,
              "at": time.time(), "state": "running", "status": "Up"}  # fmt: skip
    record(launch)
    return launch


def search_args(body: dict) -> list[str]:
    imager = body.get("imager")
    if imager not in ("wsclean", "r2d2"):
        raise Refused("imager is wsclean or r2d2")
    args = []
    if body.get("then"):
        if body["then"] not in ("wsclean", "r2d2"):
            raise Refused("then is wsclean or r2d2")
        args += ["--then", body["then"]]
    for flag, value in (body.get("flags") or {}).items():
        value = str(value).strip()
        if not value:
            continue
        if flag not in FLAGS or not VALUE.match(value):
            raise Refused(f"--{flag}={value} is not a search setting")
        args.append(f"--{flag}={value}")
    if body.get("synchronous") is not None:
        args.append("--synchronous" if body["synchronous"] else "--no-synchronous")
    if body.get("tune") is not None:
        args.append("--tune" if body["tune"] else "--no-tune")
    for key, flag in (("enable", "--enable-param"), ("disable", "--disable-param")):
        for p in body.get(key) or []:
            if not NAME.match(p):
                raise Refused(f"no parameter {p}")
            args += [flag, p]
    return args


def search(body: dict) -> dict:
    if body.get("where") == "csd3":
        return csd3_search(body)
    args = search_args(body)
    args += ["--plot"] * bool(body.get("plot")) + ["--report"] * bool(body.get("report"))
    RESULTS.mkdir(parents=True, exist_ok=True)
    for _ in range(5):  # a run is named by its second, as ./ri names it
        name = f"{body['imager']}-vlaa-{stamp()}"
        try:
            (RESULTS / name).mkdir()
            break
        except FileExistsError:
            time.sleep(1)
    else:
        raise Refused("could not claim a run directory")
    try:
        return start("search", name, ["search", body["imager"], "--output-dir", f"results/nested-sampling/{name}", *args])
    except Refused:
        (RESULTS / name).rmdir()
        raise


def resume(body: dict) -> dict:
    name = body.get("name", "")
    if body.get("where") == "csd3":
        if not NAME.match(name):
            raise Refused(f"no run {name}")
        out = csd3_ri(f"resume {shlex.quote(name)}", 180)
        csd3_cache["asked"] = 0
        launch = {"kind": "resume", "name": name, "where": "csd3", "at": time.time(), "output": out}
        record(launch)
        return launch
    if not NAME.match(name) or not (RESULTS / name).is_dir():
        raise Refused(f"no run {name}")
    return start("resume", f"{name}-{stamp()}", ["resume", name])


def stop(body: dict) -> dict:
    container = body.get("container", "")
    if not any(launch.get("container") == container for launch in read(STATE / "launches.json", [])):
        raise Refused("this page did not start that")
    # its traps take the sidecars down, which takes a while: answered now, done behind
    threading.Thread(target=subprocess.run, args=(["docker", "stop", "-t", "120", container],),
                     kwargs={"capture_output": True}, daemon=True).start()  # fmt: skip
    return {"container": container, "state": "stopping"}


def logs(container: str) -> str:
    if not any(launch.get("container") == container for launch in read(STATE / "launches.json", [])):
        raise Refused("this page did not start that")
    done = subprocess.run(["docker", "logs", "--tail", "200", container], capture_output=True, text=True, timeout=20)
    # ./ri's progress bar redraws with \r: keep each line's last drawing
    return "\n".join(line.rsplit("\r", 1)[-1] for line in (done.stdout + done.stderr).splitlines())


# --- the parameter space, in defaults.toml -----------------------------------


def params() -> dict:
    d = tomllib.loads(DEFAULTS.read_text())
    return {
        "space": d.get("parameter_space", []),
        "bands": d.get("receiver_band", []),
        "defaults": {k: v for k, v in d.items() if not isinstance(v, (list, dict))},
    }


def toml_value(v) -> str:
    return "true" if v is True else "false" if v is False else repr(v)


def set_entry(text: str, table: str, name: str, changes: dict) -> str:
    """defaults.toml with one [[table]] entry's keys changed, its comments and layout kept."""
    blocks = re.split(r"(?m)^(?=\[)", text)
    for i, block in enumerate(blocks):
        named = re.search(rf'(?m)^name\s*=\s*"{re.escape(name)}"\s*$', block)
        if block.startswith(f"[[{table}]]") and named:
            for key, value in changes.items():
                line = f"{key} = {toml_value(value)}"
                block, n = re.subn(rf"(?m)^{key}\s*=.*$", line, block, count=1)
                if not n:
                    block = block.replace(named.group(0), f"{named.group(0)}\n{line}", 1)
            blocks[i] = block
            new = "".join(blocks)
            tomllib.loads(new)
            return new
    raise Refused(f"no parameter {name}")


def edit_param(body: dict) -> dict:
    name = body.get("name", "")
    if body.get("band"):
        if name not in {b["name"] for b in params()["bands"]}:
            raise Refused(f"no receiver band {name}")
        DEFAULTS.write_text(set_entry(DEFAULTS.read_text(), "receiver_band", name, {"enabled": bool(body.get("enabled"))}))
        return params()
    space = {p["name"]: p for p in params()["space"]}
    if name not in space:
        raise Refused(f"no parameter {name}")
    p, changes = space[name], {}
    if "enabled" in body:
        changes["enabled"] = bool(body["enabled"])
    if "min" in body or "max" in body:
        if p.get("kind") not in (None, "integer", "log"):
            raise Refused(f"{name}'s range comes from its kind ({p['kind']}), not from min and max")
        cast = int if p.get("kind") == "integer" else float
        try:
            lo, hi = cast(body.get("min", p["min"])), cast(body.get("max", p["max"]))
        except (TypeError, ValueError):
            raise Refused("min and max are numbers") from None
        if lo >= hi:
            raise Refused("min must be below max")
        if p.get("kind") == "log" and lo <= 0:
            raise Refused(f"{name} is drawn log-uniformly, so min must be above 0")
        changes.update(min=lo, max=hi)
    DEFAULTS.write_text(set_entry(DEFAULTS.read_text(), "parameter_space", name, changes))
    return params()


# --- CSD3, over ssh ------------------------------------------------------------


def settings() -> dict:
    return {"repo": "~/rds/hpc-work/ri-reproducibility", "account": "WBARKER-SL3-CPU", **read(STATE / "settings.json", {})}


def live_master() -> str | None:
    """A live ssh master to CSD3: this page's own, or one the owner opened (only csd3 uses ControlMaster)."""
    for path in [str(MASTER), *sorted(glob("/root/.ssh/cm-*"))]:
        check = subprocess.run(["ssh", "-o", f"ControlPath={path}", "-O", "check", "csd3"], capture_output=True, timeout=10)
        if check.returncode == 0:
            return path
    return None


login: dict = {"after": 0.0, "wait": 60, "error": ""}
login_lock = threading.Lock()


def log_in() -> str:
    """Open an ssh master with ssh-mfa, which answers CSD3's prompts itself; returns why it could not."""
    MASTER.unlink(missing_ok=True)  # one left by an earlier container
    try:
        done = subprocess.run(["ssh-mfa", "--exec", "csd3", "ssh", "-o", "ControlMaster=yes", "-o", "ControlPersist=yes",
                               "-o", f"ControlPath={MASTER}", "-o", "ConnectTimeout=20", "-o", "NumberOfPasswordPrompts=1",
                               "-o", "LogLevel=error", "-fN", "csd3"],
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    return (done.stderr.strip()[-300:] or f"ssh exited {done.returncode}") if done.returncode else ""


def master() -> str | None:
    """A live ssh master to CSD3, logging in when there is none. Never ask the owner to: ssh-mfa needs nobody."""
    with login_lock:
        if path := live_master():
            login.update(after=0.0, wait=60, error="")
            return path
        if time.time() < login["after"]:
            return None
        login["error"] = log_in()
        if not login["error"]:
            login["wait"] = 60
            return str(MASTER)
        # CSD3 may block an address that keeps failing to log in; one it never answered costs nothing
        refused = "denied" in login["error"].lower()
        login["wait"] = min(login["wait"] * 2, 1800) if refused else 60
        login["after"] = time.time() + login["wait"]
        print(f"csd3 login failed, next in {login['wait']} s: {login['error']}", flush=True)
        return None


def not_connected() -> str:
    return f"not connected to CSD3, trying again by itself ({login['error']})"


def stay_connected() -> None:
    while True:
        try:
            master()
        except (OSError, subprocess.SubprocessError) as e:
            print(f"csd3: {e}", flush=True)
        time.sleep(60)


def ssh(command: str, timeout: float = 30) -> subprocess.CompletedProcess:
    path = master()
    if not path:
        raise Refused(not_connected())
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ControlMaster=no", "-o", f"ControlPath={path}", "csd3", command]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Refused(f"CSD3 did not answer in {timeout:.0f} s") from None


def csd3_ri(args: str, timeout: float = 60) -> str:
    return csd3_sh(f"./ri {args}", timeout)


def csd3_sh(command: str, timeout: float = 60) -> str:
    """Run a command in the checkout on CSD3."""
    repo = settings()["repo"]
    cd = f"cd {repo}" if repo.startswith("~/") and " " not in repo else f"cd {shlex.quote(repo)}"
    done = ssh(f"export PATH=$HOME/.local/bin:/rds/user/$USER/hpc-work/.local/bin:$PATH && {cd} && {command}", timeout)
    if done.returncode:
        raise Refused((done.stderr or done.stdout).strip()[-800:] or f"CSD3 exited {done.returncode}")
    return done.stdout


csd3_cache: dict = {"at": 0.0, "checking": True}
csd3_lock = threading.Lock()


def check_csd3() -> None:
    s = {"at": time.time(), "settings": settings(), "connected": False, "rds": None, "slurm": None, "jobs": [],
         "runs": None, "error": ""}  # fmt: skip
    try:
        s["connected"] = bool(master())
        s["error"] = login["error"]
        if s["connected"]:
            # RDS (Lustre) and Slurm can hang a call for good: give each seconds, then call it down
            rds = threading.Thread(target=lambda: s.update(rds=ssh(
                "timeout -s KILL 8 stat -f /rds/user/$USER/hpc-work >/dev/null 2>&1 && echo up", 15).stdout.strip() == "up"))
            rds.start()
            # CSD3 allows one Slurm call per two minutes (docs/cluster.md)
            if time.time() - csd3_cache.get("asked", 0) < 120:
                s.update({k: csd3_cache[k] for k in ("asked", "slurm", "jobs")})
            else:
                s["asked"] = time.time()
                q = ssh("timeout -s KILL 15 squeue -u $USER -h -o '%i|%j|%T|%M|%l|%D|%R'", 25)
                s["slurm"] = q.returncode == 0
                s["jobs"] = [dict(zip(("id", "name", "state", "elapsed", "limit", "nodes", "reason"), line.split("|")))
                             for line in q.stdout.splitlines() if line.count("|") == 6]  # fmt: skip
            rds.join()
            if s["rds"]:
                write(CSD3_RUNS, {"at": time.time(), "runs": [trim(r) for r in json.loads(csd3_ri("runs --json", 60))]})
                s["built"] = csd3_sh("ls reports/nested-sampling-report 2>/dev/null || true", 20).split()
                copy_reports()
    except (Refused, ValueError) as e:
        s["error"] = str(e)
    finally:
        last = read(CSD3_RUNS, {})
        s.update(runs=last.get("runs"), runs_at=last.get("at"))
        csd3_cache.clear()
        csd3_cache.update(s)
        csd3_lock.release()


def csd3(fresh: bool = False) -> dict:
    """CSD3's last known state; one over 20 s old starts a new check, which takes up to 30 s while RDS or Slurm hangs."""
    if (fresh or time.time() - csd3_cache["at"] > 20) and csd3_lock.acquire(blocking=False):
        if fresh:
            check_csd3()
        else:
            threading.Thread(target=check_csd3, daemon=True).start()
    elif fresh:
        with csd3_lock:
            pass
    listed = csd3_cache.get("runs")
    here = reports_building_here()
    return {**csd3_cache, "stale": time.time() - csd3_cache["at"] > 60,  # nobody had the page open: the new check is still out
            "copying": 0 < copy_state["began"] < time.time() - 5,  # the usual few-second look shows nothing
            "copy_error": copy_state["error"],
            "report": (CSD3_REPORT / "index.html").is_file(),
            "runs": listed and [{**r, "report": (CSD3_REPORT / f"{r['name']}.html").is_file(),
                                 "building": report_state(r["name"], here)} for r in listed]}  # fmt: skip


def reports_building_here() -> str:
    """The command lines of report builds on this server: a CSD3 run's can be built here too."""
    return subprocess.run(["pgrep", "-af", "generate_report.py"], capture_output=True, text=True).stdout


def report_state(name: str, here: str) -> str:
    if name in here or any(j["name"] == f"report-{name}" for j in csd3_cache.get("jobs", [])):
        return "building"
    return "copying" if f"{name}.html" in csd3_cache.get("built", []) else ""


copy_lock = threading.Lock()
build_lock = threading.Lock()
copy_state: dict = {"at": 0.0, "began": 0.0, "error": ""}


def copy_reports() -> None:
    """Bring CSD3's report pages here in the background, at most once a minute."""
    if time.time() - copy_state["at"] > 60 and copy_lock.acquire(blocking=False):
        threading.Thread(target=rsync_reports, daemon=True).start()


def rsync(flags: str, path: str, *args: str, timeout: int) -> subprocess.CompletedProcess[str]:
    ssh = f"ssh -o BatchMode=yes -o ControlMaster=no -o ControlPath={path}"
    return subprocess.run(["rsync", flags, "--timeout=120", "-e", ssh, *args], capture_output=True, text=True, timeout=timeout)


def rsync_reports() -> None:
    copy_state["began"] = time.time()
    try:
        path = master()
        if not path:
            raise Refused(not_connected())
        source = settings()["repo"].removeprefix("~/")  # rsync starts in the home directory
        # no --delete: a report cleaned off CSD3 stays readable here. -u: nor is a page built here since replaced
        done = rsync("-rtzu", path, f"csd3:{source}/reports/nested-sampling-report/", f"{CSD3_REPORT}/", timeout=3600)
        copy_state["error"] = done.stderr.strip()[-300:] if done.returncode else ""
    except (Refused, OSError, subprocess.TimeoutExpired) as e:
        copy_state["error"] = str(e)
    finally:
        copy_state.update(at=time.time(), began=0.0)
        copy_lock.release()


def csd3_report(body: dict) -> dict:
    """Submit a job that builds one run's report: a login node must not hold a big run's summary."""
    name = str(body.get("name", ""))
    if not NAME.match(name):
        raise Refused(f"no run {name}")
    with build_lock:
        if (CSD3_REPORT / f"{name}.html").is_file():
            raise Refused("this run already has a report")
        if state := report_state(name, reports_building_here()):
            raise Refused(f"this report is already {state}")
        return submit_report(name)


def submit_report(name: str) -> dict:
    run = f"results/nested-sampling/{name}"
    account = re.sub(r"-GPU$", "-CPU", settings()["account"])
    # The generator holds ~11x a summary.json in memory (62 GB for 5.5 GB); icelake gives 3370
    # MiB a core
    facts = "reports/nested-sampling-report/.index-facts.json"
    out = csd3_sh(f"test -f {run}/summary.json || {{ echo no summary for {name} >&2; exit 1; }}; "
                  # the page's list of jobs can be 20 s old
                  f"queued=$(squeue --me -h -n report-{name} -o %i) || exit 1; "
                  "test -z \"$queued\" || { echo this report is already building: job $queued >&2; exit 1; }; "
                  f"newer=$(test -f {facts} && echo -newer {facts}); "
                  f"size=$({{ stat -c %s {run}/summary.json; find results/nested-sampling -mindepth 2 -maxdepth 2 "
                  "-name summary.json $newer -printf '%s\\n'; } | sort -n | tail -1) && "
                  "cores=$((size * 14 / (3370 << 20) + 2)) && "
                  # intr starts at once but takes one job at a time
                  "report() { sbatch --parsable -p icelake -N 1 -n 1 -c $((cores < 76 ? cores : 76)) -t 01:00:00 "
                  f"-A {shlex.quote(account)} -J report-{name} -o {run}/report-%j.out --wrap './ri report --run {run}' \"$@\"; }}; "
                  "report --qos=intr 2>/dev/null || report", 60)  # fmt: skip
    job = {"id": out.strip().split(";")[0], "name": f"report-{name}", "state": "PENDING", "elapsed": "0:00",
           "limit": "1:00:00", "nodes": "1", "reason": ""}  # fmt: skip
    csd3_cache.update(at=0, jobs=[*csd3_cache.get("jobs", []), job])  # shown until squeue is next read
    return {"name": name, "job": job["id"]}


def csd3_search(body: dict) -> dict:
    args = search_args(body)
    slurm = {k: str(v).strip() for k, v in (body.get("slurm") or {}).items() if k in SLURM and str(v).strip()}
    for k, v in slurm.items():
        if not VALUE.match(v):
            raise Refused(f"--{k}={v} is not a Slurm setting")
        args.append(f"--{k}={v}")
    if not slurm.get("account"):
        raise Refused("CSD3 needs the Slurm account to charge")
    write(STATE / "settings.json", {**read(STATE / "settings.json", {}), **slurm})
    out = csd3_ri(" ".join(shlex.quote(a) for a in ["search", body["imager"], *args]), 180)
    csd3_cache["asked"] = 0  # so the new job is listed
    job = re.search(r"Submitted batch job (\d+)", out)
    launch = {"kind": "search", "name": body["imager"], "where": "csd3", "at": time.time(), "job": job and job.group(1),
              "args": ["search", body["imager"], *args], "output": out[-3000:]}  # fmt: skip
    record(launch)
    return launch


def csd3_cancel(body: dict) -> dict:
    job = str(body.get("job", ""))
    if not job.isdigit():
        raise Refused("no such job")
    done = ssh(f"scancel {job}", 30)
    if done.returncode:
        raise Refused(done.stderr.strip() or "scancel failed")
    for j in csd3_cache.get("jobs", []):
        if j["id"] == job:
            j["state"] = "CANCELLING"
    return {"job": job, "state": "CANCELLING"}


def csd3_settings(body: dict) -> dict:
    repo = str(body.get("repo", "")).strip()
    if not re.match(r"^[~\w./-]+$", repo):
        raise Refused("the checkout is a path")
    write(STATE / "settings.json", {**read(STATE / "settings.json", {}), "repo": repo})
    csd3_cache["at"] = 0
    return {"settings": settings()}


# --- comparisons: ./ri plot likelihood on two runs of either machine -----------

compare_lock = threading.Lock()
compare_state: dict = {"runs": [], "running": False, "error": "", "made": ""}


def comparisons() -> dict:
    made = []
    for side in COMPARISONS.glob("*-vs-*-side-by-side.png"):
        name = side.name.removesuffix("-side-by-side.png")
        if (COMPARISONS / f"{name}.png").is_file():
            made.append({"name": name, "runs": name.split("-vs-", 1), "at": side.stat().st_mtime})
    return {"comparisons": sorted(made, key=lambda c: -c["at"]), "job": dict(compare_state)}


def compare(body: dict) -> dict:
    names = body.get("runs")
    if not isinstance(names, list) or len(names) != 2 or names[0] == names[1]:
        raise Refused("pick two different runs")
    remote = []
    for name in names:
        if not isinstance(name, str) or not NAME.match(name):
            raise Refused(f"no run {name}")
        if (RESULTS / name).is_dir():
            continue
        if name not in {r["name"] for r in read(CSD3_RUNS, {}).get("runs") or []}:
            raise Refused(f"no run {name}")
        remote.append(name)
    path = master() if remote else None
    if not path and (missing := [n for n in remote if not (CSD3_CHAINS / n / "chains").is_dir()]):
        raise Refused(f"{missing[0]}'s samples are not copied here yet: {not_connected()}")
    if not compare_lock.acquire(blocking=False):
        raise Refused("another comparison is still being drawn")
    compare_state.update(runs=names, running=True, error="", made="")
    threading.Thread(target=draw_comparison, args=(names, remote, path), daemon=True).start()
    return comparisons()


def draw_comparison(names: list[str], remote: list[str], path: str | None) -> None:
    try:
        for name in remote if path else []:
            copy_chains(name, path)
        done = ri("plot", "likelihood", *(str((CSD3_CHAINS if n in remote else RESULTS) / n) for n in names), timeout=1800)
        wrote = re.search(r"wrote .*/(.+)-side-by-side\.png", done.stdout)
        if done.returncode or not wrote:
            raise Refused((done.stderr.strip() or "no plot was written").splitlines()[-1][-500:])
        compare_state["made"] = wrote.group(1)
    except (Refused, OSError, subprocess.TimeoutExpired) as e:
        compare_state["error"] = str(e)
    finally:
        compare_state["running"] = False
        compare_lock.release()


def copy_chains(name: str, path: str) -> None:
    """Only what the plot reads: a run's summary can be gigabytes, its samples are megabytes."""
    source = settings()["repo"].removeprefix("~/")
    (CSD3_CHAINS / name).mkdir(parents=True, exist_ok=True)
    keep = ("/parameter-space.json", "/chains/", "/chains/*_dead-birth.txt", "/chains/*_phys_live-birth.txt", "/chains/*.paramnames")
    done = rsync("-rtzm", path, *(f"--include={k}" for k in keep), "--exclude=*",
                 f"csd3:{source}/results/nested-sampling/{name}/", f"{CSD3_CHAINS / name}/", timeout=1800)  # fmt: skip
    if done.returncode:
        raise Refused(f"could not copy {name} from CSD3: {done.stderr.strip()[-300:]}")


# --- HTTP ----------------------------------------------------------------------

POSTS = {
    "/api/search": search,
    "/api/resume": resume,
    "/api/stop": stop,
    "/api/report": lambda body: start("report", stamp(), ["report"]),
    "/api/params": edit_param,
    "/api/compare": compare,
    "/api/csd3/report": csd3_report,
    "/api/csd3/cancel": csd3_cancel,
    "/api/csd3/settings": csd3_settings,
}
TYPES = {".html": "text/html; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml", ".css": "text/css",
         ".js": "text/javascript", ".json": "application/json"}  # fmt: skip


class Handler(BaseHTTPRequestHandler):
    def send(self, status: int, data: bytes, kind: str = "application/json") -> None:
        tag = ""
        if self.command == "GET" and status == 200:  # weak, so the edge may compress it
            tag = f'W/"{hashlib.blake2b(data, digest_size=16).hexdigest()}"'
            if tag in self.headers.get("If-None-Match", ""):
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "no-cache")
                return self.end_headers()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache" if tag else "no-store")
        if tag:
            self.send_header("ETag", tag)
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path: Path, cache: str) -> None:
        with path.open("rb") as f:  # copied through: an evaluations page can be 900 MB
            self.send_response(200)
            self.send_header("Content-Type", TYPES.get(path.suffix, "application/octet-stream"))
            self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            try:
                shutil.copyfileobj(f, self.wfile, 1 << 20)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the reader left

    def json(self, status: int, data) -> None:
        self.send(status, json.dumps(data).encode())

    def answer(self, make) -> None:
        try:
            self.json(200, make())
        except Refused as e:
            self.json(400, {"error": str(e)})

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        if url.path == "/healthz":
            return self.send(200, b"ok", "text/plain")
        if url.path == "/":
            return self.send(200, (APP / "index.html").read_bytes(), TYPES[".html"])
        if url.path == "/api/runs":
            return self.answer(lambda: {**runs("fresh" in q), "launches": launches()})
        if url.path == "/api/run":
            return self.answer(lambda: detail(q.get("name", "")))
        if url.path == "/api/logs":
            return self.answer(lambda: {"log": logs(q.get("container", ""))})
        if url.path == "/api/params":
            return self.answer(params)
        if url.path == "/api/comparisons":
            return self.answer(comparisons)
        if url.path == "/api/csd3":
            return self.answer(lambda: csd3("fresh" in q))
        for prefix, root in (("/report/", REPORT), ("/csd3-report/", CSD3_REPORT), ("/comparisons/", COMPARISONS)):
            if url.path.startswith(prefix):
                path = (root / url.path.removeprefix(prefix)).resolve()
                if path.is_dir():
                    path = path / "index.html"
                if path.is_relative_to(root.resolve()) and path.is_file():
                    # images are content-addressed (scripts/lib/report_server.py)
                    cache = "max-age=31536000, immutable" if "/images/" in url.path else "max-age=60"
                    return self.send_file(path, cache)
        self.json(404, {"error": "not found"})

    def do_POST(self):
        make = POSTS.get(urlparse(self.path).path)
        if not make:
            return self.json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY:  # a negative length would read until the caller hangs up
                return self.json(413, {"error": "too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self.json(400, {"error": "not JSON"})
        self.answer(lambda: make(body))

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    STATE.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=stay_connected, daemon=True).start()
    ThreadingHTTPServer(("", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
