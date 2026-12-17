import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from unittest import mock

from baristaos.json_store import atomic_write_text
from baristaos.machine_state import MachineStateClassifier
from baristaos.shot_history import DEFAULT_STATE_PATH, ShotHistory
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer


class FakeClock:
    """Monotonic clock the test advances explicitly."""

    def __init__(self, start=500.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TestShotHistory(unittest.TestCase):
    def history(self, **kwargs):
        kwargs.setdefault("state_path", None)
        kwargs.setdefault("now", lambda: 1_700_000_000.0)
        return ShotHistory(**kwargs)

    def pull_into(self, history, seconds=3.0, ml=20.0, head=9.0, flow=1.4, boiler=1.1):
        history.open()
        steps = int(seconds / 0.25) + 1
        for step in range(steps):
            history.sample(step * 0.25, head, boiler, flow)
        return history.commit(seconds, ml)

    def test_defaults(self):
        self.assertEqual(DEFAULT_STATE_PATH, "~/.baristaos/shot_history.json")
        self.assertEqual(ShotHistory.MAX_SHOTS, 200)

    def test_records_curves_and_peaks(self):
        history = self.history(sample_interval=0.5)
        history.open()
        history.sample(0.0, 2.0, 1.10, 0.2)
        history.sample(0.25, 12.0, 1.40, 3.0)  # between stored points
        history.sample(0.5, 9.0, 1.15, 1.4)
        history.sample(0.75, 8.5, None, 1.2)  # kept as the closing point
        shot = history.commit(2.5, 18.0)

        self.assertEqual(shot["id"], 1)
        self.assertEqual(shot["seconds"], 2.5)
        self.assertEqual(shot["ml"], 18.0)
        self.assertEqual(shot["peak_head_bar"], 12.0)
        self.assertEqual(shot["peak_boiler_bar"], 1.4)
        self.assertEqual(shot["peak_flow_mls"], 3.0)
        self.assertEqual([point["t"] for point in shot["samples"]], [0.0, 0.5, 0.75])
        self.assertIsNone(shot["samples"][-1]["boiler_bar"])
        started = datetime.fromisoformat(shot["started_at"])
        self.assertAlmostEqual(started.timestamp(), 1_700_000_000.0, places=0)
        self.assertFalse(shot["simulated"])

    def test_a_simulator_log_marks_the_shot(self):
        history = ShotHistory(
            state_path=None, simulated=True, now=lambda: 1_700_000_000.0
        )
        history.open()
        history.sample(0.0, 9.0, 1.1, 1.2)
        shot = history.commit(28.0, 36.0)
        self.assertTrue(shot["simulated"])

    def test_samples_before_open_are_ignored(self):
        history = self.history()
        history.sample(0.0, 9.0, 1.0, 1.0)
        self.assertIsNone(history.commit(10.0, 30.0))
        self.assertEqual(history.list_payload()["count"], 0)

    def test_abandon_does_not_keep_the_pull(self):
        history = self.history()
        history.open()
        history.sample(0.0, 9.0, 1.0, 1.0)
        history.abandon()
        self.assertEqual(history.list_payload()["shots"], [])
        # The next real pull still takes the first id.
        shot = self.pull_into(history)
        self.assertEqual(shot["id"], 1)

    def test_cap_keeps_the_newest_and_does_not_reuse_ids(self):
        history = self.history(max_shots=2)
        for index in range(4):
            self.pull_into(history, seconds=3.0 + index, ml=20.0 + index)

        payload = history.list_payload()
        self.assertEqual(payload["count"], 2)
        self.assertEqual([shot["id"] for shot in payload["shots"]], [4, 3])
        self.assertEqual([shot["seconds"] for shot in payload["shots"]], [6.0, 5.0])

        again = self.pull_into(history, seconds=9.0, ml=40.0)
        self.assertEqual(again["id"], 5)
        self.assertIsNone(history.get(3))
        self.assertEqual(history.get(5)["ml"], 40.0)

    def test_list_limit_is_newest_first_and_zero_is_empty(self):
        history = self.history()
        for _ in range(3):
            self.pull_into(history)

        self.assertEqual(
            [shot["id"] for shot in history.list_payload(limit=2)["shots"]], [3, 2]
        )
        self.assertEqual(history.list_payload(limit=0)["shots"], [])
        self.assertEqual(history.list_payload(limit=0)["count"], 3)
        summary = history.status_summary(limit=2)
        self.assertEqual(summary["count"], 3)
        self.assertEqual([shot["id"] for shot in summary["recent"]], [3, 2])
        self.assertNotIn("samples", summary["recent"][0])

    def test_non_finite_totals_drop_the_pull(self):
        history = self.history()
        history.open()
        history.sample(0.0, 9.0, 1.0, 1.0)
        self.assertIsNone(history.commit(float("nan"), 10.0))
        self.assertEqual(history.list_payload()["count"], 0)

    def test_curve_is_bounded_but_keeps_the_last_point_and_the_peak(self):
        history = self.history(sample_interval=1.0, max_samples=2)
        history.open()
        history.sample(0.0, 1.0, 1.0, 0.1)
        history.sample(1.0, 5.0, 1.0, 0.5)
        history.sample(2.0, 11.0, 1.0, 2.0)  # past the cap; peak still counts
        history.sample(3.0, 8.0, 1.0, 0.8)
        shot = history.commit(3.0, 12.0)

        self.assertEqual([point["t"] for point in shot["samples"]], [0.0, 1.0, 3.0])
        self.assertEqual(shot["peak_head_bar"], 11.0)

    def test_state_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "nested", "shots.json")
            history = ShotHistory(state_path=path, now=lambda: 1_700_000_100.0)
            history.open()
            history.sample(0.0, 2.0, 1.1, 0.4)
            history.sample(1.0, 9.2, 1.15, 1.6)
            history.commit(26.0, 36.4)

            with open(path) as file:
                payload = json.load(file)
            self.assertEqual(payload["version"], 1)
            self.assertEqual(payload["next_id"], 2)
            self.assertEqual(payload["shots"][0]["seconds"], 26.0)
            self.assertEqual(len(os.listdir(os.path.dirname(path))), 1)

            restored = ShotHistory(state_path=path)
            shot = restored.get(1)
            self.assertEqual(shot["ml"], 36.4)
            self.assertEqual(shot["samples"][1]["head_bar"], 9.2)
            self.assertEqual(shot["samples"][1]["flow_mls"], 1.6)
            self.assertEqual(shot["peak_head_bar"], 9.2)

            # Ids continue, so a shot saved before the reboot is not reused.
            restored.open()
            restored.sample(0.0, 8.0, 1.0, 1.0)
            self.assertEqual(restored.commit(4.0, 16.0)["id"], 2)

    def test_missing_file_starts_empty_and_does_not_create_one(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "missing.json")
            history = ShotHistory(state_path=path)
            self.assertEqual(history.list_payload()["shots"], [])
            self.assertFalse(os.path.exists(path))

    def test_unreadable_file_starts_empty(self):
        for content in (
            "not json",
            "null",
            "[]",
            "NaN",
            "Infinity",
            '{"shots": "nope"}',
            '{"shots": NaN}',
        ):
            with self.subTest(content=content):
                with tempfile.TemporaryDirectory() as directory:
                    path = os.path.join(directory, "shots.json")
                    with open(path, "w") as file:
                        file.write(content)
                    history = ShotHistory(state_path=path)
                    self.assertEqual(history.list_payload()["count"], 0)
                    self.assertIsNone(history.get(1))
                    self.assertFalse(history.loaded)

    def test_a_log_in_memory_or_on_a_first_start_counts_as_loaded(self):
        self.assertTrue(ShotHistory(state_path=None).loaded)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            first = ShotHistory(state_path=path)
            self.addCleanup(first.close)
            self.assertTrue(first.loaded)
            with open(path, "w") as file:
                file.write('{"version":1,"next_id":1,"shots":[]}\n')
            # A good file loads even with an old quarantined copy beside it.
            with open(path + ".corrupt-1", "w") as file:
                file.write("{not json")
            again = ShotHistory(state_path=path)
            self.addCleanup(again.close)
            self.assertTrue(again.loaded)

    def test_a_history_that_failed_to_load_says_so_on_every_start(self):
        # Which of the file and its .bak were on disk and unreadable.
        for broken in (("",), (".bak",), ("", ".bak")):
            with self.subTest(broken=broken):
                with tempfile.TemporaryDirectory() as directory:
                    path = os.path.join(directory, "shots.json")
                    for suffix in broken:
                        with open(path + suffix, "w") as file:
                            file.write("{not json")
                    with mock.patch("builtins.print"):
                        first = ShotHistory(state_path=path)
                    first.close()
                    self.assertFalse(first.loaded)
                    kept = sorted(
                        name for name in os.listdir(directory) if ".corrupt-" in name
                    )
                    self.assertEqual(len(kept), len(broken))
                    # Both names are gone now. The quarantined copies say why.
                    self.assertFalse(os.path.exists(path))
                    self.assertFalse(os.path.exists(path + ".bak"))
                    with mock.patch("builtins.print"):
                        restarted = ShotHistory(state_path=path)
                    restarted.close()
                    self.assertFalse(restarted.loaded)
                    self.assertEqual(restarted.list_payload()["count"], 0)
                    self.assertEqual(
                        sorted(
                            name
                            for name in os.listdir(directory)
                            if ".corrupt-" in name
                        ),
                        kept,
                    )
                    for name in kept:
                        with open(os.path.join(directory, name)) as file:
                            self.assertEqual(file.read(), "{not json")

    def test_a_log_restored_from_its_backup_did_not_fully_load(self):
        # The .bak is one save behind the file that could not be read, so a
        # shot missing from it may only be missing.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            history = ShotHistory(state_path=path)
            for _ in range(2):
                history.open()
                history.sample(0.0, 9.0, 1.2, 1.5)
                history.commit(28.0, 36.0)
            history.close()
            with open(path, "w") as file:
                file.write("{not json")
            with mock.patch("builtins.print"):
                restored = ShotHistory(state_path=path)
            restored.close()
            self.assertEqual(restored.list_payload()["count"], 1)
            self.assertFalse(restored.loaded)
            with mock.patch("builtins.print"):
                restarted = ShotHistory(state_path=path)
            restarted.close()
            self.assertEqual(restarted.list_payload()["count"], 1)
            self.assertFalse(restarted.loaded)

    def test_a_history_that_cannot_be_checked_did_not_load(self):
        # A folder without search permission hides the file from exists();
        # a folder without read permission hides any quarantined copy.
        denied = PermissionError(13, "Permission denied")
        real_stat = os.stat
        for blocked in ("stat", "listdir"):
            with self.subTest(blocked=blocked):
                with tempfile.TemporaryDirectory() as directory:
                    path = os.path.join(directory, "shots.json")

                    def stat(target, *args, **kwargs):
                        if str(target).startswith(path):
                            raise denied
                        return real_stat(target, *args, **kwargs)

                    patch = (
                        mock.patch("baristaos.json_store.os.stat", side_effect=stat)
                        if blocked == "stat"
                        else mock.patch(
                            "baristaos.json_store.os.listdir", side_effect=denied
                        )
                    )
                    with patch, mock.patch("builtins.print"):
                        history = ShotHistory(state_path=path)
                    history.close()
                    self.assertFalse(history.loaded)

    def test_a_first_start_without_the_state_folder_counts_as_loaded(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "not-yet", "shots.json")
            history = ShotHistory(state_path=path)
            history.close()
            self.assertTrue(history.loaded)

    def test_new_shots_can_be_told_to_start_above_an_id(self):
        history = ShotHistory(state_path=None)
        history.start_ids_after(79)
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        self.assertEqual(history.commit(28.0, 36.0)["id"], 80)
        # A lower floor never moves the ids back.
        history.start_ids_after(3)
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        self.assertEqual(history.commit(28.0, 36.0)["id"], 81)

    def test_a_file_that_cannot_be_kept_aside_did_not_load(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            with open(path, "w") as file:
                file.write("{not json")
            with mock.patch(
                "baristaos.json_store.os.replace", side_effect=OSError("read-only")
            ), mock.patch("builtins.print"):
                history = ShotHistory(state_path=path)
            history.close()
            self.assertFalse(history.loaded)
            with open(path) as file:
                self.assertEqual(file.read(), "{not json")

    def test_a_bad_shot_is_skipped_and_a_good_one_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            payload = {
                "version": 1,
                "next_id": 8,
                "shots": [
                    {
                        "id": 2,
                        "started_at": "2026-10-25T08:00:00+00:00",
                        "seconds": 27.0,
                        "ml": 36.0,
                        "samples": [
                            {
                                "t": 0,
                                "head_bar": 9.1,
                                "boiler_bar": 1.2,
                                "flow_mls": 1.4,
                            },
                            "nope",
                            {"t": float("nan"), "head_bar": 1},
                        ],
                    },
                    {"id": 3, "seconds": float("nan"), "ml": 10},
                    {"id": True, "started_at": "x", "seconds": 5, "ml": 5},
                    {"id": 2, "started_at": "duplicate", "seconds": 1, "ml": 1},
                ],
            }
            with open(path, "w") as file:
                json.dump(payload, file, allow_nan=True)

            history = ShotHistory(state_path=path, max_shots=10)
            self.assertEqual(
                [shot["id"] for shot in history.list_payload()["shots"]], [2]
            )
            shot = history.get(2)
            self.assertEqual(len(shot["samples"]), 1)
            self.assertEqual(shot["peak_head_bar"], 9.1)
            # next_id in the file is honoured, so the skipped id is not reused.
            history.open()
            history.sample(0.0, 8.0, None, 1.0)
            self.assertEqual(history.commit(4.0, 12.0)["id"], 8)

    def test_load_trims_to_the_configured_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            wide = ShotHistory(
                state_path=path, max_shots=5, now=lambda: 1_700_000_000.0
            )
            for _ in range(5):
                self.pull_into(wide)
            trimmed = ShotHistory(state_path=path, max_shots=2)
            self.assertEqual(
                [shot["id"] for shot in trimmed.list_payload()["shots"]], [5, 4]
            )

    def test_unchanged_log_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            history = ShotHistory(state_path=path, now=lambda: 1_700_000_000.0)
            self.pull_into(history)
            os.utime(path, (0, 0))

            history.open()
            history.sample(1.0, 9.0, 1.0, 1.0)
            history.abandon()
            history.list_payload()
            history.get(1)

            self.assertEqual(os.stat(path).st_mtime_ns, 0)
            self.assertEqual(os.listdir(directory), ["shots.json"])

    def test_an_older_snapshot_never_replaces_a_newer_one(self):
        # A shot closes on the render loop while a dose is saved from the
        # dashboard. Each builds a snapshot of the log; the shot's is older,
        # so it must reach the writer first, or the file loses the dose.
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            history = ShotHistory(state_path=path, now=lambda: 1_700_000_000.0)
            try:
                first = self.pull_into(history)
                history.open()
                history.sample(0.0, 9.0, 1.2, 1.4)
                history.sample(2.0, 9.0, 1.2, 1.4)
                queue = history._enqueue
                saved_dose = threading.Event()

                def save_dose():
                    history.update(first["id"], {"dose": 18.0})
                    saved_dose.set()

                editor = threading.Thread(target=save_dose)

                def enqueue(payload):
                    # The shot's snapshot is built: let the dose save try to
                    # run before it is queued.
                    if not editor.is_alive() and not saved_dose.is_set():
                        editor.start()
                        saved_dose.wait(0.3)
                    return queue(payload)

                history._enqueue = enqueue
                second = history.commit(2.0, 15.0)
                editor.join(5)
                self.assertTrue(saved_dose.is_set())
                history.flush()
                with open(path, encoding="utf-8") as handle:
                    shots = json.load(handle)["shots"]
                self.assertEqual(
                    [(shot["id"], shot.get("dose")) for shot in shots],
                    [(first["id"], 18.0), (second["id"], None)],
                )
            finally:
                history.close()

    def test_in_progress_pull_is_not_on_disk(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            history = ShotHistory(state_path=path, now=lambda: 1_700_000_000.0)
            history.open()
            history.sample(0.0, 9.0, 1.2, 1.4)
            history.sample(1.0, 9.1, 1.2, 1.5)
            self.assertFalse(os.path.exists(path))


class TestClassifierRecording(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        patcher = mock.patch("baristaos.machine_state.monotonic", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.classifier = MachineStateClassifier(shot_history=self.history)

    def settle(self, head, boiler, flow=0.0, total_ml=0.0, seconds=3.0, step=0.5):
        for _ in range(int(seconds / step)):
            self.classifier.update(head, boiler, flow, total_ml)
            self.clock.advance(step)
        return self.classifier.update(head, boiler, flow, total_ml)

    def pull(self, seconds, rate_mls=1.4, head=9.0, boiler=1.2):
        self.settle(0.0, boiler)
        total = 0.0
        for _ in range(seconds):
            total += rate_mls
            self.clock.advance(1.0)
            self.classifier.update(head, boiler, flow_mls=rate_mls, total_ml=total)
        self.settle(0.0, boiler, total_ml=total)
        return total

    def test_a_qualifying_pull_records_time_volume_and_curves(self):
        self.pull(27)

        shot = self.history.get(1)
        self.assertIsNotNone(shot)
        self.assertAlmostEqual(shot["seconds"], 25.0, places=1)
        self.assertAlmostEqual(shot["ml"], 35.0, places=1)
        self.assertEqual(shot["peak_head_bar"], 9.0)
        self.assertEqual(shot["peak_boiler_bar"], 1.2)
        self.assertEqual(shot["peak_flow_mls"], 1.4)
        self.assertEqual(shot["samples"][0]["t"], 0.0)
        self.assertGreaterEqual(shot["samples"][-1]["t"], 25.0)
        self.assertTrue(all(point["head_bar"] == 9.0 for point in shot["samples"]))
        self.assertTrue(all(point["flow_mls"] == 1.4 for point in shot["samples"]))
        self.assertAlmostEqual(
            datetime.fromisoformat(shot["started_at"]).timestamp(),
            1_700_000_000.0,
            places=0,
        )

        # The duration strip the dashboard already draws stays a short
        # in-memory list of seconds and volume, newest last.
        snapshot = self.classifier.snapshot()
        self.assertEqual(snapshot["last_shot"], snapshot["history"][-1])
        self.assertEqual(set(snapshot["last_shot"]), {"seconds", "ml"})
        self.assertAlmostEqual(snapshot["last_shot"]["seconds"], 25.0, places=1)
        self.assertEqual(snapshot["today"]["shots"], 1)

    def test_short_blip_is_not_recorded(self):
        self.settle(0.0, 1.2)
        self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=1.0)
        self.clock.advance(0.5)
        self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=2.0)
        self.settle(0.0, 1.2, total_ml=2.0)

        self.assertIsNone(self.classifier.snapshot()["last_shot"])
        self.assertEqual(self.history.list_payload()["count"], 0)

    def test_pause_stays_in_the_curve_and_out_of_the_duration(self):
        self.settle(0.0, 1.2)
        total = 0.0
        for _ in range(4):
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)
        for _ in range(3):
            self.clock.advance(1.0)
            self.classifier.update(8.0, 1.2, flow_mls=0.0, total_ml=total)
        for _ in range(4):
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, 1.2, flow_mls=1.4, total_ml=total)
        self.settle(0.0, 1.2, total_ml=total)

        shot = self.history.get(1)
        # The pause is one shot. Zero flow is not brewing, so those samples
        # stay out of both the duration and the curve.
        self.assertAlmostEqual(shot["seconds"], 5.0, places=1)
        self.assertTrue(all(point["flow_mls"] > 0.0 for point in shot["samples"]))
        self.assertGreater(shot["samples"][-1]["t"], shot["seconds"])

    def test_no_boiler_leaves_the_boiler_curve_empty(self):
        self.settle(0.0, 1.2)
        total = 0.0
        for _ in range(8):
            total += 1.4
            self.clock.advance(1.0)
            self.classifier.update(9.0, None, flow_mls=1.4, total_ml=total)
        self.settle(0.0, 1.2, total_ml=total)

        shot = self.history.get(1)
        self.assertIsNone(shot["peak_boiler_bar"])
        self.assertTrue(all(point["boiler_bar"] is None for point in shot["samples"]))
        self.assertGreater(shot["ml"], 0)


