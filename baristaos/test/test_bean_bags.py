"""Bean bags: the store, the shots linked to a bag, and the API (#148)."""

import json
import os
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import jsonschema

from baristaos import json_store
from baristaos.bean_bags import (
    DEFAULT_LOW_SHOTS,
    DEFAULT_STATE_PATH,
    RETRY_SECONDS,
    BagError,
    BagNotFound,
    BagSaveError,
    BeanBags,
    bag_view,
    days_since_roast,
    usual_dose,
)
from baristaos.shot_history import ShotHistory
from baristaos.state_home import expand_state_path
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

ROOT = Path(__file__).resolve().parents[2]
SHOT_SCHEMA = json.loads((ROOT / "contracts" / "shot.v1.schema.json").read_text())
HEADER = {"X-Espresso-Dashboard": "1"}
TODAY = date(2026, 12, 15)
KIAMBU = {"name": "Kiambu", "weight_g": 250}


def _today():
    return TODAY


def _record(history, dose=None, seconds=27.0, ml=36.0):
    """One shot through the log, with ``dose`` saved on it afterwards."""
    history.open()
    history.sample(0.0, 9.0, 1.2, 1.5)
    history.sample(seconds, 9.0, 1.2, 1.4)
    shot = history.commit(seconds, ml)
    if dose is not None:
        history.update(shot["id"], {"dose": dose})
    return shot["id"]


def _view(beans, history, bag_id):
    usage, last_dose = history.bag_usage()
    bags = beans.public(usage, last_dose)["bags"]
    return next(bag for bag in bags if bag["id"] == bag_id)


class TestBagValidation(unittest.TestCase):
    def setUp(self):
        self.beans = BeanBags(state_path=None, today=_today)

    def assertRefused(self, fields, message, field):
        with self.assertRaises(BagError) as caught:
            self.beans.add(fields)
        self.assertEqual(str(caught.exception), message)
        self.assertEqual(caught.exception.field, field)

    def test_the_first_bag_is_active_and_the_next_is_not(self):
        first = self.beans.add(dict(KIAMBU, roaster="Square Mile"))
        second = self.beans.add({"name": "Gichathaini", "weight_g": 200})
        self.assertEqual((first, second), (1, 2))
        public = self.beans.public({}, None)
        self.assertEqual(public["active_id"], 1)
        self.assertEqual(self.beans.active_id(), 1)
        self.assertEqual([bag["id"] for bag in public["bags"]], [2, 1])
        stored = public["bags"][1]
        self.assertEqual(stored["roaster"], "Square Mile")
        self.assertIsNone(stored["roast_date"])
        self.assertIsNone(stored["open_date"])
        self.assertFalse(stored["archived"])
        self.assertEqual(stored["weight_g"], 250.0)

    def test_a_name_is_required_and_kept_short(self):
        for name in (None, "", "   ", "\t\n"):
            self.assertRefused(
                {"name": name, "weight_g": 250}, "Name is required.", "name"
            )
        self.assertRefused({"weight_g": 250}, "Name is required.", "name")
        self.assertRefused({"name": 7, "weight_g": 250}, "Name must be text.", "name")
        self.assertRefused(
            {"name": "x" * 41, "weight_g": 250},
            "Name must be at most 40 characters.",
            "name",
        )
        bag_id = self.beans.add({"name": "  Kiambu \t AA  ", "weight_g": 250})
        self.assertEqual(self.beans.public({}, None)["bags"][0]["name"], "Kiambu AA")
        self.beans.edit(bag_id, {"name": "y" * 40})

    def test_a_weight_is_required_in_grams(self):
        self.assertRefused({"name": "Kiambu"}, "Weight is required.", "weight_g")
        for weight in ("250", True, [250], {"g": 250}):
            self.assertRefused(
                {"name": "Kiambu", "weight_g": weight},
                "Weight must be a number of grams.",
                "weight_g",
            )
        # 10**400 is valid JSON, and too big for a float.
        for weight in (0, 0.9, -250, 5000.1, float("nan"), float("inf"), 10**400):
            self.assertRefused(
                {"name": "Kiambu", "weight_g": weight},
                "Weight must be from 1 to 5000 g.",
                "weight_g",
            )
        for weight, stored in ((1, 1.0), (5000, 5000.0), (250.04, 250.0)):
            bag_id = self.beans.add({"name": "Kiambu", "weight_g": weight})
            bags = self.beans.public({}, None)["bags"]
            bag = next(bag for bag in bags if bag["id"] == bag_id)
            self.assertEqual(bag["weight_g"], stored)

    def test_the_roaster_is_optional_short_text(self):
        bag_id = self.beans.add(dict(KIAMBU, roaster="   "))
        self.assertIsNone(self.beans.public({}, None)["bags"][0]["roaster"])
        self.assertRefused(dict(KIAMBU, roaster=3), "Roaster must be text.", "roaster")
        self.assertRefused(
            dict(KIAMBU, roaster="r" * 41),
            "Roaster must be at most 40 characters.",
            "roaster",
        )
        self.beans.edit(bag_id, {"roaster": " Square  Mile "})
        self.assertEqual(
            self.beans.public({}, None)["bags"][0]["roaster"], "Square Mile"
        )

    def test_dates_have_one_shape_and_a_real_day(self):
        for text in ("2026/12/03", "20261203", "2026-W49-4", "3 Dec 2026", "26-12-03"):
            self.assertRefused(
                dict(KIAMBU, roast_date=text),
                "Roast date must be a date like 2026-12-03.",
                "roast_date",
            )
        self.assertRefused(
            dict(KIAMBU, open_date=20261203),
            "Open date must be a date like 2026-12-03.",
            "open_date",
        )
        for text in ("2026-02-30", "2026-13-01", "2026-00-10"):
            self.assertRefused(
                dict(KIAMBU, roast_date=text),
                "Roast date is not a real date.",
                "roast_date",
            )
        self.assertRefused(
            dict(KIAMBU, roast_date="1999-12-31"),
            "Roast date is before 2000.",
            "roast_date",
        )
        self.beans.add(dict(KIAMBU, roast_date=" 2026-12-03 ", open_date=""))
        bag = self.beans.public({}, None)["bags"][0]
        self.assertEqual(bag["roast_date"], "2026-12-03")
        self.assertIsNone(bag["open_date"])

    def test_a_date_more_than_a_day_ahead_is_refused(self):
        # A phone a timezone ahead of the Pi may enter its own today.
        self.beans.add(dict(KIAMBU, roast_date="2026-12-16", open_date="2026-12-16"))
        self.assertRefused(
            dict(KIAMBU, roast_date="2026-12-17"),
            "Roast date is in the future.",
            "roast_date",
        )
        self.assertRefused(
            dict(KIAMBU, open_date="2027-01-01"),
            "Open date is in the future.",
            "open_date",
        )

    def test_a_clock_that_was_never_set_does_not_block_dates(self):
        beans = BeanBags(state_path=None, today=lambda: date(1970, 1, 1))
        bag_id = beans.add(dict(KIAMBU, roast_date="2026-12-03"))
        view = beans.public({}, None)["bags"][0]
        self.assertEqual(view["id"], bag_id)
        self.assertIsNone(view["days_since_roast"])

    def test_the_bag_cannot_be_opened_before_it_was_roasted(self):
        self.assertRefused(
            dict(KIAMBU, roast_date="2026-12-03", open_date="2026-12-02"),
            "Open date is before the roast date.",
            "open_date",
        )
        self.beans.add(dict(KIAMBU, roast_date="2026-12-03", open_date="2026-12-03"))

    def test_unknown_fields_and_other_shapes_are_refused(self):
        self.assertRefused(
            dict(KIAMBU, colour="brown", id=4), "Unknown fields: colour, id.", None
        )
        for body in ([KIAMBU], "Kiambu", None):
            self.assertRefused(body, "Expected an object.", None)

    def test_a_new_bag_cannot_start_archived(self):
        self.assertRefused(
            dict(KIAMBU, archived=True), "A new bag cannot start archived.", "archived"
        )
        self.assertRefused(
            dict(KIAMBU, archived="no"), "Archived must be true or false.", "archived"
        )
        self.beans.add(dict(KIAMBU, archived=False))

    def test_a_refused_bag_uses_no_id(self):
        self.assertRefused({"name": "Kiambu"}, "Weight is required.", "weight_g")
        self.assertEqual(self.beans.add(KIAMBU), 1)


