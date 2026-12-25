"""The shot log, the reference shots and the bean bags in one SQLite file.

The database is ``baristaos.db`` in the shot history's folder
(``~/.baristaos`` by default), and ``sim_baristaos.db`` in the simulator.
It uses the standard library ``sqlite3`` only: nothing to install, and
nothing to compile on the Pi's armv7.

Nothing is imported from the JSON files. A new database starts empty.
``shot_history.json``, ``reference_shots.json``, ``beans.json``, their
backups and any quarantined copies are never read, written, renamed or
deleted here. ``visualizer.json`` stays its own file and is never stored.

The database runs in WAL mode with ``synchronous=NORMAL`` and a busy
timeout, and it and its ``-wal`` and ``-shm`` files are mode 0600. Writes
go through one connection and reads through another, each behind its own
lock: Flask serves from several threads, and a status poll can read while
a shot is written. Each commit is followed by a checkpoint, which syncs
the WAL and the database file. A write is reported saved only once its
checkpoint has worked, so a saved shot survives a power cut, as the JSON
log's fsynced file does. If the checkpoint fails, the rows stay, the writer
tries the checkpoint alone again, less often while it keeps failing, and
the write counts as saved once a checkpoint works.

Shots are kept for good. The log is not capped, so nothing falls off and
nothing is added to ``retired_bags``. That table stays, and a tally in it
is still counted, so a bag total stays right when one is there.

Only the summaries are held in memory, with the curves of the newest few
shots and of any shot not written yet. Any other curve is read from
``samples_json`` when a request needs it. Bag usage and today's totals are
SQL aggregates. ``volume_suspect``, ``possible_channeling`` and
``channeling_at`` are worked out when a shot is served, and kept in memory
only: the database never stores them.

A saved shot is one transaction, written once on the background writer,
as the JSON log is. Samples are never written while a shot runs.

Schema 2 added ``shots.yield_g``, the cup's weight from a Bluetooth scale. A
schema 1 database gets the column, empty, in the transaction that opens it;
no row is rewritten. A release that knows only schema 1 then refuses the
file, as it does any newer one.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Callable, Iterator, Optional, Sequence

from baristaos.bean_bags import FILE_VERSION as BEANS_FILE_VERSION
from baristaos.bean_bags import RECENT_DOSES, BagSaveError, BeanBags
from baristaos.bean_bags import _parse as _parse_beans
from baristaos.channeling_guard import ChannelingThresholds, channeling_fields
from baristaos.json_store import dumps_compact
from baristaos.reference_shots import ReferenceSaveError, ReferenceShots
from baristaos.reference_shots import _parse as _parse_references
from baristaos.shot_history import (
    ShotHistory,
    ShotPendingError,
    ShotReadError,
    ShotSaveError,
    _bag_id,
    _empty_usage,
    _local_day,
    _memory_from_disk,
    _newest,
    _parse_sample,
    _public_shot,
    _retired_from_disk,
    _shift_stamp,
    _shot_from_disk,
    clean_edit,
)
from baristaos.state_home import expand_state_path
from baristaos.volume_guard import shot_volume_suspect

DATABASE_NAME = "baristaos.db"
SIM_DATABASE_NAME = "sim_baristaos.db"
# Every name SQLite keeps the database under while it is open.
DATABASE_SUFFIXES = ("", "-wal", "-shm")
# Bump when a table changes. PRAGMA user_version holds it for a migration.
SCHEMA_VERSION = 2
# PRAGMA application_id of every BaristaOS database: "BrOS" in ASCII. A file
# with tables and another id is another program's, and is left alone.
APPLICATION_ID = 0x42724F53
# A database file starts with this 100-byte header. The schema version
# (user_version) and application id are big-endian 32-bit values at offsets
# 60 and 68.
_HEADER_SIZE = 100
_HEADER_MAGIC = b"SQLite format 3\x00"
_VERSION_AT = 60
_OWNER_AT = 68
# A WAL starts with a 32-byte header, then frames: a 24-byte frame header,
# whose first 4 bytes are the page number, and then the page.
_WAL_MAGIC = (b"\x37\x7f\x06\x82", b"\x37\x7f\x06\x83")
_WAL_HEADER_SIZE = 32
_WAL_FRAME_HEADER_SIZE = 24
BUSY_TIMEOUT_MS = 5000
FILE_MODE = 0o600
# Ids per ``IN (...)`` query. Older SQLite builds allow 999 parameters.
_CHUNK = 100
# An INTEGER column holds a signed 64-bit value. A larger id is no row.
_ID_RANGE = (-(2**63), 2**63 - 1)

# What schema 2 added. The CREATE TABLE below is still schema 1's, so a new
# database and a migrated one end up with the same tables.
_ADD_YIELD = "ALTER TABLE shots ADD COLUMN yield_g REAL"

_SCHEMA_1 = (
    """CREATE TABLE IF NOT EXISTS meta (
        key TEXT PRIMARY KEY,
        value
    )""",
    """CREATE TABLE IF NOT EXISTS shots (
        id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL,
        seconds REAL NOT NULL,
        ml REAL NOT NULL,
        peak_head_bar REAL,
        peak_boiler_bar REAL,
        peak_flow_mls REAL,
        clock_synced INTEGER NOT NULL,
        simulated INTEGER NOT NULL,
        dose REAL,
        bean TEXT,
        grind TEXT,
        note TEXT,
        rating INTEGER,
        bean_bag_id INTEGER,
        samples_json TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS shots_started_at ON shots (started_at)",
    "CREATE INDEX IF NOT EXISTS shots_bean_bag_id ON shots (bean_bag_id)",
    """CREATE TABLE IF NOT EXISTS retired_bags (
        bag_id INTEGER PRIMARY KEY,
        dosed_g REAL NOT NULL,
        dosed_shots INTEGER NOT NULL,
        undosed_shots INTEGER NOT NULL,
        recent_doses_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reference_shots (
        bean_key TEXT PRIMARY KEY,
        shot_id INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reference_settings (
        default_id INTEGER,
        live_overlay INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS bean_bags (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        roaster TEXT,
        roast_date TEXT,
        weight_g REAL NOT NULL,
        open_date TEXT,
        archived INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS bean_settings (
        next_id INTEGER NOT NULL,
        active_id INTEGER,
        low_shots INTEGER NOT NULL
    )""",
)

_SCHEMA = (*_SCHEMA_1, _ADD_YIELD)

_SHOT_COLUMNS = (
    "id",
    "started_at",
    "seconds",
    "ml",
    "peak_head_bar",
    "peak_boiler_bar",
    "peak_flow_mls",
    "clock_synced",
    "simulated",
    "dose",
    "bean",
    "grind",
    "note",
    "rating",
    "bean_bag_id",
    "yield_g",
)
_INSERT_SHOT = (
    f"INSERT INTO shots ({', '.join(_SHOT_COLUMNS)}, samples_json) "
    f"VALUES ({', '.join('?' * (len(_SHOT_COLUMNS) + 1))})"
)
# A dose of 0 or none leaves the bag's amount as it is, as in the JSON log.
_BAG_TOTALS = """
    SELECT bean_bag_id,
           TOTAL(CASE WHEN dose > 0 THEN dose ELSE 0 END),
           SUM(CASE WHEN dose > 0 THEN 1 ELSE 0 END),
           SUM(CASE WHEN dose > 0 THEN 0 ELSE 1 END)
    FROM shots
    WHERE bean_bag_id IS NOT NULL
    GROUP BY bean_bag_id
"""
_BAG_RECENT = """
    SELECT bean_bag_id, dose FROM (
        SELECT bean_bag_id, dose, id,
               ROW_NUMBER() OVER (PARTITION BY bean_bag_id ORDER BY id DESC) AS n
        FROM shots
        WHERE bean_bag_id IS NOT NULL AND dose > 0
    )
    WHERE n <= ?
    ORDER BY bean_bag_id, id
"""
# The stamp's own date is at most two days from the local one, so the
# text range lets the started_at index narrow the rows before the exact
# local-day test. SQLite's 'localtime' is the C library's, as Python's is.
_ON_LOCAL_DAY = (
    "started_at >= ? AND started_at < ? AND date(started_at, 'localtime') = ?"
)

