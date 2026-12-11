"""Explicit provenance checks for checkout and independent-reader release runs."""
import importlib
import os
from pathlib import Path

import pytest


def pytest_addoption(parser):
    parser.addoption('--require-checkout', action='store_true', help='Reject installed/stale Python sources')
    parser.addoption('--require-sirenia-probe', action='store_true', help='Fail if the independent reader is unavailable')


def pytest_configure(config):
    if config.getoption('--require-checkout'):
        root = Path(os.environ.get('PVFS_CHECKOUT_ROOT', Path(__file__).resolve().parents[1])) / 'src/pvfs_tools'
        for source in root.rglob('*.py'):
            if '__pycache__' in source.parts:
                continue
            relative = source.relative_to(root).with_suffix('')
            parts = list(relative.parts)
            if parts[-1] == '__init__':
                parts.pop()
            module = importlib.import_module('.'.join(['pvfs_tools'] + parts))
            if Path(module.__file__).read_bytes() != source.read_bytes():
                raise pytest.UsageError(f'Imported source differs from checkout: {module.__file__}')
        from pvfs_tools.Core import pvfs_binding
        library = Path(pvfs_binding._get_lib()._name)
        expected = os.environ.get('PVFS_TEST_NATIVE_DIR')
        if expected and library.parent.resolve() != Path(expected).resolve():
            raise pytest.UsageError(f'Loaded native library outside staged runtime: {library}')
    if config.getoption('--require-sirenia-probe'):
        probe = os.environ.get('SIRENIA_PVFS_READER_PROBE', '')
        if not probe or not Path(probe).is_file():
            raise pytest.UsageError('Set SIRENIA_PVFS_READER_PROBE to an independent Sirenia reader')