class TestBagEditing(unittest.TestCase):
    def setUp(self):
        self.today = TODAY
        self.beans = BeanBags(state_path=None, today=lambda: self.today)
        self.kiambu = self.beans.add(
            dict(KIAMBU, roaster="Square Mile", roast_date="2026-12-03")
        )
        self.gicha = self.beans.add({"name": "Gichathaini", "weight_g": 200})

    def bag(self, bag_id):
        bags = self.beans.public({}, None)["bags"]
        return next(bag for bag in bags if bag["id"] == bag_id)

    def test_an_edit_changes_only_the_fields_sent(self):
        self.beans.edit(self.kiambu, {"name": "Kiambu AA", "weight_g": 340})
        bag = self.bag(self.kiambu)
        self.assertEqual(bag["name"], "Kiambu AA")
        self.assertEqual(bag["weight_g"], 340.0)
        self.assertEqual(bag["roaster"], "Square Mile")
        self.assertEqual(bag["roast_date"], "2026-12-03")

    def test_null_or_blank_clears_an_optional_field(self):
        self.beans.edit(self.kiambu, {"roaster": None, "roast_date": ""})
        bag = self.bag(self.kiambu)
        self.assertIsNone(bag["roaster"])
        self.assertIsNone(bag["roast_date"])
        self.assertIsNone(bag["days_since_roast"])

    def test_name_and_weight_cannot_be_cleared(self):
        for fields, message in (
            ({"name": None}, "Name is required."),
            ({"name": " "}, "Name is required."),
            ({"weight_g": None}, "Weight is required."),
        ):
            with self.assertRaises(BagError) as caught:
                self.beans.edit(self.kiambu, fields)
            self.assertEqual(str(caught.exception), message)
        self.assertEqual(self.bag(self.kiambu)["name"], "Kiambu")

    def test_an_unknown_bag_is_not_found(self):
        with self.assertRaises(BagNotFound):
            self.beans.edit(99, {"name": "Nope"})
        with self.assertRaises(BagNotFound):
            self.beans.select(99)

    def test_only_the_dates_sent_are_held_against_today(self):
        # Saved while the clock read the 15th, then the clock went back:
        # renaming still works, but sending the date again is checked.
        self.beans.edit(self.kiambu, {"roast_date": "2026-12-16"})
        self.today = date(2026, 12, 10)
        self.beans.edit(self.kiambu, {"name": "Kiambu AA"})
        with self.assertRaises(BagError) as caught:
            self.beans.edit(self.kiambu, {"roast_date": "2026-12-16"})
        self.assertEqual(caught.exception.field, "roast_date")

    def test_an_open_date_before_the_stored_roast_date_is_refused(self):
        with self.assertRaises(BagError) as caught:
            self.beans.edit(self.kiambu, {"open_date": "2026-12-01"})
        self.assertEqual(str(caught.exception), "Open date is before the roast date.")
        self.assertIsNone(self.bag(self.kiambu)["open_date"])
        with self.assertRaises(BagError):
            self.beans.edit(
                self.kiambu, {"roast_date": "2026-12-10", "open_date": "2026-12-09"}
            )
        self.assertEqual(self.bag(self.kiambu)["roast_date"], "2026-12-03")

    def test_archiving_the_active_bag_leaves_no_bag_active(self):
        self.assertEqual(self.beans.active_id(), self.kiambu)
        self.beans.edit(self.kiambu, {"archived": True})
        self.assertIsNone(self.beans.active_id())
        self.assertTrue(self.bag(self.kiambu)["archived"])
        self.assertIsNone(self.beans.active_public({}, None)["active"])
        # Restoring keeps it in the list but does not make it active again.
        self.beans.edit(self.kiambu, {"archived": False})
        self.assertIsNone(self.beans.active_id())
        self.beans.select(self.kiambu)
        self.assertEqual(self.beans.active_id(), self.kiambu)

    def test_archiving_another_bag_keeps_the_active_one(self):
        self.beans.edit(self.gicha, {"archived": True})
        self.assertEqual(self.beans.active_id(), self.kiambu)

    def test_select_another_bag_or_none(self):
        self.beans.select(self.gicha)
        self.assertEqual(self.beans.active_id(), self.gicha)
        active = self.beans.active_public({}, None)["active"]
        self.assertEqual(active["name"], "Gichathaini")
        self.beans.select(None)
        self.assertIsNone(self.beans.active_id())
        self.assertEqual(
            self.beans.active_public({}, None),
            {"active": None, "low_shots": DEFAULT_LOW_SHOTS},
        )

    def test_select_refuses_an_archived_bag_and_bad_ids(self):
        self.beans.edit(self.gicha, {"archived": True})
        with self.assertRaises(BagError) as caught:
            self.beans.select(self.gicha)
        self.assertEqual(
            str(caught.exception), "This bag is archived. Restore it first."
        )
        for bad in ("1", True, 0, -1, 1.0, [1]):
            with self.assertRaises(BagError) as caught:
                self.beans.select(bad)
            self.assertEqual(caught.exception.field, "id")
        self.assertEqual(self.beans.active_id(), self.kiambu)


class TestReserveIds(unittest.TestCase):
    def test_reserved_ids_are_skipped_and_never_lower_the_next(self):
        beans = BeanBags(state_path=None, today=_today)
        beans.reserve_ids([3, 0, -1, True, "9", 2])
        self.assertEqual(beans.add(KIAMBU), 4)
        beans.reserve_ids([1, 2])
        beans.reserve_ids([])
        self.assertEqual(beans.add(KIAMBU), 5)


