"""Pinned, independently written old/current segmented recordings."""
import hashlib
import json
import math
from pathlib import Path
import zipfile
import os
import subprocess

import pytest
from sqlalchemy import text

from pvfs_tools.Core.pvfs_binding import HighTime
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile


@pytest.mark.parametrize('family', ['historical', 'current'])
def test_independent_segmented_fixture(tmp_path, family):
    fixtures = Path(__file__).with_name('fixtures')
    manifest = json.loads((fixtures / 'sirenia-segmented.json').read_text())
    before = {}
    with zipfile.ZipFile(fixtures / 'sirenia-segmented.zip') as archive:
        for name, info in manifest['files'].items():
            assert Path(name).name == name
            if not name.startswith(family):
                continue
            content = archive.read(name)
            assert hashlib.sha256(content).hexdigest() == info['sha256']
            (tmp_path / name).write_bytes(content)
            before[name] = info['sha256']
    data = PvfsDataFile(read_only=True)
    assert data.open(str(tmp_path / f'{family}.pvfs')), data.last_error
    assert (data.file_uuid is None) == (family == 'historical')
    assert [row.id for row in data.get_channels()] == [0]
    times, samples = data.open_channel_by_id(0).get_data(HighTime(1060, 0.), HighTime(1066, 0.))
    expected = manifest['expected_samples']
    assert [t.to_seconds() for t in times] == expected['times']
    assert len(samples) == len(expected['values'])
    for value, wanted in zip(samples, expected['values']):
        assert math.isnan(value) if wanted is None else value == wanted
    data.close()
    for name, digest in before.items():
        assert hashlib.sha256((tmp_path / name).read_bytes()).hexdigest() == digest


def test_optional_sirenia_reads_upgraded_historical_master(tmp_path):
    probe = os.environ.get('SIRENIA_PVFS_READER_PROBE')
    if not probe:
        pytest.skip('Set SIRENIA_PVFS_READER_PROBE to an independent Sirenia reader')
    fixtures = Path(__file__).with_name('fixtures')
    with zipfile.ZipFile(fixtures / 'sirenia-segmented.zip') as archive:
        for name in archive.namelist():
            assert Path(name).name == name
            if name.startswith('historical'):
                (tmp_path / name).write_bytes(archive.read(name))
    path = tmp_path / 'historical.pvfs'
    data = PvfsDataFile(str(path))
    assert data.is_open and data.file_uuid is None
    with data._database.session() as session:
        session.execute(text("UPDATE experiment_channel_information_table SET comments='upgraded' WHERE id=0"))
    data.flush()
    assert data.file_uuid is not None
    assert data.close()
    env = dict(os.environ, QT_QPA_PLATFORM='offscreen')
    if env.get('SIRENIA_PVFS_READER_BIN'):
        env['PATH'] = env['SIRENIA_PVFS_READER_BIN'] + os.pathsep + env['PATH']
    result = subprocess.run([probe, str(path), '1', '1060', '41'], env=env,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
