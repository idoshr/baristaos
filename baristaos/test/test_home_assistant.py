"""Home Assistant publishes must not freeze the render loop."""

import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from baristaos.analog_sensor.analog_sensor import ADCInterface
from baristaos.analog_sensor.pressure_analog_sensor import PressureAnalogSensor
from baristaos.app import BaristaOS
from baristaos.home_assistant import DEFAULT_TIMEOUT, HomeAssistantPublisher, State
from baristaos.shot_history import ShotHistory
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

ROOT = Path(__file__).resolve().parents[2]


class SteadyADC(ADCInterface):
    def __init__(self, voltage=1.5):
        self._voltage = voltage

    def read(self):
        return min(self._voltage / 5.0, 1.0)

    @property
    def voltage(self):
        return self._voltage


class SlowClient:
    """Blocks inside set_state the way a black-holed HA host would."""

    def __init__(self, delay=10.0):
        self.delay = delay
        self.calls = 0
        self.started = threading.Event()

    def set_state(self, state):
        self.calls += 1
        self.started.set()
        time.sleep(self.delay)


class RecoveringClient:
    def __init__(self):
        self.fail = True
        self.failures = 0
        self.successes = 0
        self.states = []
        self.entities = []

    def set_state(self, state):
        if self.fail:
            self.failures += 1
            raise ConnectionError("home assistant down")
        self.successes += 1
        self.states.append(state.state)
        self.entities.append(state.entity_id)


def _pressure(name):
    return PressureAnalogSensor(adc=SteadyADC(), name=name, max_pressure_mpa=2.0)


def _server():
    return StatusServer(
        port=0,
        tank=WaterTank(state_path=None),
        shot_history=ShotHistory(state_path=None),
    )


class TestTimeoutKwargs(unittest.TestCase):
    def test_client_is_built_with_connect_and_read_timeouts(self):
        with mock.patch("baristaos.home_assistant.Client") as client:
            from main import build_home_assistant_client

            build_home_assistant_client(
                {
                    "HA_ENABLE": "true",
                    "HA_URL": "http://ha.local:8123",
                    "HA_TOKEN": "token",
                }
            )
        client.assert_called_once_with(
            "http://ha.local:8123/api",
            "token",
            verify_ssl=True,
            timeout=DEFAULT_TIMEOUT,
        )
        self.assertEqual(DEFAULT_TIMEOUT, (2.0, 3.0))


class TestPublisher(unittest.TestCase):
    def test_recovers_when_the_client_starts_succeeding(self):
        client = RecoveringClient()
        publisher = HomeAssistantPublisher(client, min_backoff=0.01, max_backoff=0.05)
        publisher.submit([State("sensor.espresso_machine_state", "ready")])
        publisher.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and client.failures < 1:
                time.sleep(0.01)
            self.assertGreaterEqual(client.failures, 1)
            client.fail = False
            while time.monotonic() < deadline and client.successes < 1:
                time.sleep(0.01)
            self.assertGreaterEqual(client.successes, 1)
        finally:
            publisher.stop()

    def test_only_the_latest_snapshot_is_published(self):
        client = RecoveringClient()
        client.fail = False
        publisher = HomeAssistantPublisher(client)
        publisher.submit([State("sensor.espresso_machine_state", "old")])
        publisher.submit([State("sensor.espresso_machine_state", "new")])
        publisher.start()
        try:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and not client.states:
                time.sleep(0.01)
        finally:
            publisher.stop()
        self.assertEqual(client.states, ["new"])


class TestRenderLoop(unittest.TestCase):
    def test_slow_client_does_not_stall_the_loop(self):
        client = SlowClient(delay=10.0)
        server = _server()
        server.start = lambda: None
        ticks = {"n": 0}
        real = server.classifier.update

        def spy(*args, **kwargs):
            ticks["n"] += 1
            return real(*args, **kwargs)

        server.classifier.update = spy
        app = BaristaOS(
            analog_devices=[_pressure("Head"), _pressure("Boiler")],
            client_ha=client,
            web_server=server,
            render_interval=0.05,
            ha_update_interval=0,
        )
        started = time.monotonic()
        loop = {}

        def stop():
            # stop() joins the worker, which is blocked in the 10 s call.
            # The rate below is the render loop only, before that join.
            loop["elapsed"] = time.monotonic() - started
            HomeAssistantPublisher.stop(app._publisher)

        app._publisher.stop = stop
        completed = app.run(max_seconds=1.0)
        elapsed = loop["elapsed"]
        self.assertGreaterEqual(client.calls, 1)
        self.assertLess(elapsed, 3.0)
        self.assertGreaterEqual(completed / elapsed, 9)
        self.assertGreaterEqual(ticks["n"] / elapsed, 9)

    def test_publishes_machine_shot_and_tank(self):
        client = RecoveringClient()
        client.fail = False
        server = _server()
        app = BaristaOS(
            analog_devices=[_pressure("Head")],
            client_ha=client,
            web_server=server,
            render_interval=0,
            ha_update_interval=0,
        )
        app._publisher.start()
        try:
            for _ in range(3):
                app._tick()
            deadline = time.monotonic() + 2.0
            wanted = {
                "sensor.espresso_machine_head_pressure",
                "sensor.espresso_machine_state",
                "sensor.espresso_machine_shot",
                "sensor.espresso_water_tank",
            }
            while time.monotonic() < deadline and not wanted.issubset(client.entities):
                time.sleep(0.01)
        finally:
            app._publisher.stop()

        self.assertTrue(wanted.issubset(set(client.entities)))

    def test_failed_sensor_is_left_out_of_the_snapshot(self):
        sensor = _pressure("Boiler")
        server = _server()
        app = BaristaOS(
            analog_devices=[sensor],
            client_ha=RecoveringClient(),
            web_server=server,
            render_interval=0,
            ha_update_interval=0,
        )
        sensor.adc.read = mock.Mock(side_effect=OSError(121, "Remote I/O error"))
        app._tick()
        ids = {state.entity_id for state in app._ha_states()}
        self.assertNotIn("sensor.espresso_machine_boiler_pressure", ids)
        self.assertIn("sensor.espresso_machine_state", ids)

    def test_misleading_comment_is_gone(self):
        source = (ROOT / "baristaos" / "app.py").read_text(encoding="utf-8")
        self.assertNotIn("can't stall sensor sampling", source)
        self.assertIn("cannot stall", source)


