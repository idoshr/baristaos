"""Optional MQTT publisher with Home Assistant discovery.

Off until ``~/.baristaos/mqtt.json`` exists. :class:`MqttSettings` keeps the
broker's settings in that file with mode 0600, and :class:`MqttPublisher`
publishes from one background thread, so a broker that is slow, down or
refuses the login never reaches the render loop or the dashboard. The REST
publisher in ``home_assistant.py`` is separate, and both can run.

``paho-mqtt`` is the optional ``mqtt`` extra. It is imported only when a
broker is configured. Nothing here prints or returns the password.

Topics, all retained, under the topic prefix (``baristaos`` by default)::

    <prefix>/availability          online or offline (also the last will)
    <prefix>/<object>/state        the entity's value, "None" when unknown
    <prefix>/<object>/attributes   JSON
    homeassistant/sensor/baristaos/<object>/config    discovery, JSON

With an alert turned on (``alerts.py``), also one event entity::

    <prefix>/alert                                    JSON, not retained
    homeassistant/event/baristaos/alert/config        discovery, JSON
"""

import hashlib
import ipaddress
import json
import math
import os
import re
import socket
import threading
import weakref
from dataclasses import asdict, dataclass, field
from time import monotonic
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

from baristaos.alerts import Alert, PendingAlerts
from baristaos.state_home import expand_state_path
from baristaos.visualizer import make_private, redact, remove_private, write_private

DEFAULT_STATE_PATH = "~/.baristaos/mqtt.json"
FILE_VERSION = 1

DEFAULT_PORT = 1883
DEFAULT_TLS_PORT = 8883
DEFAULT_PREFIX = "baristaos"
DISCOVERY_PREFIX = "homeassistant"

ONLINE = "online"
OFFLINE = "offline"
# Home Assistant's MQTT sensor reads this text as "unknown".
UNKNOWN = "None"

HOST_LIMIT = 253
TEXT_LIMIT = 1024
PREFIX_LIMIT = 128

_FIELDS = ("host", "port", "username", "password", "tls", "topic_prefix")
# Control characters, and the lone UTF-16 halves UTF-8 can't hold.
_UNSENDABLE = re.compile("[\x00-\x1f\x7f\ud800-\udfff]")


# ---- the settings ----------------------------------------------------------


class MqttInputError(ValueError):
    """Settings that can't be used. The message never quotes a value."""

    def __init__(self, message: str, field: Optional[str] = None):
        super().__init__(message)
        self.field = field


class MqttSaveError(Exception):
    """The file could not be written or removed. Safe to show and to log."""


class MqttUnreadableError(MqttSaveError):
    """The file is there but can't be used, so it is left as it is."""


@dataclass(frozen=True)
class MqttConfig:
    host: str
    port: int = DEFAULT_PORT
    username: Optional[str] = None
    # Left out of repr, so a printed config never shows it.
    password: Optional[str] = field(default=None, repr=False)
    tls: bool = False
    topic_prefix: str = DEFAULT_PREFIX

    def to_file(self) -> dict:
        return {"version": FILE_VERSION, **asdict(self)}

    def public(self) -> dict:
        """The settings without the password, only whether there is one."""
        shown = asdict(self)
        del shown["password"]
        shown["password_saved"] = self.password is not None
        return shown


def _clean_host(value) -> str:
    host = value.strip() if isinstance(value, str) else ""
    if (
        not host
        or len(host) > HOST_LIMIT
        or re.search(r"[\s/@]", host)
        or _UNSENDABLE.search(host)
    ):
        raise MqttInputError(
            "Enter the broker's host name or IP address, without mqtt://.", "host"
        )
    if ":" in host:
        # Only an IPv6 address has colons. "broker:1883" would be looked up
        # as a name and never be found.
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise MqttInputError(
                "Enter the host without the port, and the port on its own.", "host"
            ) from None
    return host


def _clean_port(value, tls: bool) -> int:
    if value is None:
        return DEFAULT_TLS_PORT if tls else DEFAULT_PORT
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 65536:
        raise MqttInputError("The port is a number from 1 to 65535.", "port")
    return value


