"""The machine state thresholds set by environment variables (#22)."""

import inspect
import io
import json
import re
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from unittest import mock

import jsonschema

from baristaos.machine_state import MachineState, MachineStateClassifier
from baristaos.machine_thresholds import (
    _ENV,
    DEFAULT_THRESHOLDS,
    ENV_NAMES,
    build_classifier,
    thresholds_from_env,
    thresholds_of,
)
from baristaos.shot_history import ShotHistory
from baristaos.test.test_appartamento_warmup import MilliClock
from baristaos.test.test_contracts import _response_schema
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

README = Path(__file__).resolve().parents[2] / "README.md"
# Accepted by the constructor, but they no longer change anything.
UNUSED = {"pump_head_bar", "pressure_hold_seconds", "max_flowless_brew_seconds"}


def _parse(**env):
    out = io.StringIO()
    with redirect_stdout(out):
        thresholds = thresholds_from_env(env)
    return thresholds, out.getvalue()


class TestThresholdsFromEnv(unittest.TestCase):
    def test_the_defaults_are_the_classifiers(self):
        parameters = inspect.signature(MachineStateClassifier).parameters
        defaults = {
            name: parameter.default
            for name, parameter in parameters.items()
            if name != "shot_history" and name not in UNUSED
        }
        self.assertEqual(asdict(DEFAULT_THRESHOLDS), defaults)
        self.assertEqual(set(_ENV), set(defaults))
        self.assertEqual(DEFAULT_THRESHOLDS.off_bar, 0.15)
        self.assertEqual(DEFAULT_THRESHOLDS.ready_min_bar, 0.8)
        self.assertEqual(DEFAULT_THRESHOLDS.ready_max_bar, 1.6)
        self.assertEqual(DEFAULT_THRESHOLDS.brew_head_bar, 2.0)
        self.assertEqual(DEFAULT_THRESHOLDS.brew_flow_mls, 0.3)

    def test_unset_or_blank_is_the_default_quietly(self):
        self.assertEqual(_parse(), (DEFAULT_THRESHOLDS, ""))
        blank = {name: " " for name in ENV_NAMES}
        self.assertEqual(_parse(**blank), (DEFAULT_THRESHOLDS, ""))

    def test_each_variable_sets_its_threshold_on_the_classifier(self):
        for field, (name, *_) in _ENV.items():
            # Keeps every order: off < ready min < ready max, vent < brew.
            value = getattr(DEFAULT_THRESHOLDS, field) * 1.5
            if field == "brew_pulse_count":
                value = 3
            with self.subTest(name=name):
                thresholds, printed = _parse(**{name: f" {value} "})
                self.assertEqual(printed, "")
                self.assertEqual(
                    thresholds, replace(DEFAULT_THRESHOLDS, **{field: value})
                )
                classifier = build_classifier(thresholds)
                self.assertEqual(getattr(classifier, field), value)
                self.assertEqual(thresholds_of(classifier), thresholds)

    def test_a_bad_value_warns_once_and_only_it_keeps_the_default(self):
        for name, value in (
            ("THRESHOLD_OFF_BAR", "low"),
            ("THRESHOLD_OFF_BAR", "0"),
            ("THRESHOLD_READY_MIN_BAR", "-1"),
            ("THRESHOLD_READY_MAX_BAR", "nan"),
            ("THRESHOLD_READY_MAX_BAR", "inf"),
            ("THRESHOLD_READY_MAX_BAR", "21"),
            ("THRESHOLD_BREW_FLOW_MLS", "0"),
            ("THRESHOLD_BREW_PULSES", "2.5"),
            ("THRESHOLD_BREW_PULSES", "0"),
            ("THRESHOLD_DWELL_SECONDS", "-0.1"),
            ("THRESHOLD_DWELL_SECONDS", "10.1"),
            ("THRESHOLD_BREW_PULSE_SECONDS", "10.1"),
            ("THRESHOLD_SHOT_MERGE_SECONDS", "61"),
        ):
            with self.subTest(name=name, value=value):
                thresholds, printed = _parse(
                    **{name: value, "THRESHOLD_MIN_SHOT_ML": "8"}
                )
                self.assertEqual(thresholds, replace(DEFAULT_THRESHOLDS, min_shot_ml=8))
                self.assertEqual(printed.count("WARNING"), 1)
                self.assertIn(f"{name}={value!r}", printed)

    def test_an_unusable_combination_warns_once_and_keeps_the_defaults(self):
        for env in (
            {"THRESHOLD_READY_MIN_BAR": "1.6"},
            {"THRESHOLD_READY_MAX_BAR": "0.7"},
            {"THRESHOLD_READY_MIN_BAR": "1.5", "THRESHOLD_READY_MAX_BAR": "1.1"},
            {"THRESHOLD_READY_MIN_BAR": "1.2", "THRESHOLD_READY_MAX_BAR": "1.2"},
            {"THRESHOLD_OFF_BAR": "0.8"},
            {"THRESHOLD_BREW_HEAD_BAR": "0.5"},
            {"THRESHOLD_SHOT_VENT_BAR": "3"},
        ):
            with self.subTest(env=env):
                thresholds, printed = _parse(**env, THRESHOLD_MIN_SHOT_ML="8")
                self.assertEqual(thresholds, replace(DEFAULT_THRESHOLDS, min_shot_ml=8))
                self.assertEqual(printed.count("WARNING"), 1)
                for name, value in env.items():
                    self.assertIn(f"{name}={value!r}", printed)

    def test_one_bad_group_leaves_the_other(self):
        thresholds, printed = _parse(
            THRESHOLD_READY_MIN_BAR="2", THRESHOLD_BREW_HEAD_BAR="3"
        )
        self.assertEqual(thresholds, replace(DEFAULT_THRESHOLDS, brew_head_bar=3))
        self.assertEqual(printed.count("WARNING"), 1)

    def test_a_brew_threshold_above_the_unused_pump_one_is_accepted(self):
        thresholds, _ = _parse(THRESHOLD_BREW_HEAD_BAR="6")
        self.assertEqual(build_classifier(thresholds).brew_head_bar, 6)

    def test_the_readme_lists_every_setting_and_its_default(self):
        rows = dict(
            re.findall(
                r"^\| `(THRESHOLD_\w+)` \| `([\d.]+)` \|", README.read_text(), re.M
            )
        )
        self.assertEqual(
            {name: float(value) for name, value in rows.items()},
            {
                spec[0]: float(getattr(DEFAULT_THRESHOLDS, field))
                for field, spec in _ENV.items()
            },
        )


