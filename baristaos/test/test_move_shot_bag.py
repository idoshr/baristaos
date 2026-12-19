"""Moving a saved shot to another bean bag (#164).

``POST /api/shots/<id>`` takes ``bean_bag_id``: a stored bag, archived or
not, or null to unlink the shot. The dose then counts against the new bag.
The API cases run on the JSON backend and on SQLite.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import jsonschema

from baristaos.bean_bags import BeanBags
from baristaos.reference_shots import ReferenceShots
from baristaos.shot_history import BAG_ID_MAX, ShotHistory, clean_bag_id
from baristaos.storage import JSON, SQLITE, Stores, open_stores
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

ROOT = Path(__file__).resolve().parents[2]
SHOT_SCHEMA = json.loads((ROOT / "contracts" / "shot.v1.schema.json").read_text())
HEADER = {"X-Espresso-Dashboard": "1"}
TODAY = date(2026, 12, 15)
DETAILS = {"dose": 18.0, "bean": "Kiambu", "grind": "2.5", "note": "sweet", "rating": 4}
BAD_BAG_IDS = (0, -1, True, False, "2", 2.0, 1.5, [2], {"id": 2}, BAG_ID_MAX + 1)


def _record(history, seconds=27.0, ml=36.0):
    history.open()
    history.sample(0.0, 9.0, 1.2, 1.5)
    history.sample(seconds, 9.0, 1.2, 1.4)
    return history.commit(seconds, ml)["id"]


class TestCleanBagId(unittest.TestCase):
    def test_a_whole_number_from_one_or_null(self):
        self.assertIsNone(clean_bag_id(None))
        self.assertEqual(clean_bag_id(1), 1)
        self.assertEqual(clean_bag_id(BAG_ID_MAX), BAG_ID_MAX)
        for value in BAD_BAG_IDS:
            with self.assertRaises(ValueError, msg=repr(value)):
                clean_bag_id(value)


class TestShotHistoryUpdate(unittest.TestCase):
    """The log takes the id; whether a bag has it is the stores' rule."""

    def setUp(self):
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.history.link_bags(lambda: 1)
        self.shot = _record(self.history)
        self.history.update(self.shot, {"dose": 18.0})

    def test_the_bag_moves_and_its_dose_with_it(self):
        moved = self.history.update(self.shot, {"bean_bag_id": 2})
        self.assertEqual(moved["bean_bag_id"], 2)
        usage, _ = self.history.bag_usage()
        self.assertEqual(usage[2]["dosed_g"], 18.0)
        self.assertNotIn(1, usage)

    def test_null_unlinks_the_shot(self):
        unlinked = self.history.update(self.shot, {"bean_bag_id": None})
        self.assertNotIn("bean_bag_id", unlinked)
        self.assertEqual(self.history.bag_usage()[0], {})

    def test_a_bad_id_raises_and_changes_nothing(self):
        before = self.history.get(self.shot)
        for value in BAD_BAG_IDS:
            with self.assertRaises(ValueError, msg=repr(value)):
                self.history.update(self.shot, {"bean_bag_id": value, "dose": 20.0})
        self.assertEqual(self.history.get(self.shot), before)

    def test_other_unknown_fields_are_still_refused(self):
        with self.assertRaises(ValueError):
            self.history.update(self.shot, {"bean_bag_id": 2, "bag": 2})
        self.assertEqual(self.history.get(self.shot)["bean_bag_id"], 1)

    def test_has_names_only_shots_the_log_keeps(self):
        self.assertTrue(self.history.has(self.shot))
        self.assertFalse(self.history.has(self.shot + 1))


