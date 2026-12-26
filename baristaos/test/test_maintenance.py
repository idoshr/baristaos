"""Maintenance counters: backflush and descale reminders (#28)."""

import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from time import sleep
from unittest import mock

import jsonschema

from baristaos import maintenance as module
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.app import BaristaOS
from baristaos.machine_state import MachineStateClassifier
from baristaos.maintenance import (
    KINDS,
    Limit,
    Maintenance,
    MaintenanceSaveError,
    limits_from_env,
    maintenance_path,
)
from baristaos.shot_history import ShotHistory
from baristaos.sim.machine import SimulatedMachine, reference_program
from baristaos.sim.session import build_sim_app, drive, virtual_clock
from baristaos.test.test_contracts import _component, _response_schema
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

HEADER = {"X-Espresso-Dashboard": "1"}
ALWAYS = {kind: Limit(shots=1000) for kind in KINDS}
VARIABLES = (
    "BACKFLUSH_AFTER_SHOTS",
    "BACKFLUSH_AFTER_LITERS",
    "DESCALE_AFTER_SHOTS",
    "DESCALE_AFTER_LITERS",
)


class TestLimitsFromEnv(unittest.TestCase):
    def _parse(self, **env):
        out = io.StringIO()
        with redirect_stdout(out):
            limits = limits_from_env(env)
        return limits, out.getvalue()

    def test_unset_blank_and_zero_are_off_quietly(self):
        off = {"backflush": Limit(), "descale": Limit()}
        for env in ({}, dict.fromkeys(VARIABLES, " "), dict.fromkeys(VARIABLES, "0")):
            with self.subTest(env=env):
                self.assertEqual(self._parse(**env), (off, ""))
        self.assertFalse(off["backflush"].enabled)

    def test_each_variable_sets_its_own_limit(self):
        limits, printed = self._parse(
            BACKFLUSH_AFTER_SHOTS=" 100 ",
            BACKFLUSH_AFTER_LITERS="7.5",
            DESCALE_AFTER_LITERS="60",
        )
        self.assertEqual(limits["backflush"], Limit(100, 7500.0))
        self.assertEqual(limits["descale"], Limit(0, 60000.0))
        self.assertEqual(printed, "")

    def test_a_bad_value_warns_once_and_is_off(self):
        for name in VARIABLES:
            values = ["often", "-1", "nan", "inf", "1e308"]
            if name.endswith("SHOTS"):
                values.append("2.5")
            for value in values:
                with self.subTest(name=name, value=value):
                    limits, printed = self._parse(**{name: value})
                    self.assertFalse(any(limit.enabled for limit in limits.values()))
                    self.assertEqual(printed.count("WARNING"), 1)
                    self.assertIn(f"{name}='{value}'", printed)


