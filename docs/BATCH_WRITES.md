# Batched indexed-data writes

The sample writer now packs each existing indexed-data block with
`struct.pack("<Nf", ...)`, computes its CRC with `zlib.crc32`, and sends one
payload buffer to the existing native `PVFS_write` API. A 20,000-sample block
therefore requires one payload call instead of 20,000. Header and index writes
are unchanged; empty final timestamp blocks still have no sample payload.

Using `struct` retains the previous float32 conversion behavior, including
little-endian representation, signed zero, NaNs/infinities, and rejection of
finite values outside the float32 range. Negative or short native writes still
fail the append operation. The CRC is published only after a successful write.

The initial packing optimization changed neither the C++ library nor the on-disk format/version. UUIDs,
soft-delete metadata, index intervals, header layout, append positioning,
reopen recovery, and final timestamp markers retain their existing logic.
Packing allocates a contiguous payload and argument references for one existing
index block; `append_block` continues to split at the configured timestamp
interval. No new dependency is required.

## Correctness checks

`tests/test_batch_writes.py` checks payload-call count, scalar-equivalent bytes
and CRCs, short/error writes, and overflow. Native tests compare complete
`.index` and `.idat` streams with the frozen pre-change writer in
`tests/_scalar_indexed_writer.py`. They use 4 KiB and 512 KiB native blocks,
multiple index blocks, special float values, optional finalization before
reopen, and append after a read has moved the file cursor. Both old-to-new and
new-to-old writer combinations must produce identical bytes and timestamps.
The frozen writer is test/benchmark reference code, not a production fallback.

The scalar/batch combinations test byte-layout compatibility. They do not imply
a supported legacy recording-output mode: the recording-level target is to read
old and current Sirenia recordings and write the current layout.

With this branch installed (for example through an editable installation):

```powershell
python -m pytest -q tests/test_batch_writes.py tests/test_compatibility.py tests/test_sirenia_lifecycle.py tests/test_native_loading.py tests/test_compact.py tests/test_compact_power.py tests/test_compact_spectrogram.py
python scripts/benchmark_batch_writes.py --output build/batch-throughput
```

The benchmark refuses an output directory that already exists and rejects an
imported writer that differs from the checkout. It alternates scalar/batch order
across five repetitions, uses four 20 kHz channels with three seconds of samples
per channel, and reports unprofiled append time, time through final synchronous
flush/close, and process CPU time. It verifies all samples after reopening and
compares hashes of every channel's index/data streams outside the timed region.
This isolates PVFS writing; it does not measure acquisition, IPC, or plotting.

## Results on 2026-12-07

Windows 11, CPython 3.12.9, Intel Core i7-6700K. Five alternating runs per
variant, four channels, 60,000 samples per channel, using identical native DLLs.
Median times (seconds):

| Measurement | Scalar writer | Batch writer |
|---|---:|---:|
| Appending samples | 1.240 | 0.064 |
| Appending through synchronous flush and close | 1.960 | 0.931 |
| Process CPU through close | 1.234 | 0.156 |

This is approximately 19.5x faster appending and 2.1x faster through final close
in this fixture. Native flush/close costs remain. All ten files passed full
sample readback, and every channel's index/data streams had identical hashes.
See [raw measurements and hashes](benchmarks/batch-writes-2026-12-07.json).
These results are PVFS-only, not an end-to-end acquisition/IPC/plotting claim.

The selected regression suite passed 113 tests, with two optional external-reader
tests skipped when their probe was unset. The recording interoperability check
was then run separately with both historical and current Sirenia C++ readers;
both passed, including UUID and soft-delete metadata. The optional spectrogram
interoperability check also passed with both readers (four additional passing
test executions across the two optional checks). The historical no-UUID
C++ fixture also retained its three samples and four missing slots at the
expected timestamps when read by the modified Python package.

An auxiliary attempt to generate a fresh fixture with the unchanged historical
C++ writer timed out at 60 seconds; the established historical fixture was used
for the read check. This does not affect the independently successful historical
reader check of newly batch-written files.

For this run, the checkout's Python sources were staged under
`build/batch-write-check/runtime` with the existing installed native DLLs, whose
hashes were verified unchanged. This avoids the stale source-tree DLLs without
altering the installed package. `PYTHONPATH` selected the staged package; its
writer source was verified identical to the branch. Native code was not edited.

## Review before the PVFS lifecycle port (2026-12-11)

The review requirements below have now been implemented. Append recovery adds
native logical-shrink and identity-header access functions; rebuild both libraries.
See [implementation validation](PVFS_PORT_VALIDATION.md) for final results. The
review text records the gaps found before implementation, not current limitations.