class TestConfiguredClassifier(unittest.TestCase):
    def _state(self, head, boiler, flow=0.0, **env):
        """The state published after three seconds of one reading."""
        clock = MilliClock()
        with mock.patch("baristaos.machine_state.monotonic", clock):
            classifier = build_classifier(_parse(**env)[0])
            state = None
            for _ in range(7):
                state = classifier.update(head, boiler, flow)
                clock.ms += 500
        return state

    def test_the_bands_move_with_the_settings(self):
        ready = {"THRESHOLD_READY_MIN_BAR": "0.5", "THRESHOLD_READY_MAX_BAR": "0.7"}
        for reading, env, before, after in (
            ((0.0, 0.2), {"THRESHOLD_OFF_BAR": "0.3"}, "HEATING", "OFF"),
            ((0.0, 0.6), ready, "HEATING", "READY"),
            ((0.0, 1.0), ready, "READY", "OVERPRESSURE"),
            ((1.0, 0.0), {"THRESHOLD_ON_HEAD_BAR": "1.5"}, "HEATING", "OFF"),
            ((3.0, 1.2, 1.0), {"THRESHOLD_BREW_HEAD_BAR": "4"}, "BREWING", "READY"),
            ((9.0, 1.2, 1.0), {"THRESHOLD_BREW_FLOW_MLS": "2"}, "BREWING", "READY"),
        ):
            with self.subTest(reading=reading, env=env):
                self.assertEqual(self._state(*reading), getattr(MachineState, before))
                self.assertEqual(
                    self._state(*reading, **env), getattr(MachineState, after)
                )

    def test_the_status_carries_the_thresholds_the_page_uses(self):
        history = ShotHistory(state_path=None)
        thresholds = replace(
            DEFAULT_THRESHOLDS, off_bar=0.1, ready_min_bar=1.1, brew_head_bar=1.5
        )
        server = StatusServer(
            tank=WaterTank(state_path=None),
            shot_history=history,
            classifier=build_classifier(thresholds, history),
        )
        status = server.app.test_client().get("/api/status").get_json()
        jsonschema.validate(status, _response_schema("/api/status"))
        self.assertEqual(status["machine"]["off_bar"], 0.1)
        self.assertEqual(status["machine"]["ready_min_bar"], 1.1)
        self.assertEqual(status["machine"]["brew_head_bar"], 1.5)

    def test_the_served_brew_threshold_is_rounded_as_the_reading_is(self):
        # The page compares the two: 2.124 bar is a shot, and is served as 2.12.
        thresholds = replace(DEFAULT_THRESHOLDS, brew_head_bar=2.123)
        served = build_classifier(thresholds).snapshot()["brew_head_bar"]
        self.assertGreaterEqual(round(2.124, 2), served)