# A detail a shot did not have before an edit set it.
_ABSENT = object()

# A write that can never succeed. It is dropped, so later writes still go.
_PERMANENT = (
    sqlite3.IntegrityError,
    sqlite3.ProgrammingError,
    sqlite3.InterfaceError,
    sqlite3.DataError,
    TypeError,
    ValueError,
)


class StorageError(RuntimeError):
    """The database could not be opened or read. Nothing in it was changed."""


def database_names(path: str) -> tuple:
    """The database file and the ``-wal`` and ``-shm`` files beside it."""
    return tuple(path + suffix for suffix in DATABASE_SUFFIXES)


def _schema_objects(connection: sqlite3.Connection) -> set:
    """Every table and index of a database, as SQLite stores their SQL."""
    return set(
        connection.execute("SELECT type, name, tbl_name, sql FROM sqlite_master")
    )


def _our_objects(version: int = SCHEMA_VERSION) -> set:
    """The tables and indexes a schema version makes in an empty database."""
    connection = sqlite3.connect(":memory:")
    try:
        for statement in _SCHEMA_1 if version == 1 else _SCHEMA:
            connection.execute(statement)
        return _schema_objects(connection)
    finally:
        connection.close()


def _chunks(items: Sequence, size: int = _CHUNK) -> Iterator[list]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def _marks(count: int) -> str:
    return ", ".join("?" * count)


def _header_value(header: bytes, offset: int) -> int:
    return int.from_bytes(header[offset : offset + 4], "big", signed=True)


def _wal_agrees(wal_path: str, header: bytes) -> bool:
    """Whether every copy of page 1 in a WAL has ``header``'s mark and version.

    SQLite reads page 1 from the last copy of it committed to the WAL, or
    else from the file. When each copy there carries the file's application
    id and user version, those are what SQLite will read. A WAL that can't
    be read this way counts as not agreeing.
    """
    try:
        handle = open(wal_path, "rb")
    except FileNotFoundError:
        return True
    with handle:
        wal_header = handle.read(_WAL_HEADER_SIZE)
        if not wal_header:
            return True
        if len(wal_header) < _WAL_HEADER_SIZE or wal_header[:4] not in _WAL_MAGIC:
            return False
        page_size = int.from_bytes(wal_header[8:12], "big")
        if not 512 <= page_size <= 65536 or page_size & (page_size - 1):
            return False
        offset = _WAL_HEADER_SIZE
        while True:
            handle.seek(offset)
            frame = handle.read(_WAL_FRAME_HEADER_SIZE + _HEADER_SIZE)
            if len(frame) < _WAL_FRAME_HEADER_SIZE:
                return True
            if int.from_bytes(frame[:4], "big") == 1:
                page = frame[_WAL_FRAME_HEADER_SIZE:]
                for at in (_VERSION_AT, _OWNER_AT):
                    if page[at : at + 4] != header[at : at + 4]:
                        return False
            offset += _WAL_FRAME_HEADER_SIZE + page_size


def _create_private(path: str) -> None:
    """Create a missing database file as 0600. An existing file is left as it
    is: its mode changes only once it is accepted as this release's database.
    """
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        return
    try:
        os.fchmod(fd, FILE_MODE)
    finally:
        os.close(fd)


def _storable(shot_id) -> bool:
    """Whether ``shot_id`` fits an INTEGER column. A larger one is no shot."""
    return (
        isinstance(shot_id, int)
        and not isinstance(shot_id, bool)
        and _ID_RANGE[0] <= shot_id <= _ID_RANGE[1]
    )


class DatabaseFile:
    """A database's name, and the checks run on it before SQLite opens it.

    ``path`` is the configured name. A link is followed: SQLite keeps the
    ``-wal`` and ``-shm`` beside the file it leads to, ``real_path``.
    :meth:`check_before_open` opens, creates and changes nothing, so it
    can be run on a database another process has open. With
    ``move_legacy=False`` naming it moves nothing either.
    """

    def __init__(self, path: str, move_legacy: bool = True):
        self.path = expand_state_path(path, move_legacy)
        self.real_path = os.path.realpath(self.path)

    def check_before_open(self) -> None:
        """Refuse a file that is not BaristaOS's before SQLite opens it.

        Opening a database can change it: SQLite recovers a WAL another
        program left, and checkpoints it into the file when the connection
        closes. So the header is read as plain bytes first. No file is
        opened as new. A file marked as ours is opened when its ``-wal``
        holds no copy of the header with another mark or version, and its
        version is not newer than this release's. Anything else is looked
        at in a copy, and the file and its ``-wal`` and ``-shm`` are left
        as they were unless the copy shows it can be used.
        """
        try:
            with open(self.real_path, "rb") as handle:
                header = handle.read(_HEADER_SIZE)
        except FileNotFoundError:
            return
        if not header:
            # Empty: a new database.
            return
        if len(header) < _HEADER_SIZE or not header.startswith(_HEADER_MAGIC):
            raise StorageError(f"The database {self.path} is not a SQLite database")
        if _header_value(header, _OWNER_AT) == APPLICATION_ID and _wal_agrees(
            self.real_path + "-wal", header
        ):
            # The mark and version SQLite will read.
            self._check_version(_header_value(header, _VERSION_AT))
            return
        self._check_copy()

    def _check_copy(self) -> None:
        """Run the ownership and version checks on a copy of the file and
        its ``-wal``."""
        with tempfile.TemporaryDirectory() as folder:
            copy = os.path.join(folder, "probe.db")
            shutil.copyfile(self.real_path, copy)
            if os.path.exists(self.real_path + "-wal"):
                shutil.copyfile(self.real_path + "-wal", copy + "-wal")
            connection = sqlite3.connect(copy, isolation_level=None)
            try:
                self.check_connection(connection)
            finally:
                connection.close()

    def check_connection(self, connection: sqlite3.Connection) -> None:
        """Run the ownership and version checks on an open connection."""
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        self._check_ours(connection, version)
        self._check_version(version)

    def _check_version(self, version: int) -> None:
        """Refuse a database from a newer release: it is never changed."""
        if version > SCHEMA_VERSION:
            raise StorageError(
                f"The database {self.path} is from a newer release "
                f"(schema {version}; this release reads {SCHEMA_VERSION})"
            )

    def _check_ours(self, connection: sqlite3.Connection, version: int) -> None:
        """Refuse a database that is not BaristaOS's.

        A BaristaOS database has :data:`APPLICATION_ID` in its header,
        written in the transaction that made its tables. A new file has no
        tables, no version and no application id yet. A database made by an
        earlier build of this release, before the mark, is accepted only
        when its tables and indexes are exactly these, and is marked then.
        Anything else is another program's, and is left exactly as it was.
        """
        owner = connection.execute("PRAGMA application_id").fetchone()[0]
        if owner == APPLICATION_ID:
            return
        objects = _schema_objects(connection)
        if owner == 0 and not objects and version == 0:
            return
        known = 1 <= version <= SCHEMA_VERSION
        if owner == 0 and known and objects == _our_objects(version):
            row = connection.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is not None and row[0] == version:
                return
        raise StorageError(
            f"The database {self.path} is not a BaristaOS database: it belongs "
            "to another program"
        )


