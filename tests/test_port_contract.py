"""Native-backed contracts for the combined lifecycle and batched writer port."""
import hashlib
from pathlib import Path
import shutil
import os
import subprocess

import pytest
from sqlalchemy import text

from pvfs_tools.Core.pvfs_binding import HighTime, PvfsFile
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile
from pvfs_tools.Core.compact import compact_recording


def make_recording(path, samples=80, rate=2):
    data = PvfsDataFile()
    assert data.create(str(path))
    channel = data.create_channel('signal', data_rate=rate)
    assert channel.append_block(HighTime(1000, 0.0), [10.0] * samples) == 0
    data.flush()
    return data, channel


def member(data, name):
    handle = data._pvfs.fopen(name)
    try:
        return handle.read(handle.get_file_info().size)
    finally:
        handle.close()


def sql(data, statement):
    with data._database.session() as session:
        return session.execute(text(statement)).fetchall()


def test_repeated_archive_replacement_and_compaction(tmp_path):
    path = tmp_path / 'archive.pvfs'
    data, stale = make_recording(path)
    identity = data.file_uuid
    rowid = sql(data, 'SELECT rowid FROM experiment_channel_information_table')[0][0]
    stems = [data.get_channel_info_by_id(0).filename]
    for value in (20.0, 30.0):
        data.replace_channel(0, HighTime(1000, 0.0), [value] * 80)
        stems.append(data.get_channel_info_by_id(0).filename)
    assert data.file_uuid == identity
    assert sql(data, 'SELECT rowid FROM experiment_channel_information_table WHERE id=0') == [(rowid,)]
    catalog = data.get_channels(True)
    assert [r.id for r in catalog] == [0, 1, 2]
    assert [r.is_deleted for r in catalog] == [False, True, True]
    assert [r.filename for r in catalog] == [stems[2], stems[0], stems[1]]
    assert sql(data, 'SELECT last_channel_id FROM pvfs_channel_sequence') == [(2,)]
    with pytest.raises(RuntimeError):
        stale.append_block(HighTime(1100, 0.0), [99.] * 100)
    assert data.close()
    output = tmp_path / 'compact.pvfs'
    result = compact_recording(path, output)
    assert result.removed_channels == 2
    reader = PvfsDataFile(str(output), read_only=True)
    assert reader.is_open
    assert reader.file_uuid != identity
    assert len(reader.get_channels(True)) == 1
    assert reader.open_channel_by_id(0).get_data(HighTime(1000, 0.), HighTime(1040, 0.))[1] == [30.] * 80
    assert all(stem + '.idat' not in reader._pvfs.get_file_list() for stem in stems[:2])
    reader.close()


@pytest.mark.parametrize('stage', ['archive', 'active', 'sequence', 'count'])
def test_archive_transaction_rollback(tmp_path, stage):
    data, _ = make_recording(tmp_path / 'rollback.pvfs')
    event = {'archive': 'INSERT ON experiment_channel_information_table',
             'active': 'UPDATE OF filename ON experiment_channel_information_table',
             'sequence': 'UPDATE ON pvfs_channel_sequence',
             'count': 'UPDATE OF num_channels ON experiment_information_table'}[stage]
    with data._database.session() as session:
        session.execute(text(f"CREATE TRIGGER fail BEFORE {event} BEGIN SELECT RAISE(ABORT,'injected'); END"))
    data.flush()
    before = member(data, 'experiment.db3')
    with pytest.raises(Exception, match='injected'):
        data.replace_channel(0, HighTime(1000, 0.0), [20.] * 80)
    assert member(data, 'experiment.db3') == before
    assert len(data.get_channels(True)) == 1
    assert data.get_channel_info_by_id(0).filename == 'signal0'
    assert data.close()


def test_noop_saves_direct_sql_and_durability(tmp_path, monkeypatch):
    data, channel = make_recording(tmp_path / 'dirty.pvfs')
    writes = []
    original = data._pvfs.overwrite
    def overwrite(name, *args, **kwargs):
        writes.append(name)
        return original(name, *args, **kwargs)
    monkeypatch.setattr(data._pvfs, 'overwrite', overwrite)
    data.flush()
    data.flush()
    assert writes == []
    with data._database.session() as session:
        session.execute(text('CREATE TABLE extension(value TEXT)'))
        session.execute(text("INSERT INTO extension VALUES ('direct SQL')"))
    data.flush(synchronous=False)
    assert len(writes) == 2
    data.flush(synchronous=True)
    assert len(writes) == 2  # Commit pending members without overwriting again.
    assert channel.append_block(HighTime(1040, 0.), [11.] * 4) == 0
    data.flush()
    assert len(writes) == 4
    data.flush()
    assert len(writes) == 4
    assert data.close()
    reader = PvfsDataFile(str(tmp_path / 'dirty.pvfs'), read_only=True)
    assert sql(reader, 'SELECT value FROM extension') == [('direct SQL',)]
    assert reader.open_channel_by_id(0).get_data(HighTime(1000, 0.), HighTime(1050, 0.))[1] == [10.] * 80 + [11.] * 4
    reader.close()


