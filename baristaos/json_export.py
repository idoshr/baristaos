"""Write the SQLite stores back out as the previous release's JSON files.

This is for going back: to a release that reads only JSON, or to
``STORAGE_BACKEND=json``. The shots, reference shots and bean bags in the
database are written as the three files the JSON backend loads, in its
format: the shot log, the reference shots and the bean bags. Each file is
named after the setting the JSON backend reads it from
(``SHOT_HISTORY_STATE``, ``REFERENCE_SHOTS_STATE`` and ``BEAN_BAGS_STATE``,
so ``shot_history.json``, ``reference_shots.json`` and ``beans.json`` by
default, and the ``sim_`` names for the simulator). Every value is read
with the rules the SQLite stores load with, so the files hold what the
dashboard showed. Nothing is imported the other way.

It only reads, and is run with the service stopped:

- The database is opened in SQLite's exclusive locking mode, which a
  connection gets only while no other one has the file open. While the
  service, or any other process, has the database open, the export stops
  and says to stop the service. It never takes the database from a
  writer. Once it holds it, every table is read in one transaction, so the
  three files agree with each other.
- The files go into a new folder, which must not exist yet. They are
  written in a hidden folder beside it, which is renamed into place once
  all three are complete, so a failed export leaves no folder behind. No
  file that exists is replaced: not the JSON files the SQLite backend left
  as they were, which stay as the backup, and not anything else.
- A shot's ``yield_g`` is written with it. The JSON loader of every release
  reads only the keys it knows, so an older one loads the shot without its
  yield, and drops it from the file when it next writes the log. The
  database keeps it.
- Every shot is written. The database is not trimmed, changed, renamed or
  deleted. ``visualizer.json`` is not read or written.
- Paths are named without moving anything: a ``~/.smart_espresso`` that
  the service would move to ``~/.baristaos`` on its next start is read
  where it is.

A ``-wal`` that a service which did not stop cleanly left with changes in
it is read, and left as it is with the database file: the service folds it
in when it starts again. Python 3.11 cannot ask SQLite for that
(``Connection.setconfig`` is 3.12 and later), and closing the connection
would fold it in. There the export refuses such a database before opening
it, and says to stop the service, or start and stop it once.
"""

import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Iterator, Optional, Sequence, TextIO, Tuple, TypeVar
from urllib.parse import quote

from baristaos.bean_bags import FILE_VERSION as BEANS_FILE_VERSION
from baristaos.json_store import _fsync_directory, dumps_compact
from baristaos.reference_shots import FILE_VERSION as REFERENCES_FILE_VERSION
from baristaos.shot_history import FILE_VERSION as SHOTS_FILE_VERSION
from baristaos.shot_history import ShotHistory, _memory_from_disk, _retired_from_disk
from baristaos.sqlite_store import (
    _SHOT_COLUMNS,
    DatabaseFile,
    StorageError,
    _retired_payload,
    _samples_from_json,
    database_names,
    next_shot_id,
    read_bags,
    read_references,
    shot_from_row,
)
from baristaos.state_home import STATE_DIR, current_state_dir, expand_state_path

# The JSON backend's files are 0600: they are written through mkstemp.
FILE_MODE = 0o600
# How many shots the previous release keeps in its JSON log.
PREVIOUS_CAP = ShotHistory.MAX_SHOTS
FOLDER_PREFIX = "json-export-"
T = TypeVar("T")
# Python 3.11 only. A running service also has changes in its -wal, and
# only opening the database tells the two apart, so this names both.
FOLD_IT_FIRST = (
    "The database {path} has changes in its -wal that are not in the "
    "database file yet: BaristaOS, or another program, still has it open, "
    "or the service did not stop cleanly. Stop the service first (sudo "
    "systemctl stop baristaos). If it was already stopped, start it and stop "
    "it again (sudo systemctl start baristaos, then sudo systemctl stop "
    "baristaos), which folds the changes in. This Python cannot read them "
    "without changing the database file, so it was not opened; Python 3.12 "
    "or later, such as /opt/baristaos/.venv/bin/python, can. Nothing was "
    "written."
)
STOP_THE_SERVICE = (
    "Another process has the database {path} open, most likely BaristaOS "
    "itself. Stop the service first (sudo systemctl stop baristaos), then "
    "run the export again. Nothing was written."
)


