"""Read-only channel routing through a Sirenia segmented master.

The master owns channel visibility. Members retain their independent identity
and catalog. Acquisition/rollover and multi-container replacement are not exposed.
"""

from .pvfs_binding import HighTime
from .video_data_file import VideoDataFile


class SegmentedChannel:
    def __init__(self, recording, info):
        self._recording = recording
        self._info = info
        self._parts = []
        self._closed = False
        self.data_type = info.type
        for start, end, source, identity in recording._segments:
            row = source.get_channel_info_by_id(info.id)
            if row is None:
                # A channel appended after this segment's time range need not
                # have existed in that earlier member.
                if info.start_time is not None and info.start_time.to_seconds() >= end:
                    continue
                raise RuntimeError(f"Channel {info.id} missing from segment")
            if row.filename != info.filename or row.type != info.type:
                raise RuntimeError("Segment channel mapping does not match the master")
            channel = source.open_channel_by_id(info.id)
            self._parts.append((start, end, source, identity, channel))
        if not self._parts:
            raise RuntimeError("No segments contain this channel")
        self.is_video = isinstance(self._parts[0][4], VideoDataFile)
        if any(isinstance(part[4], VideoDataFile) != self.is_video for part in self._parts):
            raise RuntimeError("Inconsistent segmented channel types")

    def _check(self, source=None, identity=None):
        row = self._recording.get_channel_info_by_id(self._info.id)
        if self._closed or row is None or row.filename != self._info.filename:
            raise RuntimeError("Channel is closed, deleted or replaced")
        if identity is not None and source._pvfs.file_uuid != identity:
            raise RuntimeError("Segment identity changed")

    def get_data(self, start_time, end_time, max_points=-1):
        self._check()
        if self.is_video:
            raise TypeError("Use video frame access for this channel")
        times, values = [], []
        begin, finish = start_time.to_seconds(), end_time.to_seconds()
        for start, end, source, identity, channel in self._parts:
            if end <= begin or start > finish:
                continue
            self._check(source, identity)
            ts, vs = channel.get_data(HighTime.from_seconds(max(begin, start)),
                                      HighTime.from_seconds(min(finish, end)))
            for timestamp, value in zip(ts, vs):
                # Member ranges are half-open so rollover samples appear once.
                if start <= timestamp.to_seconds() < end:
                    times.append(timestamp)
                    values.append(value)
                    if 0 < max_points == len(times):
                        return times, values
        return times, values

    def get_frame_at_time(self, time):
        self._check()
        for start, end, source, identity, channel in self._parts:
            if start <= time.to_seconds() < end:
                self._check(source, identity)
                return channel.get_frame_at_time(time)
        return None

    def get_frame(self, index):
        self._check()
        if index < 0:
            return None
        for _, _, source, identity, channel in self._parts:
            self._check(source, identity)
            count = channel.get_frame_count()
            if index < count:
                return channel.get_frame(index)
            index -= count
        return None

    def get_frame_count(self):
        self._check()
        return sum(part[4].get_frame_count() for part in self._parts)

    def get_frame_rate(self):
        return self._parts[0][4].get_frame_rate()

    def get_frame_size(self):
        return self._parts[0][4].get_frame_size()

    def get_data_rate(self):
        return float(self._info.data_rate_float or self._info.data_rate)

    def get_start_time(self):
        return self._info.start_time

    def get_end_time(self):
        return self._info.end_time

    def close(self):
        self._closed = True

    def flush(self, synchronous=False):
        pass  # Members are read-only; the parent publishes master metadata.

    def append(self, *args, **kwargs):
        raise RuntimeError("Segmented acquisition is not supported")

    append_block = append
