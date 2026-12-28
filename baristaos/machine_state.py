"""Classify what the espresso machine is doing from its live sensor readings."""
import math
import threading
from time import localtime, monotonic
from typing import Any, Callable, Optional, Tuple

from baristaos.shot_history import ShotHistory
from baristaos.volume_guard import (
    SUSPECT_HOLD_SECONDS,
    SUSPECT_VOLUME_ML,
    reading_is_high,
)


class MachineState:
    """Machine state identifiers, with the label shown in the UI."""

    OFF = "off"
    HEATING = "heating"
    READY = "ready"
    BREWING = "brewing"
    STEAMING = "steaming"
    OVERPRESSURE = "overpressure"
    UNKNOWN = "unknown"

    # Written the way a barista would call it out, not the way the sensor
    # reads it.
    LABELS = {
        OFF: "Off",
        HEATING: "Heating",
        READY: "Ready for a shot",
        BREWING: "Shot running",
        STEAMING: "Steaming milk",
        OVERPRESSURE: "Pressure high. Check the pressurestat.",
        UNKNOWN: "No sensor reading",
    }

    # Rendered as a colour/severity band in the UI.
    SEVERITY = {
        OFF: "idle",
        HEATING: "warn",
        READY: "good",
        BREWING: "active",
        STEAMING: "active",
        OVERPRESSURE: "alert",
        UNKNOWN: "idle",
    }


