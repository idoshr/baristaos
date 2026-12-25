"""The SQLite backend: shots, reference shots and bean bags in one database."""

import itertools
import json
import os
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import date, datetime
from typing import Callable
from unittest import mock

from baristaos import sqlite_store, storage
from baristaos.bean_bags import BagSaveError, BeanBags
from baristaos.reference_shots import ReferenceSaveError, ReferenceShots
from baristaos.shot_history import ShotHistory, ShotReadError, ShotSaveError
from baristaos.sqlite_store import (
    APPLICATION_ID,
    BUSY_TIMEOUT_MS,
    SCHEMA_VERSION,
    Database,
    SqliteBeanBags,
    SqliteReferenceShots,
    SqliteShotHistory,
    StorageError,
    database_names,
)
from baristaos.test.test_channeling_guard import curve, drop_at
from baristaos.visualizer import VisualizerSettings, credentials_from_body
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

# 2027-01-15, mid-morning in any timezone from UTC-8 to UTC+10.
NOW = 1_800_000_000.0
DAY = 86_400.0
HEADER = {"X-Espresso-Dashboard": "1"}
TABLES = {
    "meta": ["key", "value"],
    "shots": [
        "id",
        "started_at",
        "seconds",
        "ml",
        "peak_head_bar",
        "peak_boiler_bar",
        "peak_flow_mls",
        "clock_synced",
        "simulated",
        "dose",
        "bean",
        "grind",
        "note",
        "rating",
        "bean_bag_id",
        "samples_json",
        "yield_g",
    ],
    "retired_bags": [
        "bag_id",
        "dosed_g",
        "dosed_shots",
        "undosed_shots",
        "recent_doses_json",
    ],
    "reference_shots": ["bean_key", "shot_id"],
    "reference_settings": ["default_id", "live_overlay"],
    "bean_bags": [
        "id",
        "name",
        "roaster",
        "roast_date",
        "weight_g",
        "open_date",
        "archived",
    ],
    "bean_settings": ["next_id", "active_id", "low_shots"],
}
DERIVED = ("volume_suspect", "possible_channeling", "channeling_at")


class Clock:
    """A wall clock the test moves."""

    def __init__(self, start=NOW):
        self.now = start

    def __call__(self):
        return self.now


def plain_points(seconds=27.0, head=9.0, boiler=1.2, flow=1.4, step=0.25):
    points = []
    for index in range(int(seconds / step) + 1):
        points.append((index * step, head, boiler, flow))
    return points


def curve_points(samples):
    return [
        (point["t"], point["head_bar"], point["boiler_bar"], point["flow_mls"])
        for point in samples
    ]


def record(history, points=None, seconds=27.0, ml=36.0, wait=True):
    """Open, sample and save one shot. Returns the stored record."""
    history.open()
    for elapsed, head, boiler, flow in points or plain_points(seconds):
        history.sample(elapsed, head, boiler, flow)
    return history.commit(seconds, ml, wait=wait)


def rich_shot(history):
    """A shot with missing readings, a bridged stall and a closing point."""
    history.open()
    history.sample(0.0, None, 1.1, None)
    history.sample(0.25, 2.5, None, 0.4)
    history.sample(0.5, 8.75, 1.15, 1.6)
    history.sample(0.75, 9.1, 1.2, None)
    # The render loop stalls while the shot brews: filled points bridge it.
    history.bridge_stall(3.0)
    history.sample(3.0, 9.0, 1.2, 1.8)
    history.sample(3.25, 8.9, None, 1.9)
    history.extend_to(4.5)
    return history.commit(4.2, 31.4)


def snapshot(folder, skip=None):
    """Each file's bytes and modification time, by name."""
    found = {}
    for entry in sorted(os.listdir(folder)):
        if skip and entry.startswith(skip):
            continue
        path = os.path.join(folder, entry)
        with open(path, "rb") as handle:
            found[entry] = (handle.read(), os.stat(path).st_mtime_ns)
    return found


class Scratch(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = scratch.name
        self.path = os.path.join(self.dir, "baristaos.db")

    def database(self):
        database = Database(self.path)
        self.addCleanup(database.close)
        return database

    def sqlite_history(self, database=None, cls=SqliteShotHistory, **kwargs):
        kwargs.setdefault("now", lambda: NOW)
        history = cls(database or Database(self.path), **kwargs)
        self.addCleanup(history.close)
        return history

    def json_history(self, **kwargs):
        kwargs.setdefault("now", lambda: NOW)
        kwargs.setdefault("state_path", os.path.join(self.dir, "shot_history.json"))
        history = ShotHistory(**kwargs)
        self.addCleanup(history.close)
        return history

    def rows(self, sql, params=()):
        connection = sqlite3.connect(self.path)
        try:
            return connection.execute(sql, params).fetchall()
        finally:
            connection.close()

    def execute(self, *statements):
        connection = sqlite3.connect(self.path, isolation_level=None)
        try:
            for statement in statements:
                connection.execute(statement)
        finally:
            connection.close()

    def server(self, history, references=None, beans=None, **kwargs):
        return StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=history,
            references=references,
            beans=beans,
            **kwargs,
        )


