# The LifeOS page

`./ri` as a web page on the owner's LifeOS hub: the runs under
`results/nested-sampling/`, the parameter space in `defaults.toml`, new
searches, and the same on CSD3. Like `tui/`, it holds no behaviour of its own:
every number comes from `./ri runs --json` and `./ri health`.

It is a compose stack LifeOS adopts (`lifeos.toml`), not a sandboxed module,
because it needs the host:

- `pid: host`, the host's Docker socket and this checkout at its host path, so
  `./ri` inside sees live ranks and hands Docker paths it understands.
- A search runs in a container of its own (`ri-search-<run>`, labelled
  `ri.lifeos`), started from this image with the same mounts, so it outlives a
  redeploy of the page. Stop sends it SIGTERM; `launch.sh` passes that to
  `./ri`'s process group, whose traps remove the sidecars. It is privileged and
  mounts `/nix/store` and `~/.cache/ri`, for Apptainer and its images; the
  Docker here is rootless, so that reaches no further than the owner's account.
- CSD3 goes over ssh with `~/.ssh` (read-only) through one master, which the
  server opens at start and again within a minute of losing it, using the host's
  `ssh-mfa` and `~/.config/ssh-mfa`. The page never asks the owner to log in, and
  must not: `test_server.py` fails if it does. A refused login is retried ever
  more slowly, up to half an hour, since CSD3 may block the address. Remote commands run in
  the checkout on RDS (settable on the page), with timeouts, since RDS and Slurm
  can hang a call for good.
- CSD3's reports are copied with rsync into the module's state whenever the CSD3
  tab reads the runs, and served from there under `csd3-report/`, so they open
  with CSD3 down. Build report submits a short job for a finished run without one.
- Compare runs `./ri plot likelihood` on any two runs, here or on CSD3. A CSD3
  run's samples (not its summary) are copied into the module's state first.

Deploy: merge to `main`, pull `~/ri-reproducibility`, then
`docker compose -f lifeos/docker-compose.yaml up -d --build` once and
`lifeos deploy ~/ri-reproducibility/lifeos`. Check: `python3 lifeos/test_server.py`.
