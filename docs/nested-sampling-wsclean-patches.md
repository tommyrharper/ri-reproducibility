# Local WSClean patches

**WSClean asks the reordered Measurement Set provider for its antenna names
once per gridding and degridding pass, and every ask re-opens the parent
Measurement Set through casacore. Caching those names inside the process is
worth +10.5% evaluations per second end to end, -13.1% on the `wsclean` binary,
with bit-identical images.**

This is the WSClean-side half of [the Measurement Set open](nested-sampling-ms-open.md);
the simulator-side avenue is closed there.

Rig: 20-thread i5-13500, 65 W package limit; [details](nested-sampling-power-limit.md).

## How a patch is carried

`docker/wsclean/patches/*.patch` is applied to the pinned upstream tree by
`docker/wsclean/Dockerfile`, between the `git clone` and `cmake`:

```
git -C /usr/src/wsclean apply --verbose /usr/src/wsclean-patches/*.patch
```

`git apply` is strict, so a `WSCLEAN_GIT_TAG` bump that moves the patched lines
fails the image build with the rejected hunk in the log, rather than silently
dropping the speedup. The patch directory is part of the `ri.build-inputs` hash
in `scripts/build.sh`, so editing a patch rebuilds the image and nothing else.

A patch should be something WSClean would take, and must not change what WSClean
computes: altered results make every archived run incomparable. 0006 breaks the
second rule; the sections below say where a patch breaks the first.

`docker/wsclean/src/*.cpp` is source this repo *adds* to the tree, copied in by
the same Dockerfile line and hashed into `ri.build-inputs` too.

## 0001: cache the reordered provider's antenna names

`MsProviderCollection::InitializeMeasurementSet()` runs once per gridding and
degridding pass and calls `ReorderedMsProvider::GetAntennaNames()`, which opens a
fresh `casacore::MeasurementSet`, attaching every subtable, to read one column of
`ANTENNA`. This search uses the result only for its `.size()`; the names
themselves are read only on the H5Parm solution path, which is off.

The patch reads it once per Measurement Set path and hands out copies from a
mutex-guarded `std::map`. The `ANTENNA` table cannot change while WSClean holds
the reordered data. `GetObservationInfo()` and `Interval()` re-open the same way,
but only under `-apply-time-frequency-smearing`, which this search does not use.

### What it removes

`wsclean -log-time` timestamps every line, so the gap after `Opening reordered
part 0 for <ms>` measures the open. One evaluation's argv, serial, warm page cache:

| | logged span | sum of the 17 open gaps |
|---|---:|---:|
| stock v3.7 | 59.37 ms | 17.15 ms |
| patched | 49.77 ms | 3.76 ms |

The first pass still does the one real open, and the constructor its own cheap
reads of the reordered files.

### Replay

79 Measurement Sets from `./ri search --keep-measurement-sets`, replayed with each
evaluation's own argv, 19-way concurrent, six passes, the first discarded. The
arms are long-lived containers fed from one shuffled queue; the third, off the
*baseline* image, calibrates the floor.

| arm | n | mean | ratio to baseline |
|---|---:|---:|---:|
| baseline | 395 | 193.29 ms | - |
| patched | 395 | 159.29 ms | **0.8200** |
| null (baseline again) | 395 | 194.25 ms | 1.0054 |

### End to end

Two searches started at the same instant, 10 ranks each, `--nlive 25
--num-repeats 10 --max-ndead 600`, arms swapped between the two pairs. Numbers
cover only the window in which both runs were live, since the survivor gets a
quieter machine.

| pair | arm | n | mean binary | evaluations/s |
|---|---|---:|---:|---:|
| 1 | baseline | 4968 | 230.27 ms | 34.71 |
| 1 | patched | 5374 | 204.91 ms | 37.55 |
| 2 | patched | 5322 | 197.49 ms | 38.78 |
| 2 | baseline | 4717 | 232.75 ms | 34.37 |
| null | baseline | 5074 | 236.33 ms | 33.86 |
| null | baseline | 4930 | 237.61 ms | 32.90 |

