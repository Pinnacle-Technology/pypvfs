# Using `pypvfs` (`pvfs_tools`)

This guide describes how to use the **pypvfs** distribution’s Python package **`pvfs_tools`**. It is aligned with the behaviour covered by the unit tests in [`tests/test_pvfs.py`](../tests/test_pvfs.py). For exact expectations (fixtures, assertions, cleanup), treat that file as the source of truth.

**This file lives only in the Git repository**; it is not shipped inside the PyPI wheel. After `pip install pypvfs`, open this document on [GitHub](https://github.com/Pinnacle-Technology-Inc/pypvfs/blob/main/docs/USAGE.md) or clone the repo.

**Note:** pvfs is a generically useful virtual file system.  This layer is available through pvfs_tools/Core/pvfs.cpp, the compiled libraries and python wrappers.  Separate from this is the explicit form used for Pinnacle Technology data acquisition.  This implements a structured data and metadata storage approach within the virtual files system.  It is available via indexed_data_file.py, pvfs_data_file.py, video_data_file.py and the database handlers found in pvfs_tools/Database.  Install  with pip install pypvfs[examples] and consult the examples under pvfs_tools/examples as a quick start.

**Note:** a companion Python project that uses this library to stream and store data from Pinnacle devices can be found at https://github.com/Pinnacle-Technology-Inc/Morelia.
---

## Install and optional pieces

```bash
pip install pypvfs
```

| Goal | Command |
|------|---------|
| WebM / VP8 export (`WebMWriter`, video example) | `pip install "pypvfs[video]"` |
| Tk examples that need **both** EDF + video stacks | `pip install "pypvfs[examples]"` |
| Run the **test suite** (same file as below) | `pip install "pypvfs[test]"` |

The tests import **PyAV** (`av`) at module level and skip entirely if it is missing—install **`[test]`** (or **`[video]`** / **`[examples]`**) before running `pytest`.

---

## Package layout

| Area | Role |
|------|------|
| **`pvfs_tools.Core.pvfs_binding`** | Low-level **`PvfsFile`**, **`PvfsFileHandle`**, **`HighTime`**, **`StringVector`** — thin `ctypes` layer over the native PVFS libraries. |
| **`pvfs_tools.Core.pvfs_data_file`** | **`PvfsDataFile`** — higher-level create/open/close, experiment DB integration, **`IndexedDataFile`** channels. |
| **`pvfs_tools.Core.indexed_data_file`** | **`IndexedDataFile`** — read/write time-series blocks inside a PVFS (`.index` / `.idat` pairs). |
| **`pvfs_tools.Core.video_data_file`** | **`VideoDataFile`** — VP8-style video payloads inside a PVFS (used with optional PyAV for export). |
| **`pvfs_tools.Core.webm_helpers`** | **`WebMWriter`** — mux WebM (requires **`[video]`**). |
| **`pvfs_tools.Database.database`** | **`ExperimentDatabase`** — SQLite experiment metadata (SQLAlchemy); lines up with `experiment.db3` inside a PVFS. |
| **`pvfs_tools.Database.models`** | **`ExperimentInformation`**, **`ChannelInformation`**, **`Annotation`**, etc. |
| **`pvfs_tools.Database.exceptions`** | **`TableError`**, **`DatabaseError`**, … |

Runnable examples ship in **`pvfs_tools.examples`** after install; see the top-level **README** for `pypvfs-examples` and `python -m pvfs_tools.examples.…`.

---

## PVFS concepts (minimal)

A **`.pvfs` file** is a container of **named files** (channels). Typical names you will see (see `test_pvfs_get_channel_list`):

- `experiment.db3`, `experiment_backup.db3`
- Indexed EEG-style channels: base name + **`.index`** / **`.idat`** (e.g. `EEG10.index`, `EEG10.idat`)

**`PvfsFile.get_channel_list()`** and **`get_file_list()`** return string collections (iterable; tests use `len(...)`, `set(...)`, and `in` checks).

## Sirenia compatibility and channel lifecycle

Recordings created by `PvfsDataFile` use ordinary `PVFS` 3.1.1 containers and
Sirenia's existing indexed/video payload formats. They carry a file UUID in the
24 bytes at header offset 1000 (`PVFSUUID` followed by RFC 4122 bytes). Opening a
historical recording does not assign a UUID or add lifecycle columns. The earlier
`pvfs.file_uuid` member is also understood. `file_uuid` returns a `uuid.UUID` or
`None`; a byte copy retains identity. Experimental `PVFC`/`PVF2` formats are rejected.

The recording writer targets the current Sirenia layout; there is no legacy
output switch. On the first metadata publication after editing an untagged
historical recording, it adds a header UUID. An existing header/member UUID is
retained. Merely opening, flushing, and closing a writable recording does not
upgrade it. UUID publication failures restore the prior identity where possible;
unsaved ordinary edits remain available for retry. No external rule or analysis
files are rewritten. The generic low-level `PvfsFile` API remains a container API.

Use numeric database channel IDs for persistent references. These are zero-based;
Sirenia's application handles are one-based. A display name or an internal storage
stem is not a channel ID. Names remain convenient for unambiguous lookup.

```python
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile
from pvfs_tools.Core.pvfs_binding import HighTime

recording = PvfsDataFile()
if not recording.open("recording.pvfs"):
    raise RuntimeError(recording.last_error)
try:
    for info in recording.get_channels():
        print(info.id, info.name, info.filename, recording.file_uuid)

    info = recording.get_channel_info_by_id(0)
    channel = recording.open_channel_by_id(info.id)
    # Soft deletion validates the storage selected before the operation.
    recording.delete_channel(info.id, expected_storage={info.id: info.filename})
    deleted = recording.get_channel_info_by_id(info.id, include_deleted=True)
    assert deleted.is_deleted
finally:
    if not recording.close():
        raise RuntimeError("Recording could not be saved")
```

`get_channels()`, `get_channel_names()` and the information lookups exclude
deleted channels unless `include_deleted=True`. `get_channels()` follows numeric
ID order; `get_channel_names()` retains alphabetical ordering. A missing or NULL
`is_deleted` value is active; integer 1 is deleted; invalid encodings fail validation.
Opening a deleted ID raises an error. Duplicate names require ID-based lookup.

`delete_channels([id1, id2], expected_storage={id1: stem1, id2: stem2})` publishes
a batch together. Deletion preserves physical rows, IDs, names, payloads and
annotations. It does not shrink the file or cascade through analysis dependencies.
Older Sirenia can still display these channels. Older writers that delete and
reinsert rows can clear their deletion flags. New channels receive fresh IDs;
deleted names remain reserved. The persisted count includes deleted rows.

`replace_channel(id, start_time, values, expected_storage=stem)` stages scalar
samples in new members and publishes their mapping at the same ID. It preserves
the label, file identity and unknown metadata. It currently supports local indexed
channels in self-contained recordings. Each successful replacement copies the
old catalog row to a new, soft-deleted archive ID, with a unique
`name [overwritten ID]` label. All original catalog columns are preserved in the
archive. The active row keeps its ID and SQLite rowid; the count and allocator
include archives. Previous members remain allocated until compaction.
Retained channel objects cannot write after deletion or replacement. Callers must
serialize concurrent operations on a recording, as for the underlying PVFS API.

SQLite snapshots preserve the complete schema, including extension tables,
indexes, triggers and views. Lifecycle publication restores the old working
database and both stored snapshots after a recoverable error. It is not atomic
against power loss. If restoration also fails, writes are disabled and
`recovery_directory` identifies retained copies for recovery; the exception includes
that path. Ordinary `flush()`/`close()` retain their existing retry behavior.

Metadata saves compare complete SQLite snapshot hashes, including direct SQL and
schema changes. An unchanged flush does not rewrite either embedded database.
A later synchronous flush still commits members last saved asynchronously.
Changed samples/indexes are flushed independently of metadata. Snapshotting and
hashing still take time proportional to database size, even on a no-op save.

Indexed appends pack one float32 payload per existing timestamp block. A bounded
checkpoint retains the prior member lengths and 1000-byte index header. A reported
conversion/write failure restores those logical lengths, header and CRC state;
`append_block()` returns `-1` after successful recovery, and the caller may retry.
Allocated blocks are retained for reuse. If rollback fails, the channel refuses
further appends and flushes, and `channel.recovery_directory` points to the retained
header/checkpoint evidence. This is recovery from reported errors, not a power-loss
transaction. Callers must still serialize operations on the recording.

Segmented masters route indexed and video reads by channel ID and member time
ranges, checking optional `header_file_uuid`/`file_uuid` identities. The master
controls soft-deletion visibility; individually opened members retain their own
catalogs. External and segment payloads are opened read-only. Live acquisition,
rollover and replacement across containers are not exposed. Missing members,
identity mismatches and unsupported payload layouts cause an explicit open
failure, available through `last_error`.

`PvfsFile.delete_file()` remains a low-level member deletion API; do not use it
to implement recording-channel deletion. Use the compact-copy example below to
physically remove soft-deleted channel storage.

### Physically remove soft-deleted channels

Close the recording in Sirenia and any other application before compacting it.
To retain the original, supply a new output path:

```powershell
python -m pvfs_tools.examples.pvfs_compact_cli --input recording.pvfs --output compact.pvfs
```

Omitting `--output` replaces the input with the verified compacted recording:

```powershell
python -m pvfs_tools.examples.pvfs_compact_cli --input recording.pvfs
python -m pvfs_tools.examples.pvfs_compact_cli --help
```

From a checkout, the same command can run the source script directly:
`python examples/pvfs_compact_cli.py --input recording.pvfs --output compact.pvfs`.
Reinstall the package to refresh the bundled examples used with `python -m`.
No native source changes are required for this example.

The input argument (`-i`/`--input`) is required. Output (`-o`/`--output`) is optional.
A distinct existing output is never overwritten. A legacy catalog without the
`is_deleted` column produces a warning and leaves the input untouched. A catalog
without deleted channels also does nothing. Neither case creates an output file.

The copy omits each deleted channel's indexed/video member pair and removes its
catalog row, channel parameters, annotations and annotation parameters. Surviving
channels receive dense IDs (indexed channels before video), and supported local
metadata references are translated. The result receives a new recording UUID and
a fresh channel allocator, matching Sirenia's ordinary compact-copy format.
References saved outside this recording still refer to its previous identity.
Retained payloads are copied byte for byte, without re-encoding. Archived payloads
from current replacements can be reclaimed. Detached indexed payloads from
earlier replacements are retained because they have no delete flag.

This example supports self-contained recordings with basic channel/annotation,
device, recording and scoring metadata. It rejects segmented masters, external
payloads, populated complex analysis stores, unclassified storage and custom
database views/triggers. Those need Sirenia's format-specific compact-copy
handlers. Unknown auxiliary tables may use Sirenia's `pvfs_compaction_columns`
contract: every populated column must be declared as `value` or `channel_id`.
Declarations cannot override known built-in formats or express derived-channel
dependencies or embedded references. Unsupported input fails before publication.

Power/coherence bindings in `power_channel_references` are supported. Compaction
removes local outputs whose inputs were retired, including downstream outputs,
and translates surviving local input/output IDs. Inputs scoped to another file
retain their original IDs and UUID. Unambiguous legacy power definitions are also
supported. Sirenia's exact `power_reference_delete` cleanup trigger is retained;
a different trigger body with the same name is rejected.

Overwritten spectrograms are supported: the tombstoned member pair is omitted,
and the active replacement's packed samples, storage name and display metadata
are preserved. Analysis-comment v1 / dataflow-graph v6 recipes are translated,
including nested spectrogram, window, line-length and channel-type operations.
Local source IDs, one-based handles, descriptor identities, recording paths and
UUIDs are updated for the final output. Explicit references to another recording
are preserved. Derived channels whose local inputs were removed are also removed,
including dependencies spanning graph recipes and power bindings. Older CWT
exports containing only the known packed-frame display metadata are retained
without inventing source references.

For supported saved analysis canvases, the copy retains the newest revision per
domain, remaps surviving references and prunes deleted branches. Retired Channel
Node Editor artifacts are omitted, matching Sirenia. Unsupported graph versions,
function parameters, ambiguous legacy source identities and other complex
analysis stores are refused before publication. Legacy recipe bindings without a
recording UUID/path require a matching absolute source filename and descriptor
identity; a basename alone is insufficient.

The tool writes beside the destination, verifies member hashes and both database
copies, and reopens the result before publishing it. In-place publication uses
`os.replace`; failures before replacement leave the original intact. Enough free
space for a second recording is required. The source is locked against cooperating
PVFS writers during copying, but on Windows that lock must be released immediately
before replacement, so the recording must remain offline throughout the operation.
This is not a guarantee against every filesystem or power-loss failure.

Exit status is 0 for success or a safe skip, 1 for failure, and 2 for argument errors.

### Compatibility validation

Run `pytest` and the native wrapper contract on Windows and Linux. Lifecycle
coverage is in `tests/test_sirenia_lifecycle.py`. Set `SIRENIA_PVFS_READER_PROBE`
to an independent Sirenia reader executable to enable its cross-reader test.
The probe accepts `recording_path one_based_handle start_seconds expected_value`.
`SIRENIA_PVFS_READER_BIN` optionally prepends dependency directories to its PATH.
Use matching binaries and support libraries for each reader revision.

Historical Sirenia readers have known end-of-recording query limitations. The
interoperability test uses interior sample windows; it does not claim to repair
those reader defects. Python writes periodic sequence boundaries with the correct
sample interval and retains existing index headers when reading historical files.

---

## `PvfsFile` — open, create, lock, read/write, extract

### Open an existing PVFS

```python
from pvfs_tools.Core.pvfs_binding import PvfsFile

vfs = PvfsFile.open("/path/to/recording.pvfs", read_only=True)
try:
    names = list(vfs.get_channel_list())
    files = list(vfs.get_file_list())
finally:
    vfs.close()
```

Always **`close()`** when finished (tests also use `gc.collect()` and short sleeps on Windows so the OS releases file handles before deleting temp `.pvfs` files).

The default `read_only=False` requests a writable handle and fails if another
writer holds the recording. Use `read_only=True` for analysis or extraction,
including while Sirenia is recording. A writable open never falls back to a
reader. Readers see flushed data; this is not a transactionally consistent
snapshot of an actively changing recording.

### Create a new empty PVFS

```python
vfs = PvfsFile.create("/path/to/new.pvfs")  # optional block_size=... (see docstring in code)
assert vfs.is_open
vfs.close()
```

### VFS-wide lock

Many multi-step operations expect the VFS to be **locked** during writes (see `blank_pvfs_with_experiment_db`, `test_pvfs_single_file_write_extract`, `test_pvfs_database_extract_and_write`):

```python
vfs.lock()
try:
    # ... open handles, write, flush, close handles ...
    pass
finally:
    vfs.unlock()
```

### Read a member file by name

```python
vfs.lock()
try:
    h = vfs.open_file("experiment.db3")
    info = h.get_file_info()
    size = int(info.size)
    raw = h.read(size) if size > 0 else b""
    h.close()
finally:
    vfs.unlock()
```

`get_file_info()` exposes **`startBlock`**, **`size`**, and a fixed **`filename`** buffer (tests decode with `bytes(info.filename).decode("utf-8", errors="ignore").rstrip("\x00")`).

### Create a new member file and write (`fcreate` / `write` / `flush` / `close`)

Pattern from **`test_pvfs_single_file_write_extract`** and **`test_pvfs_database_extract_and_write`**:

```python
data: bytes = b"..."
CHUNK = 1024  # tests match 1 KiB chunks when mirroring PVFS_add behaviour

vfs.lock()
try:
    dst = vfs.fcreate("experiment.db3")
    offset = 0
    while offset < len(data):
        chunk = data[offset : offset + CHUNK]
        n = dst.write(chunk, len(chunk))
        assert n == len(chunk)
        dst.flush()
        offset += n
    dst.close()
finally:
    vfs.unlock()
```

`PvfsFileHandle.write` takes **`(buffer, length)`**; buffers are typically **`bytes`** (tests also use `ctypes` buffers for bulk copies in fixtures).

### Extract a member file to disk

```python
rc = vfs.extract("experiment.db3", "/tmp/out.db3")
assert rc == 0
```

On failure the binding may raise **`RuntimeError`** instead of returning a negative code—see **`PvfsFile.extract`** in `pvfs_binding.py`.

`extract()` takes the PVFS lock internally and checks both reads and writes.
Call it outside an existing `vfs.lock()` section, since the native lock is not
recursive. A failed extraction may leave a partial output file.

### Replace a member from a disk file

```python
vfs.overwrite("experiment.db3", "/tmp/snapshot.db3")
```

`overwrite()` stages the replacement before updating the directory entry and
creates the member if it does not exist. Close any handles to that member first.
It locks internally; use `lock=False` only when already holding the VFS lock.
It raises `RuntimeError` on failure. The final directory update is not atomic
against power loss. To force OS buffers to storage, open the resulting member
and call `handle.flush(commit=True)`; ordinary `flush()` only writes buffers.

The low-level `PvfsIndexHeaderWrapper.startTime` and `.endTime` fields are nested
`PvfsHighTimeWrapper` values with `.seconds` and `.subseconds`, matching the
native 56-byte wrapper. The wrapper uses a ten-second timestamp interval when
writing headers; use `IndexedDataFile` for configurable timestamp intervals.

---

## `HighTime` — timestamps inside PVFS

Used everywhere indexed data and the DB care about sub-second time.

```python
from pvfs_tools.Core.pvfs_binding import HighTime

ht = HighTime(1609459200, 0.5)           # int seconds + float subseconds
assert ht.seconds == 1609459200
assert ht.subseconds == 0.5

ht2 = HighTime.from_seconds(time.time())  # float wall time → HighTime
span = ht2.to_seconds()
```

Tests use **`+`** on **`HighTime`** and floats for windows (e.g. `segment_stop = start_time + 2` in **`test_indexed_data_file`**).

---

## `IndexedDataFile` — read (and append when creating)

### Open on an existing **`PvfsFile`** by **base name**

The constructor takes the **stem** used in the PVFS (without forcing you to pass `.index`). Tests use the **`EEG10`** channel like this:

```python
from pvfs_tools.Core.indexed_data_file import IndexedDataFile

idx = IndexedDataFile(vfs, "EEG10")
try:
    header = idx._header
    assert header.data_rate > 0

    t0 = idx.get_start_time()
    t1 = idx.get_end_time()
    assert t0.to_seconds() < t1.to_seconds()
    assert idx.get_channel_name() == "EEG10"

    timestamps, values = idx.get_data(t0, t0 + 2.0)  # HighTime window
    assert len(timestamps) == len(values)
finally:
    idx.close()
```

### Creating channels via **`PvfsDataFile`** (recommended)

When **authoring** PVFS content, tests use **`PvfsDataFile.create`**, **`create_channel`**, **`append_block`**, and **`close()`** so `experiment.db3` and index/idat pairs stay consistent (**`test_pvfs_create_file`**).

Important detail from that test: the **on-disk base name** is **`channel_name + str(channel_id)`** (first channel `EEG0` → files `EEG00.*`; second `EEG1` → `EEG11.*` because `id == 1`). Pass that stem to **`IndexedDataFile(vfs, "EEG00", channel_name="EEG0")`** when opening raw **`PvfsFile`** instances.

---

## `PvfsDataFile` — high-level create / channels / flush

```python
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile
from pvfs_tools.Core.pvfs_binding import HighTime
import math, time

pvfs_path = "/tmp/demo.pvfs"
pdf = PvfsDataFile()
assert pdf.create(pvfs_path)

sample_rate = 400.0
start_time = HighTime.from_seconds(time.time())
idf = pdf.create_channel("EEG0", data_rate=sample_rate, unit="uV")
idf._delta_time = HighTime(0, 1.0 / sample_rate)

t = [i / sample_rate for i in range(1000)]
values = [50.0 * math.sin(2 * math.pi * 10 * ti) for ti in t]
assert idf.append_block(start_time, values) == 0

pdf.close()
```

`create()` builds a temporary SQLite DB next to the PVFS, writes **`experiment.db3`** / backup into the container, and keeps schema aligned with real recordings. Always call **`close()`** so buffers flush into the PVFS (tests wait, then reopen with **`PvfsFile.open`** to verify).

Use `PvfsDataFile(path, read_only=True)` for reading. Its flush and close paths
do not save metadata back to the recording. Writable database saves replace
primary and backup from the same staged snapshot under the PVFS lock, stopping
before the backup if the primary replacement or commit fails. Synchronous saves
commit once per completed entry. `flush()` raises on save failure; `close()`
returns `False` and retains the working database for a retry.

---

## `ExperimentDatabase` — metadata after extract (or standalone file)

Typical test pattern: **extract** `experiment.db3`, then open the file path:

```python
from pvfs_tools.Database.database import ExperimentDatabase
from pvfs_tools.Database.exceptions import TableError

db = ExperimentDatabase("/tmp/extracted.db3")
try:
    info = db.get_information()
    names = db.get_channel_names()
    ch = db.get_channel_info("CH C")          # may skip if name missing
    annos = db.get_channel_annotations(ch.id)
    all_ann = db.get_all_annotations()
finally:
    db.close()
```

To **bootstrap an empty** DB file on disk (before embedding it into a PVFS), tests construct **`ExperimentDatabase(filename=..., in_memory=False)`**, call **`create(path)`**, **`close()`**, then read raw bytes and **`fcreate`/`write`** in chunks—see **`blank_pvfs_with_experiment_db`** and **`test_pvfs_create_database`**.

---

## Video / WebM (optional **`av`**)

- **`VideoDataFile`** — read VP8-style tracks stored in PVFS (see `video_data_file.py`; tests focus on indexed EEG + DB).
- **`WebMWriter`** — requires **`pip install "pypvfs[video]"`**; see **`webm_helpers.py`** and **`pvfs_tools.examples.pvfs_to_video_converter`**.

---

## Examples and discovery

After install:

```bash
pypvfs-examples --list
python -m pvfs_tools.examples.pvfs_create_cli --help
```

The same scripts exist under **`examples/`** in the repository.

---

## Running the unit tests (ground truth)

From a clone of the repository:

```bash
pip install -e ".[test]"
pytest -q tests/test_pvfs.py
```

The suite uses bundled fixtures under **`tests/`** (for example **`sine.pvfs`**, **`test.db3`**). It documents:

- channel / file listing,
- extract + SQLite verification,
- **`fcreate` / write / extract** round-trips,
- full **`PvfsDataFile`** synthetic build with two indexed channels,
- **`ExperimentDatabase`** queries,
- **`IndexedDataFile.get_data`** windows,
- **`HighTime`** and **`PvfsFile` lock/unlock** behaviour.

If behaviour and this guide disagree, **trust the tests** (or update the tests and then this file).

---

## Related repository docs

- **[RELEASE.md](RELEASE.md)** — tagging and PyPI publish workflow for maintainers.
