"""
Python implementation of the Experiment Database system.
This package provides a Python interface to the experiment database system,
replacing the original C++/Qt implementation.
"""

import sqlite3
import os
from pathlib import Path
from datetime import datetime
import json
from typing import List, Optional, Dict, Any
from .models import ExperimentInformation, ExperimentChannelInformation, ChannelInformation, Annotation
from ..Core.pvfs_binding import HighTime
from .exceptions import DatabaseError, DatabaseConnectionError, TableError
from contextlib import contextmanager, closing

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.exc import SQLAlchemyError

class ExperimentDatabase:
    """Main database class for managing experiment data."""
    
    DEFAULT_FILENAME = "experiment.db"
    ALL_CHANNELS = -1

    def __init__(self, filename: Optional[str] = None, in_memory: bool = False):
        """Initialize the database connection.
        
        Args:
            filename: Path to the database file. If None, uses DEFAULT_FILENAME.
            in_memory: If True, creates an in-memory database. If False, uses file-based storage.
        """
        self.filename = filename or self.DEFAULT_FILENAME
        self.in_memory = in_memory
        self._engine = None
        self._Session = None
        self._setup_database()

    def _setup_database(self):
        """Set up the database connection and create tables if they don't exist."""
        try:
            if self.in_memory:
                # Use SQLite in-memory database
                self._engine = create_engine('sqlite:///:memory:')
                self._Session = sessionmaker(bind=self._engine)
                self._create_tables()
            else:
                # Use file-based database
                self._engine = create_engine(f"sqlite:///{self.filename}")
                self._Session = sessionmaker(bind=self._engine)
                # Only create tables if the database is new (empty)
                if not os.path.exists(self.filename) or os.path.getsize(self.filename) == 0:
                    self._create_tables()
                # Keep extracted working databases self-contained. Snapshot
                # publication also supports WAL via SQLite's backup API.
                with self._engine.connect() as conn:
                    conn.execute(text("PRAGMA journal_mode=DELETE"))
                    conn.commit()
        except SQLAlchemyError as e:
            raise DatabaseConnectionError(f"Failed to connect to database: {e}")

    def _schema_ddl(self):
        """Return the CREATE TABLE IF NOT EXISTS statements for the standard schema.
        Matches the 14-table layout of standard PVFS (e.g. sine.pvfs) so generated DBs
        are structurally compatible.
        """
        # Column names and order match C++ base (working/experiment_source/*.cpp).
        # No separate id column; first column is experiment_id (varChar in C++).
        return [
            """
            CREATE TABLE IF NOT EXISTS experiment_information_table (
                experiment_id TEXT,
                animal_id TEXT,
                researcher TEXT,
                start_time_seconds INTEGER,
                start_time_sub_seconds REAL,
                end_time_seconds INTEGER,
                end_time_sub_seconds REAL,
                timezone INTEGER,
                is_dst INTEGER,
                comments TEXT,
                num_channels INTEGER
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS experiment_channel_information_table (
                name TEXT NOT NULL,
                id INTEGER,
                type INTEGER,
                filename TEXT,
                comments TEXT,
                unit TEXT,
                data_rate INTEGER,
                data_rate_float REAL,
                start_time_seconds INTEGER,
                start_time_sub_seconds REAL,
                end_time_seconds INTEGER,
                end_time_sub_seconds REAL,
                device_name TEXT,
                pvfs_filename TEXT,
                low_range REAL,
                high_range REAL
            )
            """,
            "CREATE TABLE IF NOT EXISTS annotation_parameters_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS annotation_types (id INTEGER PRIMARY KEY)",
            """CREATE TABLE IF NOT EXISTS device_preferences_table (
                name TEXT,
                type TEXT,
                value TEXT,
                ProductNumber INTEGER,
                SerialNumber INTEGER
            )""",
            "CREATE TABLE IF NOT EXISTS experiment_annotation_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS experiment_artifacts (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS experiment_channel_parameters_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS experiment_extra_parameters_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS experiment_file_time_segment_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS group_housing_zones_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS object_events_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS object_properties_table (id INTEGER PRIMARY KEY)",
            "CREATE TABLE IF NOT EXISTS view_table (id INTEGER PRIMARY KEY)",
        ]

    def _create_tables(self):
        """Create database tables if they don't exist. Schemas match the base (sine.pvfs) format."""
        with self._engine.connect() as conn:
            for ddl in self._schema_ddl():
                conn.execute(text(ddl))
            conn.commit()

    def _create_tables_on_engine(self, engine):
        """Create schema on an arbitrary engine (e.g. destination in save_to_file)."""
        with engine.connect() as conn:
            for ddl in self._schema_ddl():
                conn.execute(text(ddl))
            conn.commit()

    def set_information(self, information: ExperimentInformation) -> bool:
        """Set experiment information. Uses base (sine.pvfs) column names."""
        try:
            with self.session() as session:
                start_time_seconds = information.start_time.seconds if information.start_time else None
                start_time_sub_seconds = information.start_time.subseconds if information.start_time else None
                end_time_seconds = information.end_time.seconds if information.end_time else None
                end_time_sub_seconds = information.end_time.subseconds if information.end_time else None

                rows = session.execute(text("SELECT rowid FROM experiment_information_table")).all()
                if len(rows) > 1:
                    raise TableError("Ambiguous experiment information")
                parameters = dict(name=information.name, comments=information.description,
                                  start=start_time_seconds, start_sub=start_time_sub_seconds,
                                  end=end_time_seconds, end_sub=end_time_sub_seconds)
                if rows:
                    session.execute(text("UPDATE experiment_information_table SET animal_id=:name, comments=:comments, start_time_seconds=:start, start_time_sub_seconds=:start_sub, end_time_seconds=:end, end_time_sub_seconds=:end_sub"), parameters)
                else:
                    session.execute(text("INSERT INTO experiment_information_table (experiment_id,animal_id,researcher,start_time_seconds,start_time_sub_seconds,end_time_seconds,end_time_sub_seconds,timezone,is_dst,comments,num_channels) VALUES('Experiment',:name,'Test',:start,:start_sub,:end,:end_sub,-6,1,:comments,0)"), parameters)
            return True
        except Exception as e:
            raise TableError(f"Failed to set experiment information: {e}")

    def set_device_preferences(self, preferences: List[Dict[str, Any]]) -> bool:
        """Insert device preference rows into ``device_preferences_table``.

        Each element of *preferences* must be a dict with keys
        ``name``, ``type``, ``value``, ``ProductNumber``, ``SerialNumber``.
        """
        try:
            with self.session() as session:
                for pref in preferences:
                    session.execute(text("""
                        INSERT INTO device_preferences_table
                        (name, type, value, ProductNumber, SerialNumber)
                        VALUES (:name, :type, :value, :ProductNumber, :SerialNumber)
                    """), {
                        "name": pref["name"],
                        "type": pref["type"],
                        "value": str(pref["value"]),
                        "ProductNumber": pref["ProductNumber"],
                        "SerialNumber": pref["SerialNumber"],
                    })
            return True
        except Exception as e:
            raise TableError(f"Failed to set device preferences: {e}")

    def get_information(self) -> Optional[ExperimentInformation]:
        """Get experiment information. Uses base (sine.pvfs) schema column names."""
        try:
            with self.session() as session:
                result = session.execute(text("""
                    SELECT *, rowid FROM experiment_information_table ORDER BY experiment_id DESC, rowid DESC LIMIT 1
                """)).fetchone()

                if not result:
                    return None

                def _sub(val) -> float:
                    if val is None:
                        return 0.0
                    try:
                        return float(val)
                    except (ValueError, TypeError):
                        return 0.0

                eid = result.experiment_id if result.experiment_id is not None else result.rowid
                start_time = HighTime(
                    result.start_time_seconds, _sub(result.start_time_sub_seconds)
                ) if result.start_time_seconds is not None else None
                end_time = HighTime(
                    result.end_time_seconds, _sub(result.end_time_sub_seconds)
                ) if result.end_time_seconds is not None else None

                return ExperimentInformation(
                    id=str(eid) if eid is not None else "0",
                    name=result.animal_id or "",
                    description=result.comments,
                    start_time=start_time,
                    end_time=end_time,
                    created_at=datetime.now(),
                    updated_at=datetime.now()
                )
        except Exception as e:
            raise TableError(f"Failed to get experiment information: {e}")

    def update_experiment_start_time(self, start_time: HighTime) -> bool:
        """Update the experiment start time. Uses base schema (start_time_sub_seconds)."""
        try:
            with self.session() as session:
                session.execute(text("""
                    UPDATE experiment_information_table 
                    SET start_time_seconds = :seconds, start_time_sub_seconds = :sub_seconds
                    WHERE rowid = (SELECT MAX(rowid) FROM experiment_information_table)
                """), {"seconds": start_time.seconds, "sub_seconds": start_time.subseconds})
            return True
        except Exception as e:
            raise TableError(f"Failed to update experiment start time: {e}")

    def update_experiment_end_time(self, end_time: HighTime) -> bool:
        """Update the experiment end time. Uses base schema (end_time_sub_seconds)."""
        try:
            with self.session() as session:
                session.execute(text("""
                    UPDATE experiment_information_table 
                    SET end_time_seconds = :seconds, end_time_sub_seconds = :sub_seconds
                    WHERE rowid = (SELECT MAX(rowid) FROM experiment_information_table)
                """), {"seconds": end_time.seconds, "sub_seconds": end_time.subseconds})
            return True
        except Exception as e:
            raise TableError(f"Failed to update experiment end time: {e}")

    def update_channel_start_time(self, channel_name: str, start_time: HighTime) -> bool:
        """Update a channel's start time by name."""
        try:
            with self.session() as session:
                session.execute(text("""
                    UPDATE experiment_channel_information_table 
                    SET start_time_seconds = :seconds, start_time_sub_seconds = :sub_seconds
                    WHERE name = :name
                """), {"name": channel_name, "seconds": start_time.seconds, "sub_seconds": start_time.subseconds})
            return True
        except Exception as e:
            raise TableError(f"Failed to update channel start time: {e}")

    def update_channel_end_time(self, channel_name: str, end_time: HighTime) -> bool:
        """Update a channel's end time by name."""
        try:
            with self.session() as session:
                session.execute(text("""
                    UPDATE experiment_channel_information_table 
                    SET end_time_seconds = :seconds, end_time_sub_seconds = :sub_seconds
                    WHERE name = :name
                """), {"name": channel_name, "seconds": end_time.seconds, "sub_seconds": end_time.subseconds})
            return True
        except Exception as e:
            raise TableError(f"Failed to update channel end time: {e}")

    def add_channel_info(self, channel_info: ChannelInformation) -> bool:
        """Insert a channel row into experiment_channel_information_table.
        Ensures an experiment row exists (inserts one if empty). Matches C++ schema (no experiment_id in channel table).
        """
        try:
            with self.session() as session:
                rows = self._catalog(session)
                next_id = self._next_id(session, rows)
                if channel_info.id != next_id or any(row['name'] == channel_info.name for row in rows):
                    raise TableError("Channel ID or name is already reserved")
                if any((row.get('pvfs_filename') or '', row['filename']) == (channel_info.pvfs_filename or '', channel_info.filename) for row in rows):
                    raise TableError("Channel storage is already reserved")
                session.connection().exec_driver_sql("SAVEPOINT channel_add")
                row = session.execute(text("""
                    SELECT rowid FROM experiment_information_table ORDER BY rowid DESC LIMIT 1
                """)).fetchone()
                if row is None:
                    session.execute(text("""
                        INSERT INTO experiment_information_table
                        (experiment_id, animal_id, researcher, start_time_seconds, start_time_sub_seconds,
                         end_time_seconds, end_time_sub_seconds, timezone, is_dst, comments, num_channels)
                        VALUES ('Experiment', 'Animal', 'Test', 0, 0.0, 0, 0.0, -6, 1, '', 0)
                    """))

                start_sec = channel_info.start_time.seconds if channel_info.start_time else None
                start_sub = channel_info.start_time.subseconds if channel_info.start_time else None
                end_sec = channel_info.end_time.seconds if channel_info.end_time else None
                end_sub = channel_info.end_time.subseconds if channel_info.end_time else None

                # Column order matches C++ FIELD_NAMES (16 columns): name, id, type, filename, comments, unit,
                # data_rate, data_rate_float, start_time_*, end_time_*, device_name, pvfs_filename, low_range, high_range
                channel_id = channel_info.id if channel_info.id is not None else 0
                low_r = float(channel_info.low_range) if channel_info.low_range is not None else None
                high_r = float(channel_info.high_range) if channel_info.high_range is not None else None
                session.execute(text("""
                    INSERT INTO experiment_channel_information_table (
                        name, id, type, filename, comments, unit, data_rate, data_rate_float,
                        start_time_seconds, start_time_sub_seconds, end_time_seconds, end_time_sub_seconds,
                        device_name, pvfs_filename, low_range, high_range
                    ) VALUES (
                        :name, :id, :type, :filename, :comments, :unit, :data_rate, :data_rate_float,
                        :start_time_seconds, :start_time_sub_seconds, :end_time_seconds, :end_time_sub_seconds,
                        :device_name, :pvfs_filename, :low_range, :high_range
                    )
                """), {
                    "name": channel_info.name,
                    "id": channel_id,
                    "type": channel_info.type,
                    "filename": channel_info.filename or "",
                    "comments": channel_info.comments or "",
                    "unit": channel_info.unit or "",
                    "data_rate": channel_info.data_rate,
                    "data_rate_float": float(channel_info.data_rate_float) if channel_info.data_rate_float not in (None, "") else None,
                    "start_time_seconds": start_sec,
                    "start_time_sub_seconds": start_sub,
                    "end_time_seconds": end_sec,
                    "end_time_sub_seconds": end_sub,
                    "device_name": channel_info.device_name or "",
                    "pvfs_filename": channel_info.pvfs_filename or "",
                    "low_range": low_r,
                    "high_range": high_r,
                })
                # Keep experiment num_channels in sync (total channel count; one experiment per DB in C++ schema)
                session.execute(text("""
                    UPDATE experiment_information_table SET num_channels = (
                        SELECT COUNT(*) FROM experiment_channel_information_table
                    )
                    WHERE rowid = (SELECT MAX(rowid) FROM experiment_information_table)
                """))
                if 'is_deleted' in {r[1] for r in session.execute(text("PRAGMA table_info(experiment_channel_information_table)"))}:
                    session.execute(text("UPDATE experiment_channel_information_table SET is_deleted=0 WHERE id=:id"), {'id': channel_id})
                self._store_sequence(session, channel_id)
                session.connection().exec_driver_sql("RELEASE channel_add")
            return True
        except Exception as e:
            raise TableError(f"Failed to add channel info: {e}")

    @contextmanager
    def session(self) -> Session:
        """Get a database session.
        
        Yields:
            SQLAlchemy session object.
        """
        session = self._Session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def create(self, filename: Optional[str] = None) -> bool:
        """Create a new database file.
        
        Args:
            filename: Path to the new database file. If None, uses self.filename.
            
        Returns:
            bool: True if successful, False otherwise.
        """
        target_file = filename or self.filename
        target_abs = os.path.abspath(target_file)
        if os.path.exists(target_file):
            # If it's our current database (already open), we already have tables; don't remove
            if self._engine and os.path.abspath(self.filename) == target_abs:
                return True
            try:
                os.remove(target_file)
            except OSError:
                return False

        self.filename = target_file
        self._setup_database()
        return True

    def open(self, filename: str) -> bool:
        """Open an existing database file.
        
        Args:
            filename: Path to the database file.
            
        Returns:
            bool: True if successful, False otherwise.
        """
        if not os.path.exists(filename):
            return False
        
        self.filename = filename
        self._setup_database()
        return True

    def close(self) -> bool:
        """Close the database connection.
        
        Returns:
            bool: True if successful, False otherwise.
        """
        try:
            if self._engine:
                self._engine.dispose()
            return True
        except Exception:
            return False

    def sync_to_disk(self) -> None:
        """Force all committed data to be written and checkpointed to the database file.
        Call before copying or reading the file (e.g. on WSL/Linux where durability matters).
        """
        if not self._engine:
            return
        try:
            with self._engine.connect() as conn:
                # Ensure DELETE journal mode (no WAL to miss on copy)
                conn.execute(text("PRAGMA journal_mode=DELETE"))
                conn.execute(text("PRAGMA wal_checkpoint(FULL)"))
                conn.commit()
        except Exception:
            pass

    def load_from_file(self, filename: str) -> bool:
        """Replace this database with a complete SQLite snapshot, including extensions."""
        if not self.in_memory and Path(filename).resolve() == Path(self.filename).resolve():
            return True
        with closing(sqlite3.connect(Path(filename).resolve().as_uri() + "?mode=ro", uri=True)) as source:
            target = self._engine.raw_connection()
            try:
                source.backup(target.driver_connection)
            finally:
                target.close()
        return True

    def save_to_file(self, filename: str) -> bool:
        """Snapshot all schema and data using SQLite backup (also safe with WAL)."""
        if not self.in_memory and Path(filename).resolve() == Path(self.filename).resolve():
            raise DatabaseError("Snapshot destination is the working database")
        source = self._engine.raw_connection()
        try:
            with closing(sqlite3.connect(filename)) as target:
                source.driver_connection.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise DatabaseError("Invalid database snapshot")
        finally:
            source.close()
        return True

    @staticmethod
    def _catalog(session):
        if session.execute(text("SELECT 1 FROM sqlite_master WHERE name='pvfs_compacted_channels' COLLATE NOCASE")).first():
            raise TableError("Experimental reserved-ID compact format is not supported")
        rows = session.execute(text("SELECT * FROM experiment_channel_information_table ORDER BY id")).mappings().all()
        storage = set()
        for expected, row in enumerate(rows):
            if type(row['id']) is not int or row['id'] != expected or expected >= 2147483647:
                raise TableError("Channel IDs must be unique, dense integers starting at zero")
            flag = row.get('is_deleted')
            if flag is not None and (type(flag) is not int or flag not in (0, 1)):
                raise TableError("Invalid channel deletion flag")
            key = (row.get('pvfs_filename') or '', row.get('filename'))
            if not row.get('name') or not key[1] or key in storage:
                raise TableError("Missing or shared channel storage")
            storage.add(key)
        counts = session.execute(text("SELECT num_channels FROM experiment_information_table")).all()
        if (len(counts) != 1 and (rows or counts)) or (counts and (type(counts[0][0]) is not int or counts[0][0] != len(rows))):
            raise TableError("Recording channel count does not match its catalog")
        return rows

    @staticmethod
    def _next_id(session, rows):
        last = len(rows) - 1
        if session.execute(text("SELECT 1 FROM sqlite_master WHERE name='pvfs_channel_sequence' COLLATE NOCASE")).first():
            sequence = session.execute(text("SELECT singleton,last_channel_id FROM pvfs_channel_sequence")).all()
            if (len(sequence) != 1 or sequence[0][0] != 1 or type(sequence[0][1]) is not int
                    or not -1 <= sequence[0][1] <= 2147483646):
                raise TableError("Invalid channel sequence")
            last = max(last, sequence[0][1])
        if last + 1 != len(rows) or last >= 2147483646:
            raise TableError("Cannot append without reusing an ID or creating an unsupported gap")
        return last + 1

    def next_channel_id(self):
        with self.session() as session:
            return self._next_id(session, self._catalog(session))

    @staticmethod
    def _store_sequence(session, channel_id):
        session.execute(text("CREATE TABLE IF NOT EXISTS pvfs_channel_sequence (singleton INTEGER PRIMARY KEY CHECK(singleton=1), last_channel_id INTEGER NOT NULL CHECK(last_channel_id BETWEEN -1 AND 2147483646))"))
        result = session.execute(text("UPDATE pvfs_channel_sequence SET last_channel_id=:id WHERE singleton=1"), {'id': channel_id})
        if result.rowcount == 0:
            session.execute(text("INSERT INTO pvfs_channel_sequence(singleton,last_channel_id) VALUES(1,:id)"), {'id': channel_id})
        elif result.rowcount != 1:
            raise TableError("Ambiguous channel sequence")

    @staticmethod
    def _channel_model(row):
        values = dict(row)
        for field in ('data_rate_float', 'low_range', 'high_range'):
            if values.get(field) is not None:
                values[field] = str(values[field])
        for field in ('start_time', 'end_time'):
            seconds = values.get(field + '_seconds')
            values[field] = HighTime(seconds, float(values.get(field + '_sub_seconds') or 0)) if seconds is not None else None
        values['is_deleted'] = values.get('is_deleted') == 1
        return ChannelInformation(**values)

    def get_channels(self, include_deleted=False):
        with self.session() as session:
            return [self._channel_model(row) for row in self._catalog(session)
                    if include_deleted or row.get('is_deleted') != 1]

    def get_channel_names(self, include_deleted=False) -> List[str]:
        # Preserve the public alphabetical ordering; IDs govern internal iteration.
        return sorted(row.name for row in self.get_channels(include_deleted))

    def get_channel_info(self, name: str, include_deleted=False) -> Optional[ChannelInformation]:
        matches = [row for row in self.get_channels(include_deleted) if row.name == name]
        if len(matches) > 1:
            raise TableError(f"Ambiguous channel name: {name}")
        return matches[0] if matches else None

    def get_channel_info_by_id(self, channel_id: int, include_deleted=False):
        if type(channel_id) is not int:
            raise TableError("Channel ID must be an integer")
        return next((row for row in self.get_channels(include_deleted) if row.id == channel_id), None)

    def mark_channels_deleted(self, expected_storage):
        """Update only tombstones; the caller publishes and rolls back the snapshot."""
        with self.session() as session:
            rows = self._catalog(session)
            for channel_id, stem in expected_storage.items():
                if (type(channel_id) is not int or not 0 <= channel_id < len(rows)
                        or rows[channel_id]['filename'] != stem):
                    raise TableError("Selected channel or storage has changed")
            if all(rows[i].get('is_deleted') == 1 for i in expected_storage):
                return False
            columns = {row[1] for row in session.execute(text("PRAGMA table_info(experiment_channel_information_table)"))}
            # Explicit BEGIN keeps ALTER TABLE inside the rollback boundary in sqlite3 legacy mode.
            session.connection().exec_driver_sql("SAVEPOINT channel_deletion")
            try:
                if 'is_deleted' not in columns:
                    session.execute(text("ALTER TABLE experiment_channel_information_table ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0 CHECK(is_deleted IN (0,1))"))
                for channel_id, stem in expected_storage.items():
                    session.execute(text("UPDATE experiment_channel_information_table SET is_deleted=1 WHERE id=:id AND filename=:stem"), {'id': channel_id, 'stem': stem})
                session.connection().exec_driver_sql("RELEASE channel_deletion")
            except Exception:
                session.connection().exec_driver_sql("ROLLBACK TO channel_deletion")
                session.connection().exec_driver_sql("RELEASE channel_deletion")
                raise
        return True

    def archive_and_replace_channel(self, channel_id, old_stem, new_stem, start, end):
        """Archive every old catalog column and update the active row in one savepoint."""
        table = 'experiment_channel_information_table'
        with self.session() as session:
            rows = self._catalog(session)
            archive_id = self._next_id(session, rows)
            if (type(channel_id) is not int or not 0 <= channel_id < len(rows)
                    or rows[channel_id]['filename'] != old_stem
                    or rows[channel_id].get('is_deleted') == 1
                    or old_stem == new_stem or any(r['filename'] == new_stem for r in rows)):
                raise TableError('Selected channel storage has changed')
            original = rows[channel_id]
            base = f"{original['name']} [overwritten {archive_id}]"
            name, suffix = base, 0
            names = {r['name'] for r in rows}
            while name in names:
                suffix += 1
                name = f'{base}_{suffix}'
            session.connection().exec_driver_sql('SAVEPOINT channel_replacement')
            try:
                columns = [r[1] for r in session.execute(text(f'PRAGMA table_info({table})'))]
                if 'is_deleted' not in columns:
                    session.execute(text(f'ALTER TABLE {table} ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0 CHECK(is_deleted IN (0,1))'))
                    columns.append('is_deleted')
                quoted = ['"' + c.replace('"', '""') + '"' for c in columns]
                values = [':archive_id' if c == 'id' else ':archive_name' if c == 'name'
                          else '1' if c == 'is_deleted' else q for c, q in zip(columns, quoted)]
                # Driver parameters avoid interpreting colons in extension-column names.
                session.connection().exec_driver_sql(
                    f"INSERT INTO {table} ({','.join(quoted)}) SELECT {','.join(values)} FROM {table} WHERE id=:id",
                    dict(archive_id=archive_id, archive_name=name, id=channel_id))
                result = session.execute(text(f'UPDATE {table} SET filename=:stem, is_deleted=0, start_time_seconds=:s, start_time_sub_seconds=:ss, end_time_seconds=:e, end_time_sub_seconds=:es WHERE id=:id AND filename=:old'),
                    dict(stem=new_stem, s=start.seconds, ss=start.subseconds, e=end.seconds, es=end.subseconds, id=channel_id, old=old_stem))
                if result.rowcount != 1:
                    raise TableError('Channel changed during replacement')
                self._store_sequence(session, archive_id)
                result = session.execute(text('UPDATE experiment_information_table SET num_channels=:new WHERE num_channels=:old'),
                                         dict(new=archive_id + 1, old=archive_id))
                if result.rowcount != 1:
                    raise TableError('Channel count changed during replacement')
                session.connection().exec_driver_sql('RELEASE channel_replacement')
            except Exception:
                session.connection().exec_driver_sql('ROLLBACK TO channel_replacement')
                session.connection().exec_driver_sql('RELEASE channel_replacement')
                raise
        return archive_id

    def get_channel_annotations(self, channel_id: int) -> List[Annotation]:
        """Get all annotations for a specific channel.
        
        Args:
            channel_id: ID of the channel to get annotations for.
            
        Returns:
            List[Annotation]: List of annotations for the channel.
        """
        try:
            with self.session() as session:
                results = session.execute(text("""
                    SELECT * FROM experiment_annotation_table 
                    WHERE channel_id = :channel_id
                    ORDER BY start_time_seconds
                """), {"channel_id": channel_id}).fetchall()
                

                annotations = []
                for result in results:
                    # Convert database format to HighTime objects
                    start_time = HighTime(
                        result.start_time_seconds,
                        float(result.start_time_sub_seconds)
                    ) if result.start_time_seconds is not None else None

                    end_time = HighTime(
                        result.end_time_seconds,
                        float(result.end_time_sub_seconds)
                    ) if result.end_time_seconds is not None else None

                    annotations.append(Annotation(
                        unique_id=result.unique_id,
                        channel_id=result.channel_id,
                        start_time=start_time,
                        end_time=end_time,
                        comment=result.comment,
                        type=result.type,
                        creator=result.creator,
                        last_edited=result.last_edited,
                        uuid=result.uuid
                    ))
                return annotations
        except Exception as e:
            raise TableError(f"Failed to get channel annotations: {e}")

    def get_all_annotations(self) -> List[Annotation]:
        """Get all annotations from the experiment_annotation_table.
        
        Returns:
            List[Annotation]: List of all annotations.
        """
        try:
            with self.session() as session:
                results = session.execute(text("""
                    SELECT * FROM experiment_annotation_table 
                    ORDER BY start_time_seconds
                """)).fetchall()
                

                annotations = []
                for result in results:
                    # Convert database format to HighTime objects
                    start_time = HighTime(
                        result.start_time_seconds,
                        float(result.start_time_sub_seconds)
                    ) if result.start_time_seconds is not None else None

                    end_time = HighTime(
                        result.end_time_seconds,
                        float(result.end_time_sub_seconds)
                    ) if result.end_time_seconds is not None else None

                    annotations.append(Annotation(
                        unique_id=result.unique_id,
                        channel_id=result.channel_id,
                        start_time=start_time,
                        end_time=end_time,
                        comment=result.comment,
                        type=result.type,
                        creator=result.creator,
                        last_edited=result.last_edited,
                        uuid=result.uuid
                    ))
                return annotations
        except Exception as e:
            raise TableError(f"Failed to get all annotations: {e}")