class TestLowShots(unittest.TestCase):
    def test_the_threshold_defaults_to_three_and_is_kept_in_range(self):
        beans = BeanBags(state_path=None, today=_today)
        self.assertEqual(beans.public({}, None)["low_shots"], 3)
        for value in (0, 1, 20):
            beans.set_low_shots(value)
            self.assertEqual(beans.public({}, None)["low_shots"], value)
        for bad in (-1, 21, 2.5, True, "3", None):
            with self.assertRaises(BagError) as caught:
                beans.set_low_shots(bad)
            self.assertEqual(caught.exception.field, "low_shots")
        self.assertEqual(beans.public({}, None)["low_shots"], 20)

    def test_low_means_fewer_shots_left_than_the_threshold(self):
        bag = {"id": 1, "weight_g": 250.0}

        def low(dosed_g, low_shots, dose=18.0):
            usage = {1: {"dosed_g": dosed_g, "recent_doses": [dose]}}
            return bag_view(bag, usage, None, TODAY, low_shots)

        # 250 - 214 = 36 g: two shots of 18 g.
        self.assertEqual(low(214.0, 3)["shots_left"], 2)
        self.assertTrue(low(214.0, 3)["low"])
        self.assertFalse(low(214.0, 2)["low"])
        # 250 - 196 = 54 g: three shots, not below three.
        self.assertEqual(low(196.0, 3)["shots_left"], 3)
        self.assertFalse(low(196.0, 3)["low"])
        self.assertTrue(low(196.0, 4)["low"])
        # 0 turns the notice off, even for an empty bag.
        self.assertFalse(low(250.0, 0)["low"])
        self.assertTrue(low(250.0, 1)["low"])

    def test_no_known_dose_is_never_low(self):
        view = bag_view({"id": 1, "weight_g": 250.0}, {}, None, TODAY, 3)
        self.assertIsNone(view["usual_dose_g"])
        self.assertIsNone(view["shots_left"])
        self.assertFalse(view["low"])


class TestDaysSinceRoast(unittest.TestCase):
    def test_whole_local_days(self):
        self.assertEqual(days_since_roast("2026-12-15", TODAY), 0)
        self.assertEqual(days_since_roast("2026-12-14", TODAY), 1)
        self.assertEqual(days_since_roast("2026-12-03", TODAY), 12)

    def test_across_a_month_boundary(self):
        self.assertEqual(days_since_roast("2026-11-28", date(2026, 12, 3)), 5)
        self.assertEqual(days_since_roast("2026-01-31", date(2026, 3, 1)), 29)
        self.assertEqual(days_since_roast("2026-04-30", date(2026, 5, 1)), 1)

    def test_across_a_year_boundary(self):
        self.assertEqual(days_since_roast("2025-12-30", date(2026, 1, 2)), 3)
        self.assertEqual(days_since_roast("2026-12-31", date(2027, 1, 1)), 1)
        self.assertEqual(days_since_roast("2026-12-15", date(2027, 12, 15)), 365)

    def test_across_a_leap_day(self):
        self.assertEqual(days_since_roast("2028-02-28", date(2028, 3, 1)), 2)

    def test_without_a_roast_date_or_a_set_clock(self):
        self.assertIsNone(days_since_roast(None, TODAY))
        self.assertIsNone(days_since_roast("", TODAY))
        self.assertIsNone(days_since_roast("not a date", TODAY))
        self.assertIsNone(days_since_roast("2026-12-03", date(1970, 1, 1)))

    def test_a_roast_date_a_day_ahead_counts_as_today(self):
        self.assertEqual(days_since_roast("2026-12-16", TODAY), 0)

    def test_the_store_counts_from_its_local_today(self):
        beans = BeanBags(state_path=None, today=lambda: date(2026, 1, 2))
        beans.add(dict(KIAMBU, roast_date="2025-12-30"))
        self.assertEqual(beans.public({}, None)["bags"][0]["days_since_roast"], 3)
        self.assertEqual(beans.active_public({}, None)["active"]["days_since_roast"], 3)

    def test_the_default_today_is_the_local_date(self):
        # Two zones 25 hours apart never share a date, so UTC cannot pass.
        saved = os.environ.get("TZ")

        def restore():
            if saved is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = saved
            time.tzset()

        self.addCleanup(restore)
        seen = set()
        for zone in ("XST-14", "YST+11"):
            os.environ["TZ"] = zone
            time.tzset()
            local = time.localtime()
            today = BeanBags(state_path=None)._today()
            self.assertEqual(today, date(local.tm_year, local.tm_mon, local.tm_mday))
            seen.add(today)
        self.assertEqual(len(seen), 2)