class Database(DatabaseFile):
    """One SQLite file: a write connection and a read connection.

    Each connection has its own lock, so one thread uses it at a time.
    :meth:`transaction` is the only way to write, and it either commits
    everything inside it or leaves the previous rows. Opening refuses a
    file that is not a database, another program's database, or a
    database from a newer release, without changing it, its mode included.

    ``path`` is the configured name. A link is followed: SQLite keeps the
    ``-wal`` and ``-shm`` beside the file it leads to, ``real_path``.
    """

    def __init__(self, path: str):
        super().__init__(path)
        self._write_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._closed = False
        # Commits made since the database opened, and the last one known
        # to be on disk: a checkpoint that works syncs every commit before
        # it, whichever store made them. 0 stands for the rows there at
        # open, -1 while their checkpoint has not worked.
        self._commits = 0
        self._synced_through = -1
        # Called after each commit's checkpoint, whichever store made it.
        self._on_checkpoint: list[Callable[[], None]] = []
        writer = None
        reader = None
        try:
            os.makedirs(os.path.dirname(self.real_path) or ".", exist_ok=True)
            self.check_before_open()
            _create_private(self.real_path)
            writer = self._connect()
            self._prepare(writer)
            # Rows a run before this one committed may still be only in an
            # unsynced WAL: one whose checkpoint failed and then stopped.
            # They count as on disk once this works.
            if self._checkpoint(writer):
                self._synced_through = 0
            reader = self._connect()
            self.secure_files()
        except (OSError, sqlite3.Error) as error:
            for connection in (reader, writer):
                if connection is not None:
                    connection.close()
            raise StorageError(
                f"Could not open the database {self.path}: {error}"
            ) from error
        except BaseException:
            for connection in (reader, writer):
                if connection is not None:
                    connection.close()
            raise
        self._writer = writer
        self._reader = reader

    @property
    def closed(self) -> bool:
        """True once both connections are closed, not while they close."""
        return self._closed

    @property
    def synced(self) -> bool:
        """Whether every commit so far is on disk: a checkpoint has worked
        since the last one."""
        return self._synced_through == self._commits

    @property
    def commits(self) -> int:
        """Commits made since the database opened. Read inside
        :meth:`transaction`, the one being made is the next number."""
        return self._commits

    @property
    def synced_through(self) -> int:
        """The last commit on disk: every one up to it is. 0 is the rows
        there at open, and -1 while their checkpoint has not worked."""
        return self._synced_through

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None: no implicit transactions. Writes open their
        # own with BEGIN IMMEDIATE in transaction().
        connection = sqlite3.connect(
            self.real_path,
            timeout=BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            # Per connection. NORMAL in WAL mode cannot corrupt the file; a
            # power cut can lose the last commits, not the ones before them.
            connection.execute("PRAGMA synchronous = NORMAL")
        except BaseException:
            connection.close()
            raise
        return connection

    def _prepare(self, connection: sqlite3.Connection) -> None:
        """WAL mode, then the tables, or the migration of an older schema. A
        newer one is refused, not changed.

        Reading the version is the first thing that touches the file, so a
        file that is not a database is refused there. So is a database of
        another program. Only an accepted file is made 0600, before
        anything is written to it.
        """
        self.check_connection(connection)
        self.secure_files()
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).lower() != "wal":
            raise StorageError(f"The database {self.path} cannot use WAL mode")
        connection.execute("BEGIN IMMEDIATE")
        try:
            # Read again now that no other connection can write. 0 is new.
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            # A newer release may have migrated it since the check above.
            self._check_version(version)
            for statement in _SCHEMA_1:
                connection.execute(statement)
            if version < 2:
                connection.execute(_ADD_YIELD)
            connection.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (SCHEMA_VERSION,),
            )
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise

    def secure_files(self) -> None:
        """Make the database and its ``-wal`` and ``-shm`` files 0600.

        SQLite gives the ``-wal`` and ``-shm`` files the database's mode as
        it creates them. This makes sure of it.
        """
        for name in database_names(self.real_path):
            try:
                os.chmod(name, FILE_MODE)
            except FileNotFoundError:
                pass

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One write transaction. An error inside it leaves the previous rows.

        After the commit, a checkpoint syncs the WAL and copies it into the
        database file: ``synchronous=NORMAL`` alone would leave the commit
        in an unsynced WAL until the next automatic checkpoint, and a power
        cut could take it. The checkpoint waits for reads that began before
        the commit, so it copies every frame. When it fails or cannot finish,
        the commit stands and :attr:`synced` is False until a later one, or
        :meth:`sync`, works. Each callback given to :meth:`when_checkpointed`
        is called after the checkpoint, worked or not: the shot writer tries
        a failed one again, and counts its own commits on disk once any
        store's checkpoint has worked since, by :attr:`synced_through`.
        """
        with self._write_lock:
            connection = self._writer
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error as error:
                        print(f"Could not roll back {self.path}: {error}")
                raise
            self._commits += 1
            if self._checkpoint(connection):
                self._synced_through = self._commits
        for wake in list(self._on_checkpoint):
            wake()

    def when_checkpointed(self, wake: Callable[[], None]) -> None:
        """Call ``wake`` after each commit's checkpoint, worked or not."""
        self._on_checkpoint.append(wake)

    def sync(self) -> bool:
        """Run the checkpoint again, after one failed. True once every
        commit is on disk."""
        with self._write_lock:
            if self._checkpoint(self._writer):
                self._synced_through = self._commits
            return self.synced

    def _checkpoint(self, connection: sqlite3.Connection) -> bool:
        """Sync the WAL and the database file. True once every frame is in."""
        try:
            row = connection.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
        except sqlite3.Error as error:
            print(f"Could not sync {self.path} to disk: {error}")
            return False
        if row is None or row[0]:
            print(f"Could not sync {self.path} to disk: a read held it too long")
            return False
        return True

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        """Several reads that see the same committed rows."""
        with self._read_lock:
            connection = self._reader
            connection.execute("BEGIN")
            try:
                yield connection
            finally:
                if connection.in_transaction:
                    connection.execute("COMMIT")

    def read(self, sql: str, params: Sequence = ()) -> list:
        """The rows of one query."""
        with self._read_lock:
            return self._reader.execute(sql, params).fetchall()

    def close(self) -> None:
        """Close both connections. The last one to close folds in the WAL."""
        with self._write_lock, self._read_lock:
            if self._closed:
                return
            self._reader.close()
            self._writer.close()
            # Only now: a dashboard's claim on the files ends with this flag.
            self._closed = True


def _samples_from_json(text) -> list:
    """A stored curve, point by point. An unreadable one is an empty curve."""
    try:
        raw = json.loads(text)
    except (TypeError, ValueError) as error:
        print(f"Ignoring an unreadable shot curve: {error}")
        return []
    if not isinstance(raw, list):
        return []
    samples = []
    for item in raw:
        point = _parse_sample(item)
        if point is not None:
            samples.append(point)
    return samples


def _shot_row(shot: dict, samples: list) -> tuple:
    """The ``shots`` row for a record, curve included."""
    values = []
    for column in _SHOT_COLUMNS:
        value = shot.get(column)
        if column in ("clock_synced", "simulated"):
            value = 1 if value is True else 0
        values.append(value)
    values.append(dumps_compact(samples))
    return tuple(values)


def _set_meta(connection: sqlite3.Connection, key: str, value) -> None:
    if value is None:
        connection.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        connection.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
        )