class ExportError(RuntimeError):
    """The export did not run, or stopped. It left no folder behind."""


@dataclass(frozen=True)
class ExportedFile:
    """One file of the export, the setting that names it, and where the JSON
    backend reads it from: ``rollback_path``."""

    setting: str
    path: str
    rollback_path: str
    count: int


@dataclass(frozen=True)
class ExportResult:
    """What an export wrote. ``skipped`` counts rows that could not be read:
    the SQLite store does not show them either."""

    database: str
    folder: str
    shot_log: ExportedFile
    references: ExportedFile
    beans: ExportedFile
    skipped: int
    # How many shots the previous release keeps in its JSON log.
    previous_cap: int = PREVIOUS_CAP

    @property
    def files(self) -> tuple:
        return (self.shot_log, self.references, self.beans)

    @property
    def past_previous_cap(self) -> bool:
        """Whether the previous release keeps fewer shots than were written."""
        return self.shot_log.count > self.previous_cap


def default_folder(database: str, now: Optional[datetime] = None) -> str:
    """A new folder beside the database, named for the local time."""
    moment = now or datetime.now()
    folder = os.path.dirname(expand_state_path(database, move_legacy=False))
    return os.path.join(folder, FOLDER_PREFIX + moment.strftime("%Y%m%d-%H%M%S"))


def export_json(
    database: str,
    folder: str,
    shot_history_path: str,
    reference_path: str,
    beans_path: str,
    previous_cap: int = PREVIOUS_CAP,
    others: Sequence[Tuple[str, str]] = (),
) -> ExportResult:
    """Write the database's stores as JSON files in the new ``folder``.

    ``database`` is the SQLite file. The three JSON paths are the files the
    JSON backend reads with the same settings: each file in ``folder``
    takes the name of its path, and ``rollback_path`` in the result is
    where it goes, as an absolute path. ``previous_cap`` is the JSON log's cap the rollback
    gets (``SHOT_HISTORY_MAX``); it only goes into the result. ``others``
    pairs each other state file the service keeps with its setting, such as
    ``("MACHINE_PROFILE_STATE", path)``: the folder may not take their
    names either. Raises
    :class:`ExportError`, leaving no folder, when the database is open
    elsewhere, cannot be read, or the folder exists.
    """
    source = DatabaseFile(database, move_legacy=False)
    named = (
        ("SHOT_HISTORY_STATE", _named(shot_history_path)),
        ("REFERENCE_SHOTS_STATE", _named(reference_path)),
        ("BEAN_BAGS_STATE", _named(beans_path)),
    )
    names = _file_names(named)
    # Absolute, as the service resolves them from its working folder: the
    # restore is run from another one. Spelled as configured, ``..`` and all:
    # after a link, ``..`` leads where the link goes, not back.
    targets = [(setting, _absolute(path)) for setting, path in named]
    kept = [(setting, _absolute(_named(path))) for setting, path in others if path]
    _check_stores_apart(targets, kept)
    out = os.path.abspath(_named(folder))
    if os.path.lexists(out):
        raise ExportError(_already_exists(out))
    _check_names_are_free(out, names, targets + kept, source)
    _check_state_folder_stays(out)
    if not os.path.isfile(source.real_path):
        raise ExportError(
            f"There is no database at {source.path}. Check SHOT_HISTORY_STATE "
            "and whether this is the simulator (--sim or ADC_TYPE=SIM): the "
            "database is in that file's folder."
        )
    try:
        source.check_before_open()
    except StorageError as error:
        raise ExportError(f"{error}. Nothing was written.") from error
    except (OSError, sqlite3.Error) as error:
        # sqlite3.Error: a copy SQLite cannot read, such as a cut-off file.
        raise ExportError(
            f"Could not read the database {source.path}: {error}. Nothing was "
            "written."
        ) from error
    if not _can_keep_wal() and _wal_has_changes(source):
        raise ExportError(FOLD_IT_FIRST.format(path=source.path))

    parent = os.path.dirname(out)
    if not os.path.isdir(parent):
        raise ExportError(f"Could not create {out}: there is no folder {parent}")
    try:
        staging = tempfile.mkdtemp(prefix=f".{os.path.basename(out)}.tmp-", dir=parent)
    except OSError as error:
        raise ExportError(f"Could not create {out}: {error}") from error
    try:
        counts = _write_all(source, staging, names)
        _fsync_directory(staging)
        _publish(staging, out)
    except BaseException as error:
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(error, OSError):
            raise ExportError(f"Could not write {out}: {error}") from error
        raise
    try:
        _fsync_directory(parent)
    except OSError as error:
        print(f"The export is complete, but {parent} could not be synced: {error}")

    files = [
        ExportedFile(setting, os.path.join(out, name), rollback, count)
        for (setting, rollback), name, count in zip(targets, names, counts["files"])
    ]
    return ExportResult(
        database=source.path,
        folder=out,
        shot_log=files[0],
        references=files[1],
        beans=files[2],
        skipped=counts["skipped"],
        previous_cap=previous_cap,
    )