class TestRemaining(unittest.TestCase):
    """Remaining grams come from the doses the bag's shots carry now."""

    def setUp(self):
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.beans = BeanBags(state_path=None, today=_today)
        self.history.link_bags(self.beans.active_id)
        self.bag = self.beans.add(KIAMBU)

    def view(self, bag_id=None):
        return _view(self.beans, self.history, bag_id or self.bag)

    def test_a_new_bag_has_its_whole_weight_left(self):
        view = self.view()
        self.assertEqual(view["used_g"], 0.0)
        self.assertEqual(view["remaining_g"], 250.0)
        self.assertEqual((view["dosed_shots"], view["undosed_shots"]), (0, 0))
        self.assertIsNone(view["shots_left"])

    def test_doses_added_to_shots_come_off_the_bag(self):
        for dose in (18.0, 18.0, 18.5):
            _record(self.history, dose)
        view = self.view()
        self.assertEqual(view["used_g"], 54.5)
        self.assertEqual(view["remaining_g"], 195.5)
        self.assertEqual(view["dosed_shots"], 3)

    def test_an_edited_dose_moves_the_figure_both_ways(self):
        first = _record(self.history, 18.0)
        _record(self.history, 18.0)
        self.assertEqual(self.view()["remaining_g"], 214.0)
        self.history.update(first, {"dose": 20.0})
        self.assertEqual(self.view()["remaining_g"], 212.0)
        self.history.update(first, {"dose": 16.5})
        self.assertEqual(self.view()["remaining_g"], 215.5)
        # Taking the dose off counts the shot as one without a dose.
        self.history.update(first, {"dose": None})
        view = self.view()
        self.assertEqual(view["remaining_g"], 232.0)
        self.assertEqual((view["dosed_shots"], view["undosed_shots"]), (1, 1))

    def test_a_dose_saved_later_counts_once(self):
        shot = _record(self.history)
        self.assertEqual(self.view()["remaining_g"], 250.0)
        for _ in range(3):
            self.history.update(shot, {"dose": 18.0})
        self.assertEqual(self.view()["remaining_g"], 232.0)

    def test_shots_without_a_dose_are_counted_not_subtracted(self):
        _record(self.history, 18.0)
        _record(self.history)
        _record(self.history)
        view = self.view()
        self.assertEqual(view["remaining_g"], 232.0)
        self.assertEqual(view["dosed_shots"], 1)
        self.assertEqual(view["undosed_shots"], 2)

    def test_only_the_bag_in_use_when_a_shot_opened_is_charged(self):
        _record(self.history, 18.0)
        other = self.beans.add({"name": "Gichathaini", "weight_g": 200})
        self.beans.select(other)
        _record(self.history, 20.0)
        self.beans.select(None)
        _record(self.history, 22.0)
        self.assertEqual(self.view()["remaining_g"], 232.0)
        self.assertEqual(self.view(other)["remaining_g"], 180.0)
        usage, _ = self.history.bag_usage()
        self.assertEqual(set(usage), {self.bag, other})

    def test_more_doses_than_the_bag_held_never_shows_a_negative(self):
        self.beans.edit(self.bag, {"weight_g": 30})
        _record(self.history, 18.0)
        _record(self.history, 18.0)
        view = self.view()
        self.assertEqual(view["remaining_g"], 0.0)
        self.assertEqual(view["over_g"], 6.0)
        self.assertEqual(view["shots_left"], 0)
        self.assertTrue(view["low"])
        self.beans.edit(self.bag, {"weight_g": 40})
        self.assertEqual(self.view()["over_g"], 0.0)
        self.assertEqual(self.view()["remaining_g"], 4.0)

    def test_a_dose_that_rounds_to_zero_is_refused(self):
        # 0.04 g would be saved as 0.0 g: counted as a dose while the log is
        # open, then dropped as no dose on the next start.
        shot = _record(self.history)
        # 100.04 g would round down to 100.0 g, but it is still over the top.
        for dose in (0.04, -0.04, 100.04, 10**400):
            with self.assertRaises(ValueError):
                self.history.update(shot, {"dose": dose})
        self.assertNotIn("dose", self.history.get(shot))
        self.assertEqual(self.view()["undosed_shots"], 1)
        self.history.update(shot, {"dose": 0.06})
        self.assertEqual(self.history.get(shot)["dose"], 0.1)
        self.assertEqual(self.view()["used_g"], 0.1)
        self.history.update(shot, {"dose": 100})
        self.assertEqual(self.history.get(shot)["dose"], 100.0)

    def test_an_archived_bag_still_shows_its_figures(self):
        _record(self.history, 18.0)
        self.beans.edit(self.bag, {"archived": True})
        self.assertEqual(self.view()["remaining_g"], 232.0)


class TestShotsLeft(unittest.TestCase):
    def setUp(self):
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.beans = BeanBags(state_path=None, today=_today)
        self.history.link_bags(self.beans.active_id)

    def test_from_the_average_of_the_last_five_doses(self):
        bag = self.beans.add(KIAMBU)
        for dose in (16.0, 18.0, 18.0, 18.0, 20.0, 22.0):
            _record(self.history, dose)
        view = _view(self.beans, self.history, bag)
        # 250 - 112 = 138 g at 19.2 g, the last five: 7.19 shots.
        self.assertEqual(view["remaining_g"], 138.0)
        self.assertEqual(view["usual_dose_g"], 19.2)
        self.assertEqual(view["shots_left"], 7)

    def test_from_the_last_dose_before_the_bag_has_one(self):
        old = self.beans.add({"name": "Old bag", "weight_g": 250})
        _record(self.history, 18.0)
        new = self.beans.add(KIAMBU)
        self.beans.select(new)
        _record(self.history)
        view = _view(self.beans, self.history, new)
        self.assertEqual(view["usual_dose_g"], 18.0)
        # 250 / 18 = 13.9 shots.
        self.assertEqual(view["shots_left"], 13)
        self.assertEqual(_view(self.beans, self.history, old)["shots_left"], 12)

    def test_a_whole_number_of_doses_is_not_rounded_down_by_one(self):
        bag = self.beans.add({"name": "Kiambu", "weight_g": 72})
        _record(self.history, 18.0)
        _record(self.history, 18.0)
        self.assertEqual(_view(self.beans, self.history, bag)["shots_left"], 2)
        self.beans.edit(bag, {"weight_g": 0.3 + 36})
        self.assertEqual(_view(self.beans, self.history, bag)["shots_left"], 0)

    def test_rounding_the_usual_dose_does_not_cost_a_shot(self):
        # 60.4 - 30.2 = 30.2 g at an average of 10.067 g: three shots.
        # Divided by the rounded 10.1 g it would be 2.99, so two.
        bag = self.beans.add({"name": "Kiambu", "weight_g": 60.4})
        for dose in (10.0, 10.0, 10.2):
            _record(self.history, dose)
        view = _view(self.beans, self.history, bag)
        self.assertEqual(view["remaining_g"], 30.2)
        self.assertEqual(view["usual_dose_g"], 10.1)
        self.assertEqual(view["shots_left"], 3)
        self.assertFalse(view["low"])

    def test_without_any_dose_there_is_no_estimate(self):
        bag = self.beans.add(KIAMBU)
        _record(self.history)
        view = _view(self.beans, self.history, bag)
        self.assertIsNone(view["shots_left"])
        self.assertFalse(view["low"])

    def test_the_usual_dose(self):
        self.assertEqual(usual_dose([18.0, 19.0], None), 18.5)
        self.assertEqual(usual_dose([10.0, 18.0, 18.0, 18.0, 18.0, 18.0], 9.0), 18.0)
        self.assertEqual(usual_dose([], 18.24), 18.2)
        self.assertEqual(usual_dose(None, 18.0), 18.0)
        self.assertIsNone(usual_dose([], None))
        self.assertIsNone(usual_dose([0.0], 0.0))


