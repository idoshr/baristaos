"""An optional Bluetooth scale under the cup.

* :class:`ScaleSettings` keeps the chosen scale, a protocol and a Bluetooth
  address, in ``~/.baristaos/scale.json`` with mode 0600.
* :class:`ScaleService` holds the connection on a thread of its own and
  remembers the last minute of weights.

Off until a scale is saved: no thread runs and ``bleak`` is not imported.
``bleak`` is the ``scale`` extra. Without it, or without Bluetooth, one line
is printed and everything else runs as before.

The render loop and the web workers only read the weights kept in memory,
under a lock held for a moment, so a scale that hangs or drops never holds
up a shot. A lost connection is tried again, less and less often.
"""

import asyncio
import json
import math
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

from baristaos.scale_protocols import ADAPTERS, ScaleAdapter
from baristaos.shot_history import YIELD_MAX_G
from baristaos.state_home import expand_state_path
from baristaos.visualizer import make_private, remove_private, write_private

DEFAULT_STATE_PATH = "~/.baristaos/scale.json"
FILE_VERSION = 1
_ADDRESS = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}")

# How long weights are kept. A shot is saved after its last water has left the
# pulse window, a new state has held, and a pause has run out: 80 s with the
# longest THRESHOLD_* settings. The rest is for a state that changes again
# before it has held.
KEEP_SECONDS = 180.0
# After the water stops the cup still fills for a moment. Weights later than
# this are of a cup that has been moved.
DRIP_SECONDS = 5.0
# A cup lifted or knocked changes the weight faster than coffee can.
STEADY_GRAMS = 1.0
POUR_MAX_GS = 8.0
# Less than this in the cup is not a yield.
MIN_YIELD_G = 1.0
# The flow is the change over about this long.
FLOW_SECONDS = 1.0

CONNECT_TIMEOUT = 30.0
IO_TIMEOUT = 5.0
RETRY_SECONDS = (2.0, 60.0)

MISSING_BLEAK = (
    "The scale needs the bleak package. On the Pi, install BaristaOS with "
    "its scale extra, then restart it."
)


class ScaleInputError(ValueError):
    """A setting that can't be used. ``field`` names it, when there is one."""

    def __init__(self, message: str, field: Optional[str] = None):
        super().__init__(message)
        self.field = field


class ScaleSaveError(RuntimeError):
    """The settings could not be written or removed. The old ones stay."""


class ScaleUnavailable(RuntimeError):
    """The scale isn't connected, or didn't take a command."""


@dataclass(frozen=True)
class ScaleConfig:
    protocol: str
    address: str


def config_from_body(body: object) -> ScaleConfig:
    """``{"protocol", "address"}``, checked. Raises on anything else."""
    if not isinstance(body, dict):
        raise ScaleInputError("Send a protocol and an address.")
    extra = set(body) - {"protocol", "address"}
    if extra:
        names = ", ".join(sorted(str(name) for name in extra))
        raise ScaleInputError(f"Unknown fields: {names}.")
    protocol = body.get("protocol")
    if not isinstance(protocol, str) or protocol not in ADAPTERS:
        raise ScaleInputError("Pick your scale from the list.", "protocol")
    address = body.get("address")
    cleaned = address.strip().upper() if isinstance(address, str) else ""
    if not _ADDRESS.fullmatch(cleaned):
        raise ScaleInputError(
            "Enter the scale's Bluetooth address, like AA:BB:CC:DD:EE:FF.", "address"
        )
    return ScaleConfig(protocol, cleaned)


class ScaleSettings:
    """The saved scale, or none. ``state_path`` None keeps it in memory."""

    def __init__(self, state_path: Optional[str] = DEFAULT_STATE_PATH):
        self.state_path = (
            os.path.realpath(expand_state_path(state_path)) if state_path else None
        )
        self._memory: Optional[ScaleConfig] = None

    def load(self) -> Optional[ScaleConfig]:
        """The saved scale. An unreadable file counts as none, and is kept."""
        path = self.state_path
        if path is None:
            return self._memory
        try:
            make_private(path, os.stat(path).st_mode)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            if not isinstance(payload, dict) or payload.pop("version", 0) != 1:
                raise ValueError("unknown version")
            return config_from_body(payload)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            print(f"Ignoring unreadable scale settings in {path}: {error}")
            return None

    def save(self, config: ScaleConfig) -> None:
        if self.state_path is None:
            self._memory = config
            return
        payload = {
            "version": FILE_VERSION,
            "protocol": config.protocol,
            "address": config.address,
        }
        try:
            write_private(self.state_path, json.dumps(payload), ".tmp-scale-")
        except OSError as error:
            raise ScaleSaveError(
                f"Could not save the scale to {self.state_path}: {error}"
            ) from error

    def clear(self) -> None:
        """Forget the scale. Clearing when none is saved is fine."""
        self._memory = None
        if self.state_path is None:
            return
        try:
            remove_private(self.state_path)
        except OSError as error:
            raise ScaleSaveError(
                f"Could not remove {self.state_path}: {error}"
            ) from error


