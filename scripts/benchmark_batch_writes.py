"""Compare native PVFS recording with the frozen scalar and current batch writer.

Run using an environment importing this checkout (e.g. an editable install):
    python scripts/benchmark_batch_writes.py --output build/batch-throughput
Timings are unprofiled; readback/hash verification is outside the timed region.
Each variant writes a fresh recording using the same native library.
"""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import runpy
import statistics
import sys
import time
import tracemalloc
from types import MethodType

from pvfs_tools.Core import indexed_data_file, pvfs_binding
from pvfs_tools.Core.pvfs_binding import HighTime, PvfsFile
from pvfs_tools.Core.pvfs_data_file import PvfsDataFile

SCALAR_WRITE = runpy.run_path(str(Path(__file__).resolve().parents[1] /
                                "tests/_scalar_indexed_writer.py"))["_write_block_to_idat"]


def run(path, scalar, rate, blocks, channel_count, batch_samples=None, index_seconds=10, measure_memory=False):
    data = PvfsDataFile()
    assert data.create(str(path)), data.last_error
    channels = [data.create_channel(f"signal{i}", data_rate=rate, unit="uV")
                for i in range(channel_count)]
    assert all(ch is not None for ch in channels), data.last_error
    values = [[(i % 1000) / 4 - 100 + c for i in range(rate)] for c in range(channel_count)]
    for channel in channels:
        channel._header.timestamp_interval_seconds = index_seconds
        if scalar:
            channel._write_block_to_idat = MethodType(SCALAR_WRITE, channel)
    batches = [samples * blocks for samples in values]
    batch_samples = batch_samples or rate
    if measure_memory:
        tracemalloc.start()
    start, cpu = time.perf_counter(), time.process_time()
    try:
        for offset in range(0, rate * blocks, batch_samples):
            for channel, samples in zip(channels, batches):
                assert channel.append_block(HighTime.from_seconds(1000 + offset / rate), samples[offset:offset + batch_samples]) == 0
        append_seconds = time.perf_counter() - start
        peak = tracemalloc.get_traced_memory()[1] if measure_memory else None
        if measure_memory:
            tracemalloc.stop()
        data.flush(synchronous=True)
        assert data.close(), data.last_error
        elapsed, cpu = time.perf_counter() - start, time.process_time() - cpu
    finally:
        data.close()

    raw = PvfsFile.open(str(path), read_only=True)
    hashes = {}
    try:
        for name in sorted(raw.get_file_list()):
            if name.endswith((".index", ".idat")):
                handle = raw.fopen(name)
                try:
                    content = handle.read(handle.get_file_info().size)
                    hashes[name] = hashlib.sha256(content).hexdigest()
                finally:
                    handle.close()
    finally:
        raw.close()
    reader = PvfsDataFile(read_only=True)
    assert reader.open(str(path)), reader.last_error
    try:
        for i in range(channel_count):
            _, actual = reader.open_channel_by_id(i).get_data(HighTime(1000, 0.0), HighTime(1000 + blocks, 0.0))
            assert actual == values[i] * blocks
    finally:
        reader.close()
    return {"variant": "scalar" if scalar else "batch", "append_seconds": append_seconds,
            "through_close_seconds": elapsed, "cpu_seconds": cpu,
            "samples_per_channel": rate * blocks, "channel_hashes": hashes,
            "readback_ok": True, "peak_traced_append_bytes": peak}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rate", type=int, default=20000)
    parser.add_argument("--blocks", type=int, default=3)
    parser.add_argument("--channels", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument('--batch-samples', type=int, help='Samples supplied per append (default: one second)')
    parser.add_argument('--index-seconds', type=int, default=10)
    parser.add_argument('--measure-memory', action='store_true', help='Separate traced batch run; excludes timing comparisons')
    args = parser.parse_args()
    checkout = Path(__file__).resolve().parents[1] / "src/pvfs_tools/Core/indexed_data_file.py"
    if Path(indexed_data_file.__file__).read_text() != checkout.read_text():
        parser.error("Imported writer differs from this checkout; install this branch or set PYTHONPATH first")
    if min(args.rate, args.blocks, args.channels, args.repeats, args.index_seconds, args.batch_samples or args.rate) <= 0:
        parser.error("All counts and rates must be positive")
    args.output.mkdir(parents=True, exist_ok=False)
    results = []
    for repeat in range(args.repeats):
        for scalar in ([True, False] if repeat % 2 == 0 else [False, True]):
            result = run(args.output / f"{repeat}-{'scalar' if scalar else 'batch'}.pvfs",
                         scalar, args.rate, args.blocks, args.channels, args.batch_samples, args.index_seconds)
            result["repeat"] = repeat
            results.append(result)
            print(json.dumps({k: v for k, v in result.items() if k != "channel_hashes"}), flush=True)
    assert all(r["channel_hashes"] == results[0]["channel_hashes"] for r in results)
    summary = {variant: {key: statistics.median(r[key] for r in results if r["variant"] == variant)
                         for key in ("append_seconds", "through_close_seconds", "cpu_seconds")}
               for variant in ("scalar", "batch")}
    dll = Path(pvfs_binding._get_lib()._name)
    native_names = ('pvfs.dll', 'pvfs_wrapper.dll') if sys.platform == 'win32' else ('libpvfs.so', 'libpvfs_wrapper.so')
    memory = run(args.output / 'memory.pvfs', False, args.rate, args.blocks, args.channels,
                 args.batch_samples, args.index_seconds, True) if args.measure_memory else None
    report = {"python": sys.version, "platform": platform.platform(),
              "python_source": indexed_data_file.__file__, "native_library": str(dll),
              "native_sha256": hashlib.sha256(dll.read_bytes()).hexdigest(),
              "native_hashes": {name: hashlib.sha256((dll.parent / name).read_bytes()).hexdigest() for name in native_names},
              "writer_sha256": hashlib.sha256(Path(indexed_data_file.__file__).read_bytes()).hexdigest(),
              "batch_samples": args.batch_samples or args.rate, "index_seconds": args.index_seconds,
              "memory_run": memory,
              "rate_per_channel": args.rate, "channels": args.channels, "blocks": args.blocks,
              "repeats": args.repeats, "median": summary, "runs": results,
              "all_channel_streams_byte_identical": True}
    (args.output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
