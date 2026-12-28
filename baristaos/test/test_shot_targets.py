"""Shot targets: the time window and volume behind the dial-in hint (#27)."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

import jsonschema

from baristaos.app import BaristaOS
from baristaos.machine_profile import global_settings
from baristaos.shot_history import ShotHistory
from baristaos.shot_targets import DEFAULT_TARGETS, ShotTargets, targets_from_env
from baristaos.test.test_contracts import _response_schema
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer, collect_sensor_readings


def _parse(low=None, high=None, volume=None):
    names = ("SHOT_TIME_LOW_S", "SHOT_TIME_HIGH_S", "SHOT_TARGET_ML")
    env = {
        name: value
        for name, value in zip(names, (low, high, volume))
        if value is not None
    }
    out = io.StringIO()
    with redirect_stdout(out):
        targets = targets_from_env(env)
    return targets, out.getvalue()


class TestTargetsFromEnv(unittest.TestCase):
    def test_unset_or_blank_is_the_default_quietly(self):
        self.assertEqual(DEFAULT_TARGETS, ShotTargets(25, 30, None))
        self.assertEqual(_parse(), (DEFAULT_TARGETS, ""))
        self.assertEqual(_parse(" ", "", " "), (DEFAULT_TARGETS, ""))

    def test_values_are_used(self):
        self.assertEqual(_parse(" 28 ", "35.5", "40"), (ShotTargets(28, 35.5, 40), ""))
        self.assertEqual(_parse(high="33"), (ShotTargets(25, 33), ""))
        self.assertEqual(_parse(volume="0"), (DEFAULT_TARGETS, ""))

    def test_a_bad_window_warns_once_and_keeps_the_default(self):
        for low, high in (
            ("soon", None),
            ("soon", "later"),
            (None, "nan"),
            (None, "inf"),
            ("0", None),
            ("-5", "30"),
            ("30", "25"),
            ("28", "28"),
            ("32", None),
        ):
            with self.subTest(low=low, high=high):
                targets, printed = _parse(low, high, "40")
                self.assertEqual(targets, ShotTargets(25, 30, 40))
                self.assertEqual(printed.count("WARNING"), 1)
                self.assertIn(repr(low if low is not None else high), printed)

    def test_a_bad_volume_warns_once_and_leaves_the_window(self):
        for volume in ("a cup", "-1", "nan", "inf"):
            with self.subTest(volume=volume):
                targets, printed = _parse("28", "35", volume)
                self.assertEqual(targets, ShotTargets(28, 35))
                self.assertEqual(printed.count("WARNING"), 1)
                self.assertIn(f"SHOT_TARGET_ML={volume!r}", printed)

    def _head_and_dose(self, **env):
        out = io.StringIO()
        with redirect_stdout(out):
            targets = targets_from_env(env)
        head = (targets.head_low_bar, targets.head_high_bar)
        return head, targets.dose_g, out.getvalue()

    def test_the_head_target_and_dose_are_used(self):
        self.assertEqual(self._head_and_dose(), ((8, 10), None, ""))
        got = self._head_and_dose(
            HEAD_TARGET_LOW_BAR="5.5", HEAD_TARGET_HIGH_BAR="7", DEFAULT_DOSE_G="17.5"
        )
        self.assertEqual(got, ((5.5, 7), 17.5, ""))
        self.assertEqual(self._head_and_dose(DEFAULT_DOSE_G="0")[1:], (None, ""))

    def test_a_bad_head_target_or_dose_warns_once(self):
        for env in (
            {"HEAD_TARGET_LOW_BAR": "11"},
            {"HEAD_TARGET_HIGH_BAR": "high"},
            {"HEAD_TARGET_LOW_BAR": "9", "HEAD_TARGET_HIGH_BAR": "6"},
            {"DEFAULT_DOSE_G": "-1"},
            {"DEFAULT_DOSE_G": "0.04"},
            {"DEFAULT_DOSE_G": "101"},
            {"DEFAULT_DOSE_G": "nan"},
        ):
            with self.subTest(env=env):
                head, dose, printed = self._head_and_dose(**env)
                self.assertEqual((head, dose), ((8, 10), None))
                self.assertEqual(printed.count("WARNING"), 1)


class TestServedTargets(unittest.TestCase):
    def _globals(self, **kwargs):
        server = StatusServer(
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
            **kwargs,
        )
        client = server.app.test_client()
        status = client.get("/api/status").get_json()
        jsonschema.validate(status, _response_schema("/api/status"))
        listed = client.get("/api/machine-profiles").get_json()["globals"]
        self.assertEqual(status["globals"], listed)
        return listed

    def test_the_default_is_what_it_was(self):
        self.assertEqual(self._globals(), global_settings())

    def test_configured_targets_are_served(self):
        self.assertEqual(
            self._globals(shot_targets=ShotTargets(28, 35, 40)),
            {
                "shot_time_low_s": 28,
                "shot_time_high_s": 35,
                "shot_target_ml": 40,
                "ml_per_cup": 36,
                "head_target_low_bar": 8,
                "head_target_high_bar": 10,
            },
        )

    def test_the_head_target_and_dose_are_served(self):
        served = self._globals(
            shot_targets=ShotTargets(head_low_bar=5, head_high_bar=7, dose_g=17)
        )
        self.assertEqual(served["head_target_low_bar"], 5)
        self.assertEqual(served["head_target_high_bar"], 7)
        self.assertEqual(served["default_dose_g"], 17)


class TestExpectedSensors(unittest.TestCase):
    def _expected(self, **env):
        import main

        with mock.patch.dict(os.environ, env):
            return main.expected_sensors()

    def test_the_room_sensor_follows_its_setting(self):
        names = [s["name"] for s in self._expected(DHT_ENABLE="false")]
        self.assertEqual(names, ["Head", "Boiler", "Brew"])
        room = self._expected(DHT_ENABLE="", DHT_PIN="17")[-1]
        self.assertEqual(room["name"], "Environment")
        self.assertEqual((room["input"], room["setting"]), ("GPIO 17", "DHT_ENABLE"))

    def test_the_simulator_does_not_read_the_room_sensor_setting(self):
        import main

        for value in ("false", "maybe"):
            with mock.patch.dict(os.environ, {"DHT_ENABLE": value}):
                names = [s["name"] for s in main.expected_sensors(sim=True)]
            self.assertEqual(names, ["Head", "Boiler", "Brew", "Environment"])

    def test_the_status_lists_them_only_when_known(self):
        expected = self._expected(DHT_ENABLE="true")
        for sensors in ((), expected):
            server = StatusServer(
                tank=WaterTank(state_path=None),
                shot_history=ShotHistory(state_path=None),
                expected_sensors=sensors,
            )
            status = server.app.test_client().get("/api/status").get_json()
            jsonschema.validate(status, _response_schema("/api/status"))
            self.assertEqual(status.get("expected_sensors", []), list(sensors))
            self.assertEqual(status["machine"]["ready_max_bar"], 1.6)

    def test_with_no_sensor_at_all_the_dashboard_still_runs(self):
        with self.assertRaises(ValueError):
            BaristaOS().run(max_ticks=1)
        server = StatusServer(
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
            expected_sensors=self._expected(DHT_ENABLE="false"),
        )
        with mock.patch.object(server, "start") as start:
            ticks = BaristaOS(web_server=server, render_interval=0.01).run(max_ticks=2)
        self.assertEqual(ticks, 2)
        start.assert_called_once()
        status = server.app.test_client().get("/api/status").get_json()
        self.assertEqual((status["pressure"], status["flow"]), ([], []))
        self.assertEqual(status["machine"]["state"], "unknown")

    def test_with_no_sensor_and_a_taken_port_it_stops_for_a_retry(self):
        server = StatusServer(
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
        )
        # Werkzeug ends the listener's thread when it cannot bind.
        with mock.patch.object(server.app, "run"):
            with self.assertRaisesRegex(RuntimeError, "could not listen"):
                BaristaOS(web_server=server, render_interval=0.01).run(max_seconds=10)

    def test_a_temperature_only_sensor_has_no_humidity(self):
        probe = SimpleNamespace(
            name="Boiler temperature", temperature=93.26, message=""
        )
        for ok, value in ((True, 93.3), (False, None)):
            health = {probe.name: {"ok": ok}}
            entry = collect_sensor_readings([probe], health)["other"][0]
            self.assertEqual(entry["temperature_c"], value)
            self.assertNotIn("humidity_pct", entry)


class TestMainWiring(unittest.TestCase):
    def _run(self, **env):
        from baristaos.test.test_main_import import _NO_SENSORS, TestMainImport

        script = _NO_SENSORS + (
            "\nimport json\n_, _, _, serve, _ = main.build_from_env(sim=False)\n"
            "t = serve.shot_targets\n"
            'print("TARGETS", json.dumps([t.low_s, t.high_s, t.volume_ml]))\n'
        )
        runner = TestMainImport("test_import_with_web_enabled_creates_no_state")
        runner.setUp()
        try:
            printed = runner._run(script, **env).stdout
        finally:
            runner.doCleanups()
        line = next(x for x in printed.splitlines() if x.startswith("TARGETS "))
        return json.loads(line[len("TARGETS ") :]), printed

    def test_main_passes_the_targets_to_the_dashboard(self):
        targets, _ = self._run(
            SHOT_TIME_LOW_S="28", SHOT_TIME_HIGH_S="35", SHOT_TARGET_ML="40"
        )
        self.assertEqual(targets, [28, 35, 40])

    def test_main_tells_the_dashboard_which_sensors_to_expect(self):
        from baristaos.test.test_main_import import _NO_SENSORS, TestMainImport

        script = _NO_SENSORS + (
            "\n_, _, _, serve, _ = main.build_from_env(sim=False)\n"
            'print("EXPECTED", *[s["name"] for s in serve.expected_sensors])\n'
        )
        runner = TestMainImport("test_import_with_web_enabled_creates_no_state")
        runner.setUp()
        try:
            printed = runner._run(script, DHT_ENABLE="true").stdout
        finally:
            runner.doCleanups()
        self.assertIn("EXPECTED Head Boiler Brew Environment", printed)

    def test_bad_values_are_logged_once_and_do_not_stop_it(self):
        targets, printed = self._run(SHOT_TIME_LOW_S="soon", SHOT_TARGET_ML="lots")
        self.assertEqual(targets, [25, 30, None])
        self.assertEqual(printed.count("WARNING: SHOT_TIME_LOW_S="), 1)
        self.assertEqual(printed.count("WARNING: SHOT_TARGET_ML="), 1)


if __name__ == "__main__":
    unittest.main()