class TestMainWiring(unittest.TestCase):
    def _run(self, script, **env):
        from baristaos.test.test_main_import import _NO_SENSORS, TestMainImport

        runner = TestMainImport("test_import_with_web_enabled_creates_no_state")
        runner.setUp()
        try:
            printed = runner._run(_NO_SENSORS + script, **env).stdout
        finally:
            runner.doCleanups()
        line = next(x for x in printed.splitlines() if x.startswith("BAND "))
        return json.loads(line[len("BAND ") :]), printed

    DASHBOARD = """
import json
_, _, _, serve, _ = main.build_from_env(sim=False)
c = serve.classifier
assert c.shot_history is serve.shot_history
print("BAND", json.dumps([c.ready_min_bar, c.ready_max_bar, c.brew_head_bar]))
"""
    # The app that main() builds, without running its loop.
    HEADLESS = """
import json
def run(app):
    c = app.classifier
    assert app.web_server is None
    assert c.shot_history is app.shot_history
    print("BAND", json.dumps([c.ready_min_bar, c.ready_max_bar, c.brew_head_bar]))
main.BaristaOS.run = run
main.main([])
"""

    def test_main_uses_them_with_and_without_the_dashboard(self):
        env = {
            "THRESHOLD_READY_MIN_BAR": "0.9",
            "THRESHOLD_READY_MAX_BAR": "1.9",
            "THRESHOLD_BREW_HEAD_BAR": "5",
        }
        for script, web in ((self.DASHBOARD, "True"), (self.HEADLESS, "False")):
            with self.subTest(web=web):
                band, printed = self._run(script, WEB_ENABLE=web, **env)
                self.assertEqual(band, [0.9, 1.9, 5])
                self.assertNotIn("WARNING: THRESHOLD", printed)

    def test_bad_values_are_logged_once_and_do_not_stop_it(self):
        env = {
            "THRESHOLD_READY_MIN_BAR": "1.9",
            "THRESHOLD_BREW_HEAD_BAR": "high",
        }
        for script, web in ((self.DASHBOARD, "True"), (self.HEADLESS, "False")):
            with self.subTest(web=web):
                band, printed = self._run(script, WEB_ENABLE=web, **env)
                self.assertEqual(band, [0.8, 1.6, 2])
                self.assertEqual(printed.count("WARNING: THRESHOLD_READY_MIN_BAR"), 1)
                self.assertEqual(printed.count("WARNING: THRESHOLD_BREW_HEAD_BAR"), 1)


if __name__ == "__main__":
    unittest.main()
