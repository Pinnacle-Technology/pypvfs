"""Sirenia's additive identity, catalog and deletion contracts."""

import os
from pathlib import Path
import shutil
import subprocess
import uuid

import pytest
from sqlalchemy import text

from pvfs_tools.Core.pvfs_binding import PvfsFile, HighTime
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile
from pvfs_tools.Database.database import ExperimentDatabase


def member(vfs, name):
    handle = vfs.fopen(name)
    try:
        return handle.read(handle.get_file_info().size)
    finally:
        handle.close()


def recording(path, count=3, start=1000):
    data = PvfsDataFile()
    assert data.create(str(path)), data.last_error
    for i in range(count):
        channel = data.create_channel(f"signal{i}", data_rate=2)
        assert channel is not None, data.last_error
        assert channel.append_block(HighTime(start, 0.0), [10.0 + i] * 8) == 0
    data.flush()
    return data


def rows(data, sql):
    with data._database.session() as session:
        return session.execute(text(sql)).all()


def execute(data, sql):
    with data._database.session() as session:
        session.execute(text(sql))


def test_header_uuid_and_historical_member(tmp_path):
    path = tmp_path / 'new.pvfs'
    data = recording(path, 0)
    identity = data.file_uuid
    assert identity is not None
    assert data.close()
    raw = path.read_bytes()
    assert raw[:8] == b'PVFS\x03\x01\x01\x00'
    assert raw[1000:1024] == b'PVFSUUID' + identity.bytes
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(path)), reader.last_error
    assert reader.file_uuid == identity
    assert reader.close()
    assert path.read_bytes() == raw

    old_path = tmp_path / 'member.pvfs'
    old = PvfsFile.create(str(old_path))
    assert old.file_uuid is None
    handle = old.fcreate('pvfs.file_uuid')
    handle.write(identity.bytes, 16)
    handle.close()
    assert old.file_uuid == identity
    old.close()


def test_snapshot_preserves_unknown_schema_and_wal(tmp_path):
    source = ExperimentDatabase(str(tmp_path / 'working.db3'))
    with source.session() as session:
        session.execute(text('CREATE TABLE extension (id INTEGER PRIMARY KEY, value TEXT DEFAULT "kept")'))
        session.execute(text('CREATE TABLE audit (value TEXT)'))
        session.execute(text('CREATE INDEX extension_value ON extension(value)'))
        session.execute(text('CREATE VIEW extension_view AS SELECT * FROM extension'))
        session.execute(text('CREATE TRIGGER extension_insert AFTER INSERT ON extension BEGIN INSERT INTO audit VALUES(new.value); END'))
        session.execute(text('INSERT INTO extension(id) VALUES(1)'))
    with source._engine.connect() as connection:
        connection.exec_driver_sql('PRAGMA journal_mode=WAL')
    snapshot = tmp_path / 'snapshot.db3'
    assert source.save_to_file(str(snapshot))
    target = ExperimentDatabase(in_memory=True)
    assert target.load_from_file(str(snapshot))
    with target.session() as session:
        assert session.execute(text('SELECT value FROM extension_view')).scalar() == 'kept'
        session.execute(text('INSERT INTO extension(id) VALUES(2)'))
        assert session.execute(text('SELECT COUNT(*) FROM audit')).scalar() == 2
    target.close()
    source.close()
    snapshot.unlink()  # All snapshot handles must be closed on Windows.


@pytest.mark.parametrize('deleted', [[0], [1], [2], [0, 1, 2]])
def test_soft_delete_reserves_ids_names_and_bytes(tmp_path, deleted):
    path = tmp_path / 'soft.pvfs'
    data = recording(path)
    identity = data.file_uuid
    original = {name: member(data._pvfs, name) for name in data._pvfs.get_file_list()
                if name.endswith(('.idat', '.index'))}
    stale = data.open_channel_by_id(deleted[0])
    assert data.delete_channels(deleted)
    assert data.delete_channels(deleted)  # Idempotent.
    assert [r.id for r in data.get_channels()] == [i for i in range(3) if i not in deleted]
    assert rows(data, 'SELECT num_channels FROM experiment_information_table') == [(3,)]
    assert data.create_channel(f'signal{deleted[0]}') is None
    assert data.create_channel('fresh') is not None, data.last_error
    assert data.get_channel_info('fresh').id == 3
    with pytest.raises(RuntimeError):
        stale.append(HighTime(1010, 0.0), 123)
    assert all(member(data._pvfs, name) == content for name, content in original.items())
    assert data.close()
    reopened = PvfsDataFile(read_only=True)
    assert reopened.open(str(path)), reopened.last_error
    assert reopened.file_uuid == identity
    assert len(reopened.get_channels(True)) == 4
    for i in deleted:
        assert reopened.get_channel_info_by_id(i, True).is_deleted
        with pytest.raises(RuntimeError, match='deleted'):
            reopened.open_channel_by_id(i)
    for i in set(range(3)) - set(deleted):
        _, values = reopened.open_channel_by_id(i).get_data(HighTime(1000, 0.0), HighTime(1003, 0.0))
        assert values and set(values) == {10.0 + i}
    assert reopened.close()


