"""Maintenance counters: shots and water since the last backflush and descale.

BaristaOS only counts and reminds. It never controls the machine, and it
cannot tell that a backflush or a descale was done: the person presses Done.
"""

import math
import os
import threading
from datetime import datetime, timezone
from time import monotonic, time
from typing import Dict, Mapping, NamedTuple, Optional

from baristaos.json_store import atomic_write_json, load_with_backup
from baristaos.shot_history import clock_is_synced
from baristaos.state_home import expand_state_path

BACKFLUSH = "backflush"
DESCALE = "descale"
KINDS = (BACKFLUSH, DESCALE)
# Off. A reminder is shown only once a limit is set.
DEFAULT_LIMIT = 0.0
# Shortest wait before a failed write is tried again.
MIN_RETRY_SECONDS = 1.0


class Limit(NamedTuple):
    """When one care is due. 0 turns that measure off."""

    shots: int = 0
    ml: float = 0.0

    @property
    def enabled(self) -> bool:
        return self.shots > 0 or self.ml > 0


class MaintenanceSaveError(RuntimeError):
    """A reset, or the last write of :meth:`Maintenance.close`, was not saved.

    A refused reset leaves the counter as it was.
    """


def maintenance_path(tank_path: Optional[str]) -> Optional[str]:
    """The counters' file, beside the tank's and named after it.

    ``water_tank.json`` gives ``water_tank_maintenance.json``. The ending is
    kept, so two different tank files never share one. None stays None.
    """
    if not tank_path:
        return None
    root, ending = os.path.splitext(tank_path)
    return f"{root}_maintenance{ending}"


def _limit_from_env(env: Mapping[str, str], name: str, whole: bool) -> float:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_LIMIT
    try:
        value = float(str(raw).strip())
    except ValueError:
        value = math.nan
    # Checked in millilitres, the unit served: a huge value must not become
    # Infinity there, which is not JSON.
    good = math.isfinite(value * 1000.0) and value >= 0
    if not good or (whole and not value.is_integer()):
        wanted = "a whole number >= 0" if whole else "a number >= 0"
        print(
            f"WARNING: {name}={raw!r} is not {wanted}; "
            f"using the default {DEFAULT_LIMIT:g} (off)"
        )
        return DEFAULT_LIMIT
    return value


def limits_from_env(environ: Optional[Mapping[str, str]] = None) -> Dict[str, Limit]:
    """The limits from ``BACKFLUSH_AFTER_*`` and ``DESCALE_AFTER_*``.

    ``_SHOTS`` is a count and ``_LITERS`` is water. Unset, blank or 0 is off.
    A bad value is refused with a warning and the default is used.
    """
    env = os.environ if environ is None else environ
    limits = {}
    for kind in KINDS:
        prefix = f"{kind.upper()}_AFTER_"
        limits[kind] = Limit(
            shots=int(_limit_from_env(env, prefix + "SHOTS", whole=True)),
            ml=_limit_from_env(env, prefix + "LITERS", whole=False) * 1000.0,
        )
    return limits


class _Count(NamedTuple):
    shots: int = 0
    ml: float = 0.0
    last_reset: Optional[str] = None


def _count_from_disk(raw) -> _Count:
    if raw is None:
        return _Count()
    if not isinstance(raw, dict):
        raise ValueError(f"expected an object, got {type(raw).__name__}")
    shots = raw.get("shots", 0)
    ml = raw.get("ml", 0.0)
    if isinstance(shots, bool) or not isinstance(shots, int) or shots < 0:
        raise ValueError(f"shots is not a count: {shots!r}")
    if isinstance(ml, bool) or not isinstance(ml, (int, float)):
        raise ValueError(f"ml is not a number: {ml!r}")
    try:
        volume = float(ml)
    except OverflowError:
        # A whole number too big for a float. The loader catches ValueError.
        volume = math.inf
    if not math.isfinite(volume) or volume < 0:
        raise ValueError("ml is not a volume")
    last_reset = raw.get("last_reset")
    if last_reset is not None:
        # A stamp that is not a date raises too.
        datetime.fromisoformat(last_reset)
    return _Count(shots, volume, last_reset)


def _counts_from_disk(payload) -> Dict[str, _Count]:
    if not isinstance(payload, dict):
        raise ValueError(f"expected an object, got {type(payload).__name__}")
    if not any(kind in payload for kind in KINDS):
        # Another store's file. Taken as empty counters, it would be replaced.
        raise ValueError("no maintenance counters in it")
    return {kind: _count_from_disk(payload.get(kind)) for kind in KINDS}


