"""Compaction must preserve readable survivors and never publish a failed copy."""

import importlib.util
from pathlib import Path
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import text

from pvfs_tools.Core import compact
from pvfs_tools.Core.pvfs_binding import PvfsFile, HighTime
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile
from pvfs_tools.Core.video_data_file import VideoDataFile
from pvfs_tools.Database.models import ChannelInformation


def recording(path, deleted=(1,)):
    data = PvfsDataFile()
    assert data.create(str(path))
    for index in range(3):
        channel = data.create_channel(f'signal{index}', data_rate=2)
        assert channel.append_block(HighTime(1000, 0.0), [10.0 + index] * 80) == 0
    if deleted:
        data.delete_channels(deleted)
    assert data.close()


def member(path, name):
    with closing(PvfsFile.open(str(path), read_only=True)) as vfs:
        with closing(vfs.fopen(name)) as handle:
            return handle.read(handle.get_file_info().size)


def edit_metadata(path, statements):
    data = PvfsDataFile()
    assert data.open(str(path)), data.last_error
    with data._database.session() as session:
        for sql in statements:
            session.execute(text(sql))
    assert data.close()


@pytest.mark.parametrize('deleted', [(0,), (1,), (2,), (0, 1, 2)])
@pytest.mark.parametrize('in_place', [False, True])
def test_compact_survivors_and_reallocate(tmp_path, deleted, in_place):
    source = tmp_path / 'source.pvfs'
    target = source if in_place else tmp_path / 'compact.pvfs'
    recording(source, deleted)
    original = source.read_bytes()
    with closing(PvfsFile.open(str(source), read_only=True)) as old:
        identity = old.file_uuid
    survivors = [i for i in range(3) if i not in deleted]
    kept_bytes = {i: member(source, f'signal{i}{i}.idat') for i in survivors}
    result = compact.compact_recording(source, None if in_place else target)
    assert result.removed_channels == len(deleted)
    assert result.removed_members == 2 * len(deleted)
    assert result.compacted_bytes < result.original_bytes
    if not in_place:
        assert source.read_bytes() == original
    assert member(target, 'experiment.db3') == member(target, 'experiment_backup.db3')
    with closing(PvfsFile.open(str(target), read_only=True)) as raw:
        assert raw.file_uuid != identity
        assert not any(f'signal{i}{i}.idat' in raw.get_file_list() for i in deleted)
    data = PvfsDataFile()
    assert data.open(str(target)), data.last_error
    assert [r.id for r in data.get_channels()] == list(range(len(survivors)))
    for new, old in enumerate(survivors):
        assert data.get_channel_info_by_id(new).filename == f'signal{old}{old}'
        assert member(target, f'signal{old}{old}.idat') == kept_bytes[old]
        _, values = data.open_channel_by_id(new).get_data(HighTime(1000, 0.0), HighTime(1001, 0.0))
        assert values == [10.0 + old] * 3
    assert data.create_channel('after_compaction') is not None, data.last_error
    assert data.get_channel_info('after_compaction').id == len(survivors)
    assert data.close()


def test_legacy_and_no_deleted_are_noops(tmp_path):
    source = tmp_path / 'legacy.pvfs'
    target = tmp_path / 'unused.pvfs'
    recording(source, ())
    original = source.read_bytes()
    mtime = source.stat().st_mtime_ns
    result = compact.compact_recording(source, target)
    assert 'no is_deleted' in result.skipped
    assert source.read_bytes() == original and source.stat().st_mtime_ns == mtime
    assert not target.exists()
    edit_metadata(source, [f'ALTER TABLE {compact.CHANNELS} ADD COLUMN is_deleted INTEGER'])
    original = source.read_bytes()
    assert 'No soft-deleted' in compact.compact_recording(source).skipped
    assert source.read_bytes() == original