Geometric mean over the two swapped pairs: **0.8691 on `image_binary_seconds`**
and **1.1048 on evaluations per second**. The null pair puts the floor at 0.5%
on the binary column and 2.8% on evaluations per second, which also carries the
sampler's own variance.

### Images

All 790 FITS files of two full replay passes have identical data blocks. (The
header carries the command line, so whole-file checksums differ.)

### Why the replay overstates it and the search understates it

The replay gives -18.0% and a real search -13.1%, because a replayed corpus sits
on ext4 while a scored evaluation's `sim.ms` lives in tmpfs (`NS_SCRATCH_DIR`, see
[I/O placement](nested-sampling-io-placement.md)), where a casacore open is
cheaper. Take the end-to-end number; use the replay only to confirm the sign and
the images. [The subtable drop](nested-sampling-ms-open.md) skews the other way.

## Reproducing it

Keep a corpus, then replay it against two images:

```sh
./ri search wsclean --nlive 25 --num-repeats 5 --max-ndead 600 --mpi-procs 8 \
  --keep-measurement-sets --output-dir results/nested-sampling/corpus
docker tag ri-reproducibility/wsclean:v3.7 wsclean-baseline:local   # before editing a patch
scripts/build.sh wsclean                                           # ~11 minutes
```

`WSCLEAN_IMAGE` is read by `scripts/run-nested-sampling.sh` and reaches
`polychord_wsclean.py`, so two searches can run simultaneously against two
`wsclean` builds, the only honest way to A/B a binary on this host (see the
false-positive rate of sequential arms in
[I/O placement](nested-sampling-io-placement.md)).

`NS_MAX_NDEAD` defaults to 12, a smoke-test value: a benchmark that forgets
`--max-ndead` finishes in four seconds and measures MPI start-up.

## 0002: build `wsclean-zygote`

Two `CMakeLists.txt` hunks that build and install `main/zygote.cpp`, supplied by
`docker/wsclean/src/zygote.cpp`: a fork server that links the same `wsclean-lib`,
runs the static initialisers once, and forks an initialised child per imaging
request. +8.4% evaluations per second end to end, bit-identical images; see
[the zygote doc](nested-sampling-wsclean-zygote.md).

Not upstream-shaped, since WSClean has no reason to ship a fork server, so it is
kept as small as possible for a `WSCLEAN_GIT_TAG` bump.

## 0003: open the parent Measurement Set once

`OpenMeasurementSet()` in `msproviders/msprovider.cpp` keeps a map from path to an
open `casacore::MeasurementSet` and returns copies of the reference-counted
handle, replacing the four `casacore::MeasurementSet ms(path)` sites a run reaches
before its first visibility. 21 `table.dat` opens become 4: -3.7% on the `wsclean`
binary in an interleaved replay and -4.4%/-6.1% in two simultaneous swapped
searches, bit-identical images. The cache's two load-bearing details are in
[the shared-open doc](nested-sampling-shared-ms-open.md).

## 0004: cache the FFTW transform plans

`CachedPlan1D()` and `CachedPlan2D()` in
`external/schaapcommon/src/math/convolution.cc` map transform shape to plan,
replacing the plans `schaapcommon::math::Convolve()` built and destroyed on every
call and `Resampler` per instance. 64 plan builds an evaluation become 12 and 64
destroys 0: -2.7% on the `wsclean` binary in an interleaved replay and -3.2% over
four simultaneous swapped searches, bit-identical images. Why the plans are safe
to share and the cache is leaked is in
[the gridder-floor doc](nested-sampling-gridder-floor.md).

It touches the `schaapcommon` submodule, so it is among the likeliest to need
regenerating on a `WSCLEAN_GIT_TAG` bump.

## 0005: read the Measurement Set in row blocks

