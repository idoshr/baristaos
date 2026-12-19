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

:class:`Stores` is the one interface the dashboard reaches the three
through, on either backend. It holds the rules that span them: new shots
link to the active bag, the shots' bag ids stay taken, and references are
pruned only when the shot log loaded. A machine running without the
dashboard opens the shot log alone with :func:`open_headless_log`, which
applies the same rules and only reads the references and the bags.
"""

import os
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

from baristaos.bean_bags import BeanBags
from baristaos.channeling_guard import ChannelingThresholds
from baristaos.reference_shots import ReferenceShots, saved_shot_ids
from baristaos.shot_history import ShotHistory, ShotReadError, clean_edit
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
    """The shot log, the reference shots and the bean bags, as one interface.

    The dashboard reads and writes stored data through this, whichever
    backend holds it. Each store keeps its own API. The rules that need two
    of them are here, so both backends follow them the same way:

    - ``loaded`` says whether the shot log loaded. When it did not, a shot
      it lacks may only be missing: references to it are kept, and new
      shots take ids above theirs.
    - ``link`` ties the stores together once, when the dashboard starts.
    - ``references_payload`` prunes a reference only when the log loaded.
    - ``update_shot`` moves a shot only to a bag that is stored.
    - ``beans_payload`` and ``active_bean_payload`` count each bag's doses
      from the shots.

    ``close`` closes the shot log, and with SQLite the database too.
    """

    shot_history: ShotHistory
    references: ReferenceShots
    beans: BeanBags

    @property
    def backend(self) -> str:
        """``sqlite`` or ``json``: the backend that holds the shot log."""
        return SQLITE if isinstance(self.shot_history, SqliteShotHistory) else JSON

    @property
    def loaded(self) -> bool:
        """Whether the shot log loaded, so a shot it lacks is really gone.

        False only on JSON, when the log or its ``.bak`` was there and could
        not be used, or an earlier start kept it aside (see
        ``ShotHistory.loaded``). A SQLite log that cannot be read stops the
        start instead.
        """
        return self.shot_history.loaded

    def link(self) -> None:
        """Tie the stores together. Changes memory only; writes nothing.

        New shots go to the active bag. The bag ids the shots use stay
        taken, so a bags file restored from its ``.bak`` does not give a new
        bag the doses of one it lost. After a failed load, new shots take
        ids above every id a reference names (see :func:`keep_ids_free`).
        """
        self.shot_history.link_bags(self.beans.active_id)
        self.beans.reserve_ids(self.shot_history.bag_usage()[0])
        keep_ids_free(self.shot_history, self.references.held_ids)

    def references_payload(self) -> dict:
        """Reference shot ids by bean, the default, and the live setting.

        A reference whose shot has left the log is cleared here, quietly,
        but only when the log loaded: after a failed load its shot may only
        be missing. One whose shot is there with another bean is cleared
        either way. When the shots cannot be read, the references are
        served as they are and none is cleared.
        """
        try:
            return self.references.public(
                self.shot_history.beans_of, keep_missing=not self.loaded
            )
        except ShotReadError as error:
            print(error)
            return self.references.current()

    def update_shot(self, shot_id: int, fields: dict) -> Optional[dict]:
        """Save a shot's details, or move it to another bag. None: no such shot.

        ``bean_bag_id`` must name a stored bag, archived or not, so a shot
        can go back to the bag it came from; ``None`` unlinks the shot. A
        malformed edit raises ``ValueError`` before anything is looked up,
        as the shot log does. A well-formed one for an unknown shot is None,
        whatever bag it names; for a known shot, an unknown bag raises
        ``ValueError`` before anything changes. Bags are never deleted, so a
        bag found here is still there when the shot is saved. The rest is
        ``ShotHistory.update``: only the fields sent change.
        """
        bag_id = clean_edit(fields).get("bean_bag_id")
        if bag_id is not None and not self.beans.has(bag_id):
            if not self.shot_history.has(shot_id):
                return None
            raise ValueError(f"unknown bean bag: {bag_id}")
        return self.shot_history.update(shot_id, fields)

    def beans_payload(self) -> dict:
        """Every bean bag, newest first, with what its shots say about it."""
        usage, last_dose = self.shot_history.bag_usage()
        return self.beans.public(usage, last_dose)

    def active_bean_payload(self) -> dict:
        """The active bag only, and the low-bag threshold."""
        usage, last_dose = self.shot_history.bag_usage()
        return self.beans.active_public(usage, last_dose)

    def close(self) -> None:
        self.shot_history.close()


def keep_ids_free(history: ShotHistory, held_ids: Callable[[], set]) -> None:
    """After a failed load, give new shots ids above every reference's.

    A reference kept for a shot that did not load still names its id. A
    new shot with that id would become that reference, and a set or clear
    on it would change the reference. ``held_ids`` is read only when the
    log did not load, so a log that loaded never reads the references.
    """
    if history.loaded:
        return
    held = held_ids()
    if held:
        history.start_ids_after(max(held))


def open_shot_history(
    backend: str,
    shot_history_path: str,
    sim: bool,
    max_shots: int = ShotHistory.MAX_SHOTS,
    channeling: Optional[ChannelingThresholds] = None,
) -> ShotHistory:
    """The shot log alone, on ``backend``, with nothing linked to it."""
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
    return Stores(history, references, beans)


def open_headless_log(
    backend: str,
    shot_history_path: str,
    reference_path: str,
    beans_path: str,
    sim: bool,
    max_shots: int = ShotHistory.MAX_SHOTS,
    channeling: Optional[ChannelingThresholds] = None,
) -> ShotHistory:
    """The shot log for a machine running without the dashboard.

    The same rules as :meth:`Stores.link`, with the references and bags
    only read: nothing changes them while the dashboard is off. New shots
    go to the bag saved as active. After a failed load, new shots take ids
    above every id the reference file names, read without moving it aside
    or writing it. Only the JSON log can fail to load, so on SQLite the
    JSON reference file is never read. With JSON, ``main.py`` checks that
    ``beans_path`` is no other store's file before this opens it.
    """
    history = open_shot_history(
        backend, shot_history_path, sim, max_shots=max_shots, channeling=channeling
    )
    try:
        history.link_bags(saved_bag_source(history, beans_path))
        keep_ids_free(history, lambda: saved_shot_ids(reference_path))
    except BaseException:
        history.close()
        raise
    return history


def saved_bag_source(
    history: ShotHistory, beans_path: str
) -> Callable[[], Optional[int]]:
    """The active bag id source for a shot log running without the dashboard.

    Read only: with the dashboard off nothing changes the bags.
    """
    if isinstance(history, SqliteShotHistory):
        return SqliteBeanBags(history.database).active_id
    return BeanBags(state_path=beans_path).active_id