def test_legacy_export_null_flags_and_missing_sequence_key(tmp_path):
    data = recording(tmp_path / 'legacy_edit.pvfs', 2)
    assert data.delete_channel(0)
    execute(data, 'CREATE TABLE replacement AS SELECT * FROM pvfs_channel_sequence')
    execute(data, 'DROP TABLE pvfs_channel_sequence')
    execute(data, 'ALTER TABLE replacement RENAME TO pvfs_channel_sequence')
    execute(data, 'CREATE TABLE replacement AS SELECT * FROM experiment_channel_information_table')
    execute(data, 'DROP TABLE experiment_channel_information_table')
    execute(data, 'ALTER TABLE replacement RENAME TO experiment_channel_information_table')
    execute(data, 'UPDATE experiment_channel_information_table SET is_deleted=NULL WHERE id=1')
    assert [r.id for r in data.get_channels()] == [1]
    assert data.create_channel('after_old_writer'), data.last_error
    assert rows(data, 'SELECT singleton,last_channel_id FROM pvfs_channel_sequence') == [(1, 2)]
    assert rows(data, 'SELECT is_deleted FROM experiment_channel_information_table WHERE id=2') == [(0,)]
    assert data.close()


@pytest.mark.parametrize('sql', [
    'UPDATE experiment_channel_information_table SET id=0 WHERE id=1',
    'UPDATE experiment_channel_information_table SET id=9 WHERE id=1',
    'UPDATE experiment_information_table SET num_channels=9',
    'UPDATE experiment_channel_information_table SET filename="signal00" WHERE id=1',
])
def test_invalid_catalog_fails_without_saving(tmp_path, sql):
    path = tmp_path / 'invalid.pvfs'
    data = recording(path, 2)
    execute(data, sql)
    assert data._save_database()
    data._discard()
    before = path.read_bytes()
    reader = PvfsDataFile()
    assert not reader.open(str(path))
    assert not reader.is_open
    assert reader.last_error
    assert path.read_bytes() == before
    # Failed opens must release the exclusive writer lock.
    raw = PvfsFile.open(str(path))
    raw.close()


def test_failed_catalog_insert_rolls_back_count_sequence_and_cache(tmp_path):
    data = recording(tmp_path / 'rollback.pvfs', 1)
    execute(data, "CREATE TRIGGER fail_count BEFORE UPDATE OF num_channels ON experiment_information_table BEGIN SELECT RAISE(ABORT, 'injected'); END")
    assert data.create_channel('failed') is None
    assert [r.id for r in data.get_channels()] == [0]
    assert rows(data, 'SELECT last_channel_id FROM pvfs_channel_sequence') == [(0,)]
    assert data.open_channel('failed') is None
    assert data.close()


@pytest.mark.parametrize('operation', ['delete', 'replace'])
def test_failed_publication_restores_primary_backup_and_channel(tmp_path, monkeypatch, operation):
    path = tmp_path / 'publication.pvfs'
    data = recording(path, 1)
    original = data._pvfs.overwrite
    calls = 0
    def fail_once(name, filename, **kwargs):
        nonlocal calls
        if name == data.EXPERIMENT_DB_BACKUP_FILENAME:
            calls += 1
            if calls == 1:  # Unchanged pre-mutation flush no longer publishes.
                raise RuntimeError('injected backup write failure')
        return original(name, filename, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(data._pvfs, 'overwrite', fail_once)
        with pytest.raises(RuntimeError, match='publish'):
            if operation == 'delete':
                data.delete_channel(0)
            else:
                data.replace_channel(0, HighTime(1000, 0.0), [99.0] * 8)
    assert data.recovery_directory is None
    assert not data.get_channel_info_by_id(0).is_deleted
    assert data.get_channel_info_by_id(0).filename == 'signal00'
    assert member(data._pvfs, data.EXPERIMENT_DB_FILENAME) == member(data._pvfs, data.EXPERIMENT_DB_BACKUP_FILENAME)
    assert not list(tmp_path.glob('pvfs_recovery_*'))
    assert data.close()
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(path)), reader.last_error
    _, values = reader.open_channel_by_id(0).get_data(HighTime(1000, 0.0), HighTime(1003, 0.0))
    assert values and set(values) == {10.0}
    reader.close()


