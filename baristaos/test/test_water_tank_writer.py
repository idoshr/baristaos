"""The water tank writes on a background thread, never on the render loop."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from baristaos import json_store
from baristaos.water_tank import TankSaveError, WaterTank

REAL_WRITE = json_store.atomic_write_json


class BlockingWrite:
    """Stands in for atomic_write_json; holds each write until released."""

    def __init__(self, fail=False):
        self.release = threading.Event()
        self.started = threading.Event()
        self.payloads = []
        self.fail = fail

    def __call__(self, path, payload):
        self.started.set()
        self.release.wait(timeout=10)
        self.payloads.append(payload)
        if self.fail:
            raise OSError("card went away")
        REAL_WRITE(path, payload)


def read(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def writer_threads():
    return [t for t in threading.enumerate() if t.name == "water-tank"]


def run_in_thread(func):
    """Start func on a thread; return (thread, done event, errors list)."""
    done = threading.Event()
    errors = []

    def body():
        try:
            func()
        except Exception as error:
            errors.append(error)
        finally:
            done.set()

    thread = threading.Thread(target=body)
    thread.start()
    return thread, done, errors


class TestWaterTankWriter(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "tank.json")

    def tank(self, **kwargs):
        kwargs.setdefault("save_interval", 0.0)
        tank = WaterTank(state_path=self.path, **kwargs)
        self.addCleanup(self._close_quietly, tank)
        return tank

    @staticmethod
    def _close_quietly(tank):
        try:
            tank.close()
        except Exception:
            pass

    def test_update_does_not_wait_for_a_blocked_disk_write(self):
        tank = self.tank()
        blocking = BlockingWrite()
        with mock.patch("baristaos.water_tank.atomic_write_json", blocking):
            tank.update(0.0)
            self.assertTrue(blocking.started.wait(timeout=2))

            # The writer is stuck in the first write and is only released
            # below, so had any update() waited on the disk, none of them
            # could have finished. Each one only replaces the pending payload.
            for total in range(1, 101):
                tank.update(float(total))
            self.assertAlmostEqual(tank.used_ml, 100.0)
            self.assertEqual(blocking.payloads, [])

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

            thread, done, errors = run_in_thread(tank.reset)
            # reset() waits for its own payload, which is behind the stuck one.
            self.assertFalse(done.wait(timeout=0.2))
            blocking.release.set()
            thread.join(timeout=5)
            self.assertTrue(done.is_set())
            self.assertEqual(errors, [])

        saved = read(self.path)
        self.assertEqual(saved["refills"], 1)
        self.assertEqual(saved["used_ml"], 0.0)

    def test_reset_raises_when_the_refill_cannot_be_written(self):
        tank = self.tank()
        tank.update(0.0)
        tank.update(300.0)
        tank.flush()

        with mock.patch(
            "baristaos.water_tank.atomic_write_json",
            side_effect=OSError("No space left on device"),
        ):
            with self.assertRaises(TankSaveError):
                tank.reset()

        # The refill was undone, in memory and on disk alike.
        self.assertEqual(tank.used_ml, 300.0)
        self.assertEqual(tank.refills, 0)
        self.assertEqual(read(self.path)["used_ml"], 300.0)

        # The dashboard says "Try again". The retry counts one refill.
        tank.reset()
        saved = read(self.path)
        self.assertEqual(saved["refills"], 1)
        self.assertEqual(saved["used_ml"], 0.0)

    def test_a_failed_refill_keeps_a_discount_made_while_it_waited(self):
        tank = self.tank()
        tank.update(0.0)
        tank.update(300.0)
        tank.flush()
        started = threading.Event()
        release = threading.Event()

        def refills_fail(path, payload):
            if payload["refills"]:
                started.set()
                release.wait(timeout=10)
                raise OSError("card went away")
            REAL_WRITE(path, payload)

        with mock.patch("baristaos.water_tank.atomic_write_json", refills_fail):
            thread, done, errors = run_in_thread(tank.reset)
            self.assertTrue(started.wait(timeout=2))
            # A suspect shot is saved while the refill's write is on the card.
            tank.update(320.0)
            tank.discount(20.0)
            release.set()
            thread.join(timeout=5)
            tank.flush()
        self.assertEqual(len(errors), 1)
        self.assertEqual(tank.refills, 0)
        self.assertTrue(tank.snapshot()["suspect_adjusted"])
        self.assertTrue(read(self.path)["suspect_adjusted"])

    def test_a_failed_refill_takes_off_a_discount_the_refill_absorbed(self):
        # 300 ml used, 200 of it an open suspect pull. The refill zeroes
        # usage, 20 ml more flows, and the pull closes at 220 ml: only 20
        # can come off then. The refill fails, so the other 200 come off
        # the restored usage: 300 + 20 - 220 = 100.
        tank = self.tank()
        tank.update(0.0)
        tank.update(300.0)
        tank.flush()
        started = threading.Event()
        release = threading.Event()

        def refills_fail(path, payload):
            if payload["refills"]:
                started.set()
                release.wait(timeout=10)
                raise OSError("card went away")
            REAL_WRITE(path, payload)

        with mock.patch("baristaos.water_tank.atomic_write_json", refills_fail):
            thread, done, errors = run_in_thread(tank.reset)
            self.assertTrue(started.wait(timeout=2))
            tank.update(320.0)
            self.assertAlmostEqual(tank.discount(220.0), 20.0)
            release.set()
            thread.join(timeout=5)
            tank.flush()
        self.assertEqual(len(errors), 1)
        self.assertAlmostEqual(tank.used_ml, 100.0)
        self.assertAlmostEqual(read(self.path)["used_ml"], 100.0)
        # Later readings stay net of the whole discount.
        tank.update(330.0)
        self.assertAlmostEqual(tank.used_ml, 110.0)

    def test_a_refill_that_lands_drops_the_absorbed_discount(self):
        tank = self.tank()
        tank.update(0.0)
        tank.update(300.0)
        tank.reset()
        tank.update(320.0)
        tank.discount(220.0)
        self.assertAlmostEqual(tank.used_ml, 0.0)
        tank.update(330.0)
        self.assertAlmostEqual(tank.used_ml, 10.0)

    def test_a_failed_refill_keeps_the_water_drawn_since(self):
        tank = self.tank()
        tank.update(0.0)
        tank.update(300.0)
        tank.flush()
        started = threading.Event()
        release = threading.Event()

        def refills_fail(path, payload):
            # Every payload that carries the refill fails; the undone state
            # is written.
            if payload["refills"]:
                started.set()
                release.wait(timeout=10)
                raise OSError("card went away")
            REAL_WRITE(path, payload)

        with mock.patch("baristaos.water_tank.atomic_write_json", refills_fail):
            thread, done, errors = run_in_thread(tank.reset)
            self.assertTrue(started.wait(timeout=2))
            # The render loop queues a newer state, which still carries the
            # refill, while the refill's own write is on the card.
            tank.update(320.0)
            release.set()
            thread.join(timeout=5)
            tank.flush()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TankSaveError)
        self.assertEqual(tank.refills, 0)
        self.assertAlmostEqual(tank.used_ml, 320.0)
        # The undone state is the last one queued, so it is what lands.
        saved = read(self.path)
        self.assertEqual(saved["refills"], 0)
        self.assertAlmostEqual(saved["used_ml"], 320.0)

    def test_reset_is_not_failed_by_a_newer_write(self):
        tank = self.tank()
        tank.update(0.0)
        tank.flush()
        calls = []

        def newer_write_fails(path, payload):
            calls.append(payload)
            if payload["refills"] == 1 and payload["used_ml"] == 0.0:
                # The render loop queues a newer state while the refill's
                # own write is on the card. That newer write fails.
                tank.update(50.0)
                REAL_WRITE(path, payload)
                return
            raise OSError("card went away")

        with mock.patch("baristaos.water_tank.atomic_write_json", newer_write_fails):
            tank.reset()  # its own write landed: no error
            with self.assertRaises(TankSaveError):
                tank.flush()
        self.assertEqual(tank.refills, 1)
        self.assertEqual(read(self.path)["refills"], 1)
        self.assertEqual(len(calls), 2)

    def test_save_writes_now_and_skips_an_unchanged_counter(self):
        tank = self.tank(save_interval=3600.0)
        tank.update(0.0)
        tank.update(250.0)  # throttled: nothing queued yet
        self.assertFalse(os.path.exists(self.path))

        tank.save()
        self.assertEqual(read(self.path)["used_ml"], 250.0)

        with mock.patch("baristaos.water_tank.atomic_write_json") as write:
            tank.save()
        write.assert_not_called()

    def test_save_waits_for_a_write_the_render_loop_queued(self):
        tank = self.tank()
        blocking = BlockingWrite()
        with mock.patch("baristaos.water_tank.atomic_write_json", blocking):
            tank.update(0.0)
            self.assertTrue(blocking.started.wait(timeout=2))

            # Nothing changed since the render loop queued it, but it is not
            # on disk yet, so save() must still wait.
            thread, done, errors = run_in_thread(tank.save)
            self.assertFalse(done.wait(timeout=0.2))
            blocking.release.set()
            thread.join(timeout=5)
            self.assertEqual(errors, [])

        self.assertEqual(read(self.path)["used_ml"], 0.0)

    def test_save_reports_a_failed_write_the_render_loop_queued(self):
        tank = self.tank()
        blocking = BlockingWrite(fail=True)
        with mock.patch("baristaos.water_tank.atomic_write_json", blocking):
            tank.update(0.0)
            self.assertTrue(blocking.started.wait(timeout=2))
            thread, done, errors = run_in_thread(tank.save)
            blocking.release.set()
            thread.join(timeout=5)

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], TankSaveError)
        # A retry writes it.
        tank.save()
        self.assertEqual(read(self.path)["used_ml"], 0.0)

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
            with self.assertRaises(TankSaveError):
                tank.flush()
            self.assertFalse(os.path.exists(self.path))
            # Same counter again: the failed write is retried, not skipped.
            tank.update(0.0)
            tank.flush()

        self.assertEqual(len(calls), 2)
        self.assertEqual(read(self.path)["used_ml"], 0.0)

    def test_a_capacity_change_alone_is_saved(self):
        tank = self.tank(capacity_ml=1600.0)
        tank.update(0.0)
        tank.flush()
        self.assertEqual(read(self.path)["capacity_ml"], 1600.0)

        tank.set_capacity(2100.0)
        tank.update(0.0)  # idle machine: no water moved
        tank.flush()
        self.assertEqual(read(self.path)["capacity_ml"], 2100.0)

        # Reloaded with the same size: nothing to rewrite.
        tank.close()
        restored = self.tank(capacity_ml=2100.0)
        with mock.patch("baristaos.water_tank.atomic_write_json") as write:
            restored.update(0.0)
            restored.flush()
        write.assert_not_called()

    def test_write_one_with_no_path_records_the_generation(self):
        tank = WaterTank(state_path=None, save_interval=0.0)
        tank._write_one({"used_ml": 1.0}, (1.0, 0, None), 3)
        self.assertEqual(tank._written, 3)
        self.assertEqual(tank._saved_generation, 3)
        self.assertIsNone(tank._write_error)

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

    def test_a_tank_that_never_saves_starts_no_thread(self):
        before = len(writer_threads())
        tank = self.tank(save_interval=3600.0)
        tank.update(0.0)
        tank.update(5.0)  # throttled
        self.assertEqual(len(writer_threads()), before)
        self.assertIsNone(tank._writer)

    def test_close_saves_and_stops_the_writer(self):
        tank = self.tank(save_interval=3600.0)
        tank.update(0.0)
        tank.save()
        writer = tank._writer
        tank.update(42.0)  # throttled: only close() writes it

        tank.close()

        self.assertFalse(writer.is_alive())
        self.assertEqual(read(self.path)["used_ml"], 42.0)
        tank.close()  # idempotent

    def test_close_timeout_keeps_the_exit_flush_and_the_last_write(self):
        tank = self.tank()
        blocking = BlockingWrite()
        with mock.patch("baristaos.water_tank.atomic_write_json", blocking):
            tank.update(0.0)
            self.assertTrue(blocking.started.wait(timeout=2))
            tank.update(80.0)
            with mock.patch("baristaos.water_tank.atexit.unregister") as unregister:
                start = time.monotonic()
                with self.assertRaises(TimeoutError):
                    tank.close(timeout=0.2)
                self.assertLess(time.monotonic() - start, 2.0)
            unregister.assert_not_called()
            self.assertTrue(tank._writer.is_alive())

            # The writer still drains the last payload once the card answers.
            blocking.release.set()
            tank.flush()
            tank._writer.join(timeout=2)
            self.assertFalse(tank._writer.is_alive())

        self.assertEqual(read(self.path)["used_ml"], 80.0)

    def test_refill_after_close_is_written_on_the_calling_thread(self):
        tank = self.tank()
        tank.update(0.0)
        tank.update(500.0)
        tank.close()

        tank.reset()

        self.assertEqual(read(self.path)["refills"], 1)
        self.assertEqual(read(self.path)["used_ml"], 0.0)
        self.assertFalse(tank._writer.is_alive())

    def test_refill_after_close_that_cannot_be_written_raises(self):
        tank = self.tank()
        tank.update(0.0)
        tank.close()

        with mock.patch(
            "baristaos.water_tank.atomic_write_json",
            side_effect=OSError("read-only file system"),
        ):
            with self.assertRaises(TankSaveError):
                tank.reset()
        # Undone, so the retry counts one refill.
        self.assertEqual(tank.refills, 0)
        tank.reset()
        self.assertEqual(read(self.path)["refills"], 1)

    def test_a_dead_writer_does_not_leave_saves_waiting(self):
        tank = self.tank()
        with mock.patch.object(tank, "_write_one", side_effect=RuntimeError("bug")):
            with mock.patch("threading.excepthook"):
                tank.update(0.0)
                tank._writer.join(timeout=5)
        self.assertFalse(tank._writer.is_alive())
        # The lost write is reported, not waited on.
        with self.assertRaises(TankSaveError):
            tank.flush(timeout=1.0)
        # Later saves are written inline and are seen as done.
        tank.update(40.0)
        tank.save(timeout=1.0)
        self.assertEqual(read(self.path)["used_ml"], 40.0)
        tank.reset(timeout=1.0)
        self.assertEqual(read(self.path)["refills"], 1)


class TestShutdownClosesTheTank(unittest.TestCase):
    def test_shutdown_closes_the_tank_once_instead_of_saving_twice(self):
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
        self.assertEqual(names.count("close"), 1)
        self.assertNotIn("save", names)
        self.assertNotIn("flush", names)


if __name__ == "__main__":
    unittest.main()
