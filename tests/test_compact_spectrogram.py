"""Packed spectrogram replacement data and its recorded-source recipes survive compaction."""

from contextlib import closing
import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import uuid

import pytest
from sqlalchemy import text

from pvfs_tools.Core import compact
from pvfs_tools.Core import _compact_recipes as recipes
from pvfs_tools.Core.pvfs_binding import PvfsFile, HighTime
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile


def member(path, name):
    with closing(PvfsFile.open(str(path), read_only=True)) as vfs:
        with closing(vfs.fopen(name)) as handle:
            return handle.read(handle.get_file_info().size)


def descriptor(source, identity, channel, *, kind='PvfsChannel', nested=None):
    field = 'channelIndex' if kind == 'PvfsChannel' else 'pvfsChannelIndex'
    meta = dict(fileName=source.name, fileChannelIndex=channel + 1,
                recordingPath=recipes.path_key(source), recordingUuid=str(identity),
                pvfsRecordedSource=dict(id=channel, recording=recipes.path_key(source), recordingUuid=str(identity)))
    if nested:
        meta['formationJson'] = nested
    return dict(name=f'input{channel}', descriptorId=str(uuid.uuid4()), durableKey='old',
                binding=dict(type=kind, fileName=source.name, databaseChannelId=channel, **{field: channel + 1}),
                metadata=meta)


def graph(item, function='func.spectrogram', materialized=None):
    processor = dict(graphNodeId='function', kind='Processor', functionId=function,
                     params={'nFreqs': 2} if function == 'func.spectrogram' else {'normalizePerSecond': True},
                     input=dict(binding=dict(type='Function')))
    if materialized is not None:
        processor['materialized'] = dict(pvfsChannelIndex=materialized + 1)
    return dict(schema='dataflow_graph', version=6,
                nodes=[dict(graphNodeId='source', kind='Source', input=item), processor],
                edges=[dict(src='source', dst='function', srcPort='out', dstPort='in')],
                plan=[dict(nodeId='function', functionId=function, params=copy.deepcopy(processor['params']))])


def recipe(item, function='func.spectrogram', materialized=None):
    return recipes.PREFIX + json.dumps(dict(schema='analysis_comment', v=1, sinkNodeId='function',
        subgraph=graph(item, function, materialized)))


def unpack(value):
    encoded, _, _ = recipes.formation(value)
    return json.loads(encoded[len(recipes.PREFIX):])['subgraph']


def fixture_recording(source):
    data = PvfsDataFile()
    assert data.create(str(source))
    # An old spectrogram, its source, a derived input, its active replacement,
    # and another spectrogram consuming that replacement as a Raster binding.
    for i, (name, kind) in enumerate((('obsolete', 37), ('EEG', 1), ('line', 27), ('spectrum', 37), ('raster', 37))):
        channel = data.create_channel(name, data_rate=4, data_type=kind)
        assert channel.append_block(HighTime(1000, 0.0), [float(i + 1)] * 80) == 0
    identity = data._pvfs.file_uuid or data._pvfs.initialize_file_uuid()
    line = recipe(descriptor(source, identity, 1), 'func.line_length', 2)
    spec = recipe(descriptor(source, identity, 2, nested=line), materialized=3)
    raster = recipe(descriptor(source, identity, 3, kind='Raster', nested=spec), materialized=4)
    with data._database.session() as session:
        for i, value in ((0, 'obsolete invalid recipe'), (2, line), (3, spec), (4, raster)):
            wrapper = dict(kind='cwt_spectrogram', layout='packed_frames', nFreqs=2, nTime=2,
                           formationJson=value, origin='SignalAnalysisOffline', sourceName='display label',
                           analysisIdentityName=f'analysis{i}', value_min=0, value_max=5)
            session.execute(text(f'UPDATE {compact.CHANNELS} SET comments=:value,device_name=:device WHERE id=:id'),
                            dict(value=value if i == 2 else json.dumps(wrapper), device='AnalysisChannel', id=i))
    assert data.delete_channel(0)
    assert data.close()
    return identity


def read_db(path):
    # File-backed snapshots also work on Python 3.10 (no deserialize API).
    metadata = path.with_suffix('.test.db3')
    metadata.write_bytes(member(path, 'experiment.db3'))
    db = sqlite3.connect(metadata)
    db.row_factory = sqlite3.Row
    return db


