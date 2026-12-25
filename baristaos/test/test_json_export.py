"""The SQLite stores exported back to the previous release's JSON files."""

import contextlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from baristaos import json_export, storage
from baristaos.bean_bags import RECENT_DOSES, BeanBags
from baristaos.json_export import ExportError, export_json
from baristaos.reference_shots import ReferenceShots
from baristaos.shot_history import ShotHistory
from baristaos.sqlite_store import (
    APPLICATION_ID,
    SCHEMA_VERSION,
    DatabaseFile,
    SqliteShotHistory,
)
from baristaos.test.test_main_import import CLEARED
from baristaos.test.test_product_language import FORBIDDEN
from baristaos.test.test_sqlite_store import NOW, record, rich_shot

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2027, 1, 15)
NAMES = ("shot_history.json", "reference_shots.json", "beans.json")
SIM_NAMES = tuple("sim_" + name for name in NAMES)


def snapshot(folder):
    """Each file's bytes, mode and modification time, by name."""
    found = {}
    for entry in sorted(os.listdir(folder)):
        path = os.path.join(folder, entry)
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                info = os.stat(path)
                found[entry] = (handle.read(), info.st_mode, info.st_mtime_ns)
    return found


def trimmed(usage):
    """Bag usage with the last few doses only: SQLite reads no more."""
    return {
        bag_id: dict(entry, recent_doses=entry["recent_doses"][-RECENT_DOSES:])
        for bag_id, entry in usage.items()
    }


