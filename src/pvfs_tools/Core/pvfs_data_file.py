"""
Python implementation of PVFSDataFile for PVFS file creation, opening, and closing.

This module provides a Python interface for creating, opening, and managing PVFS files,
similar to the C++ PVFSDataFile class but adapted for Python use.
"""

import os
import tempfile
import threading
import math
from sqlalchemy import text
import time
import uuid
import hashlib
from pathlib import Path
from typing import Optional, List, Dict, Any
from datetime import datetime

from .pvfs_binding import PvfsFile, HighTime
from .indexed_data_file import IndexedDataFile
from .video_data_file import VideoDataFile
from ..Database.database import ExperimentDatabase
from ..Database.models import ExperimentInformation, ChannelInformation

class PvfsDataFile:
    """Python implementation of PVFSDataFile for managing PVFS files.
    
    This class provides functionality for creating, opening, and managing PVFS files,
    including database management and channel access.
    """
    
    # Constants
    EXPERIMENT_DB_FILENAME = "experiment.db3"
    EXPERIMENT_DB_BACKUP_FILENAME = "experiment_backup.db3"
    LOCK_FILE_STRING = ".LOCK"
    
    def __init__(self, filename: str = "", read_only: bool = False):
        """Initialize the PVFS data file.
        
        Args:
            filename: Path to the PVFS file
            read_only: Whether to open in read-only mode
        """
        self._filename = filename
        self._filepath = ""
        self._read_only = read_only
        self._pvfs = None
        self._database = None
        self._indexed_data_files: Dict[int, IndexedDataFile] = {}
        self._video_files: Dict[int, VideoDataFile] = {}
        self._search_paths: List[Path] = []
        self._unique_id = str(uuid.uuid4())
        self._mutation_lock = threading.RLock()
        self._file_uuid = None
        self._saved_revisions = {}
        self._sources = {}
        self._segments = []
        self._ancestors = set()
        self.last_error = None
        self.recovery_directory = None
        self._temp_db_path: Optional[str] = None
        self._owns_temp_db: bool = False
        
        # Try to open the file if filename is provided
        if filename:
            if not self.open(filename):
                if not read_only and not os.path.exists(filename):
                    self.create(filename)
    
    def create(self, filename: str, block_size: int = 0x4000) -> bool:
        """Create a new PVFS file.
        
        Args:
            filename: Path to the PVFS file to create
            block_size: Block size for the PVFS file
            
        Returns:
            bool: True if successful, False otherwise
        """
        if self._read_only:
            raise RuntimeError("Cannot create file in read-only mode")
        
        # Close any existing file
        if not self.close():
            return False
        
        if not filename:
            return False
        
        try:
            # Create the PVFS file
            self._pvfs = PvfsFile.create(filename, block_size=block_size)
            if not self._pvfs:
                print("  - Failed to create PVFS file object")
                return False
            
            self._file_uuid = self._pvfs.initialize_file_uuid()
            # Create in-memory database (like the C++ implementation)
            pvfs_dir = Path(filename).parent
            temp_db_path = str((pvfs_dir / f"temp_{self._unique_id}.db3").absolute())

            self._database = ExperimentDatabase(filename=temp_db_path, in_memory=False)
            self._temp_db_path = temp_db_path
            self._owns_temp_db = True
            # Create DB file and tables (only once; second create() would try to remove
            # the file while it is open and fail)
            db_create_result = self._database.create(temp_db_path)
            if not db_create_result:
                print("  - Failed to create database")
                return False
            
            # Set file information before _save_database so temp files go next to PVFS
            file_path = Path(filename)
            self._filename = file_path.name
            self._filepath = str(file_path.absolute())
            
            # Write experiment.db3 and experiment_backup.db3 into the PVFS first so they
            # are the first two channels (required by standard PVFS layout)
            if not self._save_database():
                print("  - Failed to save initial database to PVFS")
                return False
            
            # Add the directory to search paths
            self.add_search_path(file_path.parent)
            
            return True
            
        except Exception as e:
            print(f"Error creating PVFS file: {e}")
            import traceback
            traceback.print_exc()
            return False
    
    def open(self, filename: str) -> bool:
        """Open an existing PVFS file.
        
        Args:
            filename: Path to the PVFS file to open
            
        Returns:
            bool: True if successful, False otherwise
        """
        if not filename:
            return False
        
        # Close any existing file
        if not self.close():
            return False
        
        try:
            with open(filename, 'rb') as header:
                prefix = header.read(8)
            if len(prefix) != 8 or prefix[:4] != b'PVFS' or prefix[4] == 5:
                raise RuntimeError("Unsupported PVFS recording signature/version (PVFC/PVF2 are not supported)")
            # Try to open the PVFS file
            self._pvfs = PvfsFile.open(filename, read_only=self._read_only)
            if not self._pvfs:
                return False
            
            # Set file information
            file_path = Path(filename)
            self._filename = file_path.name
            self._filepath = str(file_path.absolute())
            
            # Add the directory to search paths
            self.add_search_path(file_path.parent)
            
            self._file_uuid = self._pvfs.file_uuid
            if not self._load_database():
                raise RuntimeError("No valid experiment database found")
            self._database.get_channels(include_deleted=True)
            self._load_segments()
            if not self._open_channels(filename):
                raise RuntimeError("Cannot open every active channel")
            self.last_error = None
            return True
            
        except Exception as e:
            self.last_error = str(e)
            self._discard()
            return False
    
    def close(self):
        """Close the PVFS file and save all data."""
        def _try_remove(path, max_retries=5):
            for _ in range(max_retries):
                try:
                    if path is None:
                        return
                    p = Path(path) if isinstance(path, str) else path
                    if p.exists():
                        p.unlink()
                    return
                except OSError:
                    time.sleep(0.1)

        temp_db_path = self._temp_db_path
        temp_dir = Path(self._filepath).parent if self._filepath else Path.cwd()
        snapshot_path = temp_dir / f"temp_snapshot_{self._unique_id}.db3"
        unique_id = self._unique_id

        try:
            if self._database and self._pvfs:
                self.flush()

            # Release channel handles before the VFS so the native writer lock
            # is released by close(), even while this Python object stays alive.
            for channel in self._indexed_data_files.values():
                channel.close()
            self._indexed_data_files.clear()
            for video in self._video_files.values():
                video.close()
            self._video_files.clear()
            for source in self._sources.values():
                source.close()
            self._sources.clear()
            self._segments.clear()

            # Close the database first so temp files are released (required before remove on Windows)
            if self._database:
                self._database.close()
                self._database = None
            self._temp_db_path = None
            self._owns_temp_db = False

            # Remove temp DB and any leftover temp_snapshot (after DB closed so files are not locked)
            _try_remove(temp_db_path)
            _try_remove(snapshot_path)
            # Snapshot may have been created in cwd if _filepath was not set when _save_database ran
            _try_remove(Path.cwd() / f"temp_snapshot_{unique_id}.db3")

            # Close the PVFS file
            if self._pvfs:
                self._pvfs.close()
                self._pvfs = None

            self._file_uuid = None
            self._saved_revisions.clear()
            return True

        except Exception as e:
            # Retain the working database and handles for a retry; never delete
            # unsaved metadata after a flush error.
            print(f"Error closing PVFS file: {e}")
            import traceback
            traceback.print_exc()
            return False
    
    def flush(self, synchronous: bool = True) -> None:
        """Flush all data to disk.
        
        Args:
            synchronous: Whether to flush synchronously
        """
        if self._read_only:
            return
        metadata_channels = []
        # Flush indexed data files
        for indexed_file in self._indexed_data_files.values():
            if indexed_file:
                indexed_file.flush(synchronous)
        # Only edited streams contribute metadata updates. Merely opening a
        # historical file must not rewrite its channel type or original index.
        if self._database:
            changed_channels = False
            for channel_id, channel in self._indexed_data_files.items():
                if not getattr(channel, '_metadata_dirty', False):
                    continue
                changed_channels = True
                metadata_channels.append(channel)
                with self._database.session() as session:
                    start, end = channel.get_start_time(), channel.get_end_time()
                    session.execute(text("UPDATE experiment_channel_information_table SET start_time_seconds=:s, start_time_sub_seconds=:ss, end_time_seconds=:e, end_time_sub_seconds=:es WHERE id=:id"),
                                    dict(id=channel_id, s=start.seconds, ss=start.subseconds, e=end.seconds, es=end.subseconds))
            rows = self._database.get_channels(include_deleted=True)
            starts = [r.start_time for r in rows if r.start_time is not None and r.start_time.to_seconds() != 0]
            ends = [r.end_time for r in rows if r.end_time is not None]
            if starts and changed_channels:
                self._database.update_experiment_start_time(min(starts, key=lambda t: t.to_seconds()))
            if ends and changed_channels:
                self._database.update_experiment_end_time(max(ends, key=lambda t: t.to_seconds()))
        if not self._save_database(commit=synchronous):
            raise RuntimeError("Failed to save the PVFS database")
        for channel in metadata_channels:
            channel._metadata_dirty = False

    
    def _discard(self):
        """Release a failed open without saving any metadata or index changes."""
        previous = self._read_only
        self._read_only = True
        try:
            self.close()
        finally:
            self._read_only = previous

    def _require_writable(self):
        if not self._pvfs or self._read_only:
            raise RuntimeError("Recording is closed or read-only")
        if self.recovery_directory:
            raise RuntimeError("Recording requires recovery: " + self.recovery_directory)

    def _guard_channel(self, channel_id, stem):
        self._require_writable()
        row = self._database.get_channel_info_by_id(channel_id, include_deleted=True)
        if row is None or row.is_deleted or row.filename != stem:
            raise RuntimeError("Channel was deleted or its storage was replaced")

    def _publish_metadata(self, mutation):
        """Publish a metadata change; restore both old members on reported failure.

        This is not a power-loss transaction. If restoration itself fails, retain
        recovery snapshots and prohibit further writes.
        """
        self._require_writable()
        directory = Path(tempfile.mkdtemp(prefix='pvfs_recovery_', dir=Path(self._filepath).parent))
        working = directory / 'working.db3'
        members = [self.EXPERIMENT_DB_FILENAME, self.EXPERIMENT_DB_BACKUP_FILENAME]
        attempted = False
        saved_revisions = self._saved_revisions.copy()
        identity = self._pvfs.uuid_header()
        file_uuid = self._file_uuid
        try:
            (directory / 'uuid-header.bin').write_bytes(identity)
            self._database.save_to_file(str(working))
            for member in members:
                self._pvfs.extract(member, str(directory / member))
            result = mutation()
            attempted = True
            if not self._save_database():
                raise RuntimeError("Failed to publish recording metadata")
            return result
        except Exception as failure:
            try:
                if working.exists():
                    self._database.load_from_file(str(working))
                if attempted:
                    for member in members:
                        self._pvfs.overwrite(member, str(directory / member))
                        handle = self._pvfs.fopen(member)
                        try:
                            handle.flush(commit=True)
                        finally:
                            handle.close()
                    self._pvfs.uuid_header(identity)
                    self._file_uuid = file_uuid
                self._saved_revisions = saved_revisions
            except Exception as recovery:
                self.recovery_directory = str(directory)
                self._read_only = True
                raise RuntimeError(f"Metadata restoration failed; snapshots retained at {directory}: {recovery}") from failure
            raise
        finally:
            if self.recovery_directory != str(directory):
                for child in directory.iterdir():
                    child.unlink()
                directory.rmdir()

    def create_channel(self, channel_name: str, data_rate: float = 1.0,
                       data_type: int = 1, unit: str = "uV") -> Optional[IndexedDataFile]:
        """Append a channel with a persistent, never-reused numeric ID."""
        with self._mutation_lock:
            candidate = None
            try:
                self._require_writable()
                self.flush()
                rows = self._database.get_channels(include_deleted=True)
                if not channel_name or '\x00' in channel_name or any(row.name == channel_name for row in rows):
                    raise ValueError("Channel name is empty or reserved")
                channel_id = self._database.next_channel_id()
                stem = channel_name + str(channel_id)
                self._check_storage_available(stem)
                candidate = IndexedDataFile(self._pvfs, stem, create=True, channel_name=channel_name)
                candidate.set_data_rate(data_rate)
                candidate._header.data_type = data_type
                candidate.write_header()
                candidate.flush(True)
                info = ChannelInformation(name=channel_name, id=channel_id, type=data_type,
                    filename=stem, unit=unit, data_rate=int(data_rate), data_rate_float=str(data_rate),
                    device_name="test:000", pvfs_filename="", comments=f"Channel {channel_name}",
                    start_time=HighTime(0, 0.0), end_time=HighTime(0, 0.0), low_range="-50.0", high_range="50.0")
                self._publish_metadata(lambda: self._database.add_channel_info(info))
                candidate._write_guard = lambda: self._guard_channel(channel_id, stem)
                self._indexed_data_files[channel_id] = candidate
                return candidate
            except Exception as error:
                if candidate:
                    candidate.close()
                self.last_error = str(error)
                return None

    def _check_storage_available(self, stem):
        names = [stem + ext for ext in ('.index', '.idat', '_index', '_frames')]
        if any(len(name.encode('utf-8')) >= 256 for name in names):
            raise ValueError("PVFS member name is too long")
        reserved = {row.filename for row in self._database.get_channels(include_deleted=True)}
        if stem in reserved:
            raise ValueError("Channel storage is reserved")
        for source in [self._pvfs] + [source._pvfs for source in self._sources.values()]:
            present = set(source.get_file_list())
            if any(name in present for name in names):
                raise ValueError("Channel storage already exists")
        for source in self._sources.values():
            if stem in {row.filename for row in source.get_channels(include_deleted=True)}:
                raise ValueError("Channel storage is reserved in a member catalog")

    def _open_source(self, filename):
        requested = Path(filename)
        candidates = [requested] if requested.is_absolute() else [Path(self._filepath).parent / requested]
        candidates += [folder / requested.name for folder in self._search_paths]
        path = next((p.resolve() for p in candidates if p.is_file()), None)
        if path is None:
            raise FileNotFoundError(f"Missing recording member: {filename}")
        if path == Path(self._filepath).resolve() or path in self._ancestors:
            raise RuntimeError("Cyclic recording ownership")
        if path not in self._sources:
            source = PvfsDataFile(read_only=True)
            source._ancestors = self._ancestors | {Path(self._filepath).resolve()}
            if not source.open(str(path)):
                raise RuntimeError(f"Cannot open {path}: {source.last_error}")
            self._sources[path] = source
        return self._sources[path]

    def _load_segments(self):
        with self._database.session() as session:
            if not session.execute(text("SELECT 1 FROM sqlite_master WHERE name='experiment_file_time_segment_table'")).first():
                return
            rows = session.execute(text("SELECT * FROM experiment_file_time_segment_table")).mappings().all()
        segments = []
        for row in rows:
            start = row['start_time_seconds'] + float(row['start_time_sub_seconds'])
            end = row['end_time_seconds'] + float(row['end_time_sub_seconds'])
            if not math.isfinite(start) or not math.isfinite(end) or end <= start:
                raise RuntimeError("Invalid segment time range")
            expected = row.get('header_file_uuid')
            if expected is None:
                expected = row.get('file_uuid')
            identity = uuid.UUID(expected) if expected is not None else None
            if identity is not None and identity.int == 0:
                raise RuntimeError("Invalid segment UUID")
            source = self._open_source(row['filename'])
            if identity is not None and source.file_uuid != identity:
                raise RuntimeError("Segment UUID does not match its manifest")
            segments.append((start, end, source, identity))
        segments.sort(key=lambda item: item[0])
        if any(left[1] > right[0] for left, right in zip(segments, segments[1:])):
            raise RuntimeError("Overlapping segment ranges")
        self._segments = segments

    def get_channels(self, include_deleted=False):
        return self._database.get_channels(include_deleted) if self._database else []

    def get_channel_names(self, include_deleted=False) -> List[str]:
        return self._database.get_channel_names(include_deleted) if self._database else []

    def get_channel_info(self, channel_name: str, include_deleted=False):
        return self._database.get_channel_info(channel_name, include_deleted) if self._database else None

    def get_channel_info_by_id(self, channel_id: int, include_deleted=False):
        return self._database.get_channel_info_by_id(channel_id, include_deleted) if self._database else None

    def open_channel(self, channel_name: str):
        row = self.get_channel_info(channel_name)
        return self.open_channel_by_id(row.id) if row else None

    def open_channel_by_id(self, channel_id: int):
        row = self.get_channel_info_by_id(channel_id, include_deleted=True)
        if row is None:
            return None
        if row.is_deleted:
            raise RuntimeError(f"Channel {channel_id} is deleted")
        cached = self._indexed_data_files.get(channel_id) or self._video_files.get(channel_id)
        if cached:
            return cached
        source = self._pvfs
        if row.pvfs_filename:
            owner = self._open_source(row.pvfs_filename)
            # IDs are local to each recording. Legacy external references store
            # the owner filename and storage stem, not the owner's numeric ID.
            matches = [item for item in owner.get_channels() if item.filename == row.filename]
            if len(matches) != 1 or matches[0].type != row.type:
                raise RuntimeError("External channel mapping does not match")
            source = owner._pvfs
        members = set(source.get_file_list())
        stem = row.filename
        if stem + '.index' in members and stem + '.idat' in members:
            channel = IndexedDataFile(source, stem, channel_name=row.name)
            if not channel._index_file or not channel._data_file:
                raise RuntimeError(f"Cannot open channel {channel_id}")
            channel.data_type = row.type  # Runtime type; leave the stored header unchanged.
            channel._write_guard = lambda: self._guard_channel(channel_id, stem)
            self._indexed_data_files[channel_id] = channel
        elif stem + '_index' in members and stem + '_frames' in members:
            channel = VideoDataFile(source, stem)
            self._video_files[channel_id] = channel
        elif self._segments and not row.pvfs_filename:
            from .segmented_data_file import SegmentedChannel
            channel = SegmentedChannel(self, row)
            self._indexed_data_files[channel_id] = channel
        else:
            raise RuntimeError(f"Missing or unsupported storage for channel {channel_id}: {stem}")
        return channel

    def delete_channel(self, channel_id: int, *, expected_storage=None):
        return self.delete_channels([channel_id], expected_storage=expected_storage)

    def delete_channels(self, channel_ids, *, expected_storage=None):
        """Hide channels without removing rows, names, payloads or annotations.

        expected_storage maps IDs to previously observed stems, protecting stale selections.
        """
        with self._mutation_lock:
            self._require_writable()
            targets = {}
            for channel_id in channel_ids:
                row = self.get_channel_info_by_id(channel_id, include_deleted=True)
                if row is None:
                    raise ValueError(f"Unknown channel ID: {channel_id}")
                stem = expected_storage[channel_id] if expected_storage is not None else row.filename
                if stem != row.filename:
                    raise RuntimeError("Selected channel storage has changed")
                targets[channel_id] = stem
            if not targets or all(self.get_channel_info_by_id(i, True).is_deleted for i in targets):
                return True
            self.flush()
            self._publish_metadata(lambda: self._database.mark_channels_deleted(targets))
            for channel_id in targets:
                channel = self._indexed_data_files.pop(channel_id, None) or self._video_files.pop(channel_id, None)
                if channel:
                    channel.close()
            return True

    def replace_channel(self, channel_id, start_time, values, *, expected_storage=None):
        """Stage scalar samples, then publish a new storage stem at the same ID.

        Old members remain allocated. Physical compaction is a separate operation.
        Segmented/external payload replacement is deliberately unsupported.
        """
        with self._mutation_lock:
            self._require_writable()
            row = self.get_channel_info_by_id(channel_id)
            if row is None or row.pvfs_filename or self._segments or channel_id in self._video_files:
                raise ValueError("Replacement requires a local active indexed channel")
            if expected_storage is not None and row.filename != expected_storage:
                raise RuntimeError("Selected channel storage has changed")
            self.flush()
            stem = 'pypvfs_' + uuid.uuid4().hex
            self._check_storage_available(stem)
            candidate = None
            try:
                candidate = IndexedDataFile(self._pvfs, stem, create=True, channel_name=row.name)
                candidate.set_data_rate(float(row.data_rate_float or row.data_rate))
                candidate._header.data_type = row.type
                if candidate.append_block(start_time, values) != 0:
                    raise RuntimeError("Failed to stage channel samples")
                candidate.flush(True)
                def publish():
                    self._guard_channel(channel_id, row.filename)
                    return self._database.archive_and_replace_channel(channel_id, row.filename,
                        stem, candidate.get_start_time(), candidate.get_end_time())
                self._publish_metadata(publish)
                candidate._metadata_dirty = False
            except Exception:
                if candidate:
                    candidate.close()
                raise
            old = self._indexed_data_files.pop(channel_id, None)
            if old:
                old.close()
            candidate._write_guard = lambda: self._guard_channel(channel_id, stem)
            self._indexed_data_files[channel_id] = candidate
            return candidate

    @property
    def file_uuid(self):
        return self._file_uuid

    def set_experiment_info(self, name: str, description: str = "", 
                           start_time: Optional[HighTime] = None,
                           end_time: Optional[HighTime] = None) -> bool:
        """Set experiment information.
        
        Args:
            name: Name of the experiment
            description: Description of the experiment
            start_time: Start time of the experiment
            end_time: End time of the experiment
            
        Returns:
            bool: True if successful, False otherwise
        """
        if not self._database or self._read_only:
            return False
        
        try:
            experiment_info = ExperimentInformation(
                id=self._unique_id,
                name=name,
                description=description,
                start_time=start_time or HighTime(datetime.now().timestamp()),
                end_time=end_time
            )
            
            return self._database.set_information(experiment_info)
            
        except Exception as e:
            print(f"Error setting experiment info: {e}")
            return False
    
    def set_device_preferences(self, preferences: list[dict]) -> bool:
        """Populate the ``device_preferences_table`` with configuration rows.

        *preferences* is a list of dicts, each with keys
        ``name``, ``type``, ``value``, ``ProductNumber``, ``SerialNumber``.
        """
        if not self._database or self._read_only:
            return False
        try:
            return self._database.set_device_preferences(preferences)
        except Exception as e:
            print(f"Error setting device preferences: {e}")
            return False

    def get_experiment_info(self) -> Optional[ExperimentInformation]:
        """Get experiment information.
        
        Returns:
            ExperimentInformation: Experiment information, or None if not available
        """
        if not self._database:
            return None
        
        try:
            return self._database.get_information()
        except Exception as e:
            print(f"Error getting experiment info: {e}")
            return None
    
    def add_search_path(self, path: Path) -> None:
        """Add a search path for external files.
        
        Args:
            path: Path to add to search list
        """
        if path not in self._search_paths:
            self._search_paths.append(path)
    
    def _load_database(self) -> bool:
        # Only a missing primary permits the historical-name/backup fallback.
        # Corruption in an existing primary must not silently select stale metadata.
        members = set(self._pvfs.get_file_list())
        names = [self.EXPERIMENT_DB_FILENAME, f"{Path(self._filename).stem}.db3",
                 f"{self._filename}.db3", self.EXPERIMENT_DB_BACKUP_FILENAME]
        member = next((name for name in names if name in members), None)
        if member is None:
            return False
        descriptor, self._temp_db_path = tempfile.mkstemp(prefix='pypvfs_', suffix='.db3')
        os.close(descriptor)
        self._owns_temp_db = True
        self._pvfs.extract(member, self._temp_db_path)
        if os.path.getsize(self._temp_db_path) == 0:
            return False
        self._database = ExperimentDatabase(filename=self._temp_db_path)
        with self._database.session() as session:
            if session.execute(text("PRAGMA integrity_check")).scalar() != 'ok':
                return False
        # Establish the loaded state without normalizing historical member names or
        # repairing an intentionally independent backup on a no-op writable open.
        with tempfile.TemporaryDirectory(prefix='pvfs_revision_') as directory:
            snapshot = Path(directory) / 'snapshot.db3'
            self._database.save_to_file(str(snapshot))
            revision = self._snapshot_revision(snapshot)
        self._saved_revisions = {name: (revision, True) for name in
                                (self.EXPERIMENT_DB_FILENAME, self.EXPERIMENT_DB_BACKUP_FILENAME)}
        return True

    @staticmethod
    def _snapshot_revision(path):
        # SQLite backup includes schema, triggers, views, direct SQL edits and WAL.
        # Hash the snapshot, not a connection-local change counter (pool unsafe).
        digest = hashlib.sha256()
        with open(path, 'rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(block)
        return digest.digest()

    def _save_database(self, targets: Optional[list[str]] = None, *, commit: bool = True, force: bool = False) -> bool:
        """Replace primary then backup from one snapshot, stopping on the first failure."""
        if self._read_only:
            return True
        if not self._pvfs or not self._database:
            return False
        targets = targets or [self.EXPERIMENT_DB_FILENAME, self.EXPERIMENT_DB_BACKUP_FILENAME]
        # 1) Make the working DB durable, then produce a snapshot file (same dir as PVFS)
        temp_dir = Path(self._filepath).parent if self._filepath else Path.cwd()
        snapshot_path = str(temp_dir / f"temp_snapshot_{self._unique_id}.db3")
        original_identity = None
        previous_uuid = self._file_uuid
        try:
            if not self._database.save_to_file(snapshot_path):
                return False
            if os.path.getsize(snapshot_path) == 0:
                return False
            revision = self._snapshot_revision(snapshot_path)
            changed = force or any(self._saved_revisions.get(name, (None, False))[0] != revision for name in targets)
            if changed and self._file_uuid is None:
                original_identity = self._pvfs.uuid_header()
                self._file_uuid = self._pvfs.initialize_file_uuid()

            # Serialize both replacements with channel operations using the same
            # native lock. Keep the snapshot until the core has read both copies.
            self._pvfs.lock()
            try:
                for name in targets:
                    saved, durable = self._saved_revisions.get(name, (None, False))
                    if force or saved != revision:
                        if self._pvfs.overwrite(name, snapshot_path, lock=False) != 0:
                            raise RuntimeError('Failed to replace database snapshot')
                        durable = False
                    if commit and not durable:
                        handle = self._pvfs.fopen(name)
                        try:
                            if handle.flush(commit=True) != 0:
                                raise RuntimeError('Failed to commit database snapshot')
                        finally:
                            handle.close()
                        durable = True
                    self._saved_revisions[name] = (revision, durable)
                return True
            finally:
                self._pvfs.unlock()
        except Exception as e:
            if original_identity is not None:
                try:
                    self._pvfs.uuid_header(original_identity)
                    self._file_uuid = previous_uuid
                    # Retrying must also retry identity publication, even if one
                    # metadata member was successfully written before the failure.
                    self._saved_revisions.clear()
                except Exception as recovery:
                    directory = Path(tempfile.mkdtemp(prefix='pvfs_recovery_', dir=temp_dir))
                    (directory / 'uuid-header.bin').write_bytes(original_identity)
                    if Path(snapshot_path).exists():
                        import shutil
                        shutil.copyfile(snapshot_path, directory / 'pending.db3')
                    self.recovery_directory = str(directory)
                    self._read_only = True
                    raise RuntimeError(f'Identity restoration failed; recovery retained at {directory}: {recovery}') from e
            print(f"Error saving PVFS database: {e}")
            return False
        finally:
            try:
                os.remove(snapshot_path)
            except OSError:
                pass

    
    def _open_channels(self, filename: str) -> bool:
        """Open all channels in the PVFS file.
        
        Args:
            filename: Path to the PVFS file
            
        Returns:
            bool: True if successful, False otherwise
        """
        for row in self.get_channels():
            if self.open_channel_by_id(row.id) is None:
                return False
        return True
    
    def __enter__(self):
        """Context manager entry."""
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.close()
    
    @property
    def filename(self) -> str:
        """Get the filename."""
        return self._filename
    
    @property
    def filepath(self) -> str:
        """Get the full filepath."""
        return self._filepath
    
    @property
    def is_read_only(self) -> bool:
        """Check if file is opened in read-only mode."""
        return self._read_only
    
    @property
    def is_open(self) -> bool:
        """Check if file is open."""
        return self._pvfs is not None
