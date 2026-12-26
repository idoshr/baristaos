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
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import mark_unreliable_volume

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

    def test_a_suspect_saved_shot_keeps_the_flag_when_idle(self):
        self.classifier._last_shot_suspect = True
        self.classifier.update(1.8, 1.2, flow_mls=0.0)
        self.assertTrue(self.classifier.snapshot()["volume_suspect"])
        self.classifier._last_shot_suspect = False
        self.classifier.update(1.8, 1.2, flow_mls=0.0)
        self.assertFalse(self.classifier.snapshot()["volume_suspect"])

    def test_a_new_pour_is_not_suspect_because_the_last_shot_was(self):
        # The scale was fixed after shot 79. The next espresso must not
        # read "?" on the live timer for the old shot's sake.
        self.classifier._last_shot_suspect = True
        self.classifier.update(1.8, 1.2, flow_mls=0.0)
        self.assertTrue(self.classifier.snapshot()["volume_suspect"])
        for _ in range(6):
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=0.0)
        self.assertTrue(self.classifier.shot_is_open)
        self.assertFalse(self.classifier.snapshot()["volume_suspect"])

    def test_a_held_high_pour_stays_flagged_once_flow_drops(self):
        for _ in range(5):
            self.classifier.update(12.0, 1.2, flow_mls=12.0)
            self.clock.advance(1.0)
        self.assertTrue(self.classifier.snapshot()["volume_suspect"])
        # The tail of the same pull is slower. It is still the same pull.
        self.classifier.update(12.0, 1.2, flow_mls=2.0)
        self.assertTrue(self.classifier.shot_is_open)
        self.assertTrue(self.classifier.snapshot()["volume_suspect"])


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

    def test_the_tank_takes_back_a_suspect_shot(self):
        tank = WaterTank(capacity_ml=2000.0, state_path=None)
        tank.update(0.0)
        tank.update(1109.9)
        self.assertAlmostEqual(tank.discount(710.9), 710.9)
        self.assertAlmostEqual(tank.used_ml, 399.0)
        snapshot = tank.snapshot()
        self.assertAlmostEqual(snapshot["remaining_ml"], 1601.0)
        self.assertEqual(snapshot["shots_left"], int(1601.0 // WaterTank.SHOT_ML))
        # Later water still counts, net of the discount.
        tank.update(1149.9)
        self.assertAlmostEqual(tank.used_ml, 439.0)
        # Never below zero.
        self.assertAlmostEqual(tank.discount(10_000.0), 439.0)
        self.assertEqual(tank.used_ml, 0.0)

    def test_a_refill_after_a_suspect_shot_starts_from_zero(self):
        # The old today-total subtraction took this morning's 711 ml off
        # the water drawn after the refill, so the tank read full all day.
        tank = WaterTank(capacity_ml=2000.0, state_path=None)
        tank.update(0.0)
        tank.update(710.9)
        tank.discount(710.9)
        tank.reset()
        tank.update(810.9)
        self.assertAlmostEqual(tank.used_ml, 100.0)

    def test_a_failed_refill_keeps_the_discount_that_could_not_land(self):
        tank = WaterTank(capacity_ml=2000.0, state_path=None)
        tank.update(0.0)
        tank.update(20.0)
        tank._unapplied_discount = 0.0
        self.assertAlmostEqual(tank.discount(220.0), 20.0)
        self.assertAlmostEqual(tank.used_ml, 0.0)
        with tank._lock:
            tank._undo_refill_locked(300.0, False)
        self.assertAlmostEqual(tank.used_ml, 100.0)
        self.assertTrue(tank.snapshot()["suspect_adjusted"])

    def test_legacy_usage_is_not_rewritten_when_a_refill_cannot_be_placed(self):
        tank = WaterTank(capacity_ml=2000.0, state_path=None)
        tank.update(0.0)
        tank.update(1109.9)
        self.assertEqual(tank.settle_legacy_suspect(710.9), 0.0)
        self.assertAlmostEqual(tank.used_ml, 1109.9)
        self.assertEqual(tank.settle_legacy_suspect(710.9), 0.0)
        self.assertAlmostEqual(tank.used_ml, 1109.9)

    def test_the_unreliable_note_lasts_until_the_tank_is_refilled(self):
        flagged = mark_unreliable_volume(
            {"used_ml": 399.0, "suspect_adjusted": True},
            {"volume_unreliable": False},
        )
        self.assertTrue(flagged["volume_unreliable"])
        self.assertEqual(flagged["used_ml"], 399.0)

    def test_the_tank_is_fed_before_a_shot_can_discount_it(self):
        server = (
            Path(__file__).resolve().parents[1] / "web" / "status_server.py"
        ).read_text(encoding="utf-8")
        update = server.split("def update(", 1)[1].split("\n    def ", 1)[0]
        self.assertLess(
            update.index("self.tank.update"), update.index("self.classifier.update")
        )
        app = (Path(__file__).resolve().parents[1] / "app.py").read_text(
            encoding="utf-8"
        )
        feed = app.split("def _feed_headless(", 1)[1].split("\n    def ", 1)[0]
        self.assertLess(
            feed.index("self.tank.update"), feed.index("self.classifier.update")
        )

    def test_the_tank_payload_is_flagged_but_not_rewritten(self):
        tank = {"used_ml": 399.0, "capacity_ml": 2000.0, "suspect_adjusted": True}
        flagged = mark_unreliable_volume(tank, {"volume_unreliable": False})
        self.assertTrue(flagged["volume_unreliable"])
        self.assertEqual(flagged["used_ml"], 399.0)
        plain = mark_unreliable_volume({"used_ml": 399.0}, {"volume_unreliable": True})
        self.assertNotIn("volume_unreliable", plain)

    def test_a_saved_suspect_shot_is_discounted_from_the_tank(self):
        clock = FakeClock()
        with mock.patch("baristaos.machine_state.monotonic", clock):
            history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
            tank = WaterTank(capacity_ml=2000.0, state_path=None)
            classifier = MachineStateClassifier(shot_history=history)
            classifier.on_suspect_shot = tank.discount
            total = 0.0
            tank.update(total)
            for _ in range(3):
                classifier.update(0.0, 1.2, flow_mls=0.0, total_ml=total)
                clock.advance(0.5)
            for _ in range(20):
                total += 12.0
                tank.update(total)
                classifier.update(12.0, 1.2, flow_mls=12.0, total_ml=total)
                clock.advance(1.0)
            for _ in range(6):
                classifier.update(0.2, 1.2, flow_mls=0.0, total_ml=total)
                clock.advance(0.5)
        self.assertEqual(history.list_payload()["count"], 1)
        saved = history.list_payload()["shots"][0]
        self.assertTrue(saved["volume_suspect"])
        # Only what the shot itself saved comes back out of the tank.
        self.assertAlmostEqual(tank.used_ml, total - saved["ml"], places=1)

    def test_the_tank_is_fed_before_the_classifier_closes_a_shot(self):
        # A shot closed as suspect is discounted from current usage, so the
        # tank must already hold this tick's total. Both feed paths.
        from baristaos.app import BaristaOS
        from baristaos.web.status_server import StatusServer

        readings = {
            "head_bar": 9.0,
            "boiler_bar": 1.2,
            "flow_mls": 2.0,
            "total_ml": 200.0,
            "flow_sensor": None,
            "tank_ml": 200.0,
            "flow_points": [],
            "pressure": [],
            "flow": [],
            "other": [],
        }
        for owner_class, method, args, module in (
            (StatusServer, "update", ([], None), "baristaos.web.status_server"),
            (BaristaOS, "_feed_headless", (None,), "baristaos.app"),
        ):
            with self.subTest(owner=owner_class.__name__):
                calls = mock.Mock()
                owner = mock.Mock(spec=owner_class)
                owner.tank = calls.tank
                owner.classifier = calls.classifier
                owner.all_sensors = []
                owner._lock = mock.MagicMock()
                owner.maintenance = mock.Mock()
                owner._feed_lock = mock.MagicMock()
                owner._started_at = 0.0
                with mock.patch(
                    module + ".collect_sensor_readings", return_value=readings
                ):
                    getattr(owner_class, method)(owner, *args)
                order = [name for name, _, _ in calls.mock_calls]
                self.assertEqual(order[:2], ["tank.update", "classifier.update"])

    def test_a_suspect_discount_uses_the_live_meter_total(self):
        # The tick fed the tank 30 ml. The meter has since reached 200 ml,
        # and the pull it closed measured 180 ml from the live count.
        from baristaos.web.status_server import StatusServer

        tank = WaterTank(capacity_ml=2000.0, state_path=None)
        server = StatusServer(
            port=8097, tank=tank, shot_history=ShotHistory(state_path=None)
        )
        meter = mock.Mock(spec=WaterFlowAnalogSensor)
        meter.liter = 0.0
        tank.update(0.0)
        tank.update(30.0)
        server._flow_sensors = [meter]
        meter.liter = 0.2
        server._discount_suspect(180.0)
        self.assertAlmostEqual(tank.used_ml, 20.0)

    def test_a_refill_closes_the_open_pull_under_the_feed_lock(self):
        from baristaos.web.status_server import StatusServer

        server = StatusServer(
            port=8096,
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
        )
        held = []
        server.classifier.close_open_pull = lambda: held.append(
            server._feed_lock.locked()
        )
        client = server.app.test_client()
        headers = {"X-Espresso-Dashboard": "1"}
        self.assertEqual(
            client.post("/api/tank/reset", headers=headers).status_code, 200
        )
        self.assertEqual(held, [True])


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


class TestSuspectClose(unittest.TestCase):
    def test_the_daily_tally_follows_the_reading_finish_keeps(self):
        # 0.0 and 2.8 are stored. 3.0 is inside the sample interval, so it
        # lives only in latest until finish() appends it. That is the
        # moment the pour crosses the three-second hold.
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        classifier = MachineStateClassifier(shot_history=history)
        history.open()
        history.sample(0.0, 9.0, 1.2, 12.0)
        history.sample(2.8, 9.0, 1.2, 12.0)
        history.sample(3.0, 9.0, 1.2, 12.0)
        # The live check includes that newest reading, so it already agrees
        # with the record finish() will save. The tally below is what a
        # close would have counted before that reading was visible.
        self.assertTrue(history.open_volume_suspect(40.0))
        classifier._ml_today = 40.0
        classifier._close_recorded_shot(("commit", 4.0, 40.0))
        shot = history.list_payload()["shots"][0]
        self.assertTrue(shot["volume_suspect"])
        snapshot = classifier.snapshot()
        self.assertTrue(snapshot["volume_suspect"])
        self.assertEqual(snapshot["today"]["ml"], 0.0)
        self.assertEqual(snapshot["today"]["omitted_ml"], 40.0)

    def test_a_pull_that_starts_during_close_keeps_its_own_curve(self):
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        classifier = MachineStateClassifier(shot_history=history)
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.4)
        classifier._shot_start = 0.0
        classifier._shot_seconds = 10.0
        classifier._shot_ml = 30.0
        classifier._shot_peak_head = 9.0
        original = classifier._close_recorded_shot

        def open_the_next_pull(outcome, opened=None):
            history.open()
            history.sample(1.0, 2.0, 1.2, 0.2)
            return original(outcome, opened)

        classifier._close_recorded_shot = open_the_next_pull
        classifier.close_open_pull()
        saved = history.get(history.list_payload()["shots"][0]["id"])
        self.assertEqual(saved["samples"][0]["head_bar"], 9.0)
        current = history.current_payload()
        self.assertTrue(current["active"])
        self.assertEqual(current["samples"][0]["t"], 1.0)

    def test_a_discount_uses_the_pulse_total_not_the_older_snapshot(self):
        tank = WaterTank(state_path=None)
        tank.update(0.0)
        tank.update(30.0)
        self.assertAlmostEqual(tank.discount_at_total(180.0, 200.0), 180.0)
        self.assertAlmostEqual(tank.used_ml, 20.0)
        # Behind the meter: leave the total, still take what was counted.
        self.assertAlmostEqual(tank.discount_at_total(10.0, 5.0), 10.0)
        self.assertAlmostEqual(tank.used_ml, 10.0)
