"""Bean bags: what is in the grinder, how much is left, and how old the roast is.

A bag has a name, its weight in grams, and optionally a roaster, a roast date
and the date it was opened. One bag at a time is the active one. Each new
shot is linked to it through ``bean_bag_id`` on the shot record (see
``ShotHistory.link_bags``).

How much is left is never counted down. It is worked out from the shots
each time it is read: the bag's weight minus the doses its linked shots
carry now. A dose saved or changed later moves the figure the next time it
is read. Shots without a dose do not change it. They are counted, so the
dashboard can say how many there were.

Bags live in their own file, ``~/.baristaos/beans.json``::

    {"version": 1, "next_id": 2, "active_id": 1, "low_shots": 3,
     "bags": [{"id": 1, "name": "Kiambu", "roaster": null,
               "roast_date": "2026-12-03", "weight_g": 250.0,
               "open_date": "2026-12-05", "archived": false}]}

Writes are atomic with a ``.bak`` copy, the same as the shot log, and an
unreadable file is kept aside, not overwritten. A bag is archived, never
deleted, so past shots keep the bag they were made with.
"""

import math
import re
import threading
import time
from datetime import date, timedelta
from typing import Callable, Dict, Iterable, Optional

from baristaos.json_store import (
    atomic_write_json,
    load_json,
    load_with_backup,
    quarantine,
)
from baristaos.state_home import expand_state_path

DEFAULT_STATE_PATH = "~/.baristaos/beans.json"
FILE_VERSION = 1
# The name prefills the shot's bean, which keeps 40 characters.
NAME_LIMIT = 40
ROASTER_LIMIT = 40
WEIGHT_MIN_G = 1.0
WEIGHT_MAX_G = 5000.0
DEFAULT_LOW_SHOTS = 3
LOW_SHOTS_MAX = 20
# The usual dose is the average of the bag's last few doses.
RECENT_DOSES = 5
# A date further ahead of the Pi's local date than this is a typo. One day
# lets a phone in a timezone ahead of the Pi enter its own today.
FUTURE_SLACK_DAYS = 1
EARLIEST_DATE = date(2000, 1, 1)
# Before this, the Pi's clock has not been set (no RTC, no NTP yet). Ages
# and "in the future" cannot be judged against it.
PLAUSIBLE_TODAY = date(2020, 1, 1)
BAG_FIELDS = ("name", "roaster", "roast_date", "weight_g", "open_date", "archived")
# A write that failed is tried again on a read this long after, not on every
# read: /api/status reads the active bag each second.
RETRY_SECONDS = 30.0
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_LABELS = {"roast_date": "Roast date", "open_date": "Open date"}

# Bag id -> grams in its shots' doses, how many shots had a dose and how
# many did not, and the doses of the shots still in the log, oldest first.
BagUsage = Dict[int, dict]


class BagError(ValueError):
    """A bag or setting that cannot be saved. ``field`` names the bad one."""

    def __init__(self, message: str, field: Optional[str] = None):
        super().__init__(message)
        self.field = field


class BagNotFound(LookupError):
    """No bag has this id."""


class BagSaveError(RuntimeError):
    """The bags could not be written. The previous ones stay in use."""


