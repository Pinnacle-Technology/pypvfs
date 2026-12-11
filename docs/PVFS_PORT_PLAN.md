# PVFS compatibility and lifecycle port plan

Status: implemented; see the implementation record below for validation and limits.
Reviewed: 2026-12-11.

## Target

Read historical and current Sirenia recordings. Write only the current Sirenia
layout. Do not add a legacy output mode or a downgrade exporter.

This is primarily a completion and verification of an existing port. The current
Sirenia layout still uses ordinary **PVFS 3.1.1**, existing indexed/video payloads,
and additive metadata. It is not the experimental `PVF2` or `PVFC` format.

UUIDs identify recordings, not channel order. Persistent channel references use
the recording UUID plus its numeric database channel ID. Channel IDs remain dense
across the complete catalog, including deleted rows; active-channel lists can
have gaps. SQLite row order, display names, and filtered list positions must not
be used as channel identity. Sirenia application handles are one-based; database
IDs are zero-based. This port does not introduce per-channel UUIDs or a new
display-order field.

## Reviewed baseline and existing work

- Sirenia: `E:/newgit/Sirenia-Main`, HEAD `b450bcffe`.
- pypvfs: `E:/newPython/pypvfs`, HEAD `a69afe3`, package version `1.0.9`.
- pypvfs commit `ee6e3c6` already added UUIDs, lifecycle operations, and segmented
  reading; `81e47a1` added the compaction example and associated support.
- Sirenia's later `b28b04bab` includes overwrite archive rows; `d6bc23794` adds
  database saves only when changes require them.