class Folder(unittest.TestCase):
    """A state folder with the JSON paths the settings name, and its database."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = scratch.name
        self.state = os.path.join(self.dir, "state")
        os.makedirs(self.state)
        self.paths = tuple(os.path.join(self.state, name) for name in NAMES)
        self.database = storage.database_path(self.paths[0], sim=False)

    def stores(self, sim=False):
        stores = storage.open_stores(
            storage.SQLITE, *self.paths, sim=sim, channeling=None
        )
        self.addCleanup(stores.close)
        stores.shot_history._now = lambda: NOW
        stores.beans._today = lambda: TODAY
        stores.shot_history.link_bags(stores.beans.active_id)
        return stores

    def export(self, folder=None, database=None):
        return export_json(
            database or self.database,
            folder or os.path.join(self.dir, "export"),
            *self.paths,
        )

    def json_stores(self, folder, max_shots=ShotHistory.MAX_SHOTS, names=NAMES):
        history = ShotHistory(
            state_path=os.path.join(folder, names[0]),
            max_shots=max_shots,
            now=lambda: NOW,
        )
        self.addCleanup(history.close)
        references = ReferenceShots(state_path=os.path.join(folder, names[1]))
        beans = BeanBags(state_path=os.path.join(folder, names[2]), today=lambda: TODAY)
        return history, references, beans

    def execute(self, *statements):
        connection = sqlite3.connect(self.database, isolation_level=None)
        try:
            for statement in statements:
                connection.execute(statement)
        finally:
            connection.close()

    def fill(self, stores):
        """Shots, references and bags with every kind of value a file holds."""
        beans = stores.beans
        kiambu = beans.add(
            {
                "name": "Kiambu",
                "roaster": "Hill Roasters",
                "roast_date": "2027-01-02",
                "weight_g": 250,
                "open_date": "2027-01-05",
            }
        )
        beans.select(kiambu)
        history = stores.shot_history
        # A null reading in each channel, and filled points over a stall.
        rich = rich_shot(history)
        history.update(
            rich["id"],
            {
                "dose": 18.5,
                "bean": "Kiambu",
                "grind": "2.5",
                "note": "Sweet, a little sharp",
                "rating": 4,
            },
        )
        plain = record(history)
        history.update(plain["id"], {"dose": 18.0})
        old = beans.add({"name": "Old bag", "weight_g": 500})
        beans.select(old)
        undosed = record(history, seconds=31.0, ml=40.0)
        beans.edit(old, {"archived": True})
        beans.select(kiambu)
        beans.set_low_shots(5)
        no_bag = beans.add({"name": "Decaf", "weight_g": 200})
        beans.select(None)
        loose = record(history)
        history.update(loose["id"], {"bean": "Decaf", "dose": 17.0})
        stores.references.set(rich["id"], "Kiambu")
        stores.references.set(plain["id"], None)
        stores.references.set_live_overlay(False)
        history.flush()
        # SQLite never adds to the tally, but keeps one it was given.
        self.execute(
            "INSERT INTO retired_bags VALUES "
            f"({kiambu}, 54.5, 3, 1, '[18.0, 18.5, 18.0]')"
        )
        return {
            "rich": rich["id"],
            "plain": plain["id"],
            "undosed": undosed["id"],
            "loose": loose["id"],
            "bags": (kiambu, old, no_bag),
        }

    def held(self, stores):
        """What the SQLite stores serve, read back after a fresh open."""
        history = stores.shot_history
        ids = [shot["id"] for shot in history.list_payload()["shots"]]
        usage, last_dose = history.bag_usage()
        return {
            "shots": {shot_id: history.get(shot_id) for shot_id in ids},
            "list": history.list_payload(),
            "usage": trimmed(usage),
            "last_dose": last_dose,
            "next_id": history._next_id,
            "references": stores.references.current(),
            "bags": stores.beans.public(usage, last_dose),
            "bag_state": stores.beans._state_locked(),
        }

    def loaded(self, history, references, beans):
        """The same, from the JSON stores that loaded the export."""
        ids = [shot["id"] for shot in history.list_payload()["shots"]]
        usage, last_dose = history.bag_usage()
        return {
            "shots": {shot_id: history.get(shot_id) for shot_id in ids},
            "list": history.list_payload(),
            "usage": trimmed(usage),
            "last_dose": last_dose,
            "next_id": history._next_id,
            "references": references.current(),
            "bags": beans.public(usage, last_dose),
            "bag_state": beans._state_locked(),
        }


class TestRoundTrip(Folder):
    def test_the_json_backend_loads_what_sqlite_held(self):
        stores = self.stores()
        made = self.fill(stores)
        stores.close()
        # Read back from the database, as the dashboard would after a start.
        reopened = self.stores()
        expected = self.held(reopened)
        reopened.close()

        result = self.export()
        loaded = self.loaded(*self.json_stores(result.folder))

        self.assertEqual(loaded, expected)
        self.assertEqual(result.shot_log.count, 4)
        self.assertEqual(result.references.count, 2)
        self.assertEqual(result.beans.count, 3)
        self.assertEqual(result.skipped, 0)
        # The values the issue names are there, not only equal.
        rich = loaded["shots"][made["rich"]]
        self.assertTrue(any(point.get("filled") for point in rich["samples"]))
        self.assertIn(None, [point["head_bar"] for point in rich["samples"]])
        self.assertIn(None, [point["flow_mls"] for point in rich["samples"]])
        self.assertEqual(rich["note"], "Sweet, a little sharp")
        self.assertEqual(rich["grind"], "2.5")
        self.assertEqual(rich["rating"], 4)
        self.assertEqual(rich["bean_bag_id"], made["bags"][0])
        self.assertNotIn("bean_bag_id", loaded["shots"][made["loose"]])
        self.assertEqual(loaded["list"]["last_bean"], "Decaf")
        self.assertEqual(loaded["last_dose"], 17.0)
        kiambu = loaded["usage"][made["bags"][0]]
        # The tally (54.5 g) and the two dosed shots on the bag.
        self.assertEqual(kiambu["dosed_g"], 91.0)
        self.assertEqual(kiambu["undosed_shots"], 1)
        self.assertEqual(
            loaded["references"],
            {
                "beans": {"kiambu": made["rich"]},
                "default": made["plain"],
                "live_overlay": False,
            },
        )
        self.assertEqual(loaded["bag_state"][1:], (4, None, 5))

    def test_the_files_are_in_the_previous_releases_format(self):
        stores = self.stores()
        self.fill(stores)
        stores.close()
        result = self.export()
        history, references, beans = self.json_stores(result.folder)

        with open(result.shot_log.path, encoding="utf-8") as handle:
            text = handle.read()
        # The very text the JSON log writes when it saves what it loaded.
        with history._lock:
            self.assertEqual(text, history._snapshot_locked() + "\n")
        payload = json.loads(text)
        self.assertEqual(
            list(payload),
            ["version", "next_id", "shots", "last_dose", "last_bean", "retired_bags"],
        )
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["next_id"], 5)
        self.assertEqual(
            payload["retired_bags"],
            {
                "1": {
                    "dosed_g": 54.5,
                    "dosed_shots": 3,
                    "undosed_shots": 1,
                    "recent_doses": [18.0, 18.5, 18.0],
                }
            },
        )
        for shot in payload["shots"]:
            # Derived flags are worked out when served, never stored.
            self.assertNotIn("volume_suspect", shot)
            self.assertNotIn("possible_channeling", shot)

        with open(result.references.path, encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertEqual(saved, {"version": 1, **references.current()})
        with open(result.beans.path, encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertEqual(saved, beans._file_payload_locked())
        for exported in result.files:
            mode = stat.S_IMODE(os.stat(exported.path).st_mode)
            self.assertEqual(mode & 0o077, 0, exported.path)

    def test_an_empty_database_exports_empty_stores(self):
        self.stores().close()
        result = self.export()
        self.assertEqual(sorted(os.listdir(result.folder)), sorted(NAMES))
        history, references, beans = self.json_stores(result.folder)
        self.assertTrue(history.loaded)
        self.assertEqual(history.list_payload(), {"count": 0, "shots": []})
        self.assertEqual(history.bag_usage(), ({}, None))
        self.assertEqual(
            references.current(),
            {"beans": {}, "default": None, "live_overlay": True},
        )
        self.assertEqual(beans.public({}, None)["bags"], [])
        with open(result.shot_log.path, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), '{"version":1,"next_id":1,"shots":[]}\n')
        self.assertEqual([exported.count for exported in result.files], [0, 0, 0])

    def test_every_shot_is_written_past_the_previous_releases_cap(self):
        stores = self.stores()
        bag = stores.beans.add({"name": "Kiambu", "weight_g": 5000})
        stores.beans.select(bag)
        history = stores.shot_history
        total = ShotHistory.MAX_SHOTS + 5
        for number in range(total):
            shot = record(history, seconds=25.0, ml=30.0, wait=False)
            history.update(shot["id"], {"dose": 18.0 if number % 2 else 18.5})
        history.flush(timeout=60.0)
        expected_usage = trimmed(history.bag_usage()[0])
        stores.close()

        result = self.export()
        self.assertEqual(result.shot_log.count, total)
        self.assertTrue(result.past_previous_cap)
        with open(result.shot_log.path, encoding="utf-8") as handle:
            ids = [shot["id"] for shot in json.load(handle)["shots"]]
        self.assertEqual(ids, list(range(1, total + 1)))
        # The previous release keeps the newest 200 and counts the doses of
        # the rest in the bag's tally, so the bag's total does not jump.
        loaded, _, _ = self.json_stores(result.folder)
        self.assertEqual(loaded.list_payload()["count"], ShotHistory.MAX_SHOTS)
        self.assertEqual(trimmed(loaded.bag_usage()[0]), expected_usage)
        # The export trims nothing.
        reopened = self.stores()
        self.assertEqual(reopened.shot_history.list_payload()["count"], total)

    def test_a_shot_the_store_cannot_read_is_left_out_and_counted(self):
        stores = self.stores()
        kept = record(stores.shot_history)
        stores.close()
        self.execute(
            "INSERT INTO shots (id, started_at, seconds, ml, clock_synced, "
            "simulated, samples_json) VALUES (7, '2027-01-15T10:00:00+00:00', "
            "-1, 30, 1, 0, '[]')",
            "INSERT INTO shots (id, started_at, seconds, ml, clock_synced, "
            "simulated, samples_json) VALUES (8, '2027-01-15T10:05:00+00:00', "
            "25, 30, 1, 0, 'not a curve')",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            result = self.export()
        self.assertEqual(result.skipped, 1)
        history, _, _ = self.json_stores(result.folder)
        self.assertEqual(
            [shot["id"] for shot in history.list_payload()["shots"]], [8, kept["id"]]
        )
        self.assertEqual(history.get(8)["samples"], [])
        # Above every row, the unreadable one included, as in SQLite.
        self.assertEqual(history._next_id, 9)


class TestLeavesEverythingElseAlone(Folder):
    def old_files(self):
        """The previous release's files as an upgrade left them."""
        contents = {
            "shot_history.json": '{"version":1,"next_id":3,"shots":[]}\n',
            "shot_history.json.bak": '{"version":1,"next_id":2,"shots":[]}\n',
            "reference_shots.json": '{"version":1,"beans":{},"default":null}\n',
            "beans.json": '{"version":1,"next_id":1,"bags":[]}\n',
            "visualizer.json": '{"username":"barista","password":"secret"}\n',
        }
        for name, text in contents.items():
            path = os.path.join(self.state, name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.chmod(path, 0o600)

    def test_old_json_files_and_visualizer_json_are_left_as_they_were(self):
        self.old_files()
        stores = self.stores()
        self.fill(stores)
        stores.close()
        before = snapshot(self.state)
        self.assertIn("visualizer.json", before)

        # The default folder is beside the database, with the old files.
        folder = json_export.default_folder(self.database, datetime(2027, 1, 15, 9))
        self.assertEqual(
            folder, os.path.join(self.state, "json-export-20270115-090000")
        )
        result = self.export(folder)

        self.assertEqual(snapshot(self.state), before)
        self.assertEqual(sorted(os.listdir(result.folder)), sorted(NAMES))
        self.assertNotIn("visualizer.json", os.listdir(result.folder))
        self.assertEqual(
            sorted(os.listdir(self.state)),
            sorted(list(before) + [os.path.basename(folder)]),
        )
        for exported, path in zip(result.files, self.paths):
            self.assertEqual(exported.rollback_path, path)

    def test_the_database_is_left_as_it_was(self):
        stores = self.stores()
        self.fill(stores)
        stores.close()
        with open(self.database, "rb") as handle:
            before = handle.read()
        self.export()
        with open(self.database, "rb") as handle:
            self.assertEqual(handle.read(), before)
        for suffix in ("-wal", "-shm"):
            self.assertFalse(os.path.exists(self.database + suffix), suffix)
        self.assertEqual(stat.S_IMODE(os.stat(self.database).st_mode), 0o600)
        # And the service opens it again as before.
        self.assertEqual(self.stores().shot_history.list_payload()["count"], 4)

    def crash_after_writing(self, *statements):
        """A process that commits to the -wal and dies without closing, as a
        service that did not stop cleanly does."""
        script = (
            "import os, sqlite3\n"
            f"c = sqlite3.connect({self.database!r}, isolation_level=None)\n"
            "c.execute('PRAGMA wal_autocheckpoint = 0')\n"
            + "".join(f"c.execute({statement!r})\n" for statement in statements)
            + "os._exit(0)\n"
        )
        subprocess.run([sys.executable, "-c", script], check=True, timeout=60)
        self.assertGreater(os.path.getsize(self.database + "-wal"), 0)

    def database_files(self):
        found = {}
        for suffix in ("", "-wal", "-shm"):
            with open(self.database + suffix, "rb") as handle:
                found[suffix] = handle.read()
        return found

    @unittest.skipUnless(
        hasattr(sqlite3.Connection, "setconfig"), "Connection.setconfig: 3.12+"
    )
    def test_a_wal_left_with_changes_is_read_and_left_as_it_was(self):
        stores = self.stores()
        self.fill(stores)
        stores.close()
        self.crash_after_writing(
            "DELETE FROM shots WHERE id = (SELECT MIN(id) FROM shots)"
        )
        before = self.database_files()
        result = self.export()
        # The change in the -wal is in the export, and no file changed.
        self.assertEqual(result.shot_log.count, 3)
        self.assertEqual(self.database_files(), before)

    def test_without_setconfig_a_wal_with_changes_is_refused_unopened(self):
        """Python 3.11 cannot keep the -wal as it is, so it does not open it."""
        stores = self.stores()
        self.fill(stores)
        stores.close()
        self.crash_after_writing("DELETE FROM shots WHERE id = 1")
        before = self.database_files()
        with mock.patch.object(json_export, "_can_keep_wal", return_value=False):
            with self.assertRaises(ExportError) as caught:
                self.export()
        message = str(caught.exception)
        self.assertIn("did not stop cleanly", message)
        self.assertIn("sudo systemctl stop baristaos", message)
        self.assertIn("sudo systemctl start baristaos", message)
        self.assertIn("Nothing was written", message)
        self.assertNotRegex(message, FORBIDDEN)
        self.assertEqual(self.database_files(), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

    @unittest.skipUnless(
        hasattr(sqlite3.Connection, "setconfig"), "Connection.setconfig: 3.12+"
    )
    def test_a_wal_refused_under_the_lock_is_left_as_it_was(self):
        self.stores().close()
        check = DatabaseFile.check_before_open
        crashed = {}

        def then_a_newer_release_crashed(source):
            check(source)
            self.crash_after_writing(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            crashed.update(self.database_files())

        with mock.patch.object(
            DatabaseFile, "check_before_open", then_a_newer_release_crashed
        ):
            with self.assertRaises(ExportError) as caught:
                self.export()
        self.assertIn("from a newer release", str(caught.exception))
        # The newer release's -wal is not folded into the file it refused.
        self.assertEqual(self.database_files(), crashed)
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

    def test_a_folder_that_exists_is_refused_and_left_as_it_was(self):
        self.old_files()
        self.stores().close()
        before = snapshot(self.state)
        existing_file = os.path.join(self.dir, "a file")
        with open(existing_file, "w", encoding="utf-8") as handle:
            handle.write("keep me\n")
        empty = os.path.join(self.dir, "empty")
        os.mkdir(empty)
        link = os.path.join(self.dir, "link")
        os.symlink(self.state, link)
        for folder in (self.state, existing_file, empty, link):
            with self.subTest(folder):
                with self.assertRaises(ExportError) as caught:
                    self.export(folder)
                self.assertIn("already exists", str(caught.exception))
        self.assertEqual(snapshot(self.state), before)
        self.assertEqual(os.listdir(empty), [])
        with open(existing_file, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "keep me\n")

    def test_json_files_with_one_name_get_their_setting_in_front(self):
        self.stores().close()
        elsewhere = os.path.join(self.dir, "elsewhere", "shot_history.json")
        result = export_json(
            self.database,
            os.path.join(self.dir, "export"),
            self.paths[0],
            elsewhere,
            self.paths[2],
        )
        renamed = "REFERENCE_SHOTS_STATE-shot_history.json"
        self.assertEqual(
            sorted(os.listdir(result.folder)),
            sorted(["shot_history.json", renamed, "beans.json"]),
        )
        self.assertEqual(result.references.path, os.path.join(result.folder, renamed))
        self.assertEqual(result.references.rollback_path, elsewhere)
        self.assertEqual(result.shot_log.rollback_path, self.paths[0])
        with open(result.references.path, encoding="utf-8") as handle:
            self.assertIn("default", json.load(handle))

    def test_a_file_name_taken_even_with_the_setting_in_front_is_refused(self):
        self.stores().close()
        with self.assertRaises(ExportError) as caught:
            export_json(
                self.database,
                os.path.join(self.dir, "export"),
                os.path.join(self.state, "BEAN_BAGS_STATE-bags.json"),
                os.path.join(self.state, "bags.json"),
                os.path.join(self.dir, "elsewhere", "bags.json"),
            )
        self.assertIn("BEAN_BAGS_STATE gives a file name", str(caught.exception))
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

    def test_relative_settings_are_reported_as_absolute_paths(self):
        self.stores().close()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        relative = [os.path.join("state", name) for name in NAMES]
        result = export_json(self.database, "export", *relative)
        self.assertEqual(result.folder, os.path.join(os.getcwd(), "export"))
        for exported, name in zip(result.files, relative):
            self.assertEqual(exported.rollback_path, os.path.join(os.getcwd(), name))

    def test_a_destination_through_a_link_keeps_its_dot_dot(self):
        self.stores().close()
        elsewhere = os.path.join(self.dir, "elsewhere")
        os.makedirs(os.path.join(elsewhere, "child"))
        os.symlink(os.path.join(elsewhere, "child"), os.path.join(self.dir, "link"))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.dir)
        absolute = os.path.join(os.getcwd(), "link", "..", "reference_shots.json")
        relative = os.path.join("link", "..", "beans.json")
        result = export_json(self.database, "export", self.paths[0], absolute, relative)
        # The JSON backend opens these names: ".." after the link is the
        # folder the link leads into, not this one.
        reference, beans = result.files[1].rollback_path, result.files[2].rollback_path
        self.assertEqual(reference, absolute)
        self.assertEqual(beans, os.path.join(os.getcwd(), relative))
        self.assertEqual(
            os.path.realpath(reference),
            os.path.join(os.path.realpath(elsewhere), "reference_shots.json"),
        )
        self.assertNotEqual(os.path.abspath(beans), beans)

    def assert_name_is_refused(self, out, *words):
        before = snapshot(self.state)
        listing = sorted(os.listdir(self.dir))
        with self.assertRaises(ExportError) as caught:
            self.export(out)
        message = str(caught.exception)
        for word in ("Name another folder with --out", "Nothing was written", *words):
            self.assertIn(word, message)
        self.assertFalse(os.path.lexists(out))
        self.assertEqual(sorted(os.listdir(self.dir)), listing)
        self.assertEqual(snapshot(self.state), before)

    def test_an_output_folder_on_a_json_files_name_is_refused(self):
        self.stores().close()
        settings = ("SHOT_HISTORY_STATE", "REFERENCE_SHOTS_STATE", "BEAN_BAGS_STATE")
        for setting, path in zip(settings, self.paths):
            for name in (path, path + ".bak"):
                with self.subTest(name=name):
                    self.assert_name_is_refused(name, setting, path)

    def test_an_output_folder_on_a_json_files_name_through_a_link_is_refused(self):
        self.stores().close()
        alias = os.path.join(self.dir, "alias")
        os.symlink(self.state, alias)
        self.assert_name_is_refused(
            os.path.join(alias, "beans.json"), "BEAN_BAGS_STATE"
        )

    def test_an_output_folder_where_a_json_file_link_leads_is_refused(self):
        self.stores().close()
        elsewhere = os.path.join(self.dir, "elsewhere")
        os.makedirs(elsewhere)
        os.symlink(os.path.join(elsewhere, "shots.json"), self.paths[0])
        self.assert_name_is_refused(
            os.path.join(elsewhere, "shots.json"), "SHOT_HISTORY_STATE"
        )

    def test_two_stores_on_one_file_are_refused(self):
        self.stores().close()
        alias = os.path.join(self.dir, "alias")
        os.symlink(self.state, alias)
        shots, references, beans = self.paths
        cases = (
            # The same file for the reference shots and the bean bags.
            ((shots, references, references), (), "BEAN_BAGS_STATE"),
            # The bean bags file is the shot log's .bak.
            ((shots, references, shots + ".bak"), (), "BEAN_BAGS_STATE"),
            # The same file, once through a link to its folder.
            ((shots, references, os.path.join(alias, NAMES[1])), (), "BEAN_BAGS_STATE"),
            # Another state file the service keeps.
            (
                (shots, references, beans),
                (("MACHINE_PROFILE_STATE", beans),),
                "MACHINE",
            ),
        )
        for paths, others, second in cases:
            with self.subTest(paths=paths, others=others):
                before = snapshot(self.state)
                with self.assertRaises(ExportError) as caught:
                    export_json(
                        self.database,
                        os.path.join(self.dir, "export"),
                        *paths,
                        others=others,
                    )
                message = str(caught.exception)
                self.assertIn("name the same file", message)
                self.assertIn(second, message)
                self.assertIn("Nothing was written", message)
                self.assertEqual(sorted(os.listdir(self.dir)), ["alias", "state"])
                self.assertEqual(snapshot(self.state), before)

    def test_an_output_folder_that_would_hold_a_live_json_file_is_refused(self):
        self.stores().close()
        out = os.path.join(self.dir, "export")
        cases = (
            # The reference file the JSON backend reads is in the folder.
            (self.paths[0], os.path.join(out, NAMES[1]), self.paths[2]),
            # The shot log's file in the folder is the bean bags file.
            (self.paths[0], self.paths[1], os.path.join(out, NAMES[0])),
        )
        settings = ("REFERENCE_SHOTS_STATE", "BEAN_BAGS_STATE")
        for paths, setting in zip(cases, settings):
            with self.subTest(setting=setting):
                before = snapshot(self.state)
                with self.assertRaises(ExportError) as caught:
                    export_json(self.database, out, *paths)
                message = str(caught.exception)
                self.assertIn("a file in it", message)
                self.assertIn(setting, message)
                self.assertIn("Nothing was written", message)
                self.assertFalse(os.path.lexists(out))
                self.assertEqual(sorted(os.listdir(self.dir)), ["state"])
                self.assertEqual(snapshot(self.state), before)

    def test_an_output_folder_on_the_databases_wal_is_refused(self):
        self.stores().close()
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix):
                self.assert_name_is_refused(self.database + suffix, "the database")

    def test_an_output_folder_beside_a_database_link_is_refused(self):
        self.stores().close()
        elsewhere = os.path.join(self.dir, "elsewhere")
        os.makedirs(elsewhere)
        moved = os.path.join(elsewhere, "moved.db")
        os.rename(self.database, moved)
        os.symlink(moved, self.database)
        for suffix in ("-wal", "-journal"):
            with self.subTest(suffix=suffix):
                self.assert_name_is_refused(moved + suffix, "the database")

    def test_a_folder_in_a_folder_that_does_not_exist_is_refused(self):
        self.stores().close()
        before = snapshot(self.state)
        with self.assertRaises(ExportError) as caught:
            self.export(os.path.join(self.dir, "missing", "export"))
        self.assertIn("there is no folder", str(caught.exception))
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])
        self.assertEqual(snapshot(self.state), before)

    def test_no_database_is_refused_and_none_is_made(self):
        with self.assertRaises(ExportError) as caught:
            self.export()
        self.assertIn("no database", str(caught.exception))
        self.assertEqual(os.listdir(self.state), [])
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

    def test_another_programs_database_is_refused_and_left_alone(self):
        connection = sqlite3.connect(self.database)
        connection.execute("CREATE TABLE inventory (item TEXT)")
        connection.commit()
        connection.close()
        before = snapshot(self.state)
        with self.assertRaises(ExportError) as caught:
            self.export()
        self.assertIn("not a BaristaOS database", str(caught.exception))
        self.assertEqual(snapshot(self.state), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

    def test_a_cut_off_database_is_refused_and_left_alone(self):
        connection = sqlite3.connect(self.database)
        connection.execute("PRAGMA page_size = 4096")
        connection.execute("CREATE TABLE inventory (item TEXT)")
        connection.executemany("INSERT INTO inventory VALUES (?)", [("x" * 500,)] * 40)
        connection.commit()
        connection.close()
        with open(self.database, "r+b") as handle:
            handle.truncate(4096)
        before = snapshot(self.state)
        with self.assertRaises(ExportError) as caught:
            self.export()
        self.assertIn("Could not read the database", str(caught.exception))
        self.assertIn("Nothing was written", str(caught.exception))
        self.assertEqual(snapshot(self.state), before)
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

    def test_a_change_just_before_the_lock_is_refused_under_it(self):
        """The checks run again once no other connection can change it."""
        self.stores().close()
        check = DatabaseFile.check_before_open
        for pragma, message in (
            (f"user_version = {SCHEMA_VERSION + 1}", "from a newer release"),
            ("application_id = 1234", "not a BaristaOS database"),
        ):
            with self.subTest(pragma):

                def then_changed(source, pragma=pragma):
                    check(source)
                    other = sqlite3.connect(source.real_path)
                    other.execute(f"PRAGMA {pragma}")
                    other.close()

                with mock.patch.object(DatabaseFile, "check_before_open", then_changed):
                    with self.assertRaises(ExportError) as caught:
                        self.export()
                self.assertIn(message, str(caught.exception))
                self.assertIn("Nothing was written", str(caught.exception))
                self.assertEqual(sorted(os.listdir(self.dir)), ["state"])
                other = sqlite3.connect(self.database)
                other.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                other.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                other.close()
        self.assertEqual(self.export().shot_log.count, 0)

    def test_an_empty_folder_made_during_the_export_is_not_replaced(self):
        self.stores().close()
        out = os.path.join(self.dir, "export")
        write_all = json_export._write_all

        def and_meanwhile(*args):
            counts = write_all(*args)
            os.mkdir(out)
            return counts

        with mock.patch.object(json_export, "_write_all", and_meanwhile):
            with self.assertRaises(ExportError) as caught:
                self.export(out)
        self.assertIn("already exists", str(caught.exception))
        self.assertEqual(os.listdir(out), [])
        self.assertEqual(sorted(os.listdir(self.dir)), ["export", "state"])

    def test_a_rename_that_fails_leaves_no_folder(self):
        self.stores().close()
        out = os.path.join(self.dir, "export")
        with mock.patch.object(
            json_export.os, "rename", side_effect=OSError("read-only")
        ):
            with self.assertRaises(ExportError) as caught:
                self.export(out)
        self.assertIn("read-only", str(caught.exception))
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

        def after_a_file_appeared(staging, target):
            with open(os.path.join(target, "theirs"), "w", encoding="utf-8"):
                pass
            raise OSError("not empty")

        with mock.patch.object(
            json_export.os, "rename", side_effect=after_a_file_appeared
        ):
            with self.assertRaises(ExportError):
                self.export(out)
        # Not ours any more: left with what is in it.
        self.assertEqual(os.listdir(out), ["theirs"])
        self.assertEqual(sorted(os.listdir(self.dir)), ["export", "state"])

    def test_a_setting_that_names_a_folder_is_refused(self):
        self.stores().close()
        with self.assertRaises(ExportError) as caught:
            export_json(
                self.database,
                os.path.join(self.dir, "export"),
                self.paths[0],
                self.state + os.sep,
                self.paths[2],
            )
        self.assertIn("REFERENCE_SHOTS_STATE", str(caught.exception))
        self.assertIn("names a folder", str(caught.exception))
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])

    def test_a_write_that_fails_leaves_no_folder(self):
        stores = self.stores()
        self.fill(stores)
        stores.close()
        before = snapshot(self.state)
        with mock.patch.object(
            json_export, "_fsync_directory", side_effect=OSError("no space left")
        ):
            with self.assertRaises(ExportError) as caught:
                self.export()
        self.assertIn("no space left", str(caught.exception))
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])
        self.assertEqual(snapshot(self.state), before)

    def test_a_failed_export_leaves_no_folder(self):
        stores = self.stores()
        self.fill(stores)
        stores.close()
        with mock.patch.object(
            json_export, "read_bags", side_effect=sqlite3.OperationalError("disk I/O")
        ):
            with self.assertRaises(ExportError) as caught:
                self.export()
        self.assertIn("Nothing was written", str(caught.exception))
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])


