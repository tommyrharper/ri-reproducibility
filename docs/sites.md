# Sites, the link, images and equivalence

One branch runs on the workstation and on CSD3. `sites/CONTRACT.md` has the
rules for what is shared and what is a site's; this page is how to use it.

```bash
./ri site                 # which site this is, its settings, its links
```

## Images

A SIF is named by what it is built from (`<name>-<inputs>.sif`), so checkouts
that differ never share one and a site finds a pushed SIF by name.

```bash
./ri images sif           # Docker host: build this tree's images, convert to SIFs
./ri images push csd3     # rsync them to the site's images/
```

Where `NS_IMAGES_FROM_DOCKER=1` (the workstation) a search makes any SIF it
lacks first, so there is nothing to run by hand. A site with no hashed SIF
keeps using `images/<name>.sif` from `./ri images import`. The hash leaves out
`scripts/lib/nested_sampling`, which a run binds from the tree.

## The link

A site's `[link]` (`sites/<site>/site.toml`) names an ssh Host and the
checkout's path. The login is your ssh config's business. If a connection has
to be opened first (a second factor), set `RI_LINK_CONNECT` to the command
that opens it; it runs once when ssh cannot connect.

```bash
./ri remote -- runs --json             # any ./ri command, there
./ri remote -- search wsclean --account PROJECT-CPU
./ri deploy                            # check this (pushed) commit out there
./ri try my-branch -- search wsclean --nlive 25   # a branch, in its own worktree there
./ri pull wsclean-vlaa-20261207T101500Z           # a run, into results/ here
./ri pull --try my-branch --all
./ri status --json                     # site, commit, runs; also via ./ri remote
```

`deploy` refuses an unpushed commit and a checkout with uncommitted changes,
detaches at the commit and prints the previous HEAD. `try` uses production's
images and checkpoints and leaves its checkout alone. A pulled run carries
`.pulled-from`: it is a copy to analyse, and `./ri resume` sends you back to
the site. Replies meant for a program are JSON with a `schema` number.

## Equivalence

Different machines run different optimisations; this is the check that they
still run the same experiment. An evaluation is a function of its parameters
and noise seed alone, so scoring recorded evaluations again must give the
recorded objectives.

```bash
./ri equivalence record <finished run> -n 20      # -> results/equivalence/<run>.jsonl
./ri search wsclean --metric=<its metric> --rescore results/equivalence/<run>.jsonl
./ri equivalence check <the rescore's run>        # exits 1 past --rtol (1e-6)
```

Record on one side, `./ri pull` or copy the `.jsonl`, rescore on the other.
The rescore must use the recorded run's `NS_IMAGE_DIM`, `--mgain` and
`--niter` (its `run.env`). It writes no `summary.json`, so it lists as
unfinished.

Measured on the workstation (2026-12-08): WSClean rescores bit for bit; R2D2
to ~5e-8 relative (threaded float sums). A run recorded before a parameter
was added to `[[parameter_space]]` cannot be rescored.
