# Instructions for me

- `NS_NLIVE` number of live points (default `8`)
  - 8 for testing
  - 100-500 for serious exploration
- `NS_NUM_REPEATS` how much PolyChord explores inside the likelihood constraint before generating a replacement live point (default `2`)
  - 5D where D is dimensionality, so as we have 5 dimensions, 25 makes sense
- `NS_MAX_NDEAD` maximum number of dead points (default `12`)
  - 12-100 for testing
  - much higher for the real deal, or remove the cap entirely and use polychords convergence criteria
- `NS_MPI_PROCS` message passing interfaces. i.e. number of parallel threads (default `min(NS_NLIVE, host CPUs)`)
  - 8 should be the most i can handle
  - Don't have to configure, should be derived from `NS_NLIVE`
- `NS_METRIC` which metric we are maximising (default `total_rms_jy` - RMS of (cleaned image − truth) over the whole image)
  - `off_source_rms_jy` off-source RMS in Jy/beam
  - `sigma_res` paper data-fidelity `||residual_dirty||_2 / ||dirty||_2`
  - PolyChord maximises, which looks for the worst images 
- `OUTPUT_DIR` where the results are saved (default `results/nested-sampling/wsclean-vlaa-<UTC>` or `r2d2-vlaa-<UTC>`)
  - leave empty

## key commands

```zsh
./ri plot gui
./ri merge
./ri search wsclean
./ri search r2d2
./ri search wsclean --nlive 20 --num-repeats 5 --max-ndead 20
./ri search r2d2 --nlive 20 --num-repeats 5 --max-ndead 20
./ri report
./ri report --last 1
./ri report --run wsclean-vlaa-merged-20260818T125606Z
./ri report --run results/nested-sampling/r2d2-vlaa-20260817T120607Z
./ri report --upgrade
./ri report --force
./ri plot gui results/nested-sampling/r2d2-vlaa-merged-20260818T125604Z
./ri plot likelihood # the R2D2 vs WSClean overlay image

```

## current search approach:

Currently we have 5 dimesions, so `d=5`
- `nlive` should be `25d` for a serious run
- `--num-repeats` can start around `2d`, up to `5d`
- `--max-ndead` set to `-1` to make unlimited so we have a precision stopping criteria (you have to use `--max-ndead=-1` with the `=` sign to catch the negative symbol.
- `--seed` choose something random
- `--metric` currently going for `total_rms_jy`

Current command:
```zsh
./ri search r2d2 --nlive=50 --num-repeats=10 --max-ndead=-1 --seed=123 --metric=total_rms_jy
```

Then for the ranges:
- `log10_dynamic_range`: `2-6`
- `observation_minutes`: `0.3-20`
- `channel_count`: `1-16` (this may be too large)
- `start_frequency_hz`: `band_start`
- `channel_width_hz`: `100khz-2Mhz`

## big run plan

Measurement params:
- `log10_dynamic_range`: `1-6`
- `observation_minutes`: `0.3-20`
- `channel_count`: `1-8`
- `start_frequency_hz`: band `L-Q` (`1e9-50e9`)
- `channel_width_hz`: `0.1e6-2e6`

```zsh
./ri search {wsclean|r2d2} --nlive=125 --num-repeats=25 --max-ndead=-1 --metric=total_rms_jy
```

Or:
```zsh
./ri search wsclean --then r2d2 --nlive=125 --num-repeats=25 --max-ndead=-1 --metric=total_rms_jy --plot --report
```

# csd3 instructions/notes

## quick run search commands

Don't run two at the same time.
```zsh
./ri search wsclean --account WBARKER-SL3-CPU --qos intr --time 00:15:00 --nlive 8 --mpi-procs 4
./ri search r2d2 --device cuda --account WBARKER-SL3-GPU --qos intr --time 00:15:00 --nlive 8 --mpi-procs 4
# Checking progress (a minute or two apart, not in a loop):
./ri runs   # the run shows as queued/running, then finished
./ri health # is it progressing, and are evaluations scoring
```

## important csd3 notes

Commands that submit themselves as a Slurm job (by default via sbatch)
```bash
./ri search wsclean|r2d2
./ri resume <run>
./ri bench run
```
To run them as interactive (runs instantly but you only have 1 hour):
```bash
./ri search wsclean|r2d2 --qos=intr
```

Commands I can happily run on the login node:
```bash
./ri smoke wsclean|r2d2
./ri images import
./ri shell
./ri self-check
./ri tui
```

Commands I should run ONLY in `sintr`:
```bash
./ri self-check self-heal
```

## login node resources

- 4 CPU cores
- 20 GB RAM

## my runs manually on csd3

For the dry run:
```
./ri --dry-run search r2d2 --account WBARKER-SL3-CPU --nodes 4 --nlive 500 \
 --num-repeats 25 --max-ndead -1 --seed 1001 --time 02:00:00
```

Then it spits out:
```
NS_MAX_NDEAD=-1 NS_NLIVE=500 NS_NODES=4 NS_NUM_REPEATS=25 NS_SEED=1001 SBATCH_ACCOUNT=WBARKER-SL3-CPU SBATCH_TIMELIMIT=02:00:00 scripts/run-nested-sampling-r2d2.sh
```
And you just run that.

Then for wsclean:
```
./ri --dry-run search wsclean --account WBARKER-SL3-CPU --nodes 4 --nlive 500 \
 --num-repeats 25 --max-ndead -1 --seed 1001 --time 02:00:00
 ```

 And then:
 ```
./ri search wsclean --account WBARKER-SL3-CPU --nodes 4 --nlive 500 --num-repeats 25 --max-ndead -1 --seed 1001 --time 02:00:00
 ```

Then generate the plots:
```bash
srun -A WBARKER-SL3-CPU -p icelake --qos=intr -c 4 -t 00:30:00 ./ri report --run results/nested-sampling/r2d2-vlaa-<ID>
srun -A WBARKER-SL3-CPU -p icelake --qos=intr -c 4 -t 00:30:00 ./ri report --run results/nested-sampling/wsclean-vlaa-<ID>
```

Then to merge the results:
 ```bash
srun -A WBARKER-SL3-CPU -p icelake --qos=intr -c 4 -t 00:30:00 bash -c './ri plot likelihood --last && ./ri report'
./ri report
 ```

 Then to serve them:
 ```
./ri serve
 ```
 Now run the `ssh -NC -L 8000:127.0.0.1:8000 th773@128.232.224.16` style command returned, and open `http://localhost:8000/`.

Faster way in the future is along the lines of:
```
./ri search wsclean --then r2d2 --plot --report
```

Latest runs using 10k nlive:
```bash
./ri search r2d2    --account WBARKER-SL3-CPU --nodes 4 --nlive 10000 --num-repeats 25 --max-ndead=-1 --seed 1001
./ri search wsclean --account WBARKER-SL3-CPU           --nlive 10000 --num-repeats 25 --max-ndead=-1 --seed 1001
```