def _clean_text(value, field: str) -> Optional[str]:
    # Not stripped: spaces at either end can be part of a password.
    if value is None or value == "":
        return None
    if (
        not isinstance(value, str)
        or len(value) > TEXT_LIMIT
        or _UNSENDABLE.search(value)
    ):
        raise MqttInputError(f"That {field} can't be sent to a broker.", field)
    return value


def _clean_prefix(value) -> str:
    if value is None:
        return DEFAULT_PREFIX
    if (
        not isinstance(value, str)
        or not value
        or len(value) > PREFIX_LIMIT
        or value.startswith(("/", "$"))
        or value.endswith("/")
        or re.search(r"[\s#+]", value)
        or _UNSENDABLE.search(value)
    ):
        raise MqttInputError(
            "The topic prefix is a topic such as baristaos or home/baristaos, "
            "with no spaces, # or +.",
            "topic_prefix",
        )
    return value


def config_from_body(body: object) -> MqttConfig:
    """The settings in ``body``, checked. Only ``host`` is required."""
    if not isinstance(body, dict):
        raise MqttInputError("Send the broker's settings as an object.")
    extra = set(body) - set(_FIELDS)
    if extra:
        names = ", ".join(sorted(str(name) for name in extra))
        raise MqttInputError(f"Unknown fields: {names}.")
    tls = body.get("tls", False)
    if not isinstance(tls, bool):
        raise MqttInputError("tls is true or false.", "tls")
    username = _clean_text(body.get("username"), "username")
    password = _clean_text(body.get("password"), "password")
    if password is not None and username is None:
        raise MqttInputError("A password needs a username.", "username")
    return MqttConfig(
        host=_clean_host(body.get("host")),
        port=_clean_port(body.get("port"), tls),
        username=username,
        password=password,
        tls=tls,
        topic_prefix=_clean_prefix(body.get("topic_prefix")),
    )


def _from_file(payload) -> MqttConfig:
    if not isinstance(payload, dict):
        raise ValueError("not an object")
    if payload.get("version", FILE_VERSION) != FILE_VERSION:
        raise ValueError("unknown version")
    return config_from_body(
        {key: value for key, value in payload.items() if key != "version"}
    )


# Every live MqttSettings kept in a file. Dashboards may share one, and a
# change made through either has to reach each one's publisher.
_open_settings: "weakref.WeakSet[MqttSettings]" = weakref.WeakSet()
_open_settings_lock = threading.Lock()


class MqttSettings:
    """The broker's settings, or none.

    ``state_path`` None keeps them in memory, for the tests and a dashboard
    built without a store. ``on_change`` is called after a save or a clear,
    here or through another instance on the same file, so a running publisher
    follows without a restart.
    """

    def __init__(self, state_path: Optional[str] = DEFAULT_STATE_PATH):
        # Links resolved, as the startup check compares them.
        self.state_path = (
            os.path.realpath(expand_state_path(state_path)) if state_path else None
        )
        self.on_change: Optional[Callable[[], None]] = None
        self._lock = threading.Lock()
        self._memory: Optional[MqttConfig] = None
        with _open_settings_lock:
            _open_settings.add(self)

    def config(self) -> Optional[MqttConfig]:
        """The saved settings. An unreadable file is logged and counts as none."""
        with self._lock:
            try:
                return self._load()
            except MqttUnreadableError as error:
                print(f"{error} MQTT is off.")
                return None

    def public(self) -> dict:
        """What the dashboard may know. Never the password."""
        config = self.config()
        if config is None:
            return {"configured": False}
        return {"configured": True, **config.public()}

    def save(self, config: MqttConfig) -> None:
        """Replace the saved settings. An unreadable file is not replaced."""
        with self._lock:
            self._load()
            if self.state_path is None:
                self._memory = config
            else:
                try:
                    write_private(
                        self.state_path,
                        json.dumps(config.to_file()),
                        temp_prefix=".tmp-mqtt-",
                    )
                except OSError as error:
                    raise MqttSaveError(
                        f"Could not save the MQTT settings to {self.state_path} "
                        f"({type(error).__name__})"
                    ) from None
        self._changed()

    def clear(self) -> None:
        """Forget the settings. An unreadable file is not removed."""
        with self._lock:
            self._load()
            self._memory = None
            if self.state_path is not None:
                try:
                    remove_private(self.state_path)
                except OSError as error:
                    raise MqttSaveError(
                        f"Could not remove {self.state_path} "
                        f"({type(error).__name__})"
                    ) from None
        self._changed()

    def _changed(self) -> None:
        sharing = [self]
        if self.state_path is not None:
            with _open_settings_lock:
                sharing = [
                    settings
                    for settings in _open_settings
                    if settings.state_path == self.state_path
                ]
        for settings in sharing:
            if settings.on_change is not None:
                settings.on_change()

    def _load(self) -> Optional[MqttConfig]:
        path = self.state_path
        if path is None:
            return self._memory
        try:
            make_private(path, os.stat(path).st_mode)
            with open(path, encoding="utf-8") as handle:
                return _from_file(json.load(handle))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, RecursionError):
            # The error text can quote the file, so only the path is given.
            raise MqttUnreadableError(
                f"The MQTT settings in {path} can't be read, and were left as "
                "they are."
            ) from None