class TestSchema(Scratch):
    def test_the_tables_are_the_ones_the_issue_lists(self):
        self.database()
        for table, columns in TABLES.items():
            found = [row[1] for row in self.rows(f"PRAGMA table_info({table})")]
            self.assertEqual(found, columns, table)
        indexed = {
            self.rows(f"PRAGMA index_info({row[1]})")[0][2]
            for row in self.rows("PRAGMA index_list(shots)")
        }
        self.assertLessEqual({"started_at", "bean_bag_id"}, indexed)
        self.assertEqual(self.rows("PRAGMA user_version"), [(SCHEMA_VERSION,)])
        self.assertEqual(self.rows("PRAGMA application_id"), [(APPLICATION_ID,)])
        self.assertEqual(
            self.rows("SELECT value FROM meta WHERE key = 'schema_version'"),
            [(SCHEMA_VERSION,)],
        )

    def test_wal_normal_sync_and_a_busy_timeout_on_both_connections(self):
        database = self.database()
        self.assertEqual(self.rows("PRAGMA journal_mode"), [("wal",)])
        for connection in (database._writer, database._reader):
            # 1 is NORMAL; FULL would be 2.
            synchronous = connection.execute("PRAGMA synchronous").fetchone()[0]
            self.assertEqual(synchronous, 1)
            timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(timeout, BUSY_TIMEOUT_MS)

    def test_the_database_and_its_wal_and_shm_are_0600(self):
        previous = os.umask(0o022)
        self.addCleanup(os.umask, previous)
        history = self.sqlite_history()
        record(history)
        for suffix in ("", "-wal", "-shm"):
            name = self.path + suffix
            self.assertTrue(os.path.exists(name), name)
            self.assertEqual(stat.S_IMODE(os.stat(name).st_mode), 0o600, name)

    def test_an_existing_database_is_made_0600(self):
        self.database().close()
        os.chmod(self.path, 0o644)
        self.database()
        for suffix in ("", "-wal", "-shm"):
            name = self.path + suffix
            if os.path.exists(name):
                self.assertEqual(stat.S_IMODE(os.stat(name).st_mode), 0o600, name)

    def test_a_file_that_is_not_a_database_is_refused_and_left_alone(self):
        with open(self.path, "wb") as handle:
            handle.write(b"not a database, and not to be overwritten\n" * 50)
        os.chmod(self.path, 0o644)
        with open(self.path, "rb") as handle:
            before = handle.read()
        with self.assertRaises(StorageError):
            Database(self.path)
        with open(self.path, "rb") as handle:
            self.assertEqual(handle.read(), before)
        # Its mode too: only an accepted file is made 0600.
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)

    def test_a_database_from_a_newer_release_is_refused_and_left_alone(self):
        self.execute(
            "PRAGMA user_version = 99",
            f"PRAGMA application_id = {APPLICATION_ID}",
            "CREATE TABLE later (x)",
        )
        os.chmod(self.path, 0o644)
        with open(self.path, "rb") as handle:
            before = handle.read()
        with self.assertRaises(StorageError) as caught:
            Database(self.path)
        self.assertIn("newer release", str(caught.exception))
        with open(self.path, "rb") as handle:
            self.assertEqual(handle.read(), before)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)
        for suffix in ("-wal", "-shm"):
            self.assertFalse(os.path.exists(self.path + suffix), suffix)

    def test_a_newer_release_migrating_it_during_the_open_is_not_undone(self):
        self.database().close()
        newer = SCHEMA_VERSION + 1
        secure_files = Database.secure_files

        def migrated_meanwhile(database):
            # After the first version check, before the write transaction.
            secure_files(database)
            self.execute(
                f"PRAGMA user_version = {newer}",
                f"UPDATE meta SET value = {newer} WHERE key = 'schema_version'",
            )

        with mock.patch.object(Database, "secure_files", migrated_meanwhile):
            with self.assertRaises(StorageError) as caught:
                Database(self.path)
        self.assertIn("newer release", str(caught.exception))
        self.assertEqual(self.rows("PRAGMA user_version"), [(newer,)])
        self.assertEqual(
            self.rows("SELECT value FROM meta WHERE key = 'schema_version'"),
            [(newer,)],
        )

    def test_another_programs_database_is_refused_and_left_alone(self):
        cases = {
            "tables": ["CREATE TABLE inventory (item TEXT)"],
            "tables and a version": [
                "PRAGMA user_version = 1",
                "CREATE TABLE inventory (item TEXT)",
            ],
            # The same version and meta row a BaristaOS database has.
            "a meta table like ours": [
                "PRAGMA user_version = 1",
                "CREATE TABLE meta (key TEXT PRIMARY KEY, value)",
                "INSERT INTO meta VALUES ('schema_version', 1)",
            ],
            "no tables, but its own id": ["PRAGMA application_id = 1234"],
            "no tables, but a version": ["PRAGMA user_version = 1"],
            # Unmarked: BaristaOS's tables are not enough with one more.
            "our tables and another": [
                *sqlite_store._SCHEMA,
                "PRAGMA user_version = 1",
                "INSERT INTO meta VALUES ('schema_version', 1)",
                "CREATE TABLE inventory (item TEXT)",
            ],
        }
        for case, statements in cases.items():
            with self.subTest(case):
                if os.path.exists(self.path):
                    os.remove(self.path)
                self.execute(*statements)
                os.chmod(self.path, 0o644)
                with open(self.path, "rb") as handle:
                    before = handle.read()
                with self.assertRaises(StorageError) as caught:
                    Database(self.path)
                self.assertIn("not a BaristaOS database", str(caught.exception))
                with open(self.path, "rb") as handle:
                    self.assertEqual(handle.read(), before)
                self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o644)
                for suffix in ("-wal", "-shm"):
                    self.assertFalse(os.path.exists(self.path + suffix), suffix)

    def left_with_a_wal(self, *statements):
        """Run ``statements`` in WAL mode and leave the file and its WAL as
        a power cut would: no connection open, the WAL not checkpointed."""
        connection = sqlite3.connect(self.path, isolation_level=None)
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA wal_autocheckpoint = 0")
        for statement in statements:
            connection.execute(statement)
        return self.keep_as_left(connection.close)

    def keep_as_left(self, close):
        """The file, its WAL and its -shm as they are now, put back after
        ``close``: what a power cut leaves."""
        saved = {}
        for suffix in ("", "-wal", "-shm"):
            with open(self.path + suffix, "rb") as handle:
                saved[suffix] = handle.read()
        # Closing the last connection checkpoints and removes the WAL.
        close()
        for suffix, data in saved.items():
            with open(self.path + suffix, "wb") as handle:
                handle.write(data)
        return saved

    def assert_left_as_it_was(self, saved):
        for suffix, data in saved.items():
            with open(self.path + suffix, "rb") as handle:
                self.assertEqual(handle.read(), data, suffix or "the file")
        return saved

    def test_another_programs_wal_is_left_as_it_was(self):
        saved = self.left_with_a_wal(
            "CREATE TABLE inventory (item TEXT)",
            "INSERT INTO inventory VALUES ('beans')",
        )
        self.assertTrue(saved["-wal"])
        with self.assertRaises(StorageError) as caught:
            Database(self.path)
        self.assertIn("not a BaristaOS database", str(caught.exception))
        self.assertTrue(saved["-shm"])
        self.assert_left_as_it_was(saved)

    def test_a_mark_the_wal_changed_is_not_trusted(self):
        cases = (
            ("PRAGMA application_id = 1234", "not a BaristaOS database"),
            (f"PRAGMA user_version = {SCHEMA_VERSION + 1}", "newer release"),
        )
        for statement, refusal in cases:
            with self.subTest(statement):
                for suffix in sqlite_store.DATABASE_SUFFIXES:
                    if os.path.exists(self.path + suffix):
                        os.remove(self.path + suffix)
                Database(self.path).close()
                saved = self.left_with_a_wal(statement)
                # The file still has the mark; only the WAL changed it.
                marked = int.from_bytes(saved[""][68:72], "big", signed=True)
                self.assertEqual(marked, APPLICATION_ID)
                self.assertEqual(saved[""][60:64], SCHEMA_VERSION.to_bytes(4, "big"))
                with self.assertRaises(StorageError) as caught:
                    Database(self.path)
                self.assertIn(refusal, str(caught.exception))
                self.assert_left_as_it_was(saved)

    def test_our_database_with_its_wal_opens_without_a_copy(self):
        Database(self.path).close()
        # Opening again writes the header: a copy of page 1 in the WAL.
        database = Database(self.path)
        saved = self.keep_as_left(database.close)
        wal = saved["-wal"]
        page_size = int.from_bytes(wal[8:12], "big")
        pages = [
            int.from_bytes(wal[at : at + 4], "big")
            for at in range(32, len(wal), 24 + page_size)
        ]
        self.assertIn(1, pages)
        with mock.patch.object(Database, "_check_copy", side_effect=AssertionError):
            self.database()
        self.assertEqual(self.rows("PRAGMA application_id"), [(APPLICATION_ID,)])

    def test_our_mark_still_in_the_wal_is_found(self):
        # A first start cut off before its tables reached the file itself:
        # before its opening checkpoint.
        with mock.patch.object(Database, "_checkpoint", return_value=False):
            database = Database(self.path)
        saved = self.keep_as_left(database.close)
        marked = int.from_bytes(saved[""][68:72], "big", signed=True)
        self.assertNotEqual(marked, APPLICATION_ID)
        self.database()
        self.assertEqual(self.rows("PRAGMA application_id"), [(APPLICATION_ID,)])

    def test_the_opening_checkpoint_syncs_what_a_stopped_run_left(self):
        # Committed while the checkpoint failed, and then the run stopped.
        with mock.patch.object(Database, "_checkpoint", return_value=False):
            database = Database(self.path)
        saved = self.keep_as_left(database.close)
        self.assertNotEqual(
            int.from_bytes(saved[""][68:72], "big", signed=True), APPLICATION_ID
        )
        database = self.database()
        self.assertTrue(database.synced)
        with open(self.path, "rb") as handle:
            header = handle.read(100)
        self.assertEqual(
            int.from_bytes(header[68:72], "big", signed=True), APPLICATION_ID
        )

    def test_a_database_made_before_the_mark_is_marked_and_kept(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        history.close()
        # As an earlier build of this release left it.
        self.execute("PRAGMA application_id = 0")
        history = self.sqlite_history()
        self.assertEqual(self.rows("PRAGMA application_id"), [(APPLICATION_ID,)])
        self.assertEqual([shot["id"] for shot in history.list_payload()["shots"]], [1])

    def test_an_empty_file_is_made_a_new_database(self):
        open(self.path, "wb").close()
        self.database().close()
        self.assertEqual(self.rows("PRAGMA application_id"), [(APPLICATION_ID,)])

    def test_a_linked_database_keeps_its_wal_and_shm_beside_the_target(self):
        target = os.path.join(self.dir, "elsewhere", "real.db")
        os.makedirs(os.path.dirname(target))
        os.symlink(target, self.path)
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        self.assertEqual(database.real_path, target)
        for suffix in ("-wal", "-shm"):
            self.assertTrue(os.path.exists(target + suffix), suffix)
            self.assertFalse(os.path.exists(self.path + suffix), suffix)
        for name in database_names(target):
            self.assertEqual(stat.S_IMODE(os.stat(name).st_mode), 0o600, name)

    def test_the_visualizer_account_is_never_in_the_database(self):
        database = self.database()
        history = self.sqlite_history(database)
        visualizer = VisualizerSettings(
            state_path=os.path.join(self.dir, "visualizer.json")
        )
        server = self.server(
            history,
            SqliteReferenceShots(database),
            SqliteBeanBags(database),
            visualizer=visualizer,
        )
        token = "secret-token-0123456789abcdef"
        server.visualizer.save(credentials_from_body({"token": token}))
        record(history)
        names = {row[0] for row in self.rows("SELECT name FROM sqlite_master")}
        self.assertFalse({name for name in names if "visualizer" in name})
        for suffix in ("", "-wal"):
            with open(self.path + suffix, "rb") as handle:
                self.assertNotIn(token.encode(), handle.read())
        for table in TABLES:
            self.assertNotIn(token, json.dumps(self.rows(f"SELECT * FROM {table}")))
        mode = os.stat(visualizer.state_path).st_mode
        self.assertEqual(stat.S_IMODE(mode), 0o600)


class TestRoundTrip(Scratch):
    def test_a_shot_round_trips_and_matches_the_json_backend(self):
        stored = {}
        for name, history in (
            ("json", self.json_history()),
            ("sqlite", self.sqlite_history()),
        ):
            history.link_bags(lambda: 3)
            first = rich_shot(history)
            record(history)
            history.update(
                first["id"],
                {
                    "dose": 18.04,
                    "bean": "  Ethiopia   Guji ",
                    "grind": "12",
                    "note": "sweet",
                    "rating": 4,
                },
            )
            stored[name] = {
                "get": history.get(first["id"]),
                "list": history.list_payload(),
                "status": history.status_summary(),
                "usage": history.bag_usage(),
            }
        self.assertEqual(stored["sqlite"], stored["json"])
        shot = stored["sqlite"]["get"]
        self.assertEqual(shot["bean_bag_id"], 3)
        self.assertEqual(shot["dose"], 18.0)
        self.assertEqual(shot["bean"], "Ethiopia Guji")
        self.assertIsNone(shot["samples"][0]["head_bar"])
        self.assertIsNone(shot["samples"][0]["flow_mls"])
        self.assertTrue(any(point.get("filled") for point in shot["samples"]))
        self.assertTrue(
            all(point.get("filled", True) is True for point in shot["samples"])
        )

        # Read back from disk, the curve and the details are the same.
        again = self.sqlite_history()
        self.assertEqual(again.get(shot["id"]), stored["json"]["get"])
        self.assertEqual(again.list_payload(), stored["json"]["list"])
        self.assertEqual(again.status_summary(), stored["json"]["status"])
        text = self.rows("SELECT samples_json FROM shots WHERE id = 1")[0][0]
        self.assertEqual(json.loads(text), shot["samples"])

    def test_a_simulated_shot_and_an_unsynced_one_keep_their_flags(self):
        history = self.sqlite_history(simulated=True, now=lambda: 1000.0)
        # An epoch clock that systemd has not synced yet.
        history._clock_synced = False
        shot = record(history)
        self.assertTrue(shot["simulated"])
        self.assertFalse(shot["clock_synced"])
        again = self.sqlite_history()
        self.assertTrue(again.get(1)["simulated"])
        self.assertFalse(again.get(1)["clock_synced"])


class TestEveryShotIsKept(Scratch):
    def test_sqlite_keeps_past_200_and_adds_no_retired_rows(self):
        history = self.sqlite_history()
        history.link_bags(lambda: 1)
        for _ in range(205):
            record(history, plain_points(2.0), seconds=2.0, wait=False)
        history.update(1, {"dose": 18.0})
        history.flush()
        self.assertEqual(history.list_payload()["count"], 205)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shots"), [(205,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM retired_bags"), [(0,)])
        usage, _ = history.bag_usage()
        self.assertEqual(usage[1]["dosed_shots"] + usage[1]["undosed_shots"], 205)
        self.assertEqual(usage[1]["dosed_g"], 18.0)
        self.assertIsNotNone(history.get(1))
        history.close()
        self.assertEqual(self.sqlite_history().list_payload()["count"], 205)

    def test_the_json_fallback_still_trims_at_200_and_retires_doses(self):
        stores = storage.open_stores(
            storage.JSON,
            os.path.join(self.dir, "shot_history.json"),
            os.path.join(self.dir, "reference_shots.json"),
            os.path.join(self.dir, "beans.json"),
            sim=False,
        )
        self.addCleanup(stores.close)
        history = stores.shot_history
        self.assertNotIsInstance(history, SqliteShotHistory)
        self.assertEqual(history.max_shots, 200)
        history.link_bags(lambda: 1)
        record(history, plain_points(2.0), seconds=2.0)
        record(history, plain_points(2.0), seconds=2.0)
        history.update(1, {"dose": 18.0})
        history.update(2, {"dose": 18.5})
        for _ in range(200):
            record(history, plain_points(2.0), seconds=2.0, wait=False)
        history.flush()
        self.assertEqual(history.list_payload()["count"], 200)
        with open(os.path.join(self.dir, "shot_history.json")) as handle:
            saved = json.load(handle)
        self.assertEqual(len(saved["shots"]), 200)
        self.assertEqual(saved["shots"][0]["id"], 3)
        tally = saved["retired_bags"]["1"]
        self.assertEqual(tally["dosed_g"], 36.5)
        self.assertEqual(tally["dosed_shots"], 2)
        self.assertEqual(tally["recent_doses"], [18.0, 18.5])
        self.assertFalse(os.path.exists(self.path))