def _bleak_client(address: str, on_disconnect: Callable[[Any], None]) -> Any:
    # Here and nowhere else, so bleak loads only for a saved scale.
    from bleak import BleakClient

    return BleakClient(address, disconnected_callback=on_disconnect)


class _Link:
    """The connection to one saved scale, on its own thread.

    A service replaces its link when the scale changes. The new link waits
    for the old one to let go of the scale before it connects.
    """

    def __init__(
        self,
        config: ScaleConfig,
        client: Callable[[str, Callable[[Any], None]], Any],
        on_weight: Callable[["_Link", float], None],
        retry: tuple[float, float],
        previous: Optional["_Link"],
    ):
        self.config = config
        self.connected = False
        self.problem: Optional[str] = None
        self.stale_after = ADAPTERS[config.protocol].stale_after
        self._client_for = client
        self._on_weight = on_weight
        self._retry = retry
        self._previous = previous
        # True once the current connection has sent a weight.
        self.got_weight = False
        self._stopping = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop: Optional[asyncio.Event] = None
        # The adapter and client in use, for a tare.
        self._session: Optional[tuple] = None
        self._thread = threading.Thread(target=self._run, name="scale", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the link to let go of the scale. Does not wait for it."""
        self._stopping.set()
        loop, stop = self._loop, self._stop
        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                # The loop has closed already.
                pass

    def join(self, timeout: float) -> None:
        self._thread.join(timeout)

    def tare(self) -> None:
        loop, session = self._loop, self._session
        if loop is None or session is None or not self.connected:
            raise ScaleUnavailable("The scale isn't connected.")
        adapter, client, uuid = session
        sending = self._write(client, uuid, adapter.tare())
        try:
            future = asyncio.run_coroutine_threadsafe(sending, loop)
        except RuntimeError as error:
            sending.close()
            raise ScaleUnavailable("The scale isn't connected.") from error
        try:
            future.result(IO_TIMEOUT)
        except Exception as error:
            future.cancel()
            raise ScaleUnavailable("The scale didn't answer. Try again.") from error

    def _run(self) -> None:
        previous, self._previous = self._previous, None
        if previous is not None:
            previous.join(CONNECT_TIMEOUT)
        try:
            asyncio.run(self._keep_connected())
        except Exception as error:
            # The thread is only for the scale: nothing else stops with it.
            self._fail(f"The scale connection stopped: {_reason(error)}")
        finally:
            self.connected = False
            self._session = None

    async def _keep_connected(self) -> None:
        self._stop = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        # A stop() that came before the loop was there set only this.
        if self._stopping.is_set():
            return
        delay = self._retry[0]
        while not self._stop.is_set():
            self.got_weight = False
            session = asyncio.ensure_future(self._connect_once())
            stopping = asyncio.ensure_future(self._stop.wait())
            await asyncio.wait({session, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if not session.done():
                session.cancel()
            try:
                await session
            except asyncio.CancelledError:
                pass
            except ImportError:
                stopping.cancel()
                # Trying again can't help until bleak is installed.
                self._fail(MISSING_BLEAK)
                return
            except Exception as error:
                self._fail(f"Can't reach the scale: {_reason(error)}")
            stopping.cancel()
            if self._stop.is_set():
                return
            if self.got_weight:
                delay = self._retry[0]
            try:
                await asyncio.wait_for(self._stop.wait(), delay)
            except asyncio.TimeoutError:
                delay = min(delay * 2, self._retry[1])

    async def _connect_once(self) -> None:
        """Connect, and read weights until the scale goes away."""
        lost = asyncio.Event()
        loop = asyncio.get_running_loop()

        def on_disconnect(_client) -> None:
            loop.call_soon_threadsafe(lost.set)

        client = self._client_for(self.config.address, on_disconnect)
        try:
            await asyncio.wait_for(client.connect(), CONNECT_TIMEOUT)
            await self._read(client, lost)
            raise ConnectionError("the connection was lost")
        finally:
            self.connected = False
            self._session = None
            try:
                await asyncio.wait_for(client.disconnect(), IO_TIMEOUT)
            except Exception:
                # It is gone already, which is what was wanted.
                pass

    async def _read(self, client, lost: asyncio.Event) -> None:
        adapter = ADAPTERS[self.config.protocol]()
        notify, write = _characteristics(client, adapter)

        def on_data(_sender, data) -> None:
            grams = adapter.feed(bytes(data))
            if grams is None or not math.isfinite(grams) or abs(grams) > YIELD_MAX_G:
                # No scale here weighs this much: the bytes were not a weight.
                return
            # Kept first: got_weight says the newest weight is this one's.
            self._on_weight(self, grams)
            self.got_weight = True

        await asyncio.wait_for(client.start_notify(notify, on_data), IO_TIMEOUT)
        await self._write(client, write, adapter.hello())
        self._session = (adapter, client, write)
        self.connected = True
        self.problem = None
        print(f"Scale connected: {adapter.label}")
        while not lost.is_set():
            try:
                await asyncio.wait_for(lost.wait(), adapter.heartbeat_seconds)
            except asyncio.TimeoutError:
                await self._write(client, write, adapter.heartbeat())

    @staticmethod
    async def _write(client, uuid: str, messages: list[bytes]) -> None:
        found = client.services.get_characteristic(uuid)
        # Some scales take only one of the two kinds of write.
        response = "write-without-response" not in found.properties
        for message in messages:
            await asyncio.wait_for(
                client.write_gatt_char(uuid, message, response=response), IO_TIMEOUT
            )

    def _fail(self, problem: str) -> None:
        """Remember what is wrong. Printed once until the scale connects."""
        if self.problem is None and not self._stopping.is_set():
            print(problem)
        self.problem = problem


def _characteristics(client, adapter: ScaleAdapter) -> tuple[str, str]:
    pairs = zip(adapter.notify_uuids, adapter.write_uuids)
    for index, (notify, write) in enumerate(pairs):
        if all(client.services.get_characteristic(uuid) for uuid in (notify, write)):
            adapter.selected(index)
            return notify, write
    raise ConnectionError(f"it does not answer as a {adapter.label} scale")


def _reason(error: BaseException) -> str:
    if isinstance(error, FileNotFoundError):
        # The system's Bluetooth service has no socket to talk to.
        return "Bluetooth isn't running on this machine"
    return str(error) or type(error).__name__


class ScaleService:
    """The saved scale, its connection, and the weights of the last minute."""

    def __init__(
        self,
        settings: Optional[ScaleSettings] = None,
        client: Callable[[str, Callable[[Any], None]], Any] = _bleak_client,
        retry: tuple[float, float] = RETRY_SECONDS,
        now: Callable[[], float] = time.monotonic,
    ):
        """
        Args:
            settings: Where the scale is saved. Omitted, in memory only.
            client: Makes a BLE client for an address. Tests pass a fake.
            retry: Seconds before the first new try, and the longest wait.
            now: The shot log's monotonic clock.
        """
        self.settings = settings if settings is not None else ScaleSettings(None)
        self._client = client
        self._retry = retry
        self._now = now
        # Settings changes, start and stop, one at a time.
        self._control = threading.Lock()
        self._config = self.settings.load()
        self._link: Optional[_Link] = None
        # How many apps have started it and not stopped it: dashboards on one
        # settings file share one service.
        self._users = 0
        # The weights, oldest first: (time, grams).
        self._lock = threading.Lock()
        self._weights: deque[tuple[float, float]] = deque(maxlen=6000)

    @property
    def state_path(self) -> Optional[str]:
        return self.settings.state_path

    def start(self) -> None:
        """Connect to the saved scale, if there is one."""
        with self._control:
            self._users += 1
            if self._users == 1:
                self._replace_link()

    def stop(self) -> None:
        """Undo one :meth:`start`. The last one lets go of the scale."""
        with self._control:
            if self._users == 0:
                return
            self._users -= 1
            if self._users:
                return
            link = self._link
            self._replace_link()
        if link is not None:
            link.join(IO_TIMEOUT)

    def save(self, config: ScaleConfig) -> None:
        with self._control:
            self.settings.save(config)
            self._config = config
            self._replace_link()

    def clear(self) -> None:
        with self._control:
            self.settings.clear()
            self._config = None
            self._replace_link()

    def _replace_link(self) -> None:
        """Drop the current link, and open one for the settings in use now."""
        previous = self._link
        if previous is not None:
            previous.stop()
        with self._lock:
            self._link = None
            self._weights.clear()
            if self._users and self._config is not None:
                # Made under the lock: its first weight waits for _link.
                self._link = _Link(
                    self._config, self._client, self._accept, self._retry, previous
                )

    def _accept(self, link: _Link, grams: float) -> None:
        now = self._now()
        with self._lock:
            if link is not self._link:
                # From a scale that has been replaced.
                return
            self._weights.append((now, grams))
            while self._weights[0][0] < now - KEEP_SECONDS:
                self._weights.popleft()

    def tare(self) -> None:
        """Zero the scale. Raises :class:`ScaleUnavailable`."""
        link = self._link
        if link is None:
            raise ScaleUnavailable("The scale isn't connected.")
        link.tare()

    def public(self) -> dict:
        """What Settings shows."""
        config, link = self._config, self._link
        payload: dict = {
            "configured": config is not None,
            "protocols": [
                {"id": key, "label": adapter.label} for key, adapter in ADAPTERS.items()
            ],
        }
        if config is not None:
            payload["protocol"] = config.protocol
            payload["address"] = config.address
            payload["connected"] = link is not None and link.connected
            payload["problem"] = link.problem if link is not None else None
        return payload

    def live(self) -> Optional[dict]:
        """The cup now, for ``GET /api/status``. None without a saved scale."""
        link = self._link
        if self._config is None:
            return None
        connected = link is not None and link.connected
        weight = flow = None
        # The weights outlive a dropped connection, for the shot's yield. They
        # are not the cup now until the new connection has sent one.
        if link is not None and connected and link.got_weight:
            now = self._now()
            with self._lock:
                weights = list(self._weights)
            if weights and now - weights[-1][0] <= link.stale_after:
                weight = round(weights[-1][1], 1)
                flow = _flow(weights)
        return {"connected": connected, "weight_g": weight, "flow_gs": flow}

    def yield_between(self, start: float, end: float) -> Optional[float]:
        """The cup's final weight for a shot whose water ran ``start`` to ``end``.

        The last steady weight, up to :data:`DRIP_SECONDS` after the water
        stopped, so lifting the cup before the shot is saved does not count,
        and nor does another cup put down in its place.
        None when the scale was not weighing as the water stopped, or the
        cup is empty. Called with the shot log's lock held: it only reads
        memory.
        """
        with self._lock:
            link = self._link
            weights = [
                item for item in self._weights if start <= item[0] <= end + DRIP_SECONDS
            ]
        if link is None:
            return None
        kept = None
        for before, item in zip(weights, weights[1:]):
            stopped = item[0] > end
            if stopped and (kept is None or kept[0] < end - link.stale_after):
                # Nothing steady was in the cup as the water stopped.
                return None
            gap = item[0] - before[0]
            allowed = max(STEADY_GRAMS, POUR_MAX_GS * gap)
            if gap <= link.stale_after and abs(item[1] - before[1]) <= allowed:
                if item[1] >= MIN_YIELD_G:
                    kept = item
            elif stopped:
                # The cup was moved: what comes after may be another one.
                break
        if kept is None or kept[0] < end - link.stale_after:
            return None
        return round(kept[1], 1)


def _flow(weights: list) -> Optional[float]:
    """Grams a second over the last moment. None when the cup was moved."""
    at, grams = weights[-1]
    recent = [item for item in weights if item[0] >= at - FLOW_SECONDS]
    since = at - recent[0][0]
    if since < FLOW_SECONDS / 2:
        return None
    rate = (grams - recent[0][1]) / since
    if abs(rate) > POUR_MAX_GS:
        return None
    return round(max(rate, 0.0), 1)