# ---- what is published -----------------------------------------------------


class Entity(NamedTuple):
    """One Home Assistant sensor: its discovery fields, value and attributes."""

    name: str
    discovery: Dict[str, Any]
    read: Callable[[dict], Any]
    attributes: Callable[[dict], dict]


def _shot(snapshot: dict) -> dict:
    return snapshot["machine"].get("shot") or {}


def _last_shot_attributes(snapshot: dict) -> dict:
    shot = snapshot.get("last_shot")
    if not shot:
        return {}
    shown = {
        "ml": shot.get("ml"),
        "bean": shot.get("bean"),
        "rating": shot.get("rating"),
        "started_at": shot.get("started_at"),
        "volume_suspect": shot.get("volume_suspect") is True,
    }
    # Only when flagged, as the dashboard shows it.
    if shot.get("possible_channeling") is True:
        shown["possible_channeling"] = True
    return shown


ENTITIES: Dict[str, Entity] = {
    "machine_state": Entity(
        "Machine state",
        {"icon": "mdi:coffee-maker"},
        lambda snapshot: snapshot["machine"]["state"],
        lambda snapshot: {
            "label": snapshot["machine"].get("label"),
            "severity": snapshot["machine"].get("severity"),
        },
    ),
    "shot_timer": Entity(
        "Shot timer",
        {"icon": "mdi:timer-outline", "unit_of_measurement": "s"},
        lambda snapshot: _shot(snapshot).get("seconds", 0.0),
        lambda snapshot: {
            "ml": _shot(snapshot).get("ml", 0.0),
            "active": snapshot["machine"].get("state") == "brewing",
            "volume_suspect": snapshot["machine"].get("volume_suspect") is True,
        },
    ),
    "water_tank": Entity(
        "Water tank",
        {
            "icon": "mdi:cup-water",
            "unit_of_measurement": "mL",
            "state_class": "measurement",
        },
        lambda snapshot: snapshot["tank"].get("remaining_ml"),
        lambda snapshot: {
            "used_ml": snapshot["tank"].get("used_ml"),
            "suspect_adjusted": snapshot["tank"].get("suspect_adjusted") is True,
        },
    ),
    "water_tank_percent": Entity(
        "Water tank level",
        {
            "icon": "mdi:water-percent",
            "unit_of_measurement": "%",
            "state_class": "measurement",
        },
        lambda snapshot: snapshot["tank"].get("percent"),
        lambda snapshot: {},
    ),
    "shots_today": Entity(
        "Shots today",
        {"icon": "mdi:counter", "state_class": "total_increasing"},
        lambda snapshot: (snapshot["machine"].get("today") or {}).get("shots"),
        lambda snapshot: {},
    ),
    "last_shot": Entity(
        "Last shot",
        {"icon": "mdi:coffee", "unit_of_measurement": "s"},
        lambda snapshot: (snapshot.get("last_shot") or {}).get("seconds"),
        _last_shot_attributes,
    ),
}


def availability_topic(prefix: str) -> str:
    return f"{prefix}/availability"


def alert_topic(prefix: str) -> str:
    return f"{prefix}/alert"


def software_version() -> Optional[str]:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("baristaos")
    except PackageNotFoundError:
        return None


