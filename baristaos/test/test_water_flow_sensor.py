import threading
import time
import unittest

from baristaos.analog_sensor.analog_sensor import ADCInterface
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor


class FakeADC(ADCInterface):
    """ADC stub that plays back a predefined sequence of voltages."""

    def __init__(self, voltages, max_voltage=3.3):
        self._voltages = list(voltages)
        self._index = -1
        self._max_voltage = max_voltage
        self._cached_voltage = 0.0

    def read(self):
        self._index = min(self._index + 1, len(self._voltages) - 1)
        self._cached_voltage = self._voltages[self._index]
        return min(self._cached_voltage / self._max_voltage, 1.0)

    @property
    def voltage(self):
        return self._cached_voltage


class TestWaterFlowAnalogSensor(unittest.TestCase):
    def test_counts_one_pulse_per_rising_edge(self):
        # Three clean pulses (low -> high -> low each time).
        voltages = [0.0, 3.0, 0.0, 3.0, 0.0, 3.0, 0.0]
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC(voltages), name="Brew", pulses_per_liter=100
        )
        for _ in voltages:
            sensor.read()

        self.assertEqual(sensor.pulses, 3)
        self.assertAlmostEqual(sensor.liter, 0.03)

    def test_hysteresis_ignores_noise_between_thresholds(self):
        # Voltage wobbling in the dead band must not create extra pulses.
        voltages = [0.0, 3.0, 1.5, 2.0, 1.5, 2.2, 0.0, 3.0, 0.0]
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC(voltages), name="Brew", pulses_per_liter=100
        )
        for _ in voltages:
            sensor.read()

        # Only two genuine low->high crossings, despite the mid-band wobble.
        self.assertEqual(sensor.pulses, 2)

    def test_inverted_sensor_counts_falling_edges(self):
        # An idle-high (open-collector + pull-up) sensor pulses low.
        voltages = [3.0, 0.0, 3.0, 0.0, 3.0]
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC(voltages), name="Brew", pulses_per_liter=100
        )
        for _ in voltages:
            sensor.read()

        self.assertEqual(sensor.pulses, 2)
        self.assertAlmostEqual(sensor.liter, 0.02)

    def test_idle_high_startup_counts_no_phantom_pulse(self):
        # Latching the idle level must not count as a pulse.
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC([3.0, 3.0, 3.0, 3.0]), name="Brew", pulses_per_liter=100
        )
        for _ in range(4):
            sensor.read()

        self.assertEqual(sensor.pulses, 0)

    def test_reset_keeps_the_polarity_latch(self):
        # Re-syncing after a reset would count the idle level as a pulse.
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC([3.0, 0.0, 3.0]), name="Brew", pulses_per_liter=100
        )
        for _ in range(3):
            sensor.read()
        self.assertEqual(sensor.pulses, 1)

        sensor.reset()
        sensor.read()  # idle-high again: must not count
        self.assertEqual(sensor.pulses, 0)

    def test_threaded_read_returns_a_float_immediately(self):
        # The warm-up sample in __init__ fills the cache, so even with a long
        # interval (thread never fires during the test) read() is never None.
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC([1.5]),
            name="Brew",
            pulses_per_liter=100,
            sample_interval=60.0,
        )
        self.addCleanup(sensor.stop)

        self.assertAlmostEqual(sensor.read(), 1.5 / 3.3)

    def test_background_sampler_counts_pulses(self):
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC([0.0, 3.0, 0.0, 3.0, 0.0, 3.0, 0.0]),
            name="Brew",
            pulses_per_liter=100,
            sample_interval=0.001,
        )
        self.addCleanup(sensor.stop)

        deadline = time.monotonic() + 5.0
        while sensor.pulses < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(sensor.pulses, 3)

    def test_reset_zeroes_volume(self):
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC([0.0, 3.0, 0.0]), name="Brew", pulses_per_liter=100
        )
        for _ in range(3):
            sensor.read()
        self.assertEqual(sensor.pulses, 1)

        sensor.reset()
        self.assertEqual(sensor.pulses, 0)
        self.assertEqual(sensor.liter, 0.0)
        self.assertEqual(sensor.flow_rate, 0.0)

    def test_message_and_unit(self):
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC([0.0]), name="Brew", pulses_per_liter=100
        )
        self.assertEqual(WaterFlowAnalogSensor.unit_of_measurement(), "L")
        self.assertEqual(sensor.message, "Brew: 0.0 L")

    def test_invalid_thresholds_raise(self):
        with self.assertRaises(ValueError):
            WaterFlowAnalogSensor(
                adc=FakeADC([0.0]),
                name="Brew",
                high_threshold=1.0,
                low_threshold=2.0,
            )


class FlakyADC(ADCInterface):
    """Reads fine until ``broken`` is set, then raises like a dropped bus."""

    def __init__(self):
        self.broken = False
        self._voltage = 0.0

    def read(self):
        if self.broken:
            raise OSError("I2C remote I/O error")
        return 0.0

    @property
    def voltage(self):
        return self._voltage


