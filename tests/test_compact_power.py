"""Sirenia power references use local and external channel ID namespaces."""

from contextlib import closing
import sqlite3
import uuid

import pytest

from pvfs_tools.Core import compact


@pytest.fixture
def db():
    with closing(sqlite3.connect(':memory:')) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript(f"""
            CREATE TABLE {compact.INFORMATION}(num_channels INTEGER);
            INSERT INTO {compact.INFORMATION} VALUES(7);
            CREATE TABLE {compact.CHANNELS}(
                id INTEGER PRIMARY KEY,name TEXT,type INTEGER,filename TEXT,
                pvfs_filename TEXT,is_deleted INTEGER,comments TEXT);
            INSERT INTO {compact.CHANNELS} VALUES
                (0,'old',1,'old0','',1,''),
                (1,'input',1,'input1','',0,''),
                (2,'camera',12,'camera2','',0,''),
                (3,'power',7,'power3','',0,''),
                (4,'external',7,'external4','',0,''),
                (5,'coherence',7,'coherence5','',0,''),
                (6,'downstream',7,'downstream6','',0,'');
            CREATE TABLE power_analysis_table(
                id TEXT PRIMARY KEY,base_channel_name TEXT,name TEXT,low_freq REAL,high_freq REAL);
            INSERT INTO power_analysis_table VALUES
                ('power','input1','power',1,10),('external','other','external',1,10),
                ('coherence','input1','coherence',1,10),('downstream','power3','downstream',1,10);
            CREATE TABLE power_channel_references(
                band_id TEXT PRIMARY KEY,source_file TEXT NOT NULL,source_id INTEGER NOT NULL,
                second_id INTEGER NOT NULL,output_id INTEGER NOT NULL UNIQUE,source_uuid TEXT);
            INSERT INTO power_channel_references VALUES
                ('power','',1,-1,3,NULL),('external','other.pvfs',0,1,4,NULL),
                ('coherence','',1,3,5,NULL),('downstream','',5,-1,6,NULL);
            {compact.POWER_DELETE_TRIGGER};
        """)
        yield connection


def rewrite(db):
    return compact._rewrite_metadata(db, compact._catalog(db))


def refs(db):
    return [tuple(row) for row in db.execute(
        'SELECT band_id,source_file,source_id,second_id,output_id,source_uuid FROM power_channel_references ORDER BY band_id')]


def test_power_ids_remap_and_external_ids_stay_external(db):
    identity = str(uuid.uuid4())
    db.execute("UPDATE power_channel_references SET source_uuid=? WHERE band_id='external'", (identity,))
    db.commit()
    survivors = rewrite(db)
    assert [row['id'] for row in survivors] == [1, 3, 4, 5, 6, 2]
    assert refs(db) == [
        ('coherence', '', 0, 1, 3, None), ('downstream', '', 3, -1, 4, None),
        ('external', 'other.pvfs', 0, 1, 2, identity), ('power', '', 0, -1, 1, None)]
    assert db.execute("SELECT sql FROM sqlite_master WHERE name='power_reference_delete'").fetchone()[0] == compact.POWER_DELETE_TRIGGER
    db.execute("DELETE FROM power_analysis_table WHERE id='power'")
    assert db.execute("SELECT 1 FROM power_channel_references WHERE band_id='power'").fetchone() is None