def discovery_messages(
    prefix: str,
    sw_version: Optional[str] = None,
    alert_kinds: Tuple[str, ...] = (),
) -> Dict[str, str]:
    """Topic -> payload that makes Home Assistant create every entity.

    ``alert_kinds`` are the alerts turned on. With none there is no entity
    for them.
    """
    device: Dict[str, Any] = {
        "identifiers": ["baristaos"],
        "name": "BaristaOS",
        "model": "Espresso machine monitor",
    }
    if sw_version:
        device["sw_version"] = sw_version
    common = {
        "availability": [
            {
                "topic": availability_topic(prefix),
                "payload_available": ONLINE,
                "payload_not_available": OFFLINE,
            }
        ],
        "device": device,
        "origin": {"name": "BaristaOS"},
    }
    messages = {}
    for key, entity in ENTITIES.items():
        messages[f"{DISCOVERY_PREFIX}/sensor/baristaos/{key}/config"] = json.dumps(
            {
                "name": entity.name,
                "unique_id": f"baristaos_{key}",
                "state_topic": f"{prefix}/{key}/state",
                "json_attributes_topic": f"{prefix}/{key}/attributes",
                **common,
                **entity.discovery,
            }
        )
    if alert_kinds:
        messages[f"{DISCOVERY_PREFIX}/event/baristaos/alert/config"] = json.dumps(
            {
                "name": "Alert",
                "unique_id": "baristaos_alert",
                "state_topic": alert_topic(prefix),
                "event_types": list(alert_kinds),
                "icon": "mdi:bell",
                **common,
            }
        )
    return messages


def _state_text(value) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return UNKNOWN
    return str(value)


def state_messages(prefix: str, snapshot: dict) -> Dict[str, str]:
    """Topic -> payload for every entity's value and attributes.

    ``snapshot`` holds the ``machine`` and ``tank`` blocks of
    ``/api/status``, and ``last_shot``: the newest saved shot's summary, or
    None.
    """
    messages = {}
    for key, entity in ENTITIES.items():
        messages[f"{prefix}/{key}/state"] = _state_text(entity.read(snapshot))
        messages[f"{prefix}/{key}/attributes"] = json.dumps(entity.attributes(snapshot))
    return messages


# ---- the publisher ---------------------------------------------------------


class MqttError(Exception):
    """The broker could not be used. The message is safe to log."""


class MqttLibraryMissing(Exception):
    """MQTT is configured, but the ``mqtt`` extra is not installed."""


def _client_id(config: MqttConfig) -> str:
    """The same id on every start of this install.

    After a power cut the broker still holds the old session. A new client
    with the same id ends it at once, last will first. With another id, its
    "offline" would arrive later and hide a BaristaOS that is running.
    """
    seed = f"{socket.gethostname()}\n{config.topic_prefix}"
    return "baristaos-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]


def paho_client(config: MqttConfig):
    """An unconnected paho client. The only place paho-mqtt is imported."""
    try:
        import paho.mqtt.client as paho
    except ImportError:
        raise MqttLibraryMissing() from None
    client = paho.Client(paho.CallbackAPIVersion.VERSION2, _client_id(config))
    if config.username is not None:
        client.username_pw_set(config.username, config.password)
    if config.tls:
        client.tls_set()
    return client


