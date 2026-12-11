"""Frozen pre-batching writer, used only as a format/performance reference."""
from typing import List
import struct
from pvfs_tools.Core.pvfs_binding import HighTime
from pvfs_tools.Core.CRC32 import CRC32

def _write_block_to_idat(self, start_time: HighTime, float_list: List[float]) -> int:
    """Write one block to the .idat file (C++ layout).

    Index file: one 44-byte timestamp entry with (start_time, data_location).
    Data file: [optional 4-byte CRC of previous block] [32-byte header] [N floats].
    data_location points to the start of the 32-byte header.
    float_list may be empty for an end-timestamp-only block (still creates index entry + 32-byte header).

    Args:
        start_time: Block start timestamp
        float_list: All float values in this block (may be empty for end-timestamp block)

    Returns:
        int: 0 on success, -1 on failure
    """
    if not self._data_file or not self._index_file:
        return -1
    try:
        # Reads and reopen leave the data cursor elsewhere; append always
        # starts at EOF. Historical end markers have an empty payload CRC.
        size = self._data_file.get_file_info().size
        self._data_file.seek(size)
        if size > 0 and self._pending_block_crc is None:
            if not self._indices:
                raise RuntimeError("Cannot append to unindexed data")
            begin = self._indices[-1].data_location + self.DATA_CHUNK_HEADER_SIZE_BEFORE_DATA
            self._data_file.seek(begin)
            crc = CRC32()
            remaining = size - begin
            if remaining < 0:
                raise RuntimeError("Invalid final data block")
            while remaining:
                block = self._data_file.read(min(remaining, 65536))
                if not block:
                    raise RuntimeError("Truncated final data block")
                crc.append_bytes(block)
                remaining -= len(block)
            self._pending_block_crc = crc.get_crc()
            self._data_file.seek(size)
        # 1) If not first block, write previous block's CRC to .idat (C++ order)
        if self._data_file.tell() > 0 and self._pending_block_crc is not None:
            self._data_file.fwrite_uint32(self._pending_block_crc)

        # 2) Write index entry (data_location = current .idat position = start of 32-byte header)
        if self._write_timestamp(start_time) < 0:
            return -1

        # 3) Write 32-byte block header: 8 marker, 8 sec, 8 subsec, 8 reserved
        for _ in range(8):
            self._data_file.fwrite_uint8(self.UNIQUE_MARKER_BYTE)
        self._data_file.fwrite_int64(start_time.seconds)
        self._data_file.fwrite_double(start_time.subseconds)
        self._data_file.fwrite_int64(0)  # reserved

        # 4) Write all floats and accumulate CRC for this block (written at start of next block)
        crc_calc = CRC32()
        for v in float_list:
            data_bytes = struct.pack('<f', v)
            crc_calc.append_bytes(data_bytes)
            if self._data_file.write(data_bytes, 4) != 4:
                raise RuntimeError("Failed to write sample")
        self._pending_block_crc = crc_calc.get_crc()
        self._data_file.flush()
        return 0
    except Exception as e:
        print(f"Error writing block to idat: {e}")
        return -1