class SqliteShotHistory(ShotHistory):
    """The shot log on SQLite. Every shot is kept: there is no cap.

    The API is :class:`ShotHistory`'s. The live curve, the background
    writer and its ``flush`` and ``wait_until_saved`` work the same way;
    what the writer runs is a queue of transactions instead of a whole
    file. A transaction that fails is tried again, in order, when the next
    change is queued, as the JSON log writes its file again.

    ``max_shots`` is kept for the settings check in ``main.py`` and is not
    a cap here. ``before_upgrade`` is set by ``storage.open_stores`` when
    the JSON files of the previous release are still there: the empty
    history then says where they are.
    """

    # Curves held in memory besides the ones not written yet. The status
    # poll shows twelve shots.
    RECENT_CURVES = 12
    # How long a total waits for queued writes, so it counts the newest
    # shot. A disk that hangs longer is not waited for.
    SETTLE_SECONDS = 1.0
    # Seconds before a failed checkpoint is tried again, doubling up to the
    # second number while it keeps failing.
    SYNC_RETRY = (0.5, 30.0)

    def __init__(
        self,
        database: Database,
        max_shots: int = ShotHistory.MAX_SHOTS,
        sample_interval: float = ShotHistory.SAMPLE_INTERVAL,
        max_samples: int = ShotHistory.MAX_SAMPLES,
        now: Optional[Callable[[], float]] = None,
        simulated: bool = False,
        channeling: Optional[ChannelingThresholds] = None,
    ):
        self.database = database
        # True once the shots were read. A database that cannot be read
        # raises instead, so a running log has always loaded. The same flag
        # as the JSON log's, read through ``loaded``.
        self._loaded = False
        self.before_upgrade: Optional[dict] = None
        # Shot id -> its summary, the same dicts as in _shots.
        self._index: dict[int, dict] = {}
        # Shot id -> its curve: the newest few, and any not written yet.
        self._curves: dict[int, list] = {}
        # Shot id -> volume_suspect and the channeling keys, as served.
        self._derived: dict[int, dict] = {}
        # (generation, transaction) waiting for the writer, oldest first.
        self._ops: list[tuple] = []
        # Generations dropped because they could never be written.
        self._dropped: set = set()
        # Edit generation -> what it replaced: (shot id, field) or
        # (None, "last_dose" / "last_bean") -> the value before. Kept until
        # the edit is written or dropped; the writer undoes a dropped one.
        self._edits: dict[int, dict] = {}
        # The last generation committed while its checkpoint failed, and
        # the database commit it needs on disk, until a checkpoint covers
        # it. Under _cv: set at start or by the writer, and cleared by
        # any store's checkpoint that covers it.
        self._unsynced: Optional[int] = None
        self._unsynced_commit = 0
        # The last bag usage read, served while the database cannot be read.
        self._last_usage: tuple = ({}, None)
        super().__init__(
            state_path=database.path,
            max_shots=max_shots,
            sample_interval=sample_interval,
            max_samples=max_samples,
            now=now,
            simulated=simulated,
            channeling=channeling,
        )
        # The references and bags commit here too: a checkpoint one of them
        # could not finish is tried again by this writer, and one that
        # worked syncs this writer's commits as well.
        database.when_checkpointed(self._wake_writer)

    def _wake_writer(self) -> None:
        with self._cv:
            self._count_checkpoints()
            self._cv.notify_all()

    def _count_checkpoints(self) -> None:
        """Mark the unsynced commits saved once a checkpoint covered them,
        whichever store ran it. Call with ``_cv`` held."""
        if (
            self._unsynced is not None
            and self._unsynced_commit <= self.database.synced_through
        ):
            self._saved = max(self._saved, self._unsynced)
            self._unsynced = None
            self._cv.notify_all()

    # -- loading ----------------------------------------------------------

    @property
    def loaded(self) -> bool:
        """Whether the shots were read. Always True on a running log.

        The reference shots read it before they clear a reference whose
        shot is missing. A database that could not be read stopped the
        start instead, so no reference is ever cleared after a failed load.
        """
        return self._loaded

    def _load(self) -> None:
        """Read the summaries, not the curves. Nothing is trimmed."""
        columns = ", ".join(_SHOT_COLUMNS)
        try:
            with self.database.reading() as connection:
                meta = dict(connection.execute("SELECT key, value FROM meta"))
                retired = connection.execute(
                    "SELECT bag_id, dosed_g, dosed_shots, undosed_shots, "
                    "recent_doses_json FROM retired_bags"
                ).fetchall()
                rows = connection.execute(
                    f"SELECT {columns} FROM shots ORDER BY id"
                ).fetchall()
                highest = connection.execute("SELECT MAX(id) FROM shots").fetchone()[0]
        except sqlite3.Error as error:
            raise StorageError(
                f"Could not read the shots in {self.state_path}: {error}"
            ) from error
        shots = []
        for row in rows:
            shot = self._summary_from_row(row)
            if shot is not None:
                shots.append(shot)
        self._shots = shots
        self._index = {shot["id"]: shot for shot in shots}
        self._next_id = next_shot_id(meta.get("next_id"), highest)
        self._last_dose, self._last_bean = _memory_from_disk(
            {"last_dose": meta.get("last_dose"), "last_bean": meta.get("last_bean")}
        )
        self._retired = _retired_from_disk(_retired_payload(retired))
        self._loaded = True
        newest = [shot["id"] for shot in _newest(shots, self.RECENT_CURVES)]
        try:
            self._curves = self._read_curves(newest)
        except sqlite3.Error as error:
            raise StorageError(
                f"Could not read the shots in {self.state_path}: {error}"
            ) from error
        for shot_id, samples in self._curves.items():
            self._derived[shot_id] = self._derive(self._index[shot_id], samples)
        # Shots read from a WAL the opening checkpoint could not sync are
        # not on disk yet: they wait for a checkpoint, as a commit whose
        # checkpoint failed does. Set here, before the writer starts.
        if not self.database.synced:
            with self._cv:
                self._saved = -1
                self._unsynced = 0
                self._unsynced_commit = 0

    def _summary_from_row(self, row: tuple) -> Optional[dict]:
        try:
            shot = shot_from_row(row, [])
        except (TypeError, ValueError) as error:
            print(f"Ignoring unreadable shot in {self.state_path}: {error}")
            return None
        del shot["samples"]
        return shot

    def _read_curves(self, ids: Sequence[int]) -> dict[int, list]:
        """Curves from ``samples_json``, a chunk of ids per query."""
        curves: dict[int, list] = {}
        for chunk in _chunks(ids):
            rows = self.database.read(
                f"SELECT id, samples_json FROM shots WHERE id IN ({_marks(len(chunk))})",
                chunk,
            )
            for shot_id, text in rows:
                curves[shot_id] = _samples_from_json(text)
        return curves

    # -- derived keys -----------------------------------------------------

    def _derive(self, shot: dict, samples: list) -> dict:
        """volume_suspect and the channeling keys, from the shot's curve."""
        suspect = shot_volume_suspect(shot.get("ml"), samples)
        derived = {"volume_suspect": suspect}
        derived.update(
            channeling_fields(
                samples,
                shot.get("seconds"),
                volume_suspect=suspect,
                thresholds=self.channeling,
            )
        )
        return derived

    def _derive_all(self, picked: list[dict]) -> dict[int, dict]:
        """The derived keys of ``picked``, read from curves only when needed.

        Call without ``_lock``. A curve not in memory is read from the
        database, a chunk at a time, and dropped once its keys are known.
        """
        with self._lock:
            known = {
                shot["id"]: self._derived[shot["id"]]
                for shot in picked
                if shot["id"] in self._derived
            }
            held = {
                shot["id"]: self._curves[shot["id"]]
                for shot in picked
                if shot["id"] not in known and shot["id"] in self._curves
            }
        fresh: dict[int, dict] = {}
        stored = []
        for shot in picked:
            if shot["id"] in known:
                continue
            if shot["id"] in held:
                fresh[shot["id"]] = self._derive(shot, held[shot["id"]])
            else:
                stored.append(shot)
        try:
            for chunk in _chunks(stored):
                curves = self._read_curves([shot["id"] for shot in chunk])
                for shot in chunk:
                    fresh[shot["id"]] = self._derive(shot, curves.get(shot["id"], []))
        finally:
            # Kept even when a later chunk cannot be read.
            if fresh:
                with self._lock:
                    self._derived.update(fresh)
        known.update(fresh)
        return known

    def _present(self, shot: dict, derived: dict, samples: Optional[list]) -> dict:
        """The API's copy of a summary, with its curve when ``samples`` is given."""
        channeling = {
            key: value for key, value in derived.items() if key != "volume_suspect"
        }
        record = dict(shot, samples=samples if samples is not None else [])
        return _public_shot(
            record, samples is not None, channeling, derived["volume_suspect"]
        )

    def _summaries(self, picked: list[dict]) -> list:
        derived = self._derive_all(picked)
        return [self._present(shot, derived[shot["id"]], None) for shot in picked]

    def _full(self, shot: dict) -> dict:
        """One shot with its curve: from memory, or read from the database."""
        shot_id = shot["id"]
        with self._lock:
            samples = self._curves.get(shot_id)
            derived = self._derived.get(shot_id)
        if samples is None:
            samples = self._read_curves([shot_id]).get(shot_id)
            if samples is None:
                print(f"Shot {shot_id} has no curve in {self.state_path}")
                samples = []
        if derived is None:
            derived = self._derive(shot, samples)
            with self._lock:
                self._derived[shot_id] = derived
        return self._present(shot, derived, samples)

    # -- reads ------------------------------------------------------------

    def get(self, shot_id: int) -> Optional[dict]:
        """One shot with its curve. The curve is read on demand.

        None for a shot that is not stored. :class:`ShotReadError` when its
        curve is not in memory and cannot be read.
        """
        with self._lock:
            shot = self._index.get(shot_id)
            if shot is None:
                return None
            shot = dict(shot)
        try:
            return self._full(shot)
        except sqlite3.Error as error:
            raise ShotReadError(
                f"Could not read shot {shot_id} from {self.state_path}: {error}"
            ) from error

    def list_payload(self, limit: Optional[int] = None, offset: int = 0) -> dict:
        """``GET /api/shots``: summaries newest first, ``offset`` and ``limit``.

        :class:`ShotReadError` when a curve needed for a summary's flags
        cannot be read.
        """
        with self._lock:
            picked = [dict(shot) for shot in _newest(self._shots, limit, offset)]
            payload = self._with_memory({"count": len(self._shots)})
        try:
            payload["shots"] = self._summaries(picked)
        except sqlite3.Error as error:
            raise ShotReadError(
                f"Could not read shots from {self.state_path}: {error}"
            ) from error
        return payload

    def status_summary(self, limit: int = 12) -> dict:
        """The newest summaries for ``GET /api/status``.

        With no shots yet and the previous release's JSON files still
        there, ``before_upgrade`` says where they are, for the empty history.
        """
        with self._lock:
            self._trim_curves_locked()
            picked = [dict(shot) for shot in _newest(self._shots, limit)]
            count = len(self._shots)
            payload = self._with_memory({"count": count})
        payload["recent"] = self._summaries(picked)
        if count == 0 and self.before_upgrade:
            payload["before_upgrade"] = dict(self.before_upgrade)
        return payload

    def beans_of(self, shot_ids, saved_only: bool = False) -> dict:
        """The bean of each stored shot as written, from memory or else the
        database. A bean edit not written yet does not count until it is.

        A reference whose shot is stored stays, whether or not that shot's
        curve is in memory. Only an id the database does not hold is left
        out, and so is one too large for any row. A shot whose insert is
        still queued is waited for a moment, as totals are, and one whose
        insert was refused is left out: it is in memory only, for download,
        and would be gone after a restart, with any reference made to it.

        One still queued after that moment is kept, so a reference to a
        shot that is only slow is not cleared. With ``saved_only``, for a
        new reference, it raises :class:`ShotPendingError` instead: its
        insert may yet be refused, and the reference it would replace
        would not come back.
        """
        wanted = set(shot_ids)
        with self._lock:
            queued = [
                self._queued_in[shot_id] for shot_id in wanted & set(self._queued_in)
            ]
        if queued:
            try:
                self.flush(timeout=self.SETTLE_SECONDS, through=max(queued))
            except TimeoutError:
                # Still queued: kept, as a shot that may yet be written.
                pass
        with self._lock:
            # Read under the index's lock: a shot is kept and its insert
            # queued in one hold of it, so a shot in the index has its
            # insert waiting, dropped or written.
            with self._cv:
                dropped = set(self._dropped)
                waiting = {generation for generation, _ in self._ops}
            pending = sorted(
                shot_id for shot_id in wanted if self._queued_in.get(shot_id) in waiting
            )
            if saved_only and pending:
                raise ShotPendingError(
                    f"Shot {pending[0]} is still being saved to {self.state_path}"
                )
            # As written: a bean edit not written yet may still be dropped,
            # and a reference cleared for it would not come back.
            found = {
                shot_id: self._without_later_edits(
                    shot_id, self._index[shot_id], 0
                ).get("bean")
                for shot_id in wanted
                if shot_id in self._index
                and self._queued_in.get(shot_id) not in dropped
            }
        rest = sorted(
            shot_id for shot_id in wanted if shot_id not in found and _storable(shot_id)
        )
        for chunk in _chunks(rest):
            try:
                rows = self.database.read(
                    f"SELECT id, bean FROM shots WHERE id IN ({_marks(len(chunk))})",
                    chunk,
                )
            except sqlite3.Error as error:
                # Not "missing": a reference is never cleared on a failed read.
                raise ShotReadError(
                    f"Could not read shots from {self.state_path}: {error}"
                ) from error
            for shot_id, bean in rows:
                found[shot_id] = bean
        return found

    def bag_usage(self) -> tuple:
        """Doses by bean bag, summed in SQL, plus any retired tally.

        The dose prefill comes from the same read, so the two always agree.
        While the database cannot be read, the last usage read is served,
        and the live status still answers.
        """
        self._settle()
        try:
            with self.database.reading() as connection:
                retired = connection.execute(
                    "SELECT bag_id, dosed_g, dosed_shots, undosed_shots, "
                    "recent_doses_json FROM retired_bags"
                ).fetchall()
                totals = connection.execute(_BAG_TOTALS).fetchall()
                recent = connection.execute(_BAG_RECENT, (RECENT_DOSES,)).fetchall()
                prefill = connection.execute(
                    "SELECT value FROM meta WHERE key = 'last_dose'"
                ).fetchone()
        except sqlite3.Error as error:
            print(f"Could not read bag usage from {self.state_path}: {error}")
            served, prefill_dose = self._last_usage
            return {key: dict(value) for key, value in served.items()}, prefill_dose
        usage: dict = {}
        for bag_id, tally in _retired_from_disk(_retired_payload(retired)).items():
            usage[bag_id] = dict(tally, recent_doses=list(tally["recent_doses"]))
        for raw_id, grams, dosed, undosed in totals:
            bag_id = _bag_id(raw_id)
            if bag_id is None:
                continue
            entry = usage.get(bag_id)
            if entry is None:
                entry = usage[bag_id] = _empty_usage()
            entry["dosed_g"] += grams
            entry["dosed_shots"] += dosed
            entry["undosed_shots"] += undosed
        for raw_id, dose in recent:
            entry = usage.get(_bag_id(raw_id))
            if entry is not None:
                entry["recent_doses"].append(dose)
        for entry in usage.values():
            entry["dosed_g"] = round(entry["dosed_g"], 1)
        last_dose, _ = _memory_from_disk(
            {"last_dose": prefill[0] if prefill else None, "last_bean": None}
        )
        self._last_usage = (
            {key: dict(value) for key, value in usage.items()},
            last_dose,
        )
        return usage, last_dose

    def totals_on_local_day(self, day_stamp) -> tuple:
        """Shots, reliable volume and suspect volume on one local day, in SQL.

        Only that day's curves are read, and only for a shot whose
        ``volume_suspect`` is not known yet. While a write is still queued
        (a slow disk, or one that failed and waits for the next change),
        the rows are behind memory: a re-stamp after a clock step may not
        be in them yet. The totals then come from the summaries in memory,
        as they do when the database cannot be read.
        """
        try:
            wanted = date(*(int(part) for part in tuple(day_stamp)[:3]))
        except (TypeError, ValueError):
            return 0, 0.0, 0.0
        self._settle()
        if self._writes_pending():
            return self._totals_in_memory(wanted)
        try:
            return self._totals_in_sql(wanted)
        except sqlite3.Error as error:
            print(f"Could not read today's shots from {self.state_path}: {error}")
            return self._totals_in_memory(wanted)

    def _totals_in_sql(self, wanted: date) -> tuple:
        params = (
            (wanted - timedelta(days=2)).isoformat(),
            (wanted + timedelta(days=3)).isoformat(),
            wanted.isoformat(),
        )
        with self.database.reading() as connection:
            rows = connection.execute(
                f"SELECT id FROM shots WHERE {_ON_LOCAL_DAY}", params
            ).fetchall()
            suspects = self._suspect_ids(connection, [row[0] for row in rows])
            marks = _marks(len(suspects))
            count, reliable, omitted = connection.execute(
                "SELECT COUNT(*), "
                f"TOTAL(CASE WHEN id IN ({marks}) THEN 0 ELSE ml END), "
                f"TOTAL(CASE WHEN id IN ({marks}) THEN ml ELSE 0 END) "
                f"FROM shots WHERE {_ON_LOCAL_DAY}",
                (*suspects, *suspects, *params),
            ).fetchone()
        return int(count), float(reliable), float(omitted)

    def _totals_in_memory(self, wanted: date) -> tuple:
        """The same totals from the summaries in memory, which every write
        reaches first."""
        stamp = (wanted.year, wanted.month, wanted.day)
        with self._lock:
            picked = [
                dict(shot)
                for shot in self._shots
                if _local_day(shot.get("started_at", "")) == stamp
            ]
        try:
            derived = self._derive_all(picked)
        except sqlite3.Error as error:
            # The flags already worked out still count, those of the curves
            # read before the error included. Only a shot whose curve could
            # not be read is counted as reliable.
            print(f"Could not read today's curves from {self.state_path}: {error}")
            with self._lock:
                derived = {
                    shot["id"]: self._derived[shot["id"]]
                    for shot in picked
                    if shot["id"] in self._derived
                }
        reliable = omitted = 0.0
        for shot in picked:
            volume = float(shot["ml"])
            if derived.get(shot["id"], {}).get("volume_suspect"):
                omitted += volume
            else:
                reliable += volume
        return len(picked), reliable, omitted

    def _writes_pending(self) -> bool:
        with self._cv:
            return bool(self._ops)

    def _suspect_ids(self, connection: sqlite3.Connection, ids: list) -> list:
        """Which of ``ids`` have a suspect volume. Reads only unknown curves."""
        with self._lock:
            known = {
                shot_id: self._derived[shot_id]["volume_suspect"]
                for shot_id in ids
                if shot_id in self._derived
            }
            held = {
                shot_id: self._curves[shot_id]
                for shot_id in ids
                if shot_id not in known and shot_id in self._curves
            }
            summaries = {
                shot_id: dict(self._index[shot_id])
                for shot_id in ids
                if shot_id not in known and shot_id in self._index
            }
        fresh = {}
        for shot_id in ids:
            if shot_id in known:
                continue
            samples = held.get(shot_id)
            if samples is None:
                row = connection.execute(
                    "SELECT ml, samples_json FROM shots WHERE id = ?", (shot_id,)
                ).fetchone()
                samples = _samples_from_json(row[1]) if row else []
                ml = row[0] if row else None
            else:
                ml = summaries.get(shot_id, {}).get("ml")
            shot = summaries.get(shot_id)
            if shot is None:
                known[shot_id] = shot_volume_suspect(ml, samples)
                continue
            fresh[shot_id] = self._derive(shot, samples)
            known[shot_id] = fresh[shot_id]["volume_suspect"]
        if fresh:
            with self._lock:
                self._derived.update(fresh)
        return sorted(shot_id for shot_id, suspect in known.items() if suspect)

    def _settle(self) -> None:
        """Wait a moment for queued writes, so SQL sees the newest shot."""
        try:
            self.flush(timeout=self.SETTLE_SECONDS)
        except TimeoutError:
            pass

    # -- writes -----------------------------------------------------------

    def _keep_locked(self, shot: dict) -> dict:
        """Add a finished shot and queue its one insert. Nothing is trimmed."""
        samples = shot.pop("samples")
        self._shots.append(shot)
        self._index[shot["id"]] = shot
        self._curves[shot["id"]] = samples
        derived = self._derive(shot, samples)
        self._derived[shot["id"]] = derived
        self._queued_in[shot["id"]] = self._enqueue_op(
            _insert_shot(_shot_row(shot, samples), self._next_id)
        )
        self._trim_curves_locked()
        return self._present(shot, derived, samples)

    def update(self, shot_id: int, fields: dict) -> Optional[dict]:
        """Replace the optional notes on one shot, or move it to a bag, in one
        transaction.

        The same rules as :meth:`ShotHistory.update`. The transaction writes
        only the details this edit sets, ``bean_bag_id`` among them, and the
        remembered dose or bean only when it sets that. A write that fails
        for now stays queued and is written with the next change, as the JSON
        log's file is. One that can never succeed is undone by the writer,
        whether or not this call is still waiting, and raises
        :class:`ShotSaveError` here.

        The curve is read first, for the reply: if it cannot be read, nothing
        is changed and :class:`ShotReadError` is raised.
        """
        cleaned = clean_edit(fields)
        with self._lock:
            if shot_id not in self._index:
                return None
            samples = self._curves.get(shot_id)
            derived = self._derived.get(shot_id)
        if samples is None:
            try:
                samples = self._read_curves([shot_id]).get(shot_id, [])
            except sqlite3.Error as error:
                raise ShotReadError(
                    f"Could not read shot {shot_id} from {self.state_path}: {error}"
                ) from error
        with self._lock:
            shot = self._index.get(shot_id)
            if shot is None:
                return None
            replaced: dict = {}
            for key, value in cleaned.items():
                replaced[(shot_id, key)] = shot.get(key, _ABSENT)
                if value is None:
                    shot.pop(key, None)
                else:
                    shot[key] = value
            remembered = {}
            if cleaned.get("dose") is not None:
                replaced[(None, "last_dose")] = self._last_dose
                self._last_dose = remembered["last_dose"] = cleaned["dose"]
            if cleaned.get("bean"):
                replaced[(None, "last_bean")] = self._last_bean
                self._last_bean = remembered["last_bean"] = cleaned["bean"]
            generation = self._enqueue_op(
                _update_details(shot_id, dict(cleaned), remembered)
            )
            # Set before the writer can settle it: it takes _lock to do so.
            self._edits[generation] = replaced
            picked = dict(shot)
        self.flush(through=generation)
        with self._cv:
            dropped = generation in self._dropped
        if dropped:
            raise ShotSaveError(f"Could not save shot {shot_id} to {self.state_path}")
        with self._lock:
            # As it is now: an earlier edit of this shot that was dropped
            # while this one waited has been undone since. One queued after
            # this one and not written yet may still be dropped, so what it
            # replaced is shown instead.
            current = self._index.get(shot_id)
            if current is not None:
                picked = self._without_later_edits(shot_id, current, generation)
        if derived is None:
            derived = self._derive(picked, samples)
            with self._lock:
                self._derived[shot_id] = derived
        return self._present(picked, derived, samples)

    def _without_later_edits(self, shot_id: int, shot: dict, generation: int) -> dict:
        """``shot`` with what each edit queued after ``generation``, and not
        written yet, replaced put back. Hold ``_lock``."""
        shown = dict(shot)
        restored = set()
        for later in sorted(key for key in self._edits if key > generation):
            for (edited, field), value in self._edits[later].items():
                if edited != shot_id or field in restored:
                    continue
                # The first such edit replaced the value this one left.
                restored.add(field)
                if value is _ABSENT:
                    shown.pop(field, None)
                else:
                    shown[field] = value
        return shown

    def _undo_dropped_edit(self, generation: int) -> None:
        """Put back what a dropped edit replaced. Called by the writer.

        A later edit still queued that sets the same detail, or the same
        remembered dose or bean, now replaces the stored value instead, and
        puts it back if it is dropped too. Nothing it set is touched here.
        """
        with self._lock:
            replaced = self._edits.pop(generation, None)
            if replaced is None:
                return
            later = [
                self._edits[key] for key in sorted(self._edits) if key > generation
            ]
            for key, value in replaced.items():
                heir = next((edit for edit in later if key in edit), None)
                if heir is not None:
                    heir[key] = value
                    continue
                shot_id, field = key
                if shot_id is None:
                    if field == "last_dose":
                        self._last_dose = value
                    else:
                        self._last_bean = value
                    continue
                shot = self._index.get(shot_id)
                if shot is None:
                    continue
                if value is _ABSENT:
                    shot.pop(field, None)
                else:
                    shot[field] = value

    def _shift_unsynced(self, seconds: float) -> None:
        """Re-stamp unsynced shots in memory and in every stored row."""
        with self._lock:
            for shot in self._shots:
                if shot.get("clock_synced", True):
                    continue
                try:
                    shot["started_at"] = _shift_stamp(shot["started_at"], seconds)
                except ValueError:
                    continue
                shot["clock_synced"] = True
            active = self._active
            if active is not None and not active.clock_synced:
                active.started_at = _shift_stamp(active.started_at, seconds)
                active.clock_synced = True
            # Every unsynced row, whether or not its summary is in memory.
            self._enqueue_op(_shift_stored(seconds))

    def _trim_curves_locked(self) -> None:
        """Keep the newest curves and any not written yet. Hold ``_lock``."""
        with self._cv:
            saved = self._saved
            dropped = set(self._dropped)
        for shot_id, needed in list(self._queued_in.items()):
            # Written: wait_until_saved needs no entry for it any more.
            if needed <= saved and needed not in dropped:
                del self._queued_in[shot_id]
        if len(self._curves) <= self.RECENT_CURVES:
            return
        held = sorted(self._curves)
        keep = set(held[max(len(held) - self.RECENT_CURVES, 0) :])
        for shot_id in list(self._curves):
            if shot_id not in keep and shot_id not in self._queued_in:
                del self._curves[shot_id]

    def wait_until_saved(self, shot_id: int, timeout: float) -> str:
        """As :meth:`ShotHistory.wait_until_saved`, with dropped writes
        failed, and a commit whose checkpoint failed pending until the
        writer's next try of it works. A shot read at start is saved once
        the database's opening checkpoint, or a later one, has worked."""
        if not self.state_path:
            return "saved"
        with self._lock:
            # A shot read at start needs the opening checkpoint, generation 0.
            needed = self._queued_in.get(shot_id, 0)
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                if needed in self._dropped:
                    return "failed"
                if self._saved >= needed:
                    return "saved"
                syncing = self._unsynced is not None and self._unsynced >= needed
                if self._written >= self._generation and not syncing:
                    return "failed"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "pending"
                self._cv.wait(remaining)

    def close(self) -> None:
        """Flush, stop the writer, and close the database.

        The writer is told to stop even when the flush times out. The
        database is closed here once the writer has stopped; a writer still
        in a transaction closes it itself when it stops, and the timeout is
        raised without waiting for it.
        """
        writer = self._writer
        try:
            super().close()
        finally:
            with self._cv:
                self._stop = True
                self._cv.notify_all()
            if writer is None or not writer.is_alive():
                self.database.close()

    def _enqueue_op(self, op: Callable[[sqlite3.Connection], None]) -> int:
        """Queue one transaction. Call with ``_lock`` held, as ``_enqueue``."""
        with self._cv:
            self._generation += 1
            self._ops.append((self._generation, op))
            self._cv.notify()
            return self._generation

    def _write_loop(self) -> None:
        """Run queued transactions in order, each on its own.

        A transaction that fails stays at the front, with the ones after
        it, until the next change is queued: the order never changes, and
        a full or failing disk is not retried in a loop. One that can never
        succeed is dropped so the rest still go.
        """
        try:
            self._write_batches()
        finally:
            with self._cv:
                stopping = self._stop
            if stopping:
                self.database.close()

    def _write_batches(self) -> None:
        delay = self.SYNC_RETRY[0]
        while True:
            batch = self._next_batch(delay)
            if batch is None:
                return
            if not batch:
                # Only the checkpoint is run again; the commits stand.
                if self._retry_sync():
                    delay = self.SYNC_RETRY[0]
                else:
                    delay = min(delay * 2, self.SYNC_RETRY[1])
                continue
            delay = self.SYNC_RETRY[0]
            self._write_batch(batch)

    def _next_batch(self, delay: float) -> Optional[list]:
        """The ops to write, ``[]`` when a failed checkpoint is due to be
        tried again, or None to stop."""
        with self._cv:
            due = False
            while not self._stop and not self._has_new_ops() and not due:
                # Another store's checkpoint may have covered them since.
                self._count_checkpoints()
                if self._unsynced is None and self.database.synced:
                    self._cv.wait()
                else:
                    due = not self._cv.wait(delay)
            if self._has_new_ops():
                return list(self._ops)
            return [] if due else None

    def _retry_sync(self) -> bool:
        worked = self.database.sync()
        with self._cv:
            self._count_checkpoints()
        return worked

    def _write_batch(self, batch: list) -> None:
        for generation, op in batch:
            dropped = False
            try:
                with self.database.transaction() as connection:
                    # No other commit can come first under the write lock.
                    needs = self.database.commits + 1
                    op(connection)
            except _PERMANENT as error:
                print(f"Dropping a shot history write that cannot succeed: {error}")
                dropped = True
                # Nothing committed: it needs the commits before it.
                needs = self.database.commits
                # Before anyone hears of the drop, waiting or not.
                self._undo_dropped_edit(generation)
            except Exception as error:
                # Anything: a dead writer would leave every later shot
                # unsaved and every flush() timing out.
                print(f"Could not save shot history to {self.state_path}: {error}")
                break
            self._publish(generation, dropped, needs)
        with self._cv:
            # The rest were tried and wait for a newer change.
            self._written = max(self._written, batch[-1][0])
            self._cv.notify_all()

    def _publish(self, generation: int, dropped: bool, needs: int) -> None:
        """Publish one op's outcome as soon as it is known.

        A caller waiting for it goes on at once, not after the slower ops
        written in the same batch. ``needs`` is the database commit that
        must be on disk for it to count as saved.
        """
        with self._lock:
            for key in [key for key in self._edits if key <= generation]:
                del self._edits[key]
        with self._cv:
            # Written: never run again, even while not yet synced.
            self._ops = [item for item in self._ops if item[0] > generation]
            if needs <= self.database.synced_through:
                # This commit and every one before it are on disk.
                self._saved = generation
                self._unsynced = None
            else:
                # The checkpoint alone is tried again.
                self._unsynced = generation
                self._unsynced_commit = needs
            if dropped:
                self._dropped.add(generation)
            self._written = generation
            self._cv.notify_all()

    def flush(self, timeout: float = 5.0, through: Optional[int] = None) -> None:
        """As :meth:`ShotHistory.flush`, or until ``through`` was written.

        An edit waits for its own transaction only: a later one in the same
        batch can take longer.
        """
        deadline = time.monotonic() + timeout
        with self._cv:
            target = self._generation if through is None else through
            while self._written < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("shot history write did not finish")
                self._cv.wait(remaining)

    def _has_new_ops(self) -> bool:
        # Ops at or before _written were tried and failed: they wait for a
        # newer change before they are tried again.
        return bool(self._ops) and self._generation > self._written