class TestCounting(unittest.TestCase):
    def test_water_follows_the_lifetime_total(self):
        care = Maintenance(limits=ALWAYS)
        for total in (100.0, 100.0, 250.0, float("nan")):
            care.update(total)
        self.assertEqual(care.snapshot()["descale"]["ml"], 250.0)
        # The meter started over: all it reports is new water.
        care.update(30.0)
        self.assertEqual(care.snapshot()["descale"]["ml"], 280.0)

    def test_a_reset_zeroes_only_its_own_counter(self):
        care = Maintenance(limits=ALWAYS)
        care.update(500.0)
        care.add_shot()
        care.reset("backflush")
        care.update(520.0)
        care.add_shot()
        block = care.snapshot()
        self.assertEqual(
            (block["backflush"]["shots"], block["backflush"]["ml"]), (1, 20)
        )
        self.assertEqual((block["descale"]["shots"], block["descale"]["ml"]), (2, 520))
        self.assertIsNotNone(block["backflush"]["last_reset"])
        self.assertIsNone(block["descale"]["last_reset"])
        with self.assertRaises(ValueError):
            care.reset("grinder")

    def test_due_at_either_limit(self):
        limits = {"backflush": Limit(2, 100.0), "descale": Limit(0, 100.0)}
        care = Maintenance(limits=limits)
        care.update(99.0)
        care.add_shot()
        block = care.snapshot()
        self.assertFalse(block["backflush"]["due"] or block["descale"]["due"])
        care.add_shot()
        block = care.snapshot()
        self.assertTrue(block["backflush"]["due"])
        self.assertFalse(block["descale"]["due"])
        care.update(100.0)
        self.assertTrue(care.snapshot()["descale"]["due"])

    def test_only_a_kind_with_a_limit_is_served(self):
        care = Maintenance()
        care.add_shot()
        self.assertIsNone(care.snapshot())
        care = Maintenance(limits={"descale": Limit(ml=1.0)})
        self.assertEqual(list(care.snapshot()), ["descale"])

    def test_a_suspect_volume_is_taken_back_out(self):
        care = Maintenance(limits=ALWAYS)
        care.update(100.0)
        # The shot was measured ahead of the last tick.
        care.discount_at_total(900.0, 1000.0)
        self.assertEqual(care.snapshot()["backflush"]["ml"], 100.0)
        care.reset("backflush")
        care.discount_at_total(50.0, None)
        block = care.snapshot()
        self.assertEqual(block["backflush"]["ml"], 0.0)
        self.assertEqual(block["descale"]["ml"], 50.0)

    def test_a_newer_total_cannot_slip_in_before_a_discount(self):
        care = Maintenance(limits=ALWAYS)
        care.update(100.0)

        class Total(float):
            """The final feed lands right after this total was compared."""

            def __ge__(self, other):
                newer = threading.Thread(target=care.update, args=(1100.0,))
                newer.start()
                newer.join(0.2)
                threads.append(newer)
                return float(self) >= other

        threads = []
        care.discount_at_total(900.0, Total(1000.0))
        threads[0].join(5)
        # 1100 ml drawn, 900 of it taken back out.
        self.assertEqual(care.snapshot()["backflush"]["ml"], 200.0)

    def test_no_stamp_while_the_clock_is_not_set(self):
        care = Maintenance(limits=ALWAYS)
        with mock.patch.object(module, "clock_is_synced", return_value=False):
            care.reset("descale")
        self.assertIsNone(care.snapshot()["descale"]["last_reset"])


