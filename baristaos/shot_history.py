"""Persisted log of completed espresso shots.

Each record is the whole of one pull: when it started, how long water was
flowing, the volume, the headline peaks, and the head-pressure, boiler and
flow curves. A later shot-card image can be drawn from that single record;
this module only stores and serves it.

Curves are sampled while the pull is open and written once, when it is
committed. The file write runs on a background thread: serialising a full
log is too slow to sit inside ``classifier.update``. The temp file and the
directory are fsynced, and the previous good file is kept as ``.bak``. An
unreadable file is renamed to ``.corrupt-<time>`` and is not overwritten.
The log is capped (the oldest shots fall off) and restored on boot.

The render loop records from its own thread while Flask workers read
summaries, so mutations and reads share a lock. Each saved shot is kept
JSON-encoded beside its record and re-encoded only when that shot changes,
so a commit encodes one shot rather than the whole log. The disk writer is
handed the finished text: nothing it touches can change while it writes,
and it does not hold the lock across the card.

A shot may carry ``bean_bag_id``: the bean bag that was active when it
opened (see ``bean_bags.py``). An edit can move it to another bag, or
unlink it. A bag's remaining amount is worked out from the doses its shots
carry now, under the bag each shot names now. Shots that fall off the
capped log can no longer be edited, so their doses are folded into a small
per-bag tally kept in the same file, and the bag's figure does not jump
back up.
"""

import atexit
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from baristaos.bean_bags import RECENT_DOSES
from baristaos.channeling_guard import (
    DEFAULT_THRESHOLDS,
    ChannelingThresholds,
    channeling_fields,
)
from baristaos.json_store import (
    atomic_write_text,
    dumps_compact,
    load_with_backup_status,
)
from baristaos.state_home import expand_state_path
from baristaos.volume_guard import shot_volume_suspect

DEFAULT_STATE_PATH = "~/.baristaos/shot_history.json"

# One file shape. Bump only when a reader would misread an older file.
# Dose, bean, grind, note, rating, bean_bag_id and yield_g are optional keys.
# An older file has none of them, and a file that adds them still loads here.
FILE_VERSION = 1
BEAN_LIMIT = 40
GRIND_LIMIT = 40
NOTE_LIMIT = 200
DOSE_MAX_G = 100.0
# More than any scale here weighs: a yield above it is not a weight.
YIELD_MAX_G = 10_000.0
_DETAIL_FIELDS = ("dose", "bean", "grind", "note", "rating")
# What an edit may set: the details, and the bag the shot counts against.
_EDIT_FIELDS = _DETAIL_FIELDS + ("bean_bag_id",)
# The largest id a SQLite INTEGER column holds. A larger one is no bag.
BAG_ID_MAX = 2**63 - 1
# A wall clock before 2020 is the epoch a Pi without an RTC boots at.
_PLAUSIBLE_WALL = 1_577_836_800.0
# Smaller steps are slews. A step this large is NTP setting the clock.
_CLOCK_STEP_SECONDS = 30.0


class ShotSaveError(RuntimeError):
    """A change to a saved shot could not be written, and was undone.

    Only the SQLite log raises it. The JSON log keeps the change in memory
    and writes it with the whole file again on the next change.
    """


class ShotReadError(RuntimeError):
    """A stored shot could not be read, so nothing was changed.

    Only the SQLite log raises it: the JSON log holds every shot in memory.
    """


class ShotPendingError(RuntimeError):
    """A shot is still being saved, so it can't be relied on yet.

    Only the SQLite log raises it, for a new reference: the shot's insert
    may yet be refused. The JSON log writes every shot it keeps with its
    next file.
    """


def clock_is_synced(wall: float) -> bool:
    """True when systemd has synced, or the clock is already past 2020.

    Laptops and CI have no ``/run/systemd/timesync/synchronized``. A
    plausible wall clock there is treated as synced so dev shots are not
    all marked unsynced. An epoch clock is not.
    """
    if os.path.exists("/run/systemd/timesync/synchronized"):
        return True
    return wall >= _PLAUSIBLE_WALL


