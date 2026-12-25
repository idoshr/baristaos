"""Heat-soak timer: time since the machine came on, against a target (#179)."""

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

import jsonschema

from baristaos.heat_soak import DEFAULT_MINUTES, heat_soak_block, minutes_from_env
from baristaos.machine_state import MachineState, MachineStateClassifier
from baristaos.shot_history import ShotHistory
from baristaos.test.test_contracts import _response_schema
from baristaos.test.test_machine_state import FakeClock
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer


class TestMinutesFromEnv(unittest.TestCase):
    def _parse(self, value=None):
        env = {} if value is None else {"HEAT_SOAK_MINUTES": value}
        out = io.StringIO()
        with redirect_stdout(out):
            minutes = minutes_from_env(env)
        return minutes, out.getvalue()

    def test_unset_or_blank_is_the_default_quietly(self):
        self.assertEqual(DEFAULT_MINUTES, 25)
        self.assertEqual(self._parse(), (25, ""))
        self.assertEqual(self._parse("  "), (25, ""))

    def test_a_number_is_used_and_zero_is_off(self):
        self.assertEqual(self._parse(" 40 "), (40, ""))
        self.assertEqual(self._parse("12.5"), (12.5, ""))
        self.assertEqual(self._parse("0"), (0, ""))

    def test_a_bad_value_warns_once_and_keeps_the_default(self):
        for value in ("soon", "-1", "nan", "inf", "1e308"):
            with self.subTest(value=value):
                minutes, printed = self._parse(value)
                self.assertEqual(minutes, 25)
                self.assertEqual(printed.count("WARNING"), 1)
                self.assertIn(f"HEAT_SOAK_MINUTES='{value}'", printed)


class TestHeatSoakBlock(unittest.TestCase):
    def test_counts_down_then_is_ready_at_the_target(self):
        self.assertEqual(
            heat_soak_block(25.0, 612.44),
            {
                "target_minutes": 25.0,
                "elapsed_seconds": 612.4,
                "remaining_seconds": 887.6,
                "ready": False,
            },
        )
        self.assertFalse(heat_soak_block(25.0, 1499.9)["ready"])
        done = heat_soak_block(25.0, 1500.0)
        self.assertTrue(done["ready"])
        self.assertEqual(done["remaining_seconds"], 0.0)

    def test_omitted_when_disabled_or_not_on(self):
        self.assertIsNone(heat_soak_block(0, 60.0))
        self.assertIsNone(heat_soak_block(25.0, None))


