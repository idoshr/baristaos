"""Where the shot log, the reference shots and the bean bags are kept.

``STORAGE_BACKEND`` picks one of two backends behind the same store APIs
(:class:`~baristaos.shot_history.ShotHistory`,
:class:`~baristaos.reference_shots.ReferenceShots` and
:class:`~baristaos.bean_bags.BeanBags`):

- ``sqlite``, the default: all three in one database, ``baristaos.db`` in
  the shot history's folder (``sim_baristaos.db`` in the simulator). Every
  shot is kept. See ``sqlite_store.py``.
- ``json``: the previous release's files, ``shot_history.json``,
  ``reference_shots.json`` and ``beans.json``. It still keeps the last 200
  shots. It stays for one release as a fallback.

Nothing moves between them. SQLite starts empty and never reads, writes,
renames or deletes the JSON files, so switching back to ``json`` returns
to the data from before the upgrade. Shots saved in SQLite don't show
there unless ``main.py export-json`` (``json_export.py``) wrote them out
as new JSON files first, for going back. Any other value is refused at
startup.
"""

import os
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

from baristaos.bean_bags import BeanBags
from baristaos.channeling_guard import ChannelingThresholds
from baristaos.reference_shots import ReferenceShots
from baristaos.shot_history import ShotHistory
from baristaos.sqlite_store import (
    DATABASE_NAME,
    SIM_DATABASE_NAME,
    Database,
    SqliteBeanBags,
    SqliteReferenceShots,
    SqliteShotHistory,
)
from baristaos.state_home import expand_state_path

BACKEND_VARIABLE = "STORAGE_BACKEND"
SQLITE = "sqlite"
JSON = "json"
BACKENDS = (SQLITE, JSON)
DEFAULT_BACKEND = SQLITE


def storage_backend(environ: Optional[Mapping[str, str]] = None) -> str:
    """``sqlite`` or ``json`` from ``STORAGE_BACKEND``. Unset or empty is sqlite.

    Case and surrounding spaces are ignored. Any other value raises
    ``ValueError`` naming the variable, before a store is opened.
    """
    env = os.environ if environ is None else environ
    raw = env.get(BACKEND_VARIABLE)
    value = (raw or "").strip().lower()
    if not value:
        return DEFAULT_BACKEND
    if value not in BACKENDS:
        raise ValueError(f"{BACKEND_VARIABLE} must be sqlite or json, not {raw!r}")
    return value


def database_path(shot_history_path: str, sim: bool, move_legacy: bool = True) -> str:
    """The database: in the shot history file's folder, ``sim_`` in the simulator.

    ``shot_history_path`` is the JSON shot log the setting points at
    (``SHOT_HISTORY_STATE`` or its default). Only its folder is used.
    ``move_legacy=False`` never moves the legacy state folder: see
    :func:`~baristaos.state_home.expand_state_path`.
    """
    folder = os.path.dirname(expand_state_path(shot_history_path, move_legacy))
    return os.path.join(folder, SIM_DATABASE_NAME if sim else DATABASE_NAME)


def before_upgrade_note(
    shot_history_path: str, reference_path: str, beans_path: str
) -> Optional[dict]:
    """Where the previous release's JSON files are, or None when there are none.

    Any of the three files, or its ``.bak``, counts. ``folders`` lists the
    folders that hold one, each once, in that order, written with ``~`` for
    the home folder. With the default paths that is ``["~/.baristaos"]``.
    """
    folders: list[str] = []
    home = os.path.expanduser("~")
    for path in (shot_history_path, reference_path, beans_path):
        expanded = expand_state_path(path)
        if not (os.path.exists(expanded) or os.path.exists(expanded + ".bak")):
            continue
        # Absolute, so a bare file name names the folder it is in.
        folder = os.path.dirname(os.path.abspath(expanded))
        if folder == home or folder.startswith(home + os.sep):
            folder = "~" + folder[len(home) :]
        if folder not in folders:
            folders.append(folder)
    if not folders:
        return None
    return {"folders": folders, "setting": f"{BACKEND_VARIABLE}={JSON}"}


@dataclass
class Stores:
    """The three stores of one backend. ``close`` closes the database too."""

    backend: str
    shot_history: ShotHistory
    references: ReferenceShots
    beans: BeanBags

    def close(self) -> None:
        self.shot_history.close()


def open_shot_history(
    backend: str,
    shot_history_path: str,
    sim: bool,
    max_shots: int = ShotHistory.MAX_SHOTS,
    channeling: Optional[ChannelingThresholds] = None,
) -> ShotHistory:
    """The shot log alone, for a machine running without the dashboard."""
    if backend == JSON:
        return ShotHistory(
            state_path=shot_history_path,
            max_shots=max_shots,
            simulated=sim,
            channeling=channeling,
        )
    database = Database(database_path(shot_history_path, sim))
    try:
        return SqliteShotHistory(
            database, max_shots=max_shots, simulated=sim, channeling=channeling
        )
    except BaseException:
        database.close()
        raise


def open_stores(
    backend: str,
    shot_history_path: str,
    reference_path: str,
    beans_path: str,
    sim: bool,
    max_shots: int = ShotHistory.MAX_SHOTS,
    channeling: Optional[ChannelingThresholds] = None,
) -> Stores:
    """The shot log, references and bean bags on ``backend``.

    The JSON paths are the files the JSON backend uses. With SQLite they
    only place the database and tell whether the empty history should say
    where the previous release's files are.
    """
    history = open_shot_history(
        backend, shot_history_path, sim, max_shots=max_shots, channeling=channeling
    )
    try:
        if isinstance(history, SqliteShotHistory):
            references: ReferenceShots = SqliteReferenceShots(history.database)
            beans: BeanBags = SqliteBeanBags(history.database)
            history.before_upgrade = before_upgrade_note(
                shot_history_path, reference_path, beans_path
            )
        else:
            references = ReferenceShots(state_path=reference_path)
            beans = BeanBags(state_path=beans_path)
    except BaseException:
        history.close()
        raise
    return Stores(backend, history, references, beans)


def saved_bag_source(
    history: ShotHistory, beans_path: str
) -> Callable[[], Optional[int]]:
    """The active bag id source for a shot log running without the dashboard.

    Read only: with the dashboard off nothing changes the bags.
    """
    if isinstance(history, SqliteShotHistory):
        return SqliteBeanBags(history.database).active_id
    return BeanBags(state_path=beans_path).active_id