class TestFile(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "water_tank_maintenance.json")

    def _open(self, **kwargs):
        care = Maintenance(self.path, ALWAYS, **kwargs)
        self.addCleanup(care.close)
        return care

    def _disk(self):
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_the_path_is_named_after_the_tank_file(self):
        self.assertEqual(
            maintenance_path("~/.baristaos/water_tank.json"),
            "~/.baristaos/water_tank_maintenance.json",
        )
        self.assertIsNone(maintenance_path(None))
        # Tank files that differ only in their ending keep their own counters.
        tanks = ("/data/tank.json", "/data/tank.state", "/data/tank")
        self.assertEqual(len({maintenance_path(tank) for tank in tanks}), 3)

    def test_counts_and_reset_time_survive_a_restart(self):
        care = self._open()
        self.assertFalse(os.path.exists(self.path))
        care.update(400.0)
        care.add_shot()
        care.reset("backflush")
        care.update(440.0)
        care.close()
        before = care.snapshot()
        again = self._open()
        self.assertEqual(again.snapshot(), before)
        # The meter starts at zero with the new process.
        again.update(10.0)
        self.assertEqual(again.snapshot()["descale"]["ml"], 450.0)

    def test_a_shot_is_written_without_waiting_for_the_interval(self):
        care = self._open(save_interval=3600)
        written = threading.Event()
        write = care._write

        def wrapped(counts):
            write(counts)
            written.set()

        care._write = wrapped
        care.update(36.0)
        self.assertIsNone(care._writer)
        care.add_shot()
        self.assertTrue(written.wait(5))
        self.assertEqual(self._disk()["descale"]["shots"], 1)

    def test_a_stalled_write_does_not_hold_the_render_loop(self):
        care = self._open(save_interval=0)
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def stall(*_args, **_kwargs):
            started.set()
            release.wait(10)

        with mock.patch.object(module, "atomic_write_json", stall):
            care.add_shot()
            self.assertTrue(started.wait(5))
            care.update(50.0)
            care.add_shot()
            self.assertEqual(care.snapshot()["backflush"]["shots"], 2)
            with self.assertRaises(TimeoutError):
                care.close(timeout=0.05)
            self.assertFalse(care.released)
            release.set()
            care.close()
            self.assertTrue(care.released)

    def test_a_failed_reset_keeps_the_counter_and_the_file(self):
        care = self._open()
        care.update(400.0)
        care.add_shot()
        care.close()
        care = self._open()
        before = care.snapshot()
        with mock.patch.object(
            module, "atomic_write_json", side_effect=OSError("full")
        ):
            with self.assertRaises(MaintenanceSaveError):
                care.reset("backflush")
        self.assertEqual(care.snapshot(), before)
        self.assertEqual(self._disk()["backflush"]["shots"], 1)
        care.reset("backflush")
        self.assertEqual(self._disk()["backflush"]["shots"], 0)

    def test_a_reset_that_failed_after_the_replace_is_written_back(self):
        care = self._open(save_interval=3600)
        care.add_shot()
        care.close()
        care = self._open(save_interval=3600)
        write = module.atomic_write_json
        calls = []
        restored = threading.Event()

        def fails_late(path, payload, **kwargs):
            write(path, payload, **kwargs)
            calls.append(payload)
            if len(calls) == 1:
                raise OSError("directory fsync")
            restored.set()

        with mock.patch.object(module, "atomic_write_json", fails_late):
            with self.assertRaises(MaintenanceSaveError):
                care.reset("backflush")
            # Straight away, with no later reading to ask for it.
            self.assertTrue(restored.wait(5))
        self.assertEqual(self._disk()["backflush"]["shots"], 1)
        # Nor does the refused reset end up as the backup.
        with open(self.path + ".bak", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["backflush"]["shots"], 1)

    def test_what_comes_in_during_a_reset_is_kept(self):
        care = self._open(save_interval=3600)
        care.update(400.0)
        write = module.atomic_write_json

        def pour(path, payload, **kwargs):
            care.update(425.0)
            write(path, payload, **kwargs)

        with mock.patch.object(module, "atomic_write_json", pour):
            care.reset("backflush")
        self.assertEqual(care.snapshot()["backflush"]["ml"], 25.0)
        care.close()
        self.assertEqual(self._disk()["backflush"]["ml"], 25.0)

    def test_a_failed_write_is_tried_again(self):
        care = self._open(save_interval=0)
        out = io.StringIO()
        with (
            redirect_stdout(out),
            mock.patch.object(module, "atomic_write_json", side_effect=OSError("full")),
        ):
            care.add_shot()
            for _ in range(500):
                if "Could not save maintenance" in out.getvalue():
                    break
                sleep(0.01)
        self.assertIn("Could not save maintenance", out.getvalue())
        # The same total: no new water, only the write that is still owed.
        care.update(0.0)
        care.close()
        self.assertEqual(self._disk()["backflush"]["shots"], 1)

    def test_a_failed_write_is_tried_again_with_no_new_reading(self):
        care = self._open(save_interval=0)
        write = module.atomic_write_json
        calls = []
        landed = threading.Event()

        def fails_twice(path, payload, **kwargs):
            calls.append(payload)
            if len(calls) <= 2:
                raise OSError("full")
            write(path, payload, **kwargs)
            landed.set()

        with (
            redirect_stdout(io.StringIO()),
            mock.patch.object(module, "MIN_RETRY_SECONDS", 0.01),
            mock.patch.object(module, "atomic_write_json", fails_twice),
        ):
            care.add_shot()
            self.assertTrue(landed.wait(5))
        self.assertEqual(self._disk()["backflush"]["shots"], 1)

    def test_a_reset_still_running_after_close_keeps_the_file(self):
        care = self._open()
        reset = threading.Thread(target=care.reset, args=("descale",), daemon=True)
        # Held on the way in, before the write itself.
        with care._io_lock:
            reset.start()
            for _ in range(500):
                if care._resets:
                    break
                sleep(0.01)
            self.assertFalse(care.released)
            care.close()
            self.assertFalse(care.released)
        reset.join(5)
        self.assertTrue(care.released)

    def test_a_failed_last_write_is_raised_by_close(self):
        care = self._open()
        care.update(400.0)
        with mock.patch.object(
            module, "atomic_write_json", side_effect=OSError("full")
        ):
            with self.assertRaisesRegex(MaintenanceSaveError, "full"):
                care.close()
        # As with the tank, a new dashboard may still open the file.
        self.assertTrue(care.released)
        new = self._open(save_interval=0)
        new.add_shot()
        new.close()
        # Nothing the old one is still told may replace what that wrote.
        care.save_interval = 0
        care.close()
        care.add_shot()
        care.update(900.0)
        care.close()
        self.assertTrue(care.released)
        self.assertEqual(self._disk()["backflush"]["shots"], 1)
        self.assertEqual(self._disk()["backflush"]["ml"], 0.0)

    def test_a_writer_that_cannot_start_is_tried_again(self):
        care = self._open(save_interval=0)
        no_thread = mock.patch.object(
            module.threading.Thread, "start", side_effect=RuntimeError("no thread")
        )
        with no_thread:
            care.add_shot()
            with mock.patch.object(
                module, "atomic_write_json", side_effect=OSError("full")
            ):
                with self.assertRaisesRegex(MaintenanceSaveError, "full"):
                    care.reset("backflush")
        self.assertEqual(care._counts["backflush"].shots, 1)
        care.update(0.0)
        care.close()
        self.assertEqual(self._disk()["backflush"]["shots"], 1)

    def test_close_reports_a_writer_that_cannot_start(self):
        care = self._open()
        care.update(400.0)
        with mock.patch.object(
            module.threading.Thread, "start", side_effect=RuntimeError("no thread")
        ):
            with self.assertRaisesRegex(MaintenanceSaveError, "no thread"):
                care.close()
        self.assertTrue(care.released)

    def test_a_reset_after_close_is_refused(self):
        # A retired dashboard still answers, and a new one may have the file.
        old = self._open()
        old.add_shot()
        old.close()
        new = self._open()
        new.reset("descale")
        with self.assertRaises(MaintenanceSaveError):
            old.reset("backflush")
        self.assertEqual(self._disk()["descale"]["shots"], 0)
        self.assertEqual(self._disk()["backflush"]["shots"], 1)

    def test_a_bad_file_is_kept_aside_and_the_backup_used(self):
        good = {"descale": {"shots": 7, "ml": 900.0, "last_reset": None}}
        bad = (
            [],
            {"descale": 3},
            {"descale": {"shots": -1}},
            {"descale": {"shots": True}},
            {"descale": {"ml": "lots"}},
            {"descale": {"ml": float("nan")}},
            {"descale": {"ml": 10**400}},
            # Another store's file: a calibration, a shot log.
            {"pulses_per_liter": 1925.0},
            {"shots": []},
            {"descale": {"last_reset": "yesterday"}},
            {"descale": {"last_reset": 5}},
        )
        for payload in bad:
            with self.subTest(payload=payload):
                with open(self.path, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle)
                with open(self.path + ".bak", "w", encoding="utf-8") as handle:
                    json.dump(good, handle)
                with redirect_stdout(io.StringIO()):
                    care = self._open()
                self.assertEqual(care.snapshot()["descale"]["shots"], 7)
                self.assertEqual(care.snapshot()["backflush"]["shots"], 0)
                self.assertFalse(os.path.exists(self.path))
                # Nothing changed since, but the main file is written again.
                care.close()
                self.assertEqual(self._disk()["descale"]["shots"], 7)