class MachineStateClassifier:
    """
    Derive a single machine state from head pressure, boiler pressure and flow.

    The rules, in priority order:

    * a shot (``brewing``) needs brew-band head pressure and flow that has
      stayed above ``brew_flow_mls`` for ``flow_brew_debounce_seconds``, and
      the boiler already in the ready band when it opens (a running shot is
      not stopped by the boiler sagging under the draw). Head pressure with
      no flow is never a shot: on a heat exchanger that pressure climbs on
      its own while the machine heats;
    * flow while the boiler is still below ``ready_min_bar`` is the power-on
      fill. The state stays heating and no shot is opened. The water still
      counts in the tank, because the tank follows the flow meter, not the
      shot log;
    * a boiler that is not just low but *dropping fast* means steam is being
      drawn, which is what separates steaming from a cold-start heat-up;
    * boiler below ``ready_min_bar`` is heating, above ``ready_max_bar`` is an
      over-pressure warning, and in between is ready to brew. A cold boiler
      with the group already pressurized (the machine has left off) is
      heating too, not off.

    A state must persist for ``dwell_seconds`` before it is published, so a
    single noisy ADC sample cannot make the dashboard flicker between states.

    The render loop updates this from its own thread while Flask worker threads
    read :meth:`snapshot`, so both are guarded by a lock: a reader must never
    catch a half-applied state change, such as a new state carrying the
    previous state's start time.
    """

    # Below this the boiler is not being held at all: the machine is off.
    OFF_BAR = 0.15
    # Typical E61 shot: the pump reaches well past 2 bar at the group.
    # An idle heat exchanger sits here on static pressure too, so this
    # threshold is only a shot when flow is also moving.
    BREW_HEAD_BAR = 2.0
    # Still accepted by the constructor. Pump-level head pressure without
    # flow is not a shot.
    PUMP_HEAD_BAR = 4.5
    # Real shots on the Appartamento (history shots 75 and 76) move about
    # 1.0 to 1.4 ml/s, peaking at 1.36. Idle warm-up is 0.0 ml/s on every
    # sample. The power-on fill is 1.2 to 5.6 ml/s, so the rate alone cannot
    # separate a fill from a shot. 0.3 ml/s is above a dead meter and below
    # both a shot and the fill.
    BREW_FLOW_MLS = 0.3
    # The diagnostic log is 1 Hz. One sample above the threshold is a spike.
    # Flow has to still be moving about a second later. A real shot holds
    # that rate for half a minute; the fill is rejected by the cold boiler,
    # not by this window.
    FLOW_BREW_DEBOUNCE_SECONDS = 1.0
    # Off baseline on that trace is 0.0 bar at the head. Once the machine is
    # powered, static head sits at 2.1 to 2.4 bar while the boiler sensor is
    # still 0. 0.5 bar is above noise and below that idle head, so warm-up
    # is heating rather than off.
    MACHINE_ON_HEAD_BAR = 0.5
    # When a flow meter is attached, "water is moving" is this many pulses
    # inside the window — not a ml/s rate, so a calibration constant cannot
    # turn one noise edge into a shot. The 1 s block average stays on the
    # chart and in Home Assistant.
    BREW_PULSE_COUNT = 2
    BREW_PULSE_WINDOW = 1.0
    # Gaps longer than this are pauses: they stay out of the recorded seconds.
    FLOW_GAP_SECONDS = 1.0
    # Still accepted by the constructor. Head pressure after flow stops is
    # not a shot, so this window no longer keeps "Shot running" up.
    PRESSURE_HOLD_SECONDS = 5.0
    # How long a new state has to hold before it is published.
    DWELL_SECONDS = 0.8
    # Steam boiler idle band for a heat-exchanger machine.
    READY_MIN_BAR = 0.8
    READY_MAX_BAR = 1.6
    # Steam boiler pressure falling this fast (bar/second) means steam is
    # being drawn.
    STEAM_DROP_BAR_PER_S = 0.02
    # Still accepted by the constructor. Head pressure with no flow is
    # never a shot, so there is no flowless-shot clock to expire.
    MAX_FLOWLESS_BREW_SECONDS = 300.0
    # Recent pulls kept for the dashboard's duration strip. The persisted
    # log (shot_history.ShotHistory) is a separate, longer record.
    SHOT_HISTORY_MAX = 12
    # A saved shot has to have moved at least this much water. A backflush
    # and a short rinse fall under it.
    MIN_SHOT_ML = 5.0
    # A pump event shorter than this, whose head never reaches the bar
    # below, is a group flush. Shot 78 was 3.8 s at a peak of 2.73 bar.
    # It is logged and not saved. A short shot that actually reaches
    # brew pressure (peak at or above 3 bar) is still a shot.
    FLUSH_MAX_SECONDS = 5.0
    FLUSH_MAX_HEAD_BAR = 3.0
    # A gap longer than this between two brewing samples is a stalled
    # render loop, not a pause. A pause leaves the brewing candidate, so
    # the next pour does not bridge across it.
    STALL_GAP_SECONDS = 1.0
    # Head pressure at or below this means the group has vented. A new pull
    # after that is a new shot, not the rest of the previous one.
    SHOT_VENT_BAR = 0.5
    # How long a pause may last, after brewing has already ended, and still
    # be the same shot, as long as the head never vented. Covers a bloom
    # that outlasts the pressure-hold window.
    SHOT_MERGE_SECONDS = 10.0

    def __init__(
        self,
        off_bar: float = OFF_BAR,
        brew_head_bar: float = BREW_HEAD_BAR,
        pump_head_bar: float = PUMP_HEAD_BAR,
        brew_flow_mls: float = BREW_FLOW_MLS,
        flow_brew_debounce_seconds: float = FLOW_BREW_DEBOUNCE_SECONDS,
        machine_on_head_bar: float = MACHINE_ON_HEAD_BAR,
        brew_pulse_count: int = BREW_PULSE_COUNT,
        brew_pulse_window: float = BREW_PULSE_WINDOW,
        flow_gap_seconds: float = FLOW_GAP_SECONDS,
        ready_min_bar: float = READY_MIN_BAR,
        ready_max_bar: float = READY_MAX_BAR,
        steam_drop_bar_per_s: float = STEAM_DROP_BAR_PER_S,
        dwell_seconds: float = DWELL_SECONDS,
        pressure_hold_seconds: float = PRESSURE_HOLD_SECONDS,
        max_flowless_brew_seconds: float = MAX_FLOWLESS_BREW_SECONDS,
        shot_history: Optional[ShotHistory] = None,
        min_shot_ml: float = MIN_SHOT_ML,
        shot_vent_bar: float = SHOT_VENT_BAR,
        shot_merge_seconds: float = SHOT_MERGE_SECONDS,
    ):
        """
        Initialize the classifier.

        Args:
            off_bar: Boiler pressure below which the machine counts as off.
            brew_head_bar: Head pressure at/above which a shot may be in
                progress (needs flow, or very recent flow, to count).
            pump_head_bar: Accepted for compatibility. Pump-level head
                pressure without flow is not a shot.
            brew_flow_mls: Flow rate (ml/s) at/above which a shot is in
                progress when no flow meter is passing pulse times.
            brew_pulse_count: With a flow meter, pulses inside
                ``brew_pulse_window`` that mean water is moving.
            brew_pulse_window: Seconds those pulses are counted over.
            flow_gap_seconds: A gap between pulses longer than this is a
                pause and is left out of the recorded shot time.
            ready_min_bar: Bottom of the boiler's ready band.
            ready_max_bar: Top of the boiler's ready band.
            steam_drop_bar_per_s: Boiler fall rate that indicates steam use.
            dwell_seconds: How long a candidate state must hold before it is
                published, to suppress flicker from noisy samples.
            pressure_hold_seconds: Accepted for compatibility. Head pressure
                after the flow stops does not keep a shot running.
            max_flowless_brew_seconds: Accepted for compatibility. Head
                pressure with no flow is not a shot.
            shot_history: Optional log that receives each completed pull,
                including the pressure and flow curves sampled while it ran.
                None keeps the in-memory strip only. The log is updated
                outside this object's lock so a disk write cannot stall a
                reader of :meth:`snapshot`.
            min_shot_ml: Volume below which a pull is not saved. A flush can
                exceed this and still be dropped when the head never reached
                brew pressure.
            shot_vent_bar: Head pressure at or below which the group counts
                as vented, so the next flow starts a new shot.
            shot_merge_seconds: After brewing ends, how long flow may stay
                away and still continue the same shot, if the head has not
                vented.
        """
        if pump_head_bar < brew_head_bar:
            raise ValueError(
                "pump_head_bar must be at or above brew_head_bar "
                f"(got brew={brew_head_bar}, pump={pump_head_bar})"
            )

        self.off_bar = off_bar
        self.brew_head_bar = brew_head_bar
        self.pump_head_bar = pump_head_bar
        self.brew_flow_mls = brew_flow_mls
        self.flow_brew_debounce_seconds = flow_brew_debounce_seconds
        self.machine_on_head_bar = machine_on_head_bar
        self.brew_pulse_count = brew_pulse_count
        self.brew_pulse_window = brew_pulse_window
        self.flow_gap_seconds = flow_gap_seconds
        self.ready_min_bar = ready_min_bar
        self.ready_max_bar = ready_max_bar
        self.steam_drop_bar_per_s = steam_drop_bar_per_s
        self.dwell_seconds = dwell_seconds
        self.pressure_hold_seconds = pressure_hold_seconds
        self.max_flowless_brew_seconds = max_flowless_brew_seconds
        self.shot_history = shot_history
        # Status server sets this so a profile switch can wait until the
        # open shot is saved. None keeps the classifier free of that module.
        self.on_shot_closed: Optional[Callable[[bool], None]] = None
        # Called with the millilitres of a saved shot whose volume is
        # suspect, so the tank can take that water back out.
        self.on_suspect_shot: Optional[Callable[[float], object]] = None
        self.min_shot_ml = min_shot_ml
        self.shot_vent_bar = shot_vent_bar
        self.shot_merge_seconds = shot_merge_seconds

        self._lock = threading.Lock()
        self.state: str = MachineState.UNKNOWN
        self._state_since: float = monotonic()
        # When the machine last came on, for the heat-soak timer. None while
        # it is off, or before a boiler reading has shown it on.
        self._on_since: Optional[float] = None
        self._candidate: Optional[str] = None
        self._candidate_since: float = 0.0

        self._last_boiler: Optional[float] = None
        self._last_boiler_time: Optional[float] = None
        self._boiler_rate: float = 0.0

        # Last time real water movement was seen. Starts infinitely in the
        # past: static pressure present at start-up must not read as brewing.
        self._last_flow_at = float("-inf")
        self._flow_above_since: Optional[float] = None
        self._flow_from_pulses = False

        self._shot_start: Optional[float] = None
        self._shot_seconds: float = 0.0
        self._shot_ml: float = 0.0
        # Reference sample for accumulating flowing time/volume into the
        # open shot. Advancing it on non-flowing ticks is what keeps pauses
        # out of the recorded duration.
        self._shot_prev: Optional[float] = None
        self._shot_prev_ml: float = 0.0
        self._shot_peak_head: Optional[float] = None
        # Highest head seen while flow is up, before the shot actually opens.
        # The debounce window is part of the pour. Idle pressure must not
        # stay here once the flow stops.
        self._pending_peak_head: Optional[float] = None
        self._flow_onset_at: Optional[float] = None
        # Set when brewing ends but the head is still charged, so a bloom
        # can continue this same pull instead of starting another.
        self._shot_suspended_at: Optional[float] = None
        self._shot_head_vented = False
        # open() runs after a commit of the pull that just closed, so it
        # cannot wipe the record it is about to save. The usual case opens
        # immediately, before the first curve sample.
        self._open_after = False
        self._deferred_sample: Optional[tuple] = None
        # Set when a flow meter is feeding this classifier. Shot seconds and
        # millilitres then come from pulse timestamps, not the 1 s average.
        self._flow_sensor: Any = None
        # Lifetime ml from the same pulse read as the shot that just closed.
        self._meter_total_ml: Optional[float] = None
        self._shot_pulse_from: Optional[float] = None
        # Newest pulse a closed pull has counted. A vent closes a pull at
        # once, so the next one can open inside the gate window; its
        # back-dated start must not count that water again.
        self._pulses_claimed_at: Optional[float] = None
        # Last brewing sample, so a stalled loop can be told from a pause.
        self._brew_sample_at: Optional[float] = None
        self._last_shot: Optional[dict] = None
        # Live "this volume cannot be an espresso" flag. While a pull is
        # open it describes that pull only, latched once the pour has held
        # high; between pulls it is the last saved shot's flag.
        self._high_flow_since: Optional[float] = None
        self._open_held_high = False
        self._last_shot_suspect = False
        self._volume_suspect = False
        # Newest last; a short memory of recent pulls so the dashboard can
        # show whether the machine (or the grinder) is drifting.
        self._shot_history: list[dict] = []
        # When each of those ran, as monotonic (start, end), so the water
        # chart can tell a shot's water from a flush.
        self._shot_spans: list[Tuple[float, float]] = []
        # How far back to keep them. The status server sets its chart window.
        self.shot_span_seconds = 0.0
        # When the last pull closed, saved or not: the next span starts after.
        self._pull_closed_at: Optional[float] = None

        # Daily tally behind the dashboard's "N pulls · X ml today" line.
        # Restored from the shot log so a restart does not zero a day that
        # already has pulls. Local midnight still starts a fresh tally.
        self._today_stamp = localtime()[:3]
        self._shots_today = 0
        self._ml_today = 0.0
        self._omitted_ml_today = 0.0
        self._restore_today_from_history()

    def update(
        self,
        head_bar: Optional[float],
        boiler_bar: Optional[float],
        flow_mls: Optional[float] = 0.0,
        total_ml: Optional[float] = 0.0,
        flow_sensor=None,
    ) -> str:
        """
        Feed one sample and return the current published state.

        Args:
            head_bar: Brew head pressure in bar, or None if not fitted.
            boiler_bar: Boiler pressure in bar, or None if not fitted.
            flow_mls: Current flow rate in millilitres per second, or None
                when that read failed.
            total_ml: Lifetime volume in millilitres, used for the shot timer
                when no flow meter is attached, or None when that read failed.
            flow_sensor: Flow meter whose pulse timestamps time the shot.
                The 1 s ``flow_mls`` value is still sampled onto the curve.
        """
        now = monotonic()
        if self.shot_history is not None and self.shot_history.observe_clock():
            shots, ml, omitted = self.shot_history.totals_on_local_day(localtime()[:3])
            with self._lock:
                self._today_stamp = localtime()[:3]
                self._shots_today = shots
                self._ml_today = ml
                self._omitted_ml_today = omitted
        reported_flow = flow_mls
        flow_stopped = self._flow_stopped(now, flow_sensor, reported_flow)
        self._meter_total_ml = None
        # Pulses only count on a sample that carries the meter. A failed flow
        # read passes none, and a flag left over from the last good sample
        # would keep static head pressure reading as a shot for good.
        self._flow_from_pulses = False
        if flow_sensor is not None:
            self._flow_sensor = flow_sensor
            flow_mls = self._gate_flow(now, flow_mls)
        # "commit" / "abandon" once a pull closes, applied after the lock so
        # the history file is not written while readers wait on it.
        outcome = None
        flow_known = flow_mls is not None and total_ml is not None
        with self._lock:
            self._open_after = False
            self._deferred_sample = None
            # A failed flow read must not look like a lifetime total of 0:
            # the next good sample would then count the whole shot again.
            if flow_mls is None:
                flow_mls = 0.0
            if total_ml is None:
                total_ml = self._shot_prev_ml
            self._roll_day_if_needed()
            self._update_boiler_rate(boiler_bar, now)
            self._note_pending_peak(head_bar, flow_mls, now)
            self._note_shot_head(head_bar, flow_mls, flow_stopped)
            if self._suspension_ended(now, flow_mls, flow_known):
                outcome = self._take_shot_outcome(now)
                self._clear_open_shot()
            candidate = self._classify(head_bar, boiler_bar, flow_mls, now)

            if candidate != self._candidate:
                self._candidate = candidate
                self._candidate_since = now

            # Publish a new state only once the candidate has held long enough.
            # Brewing is published immediately: a shot timer that starts a
            # second late is worse than an occasional false start.
            # A measured vent with the water stopped ends the pull at once.
            # Waiting out the dwell would let the next pull start inside it
            # and join this one.
            promote = (
                candidate == MachineState.BREWING
                or now - self._candidate_since >= self.dwell_seconds
                or self._vented_while_brewing(head_bar, flow_stopped)
            )
            if promote and candidate != self.state:
                change = self._on_state_change(
                    candidate,
                    now,
                    total_ml,
                    head_bar,
                    flow_mls,
                    flow_known,
                    defer_open=outcome is not None,
                )
                if change is not None:
                    outcome = change

            self._note_power(boiler_bar, now)

            # Tracked against the candidate, not the published state: once the
            # pump stops, BREWING is still published while the line drains,
            # and counting through that window would inflate every recorded
            # shot. Flowing time is accumulated from sample to sample rather
            # than subtracted from a fixed start, so a pause with the line
            # still charged (flow resumes within the hold window) adds no
            # phantom seconds or volume either.
            if candidate == MachineState.BREWING and self._shot_start is not None:
                if (
                    flow_known
                    and flow_mls >= self.brew_flow_mls
                    and self._shot_prev is not None
                ):
                    self._shot_seconds += now - self._shot_prev
                    self._shot_ml = max(
                        self._shot_ml + (total_ml - self._shot_prev_ml), 0.0
                    )
                if flow_known:
                    self._shot_prev = now
                    self._shot_prev_ml = total_ml
                elif self._shot_prev is not None:
                    # Keep the volume baseline. Advance the clock so the
                    # outage is not later counted as flowing time.
                    self._shot_prev = now
                self._bridge_stall(now)
                self._sample_open_shot(
                    now,
                    head_bar,
                    boiler_bar,
                    reported_flow if flow_known and reported_flow is not None else 0.0,
                )
                self._brew_sample_at = now
            else:
                self._end_brew_tick(now)
                if (
                    self._shot_start is not None
                    and flow_known
                    and self._shot_prev is not None
                ):
                    # Brewing has ended (or is about to) and the pull is still
                    # open. Advance the baseline so the pause is not counted as
                    # flowing time when water moves again.
                    self._shot_prev = now
                    self._shot_prev_ml = total_ml

            if self._shot_pulse_from is not None:
                self._shot_seconds, self._shot_ml = self._measure_pulses(now)
            self._note_volume_suspect(now, head_bar, reported_flow)

            state = self.state

        self._close_recorded_shot(outcome)
        if self._open_after and self.shot_history is not None:
            self.shot_history.open()
            if self._deferred_sample is not None:
                self.shot_history.sample(*self._deferred_sample)
        return state

    def _note_power(self, boiler_bar: Optional[float], now: float) -> None:
        """Start the machine-on clock on leaving off, and clear it on off.

        Every other change of state leaves it running: a shot, a flush,
        steaming, and a sensor gap that reads as unknown. Starting it needs
        a boiler reading, because without one the state is ready even with
        the machine switched off.
        """
        if self.state == MachineState.OFF:
            self._on_since = None
        elif (
            self._on_since is None
            and self.state != MachineState.UNKNOWN
            and boiler_bar is not None
        ):
            self._on_since = now

    def _restore_today_from_history(self) -> None:
        """Set the daily tally from shots stamped on the current local day."""
        if self.shot_history is None:
            return
        shots, ml, omitted = self.shot_history.totals_on_local_day(self._today_stamp)
        self._shots_today = shots
        self._ml_today = ml
        self._omitted_ml_today = omitted

    def close_open_pull(self) -> None:
        """Commit a qualifying open pull, or abandon one that is not a shot.

        Called on shutdown, and before a refill zeros the tank, so a pull
        in progress is not dropped. The curve is detached before the lock
        is released: the commit happens after, and a pull that starts in
        that gap must not replace the curve being saved.
        """
        now = monotonic()
        self._meter_total_ml = None
        with self._lock:
            if self._shot_start is None:
                outcome = None
                opened = None
            else:
                self._cover_to(now)
                outcome = self._take_shot_outcome(now)
                self._clear_open_shot()
                opened = (
                    None if self.shot_history is None else self.shot_history.detach()
                )
        self._close_recorded_shot(outcome, opened)

    def _roll_day_if_needed(self) -> None:
        """Reset the daily tally once the wall clock crosses local midnight."""
        today = localtime()[:3]
        if today != self._today_stamp:
            self._today_stamp = today
            self._shots_today = 0
            self._ml_today = 0.0
            self._omitted_ml_today = 0.0

    def _update_boiler_rate(self, boiler_bar: Optional[float], now: float) -> None:
        """Track the boiler's rate of change (bar/s) with light smoothing."""
        if boiler_bar is None:
            return
        last_boiler = self._last_boiler
        last_time = self._last_boiler_time
        if last_time is not None and last_boiler is not None:
            elapsed = now - last_time
            if elapsed >= 0.25:  # ignore sub-quarter-second gaps: too noisy
                rate = (boiler_bar - last_boiler) / elapsed
                self._boiler_rate += (rate - self._boiler_rate) * 0.4
                self._last_boiler = boiler_bar
                self._last_boiler_time = now
        else:
            self._last_boiler = boiler_bar
            self._last_boiler_time = now

    def _classify(
        self,
        head_bar: Optional[float],
        boiler_bar: Optional[float],
        flow_mls: float,
        now: float,
    ) -> str:
        if head_bar is None and boiler_bar is None:
            return MachineState.UNKNOWN

        sustained = self._flow_is_sustained(flow_mls, now)
        head_brewing = head_bar is not None and head_bar >= self.brew_head_bar
        # A boiler that is not fitted does not block a shot. A boiler that
        # is fitted and still below ready pressure does: that is warm-up
        # or the power-on fill, not a shot. Only for opening one: a shot
        # already running keeps going while the boiler sags under the draw.
        # A held pull is the same shot, so its resume skips the gate too.
        boiler_ready = (
            boiler_bar is None
            or boiler_bar >= self.ready_min_bar
            or self.state == MachineState.BREWING
            or self._held_pull_open(now)
        )
        # Head pressure on its own is never a shot. The power-on fill has
        # real flow and a few bar at the head, but the boiler is still cold.
        if sustained and head_brewing and boiler_ready:
            self._last_flow_at = now
            return MachineState.BREWING

        return self._thermal(boiler_bar, head_bar, flow_mls)

    def _flow_is_sustained(self, flow_mls: float, now: float) -> bool:
        """True once flow has stayed above the threshold for the debounce.

        A meter already required two pulses inside one second. That is the
        debounce for the pulse path. The one-second hold is for the plain
        flow_rate_mls number, which a 1 Hz status log can spike once.
        """
        if self._flow_from_pulses:
            if self._flow_above_since is None:
                self._flow_above_since = now - self.flow_brew_debounce_seconds
            return True
        if flow_mls >= self.brew_flow_mls:
            if self._flow_above_since is None:
                self._flow_above_since = now
            return (now - self._flow_above_since) >= self.flow_brew_debounce_seconds
        self._flow_above_since = None
        return False

    def _thermal(
        self,
        boiler_bar: Optional[float],
        head_bar: Optional[float],
        flow_mls: float,
    ) -> str:
        """Classify when no shot is running.

        A cold boiler with the group already pressurized, or with the pump
        moving water, means the machine has left off and is heating. That
        is the warm-up and the power-on fill.
        """
        powered = flow_mls >= self.brew_flow_mls or (
            head_bar is not None and head_bar >= self.machine_on_head_bar
        )
        if boiler_bar is None:
            # No boiler is fitted. High head with no flow is not a shot and
            # not a warm-up; the boiler reading is what makes warm-up.
            return MachineState.READY

        if boiler_bar < self.off_bar and not powered:
            return MachineState.OFF

        if (
            boiler_bar >= self.off_bar
            and self._boiler_rate <= -self.steam_drop_bar_per_s
        ):
            return MachineState.STEAMING

        if boiler_bar < self.ready_min_bar:
            return MachineState.HEATING

        if boiler_bar > self.ready_max_bar:
            return MachineState.OVERPRESSURE

        return MachineState.READY

    def _note_pending_peak(
        self, head_bar: Optional[float], flow_mls: float, now: float
    ) -> None:
        """Remember head pressure during the flow debounce, before a shot opens.

        Keyed off the flow reading. The pulse path does not clear
        ``_flow_above_since``, so that field cannot decide this.
        The same window is when the flush clock starts.
        """
        if self._shot_start is not None:
            return
        if flow_mls < self.brew_flow_mls:
            self._pending_peak_head = None
            self._flow_onset_at = None
            return
        if self._flow_onset_at is None:
            self._flow_onset_at = now
        if head_bar is None:
            return
        if self._pending_peak_head is None or head_bar > self._pending_peak_head:
            self._pending_peak_head = head_bar

    def _note_shot_head(
        self, head_bar: Optional[float], flow_mls: float, flow_stopped: bool
    ) -> None:
        """Track the peak, and whether the group has vented, for the open pull.

        A vent is a low head with the water stopped. One low sample while
        the meter still counts is a glitch, not a vent: it must not stop a
        later pause from holding. The flush peak needs flow too: pressure
        after the pump has stopped is not part of the pour.

        Only a reading marks a vent. A missing one leaves the flag as it
        was: one dropped sample would otherwise stop every later pause in
        the pull from holding. A hold with no readings still ends when the
        merge window runs out.
        """
        if self._shot_start is None:
            return
        if head_bar is None:
            return
        if head_bar <= self.shot_vent_bar:
            if flow_stopped:
                self._shot_head_vented = True
            return
        if flow_mls < self.brew_flow_mls:
            return
        if self._shot_peak_head is None or head_bar > self._shot_peak_head:
            self._shot_peak_head = head_bar

    def _vented_while_brewing(
        self, head_bar: Optional[float], flow_stopped: bool
    ) -> bool:
        """True on a measured vent while Brewing is still published.

        Only a reading counts. A failed head read is not a vent here, so a
        dropped sample cannot split a pull. Nor is a low head while the
        meter still counts: the pour goes on, and the dwell decides.
        """
        return (
            self.state == MachineState.BREWING
            and self._shot_start is not None
            and head_bar is not None
            and head_bar <= self.shot_vent_bar
            and flow_stopped
        )

    def _flow_stopped(
        self, now: float, flow_sensor: Any, flow_mls: Optional[float]
    ) -> bool:
        """True when this sample's meter shows the water has stopped.

        With pulses: none for as long as one pulse takes at the brew flow
        threshold, so the rate since the last one is below it. The pulse
        gate takes a full window to clear, longer than the dwell. Without
        a meter, the reported rate. A failed read confirms nothing.
        """
        if flow_sensor is not None:
            quiet = 1000.0 / flow_sensor.pulses_per_liter / self.brew_flow_mls
            last = flow_sensor.last_pulse_at(now)
            return last is None or now - last > quiet
        return flow_mls is not None and flow_mls < self.brew_flow_mls

    def _held_pull_open(self, now: float) -> bool:
        """True while a paused pull that has not vented can still continue."""
        if self._shot_suspended_at is None or self._shot_start is None:
            return False
        if self._shot_head_vented:
            return False
        return now - self._shot_suspended_at <= self.shot_merge_seconds

    def _resume_continues(self, now: float, flow_mls: float, flow_known: bool) -> bool:
        """True when this sample is the rest of a pull that has not vented."""
        if not self._held_pull_open(now):
            return False
        return bool(flow_known and flow_mls >= self.brew_flow_mls)

    def _suspension_ended(self, now: float, flow_mls: float, flow_known: bool) -> bool:
        """True when a paused pull should be saved or dropped on this sample."""
        if self._shot_suspended_at is None:
            return False
        if self._resume_continues(now, flow_mls, flow_known):
            return False
        if self._shot_head_vented:
            return True
        return now - self._shot_suspended_at > self.shot_merge_seconds

    def _can_defer_close(self, head_bar: Optional[float]) -> bool:
        """Keep the pull open across a pause that has not vented the head."""
        return (
            self._shot_start is not None
            and not self._shot_head_vented
            and head_bar is not None
            and head_bar > self.shot_vent_bar
        )

    def _begin_shot(
        self, now: float, total_ml: float, head_bar: Optional[float]
    ) -> None:
        self._shot_start = now
        self._shot_seconds = 0.0
        self._shot_ml = 0.0
        self._shot_prev = now
        self._shot_prev_ml = total_ml
        peak = head_bar
        if self._pending_peak_head is not None and (
            peak is None or self._pending_peak_head > peak
        ):
            peak = self._pending_peak_head
        self._pending_peak_head = None
        self._shot_peak_head = peak
        self._shot_head_vented = head_bar is not None and (
            head_bar <= self.shot_vent_bar
        )
        self._shot_suspended_at = None
        self._shot_pulse_from = None
        self._brew_sample_at = None
        self._open_held_high = False
        if self._flow_sensor is not None:
            # The pulses that opened the gate are already behind this sample.
            start = now - self.brew_pulse_window
            claimed = self._pulses_claimed_at
            if claimed is not None and claimed >= start:
                # Only pulses after the last pull's: flowing_seconds and
                # count_before both treat ``start`` as inclusive.
                start = math.nextafter(claimed, math.inf)
            self._shot_pulse_from = start

    def _clear_open_shot(self) -> None:
        self._shot_start = None
        self._shot_prev = None
        self._shot_seconds = 0.0
        self._shot_ml = 0.0
        self._shot_peak_head = None
        self._shot_head_vented = False
        self._shot_suspended_at = None
        self._shot_pulse_from = None
        self._brew_sample_at = None
        self._flow_onset_at = None

    def _flush_seconds(self) -> float:
        """How long this pump event ran, including the debounce before open.

        Saved ``seconds`` stay the shot timer. The flush rule uses the
        whole event, so a five-second pour is not dropped for the one
        second it spent waiting to open.
        """
        # Pulse totals already start at the pulse boundary, which is
        # before the shot opens. Adding the pre-open gap again would
        # count that stretch twice.
        if self._shot_pulse_from is not None:
            return self._shot_seconds
        onset = self._flow_onset_at
        start = self._shot_start
        if onset is None or start is None:
            return self._shot_seconds
        return self._shot_seconds + max(0.0, start - onset)

    @property
    def shot_is_open(self) -> bool:
        """True while a pull is in progress, including one not yet saved."""
        with self._lock:
            return self._shot_start is not None

    def _gate_flow(self, now: float, flow_mls: Optional[float]) -> Optional[float]:
        """Turn the pulse window into the boolean the state machine already uses.

        Enough pulses count as flow even while the 1 s average is still
        zero. Once the pulses stop, the average is ignored so it cannot
        keep the timer running.
        """
        sensor = self._flow_sensor
        if sensor is None:
            self._flow_from_pulses = False
            return flow_mls
        window = self.brew_pulse_window
        claimed = self._pulses_claimed_at
        if claimed is not None and now - claimed < window:
            # A closed pull's last pulses cannot open the next one.
            window = now - claimed
        flowing = sensor.pulses_within(now, window) >= self.brew_pulse_count
        self._flow_from_pulses = flowing
        if not flowing:
            return 0.0 if flow_mls is not None else None
        if flow_mls is None:
            return self.brew_flow_mls
        return max(flow_mls, self.brew_flow_mls)

    def _measure_pulses(self, now: float) -> tuple[float, float]:
        sensor = self._flow_sensor
        start = self._shot_pulse_from
        if sensor is None or start is None:
            return self._shot_seconds, self._shot_ml
        pulses = sensor.pulses
        count = pulses - sensor.count_before(start)
        if count < 0:
            count = 0
        ml = count * 1000.0 / sensor.pulses_per_liter
        # Same pulse read as ``ml``, so a discount can move the tank to
        # this total instead of the older snapshot the render tick stored.
        self._meter_total_ml = pulses * 1000.0 / sensor.pulses_per_liter
        seconds = sensor.flowing_seconds(start, now, self.flow_gap_seconds)
        return seconds, ml

    def _end_brew_tick(self, now: float) -> None:
        """Cover a stall that ended on this tick, then forget the brew marker.

        The pause after this observation must not be painted into the curve.
        Once the marker is cleared, a later close cannot recover the stall.
        """
        if (
            self._brew_sample_at is not None
            and now - self._brew_sample_at > self.STALL_GAP_SECONDS
        ):
            self._cover_to(now)
        self._brew_sample_at = None

    def _cover_to(self, now: float) -> None:
        """Bring the curve up to the last pulse after a stalled loop.

        Runs on the first sample after brewing, which is the one that
        lands after a stall straddling the end of the pour (shot 78), and
        when the process closes an open pull. A pause has already cleared
        the brewing marker, so it is not painted in.
        """
        if (
            self.shot_history is None
            or self._shot_start is None
            or self._brew_sample_at is None
            or now - self._brew_sample_at <= self.STALL_GAP_SECONDS
        ):
            return
        sensor = self._flow_sensor
        end = None
        if sensor is not None:
            # The pump stopped somewhere inside the stall. The last pulse
            # says where; holding the reading out to ``now`` would draw
            # flow over the seconds after the pour.
            end = sensor.last_pulse_at(now)
            if end is None or end <= self._brew_sample_at:
                return
            elapsed = end - self._shot_start
        else:
            elapsed = now - self._shot_start
        self.shot_history.bridge_stall(elapsed)
        self.shot_history.extend_to(elapsed, end)

    def _bridge_stall(self, now: float) -> None:
        """Fill a hole left when the render loop stalled mid-shot.

        Only when the previous sample was already brewing. A pause drops
        out of that candidate, so the gap it leaves in the curve stays.
        """
        if (
            self.shot_history is None
            or self._shot_start is None
            or self._brew_sample_at is None
            or now - self._brew_sample_at <= self.STALL_GAP_SECONDS
        ):
            return
        self.shot_history.bridge_stall(now - self._shot_start)

    def _is_flush(self) -> bool:
        peak = self._shot_peak_head
        return (
            peak is not None
            and self._flush_seconds() < self.FLUSH_MAX_SECONDS
            and peak < self.FLUSH_MAX_HEAD_BAR
        )

    def _note_volume_suspect(self, now: float, head_bar, flow_mls) -> None:
        """Set the live flag from the open pour, or from the last saved shot.

        A suspect earlier shot must not mark a new pour as suspect: once the
        scale is fixed, the next shot would read "?" for no reason.
        """
        if reading_is_high(flow_mls, head_bar):
            if self._high_flow_since is None:
                self._high_flow_since = now
            held = now - self._high_flow_since >= SUSPECT_HOLD_SECONDS
        else:
            self._high_flow_since = None
            held = False
        if self._shot_start is None:
            self._open_held_high = False
            self._volume_suspect = self._last_shot_suspect
            return
        if held:
            self._open_held_high = True
        self._volume_suspect = bool(
            self._open_held_high or self._shot_ml > SUSPECT_VOLUME_ML
        )

    def _qualifies(self) -> bool:
        """True when the open pull ran long enough, with water and pressure."""
        peak = self._shot_peak_head
        return (
            self._shot_seconds >= 2.0
            and self._shot_ml >= self.min_shot_ml
            and peak is not None
            and peak >= self.brew_head_bar
        )

    def _open_span_start(self) -> float:
        """When the open pull's water started, before the shot itself opened.

        The first water runs while the group is still under brew pressure.
        It flows straight into the shot, so it belongs to it. It never
        reaches back into the shot or flush before.
        """
        starts = [
            start
            for start in (self._shot_start, self._shot_pulse_from, self._flow_onset_at)
            if start is not None
        ]
        start = min(starts, default=monotonic())
        if self._shot_pulse_from is not None and self._flow_onset_at is not None:
            # Flow is only noticed once a window of pulses is behind it.
            start = min(start, self._flow_onset_at - self.brew_pulse_window)
        if self._pull_closed_at is not None:
            start = max(start, self._pull_closed_at)
        return start

    def shot_spans(self) -> list[Tuple[float, float]]:
        """Monotonic (start, end) of the recent shots, oldest first.

        A pull that is still running counts as a shot, as the state label
        says, and has no end yet. Once its water has stopped it counts only
        if it would be saved, so a flush does not wait for the merge window.
        """
        with self._lock:
            spans = list(self._shot_spans)
            if self._shot_start is not None and (
                self.state == MachineState.BREWING
                or (self._qualifies() and not self._is_flush())
            ):
                spans.append((self._open_span_start(), math.inf))
            return spans

    def _take_shot_outcome(self, now: float) -> tuple:
        """Decide whether the open pull is a shot. Does not clear it."""
        span = (self._open_span_start(), now)
        self._pull_closed_at = now
        if self._shot_pulse_from is not None:
            self._shot_seconds, self._shot_ml = self._measure_pulses(now)
            sensor = self._flow_sensor
            last = None if sensor is None else sensor.last_pulse_at(now)
            if last is not None:
                self._pulses_claimed_at = last
        peak = self._shot_peak_head
        if not self._qualifies():
            return ("abandon",)
        if self._is_flush() and peak is not None:
            print(
                "Group flush, not saved as a shot: "
                f"{self._shot_seconds:.1f} s, peak head {peak:.2f} bar"
            )
            return ("abandon",)
        self._last_shot = {
            "seconds": round(self._shot_seconds, 1),
            "ml": round(self._shot_ml, 1),
        }
        self._shot_history.append(self._last_shot)
        if len(self._shot_history) > self.SHOT_HISTORY_MAX:
            del self._shot_history[: len(self._shot_history) - self.SHOT_HISTORY_MAX]
        self._shot_spans.append(span)
        oldest = now - self.shot_span_seconds
        self._shot_spans = [kept for kept in self._shot_spans if kept[1] >= oldest]
        self._shots_today += 1
        suspect = (
            self.shot_history is not None
            and self.shot_history.open_volume_suspect(self._shot_ml)
        )
        self._last_shot_suspect = bool(suspect)
        if suspect:
            self._omitted_ml_today += self._shot_ml
        else:
            self._ml_today += self._shot_ml
        return ("commit", self._last_shot["seconds"], self._last_shot["ml"])

    def _on_state_change(
        self,
        new_state: str,
        now: float,
        total_ml: float,
        head_bar: Optional[float],
        flow_mls: float,
        flow_known: bool,
        defer_open: bool = False,
    ) -> Optional[tuple]:
        """Enter a new state, opening or closing the shot timer as needed.

        Returns ``("commit", seconds, ml)`` or ``("abandon",)`` when a pull
        closes, so the caller can persist it after releasing the lock.
        A pause that leaves the head charged does not close yet: flow
        returning inside the merge window continues the same pull.
        """
        outcome = None
        if new_state == MachineState.BREWING:
            if self._resume_continues(now, flow_mls, flow_known):
                self._shot_suspended_at = None
            else:
                self._begin_shot(now, total_ml, head_bar)
                if defer_open:
                    # The previous pull is committed after this lock. Opening
                    # now would make that commit save the new pull instead.
                    self._open_after = self.shot_history is not None
                elif self.shot_history is not None:
                    self.shot_history.open()
        elif self.state == MachineState.BREWING:
            if self._can_defer_close(head_bar):
                self._shot_suspended_at = now
            else:
                self._cover_to(now)
                outcome = self._take_shot_outcome(now)
                self._clear_open_shot()

        self.state = new_state
        self._state_since = now
        return outcome

    def _sample_open_shot(
        self,
        now: float,
        head_bar: Optional[float],
        boiler_bar: Optional[float],
        flow_mls: float,
    ) -> None:
        """Hand the current reading to the log, if a pull is open.

        Elapsed time is wall time from the start of the pull, pauses
        included, so the curve shows a real pressure profile. The recorded
        duration stays the flowing time only.
        """
        if self.shot_history is None or self._shot_start is None:
            return
        elapsed = now - self._shot_start
        # The pulse gate stays open for a window after the last pulse, so
        # with a meter that pulse says when the water stopped, not ``now``.
        sensor = self._flow_sensor
        water_at = None if sensor is None else sensor.last_pulse_at(now)
        sample = (elapsed, head_bar, boiler_bar, flow_mls, water_at)
        if self._open_after:
            self._deferred_sample = sample
            return
        self.shot_history.sample(*sample)

    def _close_recorded_shot(self, outcome: Optional[tuple], opened=None) -> None:
        """Persist or drop the pull that just closed. No-op otherwise.

        ``opened`` is a curve already detached from the history. Passing
        it keeps a pull that started since the close from being saved in
        its place.
        """
        if self.shot_history is None or not outcome:
            return
        saved = False
        stored = None
        if outcome[0] == "commit":
            # The log may be a couple of megabytes. Writing it here would
            # freeze the shot timer on the committing sample.
            stored = self.shot_history.commit(
                outcome[1], outcome[2], wait=False, opened=opened
            )
            saved = stored is not None
            if stored is not None:
                self._apply_final_suspect(stored)
        elif opened is None:
            self.shot_history.abandon()
        suspect_callback = self.on_suspect_shot
        if (
            stored is not None
            and stored.get("volume_suspect") is True
            and suspect_callback is not None
        ):
            suspect_callback(float(stored["ml"]))
        callback = self.on_shot_closed
        if callback is not None:
            callback(saved)

    def _apply_final_suspect(self, stored: dict) -> None:
        """Match the daily tally to the curve ``finish`` actually saved.

        The flag set at close can miss a reading that still sat in
        ``latest``. ``finish`` appends it, and the saved record is then
        suspect while the tally and the idle flag still say it is not.
        """
        final = stored.get("volume_suspect") is True
        try:
            ml = float(stored.get("ml") or 0.0)
        except (TypeError, ValueError):
            return
        with self._lock:
            if final != self._last_shot_suspect:
                if final:
                    self._ml_today = max(0.0, self._ml_today - ml)
                    self._omitted_ml_today += ml
                else:
                    self._omitted_ml_today = max(0.0, self._omitted_ml_today - ml)
                    self._ml_today += ml
                self._last_shot_suspect = final
            if self._shot_start is None:
                self._volume_suspect = final

    @property
    def meter_total_ml(self) -> Optional[float]:
        """Lifetime ml from the pulse read that measured the closing shot."""
        return self._meter_total_ml

    @property
    def label(self) -> str:
        with self._lock:
            return MachineState.LABELS[self.state]

    @property
    def severity(self) -> str:
        with self._lock:
            return MachineState.SEVERITY[self.state]

    @property
    def since_seconds(self) -> float:
        """Seconds the machine has been in the current state."""
        with self._lock:
            return monotonic() - self._state_since

    @property
    def on_seconds(self) -> Optional[float]:
        """Seconds since the machine came on, or None when off or unknown.

        A machine already on at start-up counts from its first reading: how
        long it had been on before that cannot be known.
        """
        with self._lock:
            return self._on_seconds_locked()

    def _on_seconds_locked(self) -> Optional[float]:
        """``on_seconds``, for a caller that already holds the lock."""
        if self._on_since is None or self.state == MachineState.UNKNOWN:
            return None
        return monotonic() - self._on_since

    @property
    def boiler_rate(self) -> float:
        """Smoothed boiler pressure change in bar per second."""
        with self._lock:
            return self._boiler_rate

    def snapshot(self) -> dict:
        """
        Serialisable view of the current state for the web API.

        Built under the lock and from a single read of each field, so the
        state, its age and the shot always describe the same moment.
        """
        return self.snapshot_with_on_seconds()[0]

    def snapshot_with_on_seconds(self) -> Tuple[dict, Optional[float]]:
        """``snapshot()`` and ``on_seconds``, read under one lock.

        Read one after the other, a change of state between them could pair
        an off machine with a running heat-soak timer.
        """
        with self._lock:
            # The tally rolls in update() while samples flow, but a stalled
            # render loop (or a quiet machine) must not serve yesterday's
            # count after midnight — roll on read as well.
            self._roll_day_if_needed()
            state = self.state
            shot = None
            if state == MachineState.BREWING and self._shot_start is not None:
                shot = {
                    "seconds": round(self._shot_seconds, 1),
                    "ml": round(self._shot_ml, 1),
                }
            snapshot = {
                "state": state,
                "label": MachineState.LABELS[state],
                "severity": MachineState.SEVERITY[state],
                "since_seconds": round(monotonic() - self._state_since, 1),
                "boiler_rate": round(self._boiler_rate, 3),
                # What the page counts the warm-up between.
                "off_bar": self.off_bar,
                "ready_min_bar": self.ready_min_bar,
                "ready_max_bar": self.ready_max_bar,
                # Below this the page calls it water running, not a shot.
                # Rounded as the head reading it is compared with is.
                "brew_head_bar": round(self.brew_head_bar, 2),
                "shot": shot,
                "last_shot": self._last_shot,
                "history": [dict(entry) for entry in self._shot_history],
                "today": {
                    "shots": self._shots_today,
                    "ml": round(self._ml_today, 1),
                    "omitted_ml": round(self._omitted_ml_today, 1),
                    "volume_unreliable": self._omitted_ml_today > 0,
                },
                "volume_suspect": self._volume_suspect,
            }
            return snapshot, self._on_seconds_locked()
