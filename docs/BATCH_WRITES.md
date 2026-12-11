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

This changes neither the C++ library nor the on-disk format/version. UUIDs,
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
