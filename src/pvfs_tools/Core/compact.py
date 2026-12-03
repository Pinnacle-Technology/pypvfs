"""Offline compact-copy support for self-contained PVFS recordings.

Metadata contracts follow Sirenia's CompactChannelPlan, including power bindings
and audited spectrogram recipes. Other complex analysis stores are refused.
"""

from contextlib import closing
from dataclasses import dataclass
import hashlib
import os
import re
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import uuid

from .pvfs_binding import PvfsFile
from . import _compact_recipes as recipes


CHANNELS = "experiment_channel_information_table"
INFORMATION = "experiment_information_table"
ANNOTATIONS = "experiment_annotation_table"
DATABASES = ("experiment.db3", "experiment_backup.db3")
CHUNK_SIZE = 1024 * 1024
# DataStream::StreamType values whose storage is an ordinary indexed pair.
INDEXED_TYPES = {1, 2, 3, 6, 7, 8, 9, 10, 11, *range(15, 35), 36, 37}
VIDEO_TYPE = 12
POWER_TYPES = {7, 11}
POWER_DELETE_TRIGGER = (
    "CREATE TRIGGER power_reference_delete AFTER DELETE ON power_analysis_table "
    "BEGIN DELETE FROM power_channel_references WHERE band_id=OLD.id; END"
)

# Only columns with audited reference semantics may survive renumbering.
CONTRACTS = {
    INFORMATION: "experiment_id animal_id researcher start_time_seconds start_time_sub_seconds end_time_seconds end_time_sub_seconds timezone is_dst comments num_channels project",
    CHANNELS: "id name type filename comments unit data_rate data_rate_float start_time_seconds start_time_sub_seconds end_time_seconds end_time_sub_seconds device_name pvfs_filename low_range high_range is_deleted",
    "pvfs_channel_sequence": "singleton last_channel_id",
    "experiment_channel_parameters_table": "channel_id name type value",
    ANNOTATIONS: "unique_id channel_id start_time_seconds start_time_sub_seconds end_time_seconds end_time_sub_seconds comment creator type last_edited uuid",
    "annotation_parameters_table": "uuid name type value",
    "annotation_types": "type red green blue alpha",
    "device_preferences_table": "ProductNumber SerialNumber name type value",
    "object_properties_table": "object_uuid name type value",
    "object_events_table": "object_uuid event_type timestamp",
    "variants_table": "name type value",
    "experiment_extra_parameters_table": "name type value",
    "group_housing_zones_table": "ZoneName TopLeftX TopLeftY BottomRightX BottomRightY",
    "sleep_scoring_session_table": "user_id epoch_length session_number data_file_name experiment_id animal_id",
    "sleep_scoring_parameters_table": "name type value",
    "sleep_scores_table": "session_number start_time_seconds start_time_sub_seconds end_time_seconds end_time_sub_seconds score uid",
    "scores_values_table": "session_number score score_name color flags",
    "seizure_labels_table": "name",
    "seizure_search_parameters_table": "uuid name type value",
    "ni_experiment_parameters_table": "uuid name type value",
    "pvfs_compaction_columns": "table_name column_name role",
    "sqlite_sequence": "name seq",
    "power_analysis_table": "id name base_channel_name low_freq high_freq",
    "power_channel_references": "band_id source_file source_id second_id output_id source_uuid",
    "analysis_canvas_revisions": "revision_id domain created_utc writer_app sirenia_version schema_version reason parent_revision_id node_count edge_count content_hash canvas_json pinned",
    "experiment_artifacts": "key mime data created_utc updated_utc",
}
# Declarations cannot override known formats with embedded IDs/dependencies.
RESERVED = {
    "experiment_artifacts",
    "experiment_channel_analysis_values_table", "experiment_analysis_lists_table",
    "experiment_feature_waveforms", "experiment_feature_values", "view_table",
    "classifier_detection_rows", "classifier_annotation_rows", "classifier_annotation_links",
    "voltammogram_reference_rows", "stimulus_runs", "stimulus_trial_events",
    "seizure_properties_table", "experiment_file_time_segment_table",
    "pvfs_compacted_channels", "sweep_data", "runs_table", "frame_parameters_table",
    "waveform_parameters_table", "stim_parameters_table", "data_collection_parameters_table",
}