class TestShotLink(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "shots.json")
        self.history = ShotHistory(state_path=self.path, now=lambda: 1_700_000_000.0)
        self.addCleanup(self.history.close)

    def test_a_shot_is_linked_to_the_bag_active_when_it_opened(self):
        active = {"id": 4}
        self.history.link_bags(lambda: active["id"])
        self.history.open()
        active["id"] = 5
        self.history.sample(0.0, 9.0, 1.2, 1.5)
        shot = self.history.commit(27.0, 36.0)
        self.assertEqual(shot["bean_bag_id"], 4)
        self.assertEqual(self.history.get(shot["id"])["bean_bag_id"], 4)
        listed = self.history.list_payload()["shots"][0]
        self.assertEqual(listed["bean_bag_id"], 4)
        jsonschema.validate(self.history.get(shot["id"]), SHOT_SCHEMA)

    def test_no_bag_leaves_the_key_off(self):
        for source in (None, lambda: None, lambda: 0, lambda: "4", lambda: True):
            self.history.link_bags(source)
            shot_id = _record(self.history)
            self.assertNotIn("bean_bag_id", self.history.get(shot_id))

    def test_a_failing_bag_source_never_loses_the_shot(self):
        def broken():
            raise RuntimeError("store gone")

        self.history.link_bags(broken)
        with mock.patch("builtins.print") as printed:
            shot_id = _record(self.history, 18.0)
        self.assertNotIn("bean_bag_id", self.history.get(shot_id))
        printed.assert_any_call("Could not read the active bean bag: store gone")

    def test_the_link_is_saved_and_loads_again(self):
        self.history.link_bags(lambda: 3)
        shot_id = _record(self.history, 18.0)
        self.history.flush()
        with open(self.path, encoding="utf-8") as handle:
            stored = json.load(handle)["shots"][0]
        self.assertEqual(stored["bean_bag_id"], 3)
        reopened = ShotHistory(state_path=self.path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get(shot_id)["bean_bag_id"], 3)
        self.assertEqual(reopened.bag_usage()[0][3]["dosed_g"], 18.0)

    def test_an_old_shot_file_without_bags_still_loads(self):
        old = {
            "version": 1,
            "next_id": 3,
            "last_dose": 18.0,
            "shots": [
                {
                    "id": 1,
                    "started_at": "2026-11-16T08:42:00+00:00",
                    "seconds": 28.0,
                    "ml": 36.0,
                    "dose": 18.0,
                    "bean": "Kiambu",
                    "samples": [{"t": 0.0, "head_bar": 9.0, "flow_mls": 1.3}],
                },
                {
                    "id": 2,
                    "started_at": "2026-11-16T09:00:00+00:00",
                    "seconds": 27.0,
                    "ml": 35.0,
                    "samples": [],
                },
            ],
        }
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(old, handle)
        history = ShotHistory(state_path=self.path)
        self.addCleanup(history.close)
        self.assertEqual(history.list_payload()["count"], 2)
        for shot_id in (1, 2):
            shot = history.get(shot_id)
            self.assertNotIn("bean_bag_id", shot)
            jsonschema.validate(shot, SHOT_SCHEMA)
        self.assertEqual(history.bag_usage(), ({}, 18.0))

    def test_a_bad_bag_link_is_dropped_and_the_shot_loads(self):
        shots = []
        for shot_id, bag in enumerate((0, -2, "2", True, 2.0, None, 7), start=1):
            shots.append(
                {
                    "id": shot_id,
                    "started_at": "2026-11-16T08:42:00+00:00",
                    "seconds": 28.0,
                    "ml": 36.0,
                    "samples": [],
                    "bean_bag_id": bag,
                }
            )
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "next_id": 8, "shots": shots}, handle)
        history = ShotHistory(state_path=self.path)
        self.addCleanup(history.close)
        self.assertEqual(history.list_payload()["count"], 7)
        linked = [history.get(n).get("bean_bag_id") for n in range(1, 8)]
        self.assertEqual(linked, [None] * 6 + [7])