def test_replacement_keeps_identity_and_unknown_metadata(tmp_path):
    path = tmp_path / 'replace.pvfs'
    data = recording(path, 1)
    stale = data.open_channel_by_id(0)
    identity = data.file_uuid
    execute(data, 'ALTER TABLE experiment_channel_information_table ADD COLUMN future TEXT')
    execute(data, "UPDATE experiment_channel_information_table SET future='preserved'")
    old_bytes = member(data._pvfs, 'signal00.idat')
    data.replace_channel(0, HighTime(1000, 0.0), [42.0] * 8, expected_storage='signal00')
    assert data.file_uuid == identity
    assert rows(data, 'SELECT id,future FROM experiment_channel_information_table ORDER BY id') == [(0, 'preserved'), (1, 'preserved')]
    assert member(data._pvfs, 'signal00.idat') == old_bytes
    with pytest.raises(RuntimeError):
        stale.append(HighTime(1005, 0.0), 9)
    with pytest.raises(RuntimeError, match='changed'):
        data.delete_channel(0, expected_storage={0: 'signal00'})
    assert data.close()
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(path)), reader.last_error
    _, values = reader.open_channel('signal0').get_data(HighTime(1000, 0.0), HighTime(1003, 0.0))
    assert values and set(values) == {42.0}
    reader.close()


def test_no_database_does_not_become_empty_experiment(tmp_path):
    path = tmp_path / 'raw.pvfs'
    raw = PvfsFile.create(str(path))
    raw.close()
    before = path.read_bytes()
    reader = PvfsDataFile()
    assert not reader.open(str(path))
    assert path.read_bytes() == before


def test_historical_recording_read_only_and_type_preservation(tmp_path):
    path = tmp_path / 'historical.pvfs'
    shutil.copyfile(Path(__file__).with_name('sine.pvfs'), path)
    before = path.read_bytes()
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(path)), reader.last_error
    assert reader.file_uuid is None
    assert len(reader.get_channels()) == 3
    with pytest.raises(RuntimeError, match='read-only'):
        reader.delete_channel(0)
    reader.close()
    assert path.read_bytes() == before


@pytest.mark.parametrize('identity_column', [None, 'file_uuid', 'header_file_uuid'])
def test_segmented_master_routing_and_visibility(tmp_path, identity_column):
    segments = []
    for i in range(2):
        path = tmp_path / f'segment{i}.pvfs'
        source = recording(path, 1, start=1000 + i * 4)
        info = source.get_channel_info_by_id(0)
        segments.append((path, source.file_uuid))
        source.close()
    master_path = tmp_path / 'master.pvfs'
    master = recording(master_path, 0)
    info.start_time = HighTime(1000, 0.0)
    master._database.add_channel_info(info)
    execute(master, 'DROP TABLE experiment_file_time_segment_table')
    extra = f', {identity_column} TEXT' if identity_column else ''
    execute(master, 'CREATE TABLE experiment_file_time_segment_table (id INTEGER, filename TEXT, start_time_seconds INTEGER, start_time_sub_seconds REAL, end_time_seconds INTEGER, end_time_sub_seconds REAL' + extra + ')')
    for i, (path, identity) in enumerate(segments):
        tag = f", '{identity}'" if identity_column else ''
        execute(master, f"INSERT INTO experiment_file_time_segment_table VALUES({i+1},'{path.name}',{1000+i*4},0,{1004+i*4},0{tag})")
    assert master.close()
    original = [path.read_bytes() for path, _ in segments]
    master = PvfsDataFile()
    assert master.open(str(master_path)), master.last_error
    channel = master.open_channel_by_id(0)
    times, values = channel.get_data(HighTime(1000, 0.0), HighTime(1008, 0.0))
    assert [t.to_seconds() for t in times] == [1000 + 0.5*i for i in range(16)]
    assert values == [10.0] * 16
    assert len(channel.get_data(HighTime(1000, 0.0), HighTime(1008, 0.0), 5)[0]) == 5
    assert master.delete_channel(0)
    assert master.close()
    assert [path.read_bytes() for path, _ in segments] == original
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(master_path)), reader.last_error
    assert reader.get_channels() == []
    reader.close()
    # Member files still expose their own original channels.
    assert reader.open(str(segments[0][0])), reader.last_error
    assert len(reader.get_channels()) == 1
    reader.close()
    if identity_column:
        with segments[0][0].open('r+b') as altered:
            altered.seek(1008)
            altered.write(uuid.uuid4().bytes)
        assert not reader.open(str(master_path))
        assert 'UUID' in reader.last_error