- Batch-write work in `indexed_data_file.py`, tests, scripts, and documentation
  was subsequently committed as `15e76b3`. Preserve it and follow the integration
  requirements in [the batch-write review](BATCH_WRITES.md#review-before-the-pvfs-lifecycle-port-2026-12-11).

| Contract | Current pypvfs status | Planned action |
| --- | --- | --- |
| Header UUID at offset 1000: `PVFSUUID` + 16 RFC 4122 bytes | Implemented, including historical `pvfs.file_uuid` fallback | Retain and verify against independent Sirenia fixtures |
| Legacy files without UUID/lifecycle fields | Read support implemented; opening does not add these fields | Preserve; define first-write behavior explicitly |
| Ordered numeric IDs and `pvfs_channel_sequence` | Implemented, including count validation and refusal to reuse IDs | Expand interop and reordered-row coverage |
| Optional `is_deleted`; missing/NULL means active | Implemented; rows, names, payloads, and annotations retained | Retain and verify against current Sirenia output |
| Staged scalar replacement | Implemented; active ID retained | Add deleted archive row for old payload, matching current Sirenia |
| Complete SQLite snapshots and recoverable publication failures | Implemented | Extend rollback coverage to archive insertion and any identity upgrade |
| Segmented reads and manifest UUID checks | Implemented | Verify genuine old/current masters, mixed UUID columns, and boundaries |
| Compact copy with new identity and dense IDs | Implemented for documented supported metadata | Verify archive reclamation and current Sirenia interoperability |
| Skip unchanged database saves | Missing: writable `flush()` still saves the database pair | Port the behavior without losing direct database edits or retries |
| Independent Sirenia reader tests | Optional probe tests exist | Make old/current fixture provenance and current-reader release checks explicit |

Source contracts to follow:

- Sirenia `sirenia-libs/modules/Pvfs/Pvfs.h` and `Pvfs.cpp`: container and UUID layout.
- Sirenia `sirenia-libs/src/PALlib/database/experiment/ExperimentDatabase.cpp`:
  `ReadChannelIds`, `ReadDeletedChannelIds`, `ArchiveAndReplaceChannel`, allocator.
- Sirenia `sirenia-libs/src/PALlib/datafile/multiple/PVFSDataFile.cpp` and
  `TimeSegmentedPVFSDataFile.cpp`: publication and segmented ownership.
- Sirenia `sirenia-libs/src/PALlib/pvfs/pvfs_QSqlDatabase.cpp`: save-state tracking.
- Sirenia `Test/PVFS_test/CHANNEL_STORAGE_TESTS.md`: current regression contract.
- pypvfs `src/pvfs_tools/Database/database.py`, `Core/pvfs_data_file.py`,
  `Core/pvfs_binding.py`, `Core/pvfs_wrapper.cpp`, `Core/compact.py`, and
  `docs/USAGE.md`: existing implementation and public behavior.

## Read/write policy

| Operation | Required behavior |
| --- | --- |
| Read historical recording | Detect available metadata, use legacy fallbacks, leave source bytes unchanged |
| Read current recording | Honor UUIDs, deletion flags, numeric IDs, archive rows, and segment identity checks |
| Create recording | Write current ordinary PVFS with a fresh header UUID; maintain allocator on channel creation; add deletion metadata when needed |
| Open/close writable recording without edits | Do not upgrade metadata or rewrite database members solely because it was opened |
| Edit historical recording | Use current writer semantics; add required extensions on the first actual mutation, preserving existing IDs and payload formats |
| Edit current recording | Preserve recording identity and unknown metadata; publish lifecycle changes through the existing recovery mechanism |
| Compact recording | Produce current ordinary PVFS with a fresh UUID and translated dense IDs; retain existing unsupported-layout refusals |
| Experimental `PVF2`, `PVFC`, or reserved-ID compact catalogs | Continue explicit rejection; these are outside the historical/current compatibility target |

Historical edit identity policy: preserve any existing header or member UUID.
For a recording with neither, the implemented behavior is to assign a header UUID
when the first real recording mutation is published, not on open. Include that
header change in rollback/recovery alongside metadata. A member-based UUID may
be copied to the header without changing its value; do not invent a new identity
for an already identified recording. Existing numeric/path references stay valid;
do not silently rewrite unrelated external rule files or analysis definitions.
Existing member identities are retained in place rather than automatically moved.

Older applications may still read new ordinary PVFS files, but they can display
deleted/archive rows and can clear deletion flags when rewriting metadata. Their
ability to enforce lifecycle semantics is not a promise of this release. Reading
old files with pypvfs is required; producing a dedicated legacy layout is not.

## Implementation sequence

### 1. Freeze the compatibility contract and fixtures

Add small, independently generated fixtures with producer commit/version,
expected UUIDs, catalog rows, sample values, and checksums. Cover a historical
ordinary recording, current ordinary recording, old/current segmented masters,
and a current recording with deletions and repeated overwrites. Reuse existing
archived recordings and Sirenia probe infrastructure where practical.

Inspect container signature/version and database capabilities separately. Optional
columns are not a reliable single version flag: valid files can contain a UUID
without `is_deleted`, or deletion metadata without a UUID. Retain the documented
legacy fallback rules. Audit the current permissive version check against actual
supported fixtures before tightening it; do not equate an unfamiliar version
with proven compatibility.

Acceptance: fixtures open with the expected IDs, samples, types, and identities;
read-only access preserves source hashes. Malformed catalogs fail explicitly.

### 2. Finish current writer lifecycle behavior

Implement a database-level archive-and-replace helper in `Database/database.py`
and use it from `PvfsDataFile.replace_channel()`:

1. Stage and validate replacement samples in fresh members as today.
2. Recheck the active channel ID, expected storage, name, and deletion state.
3. Copy every catalog column of the old row into a deleted archive row at the
   next reserved numeric ID. Use a unique label following Sirenia's
   `name [overwritten ID]` convention, including collision handling.
4. Update the active row in place, preserving its numeric ID, SQLite rowid,
   label, and extension metadata. Set its deletion flag to active.
5. Update the complete row count and allocator in the same database transaction.
6. Publish both database snapshots before switching the live channel reader.

The old storage now belongs to an identifiable tombstone and can be reclaimed by
compaction. Failed staging members without a catalog row remain conservatively
retained, as in Sirenia. Do not relabel arbitrary detached payloads as deletable.

Integrate the historical first-write identity policy with existing publication
recovery. Capture prior header identity bytes and database snapshots, restore
them after reported failures, and retain recovery evidence/disable further writes
if restoration fails. Do not claim power-loss atomicity. Audit create, append,
metadata edit, deletion, and replacement entry points so the policy is consistent.

Acceptance: repeated overwrite preserves the active ID and samples, creates one
correct archive row per success, reserves names/IDs, and survives reopen. Inject
failures after archive insertion, active update, allocator/count update, UUID
write, and each snapshot write. A failure must not publish a partial replacement.

### 3. Port unchanged-save suppression

Track working-database changes and which revision each embedded database member
has successfully received. Cover writes through `ExperimentDatabase.session()`,
schema changes, triggers, and ordinary public metadata setters; a flag updated
only by lifecycle helpers is insufficient. Choose a reliable revision/snapshot
mechanism after inspecting the connection-pool and transaction behavior.

Avoid unconditional timestamp UPDATEs that make a no-op flush look dirty. Save
only changed metadata; flush appended sample/index data independently. Mark a
revision saved only after successful publication. Preserve forced saves for
initial creation, recovery, and explicit repair, plus pending retry state after a
failed primary or backup save. Preserve the existing historical database-name
behavior on a no-op open rather than normalizing names as a side effect.

Acceptance: read-only and unedited writable sessions cause no persistent content
changes; real metadata edits and appends persist. Repeated flushes do not rewrite
unchanged database members. Failures still retry correctly and direct SQL edits
are not lost. Extend existing commit-count tests for the new expected behavior.

### 4. Verify ordering, segments, and compaction end to end

Use distinct values in each channel so an ID/position mix-up cannot pass by
returning plausible samples. Exercise shuffled physical SQLite rows, duplicate
names, first/middle/last/all deletion, append after deletion, and IDs that differ
from active-list positions. Keep `get_channels()` in ID order and retain the
existing alphabetical `get_channel_names()` contract; document the difference.

Test segment boundaries, legacy six-column manifests, both `file_uuid` and
`header_file_uuid`, mixed manifests, moved files, and wrong-file substitution.
The master owns visibility; direct member reads retain member catalogs.

Verify compaction removes newly archived overwritten payloads, preserves active
payload bytes and supported references, creates a fresh identity, and reopens in
current Sirenia. Keep metadata-aware refusal for unsupported stores. Test that
already detached replacement members are retained rather than guessed at.

No new live segmented writer, rollover engine, video encoder, FSCV writer, or
spectrogram replacement API is required for this port. Existing reads and writes
remain scoped to their documented payload/layout support; "write current format"
does not imply every Sirenia acquisition operation becomes available in Python.

### 5. Release validation and documentation

Required interoperability matrix:

| Producer/action | Reader/check | Release requirement |
| --- | --- | --- |
| Historical Sirenia standalone and segmented output | New pypvfs | Required |
| Current Sirenia output, including archive/deletion metadata | New pypvfs | Required |
| New pypvfs create, append, metadata edit, delete, replace, compact | Current Sirenia | Required for supported operations/layouts |
| Historical recording edited by new pypvfs | New pypvfs and current Sirenia | Required; verify IDs, UUID policy, samples, references |
| New pypvfs output | Historical Sirenia | Diagnostic backward-reader check; does not certify soft-delete semantics |

Run Python regression tests and native wrapper contract checks on rebuilt Windows
and Linux libraries. Include the existing batch-write tests to protect current
local work. Verify installed wheels load the rebuilt native library pair and
exercise the compatibility fixtures. Required current-Sirenia interop checks must
not silently pass via a missing-probe skip; record the reader build used.

Update `docs/USAGE.md`, README, and examples with read-old/read-new/write-current
behavior, first-write upgrades, stable identity versus ordering, archive rows,
compaction, and remaining payload limits. No legacy format switch is needed.

Suggested reviewable changes: (1) fixture/contract tests, (2) writer lifecycle and
upgrade behavior, (3) unchanged-save suppression, (4) interoperability/compaction
validation and release documentation. No broad replacement of the bundled C++
core is indicated; port only verified missing behavior while retaining pypvfs's
existing native fixes and ABI/loading checks.

## Baseline validation performed for this plan

Executed with the repository virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_sirenia_lifecycle.py tests/test_compatibility.py tests/test_compact.py tests/test_compact_power.py tests/test_compact_spectrogram.py tests/test_native_loading.py -q
```

Result: **101 passed, 2 skipped** in 61.06 seconds. Both skips require an external
Sirenia reader probe. The subsequent batch-write review found that this plain
virtual-environment command loads installed Python sources, so this result is an
installed-package baseline, not verification of checkout changes. See the
batch-write review for source-verified validation. This run does not establish
independent Sirenia interoperability or certify a fresh native build. No
production code was changed during the initial planning review.

## Implementation record (2026-12-11)

- `ExperimentDatabase.archive_and_replace_channel()` copies the complete old row
  to a tombstoned archive ID and updates the active row, allocator and count in
  one savepoint. Scalar replacement publishes both snapshots before switching
  readers. Compaction now reclaims those archives through its existing rules.
- Complete snapshot hashes drive per-member save state, including asynchronous
  saves awaiting a later durable flush. Direct SQL/schema changes are included.
  This deliberately retains SQLite snapshot/hash cost; it eliminates redundant
  container writes without relying on connection-local counters.
- Untagged historical recordings receive identity on their first changed metadata
  publication. Native header access supports identity rollback on reported
  failure. No-op writable opens remain byte-preserving in regression fixtures.
- Append and final-marker checkpoints restore logical lengths, index headers and
  CRC state on reported failure. The native shrink operation retains allocated
  blocks. Unrecoverable append rollback disables publication and retains evidence.
- The test runner stages checkout Python, tests and an explicit native pair,
  bypasses pre-existing editable hooks, and checks source/native provenance.
  CI runs the full suite against rebuilt regular and editable installations on
  Windows/Linux and Python 3.10/3.12. Independent probes can be required with
  `--require-sirenia-probe` rather than silently skipped.
- `tests/fixtures/sirenia-segmented.zip` pins independent historical/current
  segmented inputs, with sample expectations, file hashes and UUIDs in its JSON
  manifest. The exact producer commit of this pre-existing corpus was not recorded;
  the manifest states that limitation. Current/historical executable reader checks
  provide separate interoperability evidence for newly written files.

New failure, identity, archive, no-op-save and compaction checks are in
`tests/test_port_contract.py`; independent fixture checks are in
`tests/test_sirenia_fixtures.py`. The byte-for-byte scalar/batch checks remain.
Build both native libraries before using the updated bindings. No new video/FSCV
writer, live segmented writer, downgrade exporter, or experimental-format support
was added. The tested commands and final results are recorded in
`docs/PVFS_PORT_VALIDATION.md`.
