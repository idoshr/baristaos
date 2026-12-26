"""Shot targets: the time window and volume behind the dial-in hint (#27)."""

import io
import json
import unittest
from contextlib import redirect_stdout

import jsonschema

from baristaos.machine_profile import global_settings
from baristaos.shot_history import ShotHistory
from baristaos.shot_targets import DEFAULT_TARGETS, ShotTargets, targets_from_env
from baristaos.test.test_contracts import _response_schema
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer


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
            },
        )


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

    def test_bad_values_are_logged_once_and_do_not_stop_it(self):
        targets, printed = self._run(SHOT_TIME_LOW_S="soon", SHOT_TARGET_ML="lots")
        self.assertEqual(targets, [25, 30, None])
        self.assertEqual(printed.count("WARNING: SHOT_TIME_LOW_S="), 1)
        self.assertEqual(printed.count("WARNING: SHOT_TARGET_ML="), 1)


if __name__ == "__main__":
    unittest.main()
