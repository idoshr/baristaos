"""Reference shots: one per bean, a default, kept outside the shot records."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from baristaos.json_store import atomic_write_json
from baristaos.reference_shots import (
    DEFAULT_STATE_PATH,
    RETRY_SECONDS,
    ReferenceSaveError,
    ReferenceShots,
    bean_key,
    saved_shot_ids,
)
from baristaos.shot_history import ShotHistory
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
HEADER = {"X-Espresso-Dashboard": "1"}


def _fixture(number):
    return json.loads((FIXTURES / f"shot-{number}.json").read_text())


def _kept(beans):
    """A shot log lookup: id -> bean for the ids it still keeps."""

    def lookup(ids):
        return {shot_id: beans[shot_id] for shot_id in ids if shot_id in beans}

    return lookup


class TestBeanKey(unittest.TestCase):
    def test_case_and_spaces_are_ignored(self):
        self.assertEqual(bean_key("  Ethiopia   Guji "), "ethiopia guji")
        self.assertEqual(bean_key("ETHIOPIA GUJI"), bean_key("ethiopia guji"))

    def test_a_blank_or_missing_bean_uses_the_default(self):
        for bean in (None, "", "   ", 3, "\ufeff", "\x85\x1c"):
            self.assertIsNone(bean_key(bean), bean)

    def test_spaces_python_and_the_browser_disagree_on_count(self):
        # str.split() keeps U+FEFF; the browser's \s drops U+0085, U+001C-F.
        for bean in ("\ufeffKenya", "Kenya\x85", "\x1cKenya\x1f", "\u3000Kenya"):
            self.assertEqual(bean_key(bean), "kenya", repr(bean))
        self.assertEqual(bean_key("Kenya\ufeffAA"), "kenya aa")
        self.assertEqual(bean_key("Ke\u200bnya"), "ke\u200bnya")


class TestReferenceStore(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.path = os.path.join(self.directory, "reference_shots.json")

    def _disk(self):
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_the_file_lives_in_the_state_folder(self):
        self.assertEqual(DEFAULT_STATE_PATH, "~/.baristaos/reference_shots.json")

    def test_save_and_load_per_bean_and_default(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        store.set(78, None)
        self.assertEqual(
            self._disk(),
            {
                "version": 1,
                "beans": {"ethiopia guji": 76},
                "default": 78,
                "live_overlay": True,
            },
        )
        # A restart reads the same references back.
        again = ReferenceShots(state_path=self.path)
        lookup = _kept({76: "ethiopia guji ", 78: None})
        self.assertEqual(
            again.public(lookup),
            {"beans": {"ethiopia guji": 76}, "default": 78, "live_overlay": True},
        )

    def test_a_new_reference_for_the_same_bean_replaces_the_old_one(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        store.set(80, "  ethiopia GUJI")
        store.set(81, "Kenya")
        store.set(78, "")
        store.set(79, None)
        self.assertEqual(self._disk()["beans"], {"ethiopia guji": 80, "kenya": 81})
        self.assertEqual(self._disk()["default"], 79)

    def test_one_shot_is_a_reference_for_its_own_bean_only(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, None)
        store.set(76, "Kenya")
        public = store.public(_kept({76: "Kenya"}))
        self.assertEqual(public["beans"], {"kenya": 76})
        self.assertIsNone(public["default"])

    def test_clear_removes_only_that_shot(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        store.set(78, None)
        store.clear(76)
        self.assertEqual(self._disk()["beans"], {})
        self.assertEqual(self._disk()["default"], 78)
        store.clear(78)
        self.assertIsNone(self._disk()["default"])

    def test_clearing_a_shot_that_is_not_a_reference_writes_nothing(self):
        store = ReferenceShots(state_path=self.path)
        store.clear(76)
        self.assertFalse(os.path.exists(self.path))

    def test_the_live_overlay_setting_is_saved(self):
        store = ReferenceShots(state_path=self.path)
        self.assertTrue(store.public(_kept({}))["live_overlay"])
        store.set_live_overlay(False)
        self.assertFalse(self._disk()["live_overlay"])
        self.assertFalse(
            ReferenceShots(state_path=self.path).public(_kept({}))["live_overlay"]
        )

    def test_a_reference_dropped_from_history_is_cleared_quietly(self):
        history = ShotHistory(state_path=None, max_shots=2)
        for _ in range(2):
            history.open()
            history.sample(0.0, 9.0, 1.2, 1.5)
            history.commit(28.0, 36.0)
        history.update(1, {"bean": "Kenya"})
        store = ReferenceShots(state_path=self.path)
        store.set(1, "Kenya")
        store.set(2, None)
        self.assertEqual(store.public(history.beans_of)["beans"], {"kenya": 1})
        # The third shot pushes shot 1 out of the 2-shot log.
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        history.commit(28.0, 36.0)
        public = store.public(history.beans_of)
        self.assertEqual(public["beans"], {})
        self.assertEqual(public["default"], 2)
        self.assertEqual(self._disk()["beans"], {})
        self.assertEqual(
            ReferenceShots(state_path=self.path).public(_kept({}))["beans"], {}
        )

    def test_a_missing_shot_is_kept_while_the_history_did_not_load(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        store.set(78, None)
        before = self._disk()
        public = store.public(_kept({}), keep_missing=True)
        self.assertEqual(public["beans"], {"ethiopia guji": 76})
        self.assertEqual(public["default"], 78)
        self.assertEqual(self._disk(), before)
        # Once the history loads, the same lookup clears them as before.
        self.assertEqual(store.public(_kept({}))["beans"], {})

    def test_a_shot_with_another_bean_is_cleared_while_the_history_did_not_load(
        self,
    ):
        # The shot is there, so its bean is known: the reference no longer holds.
        for lookup, beans, default in (
            (_kept({76: "Kenya", 78: "Kenya"}), {}, None),
            (_kept({76: "Kenya"}), {}, 78),
            (_kept({78: "Kenya"}), {"ethiopia guji": 76}, None),
        ):
            with self.subTest(lookup=lookup({76, 78})):
                store = ReferenceShots(state_path=self.path)
                store.set(76, "Ethiopia Guji")
                store.set(78, None)
                public = store.public(lookup, keep_missing=True)
                self.assertEqual((public["beans"], public["default"]), (beans, default))
                self.assertEqual(
                    (self._disk()["beans"], self._disk()["default"]), (beans, default)
                )

    def test_a_write_that_failed_is_retried_while_the_history_did_not_load(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Kenya")
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("read-only"),
        ), mock.patch("baristaos.reference_shots.load_json", side_effect=OSError):
            with self.assertRaises(ReferenceSaveError):
                store.set(78, "Guji")
        later = time.monotonic() + RETRY_SECONDS
        with mock.patch(
            "baristaos.reference_shots.time.monotonic", return_value=later
        ), mock.patch(
            "baristaos.reference_shots.atomic_write_json", wraps=atomic_write_json
        ) as write:
            public = store.public(_kept({}), keep_missing=True)
        self.assertEqual(write.call_count, 1)
        self.assertEqual(public["beans"], {"kenya": 76})
        self.assertEqual(self._disk()["beans"], {"kenya": 76})

    def test_the_saved_ids_are_read_without_touching_the_file(self):
        self.assertEqual(saved_shot_ids(None), set())
        self.assertEqual(saved_shot_ids(self.path), set())
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Kenya")
        store.set(78, None)
        # The .bak holds the earlier write; both files count.
        store.set(80, "Kenya")
        self.assertEqual(saved_shot_ids(self.path), {76, 78, 80})
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertEqual(saved_shot_ids(self.path), {76, 78})
        with open(self.path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "{not json")
        self.assertEqual(
            [name for name in os.listdir(self.directory) if ".corrupt-" in name], []
        )

    def test_a_reference_whose_bean_changed_is_cleared(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        store.set(78, None)
        public = store.public(_kept({76: "Kenya", 78: "Kenya"}))
        self.assertEqual(public["beans"], {})
        self.assertIsNone(public["default"])
        self.assertEqual(self._disk()["beans"], {})

    def test_an_unreadable_file_is_kept_aside_and_the_backup_used(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        store.set(80, "Kenya")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        restored = ReferenceShots(state_path=self.path)
        lookup = _kept({76: "Ethiopia Guji", 80: "Kenya"})
        self.assertEqual(restored.public(lookup)["beans"], {"ethiopia guji": 76})
        kept = [name for name in os.listdir(self.directory) if ".corrupt-" in name]
        self.assertEqual(len(kept), 1)

    def test_bad_entries_are_skipped_and_a_newer_version_is_not_misread(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "version": 1,
                    "beans": {"Kenya": 3, "": 4, "bad": "5", "flag": True},
                    "default": 0,
                    "live_overlay": "no",
                },
                handle,
            )
        store = ReferenceShots(state_path=self.path)
        self.assertEqual(
            store.public(_kept({3: "kenya"})),
            {"beans": {"kenya": 3}, "default": None, "live_overlay": True},
        )
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"version": 2, "beans": {"kenya": 3}}, handle)
        self.assertEqual(
            ReferenceShots(state_path=self.path).public(_kept({3: "kenya"}))["beans"],
            {},
        )

    def test_a_failed_write_keeps_the_previous_references(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(ReferenceSaveError):
                store.set(80, "Ethiopia Guji")
            with self.assertRaises(ReferenceSaveError):
                store.set_live_overlay(False)
        # A restart straight away, before any read, loads what callers heard.
        kept = _kept({76: "Ethiopia Guji", 80: "Ethiopia Guji"})
        restarted = ReferenceShots(state_path=self.path).public(kept)
        self.assertEqual(restarted["beans"], {"ethiopia guji": 76})
        self.assertTrue(restarted["live_overlay"])
        self.assertEqual(store.public(kept), restarted)

    def test_a_write_that_fails_after_the_rename_stands(self):
        # The new file is in place before the directory sync fails. It is on
        # disk, so a restart would load it: the change stands, no error.
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Ethiopia Guji")
        with mock.patch(
            "baristaos.json_store._fsync_directory",
            side_effect=OSError("I/O error"),
        ), mock.patch("builtins.print") as printed:
            store.set_live_overlay(False)
            store.set(80, "Ethiopia Guji")
        self.assertEqual(printed.call_count, 2)
        kept = _kept({76: "Ethiopia Guji", 80: "Ethiopia Guji"})
        restarted = ReferenceShots(state_path=self.path).public(kept)
        self.assertEqual(restarted["beans"], {"ethiopia guji": 80})
        self.assertFalse(restarted["live_overlay"])
        self.assertEqual(store.public(kept), restarted)

    def test_a_failed_write_that_cannot_be_read_back_is_written_again(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Kenya")
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("I/O error"),
        ), mock.patch(
            "baristaos.reference_shots.load_json",
            side_effect=OSError("I/O error"),
        ):
            with self.assertRaises(ReferenceSaveError):
                store.set(80, "Kenya")
        os.remove(self.path)
        public = store.public(_kept({76: "Kenya", 80: "Kenya"}))
        self.assertEqual(public["beans"], {"kenya": 76})
        self.assertEqual(self._disk()["beans"], {"kenya": 76})

    def test_a_write_that_fails_after_the_rename_and_cannot_be_read_back(self):
        # The new file may be in place, but nothing can tell: the caller hears
        # 503, so the previous references go back on disk at once. A restart
        # straight away, before any read, loads what the caller heard.
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Kenya")
        with mock.patch(
            "baristaos.json_store._fsync_directory",
            side_effect=[OSError("I/O error"), None],
        ), mock.patch(
            "baristaos.reference_shots.load_json",
            side_effect=OSError("I/O error"),
        ):
            with self.assertRaises(ReferenceSaveError):
                store.set(80, "Kenya")
        kept = _kept({76: "Kenya", 80: "Kenya"})
        restarted = ReferenceShots(state_path=self.path).public(kept)
        self.assertEqual(restarted["beans"], {"kenya": 76})
        self.assertEqual(store.public(kept), restarted)

    def test_a_failing_disk_is_logged_once_and_retried_at_a_pace(self):
        # /api/status reads the references: it must not wait on a slow disk
        # every time, only every RETRY_SECONDS.
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Kenya")
        clock = [1000.0]
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("read-only"),
        ) as write, mock.patch("builtins.print") as printed, mock.patch(
            "baristaos.reference_shots.time.monotonic", side_effect=lambda: clock[0]
        ):
            for _ in range(3):
                store.public(_kept({}))
            self.assertEqual(write.call_count, 1)
            clock[0] += RETRY_SECONDS
            store.public(_kept({}))
            self.assertEqual(write.call_count, 2)
        self.assertEqual(printed.call_count, 1)
        self.assertEqual(self._disk()["beans"], {"kenya": 76})
        with mock.patch(
            "baristaos.reference_shots.time.monotonic",
            return_value=clock[0] + RETRY_SECONDS,
        ):
            store.public(_kept({}))
        self.assertEqual(self._disk()["beans"], {})

    def test_a_file_that_is_not_json_after_a_failed_write_is_kept_aside(self):
        # The rewrite must not rotate the broken file into .bak over a good one.
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Kenya")
        store.set(78, "Guji")
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("I/O error"),
        ), mock.patch("builtins.print"):
            with self.assertRaises(ReferenceSaveError):
                store.set(79, "Peru")
        kept = [name for name in os.listdir(self.directory) if ".corrupt-" in name]
        self.assertEqual(len(kept), 1)
        self.assertFalse(os.path.exists(self.path))
        store.public(_kept({76: "Kenya", 78: "Guji", 79: "Peru"}))
        self.assertEqual(self._disk()["beans"], {"guji": 78, "kenya": 76})
        with open(self.path + ".bak", encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["beans"], {"kenya": 76})

    def test_a_file_that_is_not_references_is_kept_aside(self):
        for payload in ([1, 2], {"version": 1, "beans": [76]}):
            with open(self.path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            store = ReferenceShots(state_path=self.path)
            self.assertEqual(store.public(_kept({76: None}))["beans"], {})
        kept = [name for name in os.listdir(self.directory) if ".corrupt-" in name]
        self.assertEqual(len(kept), 2)

    def test_a_cleanup_that_cannot_be_saved_still_hides_the_reference(self):
        store = ReferenceShots(state_path=self.path)
        store.set(76, "Kenya")
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("read-only"),
        ):
            self.assertEqual(store.public(_kept({}))["beans"], {})
        # The file still names 76. A later read clears it again.
        self.assertEqual(self._disk()["beans"], {"kenya": 76})
        later = time.monotonic() + RETRY_SECONDS
        with mock.patch("baristaos.reference_shots.time.monotonic", return_value=later):
            self.assertEqual(store.public(_kept({}))["beans"], {})
        self.assertEqual(self._disk()["beans"], {})

    def test_the_same_setting_again_writes_nothing(self):
        store = ReferenceShots(state_path=self.path)
        store.set_live_overlay(True)
        self.assertFalse(os.path.exists(self.path))

    def test_in_memory_store_writes_nothing(self):
        store = ReferenceShots(state_path=None)
        store.set(1, "Kenya")
        self.assertEqual(store.public(_kept({1: "Kenya"}))["beans"], {"kenya": 1})


class TestReferenceRoutes(unittest.TestCase):
    """Replays the fixture shots: 76 is the reference, 80 the same bean."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        state = os.path.join(directory.name, "shot_history.json")
        shots = [_fixture(number) for number in (76, 78, 79, 80)]
        shots[0]["bean"] = "Ethiopia Guji"
        shots[3]["bean"] = " ethiopia guji"
        with open(state, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "next_id": 81, "shots": shots}, handle)
        before = open(state, encoding="utf-8").read()
        self.history = ShotHistory(state_path=state)
        self.addCleanup(self.history.close)
        self.reference_path = os.path.join(directory.name, "reference_shots.json")
        self.server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=self.history,
            references=ReferenceShots(state_path=self.reference_path),
        )
        self.client = self.server.app.test_client()
        self.state = state
        self.before = before

    def test_set_replace_and_clear_through_the_api(self):
        response = self.client.post("/api/shots/76/reference", headers=HEADER)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["beans"], {"ethiopia guji": 76})
        replaced = self.client.post("/api/shots/80/reference", headers=HEADER)
        self.assertEqual(replaced.get_json()["beans"], {"ethiopia guji": 80})
        default = self.client.post("/api/shots/79/reference", headers=HEADER)
        self.assertEqual(default.get_json()["default"], 79)
        status = self.client.get("/api/status").get_json()
        self.assertEqual(
            status["shots"]["references"],
            {"beans": {"ethiopia guji": 80}, "default": 79, "live_overlay": True},
        )
        cleared = self.client.delete("/api/shots/80/reference", headers=HEADER)
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.get_json()["beans"], {})
        again = self.client.delete("/api/shots/80/reference", headers=HEADER)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(
            self.client.get("/api/reference-shots").get_json(),
            {"beans": {}, "default": 79, "live_overlay": True},
        )

    def test_a_note_and_rating_on_the_default_reference_keep_it_the_default(self):
        # 79 has no bean. The shot form leaves its bean field empty and the
        # bean out of the save. An explicit blank, as a page from before this
        # change sends, keeps it the default too.
        self.client.post("/api/shots/79/reference", headers=HEADER)
        for body in (
            {"note": "Syrupy", "rating": 4},
            {"bean": "", "note": "Syrupy", "rating": 4},
        ):
            saved = self.client.post("/api/shots/79", json=body, headers=HEADER)
            self.assertEqual(saved.status_code, 200)
            shot = saved.get_json()
            self.assertNotIn("bean", shot)
            self.assertEqual((shot["note"], shot["rating"]), ("Syrupy", 4))
            self.assertEqual(
                self.client.get("/api/reference-shots").get_json()["default"], 79
            )
            status = self.client.get("/api/status").get_json()
            self.assertEqual(status["shots"]["references"]["default"], 79)

    def test_a_save_without_a_bean_keeps_one_another_screen_set(self):
        # One screen opens 79's form while it has no bean. Another gives 79
        # a bean and makes it that bean's reference. The first saves a note:
        # it sends no bean, so the bean and its reference stay.
        self.client.post("/api/shots/79", json={"bean": "Kenya"}, headers=HEADER)
        self.client.post("/api/shots/79/reference", headers=HEADER)
        saved = self.client.post(
            "/api/shots/79", json={"note": "Syrupy"}, headers=HEADER
        )
        self.assertEqual(saved.get_json()["bean"], "Kenya")
        self.assertEqual(
            self.client.get("/api/reference-shots").get_json()["beans"], {"kenya": 79}
        )

    def test_the_shot_records_are_not_touched(self):
        self.client.post("/api/shots/76/reference", headers=HEADER)
        self.client.post(
            "/api/reference-shots", json={"live_overlay": False}, headers=HEADER
        )
        self.history.flush()
        self.assertEqual(open(self.state, encoding="utf-8").read(), self.before)
        self.assertNotIn("reference", json.dumps(self.history.get(76)))

    def test_writes_need_the_dashboard_header(self):
        for method, path, body in (
            ("post", "/api/shots/76/reference", None),
            ("delete", "/api/shots/76/reference", None),
            ("post", "/api/reference-shots", {"live_overlay": False}),
        ):
            response = getattr(self.client, method)(path, json=body)
            self.assertEqual(response.status_code, 403, path)
            wrong = getattr(self.client, method)(
                path, json=body, headers={"X-Espresso-Dashboard": "0"}
            )
            self.assertEqual(wrong.status_code, 403, path)
        self.assertFalse(os.path.exists(self.reference_path))
        self.assertEqual(
            self.client.get("/api/reference-shots").get_json(),
            {"beans": {}, "default": None, "live_overlay": True},
        )

    def test_unknown_shots_and_bad_bodies_are_refused(self):
        self.assertEqual(
            self.client.post("/api/shots/9/reference", headers=HEADER).status_code, 404
        )
        self.assertEqual(
            self.client.delete("/api/shots/9/reference", headers=HEADER).status_code,
            404,
        )
        for body in ({}, {"live_overlay": "no"}, {"live_overlay": 0}, {"pull": True}):
            response = self.client.post(
                "/api/reference-shots", json=body, headers=HEADER
            )
            self.assertEqual(response.status_code, 400, body)
        broken = self.client.post(
            "/api/reference-shots",
            data="nope",
            headers={"X-Espresso-Dashboard": "1", "Content-Type": "application/json"},
        )
        self.assertEqual(broken.status_code, 400)
        self.assertEqual(self.client.get("/api/reference-shots/x").status_code, 404)

    def test_the_live_overlay_can_be_turned_off(self):
        off = self.client.post(
            "/api/reference-shots", json={"live_overlay": False}, headers=HEADER
        )
        self.assertEqual(off.status_code, 200)
        self.assertFalse(off.get_json()["live_overlay"])
        status = self.client.get("/api/status").get_json()
        self.assertFalse(status["shots"]["references"]["live_overlay"])

    def test_a_failed_save_answers_503_and_changes_nothing(self):
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("read-only"),
        ):
            for method, path, body in (
                ("post", "/api/shots/76/reference", None),
                ("post", "/api/reference-shots", {"live_overlay": False}),
            ):
                response = getattr(self.client, method)(path, json=body, headers=HEADER)
                self.assertEqual(response.status_code, 503, path)
        self.client.post("/api/shots/76/reference", headers=HEADER)
        with mock.patch(
            "baristaos.reference_shots.atomic_write_json",
            side_effect=OSError("read-only"),
        ):
            response = self.client.delete("/api/shots/76/reference", headers=HEADER)
            self.assertEqual(response.status_code, 503)
        self.assertEqual(
            self.client.get("/api/reference-shots").get_json()["beans"],
            {"ethiopia guji": 76},
        )

    def test_a_change_that_reached_the_disk_is_not_a_503(self):
        with mock.patch(
            "baristaos.json_store._fsync_directory",
            side_effect=OSError("I/O error"),
        ), mock.patch("builtins.print"):
            response = self.client.post("/api/shots/76/reference", headers=HEADER)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["beans"], {"ethiopia guji": 76})
        restarted = ReferenceShots(state_path=self.reference_path)
        self.assertEqual(
            restarted.public(self.history.beans_of)["beans"], {"ethiopia guji": 76}
        )

    def test_a_reference_that_left_the_history_is_gone_from_status(self):
        self.client.post("/api/shots/76/reference", headers=HEADER)
        small = ShotHistory(state_path=self.state, max_shots=3)
        self.addCleanup(small.close)
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=small,
            references=ReferenceShots(state_path=self.reference_path),
        )
        references = server.status_payload()["shots"]["references"]
        self.assertEqual(references["beans"], {})
        with open(self.reference_path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["beans"], {})

    def _save_references_then_break_the_history(self, broken):
        """Set 76 and the default 79, then spoil the history files ``broken``.

        ``""`` is the history file and ``".bak"`` its backup. With only the
        backup spoiled, the history file is removed so the backup is read.
        """
        self.client.post("/api/shots/76/reference", headers=HEADER)
        self.client.post("/api/shots/79/reference", headers=HEADER)
        self.history.close()
        if broken and "" not in broken:
            os.remove(self.state)
        for suffix in broken:
            with open(self.state + suffix, "w", encoding="utf-8") as handle:
                handle.write("{not json")
        with open(self.reference_path, "rb") as handle:
            return handle.read()

    def _restart(self):
        with mock.patch("builtins.print"):
            history = ShotHistory(state_path=self.state)
        self.addCleanup(history.close)
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
            references=ReferenceShots(state_path=self.reference_path),
        )
        return history, server

    def _assert_references_kept(self, server, saved):
        expected = {
            "beans": {"ethiopia guji": 76},
            "default": 79,
            "live_overlay": True,
        }
        self.assertEqual(server.status_payload()["shots"]["references"], expected)
        client = server.app.test_client()
        self.assertEqual(client.get("/api/reference-shots").get_json(), expected)
        self.assertEqual(
            client.get("/api/status").get_json()["shots"]["references"], expected
        )
        self.assertEqual(
            server.references.public(lambda ids: {}, keep_missing=True), expected
        )
        with open(self.reference_path, "rb") as handle:
            self.assertEqual(handle.read(), saved)

    def _quarantined(self):
        folder = os.path.dirname(self.state)
        found = {}
        for name in sorted(os.listdir(folder)):
            if ".corrupt-" in name:
                with open(os.path.join(folder, name), "rb") as handle:
                    found[name] = handle.read()
        return found

    def test_references_survive_a_history_and_backup_that_fail_to_load(self):
        saved = self._save_references_then_break_the_history(("", ".bak"))
        history, server = self._restart()
        self.assertFalse(history.loaded)
        self.assertEqual(history.list_payload()["count"], 0)
        self._assert_references_kept(server, saved)
        # Both bad files are kept aside, untouched, and nothing is rewritten.
        kept = self._quarantined()
        self.assertEqual(len(kept), 2)
        self.assertEqual(set(kept.values()), {b"{not json"})
        self.assertFalse(os.path.exists(self.state))
        self.assertFalse(os.path.exists(self.state + ".bak"))

    def test_references_survive_a_restart_after_the_history_was_kept_aside(self):
        for broken in (("",), (".bak",), ("", ".bak")):
            with self.subTest(broken=broken):
                self.setUp()
                saved = self._save_references_then_break_the_history(broken)
                first, _ = self._restart()
                first.close()
                kept = self._quarantined()
                self.assertEqual(len(kept), len(broken))
                self.assertFalse(os.path.exists(self.state))
                self.assertFalse(os.path.exists(self.state + ".bak"))
                history, server = self._restart()
                self.assertFalse(history.loaded)
                self._assert_references_kept(server, saved)
                self.assertEqual(self._quarantined(), kept)
                self.assertFalse(os.path.exists(self.state))

    def test_a_first_start_with_no_history_still_clears_a_missing_shot(self):
        self._save_references_then_break_the_history(())
        os.remove(self.state)
        history, server = self._restart()
        self.assertTrue(history.loaded)
        self.assertEqual(
            server.status_payload()["shots"]["references"],
            {"beans": {}, "default": None, "live_overlay": True},
        )
        with open(self.reference_path, encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual((stored["beans"], stored["default"]), ({}, None))
        self.assertFalse(os.path.exists(self.state))

    def test_a_history_kept_in_memory_still_clears_a_missing_shot(self):
        self._save_references_then_break_the_history(())
        history = ShotHistory(state_path=None)
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
            references=ReferenceShots(state_path=self.reference_path),
        )
        references = server.status_payload()["shots"]["references"]
        self.assertEqual((references["beans"], references["default"]), ({}, None))
        with open(self.reference_path, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["beans"], {})
        # A log that loaded keeps its own ids.
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        self.assertEqual(history.commit(28.0, 36.0)["id"], 1)

    def test_a_reference_whose_bean_changed_is_cleared_after_a_failed_load(self):
        saved = self._save_references_then_break_the_history(("",))
        history, server = self._restart()
        client = server.app.test_client()
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        history.commit(28.0, 36.0)
        history.update(80, {"bean": "Kenya"})
        chosen = client.post("/api/shots/80/reference", headers=HEADER)
        self.assertEqual(chosen.get_json()["beans"], {"ethiopia guji": 76, "kenya": 80})
        # The new shot is in the log, so a bean edit on it is real evidence:
        # its reference goes, and the ones whose shots are missing stay.
        history.update(80, {"bean": "Guji"})
        self._assert_references_kept(server, saved)

    def test_a_new_shot_after_a_failed_load_takes_no_kept_reference_id(self):
        saved = self._save_references_then_break_the_history(("",))
        history, server = self._restart()
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        shot = history.commit(28.0, 36.0)
        self.assertEqual(shot["id"], 80)
        self._assert_references_kept(server, saved)
        # Writes on the new shot leave the kept references alone.
        cleared = server.app.test_client().delete(
            "/api/shots/80/reference", headers=HEADER
        )
        self.assertEqual(cleared.status_code, 200)
        self._assert_references_kept(server, saved)
        history.update(80, {"bean": "Kenya"})
        chosen = server.app.test_client().post(
            "/api/shots/80/reference", headers=HEADER
        )
        self.assertEqual(
            chosen.get_json(),
            {
                "beans": {"ethiopia guji": 76, "kenya": 80},
                "default": 79,
                "live_overlay": True,
            },
        )
        # Saved with the shot, so the next start goes on from there.
        history.flush()
        with open(self.state, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["next_id"], 81)


if __name__ == "__main__":
    unittest.main()
