"""The storage interface: the shot log, reference shots and bean bags as one.

``storage.Stores`` is what the dashboard reaches the three stores through,
and ``storage.open_headless_log`` is the shot log a machine without the
dashboard opens. On the JSON backend they must serve exactly what the
stores did on their own, from the same files, and keep the rule that a
failed shot log load never prunes a reference.
"""

import json
import os
import stat
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from baristaos.bean_bags import BeanBags
from baristaos.reference_shots import ReferenceShots
from baristaos.shot_history import ShotHistory, ShotReadError
from baristaos.storage import JSON, SQLITE, Stores, open_headless_log, open_stores
from baristaos.visualizer import VisualizerSettings
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
HEADER = {"X-Espresso-Dashboard": "1"}
TODAY = date(2026, 12, 9)
SHOTS = "shot_history.json"
REFERENCES = "reference_shots.json"
BEANS = "beans.json"


def _fixture(number):
    return json.loads((FIXTURES / f"shot-{number}.json").read_text())


def _write_state(folder):
    """The fixture shots with details and bags, a reference file and bags.

    Shot 76 is the Guji reference, 78 the default, 79 a Kenya shot and 80
    another Guji. Bag 3 has only a retired tally: its shots left the log.
    """
    shots = [_fixture(number) for number in (76, 78, 79, 80)]
    shots[0].update(bean="Ethiopia Guji", dose=18.0, bean_bag_id=1, rating=4)
    shots[1].update(note="flush", grind="2.5")
    shots[2].update(bean="Kenya", dose=17.5, bean_bag_id=2)
    shots[3].update(bean=" ethiopia guji", dose=18.2, bean_bag_id=1)
    files = {
        SHOTS: {
            "version": 1,
            "next_id": 81,
            "shots": shots,
            "last_dose": 18.2,
            "last_bean": "Ethiopia Guji",
            "retired_bags": {
                "3": {
                    "dosed_g": 36.4,
                    "dosed_shots": 2,
                    "undosed_shots": 1,
                    "recent_doses": [18.2, 18.2],
                }
            },
        },
        REFERENCES: {
            "version": 1,
            "beans": {"ethiopia guji": 76},
            "default": 78,
            "live_overlay": False,
        },
        BEANS: {
            "version": 1,
            "next_id": 4,
            "active_id": 1,
            "low_shots": 3,
            "bags": [
                {
                    "id": 1,
                    "name": "Guji",
                    "roaster": "Local",
                    "roast_date": "2026-11-30",
                    "weight_g": 250,
                    "open_date": "2026-12-02",
                    "archived": False,
                },
                {"id": 2, "name": "Kiambu", "weight_g": 250, "archived": False},
                {"id": 3, "name": "Old", "weight_g": 250, "archived": True},
            ],
        },
    }
    for name, payload in files.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
            json.dump(payload, handle)


def _files(folder):
    """Every file in ``folder``: name -> (bytes, mtime in ns)."""
    found = {}
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        with open(path, "rb") as handle:
            found[name] = (handle.read(), os.stat(path).st_mtime_ns)
    return found


