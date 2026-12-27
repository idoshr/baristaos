"""Small Home Assistant REST client.

``homeassistant-api`` 4.1.1 pins pydantic 1.9, which cannot be imported on
Python 3.13 (Raspberry Pi OS Trixie). The monitor only needs to publish
entity states, so this module POSTs them directly and is imported only when
Home Assistant is enabled.
"""

import threading
from time import monotonic

import requests
from urllib3.exceptions import ReadTimeoutError

from baristaos.alerts import Alert, PendingAlerts

# (connect, read) seconds. A black-holed HA host must not block forever.
DEFAULT_TIMEOUT = (2.0, 3.0)

# The Home Assistant event an alert is fired as.
ALERT_EVENT = "baristaos_alert"


def _answer_cut_off(error: Exception) -> bool:
    """True when the request was sent, but the answer didn't come in full.

    Requests raises a timeout while it reads the body as a plain
    ``ConnectionError``, with the urllib3 error as its first argument.
    """
    if isinstance(
        error,
        (requests.exceptions.ReadTimeout, requests.exceptions.ChunkedEncodingError),
    ):
        return True
    return (
        isinstance(error, requests.exceptions.ConnectionError)
        and bool(error.args)
        and isinstance(error.args[0], ReadTimeoutError)
    )


class State:
    """One entity state to publish."""

    def __init__(self, entity_id, state, attributes=None):
        self.entity_id = entity_id
        self.state = state
        self.attributes = dict(attributes or {})


class Client:
    """POST states and events with a long-lived access token."""

    def __init__(self, api_url, token, verify_ssl=True, timeout=DEFAULT_TIMEOUT):
        if not api_url:
            raise ValueError("api_url is required")
        if not token:
            raise ValueError("token is required")
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
        )

    def set_state(self, state):
        """Publish ``state`` and raise if Home Assistant rejects it."""
        return self._post(
            f"states/{state.entity_id}",
            {"state": state.state, "attributes": state.attributes},
        )

    def fire_event(self, event_type, data):
        """Fire an event and raise if Home Assistant rejects it."""
        return self._post(f"events/{event_type}", data)

    def _post(self, path, body):
        response = self._session.post(
            f"{self.api_url}/{path}",
            json=body,
            timeout=self.timeout,
            verify=self.verify_ssl,
        )
        response.raise_for_status()
        return response


def machine_states(machine, tank):
    """Machine state, shot timer and tank entities. Sensors publish themselves."""
    shot = machine.get("shot") or {}
    return [
        State(
            entity_id="sensor.espresso_machine_state",
            state=str(machine["state"]),
            attributes={
                "friendly_name": "BaristaOS Machine",
                "label": machine.get("label"),
                "severity": machine.get("severity"),
            },
        ),
        State(
            entity_id="sensor.espresso_machine_shot",
            state=str(shot.get("seconds", 0.0)),
            attributes={
                "unit_of_measurement": "s",
                "friendly_name": "BaristaOS Shot Timer",
                "ml": shot.get("ml", 0.0),
                "active": machine.get("state") == "brewing",
                "volume_suspect": machine.get("volume_suspect") is True,
            },
        ),
        State(
            entity_id="sensor.espresso_water_tank",
            # No tank size yet: Home Assistant's own "unknown", not the text
            # "None", which breaks a numeric sensor's history and statistics.
            state=(
                "unknown"
                if tank.get("remaining_ml") is None
                else str(tank["remaining_ml"])
            ),
            attributes={
                "unit_of_measurement": "mL",
                "friendly_name": "BaristaOS Water Tank",
                "used_ml": tank["used_ml"],
                "percent": tank["percent"],
                "suspect_adjusted": tank.get("suspect_adjusted") is True,
            },
        ),
    ]