def test_invalid_flag_and_sequence_never_reused(tmp_path):
    data = recording(tmp_path / 'flags.pvfs', 2)
    execute(data, 'ALTER TABLE experiment_channel_information_table ADD COLUMN is_deleted')
    execute(data, "UPDATE experiment_channel_information_table SET is_deleted='1' WHERE id=1")
    with pytest.raises(Exception, match='deletion flag'):
        data.get_channels()
    execute(data, 'UPDATE experiment_channel_information_table SET is_deleted=0')
    execute(data, 'UPDATE pvfs_channel_sequence SET last_channel_id=4')
    assert data.create_channel('cannot_fill_gap') is None
    assert 'gap' in data.last_error
    assert data.close()


def test_append_after_reopen_preserves_original_samples(tmp_path):
    path = tmp_path / 'append.pvfs'
    data = recording(path, 1)
    data.close()

    data = PvfsDataFile()
    assert data.open(str(path)), data.last_error
    channel = data.open_channel_by_id(0)
    channel.get_data(HighTime(1000, 0.0), HighTime(1003, 0.0))
    assert channel.append_block(HighTime(1004, 0.0), [20.0] * 8) == 0
    data.flush()
    _, values = channel.get_data(HighTime(1000, 0.0), HighTime(1008, 0.0))
    assert values == [10.0] * 8 + [20.0] * 8
    _, last = channel.get_data(HighTime(1007, 0.5), HighTime(1007, 0.5))
    assert last == [20.0]
    data.close()


def test_ambiguous_names_require_explicit_ids(tmp_path):
    data = recording(tmp_path / 'names.pvfs', 2)
    execute(data, "UPDATE experiment_channel_information_table SET name='same'")
    with pytest.raises(Exception, match='Ambiguous'):
        data.open_channel('same')
    assert data.open_channel_by_id(0) is not data.open_channel_by_id(1)
    assert data.close()


def test_external_storage_has_its_own_channel_id_namespace(tmp_path):
    source_path = tmp_path / 'source.pvfs'
    source = recording(source_path, 1)
    info = source.get_channel_info_by_id(0)
    source.close()
    original = source_path.read_bytes()
    parent_path = tmp_path / 'parent.pvfs'
    parent = recording(parent_path, 1)
    info.id = 1
    info.name = 'external'
    info.pvfs_filename = source_path.name
    parent._database.add_channel_info(info)
    parent.close()
    assert parent.open(str(parent_path)), parent.last_error
    channel = parent.open_channel_by_id(1)
    _, values = channel.get_data(HighTime(1000, 0.0), HighTime(1003, 0.0))
    assert values and set(values) == {10.0}
    with pytest.raises(RuntimeError, match='read-only'):
        channel.append(HighTime(1010, 0.0), 99)
    assert parent.delete_channel(1)
    parent.close()
    assert source_path.read_bytes() == original


def test_recovery_failure_retains_snapshots_and_disables_writes(tmp_path, monkeypatch):
    data = recording(tmp_path / 'recovery.pvfs', 1)
    stale = data.open_channel_by_id(0)
    original = data._pvfs.overwrite
    backups = 0
    def fail_backup(name, path, **kwargs):
        nonlocal backups
        if name == data.EXPERIMENT_DB_BACKUP_FILENAME:
            backups += 1
            if backups >= 1:
                raise RuntimeError('persistent storage failure')
        return original(name, path, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(data._pvfs, 'overwrite', fail_backup)
        with pytest.raises(RuntimeError, match='restoration failed'):
            data.delete_channel(0)
    assert data.is_read_only
    retained = Path(data.recovery_directory)
    assert {p.name for p in retained.iterdir()} >= {'working.db3', 'experiment.db3', 'experiment_backup.db3'}
    with pytest.raises(RuntimeError):
        stale.append(HighTime(1010, 0.0), 99)
    assert data.close()
    assert retained.exists()


def test_optional_sirenia_reader(tmp_path):
    """Use an independently built historical/current Sirenia reader process."""
    probe = os.environ.get('SIRENIA_PVFS_READER_PROBE')
    if not probe:
        pytest.skip('Set SIRENIA_PVFS_READER_PROBE to an independent Sirenia reader')
    path = tmp_path / 'interop.pvfs'
    data = recording(path, 3)
    # Historical readers can report EOF after returning a final sequence. Use
    # an interior interval, as Sirenia's own interoperability harness does.
    for i in range(3):
        data.open_channel_by_id(i).append_block(HighTime(1004, 0.0), [10.0 + i] * 8)
    data.replace_channel(2, HighTime(1000, 0.0), [42.0] * 80)
    data.delete_channel(1)
    data.close()
    env = os.environ.copy()
    env['QT_QPA_PLATFORM'] = 'offscreen'
    if env.get('SIRENIA_PVFS_READER_BIN'):
        env['PATH'] = env['SIRENIA_PVFS_READER_BIN'] + os.pathsep + env['PATH']
    for handle, value in [(1, 10), (3, 42)]:
        result = subprocess.run([probe, str(path), str(handle), '1000', str(value)],
                                env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