def test_metadata_references_and_declarations(tmp_path):
    source, target = tmp_path / 'source.pvfs', tmp_path / 'compact.pvfs'
    recording(source)
    edit_metadata(source, [
        'DROP TABLE experiment_annotation_table',
        'CREATE TABLE experiment_annotation_table(uuid TEXT,channel_id INTEGER,comment TEXT)',
        "INSERT INTO experiment_annotation_table VALUES('removed',1,'gone'),('kept',2,'kept'),('global',-1,'global')",
        'DROP TABLE annotation_parameters_table',
        'CREATE TABLE annotation_parameters_table(uuid TEXT,name TEXT,type TEXT,value TEXT)',
        "INSERT INTO annotation_parameters_table VALUES('{REMOVED}','note','text','gone'),('kept','note','text','kept')",
        'DROP TABLE experiment_channel_parameters_table',
        'CREATE TABLE experiment_channel_parameters_table(channel_id TEXT,name TEXT,type TEXT,value TEXT)',
        "INSERT INTO experiment_channel_parameters_table VALUES('1','test','text','gone'),('2','test','text','kept')",
        'CREATE TABLE measurements(id INTEGER PRIMARY KEY, channel INTEGER, value REAL)',
        'INSERT INTO measurements VALUES(1,1,11),(2,2,12),(3,-1,99)',
        'CREATE TABLE pvfs_compaction_columns(table_name TEXT,column_name TEXT,role TEXT)',
        "INSERT INTO pvfs_compaction_columns VALUES('measurements','id','value'),('measurements','channel','channel_id'),('measurements','value','value')",
    ])
    compact.compact_recording(source, target)
    db_path = tmp_path / 'copied.db3'
    db_path.write_bytes(member(target, 'experiment.db3'))
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute('SELECT uuid,channel_id FROM experiment_annotation_table ORDER BY uuid').fetchall() == [('global', -1), ('kept', 1)]
        assert db.execute('SELECT uuid FROM annotation_parameters_table').fetchall() == [('kept',)]
        assert db.execute('SELECT channel_id FROM experiment_channel_parameters_table').fetchall() == [('1',)]
        assert db.execute('SELECT * FROM measurements ORDER BY id').fetchall() == [(2, 1, 12), (3, -1, 99)]
        assert db.execute('SELECT last_channel_id FROM pvfs_channel_sequence').fetchone() == (1,)


def test_power_dependents_and_payloads_are_removed_together(tmp_path):
    source, target = tmp_path / 'source.pvfs', tmp_path / 'compact.pvfs'
    data = PvfsDataFile()
    assert data.create(str(source))
    for index, kind in enumerate((1, 1, 7)):
        channel = data.create_channel(f'signal{index}', data_rate=2, data_type=kind)
        assert channel.append_block(HighTime(1000, 0.0), [10.0 + index] * 8) == 0
    assert data.delete_channel(1)
    assert data.close()
    edit_metadata(source, [
        'CREATE TABLE power_analysis_table(id TEXT,base_channel_name TEXT,name TEXT,low_freq REAL,high_freq REAL)',
        "INSERT INTO power_analysis_table VALUES('band','signal11','power',1,10)",
        'CREATE TABLE power_channel_references(band_id TEXT,source_file TEXT,source_id INTEGER,second_id INTEGER,output_id INTEGER)',
        "INSERT INTO power_channel_references VALUES('band','',1,-1,2)",
        compact.POWER_DELETE_TRIGGER,
    ])
    before = source.read_bytes()
    result = compact.compact_recording(source, target)
    assert result.removed_channels == 2 and result.removed_members == 4
    assert source.read_bytes() == before
    with closing(PvfsFile.open(str(target), read_only=True)) as raw:
        assert set(raw.get_file_list()) == {'experiment.db3', 'experiment_backup.db3', 'signal00.index', 'signal00.idat'}
    db_path = tmp_path / 'metadata.db3'
    db_path.write_bytes(member(target, 'experiment.db3'))
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute('SELECT COUNT(*) FROM power_analysis_table').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM power_channel_references').fetchone()[0] == 0


@pytest.mark.parametrize('sql', [
    'CREATE TABLE unknown(id INTEGER); INSERT INTO unknown VALUES(2)',
    'CREATE VIEW custom AS SELECT * FROM experiment_channel_information_table',
    'CREATE TRIGGER custom AFTER DELETE ON experiment_channel_information_table BEGIN SELECT 1; END',
    'CREATE TABLE power_channel_references(source_id INTEGER); INSERT INTO power_channel_references VALUES(1)',
    'ALTER TABLE experiment_file_time_segment_table ADD COLUMN filename TEXT; INSERT INTO experiment_file_time_segment_table VALUES(1,"part.pvfs")',
])
def test_unsupported_metadata_never_changes_source(tmp_path, sql):
    source = tmp_path / 'source.pvfs'
    recording(source)
    # Trigger contains semicolons, so use SQLite executescript on a snapshot.
    db_path = tmp_path / 'edited.db3'
    db_path.write_bytes(member(source, 'experiment.db3'))
    with closing(sqlite3.connect(db_path)) as db:
        db.executescript(sql)
    with closing(PvfsFile.open(str(source))) as raw:
        for name in compact.DATABASES:
            raw.overwrite(name, str(db_path))
    original = source.read_bytes()
    with pytest.raises(compact.CompactionError):
        compact.compact_recording(source)
    assert source.read_bytes() == original
    assert not list(tmp_path.glob('.pvfs-compact-*'))