class TestShotHistoryApi(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "shots.json")
        self.history = ShotHistory(state_path=self.path, now=lambda: 1_700_000_000.0)
        self.server = StatusServer(
            port=8098,
            tank=WaterTank(state_path=None),
            shot_history=self.history,
        )
        self.client = self.server.app.test_client()

    def record(self, seconds, ml, head=9.0, flow=1.5, boiler=1.2):
        self.history.open()
        self.history.sample(0.0, head, boiler, flow)
        self.history.sample(seconds, head, boiler, flow * 0.5)
        return self.history.commit(seconds, ml)

    def test_list_and_detail_round_trip(self):
        first = self.record(26.0, 36.4)
        second = self.record(24.0, 32.0, head=8.5)

        listing = self.client.get("/api/shots")
        self.assertEqual(listing.status_code, 200)
        body = listing.get_json()
        self.assertEqual(body["count"], 2)
        self.assertEqual(
            [shot["id"] for shot in body["shots"]], [second["id"], first["id"]]
        )
        self.assertNotIn("samples", body["shots"][0])
        self.assertEqual(body["shots"][0]["seconds"], 24.0)
        self.assertEqual(body["shots"][0]["ml"], 32.0)

        detail = self.client.get(f"/api/shots/{second['id']}")
        self.assertEqual(detail.status_code, 200)
        shot = detail.get_json()
        self.assertEqual(shot["samples"][0]["head_bar"], 8.5)
        self.assertEqual(shot["samples"][0]["flow_mls"], 1.5)
        self.assertEqual(shot["samples"][0]["boiler_bar"], 1.2)
        self.assertIn("started_at", shot)

        limited = self.client.get("/api/shots?limit=1")
        self.assertEqual(
            [shot["id"] for shot in limited.get_json()["shots"]], [second["id"]]
        )
        self.assertEqual(limited.get_json()["count"], 2)

    def test_unknown_shot_and_bad_limit(self):
        missing = self.client.get("/api/shots/9")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.get_json()["error"], "shot not found")
        self.assertEqual(self.client.get("/api/shots?limit=no").status_code, 400)
        self.assertEqual(self.client.get("/api/shots?limit=-1").status_code, 400)
        self.assertEqual(self.client.get("/api/shots/nope").status_code, 404)

    def test_status_carries_a_summary_without_curves(self):
        self.record(26.0, 36.4)
        payload = self.client.get("/api/status").get_json()
        recent = payload["shots"]["recent"]
        self.assertEqual(payload["shots"]["count"], 1)
        self.assertEqual(recent[0]["ml"], 36.4)
        self.assertNotIn("samples", recent[0])

    def test_history_is_served_after_a_restart_without_sampling(self):
        self.record(26.0, 36.4, head=9.1, flow=1.8)
        # A new process: the file is the only input. No sensor update runs.
        restored = ShotHistory(state_path=self.path)
        server = StatusServer(
            port=8097,
            tank=WaterTank(state_path=None),
            shot_history=restored,
        )
        client = server.app.test_client()
        listing = client.get("/api/shots").get_json()
        self.assertEqual(listing["count"], 1)
        self.assertEqual(listing["shots"][0]["seconds"], 26.0)
        detail = client.get("/api/shots/1").get_json()
        self.assertEqual(detail["ml"], 36.4)
        self.assertEqual(detail["samples"][0]["head_bar"], 9.1)
        self.assertEqual(detail["samples"][0]["flow_mls"], 1.8)

    def test_current_is_empty_when_no_shot_is_running(self):
        body = self.client.get("/api/shots/current").get_json()
        self.assertEqual(body, {"active": False, "started_at": None, "samples": []})
        # A finished shot is not the running one.
        self.record(26.0, 36.4)
        done = self.client.get("/api/shots/current").get_json()
        self.assertEqual(done["active"], False)
        self.assertEqual(done["samples"], [])

    def test_current_returns_samples_while_a_shot_is_running(self):
        before = set(self.client.get("/api/status").get_json())
        self.history.open()
        self.history.sample(0.0, 9.0, 1.2, 2.0)
        self.history.sample(0.25, 9.1, 1.21, 2.1)
        body = self.client.get("/api/shots/current").get_json()
        self.assertEqual(body["active"], True)
        self.assertIsInstance(body["started_at"], str)
        self.assertNotEqual(body["started_at"], "")
        self.assertEqual(
            body["samples"],
            [
                {"t": 0.0, "head_bar": 9.0, "boiler_bar": 1.2, "flow_mls": 2.0},
                {"t": 0.25, "head_bar": 9.1, "boiler_bar": 1.21, "flow_mls": 2.1},
            ],
        )
        # The one-second status poll stays a summary. Curves stay off it.
        status = self.client.get("/api/status").get_json()
        self.assertEqual(set(status), before)
        self.assertNotIn("samples", status["shots"])
        self.assertIsNone(status["machine"]["shot"])

    def test_current_after_returns_only_newer_samples(self):
        self.history.open()
        self.history.sample(0.0, 9.0, 1.2, 2.0)
        self.history.sample(0.25, 9.1, 1.2, 2.1)
        self.history.sample(0.5, 9.2, 1.2, 2.2)
        tail = self.client.get("/api/shots/current?after=0.25").get_json()
        self.assertEqual(tail["active"], True)
        self.assertEqual([point["t"] for point in tail["samples"]], [0.5])
        self.assertEqual(tail["samples"][0]["head_bar"], 9.2)
        caught_up = self.client.get("/api/shots/current?after=0.5").get_json()
        self.assertEqual(caught_up["active"], True)
        self.assertEqual(caught_up["samples"], [])
        self.assertEqual(
            self.client.get("/api/shots/current?after=no").status_code, 400
        )
        self.assertEqual(
            self.client.get("/api/shots/current?after=no").get_json()["error"],
            "invalid after",
        )
        self.assertEqual(
            self.client.get("/api/shots/current?after=inf").status_code, 400
        )

    def test_current_stops_at_the_480_sample_cap(self):
        self.history.open()
        for index in range(500):
            self.history.sample(index * 0.25, 9.0, 1.2, 2.0)
        body = self.client.get("/api/shots/current").get_json()
        self.assertEqual(body["active"], True)
        self.assertEqual(len(body["samples"]), 480)
        self.assertEqual(body["samples"][0]["t"], 0.0)
        self.assertEqual(body["samples"][-1]["t"], 119.75)
        self.assertLess(body["samples"][-1]["t"], 499 * 0.25)

    def test_corrupt_file_does_not_break_the_server(self):
        path = os.path.join(self.directory.name, "broken.json")
        with open(path, "w") as file:
            file.write("{not json")
        history = ShotHistory(state_path=path)
        server = StatusServer(
            port=8096,
            tank=WaterTank(state_path=None),
            shot_history=history,
        )
        body = server.app.test_client().get("/api/shots").get_json()
        self.assertEqual(body, {"count": 0, "shots": []})