class BlockingADC(ADCInterface):
    """Reads at once until ``blocking`` is set, then waits for ``release``."""

    def __init__(self):
        self.blocking = threading.Event()
        self.entered = threading.Event()
        self.release = threading.Event()

    def read(self):
        if self.blocking.is_set():
            self.entered.set()
            self.release.wait(timeout=10)
        return 0.0

    @property
    def voltage(self):
        return 0.0


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class TestBackgroundSamplerFaults(unittest.TestCase):
    def _raises(self, sensor):
        try:
            sensor.read()
        except RuntimeError:
            return True
        return False

    def test_a_failing_sampler_is_reported_by_read(self):
        adc = FlakyADC()
        sensor = WaterFlowAnalogSensor(adc=adc, name="Brew", sample_interval=0.005)
        sensor.SAMPLER_STALE_SECONDS = 0.1
        try:
            sensor.read()  # healthy
            adc.broken = True
            self.assertTrue(_wait_for(lambda: self._raises(sensor)))
            with self.assertRaisesRegex(RuntimeError, "I2C remote I/O error"):
                sensor.read()
            adc.broken = False
            self.assertTrue(_wait_for(lambda: not self._raises(sensor)))
        finally:
            sensor.stop()

    def test_a_sensor_that_never_read_is_a_fault_at_once(self):
        adc = FlakyADC()
        adc.broken = True
        sensor = WaterFlowAnalogSensor(adc=adc, name="Brew", sample_interval=0.005)
        try:
            with self.assertRaises(RuntimeError):
                sensor.read()
        finally:
            sensor.stop()

    def test_the_render_loop_marks_the_sensor_unhealthy(self):
        from baristaos.app import BaristaOS

        adc = FlakyADC()
        sensor = WaterFlowAnalogSensor(adc=adc, name="Brew", sample_interval=0.005)
        sensor.SAMPLER_STALE_SECONDS = 0.1
        app = BaristaOS(analog_devices=[sensor], render_interval=0.01)
        try:
            adc.broken = True
            time.sleep(0.3)
            app._record_read(sensor, time.monotonic())
            self.assertFalse(app._health["Brew"].ok)
        finally:
            app.shutdown()


class TestPulseScans(unittest.TestCase):
    def test_newest_first_scans_match_a_full_scan(self):
        sensor = WaterFlowAnalogSensor(
            adc=FakeADC([0.0]), name="Brew", pulses_per_liter=100
        )
        times = [10.0 + i * 0.07 for i in range(400)] + [60.0, 60.5, 63.0, 63.2]
        for ts in times:
            sensor._note_pulse(ts)
        for start, end in ((0.0, 100.0), (20.0, 40.0), (59.0, 64.0), (63.1, 63.2)):
            expected_before = sum(1 for ts in times if ts < start)
            self.assertEqual(sensor.count_before(start), expected_before)
            window = [ts for ts in times if start <= ts <= end]
            expected = sum(b - a for a, b in zip(window, window[1:]) if b - a <= 1.0)
            self.assertAlmostEqual(sensor.flowing_seconds(start, end, 1.0), expected)


class TestSamplerStaleLimit(unittest.TestCase):
    def _stopped(self, interval, broken=False):
        """A threaded sensor whose sampler is stopped, so the test owns its status."""
        adc = FlakyADC()
        adc.broken = broken
        sensor = WaterFlowAnalogSensor(adc=adc, name="Brew", sample_interval=interval)
        sensor.stop()
        return sensor

    def test_a_slow_configured_interval_is_not_a_stall(self):
        sensor = self._stopped(1.5)
        # Two seconds since the last good sample: normal at 1.5 s per sample.
        sensor._sampler_status = (time.monotonic() - 2.0, None)
        sensor.read()
        sensor._sampler_status = (time.monotonic() - 5.0, None)
        with self.assertRaisesRegex(RuntimeError, "stalled"):
            sensor.read()

    def test_the_default_interval_keeps_the_one_second_limit(self):
        sensor = self._stopped(0.005)
        sensor._sampler_status = (time.monotonic() - 2.0, None)
        with self.assertRaisesRegex(RuntimeError, "stalled"):
            sensor.read()

    def test_a_recovered_sampler_reads_clean_after_a_late_start(self):
        # Warm sample failed and the render loop started well after that.
        sensor = self._stopped(0.005, broken=True)
        sensor._sampler_started = time.monotonic() - 5.0
        sensor._sampler_status = (time.monotonic(), None)  # then it recovered
        sensor.read()

    def test_a_slow_live_sampler_is_not_a_fault_until_it_hangs(self):
        adc = BlockingADC()
        sensor = WaterFlowAnalogSensor(adc=adc, name="Brew", sample_interval=0.005)
        try:
            # The warm sample went through; the next conversion is stuck
            # behind the bus, with no error, and the thread is alive.
            adc.blocking.set()
            self.assertTrue(adc.entered.wait(timeout=2))
            sensor._sampler_status = (time.monotonic() - 2.0, None)
            sensor.read()
            sensor._sampler_status = (time.monotonic() - 6.0, None)
            with self.assertRaisesRegex(RuntimeError, "stalled"):
                sensor.read()
            # A failing bus is still reported after the short limit.
            sensor._sampler_status = (time.monotonic() - 2.0, OSError("I2C"))
            with self.assertRaisesRegex(RuntimeError, "flow sampling failed"):
                sensor.read()
        finally:
            adc.blocking.clear()
            adc.release.set()
            sensor.stop()

    def test_value_returns_the_cached_sample_without_raising(self):
        sensor = self._stopped(0.005, broken=True)
        self.assertIsNone(sensor.value)
        with self.assertRaises(RuntimeError):
            sensor.read()


if __name__ == "__main__":
    unittest.main()