@pytest.mark.parametrize('trigger', [True, False])
@pytest.mark.parametrize('deleted', [1, 3])
def test_power_dependencies_retire_transitively(db, trigger, deleted):
    if not trigger:
        db.execute('DROP TRIGGER power_reference_delete')
    db.execute(f'UPDATE {compact.CHANNELS} SET is_deleted=1 WHERE id=?', (deleted,))
    db.executescript(f"""
        CREATE TABLE {compact.ANNOTATIONS}(uuid TEXT,channel_id INTEGER);
        INSERT INTO {compact.ANNOTATIONS} VALUES('gone',6),('global',-1),('kept',4);
        CREATE TABLE annotation_parameters_table(uuid TEXT,name TEXT,type TEXT,value TEXT);
        INSERT INTO annotation_parameters_table VALUES('gone','note','string','obsolete');
    """)
    survivors = rewrite(db)
    expected = [4, 2] if deleted == 1 else [1, 4, 2]
    assert [row['id'] for row in survivors] == expected
    external_id = expected.index(4)
    assert refs(db) == [('external', 'other.pvfs', 0, 1, external_id, None)]
    assert [r[0] for r in db.execute('SELECT id FROM power_analysis_table')] == ['external']
    assert [tuple(r) for r in db.execute(f'SELECT * FROM {compact.ANNOTATIONS} ORDER BY uuid')] == [('global', -1), ('kept', external_id)]
    assert db.execute('SELECT COUNT(*) FROM annotation_parameters_table').fetchone()[0] == 0


@pytest.mark.parametrize('change', [
    "UPDATE power_channel_references SET source_id=99 WHERE band_id='power'",
    "UPDATE power_channel_references SET second_id=99 WHERE band_id='coherence'",
    "UPDATE power_channel_references SET source_uuid='bad' WHERE band_id='external'",
    "UPDATE power_channel_references SET source_uuid='00000000-0000-0000-0000-000000000001' WHERE band_id='power'",
    "UPDATE power_channel_references SET output_id=2 WHERE band_id='power'",
    "UPDATE power_channel_references SET band_id='missing' WHERE band_id='power'",
    "UPDATE experiment_channel_information_table SET comments='ANALYSIS_JSON:{}' WHERE id=3",
])
def test_bad_power_bindings_are_rejected_without_rewriting(db, change):
    db.execute(change)
    db.commit()
    before = list(db.iterdump())
    with pytest.raises(compact.CompactionError):
        rewrite(db)
    assert list(db.iterdump()) == before


@pytest.mark.parametrize('sql', [
    "CREATE TRIGGER power_reference_delete AFTER DELETE ON power_analysis_table BEGIN DELETE FROM power_channel_references; END",
    "CREATE TRIGGER power_reference_delete AFTER DELETE ON power_analysis_table BEGIN DELETE FROM power_channel_references WHERE band_id=OLD.id; DELETE FROM experiment_channel_information_table; END",
    "CREATE TRIGGER different_name AFTER DELETE ON power_analysis_table BEGIN DELETE FROM power_channel_references WHERE band_id=OLD.id; END",
])
def test_trigger_name_alone_is_not_trusted(db, sql):
    db.execute('DROP TRIGGER power_reference_delete')
    db.execute(sql)
    db.commit()
    before = list(db.iterdump())
    with pytest.raises(compact.CompactionError, match='triggers/views'):
        rewrite(db)
    assert list(db.iterdump()) == before


def test_empty_power_tables_and_known_trigger_are_allowed(db):
    db.execute('DELETE FROM power_analysis_table')
    db.execute(f'UPDATE {compact.CHANNELS} SET is_deleted=1 WHERE type=7')
    db.commit()
    assert [row['id'] for row in rewrite(db)] == [1, 2]


def test_unambiguous_legacy_power_definition(db):
    db.execute("DELETE FROM power_channel_references WHERE band_id='power'")
    db.execute(f"UPDATE {compact.CHANNELS} SET filename='input1_power' WHERE id=3")
    db.commit()
    assert [row['id'] for row in rewrite(db)] == [1, 3, 4, 5, 6, 2]
    assert db.execute("SELECT 1 FROM power_analysis_table WHERE id='power'").fetchone()


def test_ambiguous_legacy_power_definition_is_rejected(db):
    db.execute("DELETE FROM power_channel_references WHERE band_id='power'")
    db.commit()
    with pytest.raises(compact.CompactionError, match='legacy power band'):
        rewrite(db)