class CompactionError(RuntimeError):
    """The recording cannot be safely compacted by this implementation."""


@dataclass
class CompactionResult:
    output: Path | None
    removed_channels: int = 0
    removed_members: int = 0
    original_bytes: int = 0
    compacted_bytes: int = 0
    skipped: str | None = None


def _ident(name):
    return '"' + name.replace('"', '""') + '"'


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({_ident(table)})")}


def _file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(CHUNK_SIZE), b""):
            digest.update(block)
    return digest.digest()


def _member_hash(source, name, destination=None):
    """Copy/hash in bounded chunks, checking every read and write."""
    digest = hashlib.sha256()
    with closing(source.fopen(name)) as reader:
        writer = destination.fcreate(name) if destination else None
        try:
            remaining = reader.get_file_info().size
            while remaining:
                block = reader.read(min(remaining, CHUNK_SIZE))
                if not block:
                    raise CompactionError(f"Truncated member: {name}")
                digest.update(block)
                if writer and writer.write(block, len(block)) != len(block):
                    raise CompactionError(f"Short write: {name}")
                remaining -= len(block)
            if writer:
                writer.flush(commit=True)
        finally:
            if writer:
                writer.close()
    return digest.digest()


def _catalog(db):
    rows = list(db.execute(f"SELECT * FROM {CHANNELS} ORDER BY id"))
    counts = list(db.execute(f"SELECT num_channels FROM {INFORMATION}"))
    if len(counts) != 1 or type(counts[0][0]) is not int or counts[0][0] != len(rows):
        raise CompactionError("Channel count does not match the catalog")
    names = set()
    for index, row in enumerate(rows):
        if type(row['id']) is not int or row['id'] != index:
            raise CompactionError("Channel IDs must be dense integers starting at zero")
        if row['is_deleted'] is not None and (type(row['is_deleted']) is not int or row['is_deleted'] not in (0, 1)):
            raise CompactionError("Invalid soft-delete flag")
        stem = row['filename']
        if (not isinstance(stem, str) or not stem or '\x00' in stem
                or '/' in stem or '\\' in stem or stem in names):
            raise CompactionError("Missing, invalid or shared channel storage")
        if row['pvfs_filename']:
            raise CompactionError("External channel payloads require a multi-file compactor")
        names.add(stem)
    return rows


