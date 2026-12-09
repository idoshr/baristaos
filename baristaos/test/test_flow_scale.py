"""Flow calibration path and the volume_suspect guard.

Shots 79 and 80 are the API captures from the 2026-12-08 reinstall.
Shot 76 is the November pour on the same 0.17 ml/s step.
"""

import json
import os
import unittest
from pathlib import Path
from unittest import mock

import main
from baristaos.analog_sensor.analog_sensor import ADCInterface
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.flow_calibration import load_pulses_per_liter
from baristaos.home_assistant import machine_states
from baristaos.machine_state import MachineStateClassifier
from baristaos.shot_history import ShotHistory
from baristaos.volume_guard import shot_volume_suspect
from baristaos.web.status_server import omit_unreliable_volume

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"


def _shot(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeClock:
    def __init__(self, start=500.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestCapturedShots(unittest.TestCase):
    def test_december_pours_are_suspect_and_november_is_not(self):
        self.assertTrue(
            shot_volume_suspect(
                _shot("shot-79.json")["ml"], _shot("shot-79.json")["samples"]
            )
        )
        self.assertTrue(
            shot_volume_suspect(
                _shot("shot-80.json")["ml"], _shot("shot-80.json")["samples"]
            )
        )
        november = _shot("shot-76.json")
        self.assertFalse(shot_volume_suspect(november["ml"], november["samples"]))

    def test_sustained_high_pour_is_suspect_under_150_ml(self):
        samples = [
            {"t": 0.0, "flow_mls": 12.0, "head_bar": 11.0},
            {"t": 3.0, "flow_mls": 12.0, "head_bar": 11.0},
        ]
        self.assertTrue(shot_volume_suspect(40.0, samples))

    def test_filled_points_do_not_count_as_a_high_pour(self):
        samples = [
            {"t": 0.0, "flow_mls": 12.0, "head_bar": 11.0},
            {"t": 1.5, "flow_mls": 12.0, "head_bar": 11.0, "filled": True},
            {"t": 3.2, "flow_mls": 12.0, "head_bar": 11.0, "filled": True},
            {"t": 3.5, "flow_mls": 1.0, "head_bar": 2.0},
        ]
        self.assertFalse(shot_volume_suspect(40.0, samples))

    def test_a_dip_breaks_the_hold(self):
        samples = [
            {"t": 0.0, "flow_mls": 12.0, "head_bar": 11.0},
            {"t": 2.0, "flow_mls": 1.0, "head_bar": 11.0},
            {"t": 4.5, "flow_mls": 12.0, "head_bar": 11.0},
        ]
        self.assertFalse(shot_volume_suspect(40.0, samples))

    def test_api_flag_is_not_written_back_onto_the_saved_shot(self):
        shot = _shot("shot-79.json")
        folder = self._tmp()
        path = folder / "shot_history.json"
        path.write_text(
            json.dumps({"version": 1, "next_id": 80, "shots": [shot]}),
            encoding="utf-8",
        )
        before = path.read_text(encoding="utf-8")
        history = ShotHistory(state_path=str(path), now=lambda: 1_700_000_000.0)
        self.addCleanup(history.close)
        served = history.get(79)
        self.assertTrue(served["volume_suspect"])
        self.assertNotIn("volume_suspect", shot)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.2)
        saved = history.commit(28.0, 36.0)
        self.assertFalse(saved["volume_suspect"])
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        stored_79 = next(item for item in on_disk["shots"] if item["id"] == 79)
        self.assertNotIn("volume_suspect", stored_79)
        self.assertEqual(stored_79["ml"], 710.9)
        stored_new = next(item for item in on_disk["shots"] if item["id"] == 80)
        self.assertNotIn("volume_suspect", stored_new)

    def _tmp(self):
        import tempfile

        folder = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        return folder


class TestLiveFlag(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch("baristaos.machine_state.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.classifier = MachineStateClassifier(shot_history=None)

    def test_three_seconds_above_eight_marks_the_live_pour(self):
        self.classifier.update(12.0, 1.2, flow_mls=12.0)
        self.assertFalse(self.classifier.snapshot()["volume_suspect"])
        self.clock.advance(2.9)
        self.classifier.update(12.0, 1.2, flow_mls=12.0)
        self.assertFalse(self.classifier.snapshot()["volume_suspect"])
        self.clock.advance(0.2)
        self.classifier.update(12.0, 1.2, flow_mls=12.0)
        self.assertTrue(self.classifier.snapshot()["volume_suspect"])

    def test_an_espresso_flow_does_not_trip_the_flag(self):
        self.classifier.update(9.0, 1.2, flow_mls=1.4)
        self.clock.advance(5.0)
        self.classifier.update(9.0, 1.2, flow_mls=1.4)
        self.assertFalse(self.classifier.snapshot()["volume_suspect"])

    def test_a_saved_volume_over_150_ml_keeps_the_flag_when_idle(self):
        self.classifier._last_shot = {"seconds": 64.5, "ml": 710.9}
        self.classifier.update(1.8, 1.2, flow_mls=0.0)
        self.assertTrue(self.classifier.snapshot()["volume_suspect"])
        self.classifier._last_shot = {"seconds": 36.7, "ml": 17.5}
        self.classifier.update(1.8, 1.2, flow_mls=0.0)
        self.assertFalse(self.classifier.snapshot()["volume_suspect"])


class TestHomeAssistantCompatibility(unittest.TestCase):
    def test_new_attribute_keeps_the_existing_shot_fields(self):
        states = machine_states(
            {
                "state": "brewing",
                "label": "Shot running",
                "severity": "good",
                "shot": {"seconds": 18.0, "ml": 12.0},
                "volume_suspect": True,
            },
            {"remaining_ml": 1500, "used_ml": 500, "percent": 75},
        )
        shot = next(
            state
            for state in states
            if state.entity_id == "sensor.espresso_machine_shot"
        )
        self.assertEqual(shot.state, "18.0")
        self.assertEqual(shot.attributes["ml"], 12.0)
        self.assertEqual(shot.attributes["unit_of_measurement"], "s")
        self.assertEqual(shot.attributes["friendly_name"], "BaristaOS Shot Timer")
        self.assertTrue(shot.attributes["active"])
        self.assertTrue(shot.attributes["volume_suspect"])
        self.assertEqual(
            [state.entity_id for state in states],
            [
                "sensor.espresso_machine_state",
                "sensor.espresso_machine_shot",
                "sensor.espresso_water_tank",
            ],
        )


class TestUnreliableTotals(unittest.TestCase):
    def test_the_day_keeps_the_count_and_drops_the_bad_volume(self):
        history = ShotHistory(state_path=None, now=lambda: 1_733_000_000.0)
        history.open()
        history.sample(0.0, 12.0, 1.2, 12.0)
        history.sample(3.0, 12.0, 1.2, 12.0)
        history.commit(64.5, 710.9)
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.2)
        history.commit(36.7, 17.5)
        count, ml, omitted = history.totals_on_local_day(
            __import__("time").localtime(1_733_000_000.0)[:3]
        )
        self.assertEqual(count, 2)
        self.assertAlmostEqual(ml, 17.5)
        self.assertAlmostEqual(omitted, 710.9)

    def test_the_tank_used_figure_leaves_out_the_omitted_volume(self):
        tank = omit_unreliable_volume(
            {
                "used_ml": 1109.9,
                "capacity_ml": 2000.0,
                "remaining_ml": 890.1,
                "percent": 44.5,
                "shots_left": 24,
                "refill_required": False,
            },
            710.9,
        )
        self.assertAlmostEqual(tank["used_ml"], 399.0)
        self.assertTrue(tank["volume_unreliable"])
        self.assertAlmostEqual(tank["remaining_ml"], 1601.0)
        plain = omit_unreliable_volume({"used_ml": 40.0, "capacity_ml": 2000.0}, 0)
        self.assertEqual(plain["used_ml"], 40.0)
        self.assertNotIn("volume_unreliable", plain)


class TestFlowCalibrationFile(unittest.TestCase):
    def setUp(self):
        import tempfile

        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.folder, ignore_errors=True)
        )
        self.path = self.folder / "flow.json"

    def test_a_missing_file_is_written_with_the_documented_default(self):
        value = load_pulses_per_liter(path=str(self.path), environ={}, write=True)
        self.assertEqual(value, WaterFlowAnalogSensor.DEFAULT_PULSES_PER_LITER)
        self.assertEqual(value, 5880)
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(stored, {"pulses_per_liter": 5880})

    def test_an_existing_file_is_kept_when_the_env_overrides_the_process(self):
        self.path.write_text('{"pulses_per_liter": 4500}\n', encoding="utf-8")
        value = load_pulses_per_liter(
            path=str(self.path),
            environ={"FLOW_PULSES_PER_LITER": "9000"},
            write=True,
        )
        self.assertEqual(value, 9000)
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(stored["pulses_per_liter"], 4500)

    def test_a_bad_file_is_not_replaced(self):
        self.path.write_text("not json", encoding="utf-8")
        value = load_pulses_per_liter(path=str(self.path), environ={}, write=True)
        self.assertEqual(value, 5880)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "not json")

    def test_the_sensor_builder_reads_the_file(self):
        self.path.write_text('{"pulses_per_liter": 4500}\n', encoding="utf-8")

        class _ADC(ADCInterface):
            def read(self):
                return 0.2

            @property
            def voltage(self):
                return 0.4

        previous = os.environ.get("FLOW_CALIBRATION_PATH")
        os.environ["FLOW_CALIBRATION_PATH"] = str(self.path)
        try:
            sensors = main.build_analog_devices(
                adc_builder=lambda pin, gain: _ADC(),
                flow_sample_interval=None,
            )
        finally:
            if previous is None:
                os.environ.pop("FLOW_CALIBRATION_PATH", None)
            else:
                os.environ["FLOW_CALIBRATION_PATH"] = previous
        flow = next(sensor for sensor in sensors if sensor.name == "Brew")
        self.assertEqual(flow.pulses_per_liter, 4500)