def _absolute(path: str) -> str:
    """``path`` from the working folder, its parts as they are written."""
    return path if os.path.isabs(path) else os.path.join(os.getcwd(), path)


def _resolved(path: str) -> set:
    """The names ``path`` reaches: the file a link leads to, and the entry.

    A write replaces the entry, so a link there counts as both, as the
    service's own check counts it.
    """
    folder, entry = os.path.split(path)
    return {os.path.realpath(path), os.path.join(os.path.realpath(folder), entry)}


def _check_stores_apart(targets: list, others: list) -> None:
    """Refuse a JSON destination that another state file also uses.

    The JSON backend does not start with two stores on one file, counting
    each file's ``.bak``, and installing the export there would put one
    store's file over the other's.
    """
    stores = targets + others
    for index, (setting, path) in enumerate(targets):
        mine = _resolved(path) | _resolved(path + ".bak")
        for other, theirs in stores[index + 1 :]:
            if mine & (_resolved(theirs) | _resolved(theirs + ".bak")):
                raise ExportError(
                    f"{setting} ({path}) and {other} ({theirs}) name the same "
                    "file, counting each file's .bak. The JSON backend does "
                    "not start with two stores on one file: give each its own "
                    "file before rolling back. Nothing was written."
                )


def _check_names_are_free(
    out: str, names: list, targets: list, source: DatabaseFile
) -> None:
    """Refuse an ``out``, or a file in it, on a name a state file or the
    database uses.

    Such a name can be free now, as a JSON file SQLite never made, or a
    ``-wal`` after a clean stop. A folder there would stop the restore
    copying the file in, the service loading that store, or SQLite opening
    the database again. A file of the export there would be installed on
    its own, before the restore, beside the other stores' old files.
    """
    reserved = [
        (f"{path} (or its .bak), the file {setting} names", (path, path + ".bak"))
        for setting, path in targets
    ]
    # SQLite keeps -wal and -shm beside the file a link leads to, and looks
    # for a -journal there on every open: a folder at any of them stops it.
    database = tuple(
        name
        for path in (source.path, source.real_path)
        for name in database_names(path) + (path + "-journal",)
    )
    reserved.append(
        (f"the database {source.path} (or its -wal, -shm or -journal)", database)
    )
    for made in (out, *(os.path.join(out, name) for name in names)):
        taken = _resolved(made)
        for owner, paths in reserved:
            if any(taken & _resolved(path) for path in paths):
                what = "that name" if made == out else f"{made}, a file in it,"
                raise ExportError(
                    f"Could not create {out}: {what} is for {owner}. Name "
                    "another folder with --out. Nothing was written."
                )


def _check_state_folder_stays(out: str) -> None:
    """Refuse an ``out`` that would fill an empty ``~/.baristaos``.

    While ``~/.baristaos`` is empty and the legacy folder holds the state,
    the service moves the legacy folder there on its next start. A folder
    in it would make the service start from it instead, without the shots.
    """
    current = current_state_dir()
    new = os.path.join(os.path.expanduser("~"), STATE_DIR)
    if current == new:
        return
    real_new, real_out = os.path.realpath(new), os.path.realpath(out)
    if real_out == real_new or real_out.startswith(real_new + os.sep):
        raise ExportError(
            f"Could not create {out}: the service moves {current} to {new} on "
            f"its next start, which it does only while {new} is empty. A "
            f"folder there would make it start from {new}, without your "
            "shots. Name a folder elsewhere with --out. Nothing was written."
        )


