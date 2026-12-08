"""Replay the 8 December 2026 Appartamento traces.

The fill must not become a shot. Warm-up is heating, then ready, and never
brewing. The synthetic shot 76 saves once, with that shot's duration and
volume. The water that left the tank during the fill still counts there.
"""

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

from baristaos.machine_state import MachineState, MachineStateClassifier
from baristaos.shot_history import ShotHistory
from baristaos.water_tank import WaterTank


class MilliClock:
    """Monotonic clock that steps in whole milliseconds.

    Tenths of a second are not exact in binary floating point, and the
    debounce and dwell comparisons are >= a threshold. Whole milliseconds
    keep a 1.0 s and a 0.8 s gap exact.
    """

    def __init__(self, start=500.0):
        self.ms = round(start * 1000)

    def __call__(self):
        return self.ms / 1000.0

    def advance(self, seconds):
        self.ms += int(round(seconds * 1000))


FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "fixtures"
    / "appartamento_2026_12_08.py"
)


def load_fixture():
    spec = importlib.util.spec_from_file_location("appartamento_2026_12_08", FIXTURE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestAppartamentoWarmup(unittest.TestCase):
    def setUp(self):
        self.clock = MilliClock()
        patcher = mock.patch("baristaos.machine_state.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.trace = load_fixture()
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.tank = WaterTank(state_path=None)
        self.classifier = MachineStateClassifier(shot_history=self.history)
        self.total = 0.0
        self.states = []

    def play(self, samples):
        previous = None
        for t, head, boiler, flow in samples:
            if previous is None:
                self.clock.advance(1.0)
            else:
                dt = t - previous
                self.clock.advance(dt)
                self.total += flow * dt
            previous = t
            self.tank.update(self.total)
            state = self.classifier.update(
                head, boiler, flow_mls=flow, total_ml=self.total
            )
            self.states.append((t, state))

    def test_fill_is_not_a_shot_and_warmup_is_never_brewing(self):
        self.play(self.trace.off_samples())
        self.play(self.trace.FILL_SAMPLES)
        self.play(self.trace.warmup_samples())

        by_t = dict(self.states)
        self.assertEqual(by_t[10], MachineState.OFF)
        self.assertEqual(by_t[85], MachineState.HEATING)
        self.assertEqual(by_t[213], MachineState.HEATING)
        self.assertEqual(by_t[498], MachineState.HEATING)
        self.assertEqual(by_t[531], MachineState.READY)
        self.assertNotIn(MachineState.BREWING, [state for _, state in self.states])
        self.assertEqual(self.history.list_payload()["count"], 0)
        self.assertIsNone(self.classifier.snapshot()["shot"])
        self.assertIsNone(self.classifier.snapshot()["last_shot"])
        # The fill really leaves the tank. Shot history does not record it.
        self.assertGreater(self.tank.used_ml, 20.0)

    def test_synthetic_shot_76_saves_one_shot(self):
        self.play(self.trace.off_samples())
        self.play(self.trace.FILL_SAMPLES)
        self.play(self.trace.warmup_samples())
        self.assertEqual(self.history.list_payload()["count"], 0)

        self.play(self.trace.synthetic_shot_76())
        shots = self.history.list_payload()["shots"]
        self.assertEqual(len(shots), 1)
        shot = shots[0]
        self.assertAlmostEqual(shot["seconds"], self.trace.SHOT_76_SECONDS, places=1)
        self.assertAlmostEqual(shot["ml"], self.trace.SHOT_76_ML, places=1)
        self.assertAlmostEqual(
            shot["peak_head_bar"], self.trace.SHOT_76_PEAK_HEAD, places=2
        )
        self.assertAlmostEqual(
            shot["peak_boiler_bar"], self.trace.SHOT_76_PEAK_BOILER, places=2
        )
        self.assertAlmostEqual(
            shot["peak_flow_mls"], self.trace.SHOT_76_PEAK_FLOW, places=2
        )
        self.assertEqual(self.classifier.state, MachineState.READY)
        self.assertIsNone(self.classifier.snapshot()["shot"])