class TestPublisherSkipsUnchangedStates(unittest.TestCase):
    def _run_until(self, publisher, client, count):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and len(client.states) < count:
            time.sleep(0.01)

    def test_an_unchanged_entity_is_not_posted_again(self):
        client = RecoveringClient()
        client.fail = False
        publisher = HomeAssistantPublisher(client, refresh_interval=3600)
        publisher.start()
        try:
            publisher.submit([State("sensor.a", "1"), State("sensor.b", "x")])
            self._run_until(publisher, client, 2)
            publisher.submit([State("sensor.a", "1"), State("sensor.b", "y")])
            self._run_until(publisher, client, 3)
            time.sleep(0.3)
        finally:
            publisher.stop()
        self.assertEqual(client.entities, ["sensor.a", "sensor.b", "sensor.b"])

    def test_every_entity_is_refreshed_after_the_interval(self):
        client = RecoveringClient()
        client.fail = False
        publisher = HomeAssistantPublisher(client, refresh_interval=0.0)
        publisher.start()
        try:
            publisher.submit([State("sensor.a", "1")])
            self._run_until(publisher, client, 1)
            publisher.submit([State("sensor.a", "1")])
            self._run_until(publisher, client, 2)
        finally:
            publisher.stop()
        self.assertEqual(client.states, ["1", "1"])


class TestTankStateWithoutCapacity(unittest.TestCase):
    def test_an_unset_tank_is_unknown_not_none(self):
        from baristaos.home_assistant import machine_states

        tank = WaterTank(capacity_ml=None, state_path=None)
        machine = {"state": "ready", "label": "Ready", "severity": "good"}
        states = {
            s.entity_id: s.state for s in machine_states(machine, tank.snapshot())
        }
        self.assertEqual(states["sensor.espresso_water_tank"], "unknown")


class _Response:
    def __init__(self, status_code):
        self.status_code = status_code


class RestartingClient:
    """Answers 201 for an entity it does not hold, like Home Assistant."""

    def __init__(self):
        self.held = set()
        self.posts = []
        self.fail = False

    def set_state(self, state):
        if self.fail:
            raise ConnectionError("restarting")
        self.posts.append(state.entity_id)
        created = state.entity_id not in self.held
        self.held.add(state.entity_id)
        return _Response(201 if created else 200)


class TestPublisherNoticesARestart(unittest.TestCase):
    MACHINE = "sensor.espresso_machine_state"

    def _snapshot(self):
        return [State(self.MACHINE, "ready"), State("sensor.tank", "900")]

    def _settle(self, publisher, client, predicate):
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not predicate():
            time.sleep(0.01)
        time.sleep(0.05)

    def test_a_restart_on_an_idle_machine_resends_everything(self):
        client = RestartingClient()
        publisher = HomeAssistantPublisher(client, refresh_interval=3600)
        publisher.start()
        try:
            publisher.submit(self._snapshot())
            self._settle(publisher, client, lambda: len(client.posts) >= 2)
            # Idle: the tank is unchanged, only the heartbeat is sent.
            publisher.submit(self._snapshot())
            self._settle(publisher, client, lambda: len(client.posts) >= 3)
            self.assertEqual(client.posts[2:], [self.MACHINE])
            client.held.clear()  # Home Assistant restarts
            client.posts.clear()
            publisher.submit(self._snapshot())
            self._settle(publisher, client, lambda: "sensor.tank" in client.posts)
        finally:
            publisher.stop()
        self.assertIn("sensor.tank", client.posts)
        self.assertEqual(client.held, {self.MACHINE, "sensor.tank"})

    def test_a_failed_push_forgets_what_was_sent(self):
        client = RestartingClient()
        publisher = HomeAssistantPublisher(
            client, min_backoff=0.01, max_backoff=0.02, refresh_interval=3600
        )
        publisher.start()
        try:
            publisher.submit(self._snapshot())
            self._settle(publisher, client, lambda: len(client.posts) >= 2)
            client.fail = True
            publisher.submit(
                [State(self.MACHINE, "brewing"), State("sensor.tank", "900")]
            )
            time.sleep(0.1)
            client.posts.clear()
            client.fail = False
            self._settle(publisher, client, lambda: "sensor.tank" in client.posts)
        finally:
            publisher.stop()
        self.assertIn("sensor.tank", client.posts)