One forward-only block of rows in `msproviders/rowproviders/msrowprovider.cpp`
replaces the thirteen per-row casacore column reads of `MSRowProvider::NextRow()`
and `DirectMSRowProvider::ReadData()`, and `Initialize()`'s extra pass over `TIME`
for a count only baseline-dependent averaging uses. 29484 column reads an
evaluation become 27 `getColumnRange()` calls: -48% of the reorder phase, -2.2% on
the `wsclean` binary in an interleaved replay and -4.1% over four simultaneous
swapped searches, bit-identical images. The single-row fallback for sets whose
rows differ in shape is in [the row-block doc](nested-sampling-row-blocks.md).

## 0006: turn w-gridding off

Four `true` arguments to `false`: the `do_wgridding` parameter of ducc0's
`ms2dirty` and `dirty2ms` in `wgridder/wgridder.h` and
`wgridder/wgridder_implementation.h`, in both the plain and the `_tuning` call.
Every pass then works on a single plane instead of the six-plane w-cube ducc0's
kernel-support floor otherwise forces: **-29% on the `wsclean` binary**, about a
quarter off every evaluation. The 312-pair replay and the physics are in
[the gridder-floor doc](nested-sampling-gridder-floor.md).

**This is the patch that changes what WSClean computes**, and the only one. Over
104 Measurement Sets the largest pixel difference against an unpatched build is
2.3e-5 of the image peak on the median and 1.2e-4 at worst, because the maximum w
phase dropped is `2*pi*wmax*max|n-1|` = 0.026 rad against the `eps=1e-4` the
gridder is otherwise held to. It is a science decision: this parameter space
images a 128 x 128 field at a scale set by each observation's own maximum
baseline, so the field is always tiny and the w-term negligible.

**Runs from before this patch are not comparable with runs after it**: their
`wsclean` timings are ~29% slow, and their metrics, above all
`log10_dynamic_range`, come from a different accuracy.

The 2.3e-5 holds for *this* parameter space only. `./ri smoke wsclean` images a
256 arcsec field (256 px at `-scale 1asec`, against the search's 128 px at ~0.03
arcsec), wide enough for the w-term to matter: its restored image moves by 2.5e-3
of the peak and its PSF by 1.2e-2. The smoke test asserts nothing about pixel
values, so do not read its image as evidence about the search.

Upstream would not take it, because turning w-gridding off unconditionally is
wrong for a wide field. To revert, delete the patch file; 0017 only skips work
when w-gridding is off.

## 0007: reuse ducc0's gridder index across passes

ducc0 builds a tile index (`countRanges()` in
`external/schaapcommon/external/ducc0/wgridder/wgridder.h`) on every gridding and
degridding pass, ~7 passes over the same rows per evaluation. The patch keeps the
last index in a `thread_local` cache, keyed byte for byte on everything it depends
on: the visibility mask, the baselines, the channel frequencies and the gridder's
scalars. Grid and degrid share the entry. It works only with one ducc0 thread
(`-j 1`, as the search runs), where a reused index is byte-identical to a rebuilt
one; with more it does nothing.

At CSD3's 9-parameter sizes (~40k rows x 5 channels for a median evaluation),
`countRanges` was ~11% of the binary's CPU. -7.4% on the binary solo and ~-9% in
38-rank searches, data blocks byte-identical and log(Z) identical in a synchronous
pair ([csd3-speed.md](csd3-speed.md), round 23).

Upstream ducc0 would more likely expose the index as a reusable object.

## 0008: map the reordered part files

Every pass read the reordered part files row by row
(`msproviders/msreaders/reorderedmsreader.cpp`), one `istream::read` each for
metadata, data and weights: ~120k small reads a pass at CSD3's sizes. The patch
maps the three files with WSClean's own `MappedFile` and copies each record out
with `memcpy`, the cursors advancing and stopping at end of file as the streams
did.

-6.0% on the binary solo over six real-draw Measurement Sets, data blocks
byte-identical (24 of 24) ([csd3-speed.md](csd3-speed.md), round 24).

## 0009: a fast path in ducc0's `scanData`