@pytest.mark.parametrize('failure', ['copy', 'verify', 'publish'])
def test_failure_does_not_replace_input(tmp_path, monkeypatch, failure):
    source = tmp_path / 'source.pvfs'
    recording(source)
    original = source.read_bytes()
    def fail(*args, **kwargs):
        raise OSError('injected failure')
    if failure == 'copy':
        real_copy = compact._member_hash
        def fail_copy(source, name, destination=None):
            if destination is not None:
                fail()
            return real_copy(source, name)
        monkeypatch.setattr(compact, '_member_hash', fail_copy)
    elif failure == 'verify':
        monkeypatch.setattr(compact, '_validate_output', fail)
    else:
        monkeypatch.setattr(compact.os, 'replace', fail)
    with pytest.raises(OSError, match='injected'):
        compact.compact_recording(source)
    assert source.read_bytes() == original
    assert not list(tmp_path.glob('.pvfs-compact-*'))


def test_existing_output_is_never_overwritten(tmp_path):
    source, target = tmp_path / 'source.pvfs', tmp_path / 'existing.pvfs'
    recording(source)
    original = source.read_bytes()
    target.write_bytes(b'keep this')
    with pytest.raises(compact.CompactionError, match='already exists'):
        compact.compact_recording(source, target)
    assert target.read_bytes() == b'keep this' and source.read_bytes() == original


def test_output_created_during_copy_is_not_overwritten(tmp_path, monkeypatch):
    source, target = tmp_path / 'source.pvfs', tmp_path / 'raced.pvfs'
    recording(source)
    original = source.read_bytes()
    validate = compact._validate_output
    def race(*args):
        validate(*args)
        target.write_bytes(b'another process owns this')
    monkeypatch.setattr(compact, '_validate_output', race)
    with pytest.raises(OSError):
        compact.compact_recording(source, target)
    assert source.read_bytes() == original
    assert target.read_bytes() == b'another process owns this'


def test_open_writer_prevents_compaction(tmp_path):
    source, target = tmp_path / 'source.pvfs', tmp_path / 'compact.pvfs'
    recording(source)
    original = source.read_bytes()
    with closing(PvfsFile.open(str(source))):
        with pytest.raises(RuntimeError):
            compact.compact_recording(source, target)
    assert source.read_bytes() == original and not target.exists()


@pytest.mark.parametrize('delete_video', [False, True])
def test_video_pair_removal_and_survivor_order(tmp_path, delete_video):
    source, target = tmp_path / 'source.pvfs', tmp_path / 'compact.pvfs'
    recording(source, ())
    data = PvfsDataFile()
    assert data.open(str(source)), data.last_error
    with closing(PvfsFile.open(str(Path(__file__).with_name('video.pvfs')), read_only=True)) as video_source:
        stem = next(name[:-7] for name in video_source.get_file_list() if name.endswith('_frames'))
        for suffix in ('_index', '_frames'):
            compact._member_hash(video_source, stem + suffix, data._pvfs)
        with VideoDataFile(video_source, stem) as video:
            data._database.add_channel_info(ChannelInformation(
                id=3, name='camera', filename=stem, type=12, data_rate=20,
                data_rate_float=str(video.get_frame_rate()), start_time=video.get_start_time(),
                end_time=video.get_end_time(), pvfs_filename=''))
    assert data.close()
    edit_metadata(source, [f'UPDATE {compact.CHANNELS} SET id=CASE id WHEN 0 THEN 3 WHEN 3 THEN 0 ELSE id END'])
    assert data.open(str(source)), data.last_error
    data.delete_channels([0] if delete_video else [1])
    assert data.close()
    digest = member(source, stem + '_frames')
    result = compact.compact_recording(source, target)
    assert result.removed_members == 2
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(target)), reader.last_error
    if delete_video:
        assert [row.type for row in reader.get_channels()] == [1, 1, 1]
        with closing(PvfsFile.open(str(target), read_only=True)) as raw:
            assert stem + '_frames' not in raw.get_file_list()
            assert stem + '_index' not in raw.get_file_list()
    else:
        assert [row.type for row in reader.get_channels()] == [1, 1, 12]
        assert member(target, stem + '_frames') == digest
        assert reader.open_channel_by_id(2).get_frame_count() == 1234
    assert reader.close()


def test_cli_help_legacy_warning_and_arguments(tmp_path, capsys):
    path = Path(__file__).resolve().parents[1] / 'examples/pvfs_compact_cli.py'
    spec = importlib.util.spec_from_file_location('compact_cli', path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    with pytest.raises(SystemExit) as result:
        cli.main(['--help'])
    assert result.value.code == 0
    assert 'replaces the input' in capsys.readouterr().out
    with pytest.raises(SystemExit) as result:
        cli.main([])
    assert result.value.code == 2
    source = tmp_path / 'legacy.pvfs'
    recording(source, ())
    assert cli.main(['--input', str(source)]) == 0
    assert 'WARNING: Legacy format' in capsys.readouterr().err
