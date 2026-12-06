"""The water tank writes on a background thread, never on the render loop."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from baristaos import json_store
from baristaos.water_tank import WaterTank

REAL_WRITE = json_store.atomic_write_json


class BlockingWrite:
    """Stands in for atomic_write_json; holds each write until released."""

    def __init__(self):
        self.release = threading.Event()
        self.started = threading.Event()
        self.payloads = []

    def __call__(self, path, payload):
        self.started.set()
        self.release.wait(timeout=10)
        self.payloads.append(payload)
        REAL_WRITE(path, payload)


def read(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def writer_threads():
    return [t for t in threading.enumerate() if t.name == "water-tank"]


class TestWaterTankWriter(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "tank.json")

    def tank(self, **kwargs):
        kwargs.setdefault("save_interval", 0.0)
        tank = WaterTank(state_path=self.path, **kwargs)
        self.addCleanup(tank.close)
        return tank

    def test_update_returns_promptly_while_the_disk_write_blocks(self):
        tank = self.tank()
        blocking = BlockingWrite()
        with mock.patch("baristaos.water_tank.atomic_write_json", blocking):
            tank.update(0.0)
            self.assertTrue(blocking.started.wait(timeout=2))

            # The writer is stuck in the first write. Render-loop ticks keep
            # going: each one only replaces the pending payload.
            slowest = 0.0
            for total in range(1, 101):
                start = time.perf_counter()
                tank.update(float(total))
                slowest = max(slowest, time.perf_counter() - start)
            self.assertLess(slowest, 0.05)
            self.assertAlmostEqual(tank.used_ml, 100.0)

            blocking.release.set()
            tank.flush()

        # Only the newest of the queued payloads was written after the stuck
        # one; the 99 in between were coalesced away.
        self.assertEqual(len(blocking.payloads), 2)
        self.assertEqual(read(self.path)["used_ml"], 100.0)

    def test_reset_is_on_disk_when_it_returns(self):
        tank = self.tank()
        tank.update(0.0)
        tank.update(700.0)

        tank.reset()

        saved = read(self.path)
        self.assertEqual(saved["used_ml"], 0.0)
        self.assertEqual(saved["refills"], 1)

    def test_reset_lands_after_an_older_write_already_in_flight(self):
        tank = self.tank()
        blocking = BlockingWrite()
        with mock.patch("baristaos.water_tank.atomic_write_json", blocking):
            tank.update(0.0)
            tank.update(900.0)
            self.assertTrue(blocking.started.wait(timeout=2))

            done = threading.Event()

            def refill():
                tank.reset()
                done.set()

            thread = threading.Thread(target=refill)
            thread.start()
            # reset() waits for its own payload, which is behind the stuck one.
            self.assertFalse(done.wait(timeout=0.2))
            blocking.release.set()
            thread.join(timeout=5)
            self.assertTrue(done.is_set())

        saved = read(self.path)
        self.assertEqual(saved["refills"], 1)
        self.assertEqual(saved["used_ml"], 0.0)

    def test_save_writes_now_and_skips_an_unchanged_counter(self):
        tank = self.tank(save_interval=3600.0)
        tank.update(0.0)
        tank.update(250.0)  # throttled: nothing written yet
        self.assertFalse(os.path.exists(self.path))

        tank.save()
        self.assertEqual(read(self.path)["used_ml"], 250.0)

        with mock.patch("baristaos.water_tank.atomic_write_json") as write:
            tank.save()
            tank.flush()
        write.assert_not_called()

    def test_writer_survives_an_unexpected_error_and_retries(self):
        tank = self.tank()
        calls = []

        def flaky(path, payload):
            calls.append(payload)
            if len(calls) == 1:
                raise ValueError("not an OSError")
            REAL_WRITE(path, payload)

        with mock.patch("baristaos.water_tank.atomic_write_json", flaky):
            tank.update(0.0)
            tank.flush()
            self.assertFalse(os.path.exists(self.path))
            # Same counter again: the failed write is retried, not skipped.
            tank.update(0.0)
            tank.flush()

        self.assertEqual(len(calls), 2)
        self.assertEqual(read(self.path)["used_ml"], 0.0)

    def test_no_state_path_starts_no_thread(self):
        before = len(writer_threads())
        tank = WaterTank(state_path=None, save_interval=0.0)
        tank.update(0.0)
        tank.update(10.0)
        tank.reset()
        tank.save()
        tank.flush()
        tank.close()
        self.assertEqual(len(writer_threads()), before)

    def test_close_stops_the_writer_after_flushing(self):
        tank = self.tank()
        tank.update(0.0)
        tank.update(42.0)
        writer = tank._writer
        self.assertTrue(writer.is_alive())

        tank.close()

        self.assertFalse(writer.is_alive())
        self.assertEqual(read(self.path)["used_ml"], 42.0)
        tank.close()  # idempotent


class TestShutdownClosesTheTank(unittest.TestCase):
    def test_shutdown_saves_then_closes_the_tank(self):
        from baristaos.app import BaristaOS

        tank = mock.Mock(spec=WaterTank)
        app = BaristaOS(
            analog_devices=[],
            digital_sensors=[],
            web_server=None,
            tank=tank,
        )
        app.shutdown()

        names = [call[0] for call in tank.method_calls]
        self.assertIn("save", names)
        self.assertIn("close", names)
        self.assertLess(names.index("save"), names.index("close"))


if __name__ == "__main__":
    unittest.main()