Every pass starts with ducc0's `scanData()`
(`external/schaapcommon/external/ducc0/wgridder/wgridder.h`), which marks each
visibility with `norm(vis)*weight*mask != 0` and tracks the marked ones' w range.
Through the `mav` accessors the compiler reloads every array's pointer and strides
per visibility, because the store into the local mask may alias them. With one
ducc0 thread and uniform weights and mask of 1, which is what WSClean passes, the
patch runs the same loop over local pointers (`x*1*1 == x` exactly); every other
case takes the original loop.

`scanData` was ~7% of the binary's CPU after 0008. -2.5% on the binary solo and
~-4.5% in 38-rank searches, data blocks byte-identical (24 of 24) and every chain
file identical in a synchronous pair ([csd3-speed.md](csd3-speed.md), round 25).

## 0010: map each reordered file once per process

Every pass builds its own `ReorderedMsProvider` and `ReorderedMsReader`s, each of
which mapped and unmapped the model, meta, part and weight files again: 9 model
mappings and 16 of each part file per evaluation, every one faulting its pages in
again. The patch keeps one mapping per (device, inode, size) in a process-wide
cache inside `MappedFile` (`system/mappedfile.h`) and never unmaps before exit.
The mapping is `MAP_SHARED`, so every user sees the same bytes. A file removed and
recreated (`ResetModelColumn`, only with facets) gets a new inode, because a
mapped inode cannot be reused. Each evaluation is a fresh fork of the zygote,
which maps none of these files, so the cache lasts exactly one evaluation.

Solo, it cuts the binary's minor faults from 6.0k to 3.5k on MS 4; 37-way
concurrent, it takes 1.7% off WSClean wall time. All 24 FITS data blocks are
byte-identical ([csd3-speed.md](csd3-speed.md), round 30).

Not upstream-shaped: a long-lived WSClean process with many parts would keep every
temporary file's pages until it exits.

## 0011: read each meta record at its fixed size

`ReorderedMsReader::CacheMeta()` reads one meta record per row through 0008's
`ReadMapped()`, which takes the length at run time. GCC copied it with narrow
stores that the caller's 32-byte vector load could not be forwarded from, so it
stalled on every row. The patch adds `ReadMappedRecord<Record>()`, which copies a
whole record at `sizeof(Record)` and falls back to `ReadMapped()` for a short
record at the end of the file.

WSClean is 1.0% faster with 37 copies running at once, data blocks byte-identical
(24 of 24) ([csd3-speed.md](csd3-speed.md), round 35).

## 0012: read each meta field straight from the mapping

0011 did not remove the stall: the 38-byte packed `MetaRecordBuffer` reaches the
stack as two 16-byte stores and one overlapping 8-byte store, and a load that spans
two stores cannot be forwarded either. In a 36-rank search `CacheMeta` held 5.7% of
the zygote's samples, two thirds of them on that load. The patch `memcpy`s each
field from the mapped file into `metadata_`, keeping `ReadMapped()` for a short
record at the end of the file. BDA files keep 0011's path.

`CacheMeta` falls from 2.9% to 0.9% of the binary's samples, and WSClean is 1.3%
faster solo (6 of 6 interleaved ABBA blocks), all 24 FITS data blocks
byte-identical ([csd3-speed.md](csd3-speed.md), round 55).

## 0013: buffer the reordered rows in memory

The reorder (`ReorderMS()` in `msproviders/reorderedmsprovider.cpp`) writes each
row through schaapcommon's `FileWriter`
(`external/schaapcommon/src/reordering/filewriter.cc`): three small
`ostream::write`s and two `std::vector`s allocated and freed per row, about half of
the reorder's ~17ms of a ~140ms evaluation. The patch appends every row to an
in-memory buffer per file and writes it at 1MB. `UpdateMetaHeaders()` and
`UpdatePartHeaders()` write whatever is left before they seek, so each file gets the
same bytes in the same order.

The reorder is 19.5% faster and WSClean 3.3% faster solo (6 of 6 interleaved ABBA
blocks). The four reordered files (`-save-reordered`) and all 20 FITS data blocks
are byte-identical ([csd3-speed.md](csd3-speed.md), round 58).

A write error now surfaces at the next flush rather than on the row that caused it.