class TestRoutes(unittest.TestCase):
    def _client(self, **kwargs):
        server = StatusServer(
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
            **kwargs,
        )
        return server, server.app.test_client()

    def test_no_limit_leaves_the_status_as_it_was(self):
        server, client = self._client()
        server.maintenance.add_shot()
        self.assertNotIn("maintenance", client.get("/api/status").get_json())
        reset = client.post("/api/maintenance/descale/reset", headers=HEADER)
        self.assertEqual(reset.get_json(), {"maintenance": {}})

    def test_the_status_block_and_the_reset(self):
        care = Maintenance(limits={"backflush": Limit(shots=1)})
        _, client = self._client(maintenance=care)
        care.add_shot()
        status = client.get("/api/status").get_json()
        jsonschema.validate(status, _response_schema("/api/status"))
        self.assertTrue(status["maintenance"]["backflush"]["due"])
        response = client.post("/api/maintenance/backflush/reset", headers=HEADER)
        self.assertEqual(response.status_code, 200)
        block = response.get_json()["maintenance"]
        jsonschema.validate(block, _component("Maintenance"))
        self.assertEqual(block["backflush"]["shots"], 0)
        self.assertFalse(block["backflush"]["due"])

    def test_a_reset_needs_the_dashboard_header(self):
        care = Maintenance(limits=ALWAYS)
        _, client = self._client(maintenance=care)
        care.add_shot()
        for headers in ({}, {"X-Espresso-Dashboard": "0"}):
            for kind in KINDS:
                response = client.post(
                    f"/api/maintenance/{kind}/reset", headers=headers
                )
                self.assertEqual(response.status_code, 403)
        self.assertEqual(care.snapshot()["backflush"]["shots"], 1)

    def test_an_unknown_kind_and_a_failed_save(self):
        care = Maintenance(limits=ALWAYS)
        _, client = self._client(maintenance=care)
        missing = client.post("/api/maintenance/grinder/reset", headers=HEADER)
        self.assertEqual(missing.status_code, 404)
        with mock.patch.object(care, "_write", side_effect=OSError("full")):
            with redirect_stdout(io.StringIO()):
                failed = client.post("/api/maintenance/descale/reset", headers=HEADER)
        self.assertEqual(failed.status_code, 503)


