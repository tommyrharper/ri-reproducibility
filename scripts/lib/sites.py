"""Which site this machine is, and the settings a run resolves to there.

A site is a folder under sites/ (sites/CONTRACT.md). Settings come from three
files, later ones winning, and the environment over all of them:

    defaults.toml             what is searched and scored; the same everywhere
    sites/defaults.toml       how a run executes on a plain machine
    sites/<site>/site.toml    how it executes on that machine

A site file may not set a key defaults.toml has, so no machine can change the
experiment. Needs Python 3.11 (tomllib); scripts/lib/defaults.sh runs it under uv.

    sites.py --exports      `export NAME=value` lines for defaults.sh to eval
    sites.py --name         the site
    sites.py --show [--json]
    sites.py --link SITE    its ssh host and repository path
    sites.py --self-check
"""
from __future__ import annotations

import functools
import importlib.util
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

CODE = Path(__file__).resolve().parent
# The checkout whose defaults.toml and sites/ are read: the caller's
# REPO_ROOT, as the shell scripts spell it, else this file's.
ROOT = Path(os.environ.get("REPO_ROOT") or CODE.parent.parent)
# No folder of its own: a machine no site claims runs on sites/defaults.toml.
LOCAL = "local"
SETTING = re.compile(r"[A-Z][A-Z0-9_]*\Z")