class _MoveShotApi:
    """The API cases. A subclass names the backend."""

    backend = JSON

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = directory.name
        self.paths = tuple(
            os.path.join(self.folder, name)
            for name in ("shot_history.json", "reference_shots.json", "beans.json")
        )
        self.open()
        # Kiambu is the bag in use for the first shots.
        self.kiambu = self.add_bag("Kiambu")
        self.guji = self.add_bag("Guji")

    def open(self):
        self.stores = open_stores(self.backend, *self.paths, sim=False)
        self.addCleanup(self.stores.close)
        self.stores.beans._today = lambda: TODAY
        self.server = StatusServer(
            port=0, tank=WaterTank(state_path=None), stores=self.stores
        )
        self.client = self.server.app.test_client()

    def restart(self):
        self.stores.close()
        self.open()

    def add_bag(self, name, weight=250):
        response = self.post("/api/beans", {"name": name, "weight_g": weight})
        self.assertEqual(response.status_code, 201)
        return max(bag["id"] for bag in response.get_json()["bags"])

    def use(self, bag_id):
        self.assertEqual(
            self.post("/api/beans/active", {"id": bag_id}).status_code, 200
        )

    def post(self, path, body, header=True):
        return self.client.post(path, json=body, headers=HEADER if header else {})

    def move(self, shot_id, body, header=True):
        return self.post(f"/api/shots/{shot_id}", body, header)

    def shot(self, shot_id):
        response = self.client.get(f"/api/shots/{shot_id}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def bag(self, bag_id):
        bags = self.client.get("/api/beans").get_json()["bags"]
        return next(bag for bag in bags if bag["id"] == bag_id)

    def record(self, dose=None):
        shot_id = _record(self.stores.shot_history)
        if dose is not None:
            self.assertEqual(self.move(shot_id, {"dose": dose}).status_code, 200)
        return shot_id

    def test_a_move_takes_the_dose_off_one_bag_and_onto_the_other(self):
        shot_id = self.record(18.0)
        self.record(18.5)
        self.assertEqual(self.shot(shot_id)["bean_bag_id"], self.kiambu)
        self.assertEqual(self.bag(self.kiambu)["used_g"], 36.5)
        self.assertEqual(self.bag(self.guji)["used_g"], 0.0)
        response = self.move(shot_id, {"bean_bag_id": self.guji})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["bean_bag_id"], self.guji)
        self.assertEqual(self.bag(self.kiambu)["used_g"], 18.5)
        self.assertEqual(self.bag(self.kiambu)["remaining_g"], 231.5)
        self.assertEqual(self.bag(self.guji)["used_g"], 18.0)
        self.assertEqual(self.bag(self.guji)["remaining_g"], 232.0)
        self.assertEqual(self.bag(self.guji)["dosed_shots"], 1)
        # The Now view's bag follows too.
        active = self.server.status_payload()["beans"]["active"]
        self.assertEqual((active["id"], active["used_g"]), (self.kiambu, 18.5))
        # And back again.
        self.move(shot_id, {"bean_bag_id": self.kiambu})
        self.assertEqual(self.bag(self.kiambu)["used_g"], 36.5)
        self.assertEqual(self.bag(self.guji)["used_g"], 0.0)

    def test_a_shot_without_a_dose_still_moves(self):
        shot_id = self.record()
        response = self.move(shot_id, {"bean_bag_id": self.guji})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("dose", response.get_json())
        self.assertEqual(self.bag(self.kiambu)["undosed_shots"], 0)
        self.assertEqual(self.bag(self.guji)["undosed_shots"], 1)
        self.assertEqual(self.bag(self.guji)["used_g"], 0.0)

    def test_null_unlinks_the_shot_from_its_bag(self):
        shot_id = self.record(18.0)
        response = self.move(shot_id, {"bean_bag_id": None})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("bean_bag_id", response.get_json())
        self.assertNotIn("bean_bag_id", self.shot(shot_id))
        self.assertEqual(self.bag(self.kiambu)["used_g"], 0.0)
        self.assertEqual(self.bag(self.kiambu)["dosed_shots"], 0)
        # A shot with no bag can be linked again.
        self.move(shot_id, {"bean_bag_id": self.guji})
        self.assertEqual(self.bag(self.guji)["used_g"], 18.0)

    def test_an_archived_bag_can_be_named(self):
        shot_id = self.record(18.0)
        self.post(f"/api/beans/{self.kiambu}", {"archived": True})
        self.assertTrue(self.bag(self.kiambu)["archived"])
        response = self.move(shot_id, {"bean_bag_id": self.guji})
        self.assertEqual(response.status_code, 200)
        # Put back on the archived bag it was made with.
        response = self.move(shot_id, {"bean_bag_id": self.kiambu})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["bean_bag_id"], self.kiambu)
        self.assertEqual(self.bag(self.kiambu)["used_g"], 18.0)
        self.assertEqual(self.bag(self.guji)["used_g"], 0.0)
        # Moving a shot does not make a bag active or bring it back.
        self.assertTrue(self.bag(self.kiambu)["archived"])

    def test_only_the_bag_changes_unless_the_details_are_sent_too(self):
        shot_id = self.record()
        self.assertEqual(self.move(shot_id, DETAILS).status_code, 200)
        before = self.shot(shot_id)
        moved = self.move(shot_id, {"bean_bag_id": self.guji}).get_json()
        self.assertEqual(moved, dict(before, bean_bag_id=self.guji))
        both = self.move(
            shot_id, {"bean_bag_id": self.kiambu, "dose": 19.0, "note": None}
        ).get_json()
        self.assertEqual(both["bean_bag_id"], self.kiambu)
        self.assertEqual(both["dose"], 19.0)
        self.assertNotIn("note", both)
        for key in ("bean", "grind", "rating"):
            self.assertEqual(both[key], DETAILS[key], key)
        self.assertEqual(self.bag(self.kiambu)["used_g"], 19.0)

    def test_the_details_alone_still_save_and_keep_the_bag(self):
        shot_id = self.record()
        response = self.move(shot_id, DETAILS)
        self.assertEqual(response.status_code, 200)
        saved = response.get_json()
        for key, value in DETAILS.items():
            self.assertEqual(saved[key], value, key)
        self.assertEqual(saved["bean_bag_id"], self.kiambu)

    def test_a_bad_or_unknown_bag_is_400_and_changes_nothing(self):
        shot_id = self.record(18.0)
        before = self.shot(shot_id)
        for value in BAD_BAG_IDS + (99,):
            response = self.move(shot_id, {"bean_bag_id": value, "dose": 20.0})
            self.assertEqual(response.status_code, 400, repr(value))
            self.assertIn("error", response.get_json())
        response = self.move(shot_id, {"bean_bag_id": 99})
        self.assertEqual(response.get_json(), {"error": "unknown bean bag: 99"})
        for body in ([{"bean_bag_id": self.guji}], "x", None, self.guji):
            response = self.move(shot_id, body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json(), {"error": "expected an object"})
        self.assertEqual(self.shot(shot_id), before)
        self.assertEqual(self.bag(self.kiambu)["used_g"], 18.0)
        self.assertEqual(self.bag(self.guji)["used_g"], 0.0)

    def test_an_unknown_shot_is_404(self):
        response = self.move(99, {"bean_bag_id": self.guji})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {"error": "shot not found"})
        response = self.move(99, {"bean_bag_id": None})
        self.assertEqual(response.status_code, 404)
        # An unknown bag does not turn an unknown shot into a bad request.
        response = self.move(99, {"bean_bag_id": 98})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {"error": "shot not found"})
        # A malformed id is checked first, as a malformed dose is.
        self.assertEqual(self.move(99, {"bean_bag_id": True}).status_code, 400)
        self.assertEqual(self.move(99, {"dose": True}).status_code, 400)
        # So is the rest of the edit, whatever bag it names.
        for body in (
            {"dose": True, "bean_bag_id": 98},
            {"rating": 9, "bean_bag_id": 98},
            {"colour": "red", "bean_bag_id": 98},
            {"dose": True, "bean_bag_id": self.guji},
        ):
            response = self.move(99, body)
            self.assertEqual(response.status_code, 400, body)
            self.assertIn("error", response.get_json())

    def test_the_dashboard_header_is_still_required(self):
        shot_id = self.record(18.0)
        response = self.move(shot_id, {"bean_bag_id": self.guji}, header=False)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json(), {"error": "missing dashboard header"})
        response = self.client.post(
            f"/api/shots/{shot_id}",
            json={"bean_bag_id": self.guji},
            headers={"X-Espresso-Dashboard": "0"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.shot(shot_id)["bean_bag_id"], self.kiambu)
        self.assertEqual(self.bag(self.guji)["used_g"], 0.0)

    def test_the_answer_is_still_a_shot(self):
        shot_id = self.record(18.0)
        moved = self.move(shot_id, {"bean_bag_id": self.guji}).get_json()
        jsonschema.validate(moved, SHOT_SCHEMA)
        unlinked = self.move(shot_id, {"bean_bag_id": None}).get_json()
        jsonschema.validate(unlinked, SHOT_SCHEMA)
        self.assertEqual(set(moved) - set(unlinked), {"bean_bag_id"})

    def test_the_move_survives_a_restart(self):
        moved = self.record(18.0)
        unlinked = self.record(18.5)
        self.move(moved, {"bean_bag_id": self.guji})
        self.move(unlinked, {"bean_bag_id": None})
        self.restart()
        self.assertEqual(self.shot(moved)["bean_bag_id"], self.guji)
        self.assertNotIn("bean_bag_id", self.shot(unlinked))
        self.assertEqual(self.bag(self.guji)["used_g"], 18.0)
        self.assertEqual(self.bag(self.kiambu)["used_g"], 0.0)

    def test_new_shots_still_go_to_the_bag_in_use(self):
        moved = self.record(18.0)
        self.move(moved, {"bean_bag_id": self.guji})
        self.assertEqual(self.shot(self.record())["bean_bag_id"], self.kiambu)
        self.use(self.guji)
        self.assertEqual(self.shot(self.record())["bean_bag_id"], self.guji)


class TestMoveShotOnJson(_MoveShotApi, unittest.TestCase):
    backend = JSON

    def test_only_the_bag_id_changes_in_the_file(self):
        shot_id = self.record(18.0)
        self.move(shot_id, DETAILS)
        path = self.paths[0]
        with open(path, encoding="utf-8") as handle:
            before = json.load(handle)
        self.move(shot_id, {"bean_bag_id": self.guji})
        with open(path, encoding="utf-8") as handle:
            after = json.load(handle)
        self.assertEqual(after["shots"][0].pop("bean_bag_id"), self.guji)
        self.assertEqual(before["shots"][0].pop("bean_bag_id"), self.kiambu)
        self.assertEqual(after, before)


class TestMoveShotOnSqlite(_MoveShotApi, unittest.TestCase):
    backend = SQLITE

    def rows(self):
        database = self.stores.shot_history.database
        return database.read("SELECT * FROM shots ORDER BY id")

    def test_only_the_bag_id_changes_in_the_row(self):
        shot_id = self.record(18.0)
        self.move(shot_id, DETAILS)
        before = self.rows()
        self.move(shot_id, {"bean_bag_id": self.guji})
        after = self.rows()
        self.assertEqual(len(after), 1)
        changed = [
            index
            for index, (old, new) in enumerate(zip(before[0], after[0]))
            if old != new
        ]
        self.assertEqual(len(changed), 1)
        self.assertEqual(after[0][changed[0]], self.guji)

    def test_a_move_that_can_never_be_written_is_undone(self):
        shot_id = self.record(18.0)
        connection = sqlite3.connect(
            self.stores.shot_history.database.path, isolation_level=None
        )
        try:
            connection.execute(
                "CREATE TRIGGER refuse_move BEFORE UPDATE OF bean_bag_id ON shots "
                "BEGIN SELECT RAISE(ABORT, 'refused'); END"
            )
        finally:
            connection.close()
        with mock.patch("builtins.print"):
            response = self.move(shot_id, {"bean_bag_id": self.guji})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "shot not saved"})
        self.assertEqual(self.shot(shot_id)["bean_bag_id"], self.kiambu)
        self.assertEqual(self.bag(self.kiambu)["used_g"], 18.0)
        self.assertEqual(self.bag(self.guji)["used_g"], 0.0)
        self.assertEqual(self.rows()[0][self.bag_column()], self.kiambu)

    def bag_column(self):
        names = self.stores.shot_history.database.read(
            "SELECT name FROM pragma_table_info('shots') ORDER BY cid"
        )
        return [name for (name,) in names].index("bean_bag_id")


class TestStoresUpdateShot(unittest.TestCase):
    def test_an_unknown_bag_is_refused_before_the_log_is_asked(self):
        history = mock.Mock(spec=ShotHistory)
        stores = Stores(
            history, ReferenceShots(state_path=None), BeanBags(state_path=None)
        )
        with self.assertRaises(ValueError):
            stores.update_shot(1, {"bean_bag_id": 3})
        with self.assertRaises(ValueError):
            stores.update_shot(1, {"bean_bag_id": True})
        history.update.assert_not_called()
        stores.update_shot(1, {"bean_bag_id": None})
        stores.update_shot(1, {"dose": 18.0})
        self.assertEqual(
            history.update.call_args_list,
            [mock.call(1, {"bean_bag_id": None}), mock.call(1, {"dose": 18.0})],
        )


if __name__ == "__main__":
    unittest.main()