def _named(path: str) -> str:
    """``path`` with ``~`` expanded. A legacy state folder is not moved."""
    return expand_state_path(path, move_legacy=False)


def _already_exists(out: str) -> str:
    return (
        f"{out} already exists. Name a folder that does not exist yet: the "
        "export never replaces a file."
    )


def _publish(staging: str, out: str) -> None:
    """Rename the finished ``staging`` folder to ``out``, still unused.

    A rename replaces an empty folder, so one that appeared at ``out``
    during the export would be lost. ``out`` is made here first, which
    fails if anything is there, and the rename replaces only that folder.
    """
    try:
        os.mkdir(out, 0o700)
    except FileExistsError as error:
        raise ExportError(_already_exists(out)) from error
    try:
        os.rename(staging, out)
    except BaseException:
        try:
            os.rmdir(out)
        except OSError:
            # Not empty: something else put a file in it. Leave it.
            pass
        raise


def _file_names(targets) -> list:
    """Each target's file name in the export.

    Two stores can have the same file name in different folders. The later
    one then gets its setting in front (``BEAN_BAGS_STATE-beans.json``), so
    neither hides the other; where each goes is in the result.
    """
    names: list = []
    for setting, path in targets:
        name = os.path.basename(path)
        if not name:
            raise ExportError(f"{setting} {path!r} names a folder, not a file")
        if name in names:
            name = f"{setting}-{name}"
        if name in names:
            raise ExportError(
                f"{setting} gives a file name, {name}, that another JSON "
                "store's file has in the export. Give each one its own file "
                "name."
            )
        names.append(name)
    return names


def _write_all(source: DatabaseFile, staging: str, names: list) -> dict:
    """Read the database alone, in one transaction, into the three files."""
    try:
        with _alone(source) as connection:
            # Again, now that no other connection can change the file.
            source.check_connection(connection)
            shots, skipped = _write_file(
                staging, names[0], lambda out: _write_shot_log(connection, out)
            )
            references = read_references(connection)
            _write_file(
                staging,
                names[1],
                lambda out: out.write(_references_text(references)),
            )
            bags = read_bags(connection)
            _write_file(staging, names[2], lambda out: out.write(_bags_text(bags)))
    except StorageError as error:
        raise ExportError(f"{error}. Nothing was written.") from error
    except sqlite3.Error as error:
        if _busy(error):
            raise ExportError(STOP_THE_SERVICE.format(path=source.path)) from error
        raise ExportError(
            f"Could not read the database {source.path}: {error}. Nothing was "
            "written."
        ) from error
    held = len(references["beans"]) + (references["default"] is not None)
    return {"files": (shots, held, len(bags["bags"])), "skipped": skipped}


@contextmanager
def _alone(source: DatabaseFile) -> Iterator[sqlite3.Connection]:
    """The database, open in this connection only, in one read transaction.

    In exclusive locking mode a WAL database needs an exclusive lock on the
    file, which SQLite cannot get while any other connection has it open.
    It does not wait for one (``timeout=0``): a running service is reported,
    not waited out. ``mode=rw`` opens only a file that exists.
    """
    uri = f"file:{quote(source.real_path)}?mode=rw"
    connection = sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)
    try:
        connection.execute("PRAGMA locking_mode = EXCLUSIVE")
        # EXCLUSIVE also covers a database that is not in WAL mode.
        connection.execute("BEGIN EXCLUSIVE")
        try:
            yield connection
        finally:
            # Nothing was written: this ends the read.
            if connection.in_transaction:
                connection.execute("ROLLBACK")
    finally:
        _keep_wal(connection, source)
        connection.close()


def _can_keep_wal() -> bool:
    """Whether SQLite can be asked not to fold a ``-wal`` in on close."""
    return sys.version_info >= (3, 12)


def _wal_has_changes(source: DatabaseFile) -> bool:
    try:
        return os.path.getsize(source.real_path + "-wal") > 0
    except OSError:
        return False