@pytest.mark.parametrize('in_place', [False, True])
def test_overwritten_spectrogram_preserves_payload_and_remaps_nested_sources(tmp_path, in_place):
    source = tmp_path / 'recording.pvfs'
    target = source if in_place else tmp_path / 'compact.pvfs'
    old_uuid = fixture_recording(source)
    before = source.read_bytes()
    with closing(read_db(source)) as db:
        originals = {row['id']: dict(row) for row in db.execute(f'SELECT * FROM {compact.CHANNELS}')}
    payloads = {(i, suffix): member(source, originals[i]['filename'] + suffix)
                for i in range(1, 5) for suffix in ('.index', '.idat')}
    result = compact.compact_recording(source, None if in_place else target)
    assert result.removed_channels == 1 and result.removed_members == 2
    if not in_place:
        assert source.read_bytes() == before
    with closing(PvfsFile.open(str(target), read_only=True)) as raw:
        new_uuid = raw.file_uuid
        assert new_uuid != old_uuid
        assert originals[0]['filename'] + '.idat' not in raw.get_file_list()
    with closing(read_db(target)) as db:
        rows = list(db.execute(f'SELECT * FROM {compact.CHANNELS} ORDER BY id'))
        assert [row['name'] for row in rows] == ['EEG', 'line', 'spectrum', 'raster']
        for row in rows:
            old = row['id'] + 1
            assert row['filename'] == originals[old]['filename']
            for suffix in ('.index', '.idat'):
                assert member(target, row['filename'] + suffix) == payloads[old, suffix]
        outer = unpack(rows[3]['comments'])
        raster = outer['nodes'][0]['input']
        assert raster['binding']['databaseChannelId'] == 2
        assert raster['binding']['pvfsChannelIndex'] == 3
        assert raster['binding']['rasterId'] == raster['descriptorId']
        assert raster['descriptorId'] == recipes.stable_id(target.name, 3, 'analysis3')
        spec = unpack(raster['metadata']['formationJson'])['nodes'][0]['input']
        line = unpack(spec['metadata']['formationJson'])['nodes'][0]['input']
        for item, new in ((raster, 2), (spec, 1), (line, 0)):
            meta = item['metadata']
            assert item['binding']['fileName'] == target.name
            assert meta['fileChannelIndex'] == new + 1
            assert meta['recordingUuid'] == str(new_uuid)
            assert meta['recordingPath'] == recipes.path_key(target)
            assert meta['pvfsRecordedSource'] == dict(id=new, recording=recipes.path_key(target), recordingUuid=str(new_uuid))
        assert outer['nodes'][1]['materialized']['pvfsChannelIndex'] == 4
        assert json.loads(rows[2]['comments'])['sourceName'] == 'display label'
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(target)), reader.last_error
    _, values = reader.open_channel_by_id(2).get_data(HighTime(1000, 0.0), HighTime(1001, 0.0))
    assert values == [4.0] * 5
    assert reader.close()