class TestRefusesWhileTheDatabaseIsOpen(Folder):
    def assert_refused(self):
        before = snapshot(self.state)
        with self.assertRaises(ExportError) as caught:
            self.export()
        message = str(caught.exception)
        self.assertIn("Stop the service", message)
        self.assertIn("sudo systemctl stop baristaos", message)
        # No export folder, no hidden one being written, nothing changed.
        self.assertEqual(sorted(os.listdir(self.dir)), ["state"])
        after = snapshot(self.state)
        self.assertEqual(after[storage.DATABASE_NAME], before[storage.DATABASE_NAME])

    def test_a_running_dashboards_stores(self):
        stores = self.stores()
        self.fill(stores)
        self.assert_refused()
        # The running stores are not disturbed and still save shots.
        saved = record(stores.shot_history)
        self.assertEqual(
            stores.shot_history.wait_until_saved(saved["id"], 5.0), "saved"
        )
        stores.close()
        self.assertEqual(self.export().shot_log.count, 5)

    def test_a_shot_log_running_without_the_dashboard(self):
        history = storage.open_shot_history(storage.SQLITE, self.paths[0], sim=False)
        self.addCleanup(history.close)
        self.assertIsInstance(history, SqliteShotHistory)
        record(history)
        self.assert_refused()

    def test_another_process(self):
        self.stores().close()
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sqlite3, sys\n"
                f"c = sqlite3.connect({self.database!r})\n"
                "c.execute('SELECT COUNT(*) FROM shots').fetchone()\n"
                "print('open', flush=True)\n"
                "sys.stdin.readline()\n",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "open")
            self.assert_refused()
        finally:
            holder.communicate("\n", timeout=10)
        self.assertEqual(self.export().shot_log.count, 0)


