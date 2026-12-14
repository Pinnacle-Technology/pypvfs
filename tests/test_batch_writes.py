"""Batch payloads must preserve the scalar writer's bytes and failure contract."""
from pathlib import Path
import runpy
import struct
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from pvfs_tools.Core.CRC32 import CRC32
from pvfs_tools.Core.indexed_data_file import IndexedDataFile
from pvfs_tools.Core.pvfs_binding import HighTime, PvfsFile

SCALAR_WRITE = runpy.run_path(str(Path(__file__).with_name("_scalar_indexed_writer.py")))["_write_block_to_idat"]
SPECIAL = [0.0, -0.0, float("inf"), -float("inf"), float("nan"),
           struct.unpack("<f", bytes.fromhex("4523c1ff"))[0],
           2.0**-149, (2.0 - 2.0**-23) * 2.0**127,
           1.0 + 2.0**-24, -1.0 - 2.0**-24]


def scalar_bytes(values):
    return b"".join(struct.pack("<f", v) for v in values)


def fake_channel():
    handle = Mock()
    handle.get_file_info.return_value = SimpleNamespace(size=0)
    handle.tell.return_value = 0
    handle.write.side_effect = lambda payload, size: size
    handle.fwrite_uint8.return_value = 1
    handle.fwrite_int64.return_value = 8
    handle.fwrite_double.return_value = 8
    channel = SimpleNamespace(_data_file=handle, _index_file=object(),
                              _pending_block_crc=None, _write_timestamp=lambda stamp: 0,
                              UNIQUE_MARKER_BYTE=IndexedDataFile.UNIQUE_MARKER_BYTE)
    return channel, handle


@pytest.mark.parametrize("values", [[], [1.25], SPECIAL, [i / 7 for i in range(20000)]])
def test_one_payload_write_with_scalar_float_bytes_and_crc(values):
    channel, handle = fake_channel()
    assert IndexedDataFile._write_block_to_idat(channel, HighTime(1000, 0.0), values) == 0
    expected = scalar_bytes(values)
    if expected:
        handle.write.assert_called_once_with(expected, len(expected))
    else:
        handle.write.assert_not_called()  # The final marker has no sample payload.
    assert channel._pending_block_crc == CRC32.calculate_crc32(expected)
    handle.flush.assert_called_once_with()


@pytest.mark.parametrize("result", [-1, 0, 11])
def test_failed_or_short_payload_write_is_not_accepted(result):
    channel, handle = fake_channel()
    handle.write.side_effect = None
    handle.write.return_value = result
    assert IndexedDataFile._write_block_to_idat(channel, HighTime(1000, 0.0), [1, 2, 3]) == -1
    assert channel._pending_block_crc is None
    handle.flush.assert_not_called()


def test_float32_overflow_still_fails_instead_of_becoming_infinity():
    channel, handle = fake_channel()
    assert IndexedDataFile._write_block_to_idat(channel, HighTime(1000, 0.0), [1e300]) == -1
    handle.write.assert_not_called()
    assert channel._pending_block_crc is None


def select_writer(channel, scalar):
    if scalar:
        channel._write_block_to_idat = MethodType(SCALAR_WRITE, channel)


def write_reopened_recording(path, block_size, first_scalar, second_scalar, finalize):
    rate = 2048
    first = (SPECIAL + [i / 7 for i in range(10)]) * 225  # Multiple index/native blocks.
    second = [i / 11 for i in range(1031)]
    vfs = PvfsFile.create(str(path), block_size)
    channel = None
    try:
        channel = IndexedDataFile(vfs, "signal", create=True)
        channel.set_data_rate(rate)
        channel._header.timestamp_interval_seconds = 1
        select_writer(channel, first_scalar)
        assert channel.append_block(HighTime(1000, 0.0), first) == 0
        if finalize:
            channel.flush()  # Also test reopening a historical empty end marker.
    finally:
        if channel:
            channel.close()
        vfs.close()

    vfs = PvfsFile.open(str(path))
    channel = None
    try:
        channel = IndexedDataFile(vfs, "signal")
        select_writer(channel, second_scalar)
        # Leave the cursor in the middle of old data before appending.
        channel.get_data(HighTime(1000, 0.0), HighTime(1000, 0.25))
        stamp = HighTime.from_seconds(1000 + len(first) / rate)
        assert channel.append_block(stamp, second) == 0
        channel.flush()
    finally:
        if channel:
            channel.close()
        vfs.close()

    vfs = PvfsFile.open(str(path), read_only=True)
    channel = None
    try:
        assert vfs.file_uuid is None  # Original container without UUID metadata.
        channel = IndexedDataFile(vfs, "signal")
        timestamps, values = channel.get_data(HighTime(1000, 0.0), HighTime(1010, 0.0))
        assert scalar_bytes(values) == scalar_bytes(first + second)
        assert [t.to_seconds() for t in timestamps] == [1000 + i / rate for i in range(len(values))]
        result = []
        for suffix in (".index", ".idat"):
            handle = vfs.fopen("signal" + suffix)
            try:
                result.append(handle.read(handle.get_file_info().size))
            finally:
                handle.close()
        return result
    finally:
        if channel:
            channel.close()
        vfs.close()


@pytest.mark.parametrize("block_size", [4096, 524288])
@pytest.mark.parametrize("finalize", [False, True])
def test_native_streams_identical_and_append_interoperates_with_scalar_writer(tmp_path, block_size, finalize):
    baseline = write_reopened_recording(tmp_path / "scalar.pvfs", block_size, True, True, finalize)
    for name, first_scalar, second_scalar in [("batch", False, False),
                                               ("old_then_batch", True, False),
                                               ("batch_then_old", False, True)]:
        actual = write_reopened_recording(tmp_path / (name + ".pvfs"), block_size,
                                          first_scalar, second_scalar, finalize)
        assert actual == baseline, name  # Complete index/header/payload/CRC/end-marker bytes.
