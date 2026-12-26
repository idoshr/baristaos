"""Track how much water was drawn from the tank since it was last filled."""
import atexit
import contextlib
import math
import os
import threading
from time import monotonic
from typing import Optional

from baristaos.json_store import atomic_write_json, load_with_backup
from baristaos.state_home import expand_state_path

DEFAULT_STATE_PATH = "~/.baristaos/water_tank.json"


class TankSaveError(RuntimeError):
    """The tank state could not be written.

    From :meth:`WaterTank.save` and :meth:`WaterTank.flush` the state is still
    in memory and a later save retries it. From :meth:`WaterTank.reset` the
    refill was undone, so the caller can try again without counting it twice.
    """


class WaterTank:
    """
    Counts water drawn from a fixed-size tank so the dashboard can warn before
    it runs dry.

    The flow sensor only knows a lifetime pulse total, so the tank keeps a
    baseline: everything measured since the last refill is what has been used.
    Pressing "Filled" on the dashboard calls :meth:`reset`, which moves the
    baseline to the current lifetime total.

    The baseline is persisted to disk, because the counter is only useful if it
    survives a reboot of the Pi — otherwise every restart would claim a full
    tank. Writes are throttled (``save_interval``) and skipped entirely while
    nothing has changed, so an idle machine does not wear out the SD card.
    The temp file is fsynced before it replaces the destination, the previous
    good file is kept as ``.bak``, and a file that cannot be parsed is renamed
    to ``.corrupt-<time>`` instead of being overwritten.

    The render loop feeds this from its own thread while Flask worker threads
    read snapshots and reset it, so all state changes are guarded by a lock.

    Disk writes happen on a background writer thread, never on the caller's:
    an fsync on an SD card can take hundreds of milliseconds, and the render
    loop saves exactly while water is flowing. Savers put the newest payload
    in a single pending slot; the payload is read and given its generation
    number under the state lock, so a newer payload can never be replaced by
    an older one and the writer always lands the newest state last. The
    thread starts with the first write, so a tank that never saves has none.

    :meth:`reset` and :meth:`save` wait for their payload to be written before
    returning, and raise :class:`TankSaveError` if it could not be, so a
    refill or a shutdown is on disk when they return normally. A refill that
    could not be written is undone, so retrying it does not count it twice. :meth:`close`
    does the final save and stops the writer. After that, saves are written on
    the caller's thread, so a late refill is still stored.
    """

    # Typical espresso volume, used for the "shots left" estimate.
    SHOT_ML = 36.0

    def __init__(
        self,
        capacity_ml: Optional[float] = 2000.0,
        low_fraction: float = 0.15,
        state_path: Optional[str] = DEFAULT_STATE_PATH,
        save_interval: float = 15.0,
    ):
        """
        Initialize the tank counter.

        Args:
            capacity_ml: Tank size in millilitres. None means the machine
                has no capacity yet, so shots-left is not computed. The
                class default is still 2 L for callers that do not use
                machine profiles.
            low_fraction: Fraction of capacity below which the tank reads low.
            state_path: File the baseline is persisted to; None disables
                persistence (used by tests).
            save_interval: Minimum seconds between disk writes.
        """
        self.capacity_ml: Optional[float]
        if capacity_ml is None:
            self.capacity_ml = None
            self.capacity_status = "machine_not_set"
        else:
            self.capacity_ml = float(capacity_ml)
            self.capacity_status = "ok"
        self.refill_required = False
        self.low_fraction = low_fraction
        self.state_path = expand_state_path(state_path) if state_path else None
        self.save_interval = save_interval

        self._lock = threading.Lock()
        self._used_ml = 0.0
        self._legacy_suspect_settled = False
        self._suspect_adjusted = False
        # While a refill's write is pending: discount that found no usage
        # to take, because the refill had zeroed it. A failed refill puts
        # the old usage back and takes this off it.
        self._unapplied_discount: Optional[float] = None
        self._baseline_ml: Optional[float] = None
        self._last_total_ml = 0.0
        self._refills = 0
        self._last_save = monotonic()
        # (used_ml, refills, capacity_ml) last handed to the writer, so an
        # unchanged counter is not queued again. It does not mean the state is
        # on disk: _saved_generation says that. A failed write clears it so
        # the next save retries.
        self._queued: Optional[tuple] = None

        # Background writer. Lock order is _lock, then _cv; the writer never
        # holds _cv while it takes _lock.
        self._cv = threading.Condition()
        # (payload, key) of the newest unwritten state.
        self._pending: Optional[tuple] = None
        self._generation = 0  # last generation queued
        self._written = 0  # last generation the writer finished with
        self._saved_generation = 0  # last generation that reached the disk
        self._write_error: Optional[BaseException] = None
        self._stop = False
        self._writer: Optional[threading.Thread] = None
        self._writer_done = False
        # One refill at a time, from its change to its result. Lock order is
        # _reset_lock, then _lock, then _cv.
        self._reset_lock = threading.Lock()

        self._load()

    def set_capacity(
        self, capacity_ml: Optional[float], status: Optional[str] = None
    ) -> None:
        """Change the tank size without resetting how much water was drawn.

        None clears the size. Shots-left is not computed until a size is
        set again. ``status`` is the API's reason when the size is absent.
        """
        if capacity_ml is None:
            with self._lock:
                self.capacity_ml = None
                self.capacity_status = status or "machine_not_set"
            return
        if isinstance(capacity_ml, bool) or not isinstance(capacity_ml, (int, float)):
            raise ValueError("capacity_ml must be a number")
        if not math.isfinite(capacity_ml) or capacity_ml <= 0:
            raise ValueError(
                f"capacity_ml must be a positive finite number, got {capacity_ml}"
            )
        with self._lock:
            self.capacity_ml = float(capacity_ml)
            self.capacity_status = "ok"

    def set_refill_required(self, required: bool) -> None:
        """Hide shots-left until the user confirms the tank was refilled.

        Used water is left as it is. Confirming the refill is a separate
        reset of that count.
        """
        with self._lock:
            self.refill_required = bool(required)

    def update(self, total_ml: float) -> float:
        """
        Feed the flow sensor's lifetime volume and return millilitres used.

        Args:
            total_ml: Lifetime volume measured by the flow sensor, in ml.
        """
        if not math.isfinite(total_ml):
            print(f"Ignoring non-finite flow total for the water tank: {total_ml}")
            return self._used_ml

        with self._lock:
            if self._baseline_ml is None:
                self._baseline_ml = total_ml

            # The lifetime counter only ever grows; if it went backwards the
            # sensor was reset or the process restarted. Everything it reports
            # from here on is new water, so offset the baseline by what was
            # already counted rather than discarding it.
            if total_ml < self._last_total_ml:
                self._baseline_ml = -self._used_ml

            self._last_total_ml = total_ml
            self._used_ml = max(total_ml - self._baseline_ml, 0.0)
            used = self._used_ml

        self._maybe_save()
        return used

    def discount(self, ml: float) -> float:
        """Take ``ml`` back out of the water used since the last refill.

        For a shot whose volume is not trusted (a meter scale that is off).
        The baseline moves with it, so later readings stay net of the
        discount and a refill still starts from zero. Never goes below zero.
        Returns the millilitres actually taken off.
        """
        if isinstance(ml, bool) or not isinstance(ml, (int, float)):
            return 0.0
        if not math.isfinite(ml) or ml <= 0:
            return 0.0
        with self._lock:
            taken = max(min(float(ml), self._used_ml), 0.0)
            if self._unapplied_discount is not None:
                self._unapplied_discount += float(ml) - taken
            if taken <= 0:
                return 0.0
            self._used_ml -= taken
            if self._baseline_ml is not None:
                self._baseline_ml += taken
            self._suspect_adjusted = True
        self._maybe_save()
        return taken

    def discount_at_total(self, ml: float, total_ml: Optional[float]) -> float:
        """Bring the tank up to ``total_ml``, then take ``ml`` back out.

        The shot's pulse read can be ahead of the snapshot already fed to
        :meth:`update`. Discounting against the older figure clamps and
        leaves the rest of that shot counted. A total behind the last
        reading is ignored, so a second meter cannot rewind the sum.
        """
        if (
            isinstance(total_ml, (int, float))
            and not isinstance(total_ml, bool)
            and math.isfinite(total_ml)
        ):
            with self._lock:
                last = self._last_total_ml
            if total_ml >= last:
                self.update(float(total_ml))
        return self.discount(ml)

    def settle_legacy_suspect(self, omitted_ml: float) -> float:
        """Mark an old tank file as taken over by this accounting.

        The daily suspect total is not subtracted. A refill earlier the
        same day cannot be told from water that is still in the tank, and
        subtracting it would wipe water drawn after that refill. The next
        refill starts the counter clean. The argument is ignored; it is
        kept so callers can pass the daily figure they used to subtract.
        """
        # A same-day refill cannot be told apart from water that is still
        # in this tank period, so the daily suspect total is not subtracted.
        # The flag only records that this build has taken over the file.
        # The next refill starts the counter clean.
        _ = omitted_ml
        with self._lock:
            if self._legacy_suspect_settled:
                return 0.0
            self._legacy_suspect_settled = True
            try:
                self._enqueue_locked()
            except TankSaveError:
                pass
        return 0.0

    def reset(self, timeout: float = 5.0) -> None:
        """Mark the tank as refilled: zero the used volume from now on.

        Raises :class:`TankSaveError` if the refill could not be written. The
        refill is undone first, with any water drawn since kept, so a retry
        counts one refill, not two. A slow write is not a failure: the refill
        stands and the writer still lands it.
        """
        with self._reset_lock:
            with self._lock:
                used_before = self._used_ml
                adjusted_before = self._suspect_adjusted
                self._baseline_ml = self._last_total_ml
                self._used_ml = 0.0
                self._suspect_adjusted = False
                self._unapplied_discount = 0.0
                self._refills += 1
                try:
                    self._enqueue_locked()
                except TankSaveError:
                    # The writer could not start, or this was written inline,
                    # after close(), and that failed.
                    self._undo_refill_locked(used_before, adjusted_before)
                    raise
                with self._cv:
                    target = self._generation
            try:
                self._wait_for(target, timeout)
            except TimeoutError as error:
                # The refill stands in memory and the writer still lands it;
                # the dashboard request should not fail because the card is
                # slow.
                print(f"Water tank refill is not on disk yet: {error}")
                with self._lock:
                    self._unapplied_discount = 0.0
            except TankSaveError:
                with self._lock:
                    self._undo_refill_locked(used_before, adjusted_before)
                raise
            finally:
                with self._lock:
                    self._unapplied_discount = None

    def _undo_refill_locked(
        self, used_before: float, adjusted_before: bool = False
    ) -> None:
        """Take back a refill whose write failed. Caller holds ``_lock``.

        Water drawn since the refill is added to what was used before it. The
        undone state is queued too, so a newer payload that still carries the
        refill cannot be the last one to reach the disk.
        """
        self._used_ml += used_before
        if self._baseline_ml is not None:
            self._baseline_ml -= used_before
        # A discount the zeroed refill could not absorb comes off the
        # usage that is back.
        extra = min(self._unapplied_discount or 0.0, self._used_ml)
        if extra > 0:
            self._used_ml -= extra
            if self._baseline_ml is not None:
                self._baseline_ml += extra
            self._suspect_adjusted = True
        self._unapplied_discount = None
        # A discount that landed while the refill waited still stands.
        self._suspect_adjusted = adjusted_before or self._suspect_adjusted
        self._refills -= 1
        try:
            self._enqueue_locked()
        except TankSaveError as error:
            # No writer took it; _queued is cleared, so a later save
            # retries it.
            print(error)

    def _remaining_ml(self, used: float) -> Optional[float]:
        capacity = self.capacity_ml
        if capacity is None:
            return None
        return max(capacity - used, 0.0)

    def _percent(self, used: float) -> Optional[float]:
        capacity = self.capacity_ml
        remaining = self._remaining_ml(used)
        if capacity is None or remaining is None:
            return None
        if capacity <= 0:
            return 0.0
        return max(0.0, min(100.0, remaining / capacity * 100.0))

    def _is_low(self, used: float) -> Optional[bool]:
        capacity = self.capacity_ml
        remaining = self._remaining_ml(used)
        if capacity is None or remaining is None:
            return None
        return remaining <= capacity * self.low_fraction

    def _shots_left(self, used: float) -> Optional[int]:
        if self.refill_required:
            return None
        remaining = self._remaining_ml(used)
        if remaining is None:
            return None
        return int(remaining // self.SHOT_ML)

    @property
    def used_ml(self) -> float:
        return self._used_ml

    @property
    def remaining_ml(self) -> Optional[float]:
        return self._remaining_ml(self._used_ml)

    @property
    def percent(self) -> Optional[float]:
        """Percentage of the tank still available (0-100), or None if unset."""
        return self._percent(self._used_ml)

    @property
    def is_low(self) -> Optional[bool]:
        return self._is_low(self._used_ml)

    @property
    def is_empty(self) -> Optional[bool]:
        remaining = self._remaining_ml(self._used_ml)
        if remaining is None:
            return None
        return remaining <= 0.0

    @property
    def shots_left(self) -> Optional[int]:
        return self._shots_left(self._used_ml)

    @property
    def refills(self) -> int:
        return self._refills

    def snapshot(self) -> dict:
        """
        Serialisable view of the tank for the web API.

        Taken under the lock so a reader can never see a half-updated tank —
        for instance a used volume from before a refill next to a percentage
        from after it.
        """
        with self._lock:
            used = self._used_ml
            refills = self._refills
            capacity = self.capacity_ml
            status = self.capacity_status
            refill_required = self.refill_required
            suspect_adjusted = self._suspect_adjusted

        # Everything below is derived from that one reading, so the figures in
        # a payload always agree with each other. No capacity means shots-left
        # is absent: there is no size to divide by. A refill flag hides it
        # too, until the user confirms the tank was filled.
        if capacity is None:
            return {
                "capacity_ml": None,
                "used_ml": round(used, 1),
                "remaining_ml": None,
                "percent": None,
                "low": None,
                "suspect_adjusted": suspect_adjusted,
                "empty": None,
                "shots_left": None,
                "refills": refills,
                "refill_required": refill_required,
                "status": status,
            }
        remaining = max(capacity - used, 0.0)
        percent = (
            0.0 if capacity <= 0 else max(0.0, min(100.0, remaining / capacity * 100.0))
        )
        if refill_required:
            status = "refill_needed"
        return {
            "capacity_ml": round(capacity, 1),
            "used_ml": round(used, 1),
            "remaining_ml": round(remaining, 1),
            "percent": round(percent, 1),
            "low": remaining <= capacity * self.low_fraction,
            "suspect_adjusted": suspect_adjusted,
            "empty": remaining <= 0.0,
            "shots_left": None if refill_required else int(remaining // self.SHOT_ML),
            "refills": refills,
            "refill_required": refill_required,
            "status": status,
        }

    def save(self, timeout: float = 5.0) -> None:
        """Write the counter now, ignoring ``save_interval``, and wait for it.

        An unchanged counter is not rewritten, but a write of it that is
        still queued or in flight is waited for. Raises ``TimeoutError`` if
        the write does not finish in time and :class:`TankSaveError` if it
        failed.
        """
        with self._lock:
            if not self._unchanged_locked():
                self._enqueue_locked()
        self.flush(timeout)

    def flush(self, timeout: float = 5.0) -> None:
        """
        Block until the newest queued payload has been written.

        Raises ``TimeoutError`` if the writer has not finished with it in
        time, and :class:`TankSaveError` if that payload could not be written.
        """
        with self._cv:
            target = self._generation
        self._wait_for(target, timeout)

    def _wait_for(self, target: int, timeout: float) -> None:
        """Wait until generation ``target`` is written; raise if it was not.

        A newer generation that reached the disk counts: it carries the same
        state and more.
        """
        deadline = monotonic() + timeout
        with self._cv:
            while self._written < target:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("water tank write did not finish")
                self._cv.wait(remaining)
            if self._saved_generation < target:
                raise TankSaveError(
                    f"water tank state was not saved: {self._write_error}"
                ) from self._write_error

    @property
    def closed(self) -> bool:
        """True once :meth:`close` has stopped the writer."""
        with self._cv:
            return self._stop

    @property
    def writing(self) -> bool:
        """True while the writer runs, also when it outlived :meth:`close`."""
        with self._cv:
            return self._writer is not None and not self._writer_done

    def close(self, timeout: float = 5.0) -> None:
        """
        Save the counter and stop the writer, all within ``timeout``.

        Shutdown calls this so the last seconds of a pour are not left only
        in memory. Saves after this are written on the caller's thread, and
        so is this one if the writer can't be started: there is no later save
        to retry it.
        If the writer is still busy when time runs out, the exit-time flush
        stays registered so the interpreter still waits for it, and
        ``TimeoutError`` is raised.
        """
        deadline = monotonic() + timeout
        with self._lock:
            if not self._unchanged_locked():
                # A writer that can't start is tried once more below.
                with contextlib.suppress(TankSaveError):
                    self._enqueue_locked()
            with self._cv:
                self._stop = True
                self._cv.notify_all()
            writer = self._writer
            if writer is None and not self._unchanged_locked():
                self._enqueue_locked()
        if writer is not None:
            # The writer drains the pending payload before it exits.
            writer.join(max(deadline - monotonic(), 0.0))
            if writer.is_alive():
                raise TimeoutError("water tank writer did not finish")
            atexit.unregister(self._flush_on_exit)
        self.flush(0.0)

    def _flush_on_exit(self) -> None:
        """Best-effort flush when the process exits. Never raises."""
        try:
            self.flush()
        except Exception as error:
            print(f"Water tank was not flushed on exit: {error}")

    def _maybe_save(self) -> None:
        """Queue a save at most every save_interval, and only when it moved.

        Runs on the render loop, so it only hands the payload to the writer.
        """
        with self._lock:
            if self._unchanged_locked():
                return
            if monotonic() - self._last_save < self.save_interval:
                return
            try:
                self._enqueue_locked()
            except TankSaveError as error:
                # The writer could not start, or this is after close(), when
                # saves are written here. The next save retries.
                print(error)

    def _state_key_locked(self) -> tuple:
        return (
            self._used_ml,
            self._refills,
            self.capacity_ml,
            self._legacy_suspect_settled,
            self._suspect_adjusted,
        )

    def _unchanged_locked(self) -> bool:
        return self._state_key_locked() == self._queued

    def _enqueue_locked(self) -> None:
        """
        Hand the current state to the writer. Caller holds ``_lock``.

        The payload is read and numbered under the same lock that guards every
        state change, so generations follow the order of the state they carry.
        The single pending slot only ever holds the newest payload. Once the
        writer has exited (after :meth:`close`), the payload is written here,
        still under ``_lock`` so these late writes stay in order. A failure
        there, or a writer that can't be started, raises
        :class:`TankSaveError`, and the next save tries again.
        """
        self._last_save = monotonic()
        if not self.state_path:
            return
        key = self._state_key_locked()
        used, refills, capacity, _legacy, _adjusted = key
        payload = {
            "used_ml": round(used, 3),
            "refills": refills,
            "capacity_ml": capacity,
            "legacy_suspect_settled": self._legacy_suspect_settled,
            "suspect_adjusted": self._suspect_adjusted,
        }
        self._queued = key
        with self._cv:
            if self._writer is None and not self._stop:
                writer = threading.Thread(
                    target=self._write_loop,
                    name="water-tank",
                    daemon=True,
                )
                try:
                    writer.start()
                except RuntimeError as error:
                    # Not written here instead: the render loop calls this,
                    # and a slow card would hold it up.
                    self._save_failed_locked(error)
                    raise TankSaveError(
                        f"Could not start the water tank writer: {error}"
                    ) from error
                self._writer = writer
                atexit.register(self._flush_on_exit)
            if self._writer is not None and not self._writer_done:
                self._generation += 1
                self._pending = (payload, key)
                self._cv.notify_all()
                return
        try:
            atomic_write_json(self.state_path, payload)
        except Exception as error:
            self._save_failed_locked(error)
            raise TankSaveError(
                f"Could not save water tank state to {self.state_path}: {error}"
            ) from error
        with self._cv:
            # The newest state is on disk, whatever the writer's last
            # attempt did, so flush() must not report that older failure,
            # nor wait on a generation a dead writer never finished.
            self._written = self._generation
            self._saved_generation = self._generation
            self._cv.notify_all()

    def _save_failed_locked(self, error: Exception) -> None:
        """Count a save that no writer took as finished but not on disk.

        ``flush()`` then reports it, until a later save lands. Caller holds
        ``_lock``, and no writer is running.
        """
        self._queued = None
        with self._cv:
            self._generation += 1
            self._written = self._generation
            self._write_error = error
            self._cv.notify_all()

    def _write_loop(self) -> None:
        """Write the newest pending payload atomically, one at a time."""
        try:
            while True:
                with self._cv:
                    while self._pending is None and not self._stop:
                        self._cv.wait()
                    if self._pending is None:
                        # Decided under the same lock enqueuers check, so
                        # nothing can land in the slot after this.
                        self._writer_done = True
                        return
                    payload, key = self._pending
                    generation = self._generation
                    self._pending = None
                self._write_one(payload, key, generation)
        finally:
            # Also on an unexpected crash, so later saves are written inline.
            # A crash leaves its generation, and any still pending, unwritten:
            # mark them finished but not saved, so flush() reports them
            # instead of waiting for good, and forget they were queued so the
            # next save writes them.
            with self._lock:
                with self._cv:
                    crashed = self._written < self._generation
                    self._pending = None
                    self._written = self._generation
                    self._writer_done = True
                    self._cv.notify_all()
                if crashed:
                    self._queued = None

    def _write_one(self, payload: dict, key: tuple, generation: int) -> None:
        path = self.state_path
        if path is None:
            # The writer is only started once a path exists. If it is gone,
            # there is nothing to write; record the generation so flush()
            # does not wait on a file that was never requested.
            with self._cv:
                self._written = generation
                self._saved_generation = generation
                self._cv.notify_all()
            return
        error: Optional[Exception] = None
        try:
            atomic_write_json(path, payload)
        except Exception as caught:
            error = caught
        if error is not None:
            # The previous file is still in place. Forget that this state
            # was queued, unless something newer has been since, so the next
            # save retries it.
            with self._lock:
                if self._queued == key:
                    self._queued = None
        with self._cv:
            self._written = generation
            if error is None:
                self._saved_generation = generation
            else:
                self._write_error = error
            self._cv.notify_all()
        if error is not None:
            with contextlib.suppress(Exception):  # e.g. stdout closed at exit
                print(f"Could not save water tank state to {self.state_path}: {error}")

    def _load(self) -> None:
        """Restore the used volume. A bad file is kept aside; ``.bak`` is next."""
        if not self.state_path:
            return

        def parse(payload):
            if not isinstance(payload, dict):
                raise ValueError(f"expected an object, got {type(payload).__name__}")
            used = float(payload.get("used_ml", 0.0))
            # json accepts NaN and Infinity; either would poison every later
            # calculation, so treat them like any other unreadable file.
            if not math.isfinite(used):
                raise ValueError(f"used_ml is not a finite number: {used}")
            return (
                used,
                int(payload.get("refills", 0)),
                payload.get("capacity_ml"),
                payload.get("legacy_suspect_settled") is True,
                payload.get("suspect_adjusted") is True,
            )

        loaded = load_with_backup(self.state_path, parse)
        if loaded is None:
            return
        (
            self._used_ml,
            self._refills,
            saved_capacity,
            self._legacy_suspect_settled,
            self._suspect_adjusted,
        ) = loaded
        # A value restored only from the backup is not in the main file yet,
        # so the next save has to write it. A capacity that differs from this
        # tank's is written on the next save too.
        if os.path.exists(self.state_path):
            self._queued = (
                self._used_ml,
                self._refills,
                saved_capacity,
                self._legacy_suspect_settled,
                self._suspect_adjusted,
            )

        # The flow sensor restarts at zero, so the restored volume becomes the
        # starting offset rather than a baseline against a lifetime total.
        self._baseline_ml = -self._used_ml