def _metadata_contracts(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    def tokens(sql):
        return re.findall(r'\w+|[^\w\s]', (sql or '').strip().rstrip(';').casefold())
    for kind, name, table, sql in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE type IN ('trigger','view')"):
        if (kind == 'trigger' and name == 'power_reference_delete'
                and table == 'power_analysis_table' and tokens(sql) == tokens(POWER_DELETE_TRIGGER)):
            continue
        raise CompactionError(f"Custom database triggers/views require a dedicated handler: {name}")
    refs = {ANNOTATIONS: ['channel_id'], "experiment_channel_parameters_table": ['channel_id']}
    declared = {}
    if "pvfs_compaction_columns" in tables:
        for table, column, role in db.execute("SELECT table_name,column_name,role FROM pvfs_compaction_columns"):
            if (table not in tables or table.lower() in {t.lower() for t in CONTRACTS | dict.fromkeys(RESERVED)}
                    or table.lower().startswith(('fscv_', 'classifier_', 'experiment_analysis_'))
                    or column not in _columns(db, table) or role not in ('value', 'channel_id')
                    or column in declared.get(table, set())):
                raise CompactionError(f"Invalid compaction declaration: {table}.{column}")
            declared.setdefault(table, set()).add(column)
            if role == 'channel_id':
                refs.setdefault(table, []).append(column)
    unsupported = []
    for table in tables:
        if not db.execute(f"SELECT 1 FROM {_ident(table)} LIMIT 1").fetchone():
            continue
        if table not in CONTRACTS and table not in declared:
            unsupported.append(table)
            continue
        known = set(CONTRACTS.get(table, '').split()) | declared.get(table, set())
        for column in _columns(db, table) - known:
            if db.execute(f"SELECT 1 FROM {_ident(table)} WHERE {_ident(column)} IS NOT NULL LIMIT 1").fetchone():
                unsupported.append(f"{table}.{column}")
    if unsupported:
        raise CompactionError("Unsupported populated metadata (use Sirenia's compact-copy tool): " + ', '.join(sorted(unsupported)))
    return {t: columns for t, columns in refs.items() if t in tables}


def _power_dependencies(db, rows):
    """Resolve typed power/coherence references and unambiguous legacy bands."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    catalog = {row['id']: row for row in rows}
    inputs, bands = {}, {}
    definitions = {}
    if 'power_analysis_table' in tables:
        required = {'id', 'name', 'base_channel_name'}
        if not required <= _columns(db, 'power_analysis_table'):
            raise CompactionError("Incomplete power definitions")
        for row in db.execute('SELECT * FROM power_analysis_table'):
            if not isinstance(row['id'], str) or not row['id'] or row['id'] in definitions:
                raise CompactionError("Invalid or duplicate power band identity")
            definitions[row['id']] = row
    if 'power_channel_references' in tables:
        required = {'band_id', 'source_file', 'source_id', 'second_id', 'output_id'}
        if 'power_analysis_table' not in tables or not required <= _columns(db, 'power_channel_references'):
            raise CompactionError("Incomplete power reference schema")
        for ref in db.execute('SELECT * FROM power_channel_references'):
            output, band, scope = ref['output_id'], ref['band_id'], ref['source_file']
            if (type(output) is not int or output not in catalog or catalog[output]['type'] not in POWER_TYPES
                    or band not in definitions or output in inputs or band in bands.values()
                    or not isinstance(scope, str)):
                raise CompactionError("Invalid or ambiguous power band association")
            identity = ref['source_uuid'] if 'source_uuid' in ref.keys() else None
            if identity is not None:
                try:
                    valid_identity = bool(scope) and uuid.UUID(identity).int != 0
                except (ValueError, TypeError, AttributeError):
                    valid_identity = False
                if not valid_identity:
                    raise CompactionError("Power reference has inconsistent recording identity")
            first, second = ref['source_id'], ref['second_id']
            if type(first) is not int or first < 0 or type(second) is not int or second < -1:
                raise CompactionError("Invalid power input ID")
            inputs[output] = set()
            bands[output] = band
            if not scope:  # External IDs belong to another recording; preserve them.
                if first not in catalog or (second != -1 and second not in catalog):
                    raise CompactionError("Power band references an unknown local input")
                inputs[output].add(first)
                if second != -1:
                    inputs[output].add(second)
    for band, definition in definitions.items():
        if band in bands.values():
            continue
        base, name = definition['base_channel_name'], definition['name']
        if not isinstance(base, str) or not isinstance(name, str):
            raise CompactionError("Invalid legacy power definition")
        active = [row for row in rows if row['is_deleted'] != 1]
        owners = [row for row in active if row['filename'] == base or row['name'] == base]
        outputs = [row for row in active if row['filename'] == base + '_' + name and row['type'] in POWER_TYPES]
        if (len(owners) != 1 or len(outputs) != 1 or '(Coh)' in outputs[0]['name']
                or outputs[0]['id'] in inputs):
            raise CompactionError(f"Cannot resolve unambiguous legacy power band: {base}_{name}")
        output = outputs[0]['id']
        inputs[output] = {owners[0]['id']}
        bands[output] = band
    return inputs, bands


def _channel_dependencies(db, rows, remapper):
    inputs, bands = _power_dependencies(db, rows)
    comments = {}
    removed = {row['id'] for row in rows if row['is_deleted'] == 1}
    for row in rows:
        if row['id'] in removed:
            continue
        value = (row['comments'] or '') if 'comments' in row.keys() else ''
        recipe, _, _ = recipes.formation(value)
        if recipe:
            _, dependencies = remapper.recipe(value)
            inputs.setdefault(row['id'], set()).update(dependencies)
            comments[row['id']] = value
        elif ((row['type'] == 37 and not recipes.legacy_spectrogram(value))
              or row['type'] == 27
              or any(marker in value for marker in ('formationJson', 'analysisGraphJson', 'ANALYSIS_JSON:', 'pvfsRecordedSource'))
              or (row['type'] in POWER_TYPES and row['id'] not in inputs)):
            raise CompactionError(f"Derived channel requires a supported source recipe: {row['name']}")
    while True:
        dependent = {output for output, sources in inputs.items() if sources & removed}
        if dependent <= removed:
            break
        removed.update(dependent)
    return removed, bands, comments


def _translate(db, table, column, mapping, condition='1'):
    if not db.execute(f"SELECT 1 FROM {_ident(table)} LIMIT 1").fetchone():
        return
    if column not in _columns(db, table):
        raise CompactionError(f"Missing channel reference: {table}.{column}")
    target, field = _ident(table), _ident(column)
    for (value,) in db.execute(f"SELECT DISTINCT {field} FROM {target} WHERE {condition}"):
        if table == 'experiment_channel_parameters_table' and isinstance(value, str):
            try:
                integer = int(value)
            except ValueError:
                integer = None
            if str(integer) == value:
                value = integer
        if type(value) is not int or (value != -1 and value not in mapping):
            raise CompactionError(f"Unresolved channel reference: {table}.{column}")
    db.execute(f"DELETE FROM {target} WHERE ({condition}) AND {field} IN (SELECT old FROM compact_map WHERE new IS NULL)")
    # Disjoint IDs avoid UNIQUE collisions when placing video after indexed data.
    db.execute(f"UPDATE {target} SET {field}=CAST({field} AS INTEGER)+2147483648 WHERE ({condition}) AND CAST({field} AS INTEGER)>=0")
    db.execute(f"UPDATE {target} SET {field}=(SELECT new FROM compact_map WHERE old=CAST({target}.{field} AS INTEGER)-2147483648) WHERE ({condition}) AND CAST({field} AS INTEGER)>=2147483648")


def _rewrite_metadata(db, rows, *, source=None, source_uuid=None, destination=None, destination_uuid=None):
    refs = _metadata_contracts(db)
    remapper = recipes.RecipeRemapper(rows, source, source_uuid, destination, destination_uuid)
    try:
        removed, bands, comments = _channel_dependencies(db, rows, remapper)
    except recipes.RecipeError as error:
        raise CompactionError(str(error)) from error
    survivors = sorted((row for row in rows if row['id'] not in removed), key=lambda r: (r['type'] == VIDEO_TYPE, r['id']))
    mapping = {row['id']: None for row in rows}
    mapping.update({row['id']: index for index, row in enumerate(survivors)})
    # Validate every embedded reference before touching the metadata transaction.
    try:
        rewritten = [(remapper.recipe(value, mapping)[0], channel)
                     for channel, value in comments.items() if channel not in removed]
        canvases, artifacts = _analysis_metadata(db, remapper, mapping)
    except recipes.RecipeError as error:
        raise CompactionError(str(error)) from error
    if list(db.execute("PRAGMA foreign_key_check")):
        raise CompactionError("Source metadata contains broken foreign keys")
    with db:
        db.executemany(f"UPDATE {CHANNELS} SET comments=? WHERE id=?", rewritten)
        if canvases:
            table = 'analysis_canvas_revisions'
            db.execute(f"DELETE FROM {table} WHERE revision_id NOT IN (SELECT MAX(revision_id) FROM {table} GROUP BY domain)")
            for revision, value in canvases:
                fields = {key: val for key, val in value.items() if key in _columns(db, table)}
                db.execute(f"UPDATE {table} SET " + ','.join(f'{_ident(key)}=?' for key in fields) + ' WHERE revision_id=?',
                           [*fields.values(), revision])
        if artifacts:
            db.executemany('DELETE FROM experiment_artifacts WHERE key=?', [(key,) for key in artifacts])
        db.execute("CREATE TEMP TABLE compact_map(old INTEGER PRIMARY KEY,new INTEGER)")
        db.executemany("INSERT INTO compact_map VALUES(?,?)", mapping.items())
        if bands:
            db.executemany("DELETE FROM power_analysis_table WHERE id=?",
                           [(band,) for output, band in bands.items() if output in removed])
        if _columns(db, 'power_channel_references'):
            _translate(db, 'power_channel_references', 'output_id', mapping)
            _translate(db, 'power_channel_references', 'source_id', mapping, "source_file=''")
            _translate(db, 'power_channel_references', 'second_id', mapping, "source_file=''")
        if ANNOTATIONS in refs and 'uuid' in _columns(db, ANNOTATIONS):
            norm = "lower(trim(uuid,'{}'))"
            retired = f"SELECT {norm} FROM {ANNOTATIONS} WHERE channel_id IN (SELECT old FROM compact_map WHERE new IS NULL)"
            if db.execute(f"SELECT 1 FROM {ANNOTATIONS} WHERE {norm} IN ({retired}) AND channel_id NOT IN (SELECT old FROM compact_map WHERE new IS NULL) LIMIT 1").fetchone():
                raise CompactionError("Deleted and surviving annotations share a UUID")
            if 'uuid' in _columns(db, 'annotation_parameters_table'):
                db.execute(f"DELETE FROM annotation_parameters_table WHERE {norm} IN ({retired})")
        elif db.execute("SELECT 1 FROM sqlite_master WHERE name='annotation_parameters_table'").fetchone() and db.execute("SELECT 1 FROM annotation_parameters_table LIMIT 1").fetchone():
            raise CompactionError("Cannot resolve annotation parameter ownership")
        for table, columns in refs.items():
            for column in columns:
                _translate(db, table, column, mapping)
        _translate(db, CHANNELS, 'id', mapping)
        db.execute(f"UPDATE {CHANNELS} SET is_deleted=0")
        db.execute(f"UPDATE {INFORMATION} SET num_channels=?", (len(survivors),))
        db.execute("CREATE TABLE IF NOT EXISTS pvfs_channel_sequence(singleton INTEGER PRIMARY KEY,last_channel_id INTEGER NOT NULL)")
        db.execute("DELETE FROM pvfs_channel_sequence")
        db.execute("INSERT INTO pvfs_channel_sequence VALUES(1,?)", (len(survivors)-1,))
        db.execute("DROP TABLE temp.compact_map")
        if list(db.execute("PRAGMA foreign_key_check")):
            raise CompactionError("Compaction would leave broken foreign keys")
    db.execute("VACUUM")  # Physically discard retired metadata as well as payloads.
    if db.execute("PRAGMA integrity_check").fetchone()[0] != 'ok':
        raise CompactionError("Invalid compacted database")
    return survivors


def _analysis_metadata(db, remapper, mapping):
    canvases, artifacts = [], []
    if (_columns(db, 'analysis_canvas_revisions')
            and db.execute('SELECT 1 FROM analysis_canvas_revisions LIMIT 1').fetchone()):
        for row in db.execute('SELECT * FROM analysis_canvas_revisions WHERE revision_id IN '
                              '(SELECT MAX(revision_id) FROM analysis_canvas_revisions GROUP BY domain)'):
            root = recipes.loads(row['canvas_json'])
            if (not isinstance(root, dict) or root.get('schema') != 'analysis_workspace_canvas'
                    or type(root.get('version')) is not int or root['version'] != 6):
                raise recipes.RecipeError('Unsupported analysis canvas revision')
            graph, _ = remapper.graph(root.get('graph'), mapping, workspace=True)
            root['graph'] = graph
            payload = recipes.dumps(root).encode('utf-8')
            canvases.append((row['revision_id'], dict(canvas_json=payload,
                content_hash=hashlib.sha256(payload).hexdigest(), schema_version=6,
                node_count=len(graph['nodes']), edge_count=len(graph['edges']), parent_revision_id=None)))
    if (_columns(db, 'experiment_artifacts')
            and db.execute('SELECT 1 FROM experiment_artifacts LIMIT 1').fetchone()):
        for (key,) in db.execute('SELECT key FROM experiment_artifacts'):
            if isinstance(key, str) and key.startswith('channel_graph/'):
                artifacts.append(key)
            elif not isinstance(key, str) or not key.startswith(('signal_analysis/', 'event_classifier/')):
                raise recipes.RecipeError(f'Unclassified recording artifact: {key}')
    return canvases, artifacts


def _inventory(source, rows, database_names, removed):
    listed = source.get_file_list()
    members = set(listed)
    if len(listed) != len(members):
        raise CompactionError("Duplicate PVFS member names")
    owned, omit = set(), set()
    for row in rows:
        if row['type'] == VIDEO_TYPE:
            suffixes = ('_index', '_frames')
        elif row['type'] in INDEXED_TYPES:
            suffixes = ('.index', '.idat')
        else:
            raise CompactionError(f"Unsupported channel storage type: {row['type']}")
        pair = {row['filename'] + suffix for suffix in suffixes}
        if not pair <= members or pair & owned:
            raise CompactionError(f"Missing or shared payload for channel {row['id']}")
        owned.update(pair)
        if row['id'] in removed:
            omit.update(pair)
    # Detached indexed pairs from prior replacements are not soft-deleted.
    for name in members - owned:
        if not name.endswith('.index') or name[:-6] + '.idat' not in members - owned:
            continue
        with closing(source.fopen(name)) as handle:
            if handle.read(4) == struct.pack('<I', 0xFF01FF01):
                owned.update((name, name[:-6] + '.idat'))
    ignored = set(database_names) | {'pvfs.file_uuid'}
    unknown = members - owned - ignored
    if unknown:
        raise CompactionError("Unclassified recording members: " + ', '.join(sorted(unknown)))
    return owned - omit, omit


def _validate_output(path, hashes, identity, survivors):
    with closing(PvfsFile.open(str(path), read_only=True)) as copied:
        if copied.file_uuid != identity or set(copied.get_file_list()) != set(hashes):
            raise CompactionError("Compacted member inventory/identity does not match")
        for name, expected in hashes.items():
            if _member_hash(copied, name) != expected:
                raise CompactionError(f"Compacted member verification failed: {name}")
    # Exercise the normal reader, including index validation and video opening.
    from .pvfs_data_file import PvfsDataFile
    reader = PvfsDataFile(read_only=True)
    try:
        if not reader.open(str(path)):
            raise CompactionError(f"Cannot reopen compacted recording: {reader.last_error}")
        actual = [(row.id, row.filename, row.type) for row in reader.get_channels()]
        expected = [(index, row['filename'], row['type']) for index, row in enumerate(survivors)]
        if actual != expected:
            raise CompactionError("Compacted channel bindings differ from the source")
    finally:
        reader.close()


def compact_recording(input_path, output_path=None):
    """Remove tombstoned channels into a verified new PVFS, optionally in place.

    The source must be offline. A writer lock excludes cooperating PVFS writers
    while copying; Windows requires releasing it immediately before replacement.
    Existing distinct outputs are never overwritten. Unsupported metadata fails
    before publication. Legacy and already-clean recordings are left untouched.
    """
    source_path = Path(input_path).expanduser().absolute()
    if source_path.is_symlink() or not source_path.is_file():
        raise CompactionError("Input must be an existing regular file, not a symbolic link")
    source_path = source_path.resolve()
    destination = Path(output_path).expanduser().absolute() if output_path is not None else source_path
    if destination.is_symlink():
        raise CompactionError("Output must not be a symbolic link")
    destination = destination.resolve()
    in_place = destination == source_path
    database_names = (*DATABASES, source_path.stem + '.db3', source_path.name + '.db3')
    with tempfile.TemporaryDirectory(prefix='pypvfs-compact-metadata-') as scratch:
        metadata_path = Path(scratch) / 'working.db3'
        with closing(PvfsFile.open(str(source_path), read_only=True)) as source:
            members = set(source.get_file_list())
            primary = next((name for name in (database_names[0], *database_names[2:], database_names[1]) if name in members), None)
            if primary is None:
                raise CompactionError("No experiment database found")
            source.extract(primary, str(metadata_path))
        original_metadata = _file_hash(metadata_path)
        with closing(sqlite3.connect(metadata_path)) as db:
            db.row_factory = sqlite3.Row
            if db.execute("PRAGMA integrity_check").fetchone()[0] != 'ok':
                raise CompactionError("Corrupt source database")
            if 'is_deleted' not in _columns(db, CHANNELS):
                return CompactionResult(None, skipped='Legacy format: no is_deleted flag; nothing was changed.')
            rows = _catalog(db)
            removed = sum(row['is_deleted'] == 1 for row in rows)
            if not removed:
                return CompactionResult(None, skipped='No soft-deleted channels; nothing was changed.')
            if not in_place and destination.exists():
                raise CompactionError("Output already exists; choose a new path")
            if not destination.parent.is_dir():
                raise CompactionError("Output directory does not exist")
            # Hold writer ownership without using writable channel handles.
            with closing(PvfsFile.open(str(source_path))) as ownership:
                with closing(PvfsFile.open(str(source_path), read_only=True)) as source:
                    if _member_hash(source, primary) != original_metadata:
                        raise CompactionError("Source metadata changed while acquiring the lock")
                    original_hash = _file_hash(source_path)
                    original_size = source_path.stat().st_size
                    with tempfile.TemporaryDirectory(prefix='.pvfs-compact-', dir=destination.parent) as staging:
                        staged = Path(staging) / 'recording.pvfs'
                        with source_path.open('rb') as header:
                            header.seek(8)
                            block_size = struct.unpack('<I', header.read(4))[0]
                        hashes = {}
                        with closing(PvfsFile.create(str(staged), block_size=block_size)) as output:
                            identity = output.initialize_file_uuid()
                            survivors = _rewrite_metadata(db, rows, source=source_path, source_uuid=source.file_uuid,
                                                          destination=destination, destination_uuid=identity)
                            removed_ids = {row['id'] for row in rows} - {row['id'] for row in survivors}
                            removed = len(removed_ids)
                            keep, omit = _inventory(source, rows, database_names, removed_ids)
                            for name in DATABASES:
                                output.overwrite(name, str(metadata_path))
                                hashes[name] = _file_hash(metadata_path)
                            for name in sorted(keep):
                                hashes[name] = _member_hash(source, name, output)
                        with staged.open('r+b') as stream:
                            os.fsync(stream.fileno())
                        _validate_output(staged, hashes, identity, survivors)
                        if _file_hash(source_path) != original_hash:
                            raise CompactionError("Source changed during compaction")
                        final_size = staged.stat().st_size
                        shutil.copymode(source_path, staged)
                        # Close all source descriptors before Windows replacement.
                        before = source_path.stat()
                        source.close()
                        ownership.close()
                        after = source_path.stat()
                        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                            raise CompactionError("Source changed before publication")
                        if in_place:
                            os.replace(staged, source_path)
                        elif os.name == 'nt':
                            os.rename(staged, destination)  # Windows refuses an existing target.
                        else:
                            os.link(staged, destination)  # Atomic, no-overwrite publication.
                        return CompactionResult(destination, removed, len(omit), original_size, final_size)