class TestMachineFeed(unittest.TestCase):
    def test_saved_shots_count_and_a_flush_adds_only_water(self):
        machine = SimulatedMachine(seed=59, segments=reference_program(), loop=False)
        with virtual_clock() as clock:
            app = build_sim_app(machine=machine)
            app.maintenance.limits = ALWAYS
            drive(app, clock, machine.duration)
        saved = app.shot_history.list_payload()
        block = app.maintenance.snapshot()["backflush"]
        # Three shots and a flush: see reference_program.
        self.assertEqual(saved["count"], 3)
        self.assertEqual(block["shots"], 3)
        self.assertGreater(block["ml"], sum(s["ml"] for s in saved["shots"]) + 5)
        self.assertAlmostEqual(block["ml"], app.tank.used_ml, delta=1)

    def _flow_server(self):
        """A server that has counted 200 ml, on a meter now at 205 ml."""
        meter = mock.Mock(spec=WaterFlowAnalogSensor)
        meter.liter = 0.2
        server = StatusServer(
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
            maintenance=Maintenance(limits=ALWAYS),
        )
        reading = dict.fromkeys(("head_bar", "boiler_bar", "flow_mls", "total_ml"))
        reading.update(flow_sensor=None, pressure=[], flow=[], other=[], flow_points=[])

        def collect(sensors, health):
            return {**reading, "tank_ml": health and sensors[0].liter * 1000}

        patcher = mock.patch(
            "baristaos.web.status_server.collect_sensor_readings", collect
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        server.update([meter], True)
        meter.liter = 0.205
        return server, meter

    def _ml(self, server):
        return server.maintenance.snapshot()["descale"]["ml"]

    def test_a_suspect_shot_closing_on_a_failed_read_leaves_no_water(self):
        server, meter = self._flow_server()
        server.update([meter], None)
        # As the tick that closes the pull leaves it.
        server.classifier._meter_total_ml = 205.0
        server.classifier.on_suspect_shot(205.0)
        server.update([meter], True)
        self.assertEqual(self._ml(server), 0.0)

    def test_a_tick_waiting_on_a_refill_reads_the_meter_after_it(self):
        server, meter = self._flow_server()
        lock = server._feed_lock

        class RefillFirst:
            def __enter__(self):
                lock.acquire()
                server.classifier.on_suspect_shot(205.0)

            def __exit__(self, *exc):
                lock.release()

        meter.liter = 0.2
        advance = server.maintenance.discount_at_total

        def pour(ml, _total):
            meter.liter = 0.205
            advance(ml, 205.0)

        server.maintenance.discount_at_total = pour
        server._feed_lock = RefillFirst()
        server.update([meter], True)
        self.assertEqual(self._ml(server), 0.0)

    def test_a_refill_during_the_last_reading_waits_for_it(self):
        server, _ = self._flow_server()
        app = BaristaOS(analog_devices=[], digital_sensors=[], web_server=server)
        threads = []

        def refill():
            with server._feed_lock:
                server.maintenance.discount_at_total(205.0, 205.0)

        def collect(sensors, health):
            # Read before the refill, and fed to the counters after it.
            read = {"tank_ml": 200.0}
            threads.append(threading.Thread(target=refill))
            threads[0].start()
            threads[0].join(0.2)
            return read

        with mock.patch("baristaos.app.collect_sensor_readings", collect):
            app._feed_tank_final()
        threads[0].join(5)
        self.assertEqual(self._ml(server), 0.0)

    def test_a_shot_a_refill_is_closing_is_counted_before_shutdown_ends(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "care.json")
            server = StatusServer(
                tank=WaterTank(state_path=None),
                shot_history=ShotHistory(state_path=None),
                maintenance=Maintenance(path, ALWAYS),
            )
            app = BaristaOS(analog_devices=[], digital_sensors=[], web_server=server)
            entered, release = threading.Event(), threading.Event()

            def slow_close():
                # The shot is saved; its callback has not run yet.
                entered.set()
                release.wait(10)
                server.classifier.on_shot_closed(True)

            def refill():
                with server._feed_lock:
                    slow_close()

            thread = threading.Thread(target=refill, daemon=True)

            def last_reading():
                thread.start()
                entered.wait(5)

            app._feed_tank_final = last_reading
            timer = threading.Timer(0.3, release.set)
            timer.start()
            app.shutdown()
            release.set()
            thread.join(5)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["descale"]["shots"], 1)

    def _headless(self, **kwargs):
        return BaristaOS(analog_devices=[], digital_sensors=[], **kwargs)

    def test_headless_counts_and_saves_too(self):
        history = ShotHistory(state_path=None)
        classifier = MachineStateClassifier(shot_history=history)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "care.json")
            app = self._headless(
                shot_history=history,
                classifier=classifier,
                maintenance=Maintenance(path),
            )
            classifier.on_shot_closed(False)
            classifier.on_shot_closed(True)
            app.maintenance.update(80.0)
            classifier.on_suspect_shot(30.0)
            app.shutdown()
            with open(path, encoding="utf-8") as handle:
                saved = json.load(handle)["descale"]
        self.assertEqual((saved["shots"], saved["ml"]), (1, 50.0))