def _retired_payload(rows: list) -> dict:
    """``retired_bags`` rows in the JSON log's shape, for the same parser."""
    payload = {}
    for bag_id, grams, dosed, undosed, recent_text in rows:
        try:
            recent = json.loads(recent_text)
        except (TypeError, ValueError):
            recent = []
        payload[bag_id] = {
            "dosed_g": grams,
            "dosed_shots": dosed,
            "undosed_shots": undosed,
            "recent_doses": recent,
        }
    return payload


def next_shot_id(stored, highest: Optional[int]) -> int:
    """The id the next shot takes: above every stored shot, and not below
    the ``next_id`` kept in ``meta``. A bad stored value counts as 1."""
    if isinstance(stored, bool) or not isinstance(stored, int) or stored < 1:
        stored = 1
    return max(stored, (highest or 0) + 1)


def shot_from_row(row: Sequence, samples: list) -> dict:
    """A ``shots`` row, without ``samples_json``, and its curve as the JSON
    log's record: read by the JSON log's own rules.

    Raises ``TypeError`` or ``ValueError`` for a row the JSON log would
    not load.
    """
    raw = dict(zip(_SHOT_COLUMNS, row))
    raw["clock_synced"] = raw["clock_synced"] == 1
    raw["simulated"] = raw["simulated"] == 1
    raw["samples"] = samples
    return _shot_from_disk(raw)