class _Folders(unittest.TestCase):
    def _folder(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return directory.name

    def _paths(self, folder):
        return tuple(os.path.join(folder, name) for name in (SHOTS, REFERENCES, BEANS))


class TestTheInterfaceServesWhatTheStoresDid(_Folders):
    """The same fixtures, once through the stores on their own and once
    through the interface, each in its own folder."""

    def setUp(self):
        self.direct = self._folder()
        self.through = self._folder()
        _write_state(self.direct)
        _write_state(self.through)
        shots, references, beans = self._paths(self.direct)
        self.history = ShotHistory(state_path=shots)
        self.addCleanup(self.history.close)
        self.references = ReferenceShots(state_path=references)
        self.beans = BeanBags(state_path=beans, today=lambda: TODAY)
        self.stores = open_stores(JSON, *self._paths(self.through), sim=False)
        self.addCleanup(self.stores.close)
        # The bags' days since roast follow the clock: pin it on both.
        self.stores.beans._today = lambda: TODAY

    def test_the_json_backend_opens_the_same_stores_on_the_same_files(self):
        self.assertEqual(self.stores.backend, JSON)
        self.assertTrue(self.stores.loaded)
        self.assertIs(type(self.stores.shot_history), ShotHistory)
        self.assertIs(type(self.stores.references), ReferenceShots)
        self.assertIs(type(self.stores.beans), BeanBags)
        shots, references, beans = self._paths(self.through)
        self.assertEqual(self.stores.shot_history.state_path, shots)
        self.assertEqual(self.stores.references.state_path, references)
        self.assertEqual(self.stores.beans.state_path, beans)
        # The same 200-shot cap.
        self.assertEqual(self.stores.shot_history.max_shots, ShotHistory.MAX_SHOTS)

    def test_shot_reference_and_bag_payloads_match(self):
        log = self.stores.shot_history
        self.assertEqual(log.list_payload(), self.history.list_payload())
        self.assertEqual(log.list_payload(limit=2), self.history.list_payload(limit=2))
        for shot_id in (76, 78, 79, 80, 81):
            self.assertEqual(log.get(shot_id), self.history.get(shot_id), shot_id)
        self.assertEqual(log.status_summary(), self.history.status_summary())
        self.assertEqual(log.bag_usage(), self.history.bag_usage())
        day = (2026, 12, 8)
        self.assertEqual(
            log.totals_on_local_day(day), self.history.totals_on_local_day(day)
        )
        self.assertEqual(
            self.stores.references_payload(),
            self.references.public(self.history.beans_of),
        )
        self.assertEqual(
            self.stores.references_payload(),
            {"beans": {"ethiopia guji": 76}, "default": 78, "live_overlay": False},
        )
        usage, last_dose = self.history.bag_usage()
        self.assertEqual(
            self.stores.beans_payload(), self.beans.public(usage, last_dose)
        )
        self.assertEqual(
            self.stores.active_bean_payload(),
            self.beans.active_public(usage, last_dose),
        )
        # The retired tally still counts.
        bags = {bag["id"]: bag for bag in self.stores.beans_payload()["bags"]}
        self.assertEqual(bags[3]["used_g"], 36.4)

    def test_the_api_answers_the_same_and_no_file_changes(self):
        before = _files(self.through)
        direct = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=self.history,
            references=self.references,
            beans=self.beans,
        ).app.test_client()
        server = StatusServer(
            port=0, tank=WaterTank(state_path=None), stores=self.stores
        )
        self.assertIs(server.stores, self.stores)
        self.assertIs(server.shot_history, self.stores.shot_history)
        self.assertIs(server.references, self.stores.references)
        self.assertIs(server.beans, self.stores.beans)
        through = server.app.test_client()
        for url in (
            "/api/shots",
            "/api/shots?limit=2",
            "/api/shots?limit=1&offset=1",
            "/api/shots/76",
            "/api/shots/79",
            "/api/shots/999",
            "/api/shots/current",
            "/api/reference-shots",
            "/api/beans",
        ):
            ours, theirs = through.get(url), direct.get(url)
            self.assertEqual(ours.status_code, theirs.status_code, url)
            self.assertEqual(ours.get_json(), theirs.get_json(), url)
        ours = through.get("/api/status").get_json()
        theirs = direct.get("/api/status").get_json()
        for key in ("shots", "beans"):
            self.assertEqual(ours[key], theirs[key], key)
        self.assertNotIn("before_upgrade", ours["shots"])
        # Starting and reading rewrote, renamed and added nothing.
        self.stores.close()
        self.assertEqual(_files(self.through), before)

    def test_writes_reach_the_same_files_in_the_same_form(self):
        direct = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=self.history,
            references=self.references,
            beans=self.beans,
        ).app.test_client()
        through = StatusServer(
            port=0, tank=WaterTank(state_path=None), stores=self.stores
        ).app.test_client()
        for client in (direct, through):
            for method, url, body in (
                ("post", "/api/shots/80/reference", None),
                ("post", "/api/reference-shots", {"live_overlay": True}),
                ("post", "/api/shots/79", {"note": "bright", "rating": 5}),
                ("post", "/api/beans", {"name": "Huila", "weight_g": 340}),
                ("post", "/api/beans/active", {"id": 2}),
                ("delete", "/api/shots/78/reference", None),
            ):
                answer = getattr(client, method)(url, json=body, headers=HEADER)
                self.assertLess(answer.status_code, 300, (url, answer.get_json()))
        self.history.flush()
        self.stores.shot_history.flush()
        for name in (SHOTS, REFERENCES, BEANS):
            with open(os.path.join(self.direct, name), "rb") as handle:
                expected = handle.read()
            with open(os.path.join(self.through, name), "rb") as handle:
                self.assertEqual(handle.read(), expected, name)
        self.assertEqual(
            sorted(os.listdir(self.through)), sorted(os.listdir(self.direct))
        )

    def test_the_interface_never_writes_the_visualizer_file(self):
        path = os.path.join(self.through, "visualizer.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "token": "secret-token"}, handle)
        os.chmod(path, 0o600)
        before = _files(self.through)["visualizer.json"]
        client = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            stores=self.stores,
            visualizer=VisualizerSettings(state_path=path),
        ).app.test_client()
        client.post("/api/shots/80/reference", headers=HEADER)
        client.post(
            "/api/beans", json={"name": "Huila", "weight_g": 340}, headers=HEADER
        )
        client.post("/api/shots/79", json={"note": "bright"}, headers=HEADER)
        client.get("/api/status")
        self.stores.close()
        self.assertEqual(_files(self.through)["visualizer.json"], before)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        # None of the three stores keeps its data there.
        for store in (self.stores.shot_history, self.stores.references):
            self.assertNotEqual(store.state_path, path)
        self.assertNotEqual(self.stores.beans.state_path, path)
        with open(os.path.join(self.through, SHOTS), encoding="utf-8") as handle:
            self.assertNotIn("secret-token", handle.read())

    def test_stores_and_the_stores_it_holds_are_not_both_given(self):
        for name in ("shot_history", "references", "beans"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    StatusServer(
                        port=0,
                        tank=WaterTank(state_path=None),
                        stores=self.stores,
                        **{name: getattr(self.stores, name)},
                    )


class TestAFailedLoadThroughTheInterface(_Folders):
    """References are pruned only when the shot log loaded."""

    KEPT = {"beans": {"kenya": 81}, "default": 90, "live_overlay": True}

    def setUp(self):
        self.folder = self._folder()
        self.shots, self.reference_path, self.beans_path = self._paths(self.folder)
        with open(self.reference_path, "w", encoding="utf-8") as handle:
            json.dump(dict(self.KEPT, version=1), handle)
        with open(self.reference_path, "rb") as handle:
            self.saved = handle.read()

    def _break_the_log(self):
        with open(self.shots, "w", encoding="utf-8") as handle:
            handle.write("{not json")

    def _open(self):
        with mock.patch("builtins.print"):
            stores = open_stores(
                JSON, self.shots, self.reference_path, self.beans_path, sim=False
            )
        self.addCleanup(stores.close)
        return stores

    def _assert_references_untouched(self):
        with open(self.reference_path, "rb") as handle:
            self.assertEqual(handle.read(), self.saved)
        aside = [
            name
            for name in os.listdir(self.folder)
            if name.startswith(REFERENCES) and name != REFERENCES
        ]
        self.assertEqual(aside, [])

    def test_a_failed_load_keeps_and_does_not_rewrite_the_references(self):
        self._break_the_log()
        stores = self._open()
        self.assertFalse(stores.loaded)
        self.assertEqual(stores.references_payload(), self.KEPT)
        server = StatusServer(port=0, tank=WaterTank(state_path=None), stores=stores)
        client = server.app.test_client()
        self.assertEqual(client.get("/api/reference-shots").get_json(), self.KEPT)
        status = client.get("/api/status").get_json()
        self.assertEqual(status["shots"]["references"], self.KEPT)
        self._assert_references_untouched()
        # A new shot takes no id a kept reference names.
        history = stores.shot_history
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        self.assertEqual(history.commit(28.0, 36.0)["id"], 91)
        self.assertEqual(stores.references_payload(), self.KEPT)
        self._assert_references_untouched()

    def test_link_keeps_new_ids_off_the_references_after_a_failed_load(self):
        self._break_the_log()
        stores = self._open()
        stores.link()
        stores.shot_history.open()
        stores.shot_history.sample(0.0, 9.0, 1.2, 1.5)
        self.assertEqual(stores.shot_history.commit(28.0, 36.0)["id"], 91)

    def test_a_log_that_loaded_prunes_a_reference_whose_shot_is_gone(self):
        # No shot log yet: a first start loads an empty log.
        stores = self._open()
        self.assertTrue(stores.loaded)
        with mock.patch.object(
            stores.references, "held_ids", side_effect=AssertionError("read")
        ):
            stores.link()
        self.assertEqual(
            stores.references_payload(),
            {"beans": {}, "default": None, "live_overlay": True},
        )
        with open(self.reference_path, encoding="utf-8") as handle:
            stored = json.load(handle)
        self.assertEqual((stored["beans"], stored["default"]), ({}, None))

    def test_shots_that_cannot_be_read_prune_nothing(self):
        stores = self._open()
        self.assertTrue(stores.loaded)
        with mock.patch.object(
            stores.shot_history, "beans_of", side_effect=ShotReadError("no read")
        ), mock.patch("builtins.print"):
            self.assertEqual(stores.references_payload(), self.KEPT)
        self._assert_references_untouched()

    def test_the_headless_log_keeps_new_ids_off_the_references(self):
        self._break_the_log()
        with mock.patch("builtins.print"):
            history = open_headless_log(
                JSON, self.shots, self.reference_path, self.beans_path, sim=False
            )
        self.addCleanup(history.close)
        self.assertFalse(history.loaded)
        history.open()
        history.sample(0.0, 9.0, 1.2, 1.5)
        self.assertEqual(history.commit(28.0, 36.0)["id"], 91)
        self._assert_references_untouched()
        # The bags file is only read: none was there, and none is written.
        self.assertFalse(os.path.exists(self.beans_path))

    def test_a_headless_log_that_loaded_never_reads_the_references(self):
        with mock.patch(
            "baristaos.storage.saved_shot_ids", side_effect=AssertionError("read")
        ):
            history = open_headless_log(
                JSON, self.shots, self.reference_path, self.beans_path, sim=False
            )
        self.addCleanup(history.close)
        self.assertTrue(history.loaded)


class TestTheBackendOfTheStores(_Folders):
    def test_sqlite_stores_say_so_and_always_loaded(self):
        folder = self._folder()
        stores = open_stores(SQLITE, *self._paths(folder), sim=False)
        self.addCleanup(stores.close)
        self.assertEqual(stores.backend, SQLITE)
        self.assertTrue(stores.loaded)
        self.assertEqual(
            sorted(os.listdir(folder)),
            ["baristaos.db", "baristaos.db-shm", "baristaos.db-wal"],
        )

    def test_a_dashboard_without_stores_gets_json_ones_in_memory(self):
        stores = Stores(
            ShotHistory(state_path=None),
            ReferenceShots(state_path=None),
            BeanBags(state_path=None),
        )
        server = StatusServer(port=0, tank=WaterTank(state_path=None), stores=stores)
        self.assertEqual(server.stores.backend, JSON)
        self.assertTrue(server.stores.loaded)


if __name__ == "__main__":
    unittest.main()
