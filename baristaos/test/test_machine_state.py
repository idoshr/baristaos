import unittest
from time import localtime
from unittest import mock

from baristaos.machine_state import MachineState, MachineStateClassifier


class FakeClock:
    """Monotonic clock the test advances explicitly."""

    def __init__(self, start=500.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestMachineStateClassifier(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch("baristaos.machine_state.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.classifier = MachineStateClassifier()

    def settle(self, head, boiler, flow=0.0, total_ml=0.0, seconds=3.0, step=0.5):
        """Hold one reading long enough for the dwell filter to publish it."""
        for _ in range(int(seconds / step)):
            self.classifier.update(head, boiler, flow, total_ml)
            self.clock.advance(step)
        return self.classifier.update(head, boiler, flow, total_ml)

    def test_off_when_boiler_has_no_pressure(self):
        self.assertEqual(self.settle(0.0, 0.02), MachineState.OFF)

    def test_heating_below_the_ready_band(self):
        self.assertEqual(self.settle(0.0, 0.4), MachineState.HEATING)

    def test_ready_inside_the_band(self):
        self.assertEqual(self.settle(0.0, 1.2), MachineState.READY)

    def test_overpressure_above_the_band(self):
        self.assertEqual(self.settle(0.0, 1.9), MachineState.OVERPRESSURE)

    def test_brewing_needs_sustained_flow_and_head_pressure(self):
        self.settle(0.0, 1.2)
        # One sample of flow is not enough: it has to hold for the debounce.
        self.assertNotEqual(
            self.classifier.update(9.1, 1.2, flow_mls=1.4), MachineState.BREWING
        )
        self.clock.advance(1.0)
        self.assertEqual(
            self.classifier.update(9.1, 1.2, flow_mls=1.4), MachineState.BREWING
        )
        # Pump off, line still charged. Pressure with no flow is not a shot.
        self.clock.advance(1.0)
        self.classifier.update(9.1, 1.2)
        self.clock.advance(1.0)
        self.assertEqual(self.classifier.update(9.1, 1.2), MachineState.READY)

    def test_static_brew_band_pressure_is_not_a_shot(self):
        # An idle heat-exchanger machine sits just above the brew band on
        # static pressure (HX thermal expansion, sensor zero offset) with
        # zero flow. This used to read "Pulling shot" around the clock and
        # record 0 ml "shots".
        self.assertEqual(self.settle(2.06, 1.05), MachineState.READY)
        snapshot = self.classifier.snapshot()
        self.assertIsNone(snapshot["last_shot"])
        self.assertIsNone(snapshot["shot"])

    def test_brew_band_pressure_with_no_flow_is_not_brewing(self):
        self.settle(0.0, 1.2)
        self.classifier.update(9.1, 1.2, flow_mls=1.4)
        self.clock.advance(1.0)
        self.assertEqual(
            self.classifier.update(9.1, 1.2, flow_mls=1.4), MachineState.BREWING
        )
        # Flow stops. Head pressure on its own is not a shot, even right away.
        self.clock.advance(1.0)
        self.classifier.update(2.2, 1.2)
        self.clock.advance(1.0)
        self.assertEqual(self.classifier.update(2.2, 1.2), MachineState.READY)
        self.assertIsNone(self.classifier.snapshot()["last_shot"])

    def test_pump_pressure_without_flow_is_not_a_shot(self):
        # Head at pump level with the flow meter at zero is the warm-up of a
        # heat exchanger, not a blocked puck and not a stuck sensor.
        self.settle(0.0, 1.2)
        self.assertEqual(self.classifier.update(9.1, 1.2), MachineState.READY)
        self.clock.advance(301.0)
        self.assertEqual(self.classifier.update(9.1, 1.2), MachineState.READY)
        self.assertIsNone(self.classifier.snapshot()["last_shot"])
        self.assertIsNone(self.classifier.snapshot()["shot"])

    def test_head_pressure_without_flow_stays_ready_as_it_moves(self):
        self.settle(0.0, 1.2)
        self.assertEqual(self.classifier.update(9.1, 1.2), MachineState.READY)
        self.clock.advance(1.0)
        self.assertEqual(self.classifier.update(2.2, 1.2), MachineState.READY)
        self.clock.advance(1.0)
        self.assertEqual(self.classifier.update(9.1, 1.2), MachineState.READY)

    def test_head_pressure_without_a_boiler_or_flow_is_not_a_shot(self):
        # No boiler fitted, and no water moving. High head is not brewing
        # and not a fault reading.
        self.classifier.update(9.1, None)
        self.clock.advance(1.0)
        self.assertEqual(self.classifier.update(9.1, None), MachineState.READY)
        self.assertIsNone(self.classifier.snapshot()["shot"])

    def test_shot_timer_excludes_a_pause_with_the_line_charged(self):
        self.settle(0.0, 1.2)

        total = 0.0
        for _ in range(10):  # 10 s pull at 1.4 ml/s
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)

        for _ in range(8):  # 8 s no-flow pause, pump pressure still up
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, total_ml=total)

        for _ in range(10):  # 10 more seconds of flow
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)

        # Flow has to hold for 1 s before a shot starts, and the opening
        # brewing sample adds no time. The 8 s pause, and the first second
        # of flow after it, are not part of the recorded shot.
        shot = self.classifier.snapshot()["shot"]
        self.assertEqual(self.classifier.state, MachineState.BREWING)
        self.assertAlmostEqual(shot["seconds"], 17.0, places=1)
        self.assertAlmostEqual(shot["ml"], 23.8, places=1)

    def test_ready_machine_stays_ready_when_head_pressure_drops(self):
        self.settle(9.1, 1.2)
        self.assertEqual(self.classifier.state, MachineState.READY)
        self.assertEqual(self.settle(0.0, 1.2), MachineState.READY)

    def test_brewing_with_flow_never_falls_back_to_unknown(self):
        self.settle(0.0, 1.2)
        for _ in range(320):
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=0.0)
        self.assertEqual(self.classifier.state, MachineState.BREWING)

    def test_flow_below_brew_pressure_is_not_a_shot(self):
        # A group flush moves water at a fraction of a bar.
        self.settle(0.0, 1.2)
        self.classifier.update(0.1, 1.2, flow_mls=1.8)
        self.clock.advance(1.0)
        self.assertEqual(
            self.classifier.update(0.1, 1.2, flow_mls=1.8), MachineState.READY
        )

    def test_steaming_when_boiler_falls_fast(self):
        self.settle(0.0, 1.3)
        # Draw the boiler down quickly, as opening the steam valve does.
        boiler = 1.3
        for _ in range(8):
            boiler -= 0.05
            self.clock.advance(0.5)
            self.classifier.update(0.0, boiler)
        self.assertEqual(self.classifier.state, MachineState.STEAMING)

    def test_dwell_filter_ignores_a_single_noisy_sample(self):
        self.settle(0.0, 1.2)
        self.clock.advance(0.1)
        self.classifier.update(0.0, 1.9)  # one over-pressure blip
        self.assertEqual(self.classifier.state, MachineState.READY)

    def test_shot_timer_records_seconds_and_volume(self):
        self.settle(0.0, 1.2)

        total = 0.0
        for _ in range(27):  # 27 s pull at ~1.4 ml/s
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)

        shot = self.classifier.snapshot()["shot"]
        self.assertEqual(self.classifier.state, MachineState.BREWING)
        self.assertAlmostEqual(shot["seconds"], 25.0, places=1)
        self.assertAlmostEqual(shot["ml"], 35.0, places=1)

        # Pump off: the shot closes and is kept as the last shot.
        self.settle(0.0, 1.2, total_ml=total)
        # The recorded duration must be the pull itself, not the pull plus the
        # dwell window that keeps BREWING published after the pump stops.
        snapshot = self.classifier.snapshot()
        self.assertIsNone(snapshot["shot"])
        self.assertAlmostEqual(snapshot["last_shot"]["seconds"], 25.0, places=1)
        self.assertAlmostEqual(snapshot["last_shot"]["ml"], 35.0, places=1)

    def test_short_blip_is_not_recorded_as_a_shot(self):
        self.settle(0.0, 1.2)
        self.classifier.update(9.0, 1.2, flow_mls=1.4)
        self.clock.advance(0.5)
        self.classifier.update(9.0, 1.2, flow_mls=1.4)
        self.settle(0.0, 1.2)
        self.assertIsNone(self.classifier.snapshot()["last_shot"])

    def pull(self, seconds, rate_mls=1.4):
        """Run one qualifying pull and close it, from a ready machine."""
        self.settle(0.0, 1.2)
        total = 0.0
        for _ in range(seconds):
            total += rate_mls
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=rate_mls, total_ml=total)
        self.settle(0.0, 1.2, total_ml=total)

    def test_shot_history_keeps_the_recent_pulls(self):
        for seconds in (27, 24, 29):
            self.pull(seconds)

        history = self.classifier.snapshot()["history"]
        self.assertEqual([shot["seconds"] for shot in history], [25.0, 22.0, 27.0])
        self.assertEqual(self.classifier.snapshot()["last_shot"], history[-1])

    def test_shot_history_is_capped(self):
        for _ in range(MachineStateClassifier.SHOT_HISTORY_MAX + 3):
            self.pull(27)

        history = self.classifier.snapshot()["history"]
        self.assertEqual(len(history), MachineStateClassifier.SHOT_HISTORY_MAX)
        # Oldest first, and the cap trims from the front.
        self.assertEqual(
            [shot["seconds"] for shot in history],
            [25.0] * MachineStateClassifier.SHOT_HISTORY_MAX,
        )

    def test_daily_tally_counts_completed_pulls(self):
        self.pull(27)
        self.pull(24)

        today = self.classifier.snapshot()["today"]
        self.assertEqual(today["shots"], 2)
        # 25 s and 22 s of flowing time at 1.4 ml/s: the shot volumes only.
        self.assertAlmostEqual(today["ml"], (25.0 + 22.0) * 1.4, places=1)

    def test_daily_tally_resets_at_local_midnight(self):
        self.pull(27)
        self.assertEqual(self.classifier.snapshot()["today"]["shots"], 1)

        # The wall clock crosses local midnight between two render ticks;
        # the next update() starts a fresh day (the stamp is only compared,
        # so an out-of-range day number is fine for the test).
        stamp = localtime()[:3]
        next_day = (stamp[0], stamp[1], stamp[2] + 1)
        with mock.patch("baristaos.machine_state.localtime", return_value=next_day):
            self.classifier.update(0.0, 1.2)

        today = self.classifier.snapshot()["today"]
        self.assertEqual(today["shots"], 0)
        self.assertEqual(today["ml"], 0.0)

    def test_unknown_without_pressure_sensors(self):
        self.assertEqual(self.classifier.update(None, None), MachineState.UNKNOWN)

    def test_snapshot_carries_label_and_severity(self):
        self.settle(0.0, 1.2)
        snapshot = self.classifier.snapshot()
        self.assertEqual(snapshot["label"], "Ready for a shot")
        self.assertEqual(snapshot["severity"], "good")