def _shift_stamp(stamp: str, seconds: float) -> str:
    moment = datetime.fromisoformat(stamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moved = moment + timedelta(seconds=seconds)
    return moved.isoformat(timespec="seconds")


def _local_day(stamp: str):
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone()
    return (local.year, local.month, local.day)


def _finite_float(value) -> Optional[float]:
    """Return value as a finite float, or None when it is not one.

    Booleans are rejected: ``float(True)`` is ``1.0``, and a JSON ``true`` in
    a numeric field would otherwise sneak through as a reading.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a JSON integer too long for a float.
        return None
    if not math.isfinite(number):
        return None
    return number


def _required_float(value, name: str) -> float:
    number = _finite_float(value)
    if number is None:
        raise ValueError(f"{name} is not a finite number: {value!r}")
    return number


def _optional_round(value, places: int = 2) -> Optional[float]:
    number = _finite_float(value)
    if number is None:
        return None
    return round(number, places)


def _clean_dose(value) -> Optional[float]:
    """Grams, or None to clear the field. Zero and anything above 100 g are refused."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("dose must be a number")
    number = _finite_float(value)
    # The top is checked before rounding, so 100.04 g is still too much. The
    # bottom is checked after it: 0.04 g would otherwise be saved as 0.0 g.
    if number is None or number > DOSE_MAX_G or round(number, 1) <= 0:
        raise ValueError("dose must be greater than 0 and at most 100 g")
    return round(number, 1)


def _clean_text(value, name: str, limit: int) -> Optional[str]:
    """Short text, or None to clear. Empty text clears rather than storing blanks."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be text")
    text = " ".join(value.split())
    if not text:
        return None
    if len(text) > limit:
        raise ValueError(f"{name} is too long")
    return text


def _clean_rating(value) -> Optional[int]:
    """An integer from 1 to 5, or None to clear."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
        raise ValueError("rating must be an integer from 1 to 5")
    return value


def _details_from_disk(raw: dict) -> dict:
    """Optional notes. A bad optional value is left off; the shot itself still loads."""
    details: dict = {}
    if "dose" in raw and raw.get("dose") is not None:
        try:
            dose = _clean_dose(raw.get("dose"))
        except ValueError:
            dose = None
        if dose is not None:
            details["dose"] = dose
    for key, limit in (
        ("bean", BEAN_LIMIT),
        ("grind", GRIND_LIMIT),
        ("note", NOTE_LIMIT),
    ):
        if key not in raw or raw.get(key) is None:
            continue
        try:
            text = _clean_text(raw.get(key), key, limit)
        except ValueError:
            continue
        if text:
            details[key] = text
    if "rating" in raw and raw.get("rating") is not None:
        try:
            rating = _clean_rating(raw.get("rating"))
        except ValueError:
            rating = None
        if rating is not None:
            details["rating"] = rating
    return details


def _bag_id(value) -> Optional[int]:
    """A bean bag id: a whole number from 1. Anything else is no bag."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def clean_bag_id(value) -> Optional[int]:
    """A bag id sent in an edit, or None to unlink the shot from its bag.

    A whole number from 1. Anything else, a JSON ``true`` or ``1.0``
    included, raises ``ValueError``. Whether a bag has the id is not known
    here: ``Stores.update_shot`` checks that against the bean bags.
    """
    if value is None:
        return None
    if _bag_id(value) is None or value > BAG_ID_MAX:
        raise ValueError("bean_bag_id must be a bag id or null")
    return value


def clean_edit(fields: dict) -> dict:
    """An edit to a saved shot, checked whole before anything is looked up.

    ``ValueError`` for a field that is unknown or holds a bad value, so a
    malformed edit is refused the same way whether or not the shot or the
    bag it names exists.
    """
    unknown = sorted(set(fields) - set(_EDIT_FIELDS))
    if unknown:
        raise ValueError("unknown fields: " + ", ".join(unknown))
    cleaned: dict = {}
    if "dose" in fields:
        cleaned["dose"] = _clean_dose(fields["dose"])
    if "bean" in fields:
        cleaned["bean"] = _clean_text(fields["bean"], "bean", BEAN_LIMIT)
    if "grind" in fields:
        cleaned["grind"] = _clean_text(fields["grind"], "grind", GRIND_LIMIT)
    if "note" in fields:
        cleaned["note"] = _clean_text(fields["note"], "note", NOTE_LIMIT)
    if "rating" in fields:
        cleaned["rating"] = _clean_rating(fields["rating"])
    if "bean_bag_id" in fields:
        cleaned["bean_bag_id"] = clean_bag_id(fields["bean_bag_id"])
    return cleaned


def _yield_g(value) -> Optional[float]:
    """The cup's final weight, 0 to ``YIELD_MAX_G`` grams, or None."""
    grams = _finite_float(value)
    if grams is None or not 0 <= grams <= YIELD_MAX_G:
        return None
    return round(grams, 1)


def _empty_usage() -> dict:
    return {"dosed_g": 0.0, "dosed_shots": 0, "undosed_shots": 0, "recent_doses": []}


def _retired_from_disk(raw) -> dict:
    """The per-bag tally of shots that left the log. Bad entries are skipped."""
    retired: dict = {}
    if not isinstance(raw, dict):
        return retired
    for key, entry in raw.items():
        try:
            bag_id = _bag_id(int(key))
        except (TypeError, ValueError):
            continue
        if bag_id is None or not isinstance(entry, dict):
            continue
        grams = _finite_float(entry.get("dosed_g"))
        dosed = entry.get("dosed_shots")
        undosed = entry.get("undosed_shots")
        counts_ok = all(
            isinstance(count, int) and not isinstance(count, bool) and count >= 0
            for count in (dosed, undosed)
        )
        if grams is None or grams < 0 or not counts_ok:
            continue
        # The bag's last doses, for its usual dose once its shots are gone.
        # Older files have none; a bad list is left empty, not fatal.
        raw_recent = entry.get("recent_doses")
        recent = []
        if isinstance(raw_recent, list):
            for dose in raw_recent:
                # The same limits as a shot's dose, so the average stays finite.
                try:
                    cleaned = _clean_dose(dose)
                except ValueError:
                    continue
                if cleaned is not None:
                    recent.append(cleaned)
        retired[bag_id] = {
            "dosed_g": round(grams, 1),
            "dosed_shots": dosed,
            "undosed_shots": undosed,
            "recent_doses": recent[-RECENT_DOSES:],
        }
    return retired


def _memory_from_disk(payload: dict) -> tuple:
    """Last dose and bean, when the file actually stored them."""
    dose = None
    bean = None
    if payload.get("last_dose") is not None:
        try:
            dose = _clean_dose(payload.get("last_dose"))
        except ValueError:
            dose = None
    if payload.get("last_bean") is not None:
        try:
            bean = _clean_text(payload.get("last_bean"), "bean", BEAN_LIMIT)
        except ValueError:
            bean = None
    return dose, bean


def _parse_sample(raw) -> Optional[dict]:
    """One curve point, or None when the point cannot be read."""
    if not isinstance(raw, dict):
        return None
    elapsed = _finite_float(raw.get("t"))
    if elapsed is None or elapsed < 0:
        return None
    point = {
        "t": round(elapsed, 2),
        "head_bar": _optional_round(raw.get("head_bar")),
        "boiler_bar": _optional_round(raw.get("boiler_bar")),
        "flow_mls": _optional_round(raw.get("flow_mls")),
    }
    # Only an exact true mark. A missing field stays a real observation.
    if raw.get("filled") is True:
        point["filled"] = True
    return point


class _OpenShot:
    """Curve buffer for the pull currently in progress. Not persisted."""

    def __init__(
        self,
        started_at: str,
        clock_synced: bool = True,
        bean_bag_id: Optional[int] = None,
    ):
        self.started_at = started_at
        self.clock_synced = clock_synced
        self.bean_bag_id = bean_bag_id
        # When it opened and when water last ran, on the monotonic clock.
        self.opened_at: Optional[float] = None
        self.last_at: Optional[float] = None
        self.samples: list[dict] = []
        self.latest: Optional[dict] = None
        self.peak_head: Optional[float] = None
        self.peak_boiler: Optional[float] = None
        self.peak_flow: Optional[float] = None
        self._last_elapsed: Optional[float] = None
        self._last_stored_elapsed: Optional[float] = None

    def note(
        self,
        elapsed: float,
        head_bar: Optional[float],
        boiler_bar: Optional[float],
        flow_mls: Optional[float],
        interval: float,
        max_samples: int,
    ) -> None:
        """Remember one raw reading, storing a curve point at ``interval``."""
        elapsed_value = _finite_float(elapsed)
        if elapsed_value is None:
            return
        if elapsed_value < 0:
            elapsed_value = 0.0
        # A clock step backwards is a glitch, not a new point on the curve.
        if self._last_elapsed is not None and elapsed_value + 1e-6 < self._last_elapsed:
            return
        self._last_elapsed = elapsed_value

        head = _finite_float(head_bar)
        boiler = _finite_float(boiler_bar)
        flow = _finite_float(flow_mls)
        if head is not None:
            self.peak_head = (
                head if self.peak_head is None else max(self.peak_head, head)
            )
        if boiler is not None:
            self.peak_boiler = (
                boiler if self.peak_boiler is None else max(self.peak_boiler, boiler)
            )
        if flow is not None:
            self.peak_flow = (
                flow if self.peak_flow is None else max(self.peak_flow, flow)
            )

        point = {
            "t": round(elapsed_value, 2),
            "head_bar": None if head is None else round(head, 2),
            "boiler_bar": None if boiler is None else round(boiler, 2),
            "flow_mls": None if flow is None else round(flow, 2),
        }
        self.latest = point

        due = (
            self._last_stored_elapsed is None
            or elapsed_value - self._last_stored_elapsed >= interval - 1e-9
        )
        if not due:
            return
        if self.samples and self.samples[-1]["t"] == point["t"]:
            # A filled point at this instant is not an observation. The raw
            # reading replaces it so the guard can see the pour change.
            if self.samples[-1].get("filled") is True:
                self.samples[-1] = point
                self._last_stored_elapsed = elapsed_value
            return
        if not self._room_for_raw(max_samples):
            return
        self.samples.append(point)
        self._last_stored_elapsed = elapsed_value

    def _room_for_raw(self, max_samples: int) -> bool:
        """True when a real reading can be stored without raising the cap.

        A filled point may be dropped to make that room. Real points are not.
        """
        # A closing point can already sit one past the cap, so dropping a
        # single filled point is not always enough.
        while len(self.samples) >= max_samples:
            for index in range(len(self.samples) - 1, -1, -1):
                if self.samples[index].get("filled") is True:
                    del self.samples[index]
                    break
            else:
                return False
        return True

    def _store_pending_raw(self, max_samples: int) -> None:
        """Keep the newest raw reading before a bridge can step past it."""
        if self.latest is None:
            return
        if self.samples and self.latest["t"] <= self.samples[-1]["t"]:
            return
        if not self._room_for_raw(max_samples):
            return
        pending = dict(self.latest)
        pending.pop("filled", None)
        self.samples.append(pending)
        self._last_stored_elapsed = pending["t"]

    def bridge_stall(self, elapsed: float, interval: float, max_samples: int) -> None:
        """Repeat the last stored reading across a hole longer than 1 s.

        The render loop stalled while the shot was still brewing, so the
        next real sample lands seconds later. Hold the last reading at
        each ``interval`` until just before ``elapsed``. A pause is not
        passed here: the classifier only calls this when the previous
        tick was already brewing. One second is a slow tick, not a hole.
        """
        if interval <= 0:
            return
        # Store the pending raw reading first. Filled timestamps must not
        # become the clock that decides when the next raw sample is due,
        # or a dip just after the bridge never lands in the curve.
        self._store_pending_raw(max_samples)
        if not self.samples:
            return
        last = self.samples[-1]
        # The newest raw reading can sit between stored points when the
        # store is throttled to ``interval``. Hold that one, not an older one.
        if self.latest is not None and self.latest["t"] > last["t"]:
            if len(self.samples) >= max_samples:
                return
            self.samples.append(self.latest)
            self._last_stored_elapsed = self.latest["t"]
            last = self.latest
        if elapsed - last["t"] <= 1.0 + 1e-9:
            return
        cursor = last["t"] + interval
        while cursor < elapsed - interval * 0.5 and len(self.samples) < max_samples:
            held = dict(last)
            held.pop("filled", None)
            held["t"] = round(cursor, 2)
            # Not a sensor reading. The volume guard must not treat the
            # held values as time the pour was actually observed up there.
            held["filled"] = True
            if held["t"] != self.samples[-1]["t"]:
                self.samples.append(held)
            cursor += interval

    def finish(
        self, shot_id: int, seconds: float, ml: float, max_samples: Optional[int] = None
    ) -> dict:
        """Close the buffer into a shot record, keeping the final reading.

        With ``max_samples``, the curve ends at most two points past it,
        whichever path put points there.
        """
        # The closing extension can sit past the last raw reading. Do not
        # put that older reading back on the end of the curve.
        if self.latest is not None and (
            not self.samples or self.latest["t"] > self.samples[-1]["t"]
        ):
            if max_samples is not None and len(self.samples) >= max_samples + 2:
                # Make room by dropping a filled point. With none left, the
                # newest reading replaces the last one, which it supersedes.
                for index in range(len(self.samples) - 1, -1, -1):
                    if self.samples[index].get("filled") is True:
                        del self.samples[index]
                        break
                else:
                    self.samples.pop()
            self.samples.append(self.latest)
        record = {
            "id": shot_id,
            "started_at": self.started_at,
            "seconds": round(seconds, 1),
            "ml": round(ml, 1),
            "peak_head_bar": _optional_round(self.peak_head),
            "peak_boiler_bar": _optional_round(self.peak_boiler),
            "peak_flow_mls": _optional_round(self.peak_flow),
            "samples": self.samples,
            "clock_synced": bool(self.clock_synced),
        }
        if self.bean_bag_id is not None:
            record["bean_bag_id"] = self.bean_bag_id
        return record

    def extend_to(self, elapsed: float, max_samples: int) -> None:
        """Repeat the last reading at ``elapsed`` when the curve ends early.

        Used when a shot closes after the last stored point. A curve that
        already reaches ``elapsed`` is left alone. This does not rewrite
        ``seconds`` or ``ml``; those stay the pulse totals.
        """
        # A reading inside the store interval lives only in ``latest``.
        # Keep it before the closing point, and copy its values forward,
        # so the extension does not freeze the older stored sample.
        raw_past_cap = False
        if self.latest is not None and (
            not self.samples or self.latest["t"] > self.samples[-1]["t"]
        ):
            pending = dict(self.latest)
            pending.pop("filled", None)
            if self._room_for_raw(max_samples):
                self.samples.append(pending)
                self._last_stored_elapsed = pending["t"]
            elif len(self.samples) <= max_samples:
                # A full curve. Keep this raw reading past the cap: the
                # volume guard skips filled points, so the filled closing
                # copy below would not stand in for it.
                self.samples.append(pending)
                self._last_stored_elapsed = pending["t"]
                raw_past_cap = True
        if not self.samples:
            return
        end = round(float(elapsed), 2)
        if end <= self.samples[-1]["t"] + 0.05:
            return
        # The newest raw reading and one closing point may sit past the
        # cap, two points at most. A second extension adds nothing. finish()
        # will not add latest again once this point is later.
        if len(self.samples) > max_samples and not raw_past_cap:
            return
        # Hold the newest raw reading. Once the curve is full, the last
        # stored point can be well behind it, and finish() would then drop
        # the newer reading as earlier than this closing point.
        held = self.samples[-1]
        if self.latest is not None and self.latest["t"] > held["t"]:
            held = self.latest
        closing = dict(held)
        closing.pop("filled", None)
        closing["t"] = end
        closing["filled"] = True
        self.samples.append(closing)


class ShotHistory:
    """
    Capped, durable log of completed shots.

    A shot is opened when a pull starts, sampled for as long as it runs, and
    either committed (it counted as a shot) or abandoned (a short blip). Only
    a commit touches the disk. The caller decides what counts as a shot; this
    class does not second-guess the 2 s / volume rule.

    ``state_path`` is expanded with ``~`` and may be None to keep the log in
    memory only, which is what the tests do. ``max_shots`` is the cap, oldest
    first to fall off. ``sample_interval`` is the curve resolution in seconds
    of elapsed pull time; peaks are tracked from every raw reading so a spike
    between two stored points is not lost. ``max_samples`` bounds one curve
    so a forgotten pump cannot grow the file without limit; the final reading
    is kept even when that bound has been hit.
    """

    MAX_SHOTS = 200
    SAMPLE_INTERVAL = 0.25
    MAX_SAMPLES = 480

    def __init__(
        self,
        state_path: Optional[str] = DEFAULT_STATE_PATH,
        max_shots: int = MAX_SHOTS,
        sample_interval: float = SAMPLE_INTERVAL,
        max_samples: int = MAX_SAMPLES,
        now: Optional[Callable[[], float]] = None,
        simulated: bool = False,
        channeling: Optional[ChannelingThresholds] = None,
    ):
        """
        Initialize the log and restore whatever was saved last time.

        Args:
            state_path: File the log is persisted to. None disables
                persistence. A leading ``~`` is expanded.
            max_shots: How many completed shots to keep. Oldest are dropped.
            sample_interval: Seconds between stored curve points.
            max_samples: Upper bound on stored points in one curve.
            now: Clock returning a Unix timestamp for the shot's start.
                Defaults to ``time.time``.
            channeling: Thresholds for the served ``possible_channeling``
                flag. Defaults to the built-in ones; ``main.py`` passes the
                ones read from ``CHANNELING_*``.
        """
        if max_shots < 1:
            raise ValueError(f"max_shots must be at least 1 (got {max_shots})")
        if sample_interval <= 0:
            raise ValueError(
                f"sample_interval must be positive (got {sample_interval})"
            )
        if max_samples < 1:
            raise ValueError(f"max_samples must be at least 1 (got {max_samples})")

        self.state_path = expand_state_path(state_path) if state_path else None
        self.max_shots = max_shots
        self.sample_interval = sample_interval
        self.max_samples = max_samples
        self._now = now or _wall_time
        self.simulated = bool(simulated)
        self.channeling = channeling if channeling is not None else DEFAULT_THRESHOLDS
        self._monotonic = time.monotonic
        wall = self._now()
        self._clock_wall = wall
        self._clock_mono = self._monotonic()
        self._clock_synced = clock_is_synced(wall)

        self._lock = threading.Lock()
        self._shots: list[dict] = []
        self._next_id = 1
        self._last_dose: Optional[float] = None
        self._last_bean: Optional[str] = None
        # Bag id -> doses of its shots that fell off the log. Those shots can
        # no longer be edited, so the tally is final. Saved with the log.
        self._retired: dict[int, dict] = {}
        # Returns the active bean bag's id when a shot opens. See link_bags.
        self._bag_source: Optional[Callable[[], Optional[int]]] = None
        # Returns the cup's final weight for a shot. See link_scale.
        self._yield_source: Optional[Callable[[float, float], Optional[float]]] = None
        self._active: Optional[_OpenShot] = None
        # shot id -> that record as JSON text. A missing entry is re-encoded
        # on the next snapshot, so every change to a saved shot drops its key.
        self._encoded: dict[int, str] = {}
        # shot id -> its served channeling keys. A saved shot's curve,
        # duration and volume never change, so each is worked out once.
        # Kept in memory only: the file never stores a derived flag.
        self._channeling_by_id: dict[int, dict] = {}
        self._cv = threading.Condition()
        self._pending: Optional[str] = None
        self._generation = 0
        self._written = 0
        # The newest snapshot whose write succeeded. _written also counts
        # a write that failed and left the previous file in place.
        self._saved = 0
        # Shot id -> the snapshot that first held it, for shots committed
        # since boot. Shots read from the file at boot have no entry: they
        # are on disk already. Pruned as shots fall off the log.
        self._queued_in: dict[int, int] = {}
        self._stop = False
        self._closed = False
        self._writer = None
        # False when a history file was on disk and could not be used, so
        # the log may be missing shots it should hold. See ``loaded``.
        self._loaded = True

        self._load()
        if self.state_path:
            self._writer = threading.Thread(
                target=self._write_loop,
                name="shot-history",
                daemon=True,
            )
            self._writer.start()
            atexit.register(self._flush_on_exit)

    def link_bags(self, source: Optional[Callable[[], Optional[int]]]) -> None:
        """Link each new shot to the bean bag ``source()`` names as it opens.

        ``source`` runs on the render loop, outside this log's lock, so it
        must not block. None, or a source that returns None, links nothing.
        """
        self._bag_source = source

    def _bag_for_new_shot(self) -> Optional[int]:
        source = self._bag_source
        if source is None:
            return None
        try:
            return _bag_id(source())
        except Exception as error:
            # Never lose a shot over its bag.
            print(f"Could not read the active bean bag: {error}")
            return None

    def link_scale(
        self, source: Optional[Callable[[float, float], Optional[float]]]
    ) -> None:
        """Save each shot with the cup weight ``source(start, end)`` gives.

        ``start`` and ``end`` are when water began and stopped, on
        ``time.monotonic``. ``source`` runs with this log's lock held, so it
        must not block. None, or a source that returns None, saves the shot
        without a ``yield_g``.
        """
        self._yield_source = source

    def _yield_for(self, active: _OpenShot) -> Optional[float]:
        source = self._yield_source
        if source is None or active.opened_at is None:
            return None
        end = active.last_at if active.last_at is not None else active.opened_at
        try:
            return _yield_g(source(active.opened_at, end))
        except Exception as error:
            # Never lose a shot over its scale.
            print(f"Could not read the scale for this shot: {error}")
            return None

    def open(self) -> None:
        """Start a new pull. Replaces any pull that was left open."""
        bag_id = self._bag_for_new_shot()
        with self._lock:
            self._active = _OpenShot(self._stamp(), self._clock_synced, bag_id)
            self._active.opened_at = self._monotonic()

    def sample(
        self,
        elapsed: float,
        head_bar: Optional[float],
        boiler_bar: Optional[float],
        flow_mls: Optional[float],
        water_at: Optional[float] = None,
    ) -> None:
        """
        Feed one reading of the open pull.

        ``elapsed`` is seconds since the pull started (wall time on the
        machine's clock, pauses included). Readings before :meth:`open` are
        ignored. ``water_at`` is when water last moved, on
        ``time.monotonic``: a meter's last pulse. Omitted, it is now.
        Nothing is written to disk here.
        """
        with self._lock:
            if self._active is None:
                return
            self._active.last_at = self._monotonic() if water_at is None else water_at
            self._active.note(
                elapsed,
                head_bar,
                boiler_bar,
                flow_mls,
                self.sample_interval,
                self.max_samples,
            )

    def bridge_stall(self, elapsed: float) -> None:
        """Hold the last brewing reading across a stalled stretch."""
        with self._lock:
            if self._active is None:
                return
            self._active.bridge_stall(elapsed, self.sample_interval, self.max_samples)

    def extend_to(self, elapsed: float, water_at: Optional[float] = None) -> None:
        """Hold the last reading out to ``elapsed`` if the curve ends sooner.

        ``water_at`` is as in :meth:`sample`. Omitted, the last one stands.
        """
        with self._lock:
            if self._active is None:
                return
            if water_at is not None:
                self._active.last_at = water_at
            self._active.extend_to(elapsed, self.max_samples)

    def detach(self):
        """Take the open curve off the history so a later open cannot replace it.

        The caller finishes this object with :meth:`commit`. A pull that
        starts before that commit gets its own curve.
        """
        with self._lock:
            active = self._active
            self._active = None
            return active

    def commit(
        self, seconds: float, ml: float, wait: bool = True, opened=None
    ) -> Optional[dict]:
        """
        Keep the open pull and persist the log.

        Returns the stored record, or None when nothing was open or the
        totals could not be read. ``seconds`` is the flowing time (pauses
        excluded) and ``ml`` the volume, both as the classifier measured them.
        ``opened`` is a curve already taken with :meth:`detach`. Omit it to
        commit whatever is open now.

        The file write runs on the background writer. ``wait`` blocks until
        that snapshot is on disk (or the attempt has failed and the previous
        file is still in place). The render loop passes ``wait=False`` so a
        large log cannot stall ``classifier.update``.
        """
        with self._lock:
            shot = self._close_locked(seconds, ml, opened)
            if shot is None:
                return None
            stored = self._keep_locked(shot)
        if self.state_path and wait:
            self.flush()
        return stored

    def _close_locked(
        self, seconds: float, ml: float, opened: _OpenShot | None
    ) -> Optional[dict]:
        """Finish the open curve into a new record. Call with ``_lock`` held.

        Takes the next id. Returns None, and keeps nothing, when nothing was
        open or the totals could not be read.
        """
        if opened is None:
            active = self._active
            self._active = None
        else:
            # Already detached. Leave a curve that opened since then.
            active = opened
        if active is None:
            return None
        try:
            seconds_value = _required_float(seconds, "seconds")
            ml_value = _required_float(ml, "ml")
        except ValueError as error:
            print(f"Dropping shot with unreadable totals: {error}")
            return None
        if seconds_value < 0 or ml_value < 0:
            print(
                "Dropping shot with negative totals: "
                f"seconds={seconds_value}, ml={ml_value}"
            )
            return None
        shot = active.finish(self._next_id, seconds_value, ml_value, self.max_samples)
        shot["simulated"] = self.simulated
        yield_g = self._yield_for(active)
        if yield_g is not None:
            shot["yield_g"] = yield_g
        self._next_id += 1
        return shot

    def _keep_locked(self, shot: dict) -> dict:
        """Add a finished shot to the log and queue the file write.

        Call with ``_lock`` held. The oldest shots past ``max_shots`` fall
        off, and their doses go into the bags' tally. Returns the stored
        record as the API serves it.
        """
        self._shots.append(shot)
        if len(self._shots) > self.max_shots:
            excess = len(self._shots) - self.max_shots
            self._retire_locked(self._shots[:excess])
            for gone in self._shots[:excess]:
                self._queued_in.pop(gone["id"], None)
            del self._shots[:excess]
        stored = self._public(shot, with_samples=True)
        # Built even with no file: it also drops caches of trimmed shots.
        payload = self._snapshot_locked()
        if self.state_path:
            self._queued_in[shot["id"]] = self._enqueue(payload)
        return stored

    def abandon(self) -> None:
        """Drop the open pull without writing. Used for blips that are not shots."""
        with self._lock:
            self._active = None

    def current_payload(self, after: Optional[float] = None) -> dict:
        """The running shot's curve, for ``GET /api/shots/current``.

        ``after`` keeps only points whose elapsed ``t`` is strictly newer,
        so a page can poll for the tail. No open shot answers
        ``active: false`` and an empty list. Points are copies.
        """
        with self._lock:
            active = self._active
            if active is None:
                return {"active": False, "started_at": None, "samples": []}
            if after is None:
                chosen = active.samples
            else:
                chosen = [point for point in active.samples if point["t"] > after]
            return {
                "active": True,
                "started_at": active.started_at,
                "samples": [dict(point) for point in chosen],
            }

    def has(self, shot_id: int) -> bool:
        """Whether the log keeps a shot with this id. Reads no curve."""
        with self._lock:
            return any(shot["id"] == shot_id for shot in self._shots)

    def get(self, shot_id: int) -> Optional[dict]:
        """The full record for one shot, or None when that id is not kept."""
        with self._lock:
            for shot in self._shots:
                if shot["id"] == shot_id:
                    return self._public(shot, with_samples=True)
        return None

    @property
    def loaded(self) -> bool:
        """Whether the log on disk loaded, so a shot it lacks is really gone.

        False when the file or its ``.bak`` was there and could not be used,
        or an earlier start kept it aside as ``.corrupt-*`` and no log has
        been saved under its name since. A first start with no file is a
        successful empty load, and a log kept in memory only counts as
        loaded. Set once, at start-up: the reference shots read it before
        they clear a reference whose shot is missing.
        """
        return self._loaded

    def start_ids_after(self, shot_id: int) -> None:
        """Give new shots ids above ``shot_id``. A higher next id is kept.

        After a failed load the ids would restart from the top of what did
        load. A reference kept for a shot that did not load still names its
        id, so a new shot must not take it. Saved with the next change.
        """
        with self._lock:
            self._next_id = max(self._next_id, shot_id + 1)

    def beans_of(self, shot_ids, saved_only: bool = False) -> dict:
        """The bean of each shot still kept, or None for a shot without one.

        An id the log no longer keeps is left out. The reference shots use
        this to clear a reference whose shot now has another bean, or, while
        ``loaded`` is True, has fallen off the log. ``saved_only`` changes
        nothing here: every shot kept is in the next file written.
        """
        wanted = set(shot_ids)
        with self._lock:
            return {
                shot["id"]: shot.get("bean")
                for shot in self._shots
                if shot["id"] in wanted
            }

    def bag_usage(self) -> tuple:
        """Doses by bean bag, worked out from the shots as they are now.

        Returns ``(usage, last_dose)``. ``usage`` maps a bag id to the grams
        its shots' doses add up to, how many shots had a dose and how many
        did not, and ``recent_doses``: its last doses, oldest first. Shots
        that left the log count through the tally, which also keeps their
        last few doses, ahead of the ones still in the log.
        """
        with self._lock:
            usage: dict = {}
            for retired_id, tally in self._retired.items():
                usage[retired_id] = dict(
                    tally, recent_doses=list(tally["recent_doses"])
                )
            for shot in self._shots:
                bag_id = shot.get("bean_bag_id")
                if bag_id is None:
                    continue
                entry = usage.get(bag_id)
                if entry is None:
                    entry = usage[bag_id] = _empty_usage()
                dose = shot.get("dose")
                if not dose:
                    entry["undosed_shots"] += 1
                else:
                    entry["dosed_g"] += dose
                    entry["dosed_shots"] += 1
                    entry["recent_doses"].append(dose)
            for entry in usage.values():
                entry["dosed_g"] = round(entry["dosed_g"], 1)
            return usage, self._last_dose

    def _retire_locked(self, dropped: list) -> None:
        """Fold the doses of shots leaving the log into their bags' tally."""
        for shot in dropped:
            bag_id = shot.get("bean_bag_id")
            if bag_id is None:
                continue
            tally = self._retired.setdefault(bag_id, _empty_usage())
            dose = shot.get("dose")
            if not dose:
                tally["undosed_shots"] += 1
            else:
                tally["dosed_g"] = round(tally["dosed_g"] + dose, 1)
                tally["dosed_shots"] += 1
                tally["recent_doses"] = (tally["recent_doses"] + [dose])[-RECENT_DOSES:]

    def list_payload(self, limit: Optional[int] = None, offset: int = 0) -> dict:
        """
        Summary list for ``GET /api/shots``.

        ``count`` is how many shots are kept, not how many this response
        carries. Summaries are newest first and omit the curves. ``offset``
        skips that many of the newest first. ``limit`` of None returns every
        summary after that; ``0`` returns none.
        """
        with self._lock:
            chosen = _newest(self._shots, limit, offset)
            return self._with_memory(
                {
                    "count": len(self._shots),
                    "shots": [
                        self._public(shot, with_samples=False) for shot in chosen
                    ],
                }
            )

    def totals_on_local_day(self, day_stamp) -> tuple[int, float, float]:
        """Shots, reliable volume, and volume left out as unreliable.

        ``day_stamp`` is ``(year, month, day)`` in local time, the same
        tuple ``time.localtime()[:3]`` uses. The count includes a shot
        whose volume is suspect. That volume is the third number, not
        part of the reliable total.
        """
        wanted = tuple(day_stamp)
        count = 0
        ml = 0.0
        omitted = 0.0
        with self._lock:
            for shot in self._shots:
                if _local_day(shot.get("started_at", "")) != wanted:
                    continue
                count += 1
                volume = float(shot["ml"])
                if shot_volume_suspect(volume, shot.get("samples")):
                    omitted += volume
                else:
                    ml += volume
        return count, ml, omitted

    def open_volume_suspect(self, ml: float) -> bool:
        """Whether the shot still open would be flagged from its curve.

        Includes the newest reading that ``finish`` will add, so the live
        flag and the saved record agree. The volume is rounded the way
        ``finish`` saves it, so a shot just over the limit is judged on
        the same figure the record keeps.
        """
        ml = round(ml, 1)
        with self._lock:
            active = self._active
            if active is None:
                return shot_volume_suspect(ml, None)
            samples = list(active.samples)
            latest = active.latest
            if latest is not None and (not samples or latest["t"] > samples[-1]["t"]):
                samples.append(latest)
            return shot_volume_suspect(ml, samples)

    def observe_clock(self) -> bool:
        """Re-stamp unsynced shots when the wall clock steps forward.

        Returns True when at least one stamp moved. A Pi that booted at the
        epoch marks those shots ``clock_synced: false`` until NTP steps.
        """
        wall = self._now()
        mono = self._monotonic()
        elapsed = mono - self._clock_mono
        jump = wall - (self._clock_wall + elapsed)
        self._clock_mono = mono
        self._clock_wall = wall
        if self._clock_synced:
            # Runs every render tick. Once synced there is nothing to
            # re-stamp, and no need to stat the timesync flag file again.
            return False
        if jump >= _CLOCK_STEP_SECONDS:
            self._shift_unsynced(jump)
            self._clock_synced = True
            return True
        if clock_is_synced(wall):
            self._clock_synced = True
        return False

    def _shift_unsynced(self, seconds: float) -> None:
        with self._lock:
            changed = False
            for shot in self._shots:
                if shot.get("clock_synced", True):
                    continue
                shot["started_at"] = _shift_stamp(shot["started_at"], seconds)
                shot["clock_synced"] = True
                self._encoded.pop(shot["id"], None)
                changed = True
            active = self._active
            if active is not None and not active.clock_synced:
                active.started_at = _shift_stamp(active.started_at, seconds)
                active.clock_synced = True
                changed = True
            if changed and self.state_path:
                self._enqueue(self._snapshot_locked())

    def status_summary(self, limit: int = 12) -> dict:
        """Small newest-first summary embedded in ``GET /api/status``."""
        with self._lock:
            chosen = _newest(self._shots, limit)
            return self._with_memory(
                {
                    "count": len(self._shots),
                    "recent": [
                        self._public(shot, with_samples=False) for shot in chosen
                    ],
                }
            )

    def _stamp(self) -> str:
        moment = datetime.fromtimestamp(self._now(), tz=timezone.utc).astimezone()
        return moment.isoformat(timespec="seconds")

    def _flush_on_exit(self) -> None:
        """Best-effort flush when the process exits. Never raises."""
        try:
            self.flush()
        except Exception as error:
            print(f"Shot history was not flushed on exit: {error}")

    def flush(self, timeout: float = 5.0) -> None:
        """Block until the newest queued snapshot has been written."""
        if not self.state_path:
            return
        deadline = time.monotonic() + timeout
        with self._cv:
            target = self._generation
            while self._written < target:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("shot history write did not finish")
                self._cv.wait(remaining)

    def wait_until_saved(self, shot_id: int, timeout: float) -> str:
        """Whether a shot is in the file on disk, waiting up to ``timeout``.

        ``"saved"`` once a write that holds the shot has succeeded. A shot
        read from the file at boot is saved, and so is every shot when the
        log has no file, since there is nothing to wait for. ``"failed"``
        when no write is left to try and none that held the shot worked:
        the previous file is still in place, and only a later change to
        the log writes it again. ``"pending"`` when a write is still under
        way at the timeout.

        Waits on the writer's condition only, never the log's lock, so the
        render loop is never held up.
        """
        with self._lock:
            needed = self._queued_in.get(shot_id)
        if needed is None or not self.state_path:
            return "saved"
        deadline = time.monotonic() + timeout
        with self._cv:
            while True:
                if self._saved >= needed:
                    return "saved"
                if self._written >= self._generation:
                    return "failed"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return "pending"
                self._cv.wait(remaining)

    @property
    def closed(self) -> bool:
        """True once :meth:`close` was called. Commits are not saved after."""
        return self._closed

    def close(self) -> None:
        """Flush and stop the writer. Used by tests that delete the directory."""
        self._closed = True
        self.flush()
        if self._writer is None:
            return
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        self._writer.join(timeout=2.0)
        self._writer = None

    def _enqueue(self, payload: str) -> int:
        """Hand a snapshot to the writer. Call with ``_lock`` held.

        Queued under the same lock that built it, so snapshots reach the
        writer in the order they were taken: an older one can never replace
        a newer one. The writer only ever takes ``_cv``, never ``_lock``.
        Returns the snapshot's number. Every snapshot holds the whole log,
        so a later one that is written holds this one's shots too.
        """
        with self._cv:
            self._generation += 1
            self._pending = payload
            self._cv.notify()
            return self._generation

    def _write_loop(self) -> None:
        while True:
            with self._cv:
                while self._pending is None and not self._stop:
                    self._cv.wait()
                # None here means stop: the wait loop only leaves a pending
                # value, or a stop with nothing left to write.
                pending = self._pending
                if pending is None:
                    return
                generation = self._generation
                self._pending = None
            path = self.state_path
            if path is None:
                return
            saved = False
            try:
                atomic_write_text(path, pending)
                saved = True
            except Exception as error:
                # The previous file is still in place. A later commit retries.
                # Anything, not only OSError: a dead writer would leave every
                # later commit unsaved and every flush() timing out.
                print(f"Could not save shot history to {self.state_path}: {error}")
            with self._cv:
                self._written = generation
                if saved:
                    self._saved = generation
                self._cv.notify_all()

    def _load(self) -> None:
        """Restore the log. A bad file is kept aside; ``.bak`` is the fallback."""
        if not self.state_path:
            return

        def parse(payload):
            return self._parse_payload(payload)

        loaded, self._loaded = load_with_backup_status(self.state_path, parse)
        if not self._loaded:
            print(
                f"Shot history {self.state_path} did not load; "
                "reference shots are kept until it does"
            )
        if loaded is None:
            return
        shots, next_id, last_dose, last_bean, retired = loaded
        self._retired = retired
        excess = max(0, len(shots) - self.max_shots)
        self._retire_locked(shots[:excess])
        self._shots = shots[excess:]
        highest = max((shot["id"] for shot in self._shots), default=0)
        self._next_id = max(next_id, highest + 1)
        self._last_dose = last_dose
        self._last_bean = last_bean
        # Encode the restored log now, before any thread runs, so the first
        # commit after boot does not encode every shot under the lock.
        self._encoded = {shot["id"]: dumps_compact(shot) for shot in self._shots}

    def update(self, shot_id: int, fields: dict) -> Optional[dict]:
        """Replace the optional notes on one saved shot, or move it to a bag.

        A missing key is left as it is. ``None`` or blank text removes the
        key, so the file never stores null or empty notes. A dose or bean
        that is actually set becomes the prefill for the next shot.
        ``bean_bag_id`` moves the shot, and its dose, to that bag; ``None``
        unlinks it. Only the id is checked here, not that a bag has it.
        """
        cleaned = clean_edit(fields)
        with self._lock:
            shot = next((item for item in self._shots if item["id"] == shot_id), None)
            if shot is None:
                return None
            for key, value in cleaned.items():
                if value is None:
                    shot.pop(key, None)
                else:
                    shot[key] = value
            self._encoded.pop(shot_id, None)
            if cleaned.get("dose") is not None:
                self._last_dose = cleaned["dose"]
            if cleaned.get("bean"):
                self._last_bean = cleaned["bean"]
            stored = self._public(shot, with_samples=True)
            payload = self._snapshot_locked()
            if self.state_path:
                self._enqueue(payload)
        if self.state_path:
            self.flush()
        return stored

    def _snapshot_locked(self) -> str:
        """The file body as JSON text. Call with ``_lock`` held.

        Same bytes as encoding ``{"version", "next_id", "shots", "last_dose",
        "last_bean", "retired_bags"}`` in one go, with empty memory omitted.
        Only shots without a cached encoding (new or changed) are encoded.
        """
        parts = []
        for shot in self._shots:
            text = self._encoded.get(shot["id"])
            if text is None:
                text = dumps_compact(shot)
                self._encoded[shot["id"]] = text
            parts.append(text)
        if len(self._encoded) > len(self._shots):
            kept = {shot["id"] for shot in self._shots}
            self._encoded = {
                key: text for key, text in self._encoded.items() if key in kept
            }
        if len(self._channeling_by_id) > len(self._shots):
            kept = {shot["id"] for shot in self._shots}
            self._channeling_by_id = {
                key: value
                for key, value in self._channeling_by_id.items()
                if key in kept
            }
        header = dumps_compact({"version": FILE_VERSION, "next_id": self._next_id})
        body = header[:-1] + ',"shots":[' + ",".join(parts) + "]"
        memory: dict = {}
        if self._last_dose is not None:
            memory["last_dose"] = self._last_dose
        if self._last_bean:
            memory["last_bean"] = self._last_bean
        if self._retired:
            memory["retired_bags"] = {
                str(bag_id): self._retired[bag_id] for bag_id in sorted(self._retired)
            }
        if memory:
            body += "," + dumps_compact(memory)[1:-1]
        return body + "}"

    def _public(self, shot: dict, with_samples: bool) -> dict:
        """``_public_shot`` with this log's channeling thresholds. Hold ``_lock``."""
        derived = self._channeling_by_id.get(shot["id"])
        if derived is None:
            derived = _channeling(shot, self.channeling)
            self._channeling_by_id[shot["id"]] = derived
        return _public_shot(shot, with_samples, derived)

    def _with_memory(self, payload: dict) -> dict:
        if self._last_dose is not None:
            payload["last_dose"] = self._last_dose
        if self._last_bean:
            payload["last_bean"] = self._last_bean
        return payload

    def _parse_payload(self, payload) -> tuple:
        if not isinstance(payload, dict):
            raise ValueError(f"expected an object, got {type(payload).__name__}")
        raw_shots = payload.get("shots", [])
        if not isinstance(raw_shots, list):
            raise ValueError(f"shots is not a list: {type(raw_shots).__name__}")

        shots = []
        seen: set[int] = set()
        for raw in raw_shots:
            shot = self._parse_shot(raw)
            if shot is None or shot["id"] in seen:
                continue
            seen.add(shot["id"])
            shots.append(shot)

        next_id = payload.get("next_id", 1)
        if isinstance(next_id, bool) or not isinstance(next_id, int) or next_id < 1:
            next_id = 1
        last_dose, last_bean = _memory_from_disk(payload)
        retired = _retired_from_disk(payload.get("retired_bags"))
        return shots, next_id, last_dose, last_bean, retired

    def _parse_shot(self, raw) -> Optional[dict]:
        try:
            return _shot_from_disk(raw)
        except (TypeError, ValueError) as error:
            print(f"Ignoring unreadable shot in {self.state_path}: {error}")
            return None


def _wall_time() -> float:
    # Imported lazily so tests can pass a clock without importing time here
    # at class-definition time. time.time is the production clock.
    from time import time

    return time()


def _shot_from_disk(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"expected an object, got {type(raw).__name__}")

    shot_id = raw.get("id")
    if isinstance(shot_id, bool) or not isinstance(shot_id, int) or shot_id < 1:
        raise ValueError(f"bad id: {shot_id!r}")

    started_at = raw.get("started_at")
    if not isinstance(started_at, str) or not started_at.strip():
        raise ValueError("missing started_at")

    seconds = _required_float(raw.get("seconds"), "seconds")
    ml = _required_float(raw.get("ml"), "ml")
    if seconds < 0 or ml < 0:
        raise ValueError(f"negative duration or volume: seconds={seconds}, ml={ml}")

    samples_raw = raw.get("samples", [])
    if not isinstance(samples_raw, list):
        raise ValueError("samples is not a list")
    samples = []
    for item in samples_raw:
        parsed = _parse_sample(item)
        if parsed is not None:
            samples.append(parsed)

    shot = {
        "id": shot_id,
        "started_at": started_at,
        "seconds": round(seconds, 1),
        "ml": round(ml, 1),
        "peak_head_bar": _peak(raw, "peak_head_bar", "head_bar", samples),
        "peak_boiler_bar": _peak(raw, "peak_boiler_bar", "boiler_bar", samples),
        "peak_flow_mls": _peak(raw, "peak_flow_mls", "flow_mls", samples),
        "samples": samples,
        "clock_synced": raw.get("clock_synced", True) is True,
        "simulated": raw.get("simulated") is True,
    }
    shot.update(_details_from_disk(raw))
    # Optional link to a bean bag. A bad value is left off; the shot loads.
    bag_id = _bag_id(raw.get("bean_bag_id"))
    if bag_id is not None:
        shot["bean_bag_id"] = bag_id
    yield_g = _yield_g(raw.get("yield_g"))
    if yield_g is not None:
        shot["yield_g"] = yield_g
    return shot


def _peak(raw: dict, key: str, sample_key: str, samples: list[dict]) -> Optional[float]:
    """Use the stored peak, or derive one from the curve when it was omitted."""
    if key in raw:
        return _optional_round(raw.get(key))
    values = [
        sample[sample_key] for sample in samples if sample[sample_key] is not None
    ]
    if not values:
        return None
    return round(max(values), 2)


def _channeling(shot: dict, thresholds: ChannelingThresholds) -> dict:
    """The served channeling keys for one saved shot."""
    samples = shot.get("samples")
    return channeling_fields(
        samples,
        shot.get("seconds"),
        volume_suspect=shot_volume_suspect(shot.get("ml"), samples),
        thresholds=thresholds,
    )


def _public_shot(
    shot: dict,
    with_samples: bool,
    channeling: Optional[dict] = None,
    volume_suspect: Optional[bool] = None,
) -> dict:
    """A copy safe to hand to a request thread.

    ``channeling`` is the shot's derived channeling keys, worked out with
    the default thresholds when omitted. ``volume_suspect`` is worked out
    from the curve when omitted. A store that keeps a summary without its
    curve passes both.
    """
    if volume_suspect is None:
        volume_suspect = shot_volume_suspect(shot.get("ml"), shot.get("samples"))
    summary = {
        "id": shot["id"],
        "started_at": shot["started_at"],
        "seconds": shot["seconds"],
        "ml": shot["ml"],
        "peak_head_bar": shot["peak_head_bar"],
        "peak_boiler_bar": shot["peak_boiler_bar"],
        "peak_flow_mls": shot["peak_flow_mls"],
        "clock_synced": shot.get("clock_synced", True) is True,
        "simulated": shot.get("simulated") is True,
        # Derived for the API. Not stored on the record, so loading a shot
        # and saving a later one does not rewrite the older file entry.
        "volume_suspect": volume_suspect,
    }
    # Derived the same way, and not stored: a shot saved before this check
    # existed is flagged when served, and its file entry is left as it was.
    if channeling is None:
        channeling = _channeling(shot, DEFAULT_THRESHOLDS)
    summary.update(channeling)
    for key in _DETAIL_FIELDS:
        if key in shot:
            summary[key] = shot[key]
    if "bean_bag_id" in shot:
        summary["bean_bag_id"] = shot["bean_bag_id"]
    if "yield_g" in shot:
        summary["yield_g"] = shot["yield_g"]
        # Derived, not stored, so it follows an edit of the dose.
        if shot.get("dose"):
            summary["brew_ratio"] = round(shot["yield_g"] / shot["dose"], 2)
    if with_samples:
        summary["samples"] = [dict(point) for point in shot["samples"]]
    return summary


def _newest(shots: list[dict], limit: Optional[int], offset: int = 0) -> list[dict]:
    """Newest first, after skipping the ``offset`` newest. ``limit`` None keeps
    the rest; 0 keeps none.

    Slices are worked out from the end, so a zero limit and a zero offset
    are handled on their own: ``shots[-0:]`` is the whole list in Python.
    """
    end = len(shots) - max(offset, 0)
    if end <= 0 or (limit is not None and limit <= 0):
        return []
    start = 0 if limit is None else max(end - limit, 0)
    return list(reversed(shots[start:end]))
