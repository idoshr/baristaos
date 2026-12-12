"""A ramped flow trace keeps the pulse count on the integrated volume."""

import unittest

from baristaos.analog_sensor.analog_sensor import ADCInterface
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.sim.machine import PULSES_PER_LITER, Segment, SimulatedMachine


class HoldADC(ADCInterface):
    def __init__(self):
        self._voltage = 0.0

    def set(self, voltage):
        self._voltage = voltage

    def read(self):
        return min(self._voltage / 3.3, 1.0)

    @property
    def voltage(self):
        return self._voltage


def _replay(machine, seconds, step=0.005):
    adc = HoldADC()
    sensor = WaterFlowAnalogSensor(
        adc=adc, name="Brew", pulses_per_liter=PULSES_PER_LITER, sample_interval=None
    )
    t = 0.0
    while t <= seconds + 1e-9:
        adc.set(machine.voltage(SimulatedMachine.FLOW, t))
        sensor.read()
        t += step
    return sensor.pulses * 1000.0 / PULSES_PER_LITER


class TestRampedFlowVolume(unittest.TestCase):
    def test_a_ramp_then_a_hold_stays_within_five_percent(self):
        # 0 to 2 ml/s over 6 s is 6 ml. A further 10 s at 1 ml/s is 10 ml.
        machine = SimulatedMachine(
            seed=3,
            segments=[
                Segment(
                    0.0,
                    6.0,
                    "shot",
                    head_bar=9.0,
                    boiler_bar=1.2,
                    flow_from=0.0,
                    flow_mls=2.0,
                ),
                Segment(
                    6.0,
                    16.0,
                    "shot",
                    head_bar=9.0,
                    boiler_bar=1.2,
                    flow_mls=1.0,
                ),
            ],
        )
        expected = machine.integrated_ml(16.0)
        self.assertAlmostEqual(expected, 16.0, places=3)
        volume = _replay(machine, 16.0)
        self.assertLess(abs(volume - expected) / expected, 0.05)

    def test_the_first_second_of_a_shot_does_not_spike(self):
        machine = SimulatedMachine(
            seed=7,
            segments=[
                Segment(0.0, 8.0, "shot", head_bar=9.0, boiler_bar=1.2, flow_mls=1.5),
            ],
        )
        volume = _replay(machine, 1.0)
        self.assertLess(abs(volume - 1.5) / 1.5, 0.05)
