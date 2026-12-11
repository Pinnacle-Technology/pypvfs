"""Run checkout tests with an explicitly selected, freshly built native pair.

Example: python scripts/run_checkout_tests.py --native-dir build/lifecycle-port-runtime/pvfs_tools/Core
Remaining arguments are passed to pytest. The installed Python package is untouched.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--native-dir', type=Path, required=True)
    args, pytest_args = parser.parse_known_args()
    root = Path(__file__).resolve().parents[1]
    (root / 'build').mkdir(exist_ok=True)
    runtime = Path(tempfile.mkdtemp(prefix='checkout-tests-', dir=root / 'build'))
    shutil.copytree(root / 'src/pvfs_tools', runtime / 'pvfs_tools',
                    ignore=shutil.ignore_patterns('__pycache__', '*.dll', '*.so', '*.lib', '*.exp', 'build*'))
    # Historical tests write beside __file__; isolate those outputs as well.
    legacy_fixtures = {'sine.pvfs', 'experiment_1.pvfs', 'video.pvfs', 'test.db3', 'test.edf'}
    def ignore_test_outputs(directory, names):
        return [name for name in names if name == '__pycache__' or name.startswith('temp_')
                or (Path(directory) == root / 'tests' and Path(name).suffix in {'.pvfs', '.db3', '.edf'}
                    and name not in legacy_fixtures)]
    shutil.copytree(root / 'tests', runtime / 'tests', ignore=ignore_test_outputs)
    native = args.native_dir.resolve()
    names = ('pvfs.dll', 'pvfs_wrapper.dll') if os.name == 'nt' else ('libpvfs.so', 'libpvfs_wrapper.so')
    for name in names:
        if not (native / name).is_file():
            parser.error(f'Missing native library: {native / name}')
    for source in native.glob('*.dll' if os.name == 'nt' else '*.so'):
        shutil.copy2(source, runtime / 'pvfs_tools/Core' / source.name)
    for name in names:
        print(name, hashlib.sha256((native / name).read_bytes()).hexdigest(), flush=True)
    print('Checkout runtime:', runtime, flush=True)
    env = dict(os.environ, PVFS_TEST_NATIVE_DIR=str(runtime / 'pvfs_tools/Core'), PVFS_CHECKOUT_ROOT=str(root))
    # -S prevents an existing scikit-build editable .pth finder from taking
    # precedence over the staged package. Retain dependency paths without
    # executing site hooks again in the child process.
    paths = [str(runtime), *[p for p in sys.path if p]]
    bootstrap = 'import json,sys; sys.path[:0]=json.loads(sys.argv[1]); import pytest; raise SystemExit(pytest.main(sys.argv[2:]))'
    pytest_args = pytest_args or ['-q', '--tb=short']
    has_paths = any(arg.replace('\\', '/').startswith('tests/') or arg == 'tests' for arg in pytest_args)
    pytest_args = [str(runtime / arg.split('::')[0]) + ('::' + arg.split('::', 1)[1] if '::' in arg else '')
                   if arg.replace('\\', '/').startswith('tests/') or arg == 'tests' else arg for arg in pytest_args]
    if not has_paths:
        pytest_args.append(str(runtime / 'tests'))
    return subprocess.call([sys.executable, '-S', '-c', bootstrap, json.dumps(paths),
                            '--require-checkout', *pytest_args], cwd=root, env=env)


if __name__ == '__main__':
    raise SystemExit(main())