class TestDemoShotLog(unittest.TestCase):
    def test_five_shots_include_one_from_yesterday(self):
        from baristaos.sim.seed_shots import write_demo_log

        now = datetime(2026, 11, 1, 12, 0, tzinfo=datetime.now().astimezone().tzinfo)
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "shots.json")
            write_demo_log(path, now=now)
            history = ShotHistory(state_path=path, now=lambda: now.timestamp())
            payload = history.list_payload()
        self.assertEqual(payload["count"], 5)
        days = [
            datetime.fromisoformat(shot["started_at"]).astimezone().date()
            for shot in payload["shots"]
        ]
        self.assertIn((now - timedelta(days=1)).date(), days)
        # The four tiles are the newest four, so yesterday is still on screen.
        self.assertEqual(
            datetime.fromisoformat(payload["shots"][3]["started_at"])
            .astimezone()
            .date(),
            (now - timedelta(days=1)).date(),
        )


class TestShotNotes(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "shots.json")
        self.history = ShotHistory(state_path=self.path, now=lambda: 1_700_000_000.0)
        self.server = StatusServer(
            port=8096,
            tank=WaterTank(state_path=None),
            shot_history=self.history,
        )
        self.client = self.server.app.test_client()

    def record(self, seconds=26.0, ml=36.0):
        self.history.open()
        self.history.sample(0.0, 9.0, 1.2, 1.5)
        self.history.sample(seconds, 9.0, 1.2, 1.4)
        return self.history.commit(seconds, ml)

    def post(self, shot_id, body, header=True):
        headers = {"X-Espresso-Dashboard": "1"} if header else {}
        return self.client.post(
            "/api/shots/%s" % shot_id,
            json=body,
            headers=headers,
        )

    def test_an_old_file_loads_without_the_new_keys(self):
        path = os.path.join(self.directory.name, "old.json")
        raw = {
            "version": 1,
            "next_id": 2,
            "shots": [
                {
                    "id": 1,
                    "started_at": "2026-11-16T08:42:00+00:00",
                    "seconds": 28.0,
                    "ml": 36.0,
                    "samples": [
                        {"t": 0, "head_bar": 9, "boiler_bar": 1.2, "flow_mls": 1}
                    ],
                }
            ],
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(raw, handle)
        before = open(path, encoding="utf-8").read()
        restored = ShotHistory(state_path=path)
        shot = restored.get(1)
        self.assertEqual(shot["seconds"], 28.0)
        for key in ("dose", "bean", "grind", "note", "rating"):
            self.assertNotIn(key, shot)
        self.assertNotIn("last_dose", restored.list_payload())
        self.assertNotIn("last_bean", restored.list_payload())
        self.assertEqual(open(path, encoding="utf-8").read(), before)

    def test_round_trip_leaves_blank_notes_out_of_the_file(self):
        shot = self.record()
        saved = self.post(
            shot["id"],
            {
                "dose": 18,
                "bean": "Kenya",
                "grind": "fine",
                "note": "sweet",
                "rating": 4,
            },
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.get_json()["dose"], 18)
        self.assertEqual(saved.get_json()["bean"], "Kenya")
        self.assertEqual(saved.get_json()["rating"], 4)
        cleared = self.post(shot["id"], {"grind": "  ", "note": None})
        self.assertEqual(cleared.status_code, 200)
        self.assertNotIn("grind", cleared.get_json())
        self.assertNotIn("note", cleared.get_json())
        self.assertEqual(cleared.get_json()["bean"], "Kenya")
        with open(self.path, encoding="utf-8") as handle:
            stored = json.load(handle)
        disk_shot = stored["shots"][0]
        self.assertNotIn("grind", disk_shot)
        self.assertNotIn("note", disk_shot)
        self.assertTrue(all(value not in (None, "") for value in disk_shot.values()))
        again = ShotHistory(state_path=self.path)
        loaded = again.get(shot["id"])
        self.assertEqual(loaded["dose"], 18)
        self.assertEqual(loaded["bean"], "Kenya")
        self.assertEqual(loaded["rating"], 4)
        self.assertNotIn("note", loaded)
        self.assertEqual(again.list_payload()["last_dose"], 18)
        self.assertEqual(again.list_payload()["last_bean"], "Kenya")

    def test_notes_are_validated(self):
        shot = self.record()
        self.assertEqual(
            self.post(shot["id"], {"dose": 18}, header=False).status_code, 403
        )
        for body in (
            {"dose": 0},
            {"dose": -1},
            {"dose": True},
            {"dose": "18"},
            {"rating": 6},
            {"rating": 0},
            {"rating": True},
            {"bean": "x" * 41},
            {"note": "n" * 201},
            {"grind": 3},
            {"pull": "no"},
        ):
            self.assertEqual(self.post(shot["id"], body).status_code, 400, body)
        broken = self.client.post(
            "/api/shots/%s" % shot["id"],
            data="nope",
            headers={
                "X-Espresso-Dashboard": "1",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(broken.status_code, 400)
        ok = self.post(shot["id"], {"dose": 18.5, "rating": 5})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["dose"], 18.5)
        self.assertEqual(ok.get_json()["rating"], 5)
        self.assertEqual(self.post(99, {"dose": 18}).status_code, 404)

    def test_the_last_dose_and_bean_are_remembered(self):
        first = self.record()
        self.post(first["id"], {"dose": 18, "bean": "Kenya"})
        second = self.record(seconds=25, ml=32)
        listing = self.client.get("/api/shots").get_json()
        self.assertEqual(listing["last_dose"], 18)
        self.assertEqual(listing["last_bean"], "Kenya")
        newest = next(item for item in listing["shots"] if item["id"] == second["id"])
        self.assertNotIn("dose", newest)
        self.assertNotIn("bean", newest)
        self.post(first["id"], {"dose": None, "bean": ""})
        listing = self.client.get("/api/shots").get_json()
        self.assertEqual(listing["last_dose"], 18)
        self.assertEqual(listing["last_bean"], "Kenya")
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["shots"]["last_dose"], 18)
        self.assertEqual(status["shots"]["last_bean"], "Kenya")
        self.assertNotIn("dose", self.history.get(first["id"]))
        self.assertNotIn("dose", self.history.get(second["id"]))


class TestSavedBeforeSharing(unittest.TestCase):
    """wait_until_saved: a shot leaves the Pi only once it is in the file."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "shots.json")
        self.real_write = atomic_write_text
        self.gate = threading.Event()
        self.gate.set()
        self.failing = False
        patcher = mock.patch(
            "baristaos.shot_history.atomic_write_text", side_effect=self.write
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path, text):
        self.assertTrue(self.gate.wait(10), "the writer was never let go")
        if self.failing:
            raise OSError("No space left on device")
        self.real_write(path, text)

    def history(self, **kwargs):
        history = ShotHistory(
            state_path=self.path, now=lambda: 1_700_000_000.0, **kwargs
        )
        self.addCleanup(self.close, history)
        return history

    def close(self, history):
        self.gate.set()
        history.close()

    def pull(self, history, wait=False):
        history.open()
        for step in range(9):
            history.sample(step * 0.25, 9.0, 1.1, 1.4)
        return history.commit(2.0, 20.0, wait=wait)

    def test_a_shot_still_being_written_waits_and_is_then_saved(self):
        history = self.history()
        self.gate.clear()
        shot = self.pull(history)
        self.assertEqual(history.wait_until_saved(shot["id"], 0.05), "pending")
        answers = []
        waiter = threading.Thread(
            target=lambda: answers.append(history.wait_until_saved(shot["id"], 10))
        )
        waiter.start()
        # Waiting holds only the writer's condition: the render loop and
        # every other reader can still take the log's lock.
        self.assertTrue(history._lock.acquire(timeout=1))
        history._lock.release()
        self.assertEqual(len(history.list_payload()["shots"]), 1)
        self.gate.set()
        waiter.join(10)
        self.assertEqual(answers, ["saved"])
        with open(self.path, encoding="utf-8") as handle:
            on_disk = json.load(handle)
        self.assertEqual([item["id"] for item in on_disk["shots"]], [shot["id"]])

    def test_a_failed_write_is_failed_until_a_later_write_holds_the_shot(self):
        history = self.history()
        self.failing = True
        with mock.patch("builtins.print"):
            first = self.pull(history, wait=True)
        self.assertEqual(history.wait_until_saved(first["id"], 0.05), "failed")
        self.assertFalse(os.path.exists(self.path))
        # The next write holds the whole log, so the first shot with it.
        self.failing = False
        second = self.pull(history, wait=True)
        self.assertEqual(history.wait_until_saved(first["id"], 0.05), "saved")
        self.assertEqual(history.wait_until_saved(second["id"], 0.05), "saved")

    def test_a_failed_write_with_another_on_its_way_still_waits(self):
        history = self.history()
        self.failing = True
        with mock.patch("builtins.print"):
            first = self.pull(history, wait=True)
        self.failing = False
        self.gate.clear()
        second = self.pull(history)
        self.assertEqual(history.wait_until_saved(first["id"], 0.05), "pending")
        self.gate.set()
        self.assertEqual(history.wait_until_saved(first["id"], 10), "saved")
        self.assertEqual(history.wait_until_saved(second["id"], 10), "saved")

    def test_a_shot_read_from_the_file_is_saved(self):
        history = self.history()
        shot = self.pull(history, wait=True)
        history.close()
        again = self.history()
        self.assertEqual(again.get(shot["id"])["started_at"], shot["started_at"])
        self.gate.clear()
        self.assertEqual(again.wait_until_saved(shot["id"], 0), "saved")

    def test_with_no_file_there_is_nothing_to_wait_for(self):
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        shot = self.pull(history)
        self.assertEqual(history.wait_until_saved(shot["id"], 0), "saved")

    def test_shots_that_fall_off_the_log_are_forgotten(self):
        history = self.history(max_shots=2)
        shots = [self.pull(history, wait=True) for _ in range(4)]
        self.assertEqual(sorted(history._queued_in), [shots[2]["id"], shots[3]["id"]])


if __name__ == "__main__":
    unittest.main()