def read_references(connection: sqlite3.Connection) -> dict:
    """The reference shots as the JSON file's loader returns them."""
    beans = connection.execute(
        "SELECT bean_key, shot_id FROM reference_shots"
    ).fetchall()
    settings = connection.execute(
        "SELECT default_id, live_overlay FROM reference_settings LIMIT 1"
    ).fetchone()
    payload: dict = {"beans": dict(beans)}
    if settings is not None:
        payload["default"] = settings[0]
        payload["live_overlay"] = {0: False, 1: True}.get(settings[1], True)
    parsed = _parse_references(payload)
    parsed["beans"] = dict(sorted(parsed["beans"].items()))
    return parsed


def read_bags(connection: sqlite3.Connection) -> dict:
    """The bean bags and their settings as the JSON file's loader returns
    them."""
    rows = connection.execute(
        "SELECT id, name, roaster, roast_date, weight_g, open_date, archived "
        "FROM bean_bags ORDER BY id"
    ).fetchall()
    settings = connection.execute(
        "SELECT next_id, active_id, low_shots FROM bean_settings LIMIT 1"
    ).fetchone()
    payload: dict = {
        "version": BEANS_FILE_VERSION,
        "bags": [
            {
                "id": bag_id,
                "name": name,
                "roaster": roaster,
                "roast_date": roast_date,
                "weight_g": weight_g,
                "open_date": open_date,
                "archived": archived == 1,
            }
            for bag_id, name, roaster, roast_date, weight_g, open_date, archived in rows
        ],
    }
    if settings is not None:
        payload["next_id"], payload["active_id"], payload["low_shots"] = settings
    return _parse_beans(payload)