class TestMainWiring(unittest.TestCase):
    def _run(self, script, **env):
        from baristaos.test.test_main_import import _NO_SENSORS, TestMainImport

        runner = TestMainImport("test_import_with_web_enabled_creates_no_state")
        runner.setUp()
        try:
            return runner._run(_NO_SENSORS + script, **env).stdout
        finally:
            runner.doCleanups()

    def test_main_passes_the_limits_and_the_file(self):
        printed = self._run(
            "\n_, _, _, serve, _ = main.build_from_env(sim=False)\n"
            "care = serve.maintenance\n"
            'print("SHOTS", care.limits["backflush"].shots)\n'
            'print("ML", care.limits["descale"].ml)\n'
            'print("FILE", care.state_path)\n',
            BACKFLUSH_AFTER_SHOTS="often",
            DESCALE_AFTER_LITERS="50",
        )
        self.assertIn("SHOTS 0\n", printed)
        self.assertIn("ML 50000.0\n", printed)
        self.assertIn("/.baristaos/water_tank_maintenance.json\n", printed)
        self.assertEqual(printed.count("WARNING: BACKFLUSH_AFTER_SHOTS="), 1)

    def test_no_other_store_may_use_the_file(self):
        script = (
            "\ntry:\n"
            "    main.build_web_server()\n"
            "except ValueError as error:\n"
            '    print("REFUSED", error)\n'
        )
        path = "~/.baristaos/water_tank_maintenance.json"
        for env in (
            {"VISUALIZER_STATE": path},
            {"MQTT_STATE": path},
            {"SCALE_STATE": path},
            {"BEAN_BAGS_STATE": path},
            {"BEAN_BAGS_STATE": path, "STORAGE_BACKEND": "json"},
            {"SHOT_HISTORY_STATE": path, "STORAGE_BACKEND": "json"},
            {"MACHINE_PROFILE_STATE": path},
        ):
            with self.subTest(env=env):
                self.assertIn("REFUSED", self._run(script, **env))
            if "VISUALIZER_STATE" in env:
                continue  # Only the dashboard opens that one.
            with self.subTest(env=env, dashboard="off"):
                off = script.replace(
                    "build_web_server()", "_check_dashboard_off_files(False)"
                )
                self.assertIn("REFUSED", self._run(off, **env))

    def _refused_beside(self, first, second):
        """Open a dashboard on ``first``, then check ``second`` both ways."""
        printed = self._run(
            "\nimport os\n"
            f"os.environ.update({first!r})\n"
            "main.build_web_server()\n"
            f"os.environ.update({second!r})\n"
            "for check in (main.build_web_server, "
            "lambda: main._check_dashboard_off_files(False)):\n"
            "    try:\n"
            "        check()\n"
            '        print("OPENED")\n'
            "    except ValueError as error:\n"
            '        print("REFUSED", error)\n',
        )
        return printed.count("REFUSED"), printed

    def test_no_open_dashboard_may_share_the_file(self):
        base = "~/.baristaos/"
        second = {
            "MACHINE_PROFILE_STATE": base + "b_profile.json",
            "WATER_TANK_STATE": base + "b_tank.json",
            "SHOT_HISTORY_STATE": base + "b_shots.json",
            "REFERENCE_SHOTS_STATE": base + "b_refs.json",
            "BEAN_BAGS_STATE": base + "b_beans.json",
        }
        count, printed = self._refused_beside({}, second)
        self.assertEqual(count, 0, printed)
        taken = base + "b_tank_maintenance.json"
        for name in ("SHOT_HISTORY_STATE", "MACHINE_PROFILE_STATE", "BEAN_BAGS_STATE"):
            with self.subTest(theirs=name):
                count, printed = self._refused_beside({name: taken}, second)
                self.assertEqual(count, 2, printed)
        ours = base + "water_tank_maintenance.json"
        for name in ("SHOT_HISTORY_STATE", "MACHINE_PROFILE_STATE"):
            with self.subTest(ours=name):
                count, printed = self._refused_beside({}, {**second, name: ours})
                self.assertEqual(count, 2, printed)

    def test_a_calibration_file_of_an_earlier_build_is_not_taken(self):
        import main

        with tempfile.TemporaryDirectory() as folder:
            tank = os.path.join(folder, "tank.json")
            claims = main._state_names(maintenance_path(tank))
            with (
                mock.patch.dict(os.environ, {"WATER_TANK_STATE": tank}),
                mock.patch.object(main, "_calibration_names", set(claims)),
            ):
                with self.assertRaisesRegex(ValueError, "calibration file"):
                    main._check_maintenance_file(False)

    def test_calibration_may_not_take_an_open_dashboards_file(self):
        printed = self._run(
            "\nimport os\n"
            "path = main.build_web_server().maintenance.state_path\n"
            'os.environ["FLOW_CALIBRATION_PATH"] = path\n'
            "try:\n"
            "    main._claim_calibration_files()\n"
            "except ValueError as error:\n"
            '    print("REFUSED", error)\n'
        )
        self.assertIn("the maintenance file of an open dashboard", printed)

    def test_the_tank_file_may_not_link_to_it(self):
        import main

        with tempfile.TemporaryDirectory() as folder:
            tank = os.path.join(folder, "tank.json")
            with mock.patch.dict(os.environ, {"WATER_TANK_STATE": tank}):
                main._check_maintenance_file(False)
                os.symlink(maintenance_path(tank), tank)
                with self.assertRaisesRegex(ValueError, "WATER_TANK_STATE"):
                    main._check_maintenance_file(False)

    def test_the_files_stay_claimed_until_maintenance_is_closed(self):
        printed = self._run(
            "\nserver = main.build_web_server()\n"
            "server.shot_history.close()\n"
            "server.tank.close()\n"
            # The middle of a shutdown: Done still works here.
            "try:\n"
            "    main.build_web_server()\n"
            "except ValueError as error:\n"
            '    print("REFUSED", error)\n'
            "server.maintenance.close()\n"
            'print("NEW", main.build_web_server() is not server)\n'
        )
        self.assertRegex(printed, "REFUSED .* still has the maintenance file .* open")
        self.assertIn("NEW True", printed)

    def test_a_write_that_outlived_the_shutdown_keeps_the_files(self):
        import main

        server = mock.Mock()
        server.tank.closed = True
        server.tank.writing = False
        server.maintenance.released = False
        self.assertFalse(main._web_server_is_released(server))
        server.maintenance.released = True
        self.assertTrue(main._web_server_is_released(server))


if __name__ == "__main__":
    unittest.main()