class Maintenance:
    """Counts saved shots and measured water per kind of care, across reboots.

    The render loop calls :meth:`update` with the flow meter's lifetime total,
    as for the water tank, and only wakes a writer thread: an fsync on an SD
    card must not stall sampling. :meth:`reset` writes on the caller's thread
    and changes the counter only once the file is in place, so a failed reset
    has nothing to undo.

    Counting does not depend on the limits, so a limit set later already
    knows what was used.
    """

    def __init__(
        self,
        state_path: Optional[str] = None,
        limits: Optional[Mapping[str, Limit]] = None,
        save_interval: float = 15.0,
    ):
        """
        Args:
            state_path: File the counters are kept in; None keeps them in
                memory.
            limits: When each care is due. Omitted, no reminder is shown.
            save_interval: Minimum seconds between writes of drawn water.
                A saved shot is written straight away.
        """
        self.state_path = expand_state_path(state_path) if state_path else None
        given = limits or {}
        self.limits = {kind: given.get(kind, Limit()) for kind in KINDS}
        self.save_interval = save_interval
        # Lock order is _io_lock, then _lock. _io_lock is held across a
        # write, so files land in the order of the state they carry. The
        # render loop only ever takes _lock.
        self._io_lock = threading.Lock()
        self._lock = threading.Lock()
        self._counts = {kind: _Count() for kind in KINDS}
        self._last_total_ml = 0.0
        self._last_save = monotonic()
        self._wake = threading.Event()
        self._stop = False
        # Resets that may still write on their caller's thread.
        self._resets = 0
        self._writer: Optional[threading.Thread] = None
        # Why the write that close() waits for failed.
        self._final_error: Optional[Exception] = None
        # What is on disk, so an idle machine writes nothing.
        self._saved: Optional[Dict[str, _Count]] = dict(self._counts)
        self._load()

    def update(self, total_ml: float) -> None:
        """Feed the flow meter's lifetime total, in ml.

        The meter starts at zero with the process. A total that went
        backwards is a meter that started over: all of it is new water.
        """
        if not math.isfinite(total_ml):
            return
        with self._lock:
            self._update_locked(total_ml)

    def add_shot(self) -> None:
        """Count one saved shot."""
        with self._lock:
            self._change_locked(shots=1)
            self._request_save_locked()

    def discount_at_total(self, ml: float, total_ml: Optional[float]) -> None:
        """Take a suspect shot's volume back out, as the water tank does.

        The shot can be measured ahead of the last :meth:`update`, so the
        counters are brought up to ``total_ml`` first.
        """
        if not math.isfinite(ml) or ml <= 0:
            return
        with self._lock:
            # Compared under the lock: a newer total in between would make
            # this one look like a meter that started over.
            if (
                total_ml is not None
                and math.isfinite(total_ml)
                and total_ml >= self._last_total_ml
            ):
                self._update_locked(total_ml)
            self._change_locked(ml=-ml)

    def reset(self, kind: str) -> None:
        """Start ``kind`` again from zero, now. The other counter is kept.

        Raises :class:`MaintenanceSaveError`, with the counter unchanged,
        when the file cannot be written, or after :meth:`close`: another
        store may have the file by then.
        """
        if kind not in KINDS:
            raise ValueError(f"unknown maintenance {kind!r}")
        with self._lock:
            if self._stop:
                raise MaintenanceSaveError(
                    f"Could not save the {kind} reset: the counters are closed"
                )
            self._resets += 1
        try:
            self._reset(kind)
        finally:
            with self._lock:
                self._resets -= 1

    def _reset(self, kind: str) -> None:
        with self._io_lock:
            with self._lock:
                before = self._counts[kind]
                target = dict(self._counts)
                target[kind] = _Count(last_reset=_now_stamp())
            try:
                self._write(target)
            except Exception as error:
                # It may have failed after the file was replaced. Put the
                # kept counter back now, so a restart does not load the reset.
                with self._lock:
                    self._request_save_locked()
                raise MaintenanceSaveError(
                    f"Could not save the {kind} reset to {self.state_path}: {error}"
                ) from error
            with self._lock:
                # A shot or water that came in during the write stays.
                current = self._counts[kind]
                self._counts[kind] = _Count(
                    current.shots - before.shots,
                    max(current.ml - before.ml, 0.0),
                    target[kind].last_reset,
                )

    def snapshot(self) -> Optional[dict]:
        """The ``maintenance`` block of ``GET /api/status``.

        Only the kinds with a limit are in it. None, to omit it, when no
        limit is set.
        """
        with self._lock:
            counts = dict(self._counts)
        block = {}
        for kind, limit in self.limits.items():
            if not limit.enabled:
                continue
            count = counts[kind]
            block[kind] = {
                "shots": count.shots,
                "ml": round(count.ml, 1),
                "limit_shots": limit.shots or None,
                "limit_ml": limit.ml or None,
                "last_reset": count.last_reset,
                "due": (0 < limit.shots <= count.shots) or (0 < limit.ml <= count.ml),
            }
        return block or None

    def close(self, timeout: float = 5.0) -> None:
        """Write what is not on disk yet and stop the writer.

        Raises ``TimeoutError`` when the write does not end in time, and
        :class:`MaintenanceSaveError` when it failed, as the tank does. A reset
        that started before this still writes on its own thread. A later one
        is refused.
        """
        with self._lock:
            # Asked for before _stop, which a second close finds set: a new
            # dashboard may have the file by then, so nothing is written.
            unstarted = None
            if self._counts != self._saved:
                unstarted = self._request_save_locked()
            self._stop = True
            self._wake.set()
            writer = self._writer
        if writer is not None:
            writer.join(timeout)
            if writer.is_alive():
                raise TimeoutError("maintenance write did not finish")
        with self._lock:
            error, self._final_error = self._final_error or unstarted, None
        if error is not None:
            raise MaintenanceSaveError(
                f"The last counts were not saved to {self.state_path}: {error}"
            ) from error

    @property
    def released(self) -> bool:
        """True once closed, with no write left that may still land."""
        with self._lock:
            writer = self._writer
            writing = writer is not None and writer.is_alive()
            return self._stop and not writing and self._resets == 0

    def _update_locked(self, total_ml: float) -> None:
        """:meth:`update` for a finite total. Caller holds ``_lock``."""
        last = self._last_total_ml
        self._last_total_ml = total_ml
        drawn = total_ml - last if total_ml >= last else total_ml
        if drawn > 0:
            self._change_locked(ml=drawn)
        due = (
            self._counts != self._saved
            and monotonic() - self._last_save >= self.save_interval
        )
        if due:
            self._request_save_locked()

    def _change_locked(self, shots: int = 0, ml: float = 0.0) -> None:
        for kind, count in self._counts.items():
            self._counts[kind] = count._replace(
                shots=count.shots + shots, ml=max(count.ml + ml, 0.0)
            )

    def _request_save_locked(self) -> Optional[Exception]:
        """Wake the writer, starting it on first use. Caller holds ``_lock``.

        Does nothing once :attr:`released`: another store may have the file.
        Returns why the writer could not start, rather than raising it into
        the render loop. The counts stay owed, so a later call tries again.
        """
        self._last_save = monotonic()
        if not self.state_path:
            return None
        if self._writer is None or not self._writer.is_alive():
            if self._stop and self._resets == 0:
                return None
            writer = threading.Thread(
                target=self._write_loop, name="maintenance", daemon=True
            )
            try:
                writer.start()
            except RuntimeError as error:
                print(f"Could not start the maintenance writer: {error}")
                return error
            self._writer = writer
        self._wake.set()
        return None

    def _write_loop(self) -> None:
        while True:
            # After a failed write the file may hold a refused reset, so it is
            # tried again without waiting for a shot or water.
            owed = self._saved is None
            self._wake.wait(
                max(self.save_interval, MIN_RETRY_SECONDS) if owed else None
            )
            self._wake.clear()
            # Read before the counts: once it is set, they are the last ones.
            stopping = self._stop
            try:
                with self._io_lock:
                    with self._lock:
                        counts = dict(self._counts)
                    if counts != self._saved:
                        self._write(counts)
            except Exception as error:
                # _saved is None now, so the loop tries again.
                print(f"Could not save maintenance to {self.state_path}: {error}")
                if stopping:
                    with self._lock:
                        self._final_error = error
            if stopping:
                return

    def _write(self, counts: Dict[str, _Count]) -> None:
        """Replace the file with ``counts``. Caller holds ``_io_lock``."""
        if self.state_path:
            # Unknown until the write ends: a failure may come after the
            # file was replaced, and then it has to be written again. That
            # write leaves the .bak alone: the file may hold a refused reset.
            keep_backup = self._saved is not None
            self._saved = None
            atomic_write_json(
                self.state_path,
                {
                    kind: {
                        "shots": count.shots,
                        "ml": round(count.ml, 3),
                        "last_reset": count.last_reset,
                    }
                    for kind, count in counts.items()
                },
                keep_backup=keep_backup,
            )
        self._saved = counts

    def _load(self) -> None:
        if not self.state_path:
            return
        loaded = load_with_backup(self.state_path, _counts_from_disk)
        if loaded is None:
            return
        self._counts = loaded
        # Restored from the .bak only: the main file has to be written again.
        self._saved = dict(loaded) if os.path.exists(self.state_path) else None


def _now_stamp() -> Optional[str]:
    """Now, as shots are stamped. None while the clock is not set.

    A Pi has no battery-backed clock: before NTP answers, the date is wrong.
    """
    wall = time()
    if not clock_is_synced(wall):
        return None
    moment = datetime.fromtimestamp(wall, tz=timezone.utc).astimezone()
    return moment.isoformat(timespec="seconds")