def _insert_shot(row: tuple, next_id: int) -> Callable[[sqlite3.Connection], None]:
    def op(connection: sqlite3.Connection) -> None:
        connection.execute(_INSERT_SHOT, row)
        _set_meta(connection, "next_id", next_id)

    return op


def _update_details(
    shot_id: int, changes: dict, remembered: dict
) -> Callable[[sqlite3.Connection], None]:
    """The details one edit sets, and the dose or bean it makes the prefill.

    Only those: a value another edit set and has not written yet is never
    carried along. ``changes`` keys are detail fields or ``bean_bag_id``,
    each a column of ``shots``, checked by the caller.
    """
    assignments = ", ".join(f"{key} = ?" for key in changes)

    def op(connection: sqlite3.Connection) -> None:
        if changes:
            cursor = connection.execute(
                f"UPDATE shots SET {assignments} WHERE id = ?",
                (*changes.values(), shot_id),
            )
            stored = cursor.rowcount == 1
        else:
            stored = (
                connection.execute(
                    "SELECT 1 FROM shots WHERE id = ?", (shot_id,)
                ).fetchone()
                is not None
            )
        if not stored:
            # The shot's insert was dropped: no prefill from an edit of it.
            raise sqlite3.IntegrityError(f"shot {shot_id} is not stored")
        for key, value in remembered.items():
            _set_meta(connection, key, value)

    return op