def _keep_wal(connection: sqlite3.Connection, source: DatabaseFile) -> None:
    """Leave a ``-wal`` that holds changes as it is, with the database file.

    Closing the last connection would fold the ``-wal`` into the database
    file, even when the checks refused it. SQLite is asked not to. A
    ``-wal`` this connection made, which is empty, is still removed. In
    exclusive locking mode the ``-shm`` is never opened.
    """
    if sys.version_info < (3, 12):
        # No Connection.setconfig: such a -wal was refused before opening.
        return
    if _wal_has_changes(source):
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)


def _busy(error: sqlite3.Error) -> bool:
    """Whether SQLite refused because another connection has the file."""
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and code & 0xFF in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


def _write_file(folder: str, name: str, write: Callable[[TextIO], T]) -> T:
    """Create ``name`` in ``folder``, which must not hold it, and sync it.

    ``write`` gets the open file and returns what the result reports.
    """
    path = os.path.join(folder, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        result = write(handle)
        handle.flush()
        os.fsync(handle.fileno())
    return result


def _write_shot_log(connection: sqlite3.Connection, out: TextIO) -> tuple:
    """Every shot, one at a time, in the JSON log's file format.

    The same text :meth:`ShotHistory._snapshot_locked` writes: the version
    and next id, the shots oldest first, then the remembered dose and bean
    and the bags' tally of shots that left the log, each only when set.
    Shots are streamed, so a database with years of curves is never held
    in memory at once. Returns how many shots were written and how many
    rows could not be read.
    """
    meta = dict(connection.execute("SELECT key, value FROM meta"))
    highest = connection.execute("SELECT MAX(id) FROM shots").fetchone()[0]
    retired = _retired_from_disk(
        _retired_payload(
            connection.execute(
                "SELECT bag_id, dosed_g, dosed_shots, undosed_shots, "
                "recent_doses_json FROM retired_bags"
            ).fetchall()
        )
    )
    last_dose, last_bean = _memory_from_disk(
        {"last_dose": meta.get("last_dose"), "last_bean": meta.get("last_bean")}
    )
    header = dumps_compact(
        {
            "version": SHOTS_FILE_VERSION,
            "next_id": next_shot_id(meta.get("next_id"), highest),
        }
    )
    out.write(header[:-1] + ',"shots":[')
    written = skipped = 0
    # The export does not migrate: a database this release has not opened yet
    # may lack the newest columns.
    stored = {row[1] for row in connection.execute("PRAGMA table_info(shots)")}
    columns = ", ".join(
        name if name in stored else f"NULL AS {name}" for name in _SHOT_COLUMNS
    )
    rows = connection.execute(f"SELECT {columns}, samples_json FROM shots ORDER BY id")
    for row in rows:
        try:
            shot = shot_from_row(row[:-1], _samples_from_json(row[-1]))
        except (TypeError, ValueError) as error:
            print(f"Leaving out a shot that cannot be read: {error}")
            skipped += 1
            continue
        if written:
            out.write(",")
        out.write(dumps_compact(shot))
        written += 1
    out.write("]")
    memory: dict = {}
    if last_dose is not None:
        memory["last_dose"] = last_dose
    if last_bean:
        memory["last_bean"] = last_bean
    if retired:
        memory["retired_bags"] = {
            str(bag_id): retired[bag_id] for bag_id in sorted(retired)
        }
    if memory:
        out.write("," + dumps_compact(memory)[1:-1])
    out.write("}\n")
    return written, skipped


def _references_text(references: dict) -> str:
    """The reference file as :class:`ReferenceShots` writes it."""
    payload = {"version": REFERENCES_FILE_VERSION}
    payload.update(references)
    return dumps_compact(payload) + "\n"


def _bags_text(bags: dict) -> str:
    """The bean bags file as :class:`BeanBags` writes it."""
    payload = {
        "version": BEANS_FILE_VERSION,
        "next_id": bags["next_id"],
        "active_id": bags["active_id"],
        "low_shots": bags["low_shots"],
        "bags": [dict(bag) for bag in bags["bags"].values()],
    }
    return dumps_compact(payload) + "\n"