def _load(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def site_names(root: Path = ROOT) -> list[str]:
    return sorted(path.parent.name for path in (root / "sites").glob("*/site.toml"))


def site_file(site: str, root: Path = ROOT) -> Path:
    return root / "sites" / site / "site.toml"


def resolve(env=os.environ, root: Path = ROOT, hostname: str | None = None) -> tuple[str, str]:
    """(site, why): RI_SITE, else the site whose `hosts` pattern matches this host."""
    names = site_names(root)
    name = env.get("RI_SITE")
    if name:
        if name != LOCAL and name not in names:
            sys.exit(f"RI_SITE={name}: no sites/{name}/site.toml; have: {', '.join([LOCAL, *names])}")
        return name, "RI_SITE"
    host = hostname or socket.gethostname()
    for candidate in names:
        pattern = _load(site_file(candidate, root)).get("hosts")
        if pattern and re.search(pattern, host):
            return candidate, f"host {host} matches {pattern}"
    return LOCAL, f"host {host} matches no site"


def _scalars(path: Path) -> dict[str, str]:
    """A file's settings: top-level UPPER_CASE keys. Tables, arrays and
    lower-case keys (a site's `hosts`, `[link]`) are read where they are used."""
    values = {}
    for key, value in _load(path).items():
        if isinstance(value, (list, dict)) or not SETTING.match(key):
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            sys.exit(f"{path}: {key} must be a string or number, got {type(value).__name__}")
        values[key] = str(value)
    return values


def settings(site: str, root: Path = ROOT) -> dict[str, tuple[str, str]]:
    """name -> (value, file it came from), for `site`."""
    shared = _scalars(root / "defaults.toml")
    merged = {key: (value, "defaults.toml") for key, value in shared.items()}
    files = [root / "sites" / "defaults.toml"]
    if site != LOCAL:
        files.append(site_file(site, root))
    for path in files:
        values = _scalars(path)
        clash = sorted(values.keys() & shared.keys())
        if clash:
            sys.exit(f"{path}: {', '.join(clash)} is set in defaults.toml, which every machine "
                     "shares, so a site may not change it. To make it per-machine, move it "
                     "from defaults.toml to sites/defaults.toml (sites/CONTRACT.md).")
        merged.update({key: (value, str(path.relative_to(root))) for key, value in values.items()})
    return merged


def exports(env=os.environ, root: Path = ROOT) -> list[str]:
    site, _ = resolve(env, root)
    lines = [f"export RI_SITE={shlex.quote(site)}"]
    for key, (value, _) in settings(site, root).items():
        if env.get(key):  # the environment wins
            continue
        value = value.replace("{REPO_ROOT}", str(root)).replace("{HOME}", env.get("HOME", ""))
        lines.append(f"export {key}={shlex.quote(value)}")
    return lines


def link(site: str, root: Path = ROOT) -> dict:
    """The site's [link] table: how another machine reaches it."""
    if site == LOCAL or site not in site_names(root):
        return {}
    return _load(site_file(site, root)).get("link", {})


@functools.cache
def _queue_module():
    path = ROOT / "sites" / resolve()[0] / "queue.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("ri_site_queue", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def queued_jobs() -> dict[str, str]:
    """Run name -> state of the jobs this site's scheduler holds; {} where there is none."""
    module = _queue_module()
    return module.queued_jobs() if module else {}


def hook(name: str, *args: str) -> tuple[int, str]:
    """Call a shell hook (scripts/lib/site.sh): (exit status, stdout)."""
    done = subprocess.run(
        ["bash", "-c", '. "$0/site.sh"; "$@"', str(CODE), name, *args],
        capture_output=True, text=True, check=False,
        env={**os.environ, "REPO_ROOT": str(ROOT), "RI_SITE": resolve()[0]})
    return done.returncode, done.stdout.strip()


def show(as_json: bool) -> None:
    site, why = resolve()
    values = {key: {"value": value, "from": source}
              for key, (value, source) in settings(site).items() if source != "defaults.toml"}
    hooks_file = ROOT / "sites" / site / "hooks.sh"
    hooks = sorted(set(re.findall(r"^(site_[a-z_]+)\(\)", hooks_file.read_text(), re.M))) \
        if hooks_file.is_file() else []
    links = {name: link(name) for name in site_names() if link(name)}
    if as_json:
        print(json.dumps({"schema": 1, "site": site, "chosen_by": why, "execution": values,
                          "hooks": hooks, "links": links}, indent=2))
        return
    print(f"site: {site} ({why})")
    print("execution settings (defaults.toml holds the shared ones):")
    width = max(map(len, values), default=0)
    for key, item in values.items():
        mark = "  <- environment" if os.environ.get(key) not in (None, "", item["value"]) else ""
        shown = os.environ.get(key) or item["value"].replace("{HOME}", os.environ.get("HOME", ""))
        print(f"  {key:<{width}} = {shown}  [{item['from']}]{mark}")
    print(f"hooks it replaces: {' '.join(hooks) or 'none'}")
    for name, target in links.items():
        print(f"link: {name} -> ssh {target.get('ssh')}, {target.get('repo')}")


def _self_check() -> None:
    import tempfile

    def refused(call) -> str:
        try:
            call()
        except SystemExit as exc:
            return str(exc)
        raise AssertionError("must be refused")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "sites" / "hill").mkdir(parents=True)
        (root / "defaults.toml").write_text('NS_NLIVE = 8\nRESULTS_DIR = "{REPO_ROOT}/results"\n'
                                            "[[parameter_space]]\nname = 'x'\n")
        (root / "sites" / "defaults.toml").write_text("NS_R2D2_MAX_RANKS = 112\nNS_CUDA_MPS = 1\n")
        hill = root / "sites" / "hill" / "site.toml"
        hill.write_text('hosts = "^hill-[0-9]+$"\nNS_R2D2_MAX_RANKS = 8\nCACHE = "{HOME}/c"\n'
                        '[link]\nssh = "hill"\nrepo = "ri"\n')

        assert resolve({}, root, "hill-3")[0] == "hill"
        assert resolve({}, root, "elsewhere")[0] == LOCAL
        assert resolve({"RI_SITE": LOCAL}, root, "hill-3")[0] == LOCAL
        assert "no sites/vale" in refused(lambda: resolve({"RI_SITE": "vale"}, root))

        assert settings("hill", root)["NS_R2D2_MAX_RANKS"] == ("8", "sites/hill/site.toml")
        assert settings(LOCAL, root)["NS_R2D2_MAX_RANKS"][0] == "112"
        assert "hosts" not in settings("hill", root)
        assert link("hill", root) == {"ssh": "hill", "repo": "ri"} and link(LOCAL, root) == {}

        out = exports({"RI_SITE": "hill", "NS_CUDA_MPS": "0", "HOME": "/h"}, root)
        assert "export RI_SITE=hill" in out and "export NS_R2D2_MAX_RANKS=8" in out, out
        assert f"export RESULTS_DIR={root}/results" in out and "export CACHE=/h/c" in out, out
        assert not any(line.startswith("export NS_CUDA_MPS=") for line in out), "the environment wins"

        # No machine may change the experiment.
        hill.write_text("NS_NLIVE = 500\n")
        assert "NS_NLIVE is set in defaults.toml" in refused(lambda: settings("hill", root))
        hill.write_text("NS_FLAG = true\n")
        assert "must be a string or number" in refused(lambda: settings("hill", root))

    # The rule, on the sites this repository ships.
    for name in [LOCAL, *site_names()]:
        settings(name)
    print("sites self-check passed")


if __name__ == "__main__":
    flags = sys.argv[1:]
    if flags == ["--exports"]:
        print("\n".join(exports()))
    elif flags == ["--name"]:
        print(resolve()[0])
    elif flags[:1] == ["--show"]:
        show("--json" in flags)
    elif flags[:1] == ["--link"] and len(flags) == 2:
        target = link(flags[1])
        if not target:
            sys.exit(f"no [link] for site '{flags[1]}'; sites with one: "
                     f"{', '.join(name for name in site_names() if link(name)) or 'none'}")
        print(target["ssh"], target["repo"])
    elif flags == ["--self-check"]:
        _self_check()
    else:
        sys.exit(__doc__)