class TestCommand(unittest.TestCase):
    """``main.py export-json`` reads the database the settings use."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = scratch.name
        environ = {
            name: value for name, value in os.environ.items() if name not in CLEARED
        }
        environ["HOME"] = self.home
        patcher = mock.patch.dict(os.environ, environ, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fill(self, shot_path, sim, shots):
        reference_path = os.path.join(os.path.dirname(shot_path), "refs.json")
        beans_path = os.path.join(os.path.dirname(shot_path), "bags.json")
        stores = storage.open_stores(
            storage.SQLITE, shot_path, reference_path, beans_path, sim=sim
        )
        try:
            for _ in range(shots):
                record(stores.shot_history)
        finally:
            stores.close()

    def run_main(self, *argv):
        import main

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main.main(list(argv))
        return status, out.getvalue(), err.getvalue()

    def shots_in(self, path):
        with open(path, encoding="utf-8") as handle:
            return len(json.load(handle)["shots"])

    def test_the_pis_database_and_names(self):
        self.fill(os.path.join(self.home, ".baristaos", "shot_history.json"), False, 2)
        self.fill(os.path.join(self.home, ".baristaos", "shot_history.json"), True, 3)
        out = os.path.join(self.home, "export")
        status, printed, errors = self.run_main("export-json", "--out", out)
        self.assertEqual((status, errors), (0, ""))
        self.assertEqual(sorted(os.listdir(out)), sorted(NAMES))
        self.assertEqual(self.shots_in(os.path.join(out, "shot_history.json")), 2)
        self.assertIn("2 shots", printed)
        self.assertIn("0 reference shots", printed)
        self.assertNotRegex(printed, FORBIDDEN)

    def test_the_simulators_database_and_names(self):
        self.fill(os.path.join(self.home, ".baristaos", "shot_history.json"), False, 2)
        self.fill(os.path.join(self.home, ".baristaos", "shot_history.json"), True, 3)
        for argv in (("--sim", "export-json"), ("export-json", "--sim")):
            with self.subTest(argv):
                out = os.path.join(self.home, "export" + "-".join(argv))
                status, _, errors = self.run_main(*argv, "--out", out)
                self.assertEqual((status, errors), (0, ""))
                self.assertEqual(sorted(os.listdir(out)), sorted(SIM_NAMES))
                path = os.path.join(out, "sim_shot_history.json")
                self.assertEqual(self.shots_in(path), 3)
        os.environ["ADC_TYPE"] = "SIM"
        out = os.path.join(self.home, "export-adc")
        self.assertEqual(self.run_main("export-json", "--out", out)[0], 0)
        self.assertEqual(sorted(os.listdir(out)), sorted(SIM_NAMES))

    def test_a_custom_state_path(self):
        custom = os.path.join(self.home, "custom")
        os.environ["SHOT_HISTORY_STATE"] = os.path.join(custom, "my_shots.json")
        os.environ["REFERENCE_SHOTS_STATE"] = os.path.join(custom, "my_refs.json")
        os.environ["BEAN_BAGS_STATE"] = os.path.join(self.home, "other", "my_bags.json")
        self.fill(os.path.join(custom, "my_shots.json"), False, 4)
        self.fill(os.path.join(self.home, ".baristaos", "shot_history.json"), False, 1)
        status, printed, _ = self.run_main("export-json")
        self.assertEqual(status, 0)
        exports = [
            name for name in os.listdir(custom) if name.startswith("json-export-")
        ]
        self.assertEqual(len(exports), 1)
        folder = os.path.join(custom, exports[0])
        self.assertEqual(
            sorted(os.listdir(folder)),
            ["my_bags.json", "my_refs.json", "my_shots.json"],
        )
        self.assertEqual(self.shots_in(os.path.join(folder, "my_shots.json")), 4)
        self.assertIn(os.path.join(self.home, "other", "my_bags.json"), printed)

    def test_an_out_folder_on_another_state_files_name_is_refused(self):
        state = os.path.join(self.home, ".baristaos")
        self.fill(os.path.join(state, "shot_history.json"), False, 1)
        self.fill(os.path.join(state, "shot_history.json"), True, 1)
        profiles = os.path.join(self.home, "profiles")
        os.makedirs(profiles)
        before = sorted(os.listdir(state))
        cases = (
            ((), "MACHINE_PROFILE_STATE", "machine_profile.json"),
            ((), "WATER_TANK_STATE", "water_tank.json.bak"),
            ((), "VISUALIZER_STATE", "visualizer.json"),
            ((), "MQTT_STATE", "mqtt.json"),
            ((), "SCALE_STATE", "scale.json"),
            (("--sim",), "MACHINE_PROFILE_STATE", "sim_machine_profile.json"),
            (("--sim",), "WATER_TANK_STATE", "sim_water_tank.json"),
            (("--sim",), "VISUALIZER_STATE", "sim_visualizer.json"),
            (("--sim",), "MQTT_STATE", "sim_mqtt.json"),
            (("--sim",), "SCALE_STATE", "sim_scale.json"),
            ((), "FLOW_CALIBRATION_PATH", "flow.json"),
            ((), "PRESSURE_OFFSET_DIR", "pressure_head.json"),
            (("--sim",), "PRESSURE_OFFSET_DIR", "pressure_boiler.json.bak"),
        )
        for flags, setting, name in cases:
            with self.subTest(flags=flags, name=name):
                out = os.path.join(state, name)
                argv = (*flags, "export-json", "--out", out)
                status, _, errors = self.run_main(*argv)
                self.assertEqual(status, 1)
                self.assertIn(setting, errors)
                self.assertIn("Nothing was written", errors)
                self.assertEqual(sorted(os.listdir(state)), before)
        custom = os.path.join(profiles, "mine.json")
        os.environ["MACHINE_PROFILE_STATE"] = custom
        status, _, errors = self.run_main("export-json", "--out", custom)
        self.assertEqual(status, 1)
        self.assertIn(f"{custom} (or its .bak), the file MACHINE_PROFILE_STATE", errors)
        self.assertEqual(os.listdir(profiles), [])
        # The default name is free again once the setting names another file.
        out = os.path.join(state, "machine_profile.json")
        self.assertEqual(self.run_main("export-json", "--out", out)[0], 0)
        self.assertEqual(sorted(os.listdir(out)), sorted(NAMES))

    def test_a_refusal_exits_non_zero_from_the_command_line(self):
        environ = dict(os.environ, PYTHONPATH=str(ROOT))
        done = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "export-json"],
            cwd=self.home,
            env=environ,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("There is no database", done.stderr)
        self.assertEqual(os.listdir(self.home), [])

    def test_past_the_cap_says_what_the_previous_release_keeps(self):
        path = os.path.join(self.home, ".baristaos", "shot_history.json")
        self.fill(path, False, 3)
        os.environ["SHOT_HISTORY_MAX"] = "2"
        status, printed, _ = self.run_main(
            "export-json", "--out", os.path.join(self.home, "export")
        )
        self.assertEqual(status, 0)
        self.assertIn("keeps the last 2 shots (SHOT_HISTORY_MAX)", printed)
        self.assertIn("keeps the newest 2 and counts", printed)
        self.assertNotRegex(printed, FORBIDDEN)
        self.assertEqual(self.shots_in(os.path.join(self.home, "export", NAMES[0])), 3)

        os.environ["SHOT_HISTORY_MAX"] = "3"
        status, printed, _ = self.run_main(
            "export-json", "--out", os.path.join(self.home, "export-3")
        )
        self.assertEqual(status, 0)
        self.assertNotIn("keeps the last", printed)

    def test_the_default_cap_is_named_as_the_default(self):
        path = os.path.join(self.home, ".baristaos", "shot_history.json")
        self.fill(path, False, 3)
        with mock.patch.object(ShotHistory, "MAX_SHOTS", 2):
            status, printed, _ = self.run_main(
                "export-json", "--out", os.path.join(self.home, "export")
            )
        self.assertEqual(status, 0)
        self.assertIn(
            "keeps the last 2 shots (the default; SHOT_HISTORY_MAX changes it)",
            printed,
        )

    def test_a_cap_the_json_backend_refuses_is_named_and_all_is_written(self):
        path = os.path.join(self.home, ".baristaos", "shot_history.json")
        self.fill(path, False, 3)
        for value in ("lots", "0"):
            with self.subTest(value):
                os.environ["SHOT_HISTORY_MAX"] = value
                out = os.path.join(self.home, "export-" + value)
                status, printed, errors = self.run_main("export-json", "--out", out)
                self.assertEqual((status, errors), (0, ""))
                self.assertIn(f"SHOT_HISTORY_MAX {value!r} is not a whole", printed)
                self.assertEqual(self.shots_in(os.path.join(out, NAMES[0])), 3)

    def legacy_folder(self):
        """A ~/.smart_espresso the service would move on its next start."""
        legacy = os.path.join(self.home, ".smart_espresso")
        self.fill(os.path.join(legacy, "shot_history.json"), False, 2)
        with open(os.path.join(legacy, "shot_history.json"), "w") as handle:
            handle.write('{"version":1,"next_id":1,"shots":[]}\n')
        return legacy

    def test_a_refused_export_leaves_the_legacy_folder_where_it_is(self):
        legacy = self.legacy_folder()
        before = snapshot(legacy)
        out = os.path.join(self.home, "taken")
        os.mkdir(out)
        status, _, errors = self.run_main("export-json", "--out", out)
        self.assertEqual(status, 1)
        self.assertIn("already exists", errors)
        self.assertEqual(snapshot(legacy), before)
        self.assertFalse(os.path.lexists(os.path.join(self.home, ".baristaos")))

    def test_an_out_folder_that_would_fill_an_empty_new_folder_is_refused(self):
        legacy = self.legacy_folder()
        before = snapshot(legacy)
        new = os.path.join(self.home, ".baristaos")
        os.mkdir(new)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)
        alias = os.path.join(self.home, "alias")
        os.symlink(new, alias)
        for out in (".baristaos/export", os.path.join(alias, "export")):
            with self.subTest(out=out):
                status, _, errors = self.run_main("export-json", "--out", out)
                self.assertEqual(status, 1)
                self.assertIn("only while", errors)
                self.assertIn("Nothing was written", errors)
                self.assertEqual(os.listdir(new), [])
                self.assertEqual(snapshot(legacy), before)
        # Once the new folder is in use, the service reads it, not the
        # legacy one, and a folder in it is no longer refused for this.
        with open(os.path.join(new, "machine_profile.json"), "w") as handle:
            handle.write("{}")
        status, _, errors = self.run_main("export-json", "--out", ".baristaos/export")
        self.assertEqual(status, 1)
        self.assertIn(f"There is no database at {new}", errors)
        self.assertNotIn("only while", errors)

    def test_custom_calibration_files_are_refused_as_the_settings_name_them(self):
        self.fill(os.path.join(self.home, ".baristaos", "shot_history.json"), False, 1)
        calibration = os.path.join(self.home, "calibration")
        os.makedirs(calibration)
        os.environ["FLOW_CALIBRATION_PATH"] = os.path.join(calibration, "pulses.json")
        os.environ["PRESSURE_OFFSET_DIR"] = calibration
        for name, setting in (
            ("pulses.json", "FLOW_CALIBRATION_PATH"),
            ("pressure_head.json.bak", "PRESSURE_OFFSET_DIR"),
        ):
            with self.subTest(name=name):
                out = os.path.join(calibration, name)
                status, _, errors = self.run_main("export-json", "--out", out)
                self.assertEqual(status, 1)
                self.assertIn(setting, errors)
                self.assertEqual(os.listdir(calibration), [])

    def test_the_legacy_folder_is_exported_where_it_is(self):
        legacy = self.legacy_folder()
        status, printed, _ = self.run_main("export-json")
        self.assertEqual(status, 0)
        self.assertFalse(os.path.lexists(os.path.join(self.home, ".baristaos")))
        exports = [n for n in os.listdir(legacy) if n.startswith("json-export-")]
        self.assertEqual(len(exports), 1)
        folder = os.path.join(legacy, exports[0])
        self.assertEqual(self.shots_in(os.path.join(folder, NAMES[0])), 2)
        self.assertIn(os.path.join(legacy, "shot_history.json"), printed)


if __name__ == "__main__":
    unittest.main()