class TestRetiredShots(unittest.TestCase):
    """Shots that fall off the capped log still count against their bag."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "shots.json")

    def history(self, max_shots):
        history = ShotHistory(
            state_path=self.path, max_shots=max_shots, now=lambda: 1_700_000_000.0
        )
        self.addCleanup(history.close)
        history.link_bags(lambda: 1)
        return history

    def test_a_shot_leaving_the_log_keeps_its_dose_on_the_bag(self):
        history = self.history(2)
        for dose in (18.0, None, 19.0, 20.0):
            _record(history, dose)
        self.assertEqual(history.list_payload()["count"], 2)
        usage, _ = history.bag_usage()
        self.assertEqual(usage[1]["dosed_g"], 57.0)
        self.assertEqual(usage[1]["dosed_shots"], 3)
        self.assertEqual(usage[1]["undosed_shots"], 1)
        # The tally keeps the retired doses for the usual dose, oldest first.
        self.assertEqual(usage[1]["recent_doses"], [18.0, 19.0, 20.0])
        history.flush()
        with open(self.path, encoding="utf-8") as handle:
            retired = json.load(handle)["retired_bags"]
        self.assertEqual(
            retired,
            {
                "1": {
                    "dosed_g": 18.0,
                    "dosed_shots": 1,
                    "undosed_shots": 1,
                    "recent_doses": [18.0],
                }
            },
        )
        reopened = ShotHistory(state_path=self.path, max_shots=2)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.bag_usage(), history.bag_usage())

    def test_a_bag_keeps_its_usual_dose_after_its_shots_leave(self):
        # Bag 1's only shot leaves the log. Its estimate still uses its own
        # 20 g, not bag 2's 10 g, which is the last dose saved.
        source = {"id": 1}
        history = self.history(1)
        history.link_bags(lambda: source["id"])
        _record(history, 20.0)
        source["id"] = 2
        _record(history, 10.0)
        usage, last_dose = history.bag_usage()
        self.assertEqual(last_dose, 10.0)
        self.assertEqual(usage[1]["recent_doses"], [20.0])
        view = bag_view({"id": 1, "weight_g": 100.0}, usage, last_dose, TODAY, 3)
        self.assertEqual((view["remaining_g"], view["shots_left"]), (80.0, 4))

    def test_the_tally_keeps_only_the_last_five_doses(self):
        history = self.history(1)
        for dose in (14.0, 15.0, 16.0, 17.0, 18.0, 19.0, 20.0):
            _record(history, dose)
        usage, _ = history.bag_usage()
        # Five from the tally, then the one still in the log.
        self.assertEqual(usage[1]["recent_doses"], [15.0, 16.0, 17.0, 18.0, 19.0, 20.0])
        self.assertEqual(usage[1]["dosed_g"], 119.0)
        self.assertEqual(usual_dose(usage[1]["recent_doses"], None), 18.0)

    def test_a_smaller_log_on_restart_retires_the_excess(self):
        history = self.history(5)
        for dose in (18.0, 18.5, 19.0, None):
            _record(history, dose)
        before, _ = history.bag_usage()
        history.flush()
        smaller = ShotHistory(state_path=self.path, max_shots=1)
        self.addCleanup(smaller.close)
        after, _ = smaller.bag_usage()
        self.assertEqual(after[1]["dosed_g"], before[1]["dosed_g"])
        self.assertEqual(after[1]["dosed_shots"], 3)
        self.assertEqual(after[1]["undosed_shots"], 1)

    def test_bad_tally_entries_are_skipped(self):
        good = {"dosed_g": 36.0, "dosed_shots": 2, "undosed_shots": 0}
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "version": 1,
                    "next_id": 1,
                    "shots": [],
                    "retired_bags": {
                        "x": good,
                        "0": good,
                        "2": {"dosed_g": -1, "dosed_shots": 1, "undosed_shots": 0},
                        "3": {"dosed_g": 9, "dosed_shots": True, "undosed_shots": 0},
                        "4": "lots",
                        "5": good,
                        "6": {
                            "dosed_g": 10**400,
                            "dosed_shots": 1,
                            "undosed_shots": 0,
                        },
                        "7": dict(good, recent_doses=[18, "x", -1, 10**400, 19.04]),
                        "8": dict(good, recent_doses="18, 19"),
                        "9": dict(good, recent_doses=[1e308, 1e308, 0.04, 100.04, 18]),
                    },
                },
                handle,
            )
        history = ShotHistory(state_path=self.path)
        self.addCleanup(history.close)
        usage, _ = history.bag_usage()
        # An older file has no recent doses; a bad list or dose is left out.
        self.assertEqual(list(usage), [5, 7, 8, 9])
        self.assertEqual(usage[5]["dosed_g"], 36.0)
        self.assertEqual(usage[5]["recent_doses"], [])
        self.assertEqual(usage[7]["recent_doses"], [18.0, 19.0])
        self.assertEqual(usage[8]["recent_doses"], [])
        # Doses a shot could not hold are left out, so the average stays finite.
        self.assertEqual(usage[9]["recent_doses"], [18.0])

    def test_a_tally_that_is_not_an_object_is_ignored(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "shots": [], "retired_bags": [1, 2]}, handle)
        history = ShotHistory(state_path=self.path)
        self.addCleanup(history.close)
        self.assertEqual(history.bag_usage(), ({}, None))


class TestBeanPersistence(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.path = os.path.join(self.directory, "beans.json")

    def store(self):
        return BeanBags(state_path=self.path, today=_today)

    def _disk(self):
        with open(self.path, encoding="utf-8") as handle:
            return json.load(handle)

    def _backup(self):
        with open(self.path + ".bak", encoding="utf-8") as handle:
            return json.load(handle)

    def test_the_file_lives_in_the_state_folder(self):
        self.assertEqual(DEFAULT_STATE_PATH, "~/.baristaos/beans.json")
        self.assertTrue(expand_state_path(DEFAULT_STATE_PATH).endswith("beans.json"))

    def test_bags_and_settings_survive_a_restart(self):
        beans = self.store()
        first = beans.add(dict(KIAMBU, roaster="Square Mile", roast_date="2026-12-03"))
        second = beans.add({"name": "Gichathaini", "weight_g": 200})
        beans.edit(first, {"archived": True})
        beans.select(second)
        beans.set_low_shots(5)
        restarted = self.store()
        self.assertEqual(restarted.public({}, None), beans.public({}, None))
        self.assertEqual(restarted.active_id(), second)
        self.assertEqual(restarted.add({"name": "Next", "weight_g": 250}), 3)

    def test_the_file_format(self):
        beans = self.store()
        beans.add(dict(KIAMBU, roast_date="2026-12-03", open_date="2026-12-05"))
        self.assertEqual(
            self._disk(),
            {
                "version": 1,
                "next_id": 2,
                "active_id": 1,
                "low_shots": 3,
                "bags": [
                    {
                        "id": 1,
                        "name": "Kiambu",
                        "roaster": None,
                        "roast_date": "2026-12-03",
                        "weight_g": 250.0,
                        "open_date": "2026-12-05",
                        "archived": False,
                    }
                ],
            },
        )

    def test_an_unreadable_file_is_kept_aside_and_the_backup_used(self):
        beans = self.store()
        beans.add(KIAMBU)
        beans.add({"name": "Gichathaini", "weight_g": 200})
        with open(self.path, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with mock.patch("builtins.print"):
            restored = self.store()
        names = [bag["name"] for bag in restored.public({}, None)["bags"]]
        self.assertEqual(names, ["Kiambu"])
        kept = [name for name in os.listdir(self.directory) if ".corrupt-" in name]
        self.assertEqual(len(kept), 1)

    def test_bad_bags_are_skipped_and_the_rest_load(self):
        bags = [
            {"id": 1, "name": "Kiambu", "weight_g": 250, "roast_date": "03/12/2026"},
            {"id": 1, "name": "Duplicate", "weight_g": 250},
            {"id": 2, "name": "", "weight_g": 250},
            {"id": 3, "name": "No weight"},
            {"id": "4", "name": "Bad id", "weight_g": 250},
            {"id": 5, "name": "Archived", "weight_g": 250, "archived": True},
            {"id": 9, "name": "Gicha", "weight_g": 200, "roaster": 7},
            {"id": 6, "name": "Huge", "weight_g": 10**400},
            "not a bag",
        ]
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "version": 1,
                    "next_id": 2,
                    "active_id": 5,
                    "low_shots": 99,
                    "bags": bags,
                },
                handle,
            )
        beans = self.store()
        public = beans.public({}, None)
        self.assertEqual([bag["id"] for bag in public["bags"]], [9, 5, 1])
        kiambu = public["bags"][2]
        self.assertEqual(kiambu["name"], "Kiambu")
        self.assertIsNone(kiambu["roast_date"])
        self.assertIsNone(public["bags"][0]["roaster"])
        # An archived bag cannot be the active one; a bad threshold resets.
        self.assertIsNone(public["active_id"])
        self.assertEqual(public["low_shots"], 3)
        # Ids carry on past the highest one loaded.
        self.assertEqual(beans.add({"name": "New", "weight_g": 250}), 10)

    def test_an_unknown_active_bag_is_none(self):
        with open(self.path, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "active_id": 8, "bags": []}, handle)
        self.assertIsNone(self.store().active_id())

    def test_a_newer_or_wrong_file_is_not_misread(self):
        for payload in (
            {"version": 2, "bags": [{"id": 1, "name": "Kiambu", "weight_g": 250}]},
            {"version": 1, "bags": {"1": {"name": "Kiambu"}}},
            [1, 2, 3],
        ):
            with open(self.path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            with mock.patch("builtins.print"):
                beans = self.store()
            self.assertEqual(beans.public({}, None)["bags"], [])
            # The file is kept aside, never written over.
            self.assertFalse(os.path.exists(self.path))
        kept = [name for name in os.listdir(self.directory) if ".corrupt-" in name]
        self.assertEqual(len(kept), 3)

    def test_a_failed_write_keeps_the_previous_bags(self):
        beans = self.store()
        first = beans.add(KIAMBU)
        with mock.patch(
            "baristaos.bean_bags.atomic_write_json",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(BagSaveError):
                beans.add({"name": "Gichathaini", "weight_g": 200})
            with self.assertRaises(BagSaveError):
                beans.edit(first, {"name": "Renamed"})
            with self.assertRaises(BagSaveError):
                beans.select(None)
            with self.assertRaises(BagSaveError):
                beans.set_low_shots(6)
        # Memory and a restart both hold what callers heard.
        public = beans.public({}, None)
        self.assertEqual([bag["name"] for bag in public["bags"]], ["Kiambu"])
        self.assertEqual((public["active_id"], public["low_shots"]), (first, 3))
        self.assertEqual(self.store().public({}, None), public)
        # The refused bag used no id.
        self.assertEqual(beans.add({"name": "Gichathaini", "weight_g": 200}), 2)

    def test_a_write_that_fails_after_the_rename_stands(self):
        beans = self.store()
        beans.add(KIAMBU)
        with mock.patch(
            "baristaos.json_store._fsync_directory",
            side_effect=OSError("I/O error"),
        ), mock.patch("builtins.print") as printed:
            beans.set_low_shots(5)
        self.assertEqual(printed.call_count, 1)
        self.assertEqual(beans.public({}, None)["low_shots"], 5)
        self.assertEqual(self.store().public({}, None)["low_shots"], 5)

    def test_a_failed_write_that_cannot_be_read_back_is_written_again(self):
        # The rename may or may not have happened: the previous bags are
        # put back on disk, so a restart loads what the caller heard.
        # The refused change is not rotated into the .bak on the way, or a
        # later recovery from the .bak would bring it back.
        beans = self.store()
        beans.add(KIAMBU)
        real_write = json_store.atomic_write_json
        calls = []

        def write_then_fail(path, payload, keep_backup=True):
            calls.append(keep_backup)
            real_write(path, payload, keep_backup=keep_backup)
            if len(calls) == 1:
                raise OSError("I/O error")

        with mock.patch(
            "baristaos.bean_bags.atomic_write_json", side_effect=write_then_fail
        ), mock.patch(
            "baristaos.bean_bags.load_json", side_effect=OSError("I/O error")
        ):
            with self.assertRaises(BagSaveError):
                beans.set_low_shots(7)
        self.assertEqual(calls, [True, False])
        self.assertEqual(self._disk()["low_shots"], 3)
        self.assertEqual(self._backup()["low_shots"], 3)
        self.assertEqual(beans.public({}, None)["low_shots"], 3)

    def test_a_file_that_is_not_json_after_a_failed_write_is_kept_aside(self):
        beans = self.store()
        beans.add(KIAMBU)

        def garble(path, payload, keep_backup=True):
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{half")
            raise OSError("I/O error")

        with mock.patch(
            "baristaos.bean_bags.atomic_write_json", side_effect=garble
        ), mock.patch("builtins.print"):
            with self.assertRaises(BagSaveError):
                beans.set_low_shots(7)
        kept = [name for name in os.listdir(self.directory) if ".corrupt-" in name]
        self.assertEqual(len(kept), 1)

    def test_a_failing_disk_is_retried_on_a_later_read(self):
        beans = self.store()
        beans.add(KIAMBU)
        real_write = json_store.atomic_write_json
        calls = []

        def land_then_fail(path, payload, keep_backup=True):
            calls.append(keep_backup)
            if len(calls) == 1:
                # The refused change reaches the disk, then the write fails.
                real_write(path, payload, keep_backup=keep_backup)
            raise OSError("I/O error")

        with mock.patch(
            "baristaos.bean_bags.atomic_write_json", side_effect=land_then_fail
        ), mock.patch(
            "baristaos.bean_bags.load_json", side_effect=OSError("I/O error")
        ), mock.patch(
            "builtins.print"
        ) as printed:
            with self.assertRaises(BagSaveError):
                beans.set_low_shots(7)
            # The write, then putting the previous bags back: both failed.
            self.assertEqual(len(calls), 2)
            self.assertEqual(self._disk()["low_shots"], 7)
            beans.active_public({}, None)
            self.assertEqual(len(calls), 3)
            self.assertEqual(printed.call_count, 1)
            # Not again on every poll: only after RETRY_SECONDS.
            beans.active_public({}, None)
            beans.public({}, None)
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls, [True, False, False])
            self.assertTrue(beans._unsaved)
        self.assertEqual(self._disk()["low_shots"], 7)
        later = time.monotonic() + RETRY_SECONDS + 1
        with mock.patch("baristaos.bean_bags.time.monotonic", return_value=later):
            beans.public({}, None)
        # The due read put the bags the caller heard back on disk, and the
        # refused change never reached the .bak.
        self.assertEqual(self._disk()["low_shots"], 3)
        self.assertEqual(self._backup()["low_shots"], 3)
        self.assertFalse(beans._unsaved)

    def test_new_shots_see_a_bag_only_once_it_is_saved(self):
        beans = self.store()
        first = beans.add(KIAMBU)
        second = beans.add({"name": "Gichathaini", "weight_g": 200})
        seen = []

        def failing_write(path, payload, keep_backup=True):
            # What the render loop would read while the write is under way.
            seen.append(beans.active_id())
            raise OSError("disk full")

        with mock.patch(
            "baristaos.bean_bags.atomic_write_json", side_effect=failing_write
        ):
            for change in (
                lambda: beans.select(second),
                lambda: beans.edit(first, {"archived": True}),
                lambda: beans.select(None),
            ):
                with self.assertRaises(BagSaveError):
                    change()
        self.assertEqual(seen, [first, first, first])
        self.assertEqual(beans.active_id(), first)
        real_write = json_store.atomic_write_json

        def watched_write(path, payload, keep_backup=True):
            seen.append(beans.active_id())
            real_write(path, payload, keep_backup=keep_backup)

        seen.clear()
        with mock.patch(
            "baristaos.bean_bags.atomic_write_json", side_effect=watched_write
        ):
            beans.select(second)
        # Under way: still the saved one. Once saved: the new one.
        self.assertEqual(seen, [first])
        self.assertEqual(beans.active_id(), second)

    def test_a_first_bag_that_is_not_saved_is_never_active(self):
        beans = self.store()
        with mock.patch(
            "baristaos.bean_bags.atomic_write_json",
            side_effect=OSError("disk full"),
        ):
            with self.assertRaises(BagSaveError):
                beans.add(KIAMBU)
        self.assertIsNone(beans.active_id())
        self.assertEqual(beans.add(KIAMBU), 1)
        self.assertEqual(beans.active_id(), 1)

    def test_the_same_choice_again_writes_nothing(self):
        beans = self.store()
        beans.add(KIAMBU)
        with mock.patch("baristaos.bean_bags.atomic_write_json") as write:
            beans.select(1)
            beans.set_low_shots(3)
        write.assert_not_called()

    def test_in_memory_store_writes_nothing(self):
        beans = BeanBags(state_path=None, today=_today)
        with mock.patch("baristaos.bean_bags.atomic_write_json") as write:
            beans.add(KIAMBU)
            beans.select(None)
        write.assert_not_called()


class TestBeansApi(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        self.beans = BeanBags(
            state_path=os.path.join(directory.name, "beans.json"), today=_today
        )
        self.server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=self.history,
            beans=self.beans,
        )
        self.client = self.server.app.test_client()

    def post(self, path, body, header=True):
        return self.client.post(path, json=body, headers=HEADER if header else {})

    def test_an_empty_list(self):
        response = self.client.get("/api/beans")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(), {"bags": [], "active_id": None, "low_shots": 3}
        )

    def test_every_write_needs_the_dashboard_header(self):
        self.post("/api/beans", KIAMBU)
        for path, body in (
            ("/api/beans", KIAMBU),
            ("/api/beans/1", {"name": "Renamed"}),
            ("/api/beans/active", {"id": None}),
            ("/api/beans/settings", {"low_shots": 5}),
        ):
            response = self.post(path, body, header=False)
            self.assertEqual(response.status_code, 403, path)
            self.assertEqual(response.get_json(), {"error": "missing dashboard header"})
            response = self.client.post(
                path, json=body, headers={"X-Espresso-Dashboard": "0"}
            )
            self.assertEqual(response.status_code, 403, path)
        public = self.client.get("/api/beans").get_json()
        self.assertEqual(len(public["bags"]), 1)
        self.assertEqual(public["bags"][0]["name"], "Kiambu")
        self.assertEqual((public["active_id"], public["low_shots"]), (1, 3))

    def test_add_edit_select_and_settings(self):
        response = self.post("/api/beans", dict(KIAMBU, roast_date="2026-12-03"))
        self.assertEqual(response.status_code, 201)
        body = response.get_json()
        self.assertEqual(body["active_id"], 1)
        self.assertEqual(body["bags"][0]["days_since_roast"], 12)
        self.assertEqual(body["bags"][0]["remaining_g"], 250.0)
        self.assertEqual(
            self.post("/api/beans", {"name": "Gicha", "weight_g": 200}).status_code,
            201,
        )
        response = self.post("/api/beans/2", {"roaster": "Kawa"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["bags"][0]["roaster"], "Kawa")
        response = self.post("/api/beans/active", {"id": 2})
        self.assertEqual(response.get_json()["active_id"], 2)
        response = self.post("/api/beans/active", {"id": None})
        self.assertIsNone(response.get_json()["active_id"])
        response = self.post("/api/beans/settings", {"low_shots": 5})
        self.assertEqual(response.get_json()["low_shots"], 5)
        response = self.post("/api/beans/1", {"archived": True})
        self.assertTrue(response.get_json()["bags"][1]["archived"])

    def test_a_bad_field_answers_400_with_its_name(self):
        response = self.post("/api/beans", {"name": "Kiambu", "weight_g": 9000})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json(),
            {"error": "Weight must be from 1 to 5000 g.", "field": "weight_g"},
        )
        response = self.post("/api/beans", dict(KIAMBU, colour="brown"))
        self.assertEqual(response.get_json(), {"error": "Unknown fields: colour."})
        for body in ([KIAMBU], "Kiambu", None):
            response = self.post("/api/beans", body)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.get_json(), {"error": "expected an object"})
        self.assertEqual(self.client.get("/api/beans").get_json()["bags"], [])

    def test_select_and_settings_take_one_key(self):
        self.post("/api/beans", KIAMBU)
        self.post("/api/beans/1", {"archived": True})
        for body in ({}, {"id": 1, "low_shots": 2}, {"bag": 1}):
            response = self.post("/api/beans/active", body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json()["field"], "id")
        response = self.post("/api/beans/active", {"id": 1})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"], "This bag is archived. Restore it first."
        )
        for body in ({}, {"low_shots": 50}, {"low_shots": 2, "id": 1}):
            response = self.post("/api/beans/settings", body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.get_json()["field"], "low_shots")

    def test_an_unknown_bag_is_404(self):
        for path, body in (
            ("/api/beans/9", {"name": "Nope"}),
            ("/api/beans/active", {"id": 9}),
        ):
            response = self.post(path, body)
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response.get_json(), {"error": "bag not found"})

    def test_a_failed_save_is_503_and_changes_nothing(self):
        self.post("/api/beans", KIAMBU)
        with mock.patch(
            "baristaos.bean_bags.atomic_write_json",
            side_effect=OSError("disk full"),
        ), mock.patch("builtins.print"):
            response = self.post("/api/beans", {"name": "Gicha", "weight_g": 200})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "beans not saved"})
        self.assertEqual(len(self.client.get("/api/beans").get_json()["bags"]), 1)

    def test_status_shows_the_active_bag_and_follows_edited_doses(self):
        self.assertEqual(
            self.server.status_payload()["beans"], {"active": None, "low_shots": 3}
        )
        self.post("/api/beans", dict(KIAMBU, roast_date="2026-12-03"))
        first = _record(self.history)
        _record(self.history)
        response = self.client.get(f"/api/shots/{first}")
        self.assertEqual(response.get_json()["bean_bag_id"], 1)
        active = self.server.status_payload()["beans"]["active"]
        self.assertEqual(active["remaining_g"], 250.0)
        self.assertEqual(active["undosed_shots"], 2)
        response = self.post(f"/api/shots/{first}", {"dose": 18.0})
        self.assertEqual(response.status_code, 200)
        active = self.server.status_payload()["beans"]["active"]
        self.assertEqual(active["remaining_g"], 232.0)
        self.assertEqual(active["undosed_shots"], 1)
        self.assertEqual(active["shots_left"], 12)
        self.post(f"/api/shots/{first}", {"dose": 20.0})
        active = self.server.status_payload()["beans"]["active"]
        self.assertEqual(active["remaining_g"], 230.0)

    def test_ids_still_used_by_shots_are_not_given_to_a_new_bag(self):
        # beans.json came back from its .bak without bag 5, but the shot
        # log still links shots to it: a new bag must not take them over.
        history = ShotHistory(state_path=None, now=lambda: 1_700_000_000.0)
        history.link_bags(lambda: 5)
        _record(history, 18.0)
        beans = BeanBags(state_path=None, today=_today)
        server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
            beans=beans,
        )
        response = server.app.test_client().post(
            "/api/beans", json=KIAMBU, headers=HEADER
        )
        self.assertEqual(response.status_code, 201)
        bag = response.get_json()["bags"][0]
        self.assertEqual(bag["id"], 6)
        self.assertEqual(bag["remaining_g"], 250.0)

    def test_the_server_links_new_shots_to_the_active_bag(self):
        shot = _record(self.history)
        self.assertNotIn("bean_bag_id", self.history.get(shot))
        self.post("/api/beans", KIAMBU)
        shot = _record(self.history)
        self.assertEqual(self.history.get(shot)["bean_bag_id"], 1)
        self.post("/api/beans/active", {"id": None})
        shot = _record(self.history)
        self.assertNotIn("bean_bag_id", self.history.get(shot))

    def test_the_low_bag_notice_follows_the_threshold(self):
        self.post("/api/beans", {"name": "Kiambu", "weight_g": 60})
        for _ in range(2):
            _record(self.history, 18.0)
        # 24 g left at 18 g a shot: one shot.
        status = self.server.status_payload()
        self.assertEqual(status["beans"]["active"]["shots_left"], 1)
        self.assertTrue(status["beans"]["active"]["low"])
        # The tank warning is its own and is not touched by the bag.
        self.assertFalse(status["tank"]["low"])
        self.post("/api/beans/settings", {"low_shots": 1})
        self.assertFalse(self.server.status_payload()["beans"]["active"]["low"])
        self.post("/api/beans/settings", {"low_shots": 0})
        self.assertFalse(self.server.status_payload()["beans"]["active"]["low"])


if __name__ == "__main__":
    unittest.main()
