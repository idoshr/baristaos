"""Alerts for the machine becoming ready and the tank running low.

Each alert is off until its setting turns it on. :class:`AlertWatcher` turns
the readings BaristaOS already has into alerts, once per change, and the Home
Assistant publishers (``home_assistant.py`` and ``mqtt.py``) send them from
their own threads. Nothing here controls the machine.
"""
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from time import monotonic
from typing import Optional

from baristaos.machine_state import MachineState
from baristaos.utils import strtobool

READY = "machine_ready"
TANK_LOW = "tank_low"

READY_NAME = "ALERT_READY"
TANK_LOW_NAME = "ALERT_TANK_LOW"
ENV_NAMES = (READY_NAME, TANK_LOW_NAME)


@dataclass(frozen=True)
class AlertSettings:
    """Which alerts are sent."""

    ready: bool = False
    tank_low: bool = False

    @property
    def kinds(self) -> tuple[str, ...]:
        """The alerts that are on."""
        chosen = ((READY, self.ready), (TANK_LOW, self.tank_low))
        return tuple(kind for kind, on in chosen if on)


def _switch_from_env(env: Mapping[str, str], name: str) -> bool:
    raw = env.get(name)
    text = "" if raw is None else str(raw).strip()
    if not text:
        return False
    try:
        return bool(strtobool(text))
    except TypeError:
        print(f"WARNING: {name}={raw!r} is not true or false; that alert stays off")
        return False


def alerts_from_env(environ: Optional[Mapping[str, str]] = None) -> AlertSettings:
    """The alerts ``ALERT_READY`` and ``ALERT_TANK_LOW`` turn on.

    Unset or blank is off. A value that is neither true nor false prints a
    warning and is off too.
    """
    env = os.environ if environ is None else environ
    return AlertSettings(
        ready=_switch_from_env(env, READY_NAME),
        tank_low=_switch_from_env(env, TANK_LOW_NAME),
    )


# Compared by identity: two alerts with the same text are still two alerts.
@dataclass(frozen=True, eq=False)
class Alert:
    kind: str
    title: str
    message: str
    details: dict = field(default_factory=dict)
    created: float = field(default_factory=monotonic)

    def body(self) -> dict:
        return {"title": self.title, "message": self.message, **self.details}


class AlertWatcher:
    """Spot the changes worth an alert. Fed by the render loop on each tick.

    The first known state and tank level are only a starting point: BaristaOS
    restarting beside a machine that is already ready, or a tank that is
    already low, is not a change.
    """

    def __init__(self, settings: AlertSettings):
        self.settings = settings
        self._state: Optional[str] = None
        self._low: Optional[bool] = None

    @property
    def state(self) -> Optional[str]:
        """The last known machine state."""
        return self._state

    def update(self, state: Optional[str], tank: Optional[dict]) -> list[Alert]:
        """The alerts due now.

        Args:
            state: The published machine state. None or ``unknown`` leaves
                the last known state in place, so a sensor gap is not a
                change.
            tank: ``WaterTank.snapshot()``. None, or a tank with no size,
                leaves the last known level in place.
        """
        alerts = []
        if self.settings.ready and state not in (None, MachineState.UNKNOWN):
            previous, self._state = self._state, state
            if state == MachineState.READY and previous not in (None, state):
                alerts.append(
                    Alert(
                        READY,
                        "Machine ready",
                        "The espresso machine is ready for a shot.",
                        {"previous_state": previous},
                    )
                )
        if self.settings.tank_low and tank is not None and tank["low"] is not None:
            was_low, self._low = self._low, tank["low"]
            if self._low and was_low is False:
                alerts.append(
                    Alert(
                        TANK_LOW,
                        "Water tank low",
                        f"The water tank is low: {tank['percent']:g}% left.",
                        {
                            "percent": tank["percent"],
                            "remaining_ml": tank["remaining_ml"],
                        },
                    )
                )
        return alerts


class PendingAlerts:
    """The alerts one publisher still has to send, at most one of each kind.

    Put in by the render loop, sent by the publisher's thread. An alert that
    can't be sent for ``MAX_AGE`` seconds is dropped: news that late would
    mislead.
    """

    MAX_AGE = 300.0

    def __init__(self, publisher: str):
        self._publisher = publisher
        self._lock = threading.Lock()
        self._alerts: dict[str, Alert] = {}

    def add(self, alert: Alert) -> None:
        with self._lock:
            self._alerts[alert.kind] = alert

    def next(self) -> Optional[Alert]:
        """The alert to send now, or None. It stays until ``done()``.

        Asked before each send, so one that got too old during the send
        before it is logged and dropped too.
        """
        while True:
            with self._lock:
                alert = next(iter(self._alerts.values()), None)
                if alert is None or monotonic() - alert.created <= self.MAX_AGE:
                    return alert
                del self._alerts[alert.kind]
            print(f"{self._publisher} alert {alert.kind} was not sent: too old now")

    def done(self, alert: Alert) -> None:
        """Forget ``alert``, unless a newer one took its place."""
        with self._lock:
            if self._alerts.get(alert.kind) is alert:
                del self._alerts[alert.kind]

    def clear(self) -> None:
        with self._lock:
            self._alerts.clear()
