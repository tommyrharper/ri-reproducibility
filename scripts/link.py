#!/usr/bin/env python3
"""The link between two sites: run ./ri there, move code there, bring runs back.

    link.py status [--json]                     this checkout: site, commit, runs
    link.py remote [--site S] -- <ri args>      ./ri <args> in the site's checkout
    link.py deploy [--site S] [REF]             put a pushed commit there
    link.py try [--site S] BRANCH [-- <ri args>]  a branch in its own worktree there
    link.py pull [--site S] [--try BRANCH] [--all] [RUN...]   runs -> results/ here

A site is reached through the `[link]` table of its sites/<site>/site.toml: an
ssh Host and the checkout's path. Logging in is the caller's ssh config's
business; where a connection has to be opened first (a second factor),
RI_LINK_CONNECT names the command that opens it, run once when ssh cannot
connect. Replies meant for a program are JSON carrying "schema".
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts" / "lib"))
import sites  # noqa: E402

SCHEMA = 1
RUNS = "results/nested-sampling"
# uv sits beside the checkout where the login PATH does not reach it.
ENTER = 'cd {repo} && PATH="$PWD/../.local/bin:$PATH"'


# Over https whatever the checkout's origin says: the repository is public, and
# a cluster's ssh key need not be known to GitHub.
FETCH = "git -c url.https://github.com/.insteadOf=git@github.com: fetch --quiet origin"


def git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd or REPO_ROOT, check=True,
                          capture_output=True, text=True).stdout.strip()


def target(site: str | None) -> tuple[str, dict]:
    """(site, its [link]); the only linked site that is not this one, unless named."""
    here = sites.resolve()[0]
    linked = [name for name in sites.site_names() if sites.link(name)]
    if site is None:
        others = [name for name in linked if name != here]
        if len(others) != 1:
            sys.exit(f"--site is needed: sites with a [link] are {', '.join(linked) or 'none'}")
        site = others[0]
    link = sites.link(site)
    if not link:
        sys.exit(f"site '{site}' has no [link] in sites/{site}/site.toml")
    return site, link


def ssh(link: dict, script: str, capture: bool = False) -> subprocess.CompletedProcess:
    """Run `script` under a login bash at the site."""
    command = ["ssh", "-o", "BatchMode=yes", link["ssh"], "bash -lc " + shlex.quote(script)]
    done = subprocess.run(command, capture_output=capture, text=True, check=False)
    # 255 is ssh's own failure, not the script's.
    if done.returncode == 255 and os.environ.get("RI_LINK_CONNECT"):
        subprocess.run(os.environ["RI_LINK_CONNECT"], shell=True, check=False)
        done = subprocess.run(command, capture_output=capture, text=True, check=False)
    return done


def slug(branch: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", branch).strip("-")


def try_dir(link: dict, branch: str) -> str:
    return f"{link['repo']}/../ri-try/{slug(branch)}"


def do_status(args) -> int:
    listed = subprocess.run(["uv", "run", "--no-project", "scripts/nested-sampling-runs.py", "--json"],
                            cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    status = {
        "schema": SCHEMA,
        "site": sites.resolve()[0],
        "commit": git("rev-parse", "HEAD"),
        "ref": git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
        "runs": json.loads(listed.stdout) if listed.returncode == 0 and listed.stdout.strip() else [],
    }
    if args.json:
        print(json.dumps(status, indent=2))
    else:
        print(f"site {status['site']}, {status['ref']} at {status['commit'][:12]}"
              f"{' (uncommitted changes)' if status['dirty'] else ''}, {len(status['runs'])} runs")
    return 0


def do_remote(args) -> int:
    _, link = target(args.site)
    return ssh(link, f"{ENTER.format(repo=shlex.quote(link['repo']))} && ./ri {shlex.join(args.ri)}").returncode


def do_deploy(args) -> int:
    site, link = target(args.site)
    sha = git("rev-parse", "--verify", f"{args.ref}^{{commit}}")
    if not git("branch", "-r", "--contains", sha):
        sys.exit(f"{args.ref} ({sha[:12]}) is on no remote branch: push it first, the site fetches it")
    script = (
        f"cd {shlex.quote(link['repo'])} && {FETCH} || exit 1\n"
        '[ -z "$(git status --porcelain --untracked-files=no)" ] '
        '|| { echo "refused: the checkout there has uncommitted changes" >&2; exit 1; }\n'
        'before="$(git rev-parse HEAD)" ref="$(git rev-parse --abbrev-ref HEAD)"\n'
        f"git checkout --quiet --detach {sha} || exit 1\n"
        f'printf \'{{"schema": {SCHEMA}, "site": "{site}", "previous": "%s", "previous_ref": "%s", "now": "{sha}"}}\\n\' '
        '"${before}" "${ref}"'
    )
    return ssh(link, script).returncode


def do_try(args) -> int:
    _, link = target(args.site)
    where, branch = f"../ri-try/{slug(args.branch)}", shlex.quote(f"origin/{args.branch}")
    # The branch's code on production's images, checkpoints and work directory
    # (which holds a job's uv): none is in git.
    script = (
        f"cd {shlex.quote(link['repo'])} && {FETCH} || exit 1\n"
        'production="$(pwd -P)"\n'
        f"[ -d {shlex.quote(where)} ] || git worktree add --quiet --detach {shlex.quote(where)} {branch} || exit 1\n"
        f"cd {shlex.quote(where)} && git checkout --quiet --detach {branch} || exit 1\n"
        'SIF_DIR="${SIF_DIR:-${production}/images}" CHECKPOINTS_DIR="${CHECKPOINTS_DIR:-${production}/checkpoints}" '
        'RI_WORK_DIR="${RI_WORK_DIR:-$(dirname "${production}")}" '
        'PATH="${production}/../.local/bin:${PATH}" '
        f"./ri {shlex.join(args.ri or ['status'])}"
    )
    return ssh(link, script).returncode


def do_pull(args) -> int:
    site, link = target(args.site)
    repo = try_dir(link, args.try_branch) if args.try_branch else link["repo"]
    if not args.runs and not args.all:
        sys.exit("name the runs to pull, or --all")
    local = REPO_ROOT / RUNS
    local.mkdir(parents=True, exist_ok=True)
    sources = [f"{link['ssh']}:{repo}/{RUNS}/{'' if args.all else run.rstrip('/')}"
               for run in ([""] if args.all else args.runs)]
    # Not the per-node scratch or its FIFOs, which mean nothing off the node.
    done = subprocess.run(["rsync", "-a", "--no-D", "--partial",
                           "--exclude", ".node-*", *sources, f"{local}/"], check=False)
    if done.returncode:
        return done.returncode
    # --all marks only what it brought: a run made here has no marker to gain.
    names = [Path(run).name for run in args.runs] if not args.all else json.loads(
        ssh(link, f"cd {shlex.quote(repo)}/{RUNS} && python3 -c 'import os, json; "
                  "print(json.dumps([d for d in os.listdir(\".\") if os.path.isdir(d)]))'", capture=True).stdout)
    for name in names:
        # A pulled run is a copy to read: its search lives at the site (./ri resume refuses it).
        (local / name / ".pulled-from").write_text(f"{site} {repo}/{RUNS}/{name}\n")
    print(json.dumps({"schema": SCHEMA, "site": site, "pulled": sorted(names), "into": str(local)}))
    return 0


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="./ri", description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = top.add_subparsers(dest="command", required=True)
    site = argparse.ArgumentParser(add_help=False)
    site.add_argument("--site", help="the site to reach (default: the only other one with a [link])")

    status = sub.add_parser("status")
    status.add_argument("--json", action="store_true")
    status.set_defaults(run=do_status)
    remote = sub.add_parser("remote", parents=[site])
    remote.add_argument("ri", nargs=argparse.REMAINDER, metavar="-- RI ARGS")
    remote.set_defaults(run=do_remote)
    deploy = sub.add_parser("deploy", parents=[site])
    deploy.add_argument("ref", nargs="?", default="HEAD")
    deploy.set_defaults(run=do_deploy)
    attempt = sub.add_parser("try", parents=[site])
    attempt.add_argument("branch")
    attempt.add_argument("ri", nargs=argparse.REMAINDER, metavar="-- RI ARGS")
    attempt.set_defaults(run=do_try)
    pull = sub.add_parser("pull", parents=[site])
    pull.add_argument("--try", dest="try_branch", metavar="BRANCH", help="from that branch's worktree")
    pull.add_argument("--all", action="store_true")
    pull.add_argument("runs", nargs="*")
    pull.set_defaults(run=do_pull)
    return top


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    if getattr(args, "ri", None) and args.ri[0] == "--":
        args.ri = args.ri[1:]
    return args.run(args)


def self_check() -> None:
    """Both ends on this host: a fake ssh that runs the command here, against
    clones standing in for the two checkouts."""
    import tempfile

    global REPO_ROOT
    real_root, real_target = REPO_ROOT, globals()["target"]
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp).resolve()
        (tmp / "bin").mkdir()
        # Drops ssh's options and host; the rest is the remote command, run from a fake $HOME.
        (tmp / "bin" / "ssh").write_text(
            '#!/bin/sh\nwhile [ "$1" = -o ] || [ "$1" = -l ]; do shift 2; done\nshift\n'
            f'cd "{tmp}/home" && exec sh -c "$*"\n')
        (tmp / "bin" / "ssh").chmod(0o755)
        os.environ["PATH"] = f"{tmp / 'bin'}:{os.environ['PATH']}"
        ident = ["-c", "user.name=check", "-c", "user.email=check@example.invalid"]
        subprocess.run(["git", "clone", "-q", "--bare", str(real_root), str(tmp / "origin.git")], check=True)
        head = git("rev-parse", "HEAD", cwd=tmp / "origin.git")
        git("branch", "-f", "main", head, cwd=tmp / "origin.git")
        for name in ("home/site/ri", "here"):
            subprocess.run(["git", "clone", "-q", "-b", "main", str(tmp / "origin.git"), str(tmp / name)],
                           check=True, stderr=subprocess.DEVNULL)
        there, here = tmp / "home/site/ri", tmp / "here"
        REPO_ROOT = here
        link = {"ssh": "fake", "repo": "site/ri"}
        globals()["target"] = lambda site: ("far", link)
        ns = argparse.Namespace

        try:
            # remote: ./ri runs there.
            done = ssh(link, f"{ENTER.format(repo='site/ri')} && ./ri --dry-run runs", capture=True)
            assert done.returncode == 0 and "nested-sampling-runs.py" in done.stdout, done

            # deploy: only what the site can fetch, and never over local edits there.
            (here / "note.txt").write_text("x\n")
            git("add", "note.txt", cwd=here)
            git(*ident, "commit", "-qm", "note", cwd=here)
            try:
                do_deploy(ns(site=None, ref="HEAD"))
                raise AssertionError("an unpushed commit must be refused")
            except SystemExit as refusal:
                assert "push it first" in str(refusal), refusal
            git("push", "-q", "origin", "HEAD:refs/heads/feature/x", cwd=here)
            git("fetch", "-q", "origin", cwd=here)
            assert do_deploy(ns(site=None, ref="HEAD")) == 0
            assert git("rev-parse", "HEAD", cwd=there) == git("rev-parse", "HEAD", cwd=here)
            (there / "README.md").write_text("edited there\n")
            assert do_deploy(ns(site=None, ref=head)) != 0, "a dirty checkout must be refused"
            git("checkout", "-q", "README.md", cwd=there)

            # try: the branch in its own worktree, production untouched.
            git("checkout", "-q", "--detach", head, cwd=there)
            assert do_try(ns(site=None, branch="feature/x", ri=["--dry-run", "runs"])) == 0
            tried = tmp / "home/site/ri-try/feature-x"
            assert (tried / "note.txt").is_file()
            assert git("rev-parse", "HEAD", cwd=there) == head
            assert do_try(ns(site=None, branch="feature/x", ri=["--dry-run", "runs"])) == 0, "a second try reuses it"

            # pull: the run, without node scratch, marked as a copy.
            run = there / RUNS / "wsclean-vlaa-1"
            (run / ".node-a").mkdir(parents=True)
            (run / "summary.json").write_text("{}")
            (run / ".node-a" / "scratch").write_text("x")
            assert do_pull(ns(site=None, try_branch=None, all=False, runs=["wsclean-vlaa-1"])) == 0
            copy = here / RUNS / "wsclean-vlaa-1"
            assert (copy / "summary.json").is_file() and not (copy / ".node-a").exists()
            assert (copy / ".pulled-from").read_text() == f"far site/ri/{RUNS}/wsclean-vlaa-1\n"
            (there / RUNS / "wsclean-vlaa-2").mkdir()
            assert do_pull(ns(site=None, try_branch=None, all=True, runs=[])) == 0
            assert (here / RUNS / "wsclean-vlaa-2" / ".pulled-from").is_file()
        finally:
            REPO_ROOT = real_root
            globals()["target"] = real_target
    print("link self-check passed")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-check"]:
        self_check()
    else:
        sys.exit(main(sys.argv[1:]))