## 0014: skip the time-offset lookups outside facets

`LoadAndApplyCorrections()` (`gridding/msgridderdata.h`) read and wrote back the
visibility modifier's `std::map` of time offsets on every row, though only a
facet's corrections move the offset and the search never images facets. The patch
returns first unless the gridder is a facet whose PSF mode is not `kSingle`. The
map's entry was only ever read back through the same `operator[]`, so skipping the
insert changes nothing.

"Loading data in memory" is 5.3% faster and WSClean 0.35% faster solo (6 of 6
interleaved ABBA blocks), all 20 FITS data blocks byte-identical
([csd3-speed.md](csd3-speed.md), round 59).

## 0015: reuse each row's weights across major cycles

Every inversion - the PSF, then one per major cycle - loads every row through
`GetCollapsedVisibilities()` (`gridding/msgridderdata.h`), though only the residual
data changes between cycles. The patch keeps each row's uvw and final weight from
the first inversion of a measurement set (`InversionWeightCache`, filled in
`GridRegularMeasurementSet()` in `wgridder/wgriddingmsgridder.cpp`); later
inversions read data and model, subtract, and multiply by the cached weight. The
counters the full pass ends with are restored, so `WSCNVIS`, `WSCENVIS`, `WSCVWSUM`
and the normalisation match.

It applies only where the full path reduces to exactly that: one visibility
polarization, no facets, beams, solutions or stored imaging weights, counters at
zero on entry. The cache is thread-local and keyed on the process id, MS index, row
and channel counts, first frequency, the `ImageWeights` object, weighting and gain
mode, so a forked zygote child never inherits one.

On the largest real-draw MS, "loading data in memory" drops from ~33 ms to ~15 ms on
every pass after the first. Solo over five MSs, WSClean is 6.2-7.3% faster on the
three largest (24 of 24 interleaved ABBA blocks each), 3.9% on the median one and
unchanged on the smallest; all 1440 FITS data blocks and headers are byte-identical
([csd3-speed.md](csd3-speed.md), round 68).

Not upstream-shaped: a cleaner version would hold the weights in the gridder across
inversions instead of in a thread-local.

## 0016: read residual rows in blocks

With 0015 in, a residual inversion still spent ~14 ms on the largest MS "loading data
in memory". That is memory traffic, not per-row call overhead: a copying block API
changed nothing. Each pass copied data and model into row buffers and then a freshly
allocated chunk buffer, and copied the cached uvws.

For residual inversions (no PSF, model subtracted, one visibility polarization) the
patch adds `MSReader::MapDataAndModelRows()`. In the reordered reader
(`msproviders/msreaders/reorderedmsreader.cpp`) a regular set's rows are consecutive
in both files, so it returns pointers into the two mappings for a whole chunk and
advances the cursors as row-by-row reads would. `GridRegularMeasurementSet()` then
forms `(data - model) * weight` in one loop into a buffer kept in the 0015 cache, and
passes the cached uvws to the gridder directly: the same operations in the same
order. Readers without the method, and every other kind of pass, take the 0015 path.

The per-pass load on the largest MS drops from ~14 ms to ~5.7 ms. Solo over five MSs,
WSClean is 2.9-4.6% faster on the three largest (24 of 24 ABBA blocks each), 2.8% on
the median one and unchanged on the smallest; all 1440 FITS data blocks and headers
are identical ([csd3-speed.md](csd3-speed.md), round 69).

## 0017: skip the unused w-range scan

`scanData()` also folds each visibility's `|w * f/c|` into a running min and max,
which are read only when w-gridding is on. 0006 turns it off, so on 0009's fast path
the patch skips the w arithmetic when `do_wgridding` is false; the mask and
visibility count are built as before. The scan was ~5% of the binary's samples on the
largest MS, behind the two gridding kernels (54%). Solo, WSClean is 1.9-2.3% faster on
the three largest MSs (21-24 of 24 ABBA blocks) and unchanged on the two smallest, with
all 1440 FITS data blocks identical ([csd3-speed.md](csd3-speed.md), round 74).