class HomeAssistantPublisher:
    """Publish the newest snapshot on a background thread.

    The slot holds one payload. A newer submit replaces anything not yet
    pushed, so a slow Home Assistant cannot build a backlog. Failures back
    off exponentially and the same thread retries when the client works again.

    An entity whose state and attributes match what was last pushed is
    skipped, so an idle machine is not one POST per entity every second.
    The ``heartbeat`` entity is always sent. Home Assistant answers 201
    Created for an entity it does not have, so a 201 for one this publisher
    already pushed means Home Assistant restarted and lost its states, and
    everything is sent again at once. A failed push forgets what was sent,
    and ``refresh_interval`` re-sends everything as a backstop.

    Alerts are events, not states: each is sent once, and tried again on its
    own backoff until Home Assistant takes it or it is too old.
    """

    REFRESH_INTERVAL = 60.0
    HEARTBEAT_ENTITY = "sensor.espresso_machine_state"

    def __init__(
        self,
        client,
        min_backoff=1.0,
        max_backoff=30.0,
        refresh_interval=REFRESH_INTERVAL,
    ):
        self.client = client
        self._min_backoff = min_backoff
        self._max_backoff = max_backoff
        self._refresh_interval = refresh_interval
        # entity_id -> (state, attributes) last accepted by Home Assistant.
        self._sent = {}
        self._last_refresh = None
        self._lock = threading.Lock()
        self._latest = None
        self._generation = 0
        self._pushed = -1
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._last_log = None
        self._alerts = PendingAlerts("Home Assistant")
        self._alert_retry_at = 0.0
        self._alert_backoff = min_backoff

    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="ha-publisher", daemon=True
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def submit(self, states):
        """Keep only the latest list of entity states."""
        with self._lock:
            self._generation += 1
            self._latest = (self._generation, list(states))
        self._wake.set()

    def alert(self, alert: Alert) -> None:
        """Queue one alert. Never waits for Home Assistant."""
        self._alerts.add(alert)
        self._wake.set()

    def _send_alerts(self):
        """Fire what is waiting. A failure never holds up the states."""
        if monotonic() < self._alert_retry_at:
            return
        while (alert := self._alerts.next()) is not None:
            try:
                self.client.fire_event(
                    ALERT_EVENT, {"alert": alert.kind, **alert.body()}
                )
            except Exception as error:
                if _answer_cut_off(error):
                    # Home Assistant may have it already, and an alert is
                    # sent once, so it is not tried again. The states go
                    # before the next alert, which could wait as long.
                    print(f"Home Assistant alert {alert.kind} got no answer: {error}")
                    self._alerts.done(alert)
                    return
                print(f"Home Assistant alert {alert.kind} failed: {error}")
                self._alert_retry_at = monotonic() + self._alert_backoff
                self._alert_backoff = min(self._alert_backoff * 2.0, self._max_backoff)
                return
            self._alerts.done(alert)
        self._alert_backoff = self._min_backoff

    def _run(self):
        backoff = self._min_backoff
        while not self._stop.is_set():
            self._send_alerts()
            with self._lock:
                item = self._latest
            if item is None or item[0] == self._pushed:
                self._wake.wait(0.2)
                self._wake.clear()
                continue
            now = monotonic()
            if (
                self._last_refresh is None
                or now - self._last_refresh >= self._refresh_interval
            ):
                self._sent.clear()
                self._last_refresh = now
            lost = False
            try:
                for state in item[1]:
                    key = (state.state, dict(state.attributes))
                    known = state.entity_id in self._sent
                    if (
                        self._sent.get(state.entity_id) == key
                        and state.entity_id != self.HEARTBEAT_ENTITY
                    ):
                        continue
                    response = self.client.set_state(state)
                    self._sent[state.entity_id] = key
                    if known and getattr(response, "status_code", None) == 201:
                        lost = True
            except Exception as error:
                # What Home Assistant holds is unknown now. Send it all again.
                self._sent.clear()
                self._log_failure(error)
                if self._stop.wait(backoff):
                    return
                backoff = min(backoff * 2.0, self._max_backoff)
                continue
            if lost:
                # Home Assistant restarted: the entities skipped above are
                # gone too. Leave this snapshot unpushed and send it in full.
                self._sent.clear()
                continue
            self._pushed = item[0]
            backoff = self._min_backoff

    def _log_failure(self, error):
        now = monotonic()
        if self._last_log is not None and now - self._last_log < 30.0:
            return
        self._last_log = now
        print(f"Home Assistant publish failed: {error}")