if __name__ == "__main__":
    unittest.main()


class TestPulseGatedShots(unittest.TestCase):
    """The real app passes the flow meter, so pulses decide that water moves."""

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
        self.classifier = MachineStateClassifier()

    def tick(self, head, boiler, pulses=0, failed=False, step=0.1):
        self.clock.advance(step)
        for _ in range(pulses):
            self.meter._note_pulse(self.clock.now)
        if failed:
            # What the app passes when the flow read fails.
            return self.classifier.update(head, boiler, None, None, flow_sensor=None)
        total = self.meter.pulses * 1000.0 / self.meter.pulses_per_liter
        return self.classifier.update(
            head, boiler, 1.2 if pulses else 0.0, total, flow_sensor=self.meter
        )

    def test_a_failed_flow_read_does_not_keep_static_head_as_a_shot(self):
        # A heat exchanger idles with the head at pump level.
        for _ in range(30):
            self.tick(9.5, 1.2)
        for _ in range(20):
            self.assertIsNotNone(self.tick(9.5, 1.2, pulses=12))
        self.assertEqual(self.classifier.state, MachineState.BREWING)
        # The meter fails. Pressure with no known flow is not a shot.
        for _ in range(40):
            state = self.tick(9.5, 1.2, failed=True)
        self.assertEqual(state, MachineState.READY)

    def test_a_running_shot_keeps_going_while_the_boiler_sags(self):
        for _ in range(30):
            self.tick(9.5, 0.85)
        # The meter needs two pulses in its window before water counts.
        for _ in range(3):
            self.tick(9.5, 0.85, pulses=1)
        self.assertEqual(self.classifier.state, MachineState.BREWING)
        seen = set()
        for index in range(300):
            boiler = 0.75 if 100 <= index < 160 else 0.85
            seen.add(self.tick(9.5, boiler, pulses=1))
        self.assertEqual(seen, {MachineState.BREWING})

    def test_a_short_low_head_pulse_pour_is_not_lengthened_into_a_shot(self):
        from baristaos.shot_history import ShotHistory

        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.classifier.shot_history = history
        for _ in range(20):
            self.tick(1.0, 1.2)
        for _ in range(20):
            self.tick(1.5, 1.2, pulses=1)
        for _ in range(25):
            self.tick(2.5, 1.2, pulses=1)
        for _ in range(30):
            self.tick(0.2, 1.2)
        self.assertEqual(history.list_payload()["count"], 0)

    def test_a_cold_boiler_still_stops_a_shot_from_opening(self):
        for _ in range(30):
            self.tick(2.4, 0.0)
        for _ in range(30):
            state = self.tick(3.0, 0.0, pulses=5)
        self.assertEqual(state, MachineState.HEATING)

    def test_a_vent_inside_the_dwell_closes_the_pull(self):
        # The pump stops and the head vents for 0.7 s: long enough for the
        # meter to show the water stopped, less than the 0.8 s dwell. The
        # next pull follows at once. Two pulls.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(7):
            self.tick(0.2, 1.2)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        history = self.classifier.snapshot()["history"]
        self.assertEqual(len(history), 2)
        for shot in history:
            self.assertLess(shot["seconds"], 21.0)

    def test_a_vented_pull_keeps_its_pulses_out_of_the_next(self):
        # The next pull opens within the gate window of the last. Its
        # back-dated start must not count the closed pull's water again.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(7):
            self.tick(0.2, 1.2)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        history = self.classifier.snapshot()["history"]
        self.assertEqual(len(history), 2)
        for shot in history:
            self.assertAlmostEqual(shot["ml"], 34.0, places=1)
            self.assertAlmostEqual(shot["seconds"], 19.9, places=1)

    def test_a_shot_span_starts_after_the_flush_before_it(self):
        # The flush leaves no span of its own, and the shot opens within the
        # gate window of its last pulse.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(30):
            self.tick(2.5, 1.2, pulses=1)
        flushed = self.clock.now
        for _ in range(7):
            self.tick(0.2, 1.2)
        poured = self.clock.now
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        self.assertEqual(len(self.classifier.snapshot()["history"]), 1)
        ((start, _end),) = self.classifier.shot_spans()
        self.assertGreater(start, flushed)
        # Its own first water stays in.
        self.assertLessEqual(start, poured + 0.1)

    def test_a_closed_pulls_last_pulses_do_not_open_the_next(self):
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(7):
            self.tick(0.2, 1.2)
        self.assertNotEqual(self.classifier.state, MachineState.BREWING)
        # The head reads high again with one new pulse. The window still
        # holds the last pull's pulses, but one pulse is not flow.
        self.tick(9.0, 1.2, pulses=1)
        self.assertNotEqual(self.classifier.state, MachineState.BREWING)
        self.tick(9.0, 1.2, pulses=1)
        self.assertEqual(self.classifier.state, MachineState.BREWING)

    def test_a_low_head_sample_while_water_flows_does_not_split_the_pull(self):
        # One electrically valid low reading mid-pour. The meter still
        # counts, so it is not a vent: one pull, and it can still hold.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        self.tick(0.2, 1.2, pulses=1)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        # A pause that keeps the head charged, then the same pour again.
        for _ in range(30):
            self.tick(8.0, 1.2)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        history = self.classifier.snapshot()["history"]
        self.assertEqual(len(history), 1)
        self.assertGreater(history[0]["seconds"], 29.0)

    def test_a_short_vent_with_the_water_just_stopped_waits_for_the_dwell(self):
        # 0.4 s of low head: the meter has not yet shown the water stopped,
        # and the dwell has not passed, so the pour that follows is the
        # same pull.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(4):
            self.tick(0.2, 1.2)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        self.assertEqual(len(self.classifier.snapshot()["history"]), 1)

    def test_a_failed_head_read_inside_the_dwell_does_not_split_the_pull(self):
        # No head reading is not a measured vent: the pull goes on.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        self.tick(None, 1.2, pulses=1)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        history = self.classifier.snapshot()["history"]
        self.assertEqual(len(history), 1)

    def test_a_held_pull_resumes_while_the_boiler_is_below_ready(self):
        # A pause that keeps the head charged lets the boiler sag below
        # ready, so the dwell publishes Heating. Flow returning inside the
        # merge window is the same pull, not a new one the boiler blocks.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(100):
            self.tick(9.0, 0.85, pulses=1)
        for _ in range(30):
            self.tick(8.0, 0.7)
        self.assertEqual(self.classifier.state, MachineState.HEATING)
        seen = set()
        for _ in range(100):
            seen.add(self.tick(9.0, 0.7, pulses=1))
        self.assertIn(MachineState.BREWING, seen)
        for _ in range(40):
            self.tick(0.0, 1.2)
        history = self.classifier.snapshot()["history"]
        self.assertEqual(len(history), 1)
        self.assertGreater(history[0]["seconds"], 18.0)

    def test_a_dropped_head_read_does_not_stop_a_later_pause_from_holding(self):
        # One sample with no head reading mid-pour, then a pause that keeps
        # the head charged. A missing reading is not a vent, so the pause
        # still holds and the resumed pour is the same shot.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        self.tick(None, 1.2, pulses=1)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(30):
            self.tick(8.0, 1.2)
        for _ in range(100):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        history = self.classifier.snapshot()["history"]
        self.assertEqual(len(history), 1)
        self.assertGreater(history[0]["seconds"], 29.0)

    def test_a_pause_with_no_head_reading_ends_at_the_merge_window(self):
        # No reading cannot confirm a vent, but the hold still expires.
        for _ in range(30):
            self.tick(0.0, 1.2)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        # The pull holds from the sample that leaves Brewing. No reading
        # cannot confirm a vent, so it stays open until the merge window.
        held_at = None
        checked = set()
        for index in range(140):
            state = self.tick(8.0 if index < 20 else None, 1.2)
            if held_at is None and state != MachineState.BREWING:
                held_at = self.clock.now
            if held_at is None:
                continue
            held = self.clock.now - held_at
            saved = len(self.classifier.snapshot()["history"])
            if 9.75 < held < 9.95:
                self.assertTrue(self.classifier.shot_is_open)
                self.assertEqual(saved, 0)
                checked.add("before")
            if 10.05 < held < 10.25:
                self.assertFalse(self.classifier.shot_is_open)
                self.assertEqual(saved, 1)
                checked.add("after")
        self.assertEqual(checked, {"before", "after"})
        self.assertEqual(len(self.classifier.snapshot()["history"]), 1)
        for _ in range(200):
            self.tick(9.0, 1.2, pulses=1)
        for _ in range(40):
            self.tick(0.0, 1.2)
        self.assertEqual(len(self.classifier.snapshot()["history"]), 2)
