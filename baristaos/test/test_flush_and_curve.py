"""A short low-head pump event is a flush, and the curve covers the shot.

Shot 78 was 3.8 s and 21.6 ml with samples only to t=1.6 and a peak head
of 2.73 bar. Shot 79's curve jumps from t=2.21 to t=5.11.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baristaos.machine_state import MachineStateClassifier
from baristaos.shot_history import ShotHistory
from baristaos.volume_guard import shot_volume_suspect


class FakeClock:
    def __init__(self, start=500.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestFlush(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch("baristaos.machine_state.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.classifier = MachineStateClassifier(shot_history=self.history)

    def settle(self, head, boiler, flow=0.0, total_ml=0.0, seconds=2.0, step=0.5):
        ticks = int(seconds / step)
        for _ in range(ticks):
            self.classifier.update(head, boiler, flow, total_ml)
            self.clock.advance(step)
        return self.classifier.update(head, boiler, flow, total_ml)

    def pour(self, seconds, head, rate=4.0):
        self.settle(0.0, 1.2)
        total = 0.0
        for _ in range(seconds):
            total += rate
            self.clock.advance(1.0)
            self.classifier.update(head, 1.2, flow_mls=rate, total_ml=total)
        # Vent the group so the event closes.
        self.settle(0.2, 1.2, total_ml=total)
        return total

    def test_a_short_low_head_event_is_logged_and_not_saved(self):
        with mock.patch("builtins.print") as printed:
            self.pour(5, head=2.5)
        self.assertEqual(self.history.list_payload()["count"], 0)
        text = " ".join(str(call.args[0]) for call in printed.call_args_list)
        self.assertIn("Group flush, not saved as a shot", text)
        self.assertNotIn("pull", text.lower())

    def test_pressure_after_the_flow_stops_does_not_save_a_flush(self):
        self.settle(0.0, 1.2)
        total = 0.0
        for _ in range(5):
            total += 4.0
            self.clock.advance(1.0)
            self.classifier.update(2.5, 1.2, flow_mls=4.0, total_ml=total)
        self.clock.advance(0.2)
        self.classifier.update(9.0, 1.2, flow_mls=0.0, total_ml=total)
        self.settle(0.2, 1.2, total_ml=total)
        self.assertEqual(self.history.list_payload()["count"], 0)

    def test_five_seconds_from_flow_onset_is_saved(self):
        self.pour(6, head=2.5)
        payload = self.history.list_payload()
        self.assertEqual(payload["count"], 1)
        self.assertLess(payload["shots"][0]["seconds"], 5)

    def test_a_short_shot_that_reaches_brew_pressure_is_saved(self):
        self.pour(6, head=9.0, rate=1.4)
        self.assertEqual(self.history.list_payload()["count"], 1)

    def test_a_longer_low_head_event_is_still_a_shot(self):
        self.pour(8, head=2.5)
        self.assertEqual(self.history.list_payload()["count"], 1)

    def test_pressure_during_the_flow_debounce_counts_toward_the_peak(self):
        self.settle(0.0, 1.2)
        total = 0.0
        # Flow starts here. The one-second debounce has not opened the shot.
        total += 4.0
        self.clock.advance(1.0)
        self.classifier.update(9.0, 1.2, flow_mls=4.0, total_ml=total)
        # The head has fallen by the time the shot opens. The 9 bar still counts.
        for _ in range(3):
            total += 4.0
            self.clock.advance(1.0)
            self.classifier.update(2.5, 1.2, flow_mls=4.0, total_ml=total)
        self.settle(0.2, 1.2, total_ml=total)
        self.assertEqual(self.history.list_payload()["count"], 1)

    def test_idle_pressure_does_not_keep_a_later_flush(self):
        self.settle(12.0, 1.2, flow=0.0)
        self.pour(4, head=2.5)
        self.assertEqual(self.history.list_payload()["count"], 0)


class TestCurveCoverage(unittest.TestCase):
    def history(self):
        return ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)

    def test_the_curve_reaches_the_saved_duration(self):
        # Shot 78: three samples, the last at t=1.6, saved as 3.8 s / 21.6 ml.
        history = self.history()
        history.open()
        history.sample(0.0, 2.13, 1.14, 0.0)
        history.sample(1.3, 2.43, 1.14, 5.44)
        history.sample(1.6, 2.46, 1.13, 5.6)
        # The close is 2.2 s after the last stored point. The pulse total
        # already says 3.8 s; the curve has to reach that instant too.
        history.extend_to(3.8)
        shot = history.commit(3.8, 21.6)
        self.assertEqual(shot["seconds"], 3.8)
        self.assertEqual(shot["ml"], 21.6)
        self.assertEqual(shot["samples"][-1]["t"], 3.8)
        self.assertEqual(shot["samples"][-1]["flow_mls"], 5.6)
        self.assertEqual(shot["samples"][2]["t"], 1.6)
        self.assertTrue(shot["samples"][-1].get("filled"))

    def test_extend_keeps_a_reading_that_was_not_stored_yet(self):
        history = self.history()
        history.open()
        history.sample(10.0, 9.0, 1.2, 1.0)
        # Inside the 0.25 s store interval: remembered, not stored yet.
        history.sample(10.1, 8.0, 1.1, 2.5)
        history.extend_to(10.2)
        shot = history.commit(10.2, 20.0)
        pending = next(point for point in shot["samples"] if point["t"] == 10.1)
        self.assertEqual(pending["head_bar"], 8.0)
        self.assertNotIn("filled", pending)
        self.assertEqual(shot["samples"][-1]["t"], 10.2)
        self.assertEqual(shot["samples"][-1]["flow_mls"], 2.5)
        self.assertTrue(shot["samples"][-1].get("filled"))

    def test_an_extension_does_not_grow_past_the_sample_cap(self):
        history = ShotHistory(
            state_path=None, now=lambda: 1_700_000_000.0, max_samples=2
        )
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.0)
        history.sample(0.25, 9.0, 1.2, 1.0)
        history.sample(0.4, 8.0, 1.1, 2.5)
        history.extend_to(2.0)
        history.extend_to(4.0)
        # The raw reading at 0.4 and the closing point: two past the cap.
        self.assertLessEqual(len(history._active.samples), 4)
        shot = history.commit(2.0, 5.0)
        self.assertLessEqual(len(shot["samples"]), 4)
        self.assertIn(0.4, [point["t"] for point in shot["samples"]])
        self.assertEqual(shot["samples"][-1]["head_bar"], 8.0)
        self.assertEqual(shot["samples"][-1]["t"], 2.0)

    def test_a_full_curve_keeps_the_newest_raw_reading_for_the_guard(self):
        # The last stored point and the newest reading are both high, 3.25 s
        # apart, under 150 ml. A filled closing copy of the newest reading
        # would hide it from the guard and clear the shot.
        history = ShotHistory(
            state_path=None, now=lambda: 1_700_000_000.0, max_samples=2
        )
        history.open()
        history.sample(0.0, 2.0, 1.2, 1.0)
        history.sample(0.25, 9.0, 1.2, 12.0)
        history.sample(3.5, 9.0, 1.2, 12.0)
        history.extend_to(5.0)
        shot = history.commit(5.0, 40.0)
        self.assertLessEqual(len(shot["samples"]), 4)
        raw = next(point for point in shot["samples"] if point["t"] == 3.5)
        self.assertNotIn("filled", raw)
        self.assertEqual(shot["samples"][-1]["t"], 5.0)
        self.assertTrue(history.list_payload()["shots"][0]["volume_suspect"])

    def test_a_reading_on_the_closing_instant_does_not_stretch_the_cap(self):
        history = ShotHistory(
            state_path=None, now=lambda: 1_700_000_000.0, max_samples=2
        )
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.0)
        history.sample(0.25, 9.0, 1.2, 1.0)
        history.sample(0.4, 8.0, 1.1, 2.0)
        history.extend_to(2.0)
        # The raw reading lands on the closing point's instant and takes
        # its place. A later one is held in latest until the commit.
        history.sample(2.0, 7.0, 1.1, 2.5)
        history.sample(3.0, 6.0, 1.1, 3.0)
        shot = history.commit(3.0, 5.0)
        self.assertLessEqual(len(shot["samples"]), 4)
        self.assertEqual(shot["samples"][-1]["t"], 3.0)
        self.assertEqual(shot["samples"][-1]["flow_mls"], 3.0)

    def test_the_live_flag_sees_the_reading_the_commit_will_add(self):
        # 3.0 falls inside the store interval after 2.8, so it lives only in
        # latest. The commit adds it, and so must the live check.
        history = self.history()
        history.open()
        history.sample(0.0, 9.0, 1.2, 12.0)
        history.sample(2.8, 9.0, 1.2, 12.0)
        history.sample(3.0, 9.0, 1.2, 12.0)
        self.assertTrue(history.open_volume_suspect(40.0))
        shot = history.commit(3.0, 40.0)
        self.assertTrue(history.list_payload()["shots"][0]["volume_suspect"])
        self.assertEqual(shot["samples"][-1]["t"], 3.0)

    def test_the_live_flag_judges_the_volume_the_record_keeps(self):
        # 150.01 ml saves as 150.0, which is not over the limit. The live
        # flag must say the same, or the daily tally and the tank
        # discount disagree with the saved record.
        history = self.history()
        history.open()
        history.sample(0.0, 9.0, 1.2, 2.0)
        self.assertFalse(history.open_volume_suspect(150.01))
        history.commit(1.0, 150.01)
        self.assertFalse(history.list_payload()["shots"][0]["volume_suspect"])
        self.assertTrue(history.open_volume_suspect(150.06))

    def test_sampling_after_a_closing_point_stays_within_the_cap(self):
        history = ShotHistory(
            state_path=None, now=lambda: 1_700_000_000.0, max_samples=2
        )
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.0)
        history.sample(0.25, 9.0, 1.2, 1.0)
        history.extend_to(2.0)
        self.assertEqual(len(history._active.samples), 3)
        # Sampling resumes on the same pull after the closing point.
        history.sample(2.5, 8.0, 1.1, 2.0)
        history.sample(3.0, 7.0, 1.1, 2.5)
        shot = history.commit(3.0, 5.0)
        self.assertLessEqual(len(shot["samples"]), 3)
        self.assertEqual(shot["samples"][-1]["t"], 3.0)

    def test_a_bridge_keeps_the_next_raw_reading_and_the_one_it_would_pass(self):
        history = self.history()
        history.open()
        history.sample(0.0, 9.0, 1.2, 12.0)
        history.bridge_stall(3.2)
        history.sample(3.2, 9.0, 1.2, 1.0)
        history.sample(3.5, 9.0, 1.2, 12.0)
        shot = history.commit(3.5, 40.0)
        raw_low = [
            point
            for point in shot["samples"]
            if point.get("flow_mls") == 1.0 and point.get("filled") is not True
        ]
        self.assertEqual(
            raw_low, [{"t": 3.2, "head_bar": 9.0, "boiler_bar": 1.2, "flow_mls": 1.0}]
        )
        self.assertFalse(shot_volume_suspect(shot["ml"], shot["samples"]))

        history = self.history()
        history.open()
        history.sample(10.0, 9.0, 1.2, 1.0)
        history.sample(10.1, 8.0, 1.1, 2.5)
        history.bridge_stall(12.0)
        bridged = history.commit(12.0, 20.0)
        pending = next(point for point in bridged["samples"] if point["t"] == 10.1)
        self.assertEqual(pending["head_bar"], 8.0)
        self.assertNotIn("filled", pending)

    def test_filled_marks_survive_a_reload(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = str(Path(folder.name) / "shots.json")
        history = ShotHistory(state_path=path, now=lambda: 1_700_000_000.0)
        history.open()
        history.sample(0.0, 9.0, 1.2, 12.0)
        history.bridge_stall(3.5)
        saved = history.commit(3.5, 40.0)
        history.close()
        again = ShotHistory(state_path=path, now=lambda: 1_700_000_000.0)
        self.addCleanup(again.close)
        loaded = again.get(saved["id"])
        self.assertTrue(any(point.get("filled") is True for point in loaded["samples"]))
        self.assertFalse(shot_volume_suspect(loaded["ml"], loaded["samples"]))

    def test_a_stall_while_brewing_is_filled_and_a_one_second_step_is_not(self):
        history = self.history()
        history.open()
        history.sample(2.21, 2.12, 1.06, 5.77)
        history.bridge_stall(2.21)
        history.sample(2.21, 2.12, 1.06, 5.77)
        self.assertEqual(len(history._shots), 0)
        # The open buffer is what bridge_stall writes. Commit to read it.
        history.bridge_stall(5.11)
        history.sample(5.11, 2.24, 1.06, 6.44)
        shot = history.commit(5.2, 30.0)
        times = [point["t"] for point in shot["samples"]]
        self.assertIn(2.21, times)
        self.assertIn(5.11, times)
        gaps = [round(b - a, 2) for a, b in zip(times, times[1:])]
        self.assertTrue(all(gap <= 0.25 for gap in gaps), gaps)
        self.assertGreater(len(times), 4)

    def test_one_second_does_not_invent_points(self):
        history = self.history()
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.4)
        history.bridge_stall(1.0)
        history.sample(1.0, 9.0, 1.2, 1.4)
        shot = history.commit(1.0, 1.4)
        self.assertEqual([point["t"] for point in shot["samples"]], [0.0, 1.0])


class TestFullCurve(unittest.TestCase):
    def test_a_full_curve_closes_on_the_newest_reading(self):
        # A forgotten pump fills the curve. The closing point must carry
        # the newest reading, not the last point stored before the cap.
        history = ShotHistory(
            state_path=None, now=lambda: 1_700_000_000.0, max_samples=4
        )
        history.open()
        for step in range(4):
            history.sample(step * 0.5, 9.0, 1.2, 1.0)
        history.sample(3.0, 6.5, 1.1, 2.5)
        history.extend_to(5.0)
        shot = history.commit(5.0, 30.0)
        last = shot["samples"][-1]
        raw = next(point for point in shot["samples"] if point["t"] == 3.0)
        self.assertIsNot(raw.get("filled"), True)
        self.assertEqual(raw["head_bar"], 6.5)
        self.assertEqual(last["t"], 5.0)
        self.assertEqual(last["head_bar"], 6.5)
        self.assertEqual(last["flow_mls"], 2.5)
        self.assertLessEqual(len(shot["samples"]), 6)


class TestStallVersusPause(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch("baristaos.machine_state.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.classifier = MachineStateClassifier(shot_history=self.history)

    def test_a_stall_during_a_shot_fills_the_curve_and_a_pause_does_not(self):
        self.classifier.update(0.0, 1.2, flow_mls=0.0, total_ml=0.0)
        self.clock.advance(1.0)
        self.classifier.update(0.0, 1.2, flow_mls=0.0, total_ml=0.0)
        total = 0.0
        for _ in range(3):
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)
        # The loop stalls for 2.9 s while the shot is still brewing.
        total += 1.4 * 2.9
        self.clock.advance(2.9)
        self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)
        open_shot = self.history._active
        self.assertIsNotNone(open_shot)
        times = [point["t"] for point in open_shot.samples]
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertTrue(times)
        # The 1 s test steps stay. The 2.9 s stall does not.
        self.assertLess(max(gaps), 1.05)

        # A real pause: the loop keeps running with no flow, then brewing
        # resumes. Those seconds stay out of the curve.
        before = len(open_shot.samples)
        for _ in range(3):
            self.clock.advance(1.0)
            self.classifier.update(8.0, 1.2, flow_mls=0.0, total_ml=total)
        # Flow has to hold again before brewing resumes. One tick is not it.
        for _ in range(2):
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)
        after = [point["t"] for point in open_shot.samples]
        # The resume adds its own point. It does not fill the paused seconds.
        self.assertLess(len(after) - before, 3)
        self.assertGreater(after[-1] - after[-2], 2.0)

    def test_a_stall_seen_only_when_the_shot_stops_is_still_filled(self):
        self.classifier.update(0.0, 1.2, flow_mls=0.0, total_ml=0.0)
        self.clock.advance(1.0)
        self.classifier.update(0.0, 1.2, flow_mls=0.0, total_ml=0.0)
        total = 0.0
        # Long enough to be saved, so the saved curve can be checked.
        for _ in range(8):
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)
        # The loop was gone, and the next observation is a vented group.
        # A measured vent closes the shot on that sample, without waiting
        # for the dwell. The stall is covered before it is saved.
        self.clock.advance(3.0)
        self.classifier.update(0.2, 1.2, flow_mls=0.0, total_ml=total)
        self.assertIsNone(self.history._active)
        for _ in range(3):
            self.clock.advance(0.2)
            self.classifier.update(0.2, 1.2, flow_mls=0.0, total_ml=total)
        self.history.flush()
        listed = self.history.list_payload()
        self.assertEqual(listed["count"], 1)
        saved = self.history.get(listed["shots"][0]["id"])
        times = [point["t"] for point in saved["samples"]]
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertTrue(times)
        self.assertLess(max(gaps), 1.05)
        # Covered to the vented sample, and nothing painted after it.
        self.assertAlmostEqual(times[-1], 9.0, delta=0.05)


class TestStallAcrossTheEndOfThePour(unittest.TestCase):
    """Shot 78 through the classifier: the loop stalls and the pump stops in it.

    The close only comes once the not-brewing candidate has held for the
    dwell, so the curve has to be brought up to the last pulse on the
    first sample after the stall, not at the close.
    """

    def setUp(self):
        from baristaos.analog_sensor.analog_sensor import ADCInterface
        from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor

        class IdleADC(ADCInterface):
            def read(self):
                return 0.0

            @property
            def voltage(self):
                return 0.0

        self.clock = FakeClock()
        patcher = mock.patch("baristaos.machine_state.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.meter = WaterFlowAnalogSensor(
            adc=IdleADC(), name="Brew", pulses_per_liter=5880
        )
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.classifier = MachineStateClassifier(shot_history=self.history)

    def pulses(self, seconds, hz=33):
        count = int(round(seconds * hz))
        start = self.clock.now
        for index in range(count):
            self.meter._note_pulse(start + seconds * (index + 1) / count)
        return count

    def tick(self, head, step=0.2, pulsing=False, flow=5.6):
        counted = self.pulses(step) if pulsing else 0
        self.clock.advance(step)
        total = self.meter.pulses * 1000.0 / self.meter.pulses_per_liter
        return self.classifier.update(
            head, 1.2, flow if counted else 0.0, total, flow_sensor=self.meter
        )

    def test_the_curve_reaches_the_last_pulse_not_the_close(self):
        for _ in range(10):
            self.tick(0.0)
        for _ in range(8):
            self.tick(9.0, pulsing=True)
        start = self.classifier._shot_start
        # The loop stalls 2.2 s. The pump runs for the first 2.0 s of it.
        self.pulses(2.0)
        last_pulse = self.clock.now + 2.0
        self.clock.advance(2.2)
        for _ in range(15):
            self.tick(0.2)
        self.assertEqual(self.history.list_payload()["count"], 1)
        shot = self.history._shots[-1]
        times = [point["t"] for point in shot["samples"]]
        self.assertAlmostEqual(times[-1], last_pulse - start, delta=0.05)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertLess(max(gaps), 1.0, times)
        # Nothing is painted after the pump stopped.
        self.assertLess(times[-1], self.clock.now - start - 2.0)

    def test_a_pour_that_ends_on_time_is_not_extended(self):
        for _ in range(10):
            self.tick(0.0)
        for _ in range(20):
            self.tick(9.0, pulsing=True)
        start = self.classifier._shot_start
        stopped = self.clock.now
        for _ in range(15):
            self.tick(0.2)
        shot = self.history._shots[-1]
        self.assertLessEqual(shot["samples"][-1]["t"], stopped - start + 0.01)