def _bag_id(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _clean_name(value) -> str:
    if value is None:
        raise BagError("Name is required.", "name")
    if not isinstance(value, str):
        raise BagError("Name must be text.", "name")
    text = " ".join(value.split())
    if not text:
        raise BagError("Name is required.", "name")
    if len(text) > NAME_LIMIT:
        raise BagError(f"Name must be at most {NAME_LIMIT} characters.", "name")
    return text


def _clean_roaster(value) -> Optional[str]:
    """Short text, or None. Blank text clears it."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise BagError("Roaster must be text.", "roaster")
    text = " ".join(value.split())
    if not text:
        return None
    if len(text) > ROASTER_LIMIT:
        raise BagError(
            f"Roaster must be at most {ROASTER_LIMIT} characters.", "roaster"
        )
    return text


def _clean_weight(value) -> float:
    """Grams, from 1 g to 5 kg, to 0.1 g."""
    if value is None:
        raise BagError("Weight is required.", "weight_g")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BagError("Weight must be a number of grams.", "weight_g")
    try:
        number = float(value)
    except OverflowError:
        # A JSON integer hundreds of digits long: too big for a float.
        number = math.inf
    if not math.isfinite(number) or not WEIGHT_MIN_G <= number <= WEIGHT_MAX_G:
        raise BagError(
            f"Weight must be from {WEIGHT_MIN_G:g} to {WEIGHT_MAX_G:g} g.",
            "weight_g",
        )
    return round(number, 1)


def _clean_date(value, field: str) -> Optional[str]:
    """``YYYY-MM-DD`` on a real calendar day, or None. Empty text clears it."""
    label = _DATE_LABELS[field]
    if value is None:
        return None
    if not isinstance(value, str):
        raise BagError(f"{label} must be a date like 2026-12-03.", field)
    text = value.strip()
    if not text:
        return None
    # date.fromisoformat also takes 20261203 and week dates. Only one shape.
    if not _DATE.fullmatch(text):
        raise BagError(f"{label} must be a date like 2026-12-03.", field)
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        raise BagError(f"{label} is not a real date.", field) from None
    if parsed < EARLIEST_DATE:
        raise BagError(f"{label} is before 2000.", field)
    return parsed.isoformat()


def _clean_archived(value) -> bool:
    if not isinstance(value, bool):
        raise BagError("Archived must be true or false.", "archived")
    return value


_CLEANERS = {
    "name": _clean_name,
    "roaster": _clean_roaster,
    "roast_date": lambda value: _clean_date(value, "roast_date"),
    "weight_g": _clean_weight,
    "open_date": lambda value: _clean_date(value, "open_date"),
    "archived": _clean_archived,
}


def clean_low_shots(value) -> int:
    """The low-bag threshold: a whole number of shots, 0 (off) to 20."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise BagError("Low-bag notice must be a whole number of shots.", "low_shots")
    if not 0 <= value <= LOW_SHOTS_MAX:
        raise BagError(
            f"Low-bag notice must be from 0 to {LOW_SHOTS_MAX} shots.", "low_shots"
        )
    return value


def _check_dates(bag: dict, sent, today: date) -> None:
    """Refuse a date sent in the future, and an open date before the roast.

    Only the dates in this request are held against today, so a clock that
    later goes wrong cannot block renaming a bag.
    """
    if today >= PLAUSIBLE_TODAY:
        latest = today + timedelta(days=FUTURE_SLACK_DAYS)
        for field in ("roast_date", "open_date"):
            value = bag.get(field)
            if field in sent and value and date.fromisoformat(value) > latest:
                raise BagError(f"{_DATE_LABELS[field]} is in the future.", field)
    roasted = bag.get("roast_date")
    opened = bag.get("open_date")
    if roasted and opened and opened < roasted:
        raise BagError("Open date is before the roast date.", "open_date")


def _check_fields(fields) -> None:
    if not isinstance(fields, dict):
        raise BagError("Expected an object.")
    unknown = sorted(str(key) for key in set(fields) - set(BAG_FIELDS))
    if unknown:
        raise BagError("Unknown fields: " + ", ".join(unknown) + ".")


def days_since_roast(roast_date: Optional[str], today: date) -> Optional[int]:
    """Whole days from the roast date to ``today``, both local dates.

    None without a roast date, or while the clock has not been set. A roast
    date up to a day ahead (a phone a timezone ahead) counts as today.
    """
    if not roast_date or today < PLAUSIBLE_TODAY:
        return None
    try:
        roasted = date.fromisoformat(roast_date)
    except ValueError:
        return None
    return max((today - roasted).days, 0)


def _mean_dose(recent_doses, last_dose: Optional[float]) -> Optional[float]:
    recent = [dose for dose in recent_doses or () if dose][-RECENT_DOSES:]
    if recent:
        return sum(recent) / len(recent)
    if last_dose:
        return float(last_dose)
    return None


def usual_dose(recent_doses, last_dose: Optional[float]) -> Optional[float]:
    """The average of the bag's last few doses, else the last dose saved.

    Rounded to 0.1 g for display. The shots-left estimate divides by the
    unrounded average, so rounding cannot cost a shot.
    """
    mean = _mean_dose(recent_doses, last_dose)
    return None if mean is None else round(mean, 1)


def bag_view(
    bag: dict,
    usage: Optional[BagUsage],
    last_dose: Optional[float],
    today: date,
    low_shots: int,
) -> dict:
    """A stored bag with what its shots say about it.

    ``remaining_g`` never goes below 0. When the doses add up to more than
    the weight, ``over_g`` says by how much, so nothing shows a negative
    amount without saying why.
    """
    tally = (usage or {}).get(bag["id"]) or {}
    used = round(float(tally.get("dosed_g", 0.0)), 1)
    left = round(bag["weight_g"] - used, 1)
    remaining = left if left > 0 else 0.0
    over = round(-left, 1) if left < 0 else 0.0
    mean = _mean_dose(tally.get("recent_doses"), last_dose)
    dose = None if mean is None else round(mean, 1)
    shots_left = None
    if mean:
        # A hair of slack so 36.0 / 18.0 is never 1.9999.
        shots_left = int(math.floor(remaining / mean + 1e-9))
    view = dict(bag)
    view.update(
        {
            "used_g": used,
            "remaining_g": remaining,
            "over_g": over,
            "dosed_shots": int(tally.get("dosed_shots", 0)),
            "undosed_shots": int(tally.get("undosed_shots", 0)),
            "usual_dose_g": dose,
            "shots_left": shots_left,
            "days_since_roast": days_since_roast(bag.get("roast_date"), today),
            "low": shots_left is not None and shots_left < low_shots,
        }
    )
    return view


def _bag_from_disk(raw) -> Optional[dict]:
    """One stored bag. A bad name, weight or id drops it; a bad extra is left off."""
    if not isinstance(raw, dict):
        return None
    bag_id = _bag_id(raw.get("id"))
    if bag_id is None:
        return None
    try:
        bag = {
            "id": bag_id,
            "name": _clean_name(raw.get("name")),
            "roaster": None,
            "roast_date": None,
            "weight_g": _clean_weight(raw.get("weight_g")),
            "open_date": None,
            "archived": raw.get("archived") is True,
        }
    except BagError:
        return None
    for field in ("roaster", "roast_date", "open_date"):
        try:
            bag[field] = _CLEANERS[field](raw.get(field))
        except BagError:
            bag[field] = None
    return bag


def _parse(payload) -> dict:
    """The stored bags and settings. Bad bags are left out; the rest load."""
    if not isinstance(payload, dict):
        raise ValueError(f"expected an object, got {type(payload).__name__}")
    version = payload.get("version", FILE_VERSION)
    if version != FILE_VERSION:
        raise ValueError(f"unknown bean bags file version: {version!r}")
    raw_bags = payload.get("bags", [])
    if not isinstance(raw_bags, list):
        raise ValueError(f"bags is not a list: {type(raw_bags).__name__}")
    bags: Dict[int, dict] = {}
    for raw in raw_bags:
        bag = _bag_from_disk(raw)
        if bag is not None and bag["id"] not in bags:
            bags[bag["id"]] = bag
    next_id = _bag_id(payload.get("next_id")) or 1
    next_id = max([next_id] + [bag_id + 1 for bag_id in bags])
    active = _bag_id(payload.get("active_id"))
    if active not in bags or bags[active]["archived"]:
        active = None
    try:
        low_shots = clean_low_shots(payload.get("low_shots", DEFAULT_LOW_SHOTS))
    except BagError:
        low_shots = DEFAULT_LOW_SHOTS
    return {
        "bags": dict(sorted(bags.items())),
        "next_id": next_id,
        "active_id": active,
        "low_shots": low_shots,
    }


class BeanBags:
    """The bags, the active one, and the low-bag threshold.

    ``state_path`` may be None to keep everything in memory, which is what
    the tests and a dashboard built without a store use. ``today`` returns
    the local date; it defaults to ``date.today``. Reads and writes share a
    lock: Flask serves requests from several threads.
    """

    def __init__(
        self,
        state_path: Optional[str] = DEFAULT_STATE_PATH,
        today: Optional[Callable[[], date]] = None,
    ):
        self.state_path = expand_state_path(state_path) if state_path else None
        self._today = today or date.today
        self._lock = threading.Lock()
        self._bags: Dict[int, dict] = {}
        self._next_id = 1
        self._active_id: Optional[int] = None
        self._low_shots = DEFAULT_LOW_SHOTS
        # The file may not match memory: a write failed. A read after
        # _retry_at writes memory out again.
        self._unsaved = False
        self._retry_at = 0.0
        if self.state_path:
            loaded = load_with_backup(self.state_path, _parse)
            if loaded is not None:
                self._bags = loaded["bags"]
                self._next_id = loaded["next_id"]
                self._active_id = loaded["active_id"]
                self._low_shots = loaded["low_shots"]
        # The active id new shots see. Set only once a change is saved, so
        # a shot never links to a bag the API then answered 503 for.
        self._published_active: Optional[int] = self._active_id

    def active_id(self) -> Optional[int]:
        """The active bag's id, as last saved, or None.

        No lock: the render loop asks when a shot opens, and must not wait
        behind a bag being written to a slow card. Reading one attribute is
        atomic, and it is only ever replaced whole.
        """
        return self._published_active

    def has(self, bag_id: int) -> bool:
        """Whether a saved bag has this id, archived or not.

        A bag is archived, never deleted, so one found here stays. A bag
        whose save failed is not found: the previous bags were put back.
        """
        with self._lock:
            return bag_id in self._bags

    def reserve_ids(self, ids: Iterable[int]) -> None:
        """Never hand out these ids to a new bag.

        Shots name their bag by id, and the shot log is kept apart from
        this file. If this file was restored from its ``.bak``, a bag added
        after that backup is gone here but its shots remain. Reserving the
        ids the shots use stops a new bag from taking over their doses.
        """
        highest = max((bag_id for bag_id in ids if _bag_id(bag_id)), default=0)
        with self._lock:
            self._next_id = max(self._next_id, highest + 1)

    def add(self, fields) -> int:
        """Save a new bag and return its id.

        ``name`` and ``weight_g`` are required. The first bag added while
        none is active becomes the active one.
        """
        _check_fields(fields)
        bag: dict = {"id": 0, "roaster": None, "roast_date": None, "open_date": None}
        bag["archived"] = False
        for key in BAG_FIELDS:
            if key in fields or key in ("name", "weight_g"):
                bag[key] = _CLEANERS[key](fields.get(key))
        if bag["archived"]:
            raise BagError("A new bag cannot start archived.", "archived")
        _check_dates(bag, fields, self._today())
        with self._lock:
            before = self._state_locked()
            bag_id = self._next_id
            self._next_id += 1
            bag["id"] = bag_id
            self._bags[bag_id] = _ordered(bag)
            if self._active_id is None:
                self._active_id = bag_id
            self._commit_locked(before)
            return bag_id

    def edit(self, bag_id: int, fields) -> None:
        """Change some of a bag's fields. Archiving the active bag clears it.

        A missing key is left as it is. ``null`` or blank text clears an
        optional field. Name and weight cannot be cleared.
        """
        _check_fields(fields)
        cleaned = {key: _CLEANERS[key](value) for key, value in fields.items()}
        with self._lock:
            current = self._bags.get(bag_id)
            if current is None:
                raise BagNotFound(bag_id)
            bag = dict(current)
            bag.update(cleaned)
            _check_dates(bag, fields, self._today())
            before = self._state_locked()
            self._bags[bag_id] = _ordered(bag)
            if bag["archived"] and self._active_id == bag_id:
                self._active_id = None
            self._commit_locked(before)

    def select(self, bag_id: Optional[int]) -> None:
        """Make ``bag_id`` the active bag, or None for no bag."""
        if bag_id is not None and _bag_id(bag_id) is None:
            raise BagError("id must be a bag id or null.", "id")
        with self._lock:
            if bag_id is not None:
                bag = self._bags.get(bag_id)
                if bag is None:
                    raise BagNotFound(bag_id)
                if bag["archived"]:
                    raise BagError("This bag is archived. Restore it first.", "id")
            if self._active_id == bag_id:
                return
            before = self._state_locked()
            self._active_id = bag_id
            self._commit_locked(before)

    def set_low_shots(self, value) -> None:
        """Warn when fewer than ``value`` shots are left. 0 turns it off."""
        low_shots = clean_low_shots(value)
        with self._lock:
            if self._low_shots == low_shots:
                return
            before = self._state_locked()
            self._low_shots = low_shots
            self._commit_locked(before)

    def public(self, usage: Optional[BagUsage], last_dose: Optional[float]) -> dict:
        """Every bag, newest first, with the active id and the threshold."""
        today = self._today()
        with self._lock:
            self._retry_locked()
            bags = [
                bag_view(bag, usage, last_dose, today, self._low_shots)
                for bag in reversed(list(self._bags.values()))
            ]
            return {
                "bags": bags,
                "active_id": self._active_id,
                "low_shots": self._low_shots,
            }

    def active_public(
        self, usage: Optional[BagUsage], last_dose: Optional[float]
    ) -> dict:
        """The active bag only, for the status poll, and the threshold."""
        today = self._today()
        with self._lock:
            self._retry_locked()
            bag = self._bags.get(self._active_id) if self._active_id else None
            view = None
            if bag is not None:
                view = bag_view(bag, usage, last_dose, today, self._low_shots)
            return {"active": view, "low_shots": self._low_shots}

    def _state_locked(self) -> tuple:
        return dict(self._bags), self._next_id, self._active_id, self._low_shots

    def _file_payload_locked(self) -> dict:
        return {
            "version": FILE_VERSION,
            "next_id": self._next_id,
            "active_id": self._active_id,
            "low_shots": self._low_shots,
            "bags": [dict(bag) for bag in self._bags.values()],
        }

    def _commit_locked(self, before: tuple) -> None:
        """Save, or put the previous bags back and raise.

        A write can fail after the new file has replaced the old one: the
        directory sync comes last. The file is read back to tell. Holding
        the change, it stands (a restart would load it anyway) and only the
        failed sync is logged. Holding the previous bags, they are put back
        and the error raised. Unreadable, the rename may or may not have
        happened, so the previous bags are put back and written again
        straight away: a restart then loads what the caller heard. If that
        write fails too, it is tried again on a later read. A file that is
        not JSON is kept aside first, so the write does not rotate it into
        ``.bak``.
        """
        try:
            # While a write may have left a refused change on disk, that
            # file is not rotated into the .bak.
            self._save_locked(keep_backup=not self._unsaved)
        except BagSaveError as error:
            stored = self._file_holds_locked()
            if stored:
                print(f"{error}. The change was written; its sync is not certain.")
                self._published_active = self._active_id
                return
            self._bags, self._next_id, self._active_id, self._low_shots = before
            if stored is None:
                # The refused change may be on disk. Put the previous bags
                # back without rotating it into the .bak, which would let a
                # later recovery bring back what the caller heard was refused.
                try:
                    self._save_locked(keep_backup=False)
                except BagSaveError:
                    self._unsaved = True
                    self._retry_at = 0.0
            raise
        self._published_active = self._active_id

    def _retry_locked(self) -> None:
        """Write the bags out again after a failed write, at a pace."""
        if not self._unsaved or time.monotonic() < self._retry_at:
            return
        try:
            self._save_locked(keep_backup=False)
        except BagSaveError as error:
            if self._retry_at == 0.0:
                print(error)
            self._retry_at = time.monotonic() + RETRY_SECONDS

    def _file_holds_locked(self) -> Optional[bool]:
        """Whether the file holds the bags in memory. None: unreadable."""
        if not self.state_path:
            return True
        try:
            return load_json(self.state_path) == self._file_payload_locked()
        except FileNotFoundError:
            return False
        except ValueError as error:
            print(f"Unreadable bean bags {self.state_path}: {error}")
            try:
                print(f"Preserved them as {quarantine(self.state_path)}")
            except OSError as move_error:
                print(f"Could not preserve {self.state_path}: {move_error}")
            return None
        except OSError:
            return None

    def _save_locked(self, keep_backup: bool = True) -> None:
        if not self.state_path:
            return
        try:
            atomic_write_json(
                self.state_path,
                self._file_payload_locked(),
                keep_backup=keep_backup,
            )
        except OSError as error:
            raise BagSaveError(
                f"Could not save bean bags to {self.state_path}: {error}"
            ) from error
        self._unsaved = False


def _ordered(bag: dict) -> dict:
    """The stored keys in one order, so the file reads the same each time."""
    return {
        "id": bag["id"],
        "name": bag["name"],
        "roaster": bag.get("roaster"),
        "roast_date": bag.get("roast_date"),
        "weight_g": bag["weight_g"],
        "open_date": bag.get("open_date"),
        "archived": bool(bag.get("archived")),
    }