class _Clocked(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        for module in ("machine_state", "web.status_server"):
            patcher = mock.patch(f"baristaos.{module}.monotonic", self.clock)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.classifier = MachineStateClassifier()

    def hold(self, head, boiler, flow=0.0, seconds=3.0):
        """Hold one reading for ``seconds``; return the published state."""
        state = None
        for _ in range(int(seconds / 0.5)):
            self.clock.advance(0.5)
            state = self.classifier.update(head, boiler, flow)
        return state


class TestMachineOnClock(_Clocked):
    def test_starts_on_leaving_off(self):
        self.assertIsNone(self.classifier.on_seconds)
        self.assertEqual(self.hold(0.0, 0.0), MachineState.OFF)
        self.assertIsNone(self.classifier.on_seconds)
        self.assertEqual(self.hold(2.2, 0.0), MachineState.HEATING)
        self.assertLess(self.classifier.on_seconds, 3.0)
        self.clock.advance(600)
        self.assertGreater(self.classifier.on_seconds, 600)

    def test_a_machine_already_on_counts_from_the_first_reading(self):
        self.assertEqual(self.hold(2.2, 1.2), MachineState.READY)
        self.assertLess(self.classifier.on_seconds, 3.0)

    def test_off_and_on_again_restarts_it(self):
        self.hold(2.2, 1.2, seconds=60)
        self.assertEqual(self.hold(0.0, 0.0), MachineState.OFF)
        self.assertIsNone(self.classifier.on_seconds)
        self.hold(2.2, 0.0)
        self.assertLess(self.classifier.on_seconds, 3.0)

    def test_shot_flush_steaming_and_pressure_high_do_not_restart_it(self):
        self.hold(2.2, 1.2, seconds=60)
        self.assertEqual(self.hold(9.0, 1.2, flow=1.4), MachineState.BREWING)
        self.assertEqual(self.hold(0.0, 1.2), MachineState.READY)
        # A flush moves water with no brew pressure at the head.
        self.assertEqual(self.hold(1.0, 1.2, flow=2.0), MachineState.READY)
        boiler, seen = 1.2, set()
        for _ in range(8):
            boiler -= 0.05
            seen.add(self.hold(2.2, boiler, seconds=0.5))
        self.assertIn(MachineState.STEAMING, seen)
        self.assertEqual(self.hold(2.2, 1.9, seconds=9), MachineState.OVERPRESSURE)
        self.assertGreater(self.classifier.on_seconds, 75)

    def test_a_sensor_gap_hides_the_time_but_keeps_counting(self):
        self.hold(2.2, 1.2, seconds=60)
        self.assertEqual(self.hold(None, None), MachineState.UNKNOWN)
        self.assertIsNone(self.classifier.on_seconds)
        self.hold(2.2, 1.2)
        self.assertGreater(self.classifier.on_seconds, 60)

    def test_without_a_boiler_reading_it_never_starts(self):
        # Ready is published with no boiler sensor, machine on or not.
        self.assertEqual(self.hold(0.0, None), MachineState.READY)
        self.assertIsNone(self.classifier.on_seconds)


class TestStatusBlock(_Clocked):
    def _server(self, **kwargs):
        return StatusServer(
            tank=WaterTank(state_path=None),
            classifier=self.classifier,
            shot_history=ShotHistory(state_path=None),
            **kwargs,
        )

    def test_status_carries_the_block_only_while_on(self):
        server = self._server()
        client = server.app.test_client()
        self.assertNotIn("heat_soak", client.get("/api/status").get_json())
        self.hold(0.0, 0.0)
        self.assertNotIn("heat_soak", client.get("/api/status").get_json())
        self.hold(2.2, 0.0)
        status = client.get("/api/status").get_json()
        jsonschema.validate(status, _response_schema("/api/status"))
        self.assertEqual(status["heat_soak"]["target_minutes"], 25)
        self.assertFalse(status["heat_soak"]["ready"])
        self.assertNotIn("heat_soak", status["machine"])
        self.clock.advance(25 * 60)
        soak = client.get("/api/status").get_json()["heat_soak"]
        self.assertTrue(soak["ready"])
        self.assertEqual(soak["remaining_seconds"], 0)

    def test_a_machine_coming_on_mid_request_never_pairs_off_with_a_timer(self):
        server = self._server()
        self.hold(0.0, 0.0)
        lock = self.classifier._lock
        test = self

        class ComesOnAfterFirstRead:
            """The render loop wins the lock as soon as the request lets go."""

            reads = 0

            def __enter__(self):
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()
                self.reads += 1
                if self.reads == 1:
                    test.classifier._lock = lock
                    test.hold(2.2, 0.0)

        self.classifier._lock = ComesOnAfterFirstRead()
        status = server.status_payload()
        self.assertEqual(self.classifier.state, MachineState.HEATING)
        self.assertEqual(status["machine"]["state"], MachineState.OFF)
        self.assertNotIn("heat_soak", status)

    def test_zero_minutes_omits_the_block(self):
        server = self._server(heat_soak_minutes=0)
        self.hold(2.2, 1.2)
        self.assertNotIn("heat_soak", server.status_payload())


class TestMainWiring(unittest.TestCase):
    def _run(self, value):
        from baristaos.test.test_main_import import _NO_SENSORS, TestMainImport

        script = _NO_SENSORS + (
            "\n_, _, _, serve, _ = main.build_from_env(sim=False)\n"
            'print("SOAK", serve.heat_soak_minutes)\n'
        )
        runner = TestMainImport("test_import_with_web_enabled_creates_no_state")
        runner.setUp()
        try:
            return runner._run(script, HEAT_SOAK_MINUTES=value).stdout
        finally:
            runner.doCleanups()

    def test_main_passes_the_target_to_the_dashboard(self):
        self.assertIn("SOAK 0.0", self._run("0"))

    def test_a_bad_value_is_logged_once(self):
        printed = self._run("soon")
        self.assertIn("SOAK 25.0", printed)
        self.assertEqual(printed.count("WARNING: HEAT_SOAK_MINUTES="), 1)


if __name__ == "__main__":
    unittest.main()