class MqttPublisher:
    """Publish what ``source`` returns from one background thread.

    ``source`` is called about once a second on that thread and returns the
    snapshot :func:`state_messages` reads. Only topics whose payload changed
    are sent. Each connection starts with nothing sent, so a reconnect
    publishes discovery and every state again.

    With nothing configured no thread is started. A save on the dashboard
    starts it, or moves it to the new broker.
    """

    KEEPALIVE = 30
    CONNACK_TIMEOUT = 10.0
    # A connection that lasted this long starts the backoff over.
    STABLE_SECONDS = 60.0
    LOG_INTERVAL = 300.0
    LOOP_SECONDS = 0.2

    def __init__(
        self,
        settings: MqttSettings,
        source: Optional[Callable[[], dict]] = None,
        client_factory: Callable[[MqttConfig], Any] = paho_client,
        interval: float = 1.0,
        min_backoff: float = 1.0,
        max_backoff: float = 60.0,
    ):
        self.settings = settings
        self.source = source
        self._client_factory = client_factory
        self._interval = interval
        self._min_backoff = min_backoff
        self._max_backoff = max_backoff
        self._lock = threading.Lock()
        self._config: Optional[MqttConfig] = None
        # Goes up with each change, so the thread drops an old connection.
        self._generation = 0
        self._running = False
        # Each thread gets its own pair. One that outlives ``stop()`` in a
        # slow connect stays stopped when a new thread is started.
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._logged: Dict[str, float] = {}
        # The alerts turned on, for discovery. Set before ``start()``.
        self.alert_kinds: Tuple[str, ...] = ()
        self._alerts = PendingAlerts("MQTT")
        settings.on_change = self.reload

    def start(self) -> None:
        with self._lock:
            self._running = True
        self.reload()

    def reload(self) -> None:
        """Take up the saved settings. Called after each change."""
        with self._lock:
            if not self._running:
                return
            self._config = self.settings.config()
            if self._config is None:
                # A new queue, not an emptied one: ``alert()`` runs without
                # the lock and may be about to add to this one.
                self._alerts = PendingAlerts("MQTT")
            self._generation += 1
            self._wake.set()
            if self._config is None or self._thread is not None:
                return
            self._wake, self._stop = threading.Event(), threading.Event()
            thread = threading.Thread(
                target=self._run,
                args=(self._stop, self._wake),
                name="mqtt-publisher",
                daemon=True,
            )
            try:
                thread.start()
            except RuntimeError as error:
                # Out of threads. Left unset, so the next change tries again.
                self._log(f"MQTT could not start: {error}")
                return
            self._thread = thread

    def stop(self) -> None:
        """Say "offline" and disconnect. Discovery stays on the broker."""
        with self._lock:
            self._running = False
            thread, self._thread = self._thread, None
            self._stop.set()
            self._wake.set()
        if thread is not None:
            thread.join(timeout=2.0)

    def alert(self, alert: Alert) -> None:
        """Queue one alert. Nothing is kept while no broker is set up.

        Called by the render loop, so without the lock: ``reload()`` holds
        it while it reads the settings file.
        """
        # Before the check: if the broker is removed in between, the alert
        # goes into the queue that was dropped with it.
        pending = self._alerts
        if self._running and self._config is not None:
            pending.add(alert)

    def _current(self):
        with self._lock:
            return self._config, self._generation

    def _interrupted(self, stop: threading.Event, generation: int) -> bool:
        return stop.is_set() or self._current()[1] != generation

    def _run(self, stop: threading.Event, wake: threading.Event) -> None:
        backoff = self._min_backoff
        seen = None
        while True:
            # Cleared before the state is read, so no change is missed.
            wake.clear()
            if stop.is_set():
                return
            config, generation = self._current()
            if generation != seen:
                seen = generation
                backoff = self._min_backoff
            if config is None:
                wake.wait()
                continue
            started = monotonic()
            try:
                self._session(config, generation, stop)
                continue
            except MqttLibraryMissing:
                print(
                    "MQTT is configured, but paho-mqtt is not installed. "
                    "Install the mqtt extra and restart BaristaOS."
                )
                wake.wait()
                continue
            except Exception as error:
                self._log_failure(config, error)
            if monotonic() - started >= self.STABLE_SECONDS:
                backoff = self._min_backoff
            wake.wait(backoff)
            backoff = min(backoff * 2.0, self._max_backoff)

    def _session(
        self, config: MqttConfig, generation: int, stop: threading.Event
    ) -> None:
        """One connection, until a stop or a change. Raises when it is lost."""
        client = self._client_factory(config)
        available = availability_topic(config.topic_prefix)
        answers: list = []
        # The alert paho has taken but may still hold, with its message info.
        sending: List[Tuple[Alert, Any]] = []

        def on_connect(client, userdata, flags, reason_code, properties=None):
            answers.append(reason_code)

        client.on_connect = on_connect
        client.will_set(available, OFFLINE, qos=0, retain=True)
        try:
            client.connect(config.host, config.port, keepalive=self.KEEPALIVE)
            deadline = monotonic() + self.CONNACK_TIMEOUT
            while not answers:
                if self._interrupted(stop, generation):
                    client.disconnect()
                    return
                if monotonic() >= deadline:
                    raise MqttError("the broker did not answer")
                result = client.loop(self.LOOP_SECONDS)
                if not answers:
                    _check(result)
            if answers[0].is_failure:
                raise MqttError(f"the broker refused the login: {answers[0]}")
            print(f"Connected to the MQTT broker at {config.host}:{config.port}")
            self._logged.clear()
            self._publish_until_interrupted(client, config, generation, stop, sending)
            _check(client.publish(available, OFFLINE, qos=0, retain=True).rc)
            client.disconnect()
            self._drain(client)
        finally:
            with self._lock:
                self._forget_sent(sending)
            # A lost connection is closed without a goodbye, so the broker
            # still sends the last will.
            _close(client)

    def _publish_until_interrupted(
        self, client, config, generation, stop, sending
    ) -> None:
        sent: Dict[str, str] = {}
        prefix = config.topic_prefix
        discovery = discovery_messages(prefix, software_version(), self.alert_kinds)
        self._send(client, discovery, sent)
        while True:
            # Read first: a stop still sends the newest values once.
            last = self._interrupted(stop, generation)
            self._send(client, self._states(prefix), sent)
            # After the first states, so nothing shows without a value.
            self._send(client, {availability_topic(prefix): ONLINE}, sent)
            if last:
                return
            due = monotonic() + self._interval
            while monotonic() < due and not self._interrupted(stop, generation):
                _check(client.loop(min(self.LOOP_SECONDS, self._interval)))
            # After the wait, so Home Assistant has seen a new discovery.
            self._send_alerts(client, prefix, generation, sending)

    def _send_alerts(self, client, prefix: str, generation: int, sending) -> None:
        """Send what is waiting. One that fails stays for the next connection.

        So does everything after a settings change. The lock keeps one out
        until the send is over. An alert the connection still holds in its
        buffer is not sent yet, and the next one waits for it.
        """
        with self._lock:
            self._forget_sent(sending)
            if self._generation != generation:
                return
            while not sending and (alert := self._alerts.next()) is not None:
                payload = json.dumps({"event_type": alert.kind, **alert.body()})
                # Not retained: a restarted Home Assistant must not see it again.
                topic = alert_topic(prefix)
                info = client.publish(topic, payload, qos=0, retain=False)
                _check(info.rc)
                sending.append((alert, info))
                self._forget_sent(sending)

    def _forget_sent(self, sending) -> None:
        """Drop the alert in ``sending`` from the queue once it has left."""
        if sending and sending[0][1].is_published():
            self._alerts.done(sending.pop()[0])

    def _states(self, prefix: str) -> Dict[str, str]:
        """The current states. A snapshot that fails is logged and skipped."""
        if self.source is None:
            return {}
        try:
            return state_messages(prefix, self.source())
        except Exception as error:
            self._log(f"MQTT skipped a reading: {type(error).__name__}: {error}")
            return {}

    @staticmethod
    def _send(client, messages: Dict[str, str], sent: Dict[str, str]) -> None:
        for topic, payload in messages.items():
            if sent.get(topic) == payload:
                continue
            _check(client.publish(topic, payload, qos=0, retain=True).rc)
            sent[topic] = payload

    @staticmethod
    def _drain(client) -> None:
        """Give what is still queued half a second to leave."""
        deadline = monotonic() + 0.5
        while client.want_write() and monotonic() < deadline:
            if client.loop(0.05) != 0:
                return

    def _log_failure(self, config: MqttConfig, error: Exception) -> None:
        text = str(error)
        if not isinstance(error, MqttError):
            text = f"{type(error).__name__}: {text}"
        text = redact(text, [config.password or ""])
        self._log(f"MQTT publish to {config.host}:{config.port} failed: {text}")

    def _log(self, line: str) -> None:
        """Print ``line``, but the same one only every few minutes."""
        now = monotonic()
        last = self._logged.get(line)
        if last is not None and now - last < self.LOG_INTERVAL:
            return
        self._logged[line] = now
        print(line)


def _check(result) -> None:
    """Raise for a paho result that is not success (0)."""
    if result != 0:
        raise MqttError(f"the connection dropped ({getattr(result, 'name', result)})")


def _close(client) -> None:
    connection = client.socket()
    if connection is not None:
        try:
            connection.close()
        except OSError:
            pass