def test_historical_noop_and_first_edit_identity(tmp_path):
    path = tmp_path / 'historical.pvfs'
    shutil.copyfile(Path(__file__).with_name('sine.pvfs'), path)
    before = hashlib.sha256(path.read_bytes()).digest()
    data = PvfsDataFile(str(path))
    assert data.is_open and data.file_uuid is None
    data.flush()
    assert data.close()
    assert hashlib.sha256(path.read_bytes()).digest() == before
    assert data.open(str(path))
    with data._database.session() as session:
        session.execute(text("UPDATE experiment_channel_information_table SET comments='edited' WHERE id=0"))
    data.flush()
    identity = data.file_uuid
    assert identity is not None
    assert data.close()
    reader = PvfsDataFile(str(path), read_only=True)
    assert reader.file_uuid == identity
    assert reader.get_channel_info_by_id(0).comments == 'edited'
    reader.close()


@pytest.mark.parametrize('failure', ['overflow', 'short', 'flush'])
@pytest.mark.parametrize('later', [False, True])
def test_failed_batch_restores_native_streams_and_retries(tmp_path, monkeypatch, failure, later):
    data, channel = make_recording(tmp_path / 'append.pvfs', samples=100, rate=20)
    channel._header.timestamp_interval_seconds = 1
    channel.write_header()
    before = [member(data, 'signal0' + ext) for ext in ('.index', '.idat')]
    values = [20.] * 60
    if failure == 'overflow':
        values[21 if later else 0] = 1e300
    calls = 0
    write = channel._data_file.write
    flush = channel._data_file.flush
    def failed_write(payload, size):
        nonlocal calls
        calls += 1
        if failure == 'short' and calls == (2 if later else 1):
            return write(payload[:7], 7)
        return write(payload, size)
    def failed_flush(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == (2 if later else 1):
            raise RuntimeError('injected flush')
        return flush(*args, **kwargs)
    with monkeypatch.context() as patch:
        if failure == 'short':
            patch.setattr(channel._data_file, 'write', failed_write)
        if failure == 'flush':
            patch.setattr(channel._data_file, 'flush', failed_flush)
        assert channel.append_block(HighTime(1005, 0.), values) == -1
    assert [member(data, 'signal0' + ext) for ext in ('.index', '.idat')] == before
    assert channel.append_block(HighTime(1005, 0.), [30.] * 60) == 0
    assert data.close()
    reader = PvfsDataFile(str(tmp_path / 'append.pvfs'), read_only=True)
    assert reader.is_open
    assert reader.open_channel_by_id(0).get_data(HighTime(1000, 0.), HighTime(1010, 0.))[1] == [10.] * 100 + [30.] * 60
    reader.close()


@pytest.mark.parametrize('failure', ['uuid', 'primary', 'backup'])
def test_historical_upgrade_failure_restores_identity_and_retries(tmp_path, monkeypatch, failure):
    path = tmp_path / 'historical.pvfs'
    shutil.copyfile(Path(__file__).with_name('sine.pvfs'), path)
    data = PvfsDataFile(str(path))
    before = data._pvfs.uuid_header()
    original_uuid = data._pvfs.initialize_file_uuid
    original_overwrite = data._pvfs.overwrite
    def identify():
        original_uuid()
        raise RuntimeError('injected after UUID write')
    def overwrite(name, *args, **kwargs):
        target = 'experiment.db3' if failure == 'primary' else 'experiment_backup.db3'
        if name == target:
            raise RuntimeError('injected metadata write')
        return original_overwrite(name, *args, **kwargs)
    with data._database.session() as session:
        session.execute(text("UPDATE experiment_channel_information_table SET comments='changed' WHERE id=0"))
    with monkeypatch.context() as patch:
        if failure == 'uuid':
            patch.setattr(data._pvfs, 'initialize_file_uuid', identify)
        else:
            patch.setattr(data._pvfs, 'overwrite', overwrite)
        with pytest.raises(RuntimeError, match='save'):
            data.flush()
    assert data._pvfs.uuid_header() == before
    assert data.file_uuid is None
    data.flush()
    assert data.file_uuid is not None
    assert data.close()


def test_native_block_crossing_rollback_and_reopen(tmp_path, monkeypatch):
    path = tmp_path / 'large.pvfs'
    data, channel = make_recording(path, samples=20000, rate=20000)
    channel._header.timestamp_interval_seconds = 1
    channel.write_header()
    before = [member(data, 'signal0' + ext) for ext in ('.index', '.idat')]
    original = channel._data_file.write
    calls = 0
    def fail(payload, size):
        nonlocal calls
        calls += 1
        if calls == 2:
            return original(payload[:20001], 20001)
        return original(payload, size)
    with monkeypatch.context() as patch:
        patch.setattr(channel._data_file, 'write', fail)
        assert channel.append_block(HighTime(1001, 0.), [22.] * 60000) == -1
    assert [member(data, 'signal0' + ext) for ext in ('.index', '.idat')] == before
    assert data.close()
    assert data.open(str(path))
    assert data.open_channel_by_id(0).append_block(HighTime(1001, 0.), [33.] * 60000) == 0
    assert data.close()
    reader = PvfsDataFile(str(path), read_only=True)
    assert reader.is_open
    assert reader.open_channel_by_id(0).get_data(HighTime(1000, 0.), HighTime(1004, 0.))[1] == [10.] * 20000 + [33.] * 60000
    reader.close()


def test_final_marker_failure_is_retryable(tmp_path, monkeypatch):
    data, channel = make_recording(tmp_path / 'marker.pvfs')
    assert channel.append_block(HighTime(1040, 0.), [20.] * 4) == 0
    before = [member(data, 'signal0' + ext) for ext in ('.index', '.idat')]
    original = channel._data_file.flush
    calls = 0
    def fail(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError('injected final marker flush')
        return original(*args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(channel._data_file, 'flush', fail)
        with pytest.raises(RuntimeError, match='finalize'):
            data.flush()
    assert [member(data, 'signal0' + ext) for ext in ('.index', '.idat')] == before
    data.flush()
    assert data.close()


def test_append_rollback_failure_disables_publication(tmp_path, monkeypatch):
    data, channel = make_recording(tmp_path / 'failed-recovery.pvfs')
    with monkeypatch.context() as patch:
        patch.setattr(channel._data_file, 'truncate', lambda size: (_ for _ in ()).throw(RuntimeError('persistent failure')))
        with pytest.raises(RuntimeError, match='rollback failed'):
            channel.append_block(HighTime(1040, 0.), [1e300])
    with pytest.raises(RuntimeError, match='requires recovery'):
        channel.append_block(HighTime(1040, 0.), [20.])
    with pytest.raises(RuntimeError, match='requires recovery'):
        data.flush()
    data._discard()  # Explicitly release without publishing damaged state.


@pytest.mark.parametrize('target', ['index', 'reserved'])
def test_short_header_write_rolls_back(tmp_path, monkeypatch, target):
    data, channel = make_recording(tmp_path / 'header.pvfs')
    before = [member(data, 'signal0' + ext) for ext in ('.index', '.idat')]
    with monkeypatch.context() as patch:
        if target == 'index':
            patch.setattr(channel._index_file, 'fwrite_uint32', lambda value: 1)
        else:
            original = channel._data_file.fwrite_int64
            patch.setattr(channel._data_file, 'fwrite_int64', lambda value: 1 if value == 0 else original(value))
        assert channel.append_block(HighTime(1040, 0.), [12.] * 4) == -1
    assert [member(data, 'signal0' + ext) for ext in ('.index', '.idat')] == before
    assert data.close()


def test_optional_sirenia_archive_and_compact_reader(tmp_path):
    probe = os.environ.get('SIRENIA_PVFS_READER_PROBE')
    if not probe:
        pytest.skip('Set SIRENIA_PVFS_READER_PROBE to an independent Sirenia reader')
    path = tmp_path / 'archive-interop.pvfs'
    data, _ = make_recording(path)
    for value in (20., 30.):
        data.replace_channel(0, HighTime(1000, 0.), [value] * 80)
    identity = data.file_uuid
    assert data.close()
    compact = tmp_path / 'compact-interop.pvfs'
    compact_recording(path, compact)
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen')
    if env.get('SIRENIA_PVFS_READER_BIN'):
        env['PATH'] = env['SIRENIA_PVFS_READER_BIN'] + os.pathsep + env['PATH']
    for recording in (path, compact):
        result = subprocess.run([probe, str(recording), '1', '1000', '30'],
                                env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
    reader = PvfsDataFile(str(path), read_only=True)
    assert reader.file_uuid == identity
    assert [row.is_deleted for row in reader.get_channels(True)] == [False, True, True]
    reader.close()