The batching implementation is committed in `15e76b3`. Keep its packing, CRC,
existing index boundaries, and one payload call per nonempty indexed block.
No additional native batch API, legacy-output mode, or format change is needed.
The following additions are required in the combined implementation/validation
plan described in [the PVFS port plan](PVFS_PORT_PLAN.md).

### Verify which implementation the tests load

A plain `.venv` test run currently imports the older installed
`site-packages/pvfs_tools/Core/indexed_data_file.py`, not this checkout. It gives
two batch call-count failures (10 and 20,000 scalar writes) and ten passes. This
is an environment mismatch, not evidence that the committed batch writer makes
scalar calls. The benchmark already checks the imported writer; the test/release
workflow needs the equivalent check before claiming checkout validation.

Record the loaded Python source path and hash, and paths/hashes for **both**
native libraries. Use an editable install with verified source resolution, or a
scratch runtime containing byte-verified checkout sources and the matching
installed native DLL pair as in the original benchmark. A `PYTHONPATH=src`
override alone can select stale source-tree DLLs. For wheel tests, compare with
the intended built artifact rather than requiring a checkout path.

### Cover failures through the public append and replacement APIs

Existing negative/short-write and overflow tests call the private block writer
with mocked handles. They establish error reporting, not rollback of a recording.
The current public append updates its header before payload conversion, and the
block writer emits index/header bytes before packing samples. A conversion or
write failure can therefore leave changes even when it returns `-1`; this order
also existed in the scalar implementation.

Add native-backed fault tests for a first-block failure and a failure after one
successful indexed block, including overflow, a short payload write, and a flush
failure. Check reopen behavior, timestamps, CRC state, final markers, and retry or
close behavior. Define the ordinary append failure contract explicitly: do not
claim whole-call rollback or blindly retry a partially written append. Prevent
an incomplete block from being finalized/published as successful data. Pre-pack
and validate each block before emitting its index/header where practical; this
does not by itself make a multi-block append atomic.

For staged `replace_channel()`, failure must leave the old active samples and
metadata intact, create no committed archive row, and never switch the live
reader to the failed candidate. Preserve the existing recovery evidence when
metadata restoration also fails. These checks belong with the lifecycle port;
the batching optimization alone does not add transactionality.

### Exercise batching together with lifecycle and save-state changes

- Replace a channel with enough samples to span several indexed blocks, then
  replace it again. Verify stable active ID/UUID, one deleted archive per success,
  and exact old/new payload ownership. Compact and read back the surviving data.
- Attempt a multi-sample append through a retained handle after deletion or
  replacement. Verify rejection before any payload or index writes. Keep the
  existing caller-serialized access contract; do not add background buffering.
- After successful append, flush twice, append again, and close. Verify sample
  and final-marker durability, updated end times, and no redundant database
  publication on the unchanged flush. Database dirty tracking must not suppress
  required sample/index flushes or treat `_has_appended_this_session` as a new
  mutation on every flush.
- Update failure injection to target publication stages or database members,
  rather than assuming a fixed number of preliminary saves. Existing lifecycle
  tests inject failure on the second backup overwrite; unchanged-save suppression
  will legitimately change that count.

### Complete performance and platform validation

Retain scalar-versus-batch full-stream comparisons and verify current-Sirenia
readback after the lifecycle changes. Historical-reader checks remain useful
diagnostics; the required product contract is old/new input and current output.
Run the batch suite against rebuilt Windows and Linux artifacts before release.

Measure realistic small incoming batches as well as the existing one-second
20 kHz batches, and include a multi-index-block append. Record peak memory for a
large supported rate/timestamp interval: chunking bounds the timestamp span,
not the absolute allocation size. Packing holds a payload buffer, expanded
arguments, and an input slice. If measurements require a size limit or packing
subchunks, preserve on-disk index boundaries and CRC coverage; do not add those
mechanisms without evidence that they are needed.

Rerun the benchmark after save-state changes, retaining append time separately
from time through synchronous close. Compare scalar and batch payload writers
under the same metadata-save policy. The December 7 close-time improvement must
not be attributed to the later removal of redundant database saves.

### Validation performed during this review

The seven-file regression command above passed **113 tests, with 2 optional
Sirenia-probe skips**, in 53.66 seconds using byte-verified checkout Python
sources staged under `build/batch-plan-review-i6q_jivw/runtime`. Both native DLLs
were copied byte-for-byte from the installed pair; the wrapper SHA256 matches
the December 7 measurement (`fb1562e04a3b660e9388c11d91f2b45a7656672ea399b395e45cf6d1407f0363`).
This verifies the committed batching implementation with the existing native
libraries. The additional integration/failure tests above are planned work;
fresh native builds and external-reader checks were not run in this review.