class TestWrites(Scratch):
    def test_samples_never_write_and_a_commit_writes_once(self):
        database = self.database()
        history = self.sqlite_history(database)
        statements = []
        database._writer.set_trace_callback(statements.append)
        history.open()
        for elapsed, head, boiler, flow in plain_points(30.0):
            history.sample(elapsed, head, boiler, flow)
        history.bridge_stall(32.0)
        history.extend_to(33.0)
        time.sleep(0.05)
        self.assertEqual(statements, [])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shots"), [(0,)])
        history.commit(30.0, 36.0)
        inserts = [sql for sql in statements if sql.startswith("INSERT INTO shots")]
        self.assertEqual(len(inserts), 1)
        self.assertEqual(statements.count("BEGIN IMMEDIATE"), 1)
        self.assertEqual(statements.count("COMMIT"), 1)
        # The commit is synced to disk before the shot counts as saved.
        self.assertEqual(statements[-2:], ["COMMIT", "PRAGMA wal_checkpoint(FULL)"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shots"), [(1,)])

    def test_editing_a_shot_is_one_transaction(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        statements = []
        database._writer.set_trace_callback(statements.append)
        history.update(1, {"dose": 18.0, "bean": "Kiambu", "rating": 5})
        self.assertEqual(statements[0], "BEGIN IMMEDIATE")
        self.assertEqual(statements[-2:], ["COMMIT", "PRAGMA wal_checkpoint(FULL)"])
        self.assertEqual(statements.count("BEGIN IMMEDIATE"), 1)
        self.assertTrue(any(sql.startswith("UPDATE shots") for sql in statements))
        self.assertEqual(
            self.rows("SELECT dose, bean, rating FROM shots"), [(18.0, "Kiambu", 5)]
        )
        self.assertEqual(
            dict(self.rows("SELECT key, value FROM meta WHERE key LIKE 'last_%'")),
            {"last_dose": 18.0, "last_bean": "Kiambu"},
        )

    def test_a_failed_transaction_leaves_the_previous_shot_details_and_bags(self):
        database = self.database()
        history = self.sqlite_history(database)
        beans = SqliteBeanBags(database)
        references = SqliteReferenceShots(database)
        bag = beans.add({"name": "Kiambu", "weight_g": 250})
        history.link_bags(beans.active_id)
        record(history)
        history.update(1, {"dose": 18.0, "grind": "11"})
        references.set(1, None)
        before_usage = history.bag_usage()[0]

        # Each write is refused halfway, after its first statement ran.
        self.execute(
            "CREATE TRIGGER refuse_meta BEFORE INSERT ON meta "
            "WHEN NEW.key = 'last_bean' BEGIN SELECT RAISE(ABORT, 'refused'); END",
            "CREATE TRIGGER refuse_bags BEFORE INSERT ON bean_settings "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END",
            "CREATE TRIGGER refuse_refs BEFORE INSERT ON reference_settings "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END",
        )
        # The edit can never be written: it is refused and undone.
        with self.assertRaises(ShotSaveError):
            history.update(1, {"dose": 20.0, "bean": "Kiambu", "grind": None})
        self.assertEqual(
            self.rows("SELECT dose, bean, grind FROM shots WHERE id = 1"),
            [(18.0, None, "11")],
        )
        live = history.get(1)
        self.assertEqual((live["dose"], live["grind"]), (18.0, "11"))
        self.assertNotIn("bean", live)
        self.assertEqual(history.list_payload()["last_dose"], 18.0)
        self.assertNotIn("last_bean", history.list_payload())
        self.assertEqual(history.wait_until_saved(1, 0.5), "saved")
        with self.assertRaises(BagSaveError):
            beans.edit(bag, {"weight_g": 500})
        with self.assertRaises(ReferenceSaveError):
            references.set(1, "Kiambu")
        self.assertEqual(self.rows("SELECT weight_g FROM bean_bags"), [(250.0,)])
        self.assertEqual(self.rows("SELECT bean_key FROM reference_shots"), [])
        self.assertEqual(self.rows("SELECT default_id FROM reference_settings"), [(1,)])
        # The previous bags stay in use, and the bag total is the saved one.
        self.assertEqual(beans.public(*history.bag_usage())["bags"][0]["weight_g"], 250)
        self.assertEqual(history.bag_usage()[0], before_usage)
        history.close()
        again = self.sqlite_history()
        self.assertEqual(again.get(1)["dose"], 18.0)
        self.assertEqual(again.get(1)["grind"], "11")
        self.assertNotIn("bean", again.get(1))

    def test_a_write_that_fails_is_tried_again_in_order_with_the_next_change(self):
        database = self.database()
        history = self.sqlite_history(database)
        real = database.transaction
        calls = []

        @contextmanager
        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("disk I/O error")
            with real() as connection:
                yield connection

        database.transaction = flaky
        record(history)
        self.assertEqual(history.wait_until_saved(1, 0.2), "failed")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shots"), [(0,)])
        self.assertIsNotNone(history.get(1)["samples"])
        record(history)
        self.assertEqual(history.wait_until_saved(1, 2.0), "saved")
        self.assertEqual(history.wait_until_saved(2, 2.0), "saved")
        self.assertEqual(self.rows("SELECT id FROM shots ORDER BY id"), [(1,), (2,)])

    def test_a_write_that_can_never_succeed_is_dropped_and_the_next_goes(self):
        history = self.sqlite_history()
        self.execute(
            "CREATE TRIGGER refuse_one BEFORE INSERT ON shots WHEN NEW.id = 1 "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        record(history)
        self.assertEqual(history.wait_until_saved(1, 0.5), "failed")
        record(history)
        self.assertEqual(history.wait_until_saved(2, 2.0), "saved")
        self.assertEqual(history.wait_until_saved(1, 0.1), "failed")
        self.assertEqual(self.rows("SELECT id FROM shots"), [(2,)])

    def test_an_edit_of_a_shot_that_was_never_stored_is_refused(self):
        history = self.sqlite_history()
        self.execute(
            "CREATE TRIGGER refuse_one BEFORE INSERT ON shots WHEN NEW.id = 1 "
            "BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        record(history)
        self.assertEqual(history.wait_until_saved(1, 0.5), "failed")
        with self.assertRaises(ShotSaveError):
            history.update(1, {"dose": 18.0, "bean": "Kiambu"})
        # No prefill from a shot that is not stored, on disk or in memory.
        self.assertEqual(self.rows("SELECT key FROM meta WHERE key LIKE 'last_%'"), [])
        self.assertNotIn("dose", history.get(1))
        self.assertNotIn("last_dose", history.list_payload())

    def test_a_refused_edit_answers_503_and_the_page_keeps_the_saved_one(self):
        history = self.sqlite_history()
        record(history)
        history.update(1, {"dose": 18.0})
        self.execute(
            "CREATE TRIGGER refuse_meta BEFORE INSERT ON meta "
            "WHEN NEW.key = 'last_bean' BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        client = self.server(history).app.test_client()
        response = client.post(
            "/api/shots/1", json={"dose": 20.0, "bean": "Kiambu"}, headers=HEADER
        )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "shot not saved"})
        shown = client.get("/api/shots/1").get_json()
        self.assertEqual(shown["dose"], 18.0)
        self.assertNotIn("bean", shown)
        # A plain edit goes through again once the disk takes it.
        self.execute("DROP TRIGGER refuse_meta")
        response = client.post("/api/shots/1", json={"dose": 19.0}, headers=HEADER)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rows("SELECT dose FROM shots"), [(19.0,)])

    def failing_checkpoint(self, database, answer=None, times=1):
        """The next ``times`` checkpoints raise, or answer ``answer`` when
        given. Returns the count left, which the test can set to 0."""
        real = database._writer
        state = {"left": times}

        class Answer:
            def fetchone(self):
                return answer

        class Connection:
            def __getattr__(self, name):
                return getattr(real, name)

            def execute(self, sql, *args):
                if sql.startswith("PRAGMA wal_checkpoint") and state["left"]:
                    state["left"] -= 1
                    if answer is None:
                        raise sqlite3.OperationalError("disk I/O error")
                    return Answer()
                return real.execute(sql, *args)

        database._writer = Connection()
        return state

    def saved_only_once_synced(self, answer):
        database = self.database()
        history = self.sqlite_history(database)
        history.SYNC_RETRY = (0.05, 0.1)
        inserts = []
        real_insert = sqlite_store._insert_shot

        def counted(row, next_id):
            op = real_insert(row, next_id)

            def counting(connection):
                inserts.append(next_id)
                op(connection)

            return counting

        patcher = mock.patch.object(sqlite_store, "_insert_shot", counted)
        patcher.start()
        self.addCleanup(patcher.stop)
        state = self.failing_checkpoint(database, answer, times=10**6)
        record(history, wait=False)
        history.flush()
        self.assertFalse(database.synced)
        # In the database but not reported saved: still waiting on the sync.
        self.assertEqual(self.rows("SELECT id FROM shots"), [(1,)])
        self.assertEqual(history.wait_until_saved(1, 0.3), "pending")
        # The writer tries the checkpoint again with no other write queued.
        state["left"] = 0
        self.assertEqual(history.wait_until_saved(1, 5.0), "saved")
        self.assertTrue(database.synced)
        # The insert ran once: only the checkpoint was tried again.
        self.assertEqual(inserts, [2])
        self.assertEqual(self.rows("SELECT id FROM shots"), [(1,)])

    def test_a_shot_is_not_saved_while_its_checkpoint_failed(self):
        self.saved_only_once_synced(None)

    def test_a_shot_is_not_saved_while_its_checkpoint_could_not_finish(self):
        # busy = 1: a read held frames back, so the WAL may not be synced.
        self.saved_only_once_synced((1, 4, 2))

    def test_the_next_write_syncs_a_shot_whose_checkpoint_failed(self):
        database = self.database()
        history = self.sqlite_history(database)
        # No retry before the next write.
        history.SYNC_RETRY = (60.0, 60.0)
        self.failing_checkpoint(database)
        record(history, wait=False)
        history.flush()
        self.assertEqual(history.wait_until_saved(1, 0.2), "pending")
        record(history)
        self.assertTrue(database.synced)
        self.assertEqual(history.wait_until_saved(1, 2.0), "saved")
        self.assertEqual(history.wait_until_saved(2, 2.0), "saved")
        self.assertEqual(self.rows("SELECT id FROM shots ORDER BY id"), [(1,), (2,)])

    def test_a_failing_checkpoint_is_tried_less_often(self):
        database = self.database()
        history = self.sqlite_history(database)
        history.SYNC_RETRY = (0.02, 0.08)
        tries = []
        real_sync = database.sync

        def sync():
            tries.append(time.monotonic())
            return real_sync()

        database.sync = sync
        self.failing_checkpoint(database, times=10**6)
        record(history, wait=False)
        history.flush()
        deadline = time.monotonic() + 5.0
        while len(tries) < 5 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(len(tries), 5)
        gaps = [later - earlier for earlier, later in zip(tries, tries[1:])]
        # 0.02, 0.04, 0.08, then no longer than 0.08.
        self.assertGreater(gaps[1], 0.035)
        self.assertGreater(gaps[2], 0.07)
        self.assertEqual(history.wait_until_saved(1, 0.0), "pending")

    def refuse_doses(self, *doses):
        """The database refuses an edit that sets one of ``doses``."""
        real = sqlite_store._update_details

        def refusing(shot_id, changes, remembered):
            if changes.get("dose") in doses:

                def op(connection):
                    raise sqlite3.IntegrityError("refused")

                return op
            return real(shot_id, changes, remembered)

        patcher = mock.patch.object(sqlite_store, "_update_details", refusing)
        patcher.start()
        self.addCleanup(patcher.stop)

    def hold_writer(self, database):
        """Hold the writer inside its next transaction until ``release``."""
        real = database.transaction
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        @contextmanager
        def held():
            with real() as connection:
                if not entered.is_set():
                    entered.set()
                    release.wait(5.0)
                yield connection

        database.transaction = held
        return entered, release

    def in_thread(self, call, *args):
        """Run ``call`` on a thread. Returns the thread and what it got."""
        result = {}

        def run():
            try:
                result["value"] = call(*args)
            except Exception as error:  # noqa: BLE001 - checked by the test
                result["error"] = error

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        return worker, result

    def wait_for_generation(self, history, generation):
        deadline = time.monotonic() + 5.0
        while history._generation < generation and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(history._generation, generation)

    def test_a_dropped_edit_is_undone_after_its_request_gave_up(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        history.update(1, {"dose": 18.0})
        self.refuse_doses(20.0)
        entered, release = self.hold_writer(database)
        history.flush = lambda timeout=5.0, through=None: SqliteShotHistory.flush(
            history, 0.2, through
        )
        with self.assertRaises(TimeoutError):
            history.update(1, {"dose": 20.0})
        self.assertTrue(entered.is_set())
        # No request waits any more: the writer undoes it when it drops it.
        release.set()
        SqliteShotHistory.flush(history)
        self.assertEqual(history.get(1)["dose"], 18.0)
        self.assertEqual(history.list_payload()["last_dose"], 18.0)
        self.assertEqual(self.rows("SELECT dose FROM shots"), [(18.0,)])

    def test_a_dropped_edit_leaves_a_later_edit_of_the_same_dose_alone(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        history.update(1, {"dose": 18.0})
        self.refuse_doses(20.0, 22.0)
        entered, release = self.hold_writer(database)
        first, refused = self.in_thread(history.update, 1, {"dose": 20.0})
        self.assertTrue(entered.wait(5.0))
        start = history._generation
        # Queued on top of the refused 20 g while it waits.
        second, kept = self.in_thread(history.update, 1, {"dose": 19.0})
        self.wait_for_generation(history, start + 1)
        release.set()
        for worker in (first, second):
            worker.join(5.0)
            self.assertFalse(worker.is_alive())
        self.assertIsInstance(refused.get("error"), ShotSaveError)
        self.assertEqual(kept["value"]["dose"], 19.0)
        self.assertEqual(history.get(1)["dose"], 19.0)
        self.assertEqual(history.list_payload()["last_dose"], 19.0)
        self.assertEqual(self.rows("SELECT dose FROM shots"), [(19.0,)])
        self.assertEqual(
            self.rows("SELECT value FROM meta WHERE key = 'last_dose'"), [(19.0,)]
        )
        # Two refused in a row go back to the stored 19 g, not to 20 g.
        entered, release = self.hold_writer(database)
        first, _ = self.in_thread(history.update, 1, {"dose": 20.0})
        self.assertTrue(entered.wait(5.0))
        start = history._generation
        second, _ = self.in_thread(history.update, 1, {"dose": 22.0})
        self.wait_for_generation(history, start + 1)
        release.set()
        for worker in (first, second):
            worker.join(5.0)
        self.assertEqual(history.get(1)["dose"], 19.0)
        self.assertEqual(history.list_payload()["last_dose"], 19.0)

    def test_a_dropped_edit_is_never_written_by_another_edit(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        record(history)
        history.update(1, {"dose": 18.0})
        self.refuse_doses(20.0)
        entered, release = self.hold_writer(database)
        first, refused = self.in_thread(history.update, 1, {"dose": 20.0})
        self.assertTrue(entered.wait(5.0))
        start = history._generation
        # A note on another shot, while the refused 20 g is the prefill.
        second, kept = self.in_thread(history.update, 2, {"note": "sweet"})
        self.wait_for_generation(history, start + 1)
        release.set()
        for worker in (first, second):
            worker.join(5.0)
        self.assertIsInstance(refused.get("error"), ShotSaveError)
        self.assertEqual(kept["value"]["note"], "sweet")
        self.assertEqual(
            self.rows("SELECT value FROM meta WHERE key = 'last_dose'"), [(18.0,)]
        )
        self.assertEqual(history.list_payload()["last_dose"], 18.0)
        self.assertEqual(
            self.rows("SELECT id, dose, note FROM shots ORDER BY id"),
            [(1, 18.0, None), (2, None, "sweet")],
        )

    def test_an_edit_answers_with_a_dropped_edit_of_the_same_shot_undone(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        history.update(1, {"dose": 18.0})
        self.refuse_doses(20.0)
        entered, release = self.hold_writer(database)
        first, refused = self.in_thread(history.update, 1, {"dose": 20.0})
        self.assertTrue(entered.wait(5.0))
        start = history._generation
        # A note on the same shot, while the refused 20 g is in its record.
        second, kept = self.in_thread(history.update, 1, {"note": "sweet"})
        self.wait_for_generation(history, start + 1)
        release.set()
        for worker in (first, second):
            worker.join(5.0)
            self.assertFalse(worker.is_alive())
        self.assertIsInstance(refused.get("error"), ShotSaveError)
        self.assertEqual(kept["value"]["note"], "sweet")
        self.assertEqual(kept["value"]["dose"], 18.0)
        self.assertEqual(history.get(1)["dose"], 18.0)
        self.assertEqual(self.rows("SELECT dose, note FROM shots"), [(18.0, "sweet")])

    def test_an_edit_answers_without_a_later_edit_not_written_yet(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        history.update(1, {"dose": 18.0})
        self.refuse_doses(20.0)
        real = database.transaction
        entered = [threading.Event(), threading.Event()]
        gates = [threading.Event(), threading.Event()]
        for gate in gates:
            self.addCleanup(gate.set)
        count = itertools.count()

        @contextmanager
        def held():
            # Each of the next two transactions waits for its gate.
            turn = next(count)
            with real() as connection:
                if turn < 2:
                    entered[turn].set()
                    gates[turn].wait(5.0)
                yield connection

        database.transaction = held
        flushing = threading.Event()

        def flush(timeout=5.0, through=None):
            # _cv is reentrant: the note's flush waits under it, so the
            # 20 g is queued while the note waits for its own write.
            with history._cv:
                flushing.set()
                return SqliteShotHistory.flush(history, timeout, through)

        history.flush = flush
        note, kept = self.in_thread(history.update, 1, {"note": "sweet"})
        self.assertTrue(entered[0].wait(5.0))
        self.assertTrue(flushing.wait(5.0))
        start = history._generation
        # Queued after the note, while the note is being written.
        dose, refused = self.in_thread(history.update, 1, {"dose": 20.0})
        self.wait_for_generation(history, start + 1)
        gates[0].set()
        # The note is written and answers while the 20 g is not yet refused.
        self.assertTrue(entered[1].wait(5.0))
        note.join(5.0)
        self.assertFalse(note.is_alive())
        self.assertEqual(kept["value"]["note"], "sweet")
        self.assertEqual(kept["value"]["dose"], 18.0)
        gates[1].set()
        dose.join(5.0)
        self.assertIsInstance(refused.get("error"), ShotSaveError)
        self.assertEqual(history.get(1)["dose"], 18.0)
        self.assertEqual(self.rows("SELECT dose, note FROM shots"), [(18.0, "sweet")])

    def test_an_edit_returns_once_its_own_write_is_done(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        real = database.transaction
        entered = {0: threading.Event(), 2: threading.Event()}
        gates = {0: threading.Event(), 2: threading.Event()}
        for gate in gates.values():
            self.addCleanup(gate.set)
        count = itertools.count()

        @contextmanager
        def held():
            # The first and third transactions wait for their gates.
            turn = next(count)
            with real() as connection:
                if turn in gates:
                    entered[turn].set()
                    gates[turn].wait(5.0)
                yield connection

        database.transaction = held
        first, _ = self.in_thread(history.update, 1, {"note": "first"})
        self.assertTrue(entered[0].wait(5.0))
        start = history._generation
        # Queued together behind the first: one batch of two.
        mine, answered = self.in_thread(history.update, 1, {"dose": 18.0})
        self.wait_for_generation(history, start + 1)
        later, _ = self.in_thread(history.update, 1, {"note": "later"})
        self.wait_for_generation(history, start + 2)
        gates[0].set()
        self.assertTrue(entered[2].wait(5.0))
        # The later write is still held; this edit's own is done.
        mine.join(2.0)
        self.assertFalse(mine.is_alive())
        self.assertEqual(answered["value"]["dose"], 18.0)
        self.assertTrue(later.is_alive())
        gates[2].set()
        for worker in (first, later):
            worker.join(5.0)
        self.assertEqual(self.rows("SELECT dose, note FROM shots"), [(18.0, "later")])

    def test_a_bean_edit_not_written_yet_clears_no_reference(self):
        database = self.database()
        history = self.sqlite_history(database)
        references = SqliteReferenceShots(database)
        record(history)
        history.update(1, {"bean": "Kenya"})
        references.set(1, "Kenya")
        client = self.server(history, references=references).app.test_client()
        real = sqlite_store._update_details

        def refusing(shot_id, changes, remembered):
            if changes.get("bean") == "Guji":

                def op(connection):
                    raise sqlite3.IntegrityError("refused")

                return op
            return real(shot_id, changes, remembered)

        patcher = mock.patch.object(sqlite_store, "_update_details", refusing)
        patcher.start()
        self.addCleanup(patcher.stop)
        entered, release = self.hold_writer(database)
        edit, refused = self.in_thread(history.update, 1, {"bean": "Guji"})
        self.assertTrue(entered.wait(5.0))
        # Read while the Guji edit waits: the Kenya reference stays.
        served = client.get("/api/reference-shots").get_json()
        self.assertEqual(served["beans"], {"kenya": 1})
        release.set()
        edit.join(5.0)
        self.assertIsInstance(refused.get("error"), ShotSaveError)
        served = client.get("/api/reference-shots").get_json()
        self.assertEqual(served["beans"], {"kenya": 1})
        self.assertEqual(
            self.rows("SELECT bean_key, shot_id FROM reference_shots"), [("kenya", 1)]
        )
        # A bean change that is written still clears it.
        history.update(1, {"bean": "Sidamo"})
        self.assertEqual(client.get("/api/reference-shots").get_json()["beans"], {})

    def test_a_reference_commit_whose_checkpoint_failed_is_synced_again(self):
        database = self.database()
        history = self.sqlite_history(database)
        history.SYNC_RETRY = (0.05, 0.1)
        references = SqliteReferenceShots(database)
        record(history)
        state = self.failing_checkpoint(database)
        references.set(1, None)
        self.assertEqual(state["left"], 0)
        # No shot is written: the shot writer tries the checkpoint again.
        deadline = time.monotonic() + 5.0
        while not database.synced and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(database.synced)
        self.assertEqual(self.rows("SELECT default_id FROM reference_settings"), [(1,)])

    def test_a_shot_read_before_its_checkpoint_worked_is_not_saved_yet(self):
        history = self.sqlite_history()
        record(history)
        history.close()
        real = Database._checkpoint
        working = threading.Event()

        def checkpoint(database, connection):
            return real(database, connection) if working.is_set() else False

        with mock.patch.object(Database, "_checkpoint", checkpoint):
            with mock.patch.object(SqliteShotHistory, "SYNC_RETRY", (0.05, 0.1)):
                history = self.sqlite_history()
            self.assertFalse(history.database.synced)
            self.assertEqual(history.wait_until_saved(1, 0.2), "pending")
            working.set()
            self.assertEqual(history.wait_until_saved(1, 5.0), "saved")
        self.assertTrue(history.database.synced)

    def test_a_reference_checkpoint_that_worked_saves_a_waiting_shot(self):
        database = self.database()
        history = self.sqlite_history(database)
        # The shot writer would not try again for a long while.
        history.SYNC_RETRY = (30.0, 30.0)
        references = SqliteReferenceShots(database)
        real = Database._checkpoint
        working = threading.Event()

        def checkpoint(database, connection):
            return real(database, connection) if working.is_set() else False

        with mock.patch.object(Database, "_checkpoint", checkpoint):
            record(history)
            self.assertEqual(history.wait_until_saved(1, 0.2), "pending")
            working.set()
            references.set(1, None)
            started = time.monotonic()
            self.assertEqual(history.wait_until_saved(1, 5.0), "saved")
            self.assertLess(time.monotonic() - started, 2.0)

    def refuse_inserts(self):
        def refusing(row, next_id):
            def op(connection):
                raise sqlite3.IntegrityError("refused")

            return op

        patcher = mock.patch.object(sqlite_store, "_insert_shot", refusing)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_refused_shot_takes_no_reference(self):
        database = self.database()
        history = self.sqlite_history(database)
        references = SqliteReferenceShots(database)
        record(history)
        references.set(1, None)
        self.refuse_inserts()
        record(history)
        self.assertEqual(history.wait_until_saved(2, 1.0), "failed")
        self.assertEqual(history.beans_of([1, 2]), {1: None})
        client = self.server(history, references=references).app.test_client()
        answer = client.post(
            "/api/shots/2/reference", headers={"X-Espresso-Dashboard": "1"}
        )
        self.assertEqual(answer.status_code, 404)
        self.assertEqual(client.get("/api/reference-shots").get_json()["default"], 1)
        self.assertEqual(self.rows("SELECT default_id FROM reference_settings"), [(1,)])
        # Still in memory, for download.
        self.assertEqual(client.get("/api/shots/2").status_code, 200)

    def test_a_queued_shot_is_waited_for_before_its_bean_is_given(self):
        database = self.database()
        history = self.sqlite_history(database)
        self.refuse_inserts()
        entered, release = self.hold_writer(database)
        record(history, wait=False)
        self.assertTrue(entered.wait(5.0))
        worker, found = self.in_thread(history.beans_of, [1])
        release.set()
        worker.join(5.0)
        self.assertEqual(found.get("value"), {})

    def test_a_shot_still_queued_takes_no_reference(self):
        database = self.database()
        history = self.sqlite_history(database)
        history.SETTLE_SECONDS = 0.1
        references = SqliteReferenceShots(database)
        record(history)
        references.set(1, None)
        client = self.server(history, references=references).app.test_client()
        self.refuse_inserts()
        entered, release = self.hold_writer(database)
        record(history, wait=False)
        self.assertTrue(entered.wait(5.0))
        # Kept while queued, so no reference to it would be cleared.
        self.assertEqual(history.beans_of([1, 2]), {1: None, 2: None})
        answer = client.post(
            "/api/shots/2/reference", headers={"X-Espresso-Dashboard": "1"}
        )
        self.assertEqual(answer.status_code, 503)
        self.assertEqual(answer.get_json(), {"error": "reference not saved"})
        release.set()
        self.assertEqual(history.wait_until_saved(2, 5.0), "failed")
        self.assertEqual(client.get("/api/reference-shots").get_json()["default"], 1)
        self.assertEqual(self.rows("SELECT default_id FROM reference_settings"), [(1,)])

    def test_a_shot_kept_while_its_bean_is_looked_up_takes_no_reference(self):
        database = self.database()
        history = self.sqlite_history(database)
        references = SqliteReferenceShots(database)
        record(history)
        references.set(1, None)
        client = self.server(history, references=references).app.test_client()
        self.refuse_inserts()
        entered, release = self.hold_writer(database)
        caller = threading.current_thread()
        late = {}

        class Ops(list):
            def __iter__(ops):
                if threading.current_thread() is caller and not late:
                    # Shot 2 is kept while the route reads the queue.
                    late["worker"], _ = self.in_thread(
                        record, history, None, 27.0, 36.0, False
                    )
                    late["worker"].join(0.5)
                return super().__iter__()

        with history._cv:
            history._ops = Ops(history._ops)
        answer = client.post(
            "/api/shots/2/reference", headers={"X-Espresso-Dashboard": "1"}
        )
        self.assertIn(answer.status_code, (404, 503))
        late["worker"].join(5.0)
        self.assertTrue(entered.wait(5.0))
        release.set()
        self.assertEqual(history.wait_until_saved(2, 5.0), "failed")
        self.assertEqual(client.get("/api/reference-shots").get_json()["default"], 1)
        self.assertEqual(self.rows("SELECT default_id FROM reference_settings"), [(1,)])

    def test_a_checkpoint_that_worked_counts_when_the_next_one_fails(self):
        database = self.database()
        history = self.sqlite_history(database)
        history.SYNC_RETRY = (0.05, 0.1)
        references = SqliteReferenceShots(database)
        real = Database._checkpoint
        working = {"left": 0}

        def checkpoint(database, connection):
            if not working["left"]:
                return False
            working["left"] -= 1
            return real(database, connection)

        with mock.patch.object(Database, "_checkpoint", checkpoint):
            record(history)
            self.assertEqual(history.wait_until_saved(1, 0.2), "pending")
            # The reference's checkpoint works, and every one after fails.
            working["left"] = 1
            references.set(1, None)
            self.assertEqual(working["left"], 0)
            self.assertEqual(history.wait_until_saved(1, 2.0), "saved")
            self.assertTrue(database.synced)
            # A later shot is not saved by a checkpoint that came before it.
            record(history)
            self.assertEqual(history.wait_until_saved(2, 0.2), "pending")
            self.assertFalse(database.synced)

    def test_the_writer_starts_after_the_shots_read_wait_for_a_checkpoint(self):
        history = self.sqlite_history()
        record(history)
        history.close()
        seen = []
        start = threading.Thread.start

        def starting(thread):
            owner = getattr(getattr(thread, "_target", None), "__self__", None)
            if isinstance(owner, SqliteShotHistory):
                with owner._cv:
                    seen.append((owner._saved, owner._unsynced))
            start(thread)

        with mock.patch.object(Database, "_checkpoint", return_value=False):
            with mock.patch.object(threading.Thread, "start", starting):
                history = self.sqlite_history()
            self.assertEqual(history.wait_until_saved(1, 0.1), "pending")
        # Already waiting when the writer began: its first try can't miss it.
        self.assertEqual(seen, [(-1, 0)])

    def test_a_shot_whose_curve_cannot_be_read_answers_503(self):
        database = self.database()
        history = self.sqlite_history(database)
        record(history)
        with history._lock:
            # An old shot: its curve and flags not in memory.
            del history._curves[1]
            del history._derived[1]
        server = self.server(history)
        uploads = []
        server.visualizer_client.upload = lambda *args: uploads.append(args)
        client = server.app.test_client()
        real = database.read

        def unreadable(sql, params=()):
            raise sqlite3.OperationalError("disk I/O error")

        database.read = unreadable
        for response in (
            client.get("/api/shots/1"),
            client.get("/api/shots"),
            client.get("/api/shots/1/visualizer"),
            client.post("/api/shots/1/visualizer", json={}, headers=HEADER),
        ):
            self.assertEqual(response.status_code, 503, response.request.path)
            self.assertEqual(response.get_json(), {"error": "shot not read"})
        self.assertEqual(uploads, [])
        # A shot that is not stored is still not found.
        self.assertEqual(client.get("/api/shots/2").status_code, 404)
        database.read = real
        self.assertEqual(client.get("/api/shots/1").status_code, 200)

    def test_an_edit_whose_curve_cannot_be_read_changes_nothing(self):
        history = self.sqlite_history()
        record(history)
        history.update(1, {"dose": 18.0})
        with history._lock:
            # As if its curve had left memory.
            del history._curves[1]
        generation = history._generation
        unreadable = sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(history, "_read_curves", side_effect=unreadable):
            with self.assertRaises(ShotReadError):
                history.update(1, {"dose": 20.0})
            client = self.server(history).app.test_client()
            response = client.post("/api/shots/1", json={"dose": 20.0}, headers=HEADER)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "shot not read"})
        self.assertEqual(history._generation, generation)
        self.assertEqual(history.get(1)["dose"], 18.0)
        self.assertEqual(self.rows("SELECT dose FROM shots"), [(18.0,)])

    def test_close_hands_a_stuck_writer_the_database_and_returns(self):
        database = self.database()
        history = self.sqlite_history(database)
        real = database.transaction
        entered = threading.Event()
        release = threading.Event()

        @contextmanager
        def stuck():
            # Inside the transaction: the writer holds the write lock and
            # the file's write lock, which a close would wait on.
            with real() as connection:
                entered.set()
                release.wait(5.0)
                yield connection

        database.transaction = stuck
        record(history, wait=False)
        self.assertTrue(entered.wait(2.0))
        history.flush = lambda timeout=5.0, through=None: SqliteShotHistory.flush(
            history, 0.2, through
        )
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            history.close()
        self.assertLess(time.monotonic() - started, 1.5)
        # Still the writer's: it is mid-transaction.
        self.assertFalse(database.closed)
        release.set()
        deadline = time.monotonic() + 5.0
        while not database.closed and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(database.closed)
        # The shot it was writing was committed before it closed the file.
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shots"), [(1,)])

    def test_the_database_reads_closed_only_once_both_connections_are(self):
        database = self.database()
        real = database._writer
        closing = threading.Event()
        release = threading.Event()

        class SlowClose:
            def __getattr__(self, name):
                return getattr(real, name)

            def close(self):
                closing.set()
                release.wait(5.0)
                real.close()

        database._writer = SlowClose()
        closer = threading.Thread(target=database.close, daemon=True)
        closer.start()
        self.assertTrue(closing.wait(2.0))
        # Still closing: a dashboard must keep its claim on the files.
        self.assertFalse(database.closed)
        release.set()
        closer.join(5.0)
        self.assertFalse(closer.is_alive())
        self.assertTrue(database.closed)


class TestDerived(Scratch):
    def test_derived_keys_are_served_and_never_stored(self):
        # Every point of the 3 Hz curve is stored.
        history = self.sqlite_history(sample_interval=0.3)
        samples = curve(change=drop_at(15.0))
        shot = record(history, curve_points(samples), seconds=30.0, ml=160.0)
        for key in DERIVED:
            self.assertIn(key, shot)
        self.assertTrue(shot["volume_suspect"])
        self.assertTrue(shot["possible_channeling"])
        columns = [row[1] for row in self.rows("PRAGMA table_info(shots)")]
        text = self.rows("SELECT samples_json FROM shots")[0][0]
        for key in DERIVED:
            self.assertNotIn(key, columns)
            self.assertNotIn(key, text)
        history.close()
        again = self.sqlite_history(sample_interval=0.3)
        for payload in (again.get(1), again.list_payload()["shots"][0]):
            for key in DERIVED:
                self.assertEqual(payload[key], shot[key], key)


class TestCurvesOnDemand(Scratch):
    def test_curves_are_read_when_asked_and_not_all_kept(self):
        history = self.sqlite_history()
        made = {}
        for index in range(30):
            shot = record(history, plain_points(3.0 + index), seconds=3.0 + index)
            made[shot["id"]] = shot["samples"]
        history.status_summary()
        self.assertLessEqual(len(history._curves), SqliteShotHistory.RECENT_CURVES)
        history.close()

        again = self.sqlite_history()
        self.assertLessEqual(len(again._curves), SqliteShotHistory.RECENT_CURVES)
        self.assertNotIn(1, again._curves)
        client = self.server(again).app.test_client()
        response = client.get("/api/shots/1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["samples"], made[1])
        self.assertNotIn(1, again._curves)
        self.assertLessEqual(len(again._curves), SqliteShotHistory.RECENT_CURVES)
        self.assertEqual(client.get("/api/shots/99").status_code, 404)


class TestPaging(Scratch):
    def setUp(self):
        super().setUp()
        self.clients = {}
        for name, history in (
            ("json", self.json_history()),
            ("sqlite", self.sqlite_history()),
        ):
            for index in range(15):
                record(history, plain_points(2.0 + index), seconds=2.0 + index)
            self.clients[name] = self.server(history).app.test_client()

    def both(self, url):
        answers = {
            name: client.get(url).get_json() for name, client in self.clients.items()
        }
        self.assertEqual(answers["sqlite"], answers["json"], url)
        return answers["sqlite"]

    def test_with_no_limit_or_offset_the_list_is_unchanged(self):
        full = self.both("/api/shots")
        self.assertEqual(full["count"], 15)
        self.assertEqual([shot["id"] for shot in full["shots"]], list(range(15, 0, -1)))
        self.assertTrue(all("samples" not in shot for shot in full["shots"]))
        self.assertEqual(self.both("/api/shots?offset=0"), full)
        self.assertEqual(self.both("/api/shots?limit=5")["shots"], full["shots"][:5])

    def test_limit_and_offset_page_newest_first_without_curves(self):
        page = self.both("/api/shots?offset=3&limit=4")
        self.assertEqual([shot["id"] for shot in page["shots"]], [12, 11, 10, 9])
        self.assertEqual(page["count"], 15)
        self.assertTrue(all("samples" not in shot for shot in page["shots"]))
        rest = self.both("/api/shots?offset=12")
        self.assertEqual([shot["id"] for shot in rest["shots"]], [3, 2, 1])
        self.assertEqual(self.both("/api/shots?offset=99")["shots"], [])
        self.assertEqual(self.both("/api/shots?offset=2&limit=0")["shots"], [])

    def test_a_bad_offset_is_refused(self):
        for name, client in self.clients.items():
            for value in ("-1", "x", "1.5"):
                response = client.get(f"/api/shots?offset={value}")
                self.assertEqual(response.status_code, 400, (name, value))
                self.assertEqual(response.get_json(), {"error": "invalid offset"})


class TestTotalsAndBags(Scratch):
    def day_of(self, wall):
        return time.localtime(wall)[:3]

    def fill(self, history, clock):
        """Shots over two days, three bags, a suspect volume, some doses."""
        bags = iter([1, 1, 2, None, 1, 2, 1, 1])
        history.link_bags(lambda: next(bags))
        clock.now = NOW - DAY
        record(history, ml=36.0)
        record(history, ml=38.2)
        clock.now = NOW
        record(history, ml=36.6)
        record(history, ml=160.0)  # suspect: no shot is that big
        record(history, ml=40.1)
        record(history, ml=35.3)
        record(history, ml=33.3)
        record(history, ml=34.4)
        for shot_id, dose in ((1, 18.0), (2, 18.5), (3, 17.5), (5, 19.0), (7, 18.2)):
            history.update(shot_id, {"dose": dose})

    def test_totals_and_bag_usage_match_the_json_backend(self):
        results = {}
        for name in ("json", "sqlite"):
            clock = Clock()
            history = (
                self.json_history(now=clock)
                if name == "json"
                else self.sqlite_history(now=clock)
            )
            self.fill(history, clock)
            beans = BeanBags(state_path=None, today=lambda: date(2027, 1, 15))
            for bag_name in ("Kiambu", "Guji"):
                beans.add({"name": bag_name, "weight_g": 250})
            results[name] = {
                "today": history.totals_on_local_day(self.day_of(NOW)),
                "yesterday": history.totals_on_local_day(self.day_of(NOW - DAY)),
                "usage": history.bag_usage(),
                "bags": beans.public(*history.bag_usage()),
            }
        for day in ("today", "yesterday"):
            want, got = results["json"][day], results["sqlite"][day]
            self.assertEqual(got[0], want[0], day)
            self.assertAlmostEqual(got[1], want[1], places=9, msg=day)
            self.assertAlmostEqual(got[2], want[2], places=9, msg=day)
        self.assertEqual(results["sqlite"]["today"][0], 6)
        self.assertAlmostEqual(results["sqlite"]["today"][2], 160.0)
        self.assertEqual(results["sqlite"]["bags"], results["json"]["bags"])
        self.assertEqual(results["sqlite"]["usage"], results["json"]["usage"])

    def test_a_retired_tally_still_counts_and_matches_the_json_backend(self):
        bags_by_backend = {}
        for name in ("json", "sqlite"):
            if name == "json":
                # The JSON log keeps 3: the first three shots retire.
                history = self.json_history(max_shots=3)
                doses = (18.0, 18.5, 17.5, 19.0, 18.2, 18.4)
            else:
                # SQLite holds the three kept shots and the same tally, as
                # a later export or a hand-made row would carry it.
                history = self.sqlite_history()
                doses = (19.0, 18.2, 18.4)
                self.execute(
                    "INSERT INTO retired_bags VALUES (1, 54.0, 3, 0, '[18.0, 18.5, 17.5]')"
                )
            history.link_bags(lambda: 1)
            for dose in doses:
                shot = record(history)
                history.update(shot["id"], {"dose": dose})
            usage, last_dose = history.bag_usage()
            usage[1]["recent_doses"] = usage[1]["recent_doses"][-5:]
            bags_by_backend[name] = (usage, last_dose)
        self.assertEqual(bags_by_backend["sqlite"], bags_by_backend["json"])
        self.assertEqual(bags_by_backend["sqlite"][0][1]["dosed_g"], 109.6)
        self.assertEqual(bags_by_backend["sqlite"][0][1]["dosed_shots"], 6)

    def test_today_reads_only_todays_curves_and_only_once(self):
        class NoRecentCurves(SqliteShotHistory):
            RECENT_CURVES = 0

        clock = Clock(NOW - 3 * DAY)
        history = self.sqlite_history(now=clock)
        for _ in range(20):
            record(history, wait=False)
        clock.now = NOW
        record(history)
        record(history, ml=160.0)
        history.close()

        again = self.sqlite_history(cls=NoRecentCurves, now=clock)
        reads = []
        real = sqlite_store._samples_from_json

        def counting(text):
            reads.append(text)
            return real(text)

        with mock.patch.object(sqlite_store, "_samples_from_json", counting):
            count, reliable, omitted = again.totals_on_local_day(self.day_of(NOW))
            self.assertEqual(len(reads), 2)
            again.totals_on_local_day(self.day_of(NOW))
            again.bag_usage()
        self.assertEqual(len(reads), 2)
        self.assertEqual((count, reliable, omitted), (2, 36.0, 160.0))


class TestWhileWritesWaitOrReadsFail(Scratch):
    def failing_writes(self, database):
        real = database.transaction
        state = {"fail": True}

        @contextmanager
        def flaky():
            if state["fail"]:
                raise sqlite3.OperationalError("disk I/O error")
            with real() as connection:
                yield connection

        database.transaction = flaky
        return state

    def test_today_counts_a_restamped_shot_while_its_write_waits(self):
        database = self.database()
        with mock.patch("baristaos.shot_history.clock_is_synced", return_value=False):
            history = self.sqlite_history(database, now=lambda: 1000.0)
            record(history)
        today = time.localtime(NOW)[:3]
        self.assertEqual(history.totals_on_local_day(today)[0], 0)
        state = self.failing_writes(database)
        # The clock steps to now: the re-stamp is queued, and fails for now.
        history._shift_unsynced(NOW - 1000.0)
        self.assertEqual(
            self.rows("SELECT clock_synced FROM shots WHERE id = 1"), [(0,)]
        )
        count, reliable, omitted = history.totals_on_local_day(today)
        self.assertEqual((count, reliable + omitted), (1, 36.0))
        # Once it is written with the next change, SQL says the same.
        state["fail"] = False
        record(history)
        history.flush()
        self.assertEqual(
            self.rows("SELECT clock_synced FROM shots WHERE id = 1"), [(1,)]
        )
        self.assertFalse(history._writes_pending())
        self.assertEqual(history.totals_on_local_day(today)[:1], (1,))

    def test_the_dose_prefill_is_read_with_the_usage(self):
        database = self.database()
        beans = SqliteBeanBags(database)
        history = self.sqlite_history(database)
        beans.add({"name": "Kiambu", "weight_g": 250})
        history.link_bags(beans.active_id)
        record(history)
        history.update(1, {"dose": 18.0})
        self.failing_writes(database)
        # The 20 g edit is in memory, not yet in the rows the usage reads.
        history.update(1, {"dose": 20.0})
        usage, last_dose = history.bag_usage()
        self.assertEqual(usage[1]["dosed_g"], 18.0)
        self.assertEqual(last_dose, 18.0)

    def test_status_still_answers_when_the_database_cannot_be_read(self):
        database = self.database()
        beans = SqliteBeanBags(database)
        history = self.sqlite_history(database)
        beans.add({"name": "Kiambu", "weight_g": 250})
        history.link_bags(beans.active_id)
        record(history)
        history.update(1, {"dose": 18.0})
        client = self.server(history, beans=beans).app.test_client()
        self.assertEqual(client.get("/api/status").status_code, 200)
        before = history.bag_usage()

        @contextmanager
        def unreadable():
            raise sqlite3.OperationalError("disk I/O error")
            yield  # pragma: no cover

        database.reading = unreadable
        # The last usage read is served, and the totals come from memory.
        self.assertEqual(history.bag_usage(), before)
        self.assertEqual(history.totals_on_local_day(time.localtime(NOW)[:3])[0], 1)
        response = client.get("/api/status")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["shots"]["count"], 1)

    def test_known_suspect_flags_count_when_an_old_curve_cannot_be_read(self):
        history = self.sqlite_history(sample_interval=0.3)
        record(history)
        samples = curve(change=drop_at(15.0))
        flagged = record(history, curve_points(samples), seconds=30.0, ml=160.0)
        self.assertTrue(flagged["volume_suspect"])
        with history._lock:
            # Shot 1 as an old shot: its curve and flags not in memory.
            del history._curves[1]
            del history._derived[1]
        unreadable = sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(history, "_read_curves", side_effect=unreadable):
            totals = history._totals_in_memory(date(*time.localtime(NOW)[:3]))
        # Shot 2's known flag still counts; only shot 1 is counted as reliable.
        self.assertEqual(totals, (2, 36.0, 160.0))

    def test_flags_read_before_a_curve_read_failed_still_count(self):
        history = self.sqlite_history(sample_interval=0.3)
        record(history)
        samples = curve(change=drop_at(15.0))
        flagged = record(history, curve_points(samples), seconds=30.0, ml=160.0)
        self.assertTrue(flagged["volume_suspect"])
        record(history)
        with history._lock:
            # Shots 2 and 3 as old shots, read one per chunk, 2 first.
            for shot_id in (2, 3):
                del history._curves[shot_id]
                del history._derived[shot_id]
        real_chunks = sqlite_store._chunks
        real_read = history._read_curves
        calls = []

        def read_once(ids):
            calls.append(ids)
            if len(calls) > 1:
                raise sqlite3.OperationalError("disk I/O error")
            return real_read(ids)

        with mock.patch.object(
            sqlite_store, "_chunks", lambda items: real_chunks(items, 1)
        ), mock.patch.object(history, "_read_curves", side_effect=read_once):
            totals = history._totals_in_memory(date(*time.localtime(NOW)[:3]))
        self.assertEqual(calls, [[2], [3]])
        # Shot 2's flag, worked out before shot 3's read failed, counts.
        self.assertEqual(totals, (3, 72.0, 160.0))

    def test_references_stay_as_they_are_when_a_shot_cannot_be_read(self):
        database = self.database()
        history = self.sqlite_history(database)
        references = SqliteReferenceShots(database)
        record(history)
        references.set(1, None)
        # Not in memory, so it is looked up in the database.
        references.set(99, "Gone")
        client = self.server(history, references=references).app.test_client()
        real = database.read

        def unreadable(sql, params=()):
            raise sqlite3.OperationalError("disk I/O error")

        database.read = unreadable
        status = client.get("/api/status")
        self.assertEqual(status.status_code, 200)
        served = status.get_json()["shots"]["references"]
        self.assertEqual((served["beans"], served["default"]), ({"gone": 99}, 1))
        # A change that is saved is answered, and clears nothing.
        response = client.post(
            "/api/reference-shots", json={"live_overlay": False}, headers=HEADER
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["beans"], {"gone": 99})
        self.assertFalse(response.get_json()["live_overlay"])
        self.assertEqual(
            self.rows("SELECT live_overlay FROM reference_settings"), [(0,)]
        )
        # A shot that cannot be looked up is not made a reference.
        for method in (client.post, client.delete):
            response = method("/api/shots/98/reference", headers=HEADER)
            self.assertEqual(response.status_code, 503, method)
            self.assertEqual(response.get_json(), {"error": "shot not read"})
        self.assertEqual(
            self.rows("SELECT bean_key, shot_id FROM reference_shots"), [("gone", 99)]
        )
        # Once it reads again, the reference to a shot it does not hold goes.
        database.read = real
        self.assertEqual(client.get("/api/reference-shots").get_json()["beans"], {})


class TestBackendSetting(Scratch):
    def test_sqlite_is_the_default_and_json_is_the_fallback(self):
        self.assertEqual(storage.storage_backend({}), "sqlite")
        self.assertEqual(storage.storage_backend({"STORAGE_BACKEND": ""}), "sqlite")
        self.assertEqual(
            storage.storage_backend({"STORAGE_BACKEND": "SQLite"}), "sqlite"
        )
        self.assertEqual(storage.storage_backend({"STORAGE_BACKEND": " json "}), "json")

    def test_an_unknown_backend_is_refused(self):
        for value in ("mongo", "sqlite3", "files"):
            with self.assertRaises(ValueError) as caught:
                storage.storage_backend({"STORAGE_BACKEND": value})
            self.assertIn("STORAGE_BACKEND", str(caught.exception))

    def test_the_database_follows_the_shot_history_folder(self):
        shots = os.path.join(self.dir, "elsewhere", "my_shots.json")
        self.assertEqual(
            storage.database_path(shots, sim=False),
            os.path.join(self.dir, "elsewhere", "baristaos.db"),
        )
        self.assertEqual(
            storage.database_path(shots, sim=True),
            os.path.join(self.dir, "elsewhere", "sim_baristaos.db"),
        )

    def test_each_backend_opens_its_own_stores(self):
        paths = [
            os.path.join(self.dir, name)
            for name in ("shot_history.json", "reference_shots.json", "beans.json")
        ]
        json_stores = storage.open_stores(storage.JSON, *paths, sim=False)
        self.addCleanup(json_stores.close)
        self.assertIs(type(json_stores.shot_history), ShotHistory)
        self.assertIs(type(json_stores.references), ReferenceShots)
        self.assertIs(type(json_stores.beans), BeanBags)
        json_stores.beans.add({"name": "Kiambu", "weight_g": 250})
        self.assertTrue(os.path.exists(paths[2]))
        self.assertFalse(os.path.exists(self.path))
        json_stores.close()

        os.makedirs(os.path.join(self.dir, "sql"))
        paths = [os.path.join(self.dir, "sql", os.path.basename(p)) for p in paths]
        sql_stores = storage.open_stores(storage.SQLITE, *paths, sim=False)
        self.addCleanup(sql_stores.close)
        self.assertIsInstance(sql_stores.shot_history, SqliteShotHistory)
        self.assertIsInstance(sql_stores.references, SqliteReferenceShots)
        self.assertIsInstance(sql_stores.beans, SqliteBeanBags)
        sql_stores.beans.add({"name": "Kiambu", "weight_g": 250})
        self.assertEqual(
            sql_stores.shot_history.state_path,
            os.path.join(self.dir, "sql", "baristaos.db"),
        )
        self.assertEqual(
            os.listdir(os.path.join(self.dir, "sql")).count("beans.json"), 0
        )


class TestNothingImported(Scratch):
    def old_files(self, folder):
        """The previous release's files, with a backup and a quarantined copy."""
        os.makedirs(folder, exist_ok=True)
        files = {
            "shot_history.json": {
                "version": 1,
                "next_id": 3,
                "shots": [
                    {
                        "id": 2,
                        "started_at": "2026-12-01T08:00:00+02:00",
                        "seconds": 27.0,
                        "ml": 36.0,
                        "samples": [],
                        "bean": "Old bean",
                    }
                ],
            },
            "reference_shots.json": {"version": 1, "beans": {"old bean": 2}},
            "beans.json": {
                "version": 1,
                "next_id": 2,
                "active_id": 1,
                "bags": [{"id": 1, "name": "Old bag", "weight_g": 250}],
            },
        }
        for name, payload in files.items():
            for suffix in ("", ".bak"):
                with open(os.path.join(folder, name + suffix), "w") as handle:
                    json.dump(payload, handle)
        with open(os.path.join(folder, "shot_history.json.corrupt-1"), "w") as handle:
            handle.write("{")
        return snapshot(folder)

    def test_sqlite_starts_empty_and_leaves_the_json_files_alone(self):
        folder = os.path.join(self.dir, "state")
        before = self.old_files(folder)
        paths = [
            os.path.join(folder, name)
            for name in ("shot_history.json", "reference_shots.json", "beans.json")
        ]
        stores = storage.open_stores(storage.SQLITE, *paths, sim=False)
        self.addCleanup(stores.close)
        history = stores.shot_history
        self.assertEqual(history.list_payload()["count"], 0)
        self.assertEqual(stores.beans.public({}, None)["bags"], [])
        self.assertEqual(stores.references.public(history.beans_of)["beans"], {})
        bag = stores.beans.add({"name": "New bag", "weight_g": 250})
        history.link_bags(stores.beans.active_id)
        record(history)
        stores.references.set(1, None)
        self.assertEqual(history.get(1)["id"], 1)
        self.assertEqual(history.get(1)["bean_bag_id"], bag)
        stores.close()
        self.assertEqual(snapshot(folder, skip="baristaos.db"), before)

    def test_the_empty_history_says_where_the_old_files_are(self):
        home = os.path.join(self.dir, "home")
        folder = os.path.join(home, ".baristaos")
        self.old_files(folder)
        with mock.patch.dict(os.environ, {"HOME": home}):
            paths = [
                f"~/.baristaos/{name}"
                for name in ("shot_history.json", "reference_shots.json", "beans.json")
            ]
            stores = storage.open_stores(storage.SQLITE, *paths, sim=False)
        self.addCleanup(stores.close)
        server = self.server(stores.shot_history, stores.references, stores.beans)
        shots = server.app.test_client().get("/api/status").get_json()["shots"]
        self.assertEqual(shots["count"], 0)
        self.assertEqual(
            shots["before_upgrade"],
            {"folders": ["~/.baristaos"], "setting": "STORAGE_BACKEND=json"},
        )
        # /api/shots stays as it was.
        listed = server.app.test_client().get("/api/shots").get_json()
        self.assertEqual(listed, {"count": 0, "shots": []})
        record(stores.shot_history)
        self.assertNotIn("before_upgrade", server.status_payload()["shots"])

    def test_the_note_names_each_folder_that_holds_an_old_file(self):
        shots = os.path.join(self.dir, "shots", "shot_history.json")
        refs = os.path.join(self.dir, "refs", "reference_shots.json")
        beans = os.path.join(self.dir, "bags", "beans.json")
        for folder in ("shots", "refs", "bags"):
            os.makedirs(os.path.join(self.dir, folder))
        # Only the bags file is left, in its own folder.
        with open(beans + ".bak", "w") as handle:
            handle.write("{}")
        note = storage.before_upgrade_note(shots, refs, beans)
        self.assertEqual(note["folders"], [os.path.dirname(beans)])
        with open(shots, "w") as handle:
            handle.write("{}")
        note = storage.before_upgrade_note(shots, refs, beans)
        self.assertEqual(
            note["folders"], [os.path.dirname(shots), os.path.dirname(beans)]
        )
        # One folder is named once.
        same = [os.path.join(self.dir, "shots", name) for name in ("a", "b")]
        note = storage.before_upgrade_note(shots, *same)
        self.assertEqual(note["folders"], [os.path.dirname(shots)])

    def test_a_bare_file_name_names_the_folder_it_is_in(self):
        folder = os.path.join(self.dir, "work")
        os.makedirs(folder)
        here = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, here)
        with open("shots.json", "w") as handle:
            handle.write("{}")
        note = storage.before_upgrade_note("shots.json", "refs.json", "beans.json")
        self.assertEqual(note["folders"], [os.getcwd()])

    def test_no_old_files_no_note_and_never_on_json(self):
        paths = [
            os.path.join(self.dir, name)
            for name in ("shot_history.json", "reference_shots.json", "beans.json")
        ]
        stores = storage.open_stores(storage.SQLITE, *paths, sim=False)
        self.addCleanup(stores.close)
        self.assertNotIn("before_upgrade", stores.shot_history.status_summary())
        stores.close()
        self.old_files(os.path.join(self.dir, "json"))
        paths = [os.path.join(self.dir, "json", os.path.basename(p)) for p in paths]
        json_stores = storage.open_stores(storage.JSON, *paths, sim=False)
        self.addCleanup(json_stores.close)
        self.assertNotIn("before_upgrade", json_stores.shot_history.status_summary())


class TestReferences(Scratch):
    def test_an_id_no_row_can_hold_is_not_found(self):
        history = self.sqlite_history()
        record(history)
        too_large = 2**63
        self.assertEqual(history.beans_of([too_large, 1]), {1: None})
        client = self.server(history).app.test_client()
        for method in (client.post, client.delete):
            response = method(f"/api/shots/{too_large}/reference", headers=HEADER)
            self.assertEqual(response.status_code, 404, method)
            self.assertEqual(response.get_json(), {"error": "shot not found"})

    def test_a_reference_to_a_stored_shot_not_in_memory_stays(self):
        database = self.database()
        history = self.sqlite_history(database)
        references = SqliteReferenceShots(database)
        record(history)
        history.update(1, {"bean": "Kiambu"})
        record(history)
        references.set(1, "Kiambu")
        references.set(2, None)
        references.set(99, "Gone")
        # As if the summaries of shots 1 and 2 had left memory.
        with history._lock:
            history._shots = [s for s in history._shots if s["id"] > 2]
            history._index = {k: v for k, v in history._index.items() if k > 2}
        payload = references.public(history.beans_of)
        self.assertEqual(payload["beans"], {"kiambu": 1})
        self.assertEqual(payload["default"], 2)
        self.assertEqual(
            self.rows("SELECT bean_key, shot_id FROM reference_shots"), [("kiambu", 1)]
        )

    def test_references_survive_a_restart(self):
        database = self.database()
        history = self.sqlite_history(database)
        references = SqliteReferenceShots(database)
        record(history)
        references.set(1, None)
        references.set_live_overlay(False)
        history.close()
        database = Database(self.path)
        again = SqliteShotHistory(database)
        self.addCleanup(again.close)
        # A running log has always loaded: the references may be pruned.
        self.assertTrue(again.loaded)
        payload = SqliteReferenceShots(database).public(again.beans_of)
        self.assertEqual(payload, {"beans": {}, "default": 1, "live_overlay": False})

    def test_references_are_not_pruned_when_the_shots_fail_to_load(self):
        database = self.database()
        history = self.sqlite_history(database)
        references = SqliteReferenceShots(database)
        record(history)
        history.update(1, {"bean": "Kiambu"})
        references.set(1, "Kiambu")
        history.close()
        self.execute("ALTER TABLE shots RENAME COLUMN bean TO bean_unreadable")
        paths = [
            os.path.join(self.dir, name)
            for name in ("shot_history.json", "reference_shots.json", "beans.json")
        ]
        with self.assertRaises(StorageError):
            storage.open_stores(storage.SQLITE, *paths, sim=False)
        self.assertEqual(
            self.rows("SELECT bean_key, shot_id FROM reference_shots"), [("kiambu", 1)]
        )


class TestClockStep(Scratch):
    def test_unsynced_shots_are_restamped_in_every_stored_row(self):
        wall = Clock(1000.0)
        mono = [50.0]
        with mock.patch("baristaos.shot_history.clock_is_synced", return_value=False):
            history = self.sqlite_history(now=wall)
            record(history)
            record(history)
        history.flush()
        # A third unsynced shot is stored but its summary is not in memory.
        history.close()
        self.execute(
            "INSERT INTO shots VALUES (7, '1970-01-01T00:20:00+00:00', 27.0, 36.0, "
            "9.0, 1.2, 1.4, 0, 0, NULL, NULL, NULL, NULL, NULL, NULL, '[]', NULL)"
        )
        with mock.patch("baristaos.shot_history.clock_is_synced", return_value=False):
            history = self.sqlite_history(now=wall)
        with history._lock:
            history._shots = [s for s in history._shots if s["id"] != 7]
            del history._index[7]
        history._monotonic = lambda: mono[0]
        history._clock_mono = mono[0]
        history._clock_wall = wall.now
        wall.now = NOW
        self.assertTrue(history.observe_clock())
        history.flush()
        stored = dict(self.rows("SELECT id, clock_synced FROM shots"))
        self.assertEqual(stored, {1: 1, 2: 1, 7: 1})
        moved = self.rows("SELECT started_at FROM shots WHERE id = 7")[0][0]
        self.assertGreater(datetime.fromisoformat(moved).timestamp(), NOW - 2000)
        self.assertEqual(
            history.get(1)["started_at"],
            self.rows("SELECT started_at FROM shots WHERE id = 1")[0][0],
        )


class _Workload:
    """The threads of the concurrency test: one saves shots, the others
    edit, read, change bags and references until it is done.

    After its first shot the saver waits until every other thread has done
    a round, so their work falls between two shots, not all before or after.
    """

    SHOTS = 40
    WORKERS: tuple[str, ...] = ("edit", "read", "read2", "bags", "refs")

    def __init__(self, test, history, references, beans, bag, client):
        self.test = test
        self.history = history
        self.references = references
        self.beans = beans
        self.bag = bag
        self.client = client
        self.done = threading.Event()
        self.errors: list[BaseException] = []
        self.rounds = {name: 0 for name in self.WORKERS}
        self.steps: dict[str, Callable[[int], None]] = {
            "edit": self.edit,
            "read": self.read,
            "read2": self.read,
            "bags": self.bags,
            "refs": self.refs,
        }
        # A worker without a step, or a step without a worker, fails here.
        test.assertEqual(set(self.steps), set(self.WORKERS))
        self.first_shot = threading.Event()
        self.ran_between: set[str] = set()
        self.all_ran_between = threading.Event()
        self.between_lock = threading.Lock()

    def thread(self, name: str, start: threading.Barrier) -> threading.Thread:
        def run():
            try:
                start.wait()
                if name == "commit":
                    self.commit()
                else:
                    self.until_done(name)
            except Exception as error:  # pragma: no cover - reported by the test
                self.errors.append(error)
            finally:
                if name == "commit":
                    self.done.set()

        return threading.Thread(target=run, daemon=True)

    def commit(self) -> None:
        record(self.history, plain_points(4.0), seconds=4.0, wait=False)
        self.first_shot.set()
        if not self.all_ran_between.wait(30.0):
            raise AssertionError("not every worker ran between two shots")
        for _ in range(self.SHOTS - 1):
            record(self.history, plain_points(4.0), seconds=4.0, wait=False)

    def until_done(self, name: str) -> None:
        # At least one round each, and more while shots are saved.
        step = self.steps[name]
        while True:
            step(self.rounds[name] + 1)
            self.rounds[name] += 1
            if self.first_shot.is_set():
                with self.between_lock:
                    self.ran_between.add(name)
                    if len(self.ran_between) == len(self.WORKERS):
                        self.all_ran_between.set()
            if self.done.is_set():
                return

    def edit(self, index):
        self.history.update(1, {"dose": 18.0 + index % 5, "note": f"n{index}"})

    def read(self, index):
        self.history.list_payload(limit=5, offset=1)
        self.history.get(1)
        self.history.totals_on_local_day(time.localtime(NOW)[:3])
        self.test.assertEqual(self.client.get("/api/status").status_code, 200)
        self.test.assertEqual(self.client.get("/api/shots/1").status_code, 200)

    def bags(self, index):
        self.beans.edit(self.bag, {"weight_g": 200 + index % 50})
        self.history.bag_usage()

    def refs(self, index):
        self.references.set(1, None)
        self.references.public(self.history.beans_of)
        self.references.clear(1)


class TestThreads(Scratch):
    def test_several_threads_read_and_write_at_once(self):
        database = self.database()
        history = self.sqlite_history(database)
        beans = SqliteBeanBags(database)
        references = SqliteReferenceShots(database)
        server = self.server(history, references, beans)
        bag = beans.add({"name": "Kiambu", "weight_g": 250})
        history.link_bags(beans.active_id)
        record(history)
        load = _Workload(
            self, history, references, beans, bag, server.app.test_client()
        )
        names = load.WORKERS + ("commit",)
        # Every thread starts together, so the work overlaps.
        start = threading.Barrier(len(names), timeout=10)
        threads = [load.thread(name, start) for name in names]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 60
        for thread in threads:
            thread.join(max(deadline - time.monotonic(), 0))
        load.done.set()
        self.assertEqual([t for t in threads if t.is_alive()], [])
        self.assertEqual(load.errors, [])
        for name, count in load.rounds.items():
            self.assertGreater(count, 0, name)
        history.flush()
        self.assertEqual(self.rows("PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM shots"), [(41,)])
        self.assertEqual(history.list_payload()["count"], 41)


class TestStatusWithManyShots(Scratch):
    """``GET /api/status`` with 5,000 shots in the database.

    The limit is 0.5 s for the first poll after start, which reads the
    newest twelve curves, and 0.1 s for a later one, on the development
    machine or a CI runner. It is not a figure for the Pi.
    """

    SHOTS = 5000
    FIRST_POLL_SECONDS = 0.5
    LATER_POLL_SECONDS = 0.1

    def setUp(self):
        super().setUp()
        database = Database(self.path)
        samples = json.dumps(
            [
                {"t": index * 0.25, "head_bar": 9.0, "boiler_bar": 1.2, "flow_mls": 1.4}
                for index in range(121)
            ],
            separators=(",", ":"),
        )
        start = time.time() - self.SHOTS * 3600.0
        rows = []
        for shot_id in range(1, self.SHOTS + 1):
            stamp = datetime.fromtimestamp(start + shot_id * 3600.0).astimezone()
            rows.append(
                (
                    shot_id,
                    stamp.isoformat(timespec="seconds"),
                    27.0,
                    36.0,
                    9.0,
                    1.2,
                    1.4,
                    1,
                    0,
                    18.0 if shot_id % 3 else None,
                    "Kiambu",
                    None,
                    None,
                    None,
                    1 + shot_id % 20,
                    samples,
                )
            )
        with database.transaction() as connection:
            connection.executemany(
                f"INSERT INTO shots VALUES ({', '.join('?' * 16)}, NULL)", rows
            )
        database.close()

    def test_status_stays_fast_with_5000_shots(self):
        history = self.sqlite_history()
        database = history.database
        references = SqliteReferenceShots(database)
        references.set(1, "Kiambu")
        server = self.server(history, references, SqliteBeanBags(database))
        client = server.app.test_client()

        started = time.perf_counter()
        response = client.get("/api/status")
        first = time.perf_counter() - started
        self.assertEqual(response.status_code, 200)
        shots = response.get_json()["shots"]
        self.assertEqual(shots["count"], self.SHOTS)
        self.assertEqual(len(shots["recent"]), 12)
        self.assertEqual(shots["references"]["beans"], {"kiambu": 1})

        later = []
        for _ in range(10):
            started = time.perf_counter()
            self.assertEqual(client.get("/api/status").status_code, 200)
            later.append(time.perf_counter() - started)
        later.sort()
        print(
            f"\n/api/status with {self.SHOTS} shots: first {first * 1000:.1f} ms, "
            f"median later {later[5] * 1000:.1f} ms"
        )
        self.assertLess(first, self.FIRST_POLL_SECONDS)
        self.assertLess(later[5], self.LATER_POLL_SECONDS)
        # Only the newest curves and today's were read into memory.
        self.assertLessEqual(len(history._curves), SqliteShotHistory.RECENT_CURVES)
        self.assertLess(len(history._derived), 60)


if __name__ == "__main__":
    unittest.main()