def _shift_stored(seconds: float) -> Callable[[sqlite3.Connection], None]:
    def op(connection: sqlite3.Connection) -> None:
        rows = connection.execute(
            "SELECT id, started_at FROM shots WHERE clock_synced = 0"
        ).fetchall()
        for shot_id, stamp in rows:
            try:
                moved = _shift_stamp(stamp, seconds)
            except (TypeError, ValueError):
                continue
            connection.execute(
                "UPDATE shots SET started_at = ?, clock_synced = 1 WHERE id = ?",
                (moved, shot_id),
            )

    return op


class SqliteReferenceShots(ReferenceShots):
    """The reference shots in the ``reference_shots`` and
    ``reference_settings`` tables. The API is :class:`ReferenceShots`'s.

    A change is one transaction that replaces both tables. A failed one
    leaves the previous rows, and the previous references stay in use.
    """

    def __init__(self, database: Database):
        super().__init__(state_path=None)
        self.database = database
        self.state_path = database.path
        try:
            loaded = self._read_stored()
        except sqlite3.Error as error:
            raise StorageError(
                f"Could not read the reference shots in {self.state_path}: {error}"
            ) from error
        self._beans = loaded["beans"]
        self._default = loaded["default"]
        self._live_overlay = loaded["live_overlay"]

    def _read_stored(self) -> dict:
        with self.database.reading() as connection:
            return read_references(connection)

    def _save_locked(self) -> None:
        try:
            with self.database.transaction() as connection:
                connection.execute("DELETE FROM reference_shots")
                connection.executemany(
                    "INSERT INTO reference_shots (bean_key, shot_id) VALUES (?, ?)",
                    sorted(self._beans.items()),
                )
                connection.execute("DELETE FROM reference_settings")
                connection.execute(
                    "INSERT INTO reference_settings (default_id, live_overlay) "
                    "VALUES (?, ?)",
                    (self._default, 1 if self._live_overlay else 0),
                )
        except sqlite3.Error as error:
            raise ReferenceSaveError(
                f"Could not save reference shots to {self.state_path}: {error}"
            ) from error
        self._unsaved = False

    def _file_holds_locked(self) -> Optional[bool]:
        """Whether the database holds the references in memory. None: unreadable."""
        try:
            return self._read_stored() == self._payload_locked()
        except (sqlite3.Error, ValueError):
            return None


class SqliteBeanBags(BeanBags):
    """The bean bags in the ``bean_bags`` and ``bean_settings`` tables.

    The API is :class:`BeanBags`'s. A change is one transaction that
    replaces both tables, so a bag and the settings move together. A failed
    one leaves the previous rows, and the previous bags stay in use. How
    much is left is worked out from the shots' doses, in SQL.
    """

    def __init__(self, database: Database, today: Optional[Callable[[], date]] = None):
        super().__init__(state_path=None, today=today)
        self.database = database
        self.state_path = database.path
        try:
            loaded = self._read_stored()
        except sqlite3.Error as error:
            raise StorageError(
                f"Could not read the bean bags in {self.state_path}: {error}"
            ) from error
        self._bags = loaded["bags"]
        self._next_id = loaded["next_id"]
        self._active_id = loaded["active_id"]
        self._low_shots = loaded["low_shots"]
        self._published_active = self._active_id

    def _read_stored(self) -> dict:
        with self.database.reading() as connection:
            return read_bags(connection)

    def _save_locked(self, keep_backup: bool = True) -> None:
        # keep_backup is the JSON file's .bak. A transaction needs none.
        _ = keep_backup
        rows = [
            (
                bag["id"],
                bag["name"],
                bag.get("roaster"),
                bag.get("roast_date"),
                bag["weight_g"],
                bag.get("open_date"),
                1 if bag.get("archived") else 0,
            )
            for bag in self._bags.values()
        ]
        try:
            with self.database.transaction() as connection:
                connection.execute("DELETE FROM bean_bags")
                connection.executemany(
                    "INSERT INTO bean_bags (id, name, roaster, roast_date, weight_g, "
                    "open_date, archived) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    rows,
                )
                connection.execute("DELETE FROM bean_settings")
                connection.execute(
                    "INSERT INTO bean_settings (next_id, active_id, low_shots) "
                    "VALUES (?, ?, ?)",
                    (self._next_id, self._active_id, self._low_shots),
                )
        except sqlite3.Error as error:
            raise BagSaveError(
                f"Could not save bean bags to {self.state_path}: {error}"
            ) from error
        self._unsaved = False

    def _file_holds_locked(self) -> Optional[bool]:
        """Whether the database holds the bags in memory. None: unreadable."""
        try:
            stored = self._read_stored()
        except (sqlite3.Error, ValueError):
            return None
        return stored == {
            "bags": dict(sorted(self._bags.items())),
            "next_id": self._next_id,
            "active_id": self._active_id,
            "low_shots": self._low_shots,
        }