def test_optional_independent_sirenia_spectrogram_reader(tmp_path):
    probe = os.environ.get('SIRENIA_PVFS_READER_PROBE')
    if not probe:
        pytest.skip('Set SIRENIA_PVFS_READER_PROBE to a historical/current Sirenia reader')
    source, target = tmp_path / 'source.pvfs', tmp_path / 'compact.pvfs'
    fixture_recording(source)
    compact.compact_recording(source, target)
    env = os.environ.copy()
    env['QT_QPA_PLATFORM'] = 'offscreen'
    if env.get('SIRENIA_PVFS_READER_BIN'):
        env['PATH'] = env['SIRENIA_PVFS_READER_BIN'] + os.pathsep + env['PATH']
    for path, handle in ((source, 4), (target, 3)):
        result = subprocess.run([probe, str(path), str(handle), '1000', '4'],
                                env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture
def metadata(tmp_path):
    source, target = tmp_path / 'source.pvfs', tmp_path / 'output.pvfs'
    source_uuid, target_uuid = uuid.uuid4(), uuid.uuid4()
    with closing(sqlite3.connect(':memory:')) as db:
        db.row_factory = sqlite3.Row
        db.executescript(f'''
            CREATE TABLE {compact.INFORMATION}(num_channels INTEGER);
            INSERT INTO {compact.INFORMATION} VALUES(5);
            CREATE TABLE {compact.CHANNELS}(id INTEGER PRIMARY KEY,name TEXT,type INTEGER,filename TEXT,
                pvfs_filename TEXT,is_deleted INTEGER,comments TEXT,device_name TEXT);
            INSERT INTO {compact.CHANNELS} VALUES
                (0,'old',37,'old0','',1,'bad old recipe',''),
                (1,'camera',12,'camera1','',0,'',''),
                (2,'EEG',1,'eeg2','',0,'',''),
                (3,'spectrum',37,'spec3','',0,'','AnalysisChannel'),
                (4,'downstream',37,'spec4','',0,'','AnalysisChannel');
        ''')
        value = recipe(descriptor(source, source_uuid, 2), materialized=3)
        db.execute(f'UPDATE {compact.CHANNELS} SET comments=? WHERE id=3', (value,))
        db.execute(f'UPDATE {compact.CHANNELS} SET comments=? WHERE id=4',
                   (recipe(descriptor(source, source_uuid, 3, kind='Raster', nested=value), materialized=4),))
        db.commit()
        yield db, dict(source=source, source_uuid=source_uuid, destination=target, destination_uuid=target_uuid)


def rewrite(metadata):
    db, context = metadata
    return compact._rewrite_metadata(db, compact._catalog(db), **context)


def test_external_source_namespace_is_not_remapped(metadata):
    db, context = metadata
    item = descriptor(context['source'].with_name('external.pvfs'), uuid.uuid4(), 0)
    item['metadata']['formationJson'] = 'external recipe is opaque'
    db.execute(f'UPDATE {compact.CHANNELS} SET comments=? WHERE id=3', (recipe(item),))
    # The downstream source still has the original valid nested local recipe.
    db.commit()
    assert [row['id'] for row in rewrite(metadata)] == [2, 3, 4, 1]
    value = db.execute(f'SELECT comments FROM {compact.CHANNELS} WHERE id=1').fetchone()[0]
    assert unpack(value)['nodes'][0]['input'] == item


def test_deleted_source_cascades_through_graph_and_power(metadata):
    db, _ = metadata
    db.executescript(f'''
        UPDATE {compact.CHANNELS} SET is_deleted=1 WHERE id=2;
        INSERT INTO {compact.CHANNELS} VALUES(5,'power',7,'power5','',0,'','');
        UPDATE {compact.INFORMATION} SET num_channels=6;
        CREATE TABLE power_analysis_table(id TEXT,base_channel_name TEXT,name TEXT,low_freq REAL,high_freq REAL);
        INSERT INTO power_analysis_table VALUES('band','spec4','band',1,10);
        CREATE TABLE power_channel_references(band_id TEXT,source_file TEXT,source_id INTEGER,second_id INTEGER,output_id INTEGER);
        INSERT INTO power_channel_references VALUES('band','',4,-1,5);
    ''')
    assert [row['id'] for row in rewrite(metadata)] == [1]
    assert db.execute('SELECT COUNT(*) FROM power_analysis_table').fetchone()[0] == 0


def test_legacy_absolute_source_identity(metadata):
    db, context = metadata
    label = context['source'].as_posix()
    item = descriptor(context['source'], context['source_uuid'], 2)
    item['binding'].update(fileName=label, databaseChannelId=-1)
    item['metadata'] = dict(fileName=label)
    item.update(descriptorId=recipes.stable_id(label, 3, 'EEG'), durableKey=recipes.durable_key(label, 3, 'EEG'))
    db.execute(f'UPDATE {compact.CHANNELS} SET comments=? WHERE id=3', (recipe(item),))
    db.commit()
    rewrite(metadata)
    value = db.execute(f'SELECT comments FROM {compact.CHANNELS} WHERE id=1').fetchone()[0]
    actual = unpack(value)['nodes'][0]['input']
    assert actual['binding']['fileName'] == context['destination'].as_posix()
    assert actual['binding']['databaseChannelId'] == 0
    assert actual['descriptorId'] == recipes.stable_id(context['destination'].as_posix(), 1, 'EEG')


def test_removed_materialization_is_not_a_source_dependency(metadata):
    db, context = metadata
    item = descriptor(context['source'], context['source_uuid'], 2)
    item['metadata'].update(removalChannelId=2, removalStorage='eeg2',
                            removalRecording=recipes.path_key(context['source']),
                            removalFileUuid=str(context['source_uuid']))
    db.execute(f'UPDATE {compact.CHANNELS} SET comments=? WHERE id=3', (recipe(item, materialized=0),))
    db.commit()
    assert [row['id'] for row in rewrite(metadata)] == [2, 3, 4, 1]
    value = db.execute(f'SELECT comments FROM {compact.CHANNELS} WHERE id=1').fetchone()[0]
    g = unpack(value)
    assert 'materialized' not in g['nodes'][1]
    meta = g['nodes'][0]['input']['metadata']
    assert meta['removalChannelId'] == 0 and meta['removalStorage'] == 'eeg2'
    assert meta['removalRecording'] == recipes.path_key(context['destination'])
    assert meta['removalFileUuid'] == str(context['destination_uuid'])


def test_power_source_deletion_cascades_into_spectrogram(metadata):
    db, context = metadata
    db.executescript(f'''
        UPDATE {compact.CHANNELS} SET type=7 WHERE id=2;
        CREATE TABLE power_analysis_table(id TEXT,base_channel_name TEXT,name TEXT,low_freq REAL,high_freq REAL);
        INSERT INTO power_analysis_table VALUES('band','old0','band',1,10);
        CREATE TABLE power_channel_references(band_id TEXT,source_file TEXT,source_id INTEGER,second_id INTEGER,output_id INTEGER);
        INSERT INTO power_channel_references VALUES('band','',0,-1,2);
    ''')
    assert [row['id'] for row in rewrite(metadata)] == [1]


@pytest.mark.parametrize('fault', ['version', 'source', 'handle', 'scope', 'params', 'edge', 'nested', 'removal', 'basename'])
def test_ambiguous_recipes_fail_before_metadata_changes(metadata, fault):
    db, context = metadata
    item = descriptor(context['source'], context['source_uuid'], 2)
    root = json.loads(recipe(item)[len(recipes.PREFIX):])
    g = root['subgraph']
    item = g['nodes'][0]['input']
    if fault == 'version':
        g['version'] = 7
    elif fault == 'source':
        item['binding'].update(databaseChannelId=99, channelIndex=100)
    elif fault == 'handle':
        item['binding']['channelIndex'] = 99
    elif fault == 'scope':
        item['metadata'].pop('pvfsRecordedSource')
        item['metadata']['recordingUuid'] = str(uuid.uuid4())
    elif fault == 'params':
        g['nodes'][1]['params']['unknownChannelId'] = 2
    elif fault == 'edge':
        g['edges'][0]['dst'] = 'missing'
    elif fault == 'nested':
        item['metadata']['formationJson'] = 'ANALYSIS_JSON:{}'
    elif fault == 'removal':
        item['metadata'].update(removalChannelId=2, removalStorage='wrong')
    elif fault == 'basename':
        item['metadata'] = {}
    db.execute(f'UPDATE {compact.CHANNELS} SET comments=? WHERE id=3', (recipes.PREFIX + json.dumps(root),))
    db.commit()
    before = list(db.iterdump())
    with pytest.raises(compact.CompactionError):
        rewrite(metadata)
    assert list(db.iterdump()) == before


def test_legacy_materialized_spectrogram_has_no_source_recipe(metadata):
    db, _ = metadata
    old = json.dumps(dict(kind='cwt_spectrogram', layout='packed_frames', nFreqs=256, nTime=20,
                         wavelet='Morlet', value_min=0, value_max=5))
    db.execute(f'UPDATE {compact.CHANNELS} SET comments=? WHERE id=3', (old,))
    db.commit()
    rewrite(metadata)
    assert db.execute(f'SELECT comments FROM {compact.CHANNELS} WHERE id=1').fetchone()[0] == old


def test_saved_canvas_remaps_survivors_and_prunes_deleted_branch(metadata):
    db, context = metadata
    current = graph(descriptor(context['source'], context['source_uuid'], 2), materialized=3)
    retired = graph(descriptor(context['source'], context['source_uuid'], 0), materialized=0)
    for node in retired['nodes']:
        node['graphNodeId'] += '-gone'
    for edge in retired['edges']:
        edge['src'] += '-gone'
        edge['dst'] += '-gone'
    current['nodes'] += retired['nodes']
    current['edges'] += retired['edges']
    canvas = dict(schema='analysis_workspace_canvas', version=6, graph=current)
    db.executescript('''
        CREATE TABLE analysis_canvas_revisions(revision_id INTEGER PRIMARY KEY,domain TEXT,canvas_json BLOB,
            content_hash TEXT,schema_version INTEGER,node_count INTEGER,edge_count INTEGER,parent_revision_id INTEGER);
        INSERT INTO analysis_canvas_revisions VALUES(1,'signal_analysis',X'00','',1,0,0,NULL);
        CREATE TABLE experiment_artifacts(key TEXT,data BLOB);
        INSERT INTO experiment_artifacts VALUES('channel_graph/config.json',X'00'),('signal_analysis/config.json',X'0102');
    ''')
    db.execute('INSERT INTO analysis_canvas_revisions VALUES(2,?,?,?,?,?,?,?)',
               ('signal_analysis', json.dumps(canvas).encode(), '', 6, 4, 2, 1))
    db.commit()
    rewrite(metadata)
    rows = list(db.execute('SELECT * FROM analysis_canvas_revisions'))
    assert len(rows) == 1 and rows[0]['revision_id'] == 2
    row = rows[0]
    assert row['parent_revision_id'] is None
    assert row['node_count'] == 2 and row['edge_count'] == 1
    assert row['content_hash'] == hashlib.sha256(row['canvas_json']).hexdigest()
    kept = json.loads(row['canvas_json'])['graph']
    assert kept['nodes'][0]['input']['binding']['databaseChannelId'] == 0
    assert kept['nodes'][1]['materialized']['pvfsChannelIndex'] == 2
    assert [tuple(r) for r in db.execute('SELECT * FROM experiment_artifacts')] == [('signal_analysis/config.json', b'\x01\x02')]
