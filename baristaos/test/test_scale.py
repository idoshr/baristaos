"""The Bluetooth scale: parsers, connection, live weight and saved yield.

No test uses Bluetooth or needs ``bleak``: the client is a fake.
"""

import contextlib
import io
import json
import os
import sqlite3
import stat
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from baristaos import sqlite_store
from baristaos.app import BaristaOS
from baristaos.json_export import export_json
from baristaos.machine_state import MachineStateClassifier
from baristaos.machine_thresholds import _ENV
from baristaos.scale import (
    MISSING_BLEAK,
    ScaleConfig,
    ScaleInputError,
    ScaleSaveError,
    ScaleService,
    ScaleSettings,
    ScaleUnavailable,
    config_from_body,
)
from baristaos.scale_protocols import (
    ADAPTERS,
    encode_acaia,
    parse_acaia,
    parse_bookoo,
    parse_decent,
    parse_felicita,
    split_acaia,
    xor_checksum,
)
from baristaos.shot_history import ShotHistory
from baristaos.sqlite_store import APPLICATION_ID, Database, StorageError
from baristaos.test.test_main_import import _FOLDERS, _NO_SENSORS, TestMainImport
from baristaos.test.test_sqlite_store import Scratch, record
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

ADDRESS = "AA:BB:CC:DD:EE:FF"
DECENT = ScaleConfig("decent", ADDRESS)
HEADER = {"X-Espresso-Dashboard": "1"}


def with_xor(*data):
    return bytes(data) + bytes([xor_checksum(bytes(data))])


def decent(grams):
    return with_xor(
        0x03, 0xCE, *int(grams * 10).to_bytes(2, "big", signed=True), 0x00, 0x00
    )


def bookoo(raw, sign=ord("+")):
    # 12.3 s, grams, the weight, no flow, 80 % battery.
    return with_xor(
        *(0x03, 0x0B, 0x00, 0x30, 0x0C, 0x02, sign),
        *raw.to_bytes(3, "big"),
        *(0x2B, 0, 0, 80, 0, 50, 1, 1, 0),
    )


def acaia_weight(raw, places=1, negative=False):
    return encode_acaia(
        12, bytes([8, 5]) + raw.to_bytes(4, "little") + bytes([places, 2 * negative])
    )


class TestParsers(unittest.TestCase):
    def test_decent(self):
        # The example on the maker's API page: 10.1 g.
        self.assertEqual(parse_decent(bytes.fromhex("03CE00650000A8")), 10.1)
        self.assertEqual(parse_decent(decent(-5.2)), -5.2)
        # Firmware 1.2 and later: 10 bytes, with a timestamp.
        self.assertEqual(parse_decent(bytes.fromhex("03CA0168010203000000")), 36.0)
        for bad in ("", "03CE", "03CE00650000A9", "03AA01010000A9", "04CE00650000AF"):
            self.assertIsNone(parse_decent(bytes.fromhex(bad)), bad)

    def test_bookoo(self):
        self.assertEqual(parse_bookoo(bookoo(3640)), 36.4)
        self.assertEqual(parse_bookoo(bookoo(18012, ord("-"))), -180.12)
        frame = bookoo(3640)
        self.assertIsNone(parse_bookoo(frame[:-1]))
        self.assertIsNone(parse_bookoo(frame[:-1] + b"\x00"))
        self.assertIsNone(parse_bookoo(b"\x03\x0a" + frame[2:]))

    def test_felicita(self):
        def frame(sign=b"+", digits=b"003640", unit=b" g"):
            return b"\x01\x02" + sign + digits + unit + b"\x00" * 7

        self.assertEqual(parse_felicita(frame()), 36.4)
        self.assertEqual(parse_felicita(frame(sign=b"-")), -36.4)
        self.assertIsNone(parse_felicita(frame(unit=b"oz")))
        self.assertIsNone(parse_felicita(frame(digits=b"00a640")))
        self.assertIsNone(parse_felicita(frame()[:-1]))

    def test_acaia(self):
        self.assertEqual(parse_acaia(acaia_weight(364)), 36.4)
        self.assertEqual(parse_acaia(acaia_weight(3641, 2, True)), -36.41)
        # The answer to a heartbeat carries the weight after a 5.
        beat = bytes([11, 11, 0, 0, 5, 0x6C, 0x01, 0, 0, 1, 0])
        self.assertEqual(parse_acaia(encode_acaia(12, beat)), 36.4)
        for bad in (
            b"",
            b"\xef\xdd\x0c",
            acaia_weight(364, 9),
            encode_acaia(12, bytes([3, 5, 1])),
            encode_acaia(12, bytes([5, 11, 0, 0, 7, 0])),
            encode_acaia(8, bytes([8, 5, 1, 0, 0, 0, 1, 0])),
        ):
            self.assertIsNone(parse_acaia(bad), bad)

    def test_acaia_frames_split_and_joined(self):
        first, second = acaia_weight(100), acaia_weight(200)
        self.assertEqual(split_acaia(b"\x00" + first + second), ([first, second], b""))
        self.assertEqual(split_acaia(first[:6]), ([], first[:6]))
        self.assertEqual(split_acaia(b"\x01\xef"), ([], b"\xef"))
        # A length no message has is skipped, not waited for.
        self.assertEqual(split_acaia(b"\xef\xdd\x0c\xff" + first), ([first], b""))
        adapter = ADAPTERS["acaia"]()
        self.assertIsNone(adapter.feed(first[:6]))
        self.assertEqual(adapter.feed(first[6:] + second), 20.0)

    def test_commands(self):
        self.assertEqual(ADAPTERS["bookoo"]().tare(), [bytes.fromhex("030A01000008")])
        self.assertEqual(ADAPTERS["felicita"]().tare(), [b"T"])
        self.assertEqual(ADAPTERS["acaia"]().tare(), [bytes.fromhex("EFDD04000000")])
        scale = ADAPTERS["decent"]()
        self.assertEqual(scale.tare(), [bytes.fromhex("030F010000010C")])
        self.assertEqual(scale.hello(), [bytes.fromhex("030A0101000009")])
        self.assertEqual(scale.heartbeat(), [bytes.fromhex("030A03FFFF000A")])

    def test_older_and_newer_acaia_identify_differently(self):
        newer, older = ADAPTERS["acaia"](), ADAPTERS["acaia"]()
        older.selected(1)
        self.assertIn(b"012345678901234", newer.hello()[0])
        self.assertIn(b"-" * 15, older.hello()[0])
        self.assertEqual(older.heartbeat(), [bytes.fromhex("EFDD0002000200")])
        self.assertEqual(len(newer.heartbeat()), 2)


class FakeClient:
    """What the service uses of ``bleak.BleakClient``."""

    def __init__(self, scale, on_disconnect):
        self.scale = scale
        self.on_disconnect = on_disconnect
        self.notify = None
        self.services = SimpleNamespace(get_characteristic=self._characteristic)

    def _characteristic(self, uuid):
        if uuid in self.scale.uuids:
            return SimpleNamespace(properties=self.scale.properties)
        return None

    async def connect(self):
        self.scale.attempts += 1
        if self.scale.failures:
            raise self.scale.failures.pop(0)

    async def start_notify(self, uuid, callback):
        self.notify = callback
        self.scale.client = self

    async def write_gatt_char(self, uuid, data, response=False):
        if self.scale.write_error:
            raise self.scale.write_error
        self.scale.written.append((uuid, bytes(data), response))

    async def disconnect(self):
        self.scale.disconnects += 1


class FakeScale:
    """A scale the service can connect to, driven by the test."""

    def __init__(self, protocol="decent"):
        adapter = ADAPTERS[protocol]
        self.uuids = {adapter.notify_uuids[0], adapter.write_uuids[0]}
        self.properties = ["write-without-response"]
        self.failures = []
        self.write_error = None
        self.written = []
        self.attempts = self.disconnects = 0
        self.client = None

    def __call__(self, address, on_disconnect):
        assert address == ADDRESS
        return FakeClient(self, on_disconnect)

    def send(self, data):
        self.client.notify(None, bytearray(data))

    def drop(self):
        self.client.on_disconnect(self.client)


def wait_for(check, message="timed out"):
    deadline = time.monotonic() + 5
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(message)
        time.sleep(0.005)


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        redirect = contextlib.redirect_stdout(self.out)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)
        self.scale = FakeScale()
        self.clock = Clock()

    def service(self, config=DECENT, client=None):
        settings = ScaleSettings(None)
        if config is not None:
            settings.save(config)
        service = ScaleService(
            settings, client or self.scale, retry=(0.01, 0.02), now=self.clock
        )
        self.addCleanup(service.stop)
        return service

    def connected(self, **kwargs):
        service = self.service(**kwargs)
        service.start()
        wait_for(lambda: service.public().get("connected"))
        return service

    def weigh(self, *readings):
        """Each (time, grams), as the scale sends it."""
        for at, grams in readings:
            self.clock.now = at
            self.scale.send(decent(grams))


class TestService(ServiceCase):
    def test_nothing_runs_and_bleak_is_not_imported_without_a_scale(self):
        before = threading.active_count()
        with mock.patch.dict(sys.modules):
            sys.modules.pop("bleak", None)
            service = ScaleService()
            service.start()
            self.assertNotIn("bleak", sys.modules)
        self.assertEqual(threading.active_count(), before)
        self.assertIsNone(service.live())
        self.assertIsNone(service.yield_between(0, 1000))
        with self.assertRaises(ScaleUnavailable):
            service.tare()
        service.stop()
        self.assertEqual(self.out.getvalue(), "")

    def test_connects_and_reads(self):
        service = self.connected()
        self.assertEqual(self.scale.written[0][1], bytes.fromhex("030A0101000009"))
        empty = {"connected": True, "weight_g": None, "flow_gs": None}
        self.assertEqual(service.live(), empty)
        self.weigh((100.0, 10.0), (100.5, 11.0), (101.0, 12.0))
        self.assertEqual(
            service.live(), {"connected": True, "weight_g": 12.0, "flow_gs": 2.0}
        )
        self.scale.send(b"noise")
        self.assertEqual(service.live()["weight_g"], 12.0)
        # A reading that stopped coming is not shown as live.
        self.clock.now = 104.0
        self.assertEqual(service.live(), empty)
        # A cup put down is not flow, and nor is one taken off.
        self.weigh((105.0, 0.0), (106.0, 180.0))
        self.assertIsNone(service.live()["flow_gs"])

    def test_a_dropped_scale_is_connected_again(self):
        service = self.connected()
        self.scale.failures = [OSError("no adapter"), OSError("no adapter")]
        self.scale.drop()
        wait_for(lambda: self.scale.attempts == 4)
        wait_for(lambda: service.public()["connected"])
        self.assertIsNone(service.public()["problem"])
        self.assertEqual(self.scale.disconnects, 3)
        # One line for the outage, not one for each try.
        self.assertEqual(self.out.getvalue().count("Can't reach the scale"), 1)

    def test_a_weight_from_before_a_drop_is_not_live(self):
        service = self.connected()
        self.weigh((100.0, 36.0), (100.2, 36.0))
        self.scale.drop()
        wait_for(lambda: self.scale.attempts == 2)
        wait_for(lambda: service.public()["connected"])
        self.assertEqual(
            service.live(), {"connected": True, "weight_g": None, "flow_gs": None}
        )
        # Still there for the yield of the shot it belongs to.
        self.assertEqual(service.yield_between(99.0, 100.2), 36.0)
        self.weigh((100.4, 37.0))
        self.assertEqual(service.live()["weight_g"], 37.0)

    def test_two_apps_on_one_service(self):
        service = self.connected()
        service.start()
        service.stop()
        self.assertTrue(service.public()["connected"])
        service.stop()
        self.assertFalse(service.public()["connected"])
        # One stop too many does not count against the next start.
        service.stop()
        service.start()
        wait_for(lambda: service.public()["connected"])

    def test_a_scale_of_another_kind_is_said(self):
        self.scale.uuids = {"something-else"}
        service = self.service()
        service.start()
        wait_for(lambda: service.public()["problem"])
        self.assertIn("does not answer as a Decent Scale", service.public()["problem"])
        self.assertFalse(service.live()["connected"])

    def test_missing_bleak_is_one_line_and_no_retry(self):
        settings = ScaleSettings(None)
        settings.save(DECENT)
        service = ScaleService(settings, retry=(0.01, 0.02))
        self.addCleanup(service.stop)
        # None makes the import fail, installed or not.
        with mock.patch.dict(sys.modules, {"bleak": None}):
            service.start()
            wait_for(lambda: service.public()["problem"])
            service._link.join(5)
        self.assertFalse(service._link._thread.is_alive())
        self.assertEqual(self.out.getvalue(), MISSING_BLEAK + "\n")
        self.assertFalse(service.live()["connected"])

    def test_tare(self):
        self.scale.properties = ["write"]
        service = self.connected()
        service.tare()
        _, data, response = self.scale.written[-1]
        self.assertEqual(data, bytes.fromhex("030F010000010C"))
        # This one takes only writes it answers.
        self.assertTrue(response)
        self.scale.write_error = OSError("gone")
        with self.assertRaises(ScaleUnavailable):
            service.tare()

    def test_a_heartbeat_is_sent(self):
        with mock.patch.object(ADAPTERS["decent"], "heartbeat_seconds", 0.01):
            self.connected()
            beat = bytes.fromhex("030A03FFFF000A")
            wait_for(lambda: beat in [item[1] for item in self.scale.written])

    def test_changing_the_scale_drops_the_old_one(self):
        service = self.connected()
        old = self.scale.client
        self.weigh((100.0, 50.0))
        service.save(ScaleConfig("decent", ADDRESS))
        wait_for(lambda: self.scale.client is not old)
        wait_for(lambda: service.public()["connected"])
        self.assertGreaterEqual(self.scale.disconnects, 1)
        old.notify(None, decent(99))
        self.assertIsNone(service.live()["weight_g"])
        service.clear()
        self.assertEqual(service.public()["configured"], False)
        self.assertIsNone(service.live())
        wait_for(lambda: self.scale.disconnects == 2)

    def test_stop_and_start_again(self):
        service = self.connected()
        service.stop()
        self.assertEqual(self.scale.disconnects, 1)
        self.assertFalse(service.live()["connected"])
        service.start()
        wait_for(lambda: service.public()["connected"])


class TestYield(ServiceCase):
    def setUp(self):
        super().setUp()
        self.svc = self.connected()

    def pour(self, seconds=20, rate=1.8, start=100.0):
        steps = [n / 5 for n in range(seconds * 5 + 1)]
        self.weigh(*((start + t, round(t * rate, 1)) for t in steps))

    def test_the_final_weight_with_the_last_drops(self):
        self.pour()
        self.weigh((120.5, 36.8), (121.0, 37.2), (121.5, 37.2))
        self.assertEqual(self.svc.yield_between(100.0, 120.0), 37.2)

    def test_a_cup_lifted_before_the_shot_is_saved(self):
        self.pour()
        self.weigh((121.0, 37.0), (121.2, 12.0), (121.4, -180.0), (121.6, -180.0))
        self.assertEqual(self.svc.yield_between(100.0, 120.0), 37.0)

    def test_another_cup_put_down_later_is_not_the_yield(self):
        self.pour()
        self.weigh((126.0, 200.0), (126.2, 200.0))
        self.assertEqual(self.svc.yield_between(100.0, 120.0), 36.0)

    def test_a_cup_swapped_as_the_last_drops_fall(self):
        self.pour()
        self.weigh((121.0, -180.0), (121.2, -180.0), (122.0, 200.0), (122.2, 200.0))
        self.assertEqual(self.svc.yield_between(100.0, 120.0), 36.0)

    def test_the_yield_outlives_the_longest_wait_for_the_save(self):
        # The pulse window, the dwell and the pause all pass before the save.
        longest = sum(
            _ENV[field][2]
            for field in ("brew_pulse_window", "dwell_seconds", "shot_merge_seconds")
        )
        self.pour()
        self.weigh(*((120.0 + n / 5, 36.0) for n in range(1, int(longest) * 5 + 50)))
        self.assertEqual(self.svc.yield_between(100.0, 120.0), 36.0)

    def test_weights_only_after_the_water_stopped_give_no_yield(self):
        self.weigh((121.0, 36.0), (121.2, 36.0))
        self.assertIsNone(self.svc.yield_between(100.0, 120.0))

    def test_a_scale_that_dropped_out_gives_no_yield(self):
        self.pour(seconds=10)
        self.assertIsNone(self.svc.yield_between(100.0, 125.0))

    def test_an_empty_scale_gives_no_yield(self):
        self.weigh(*((100.0 + n / 5, 0.1) for n in range(100)))
        self.assertIsNone(self.svc.yield_between(100.0, 119.0))

    def test_weights_from_before_the_shot_do_not_count(self):
        self.weigh((98.0, 200.0), (98.2, 200.0))
        self.assertIsNone(self.svc.yield_between(99.0, 100.0))


class TestSettings(Scratch):
    def setUp(self):
        super().setUp()
        self.file = os.path.join(self.dir, "state", "scale.json")

    def test_saved_private_and_read_back(self):
        settings = ScaleSettings(self.file)
        self.assertIsNone(settings.load())
        settings.save(DECENT)
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        self.assertEqual(os.listdir(os.path.dirname(self.file)), ["scale.json"])
        self.assertEqual(ScaleSettings(self.file).load(), DECENT)
        self.assertEqual(ScaleService(ScaleSettings(self.file)).state_path, self.file)
        os.chmod(self.file, 0o644)
        with contextlib.redirect_stdout(io.StringIO()):
            settings.load()
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        settings.clear()
        settings.clear()
        self.assertFalse(os.path.exists(self.file))

    def test_an_unreadable_file_counts_as_none_and_is_kept(self):
        os.makedirs(os.path.dirname(self.file))
        for text in ("{", "[]", '{"version": 2}', '{"version": 1, "protocol": "x"}'):
            with open(self.file, "w", encoding="utf-8") as handle:
                handle.write(text)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertIsNone(ScaleSettings(self.file).load())
            self.assertIn("Ignoring unreadable scale settings", out.getvalue())
            with open(self.file, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), text)

    def test_what_is_refused(self):
        good = {"protocol": "acaia", "address": " aa:bb:cc:dd:ee:ff "}
        self.assertEqual(config_from_body(good), ScaleConfig("acaia", ADDRESS))
        for body, field in (
            (None, None),
            (dict(good, extra=1), None),
            (dict(good, protocol="other"), "protocol"),
            (dict(good, protocol=["acaia"]), "protocol"),
            (dict(good, address="AA:BB"), "address"),
            (dict(good, address=5), "address"),
        ):
            with self.assertRaises(ScaleInputError) as caught:
                config_from_body(body)
            self.assertEqual(caught.exception.field, field)

    def test_a_failed_write_keeps_the_old_scale(self):
        settings = ScaleSettings(self.file)
        settings.save(DECENT)
        service = ScaleService(settings)
        with mock.patch("baristaos.scale.write_private", side_effect=OSError("full")):
            with self.assertRaises(ScaleSaveError):
                service.save(ScaleConfig("acaia", ADDRESS))
        with mock.patch("baristaos.scale.remove_private", side_effect=OSError("ro")):
            with self.assertRaises(ScaleSaveError):
                service.clear()
        self.assertEqual(service.public()["protocol"], "decent")


class TestRoutes(ServiceCase):
    def setUp(self):
        super().setUp()
        self.svc = self.service(config=None)
        self.server = StatusServer(
            port=0,
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
            scale=self.svc,
        )
        self.client = self.server.app.test_client()
        self.body = {"protocol": "decent", "address": ADDRESS}

    def test_writes_need_the_dashboard_header(self):
        for method, path in (
            ("post", "/api/scale"),
            ("delete", "/api/scale"),
            ("post", "/api/scale/tare"),
        ):
            answer = getattr(self.client, method)(path, json=self.body)
            self.assertEqual(answer.status_code, 403, path)
        self.assertFalse(self.client.get("/api/scale").get_json()["configured"])

    def test_save_tare_and_remove(self):
        self.svc.start()
        tare = self.client.post("/api/scale/tare", headers=HEADER)
        self.assertEqual(tare.status_code, 409)
        bad = self.client.post("/api/scale", json={}, headers=HEADER)
        self.assertEqual((bad.status_code, bad.get_json()["field"]), (400, "protocol"))
        saved = self.client.post("/api/scale", json=self.body, headers=HEADER)
        self.assertEqual(saved.get_json()["address"], ADDRESS)
        wait_for(lambda: self.client.get("/api/scale").get_json()["connected"])
        tare = self.client.post("/api/scale/tare", headers=HEADER)
        self.assertEqual(tare.status_code, 200)
        gone = self.client.delete("/api/scale", headers=HEADER)
        self.assertFalse(gone.get_json()["configured"])

    def test_a_failed_save_or_remove_is_503(self):
        error = ScaleSaveError("disk full")
        with mock.patch.object(self.svc.settings, "save", side_effect=error):
            answer = self.client.post("/api/scale", json=self.body, headers=HEADER)
        self.assertEqual(answer.status_code, 503)
        with mock.patch.object(self.svc.settings, "clear", side_effect=error):
            answer = self.client.delete("/api/scale", headers=HEADER)
        self.assertEqual(answer.status_code, 503)

    def test_the_status_block_is_there_only_for_a_shot_with_a_scale(self):
        running = {"shot": {"seconds": 5.0, "ml": 6.0}, "today": {}}
        self.assertNotIn("scale", self.server.status_payload())
        with mock.patch.object(
            self.server.classifier, "snapshot_with_on_seconds", lambda: (running, None)
        ):
            self.assertNotIn("scale", self.server.status_payload())
            self.svc.save(DECENT)
            self.assertEqual(
                self.server.status_payload()["scale"],
                {"connected": False, "weight_g": None, "flow_gs": None},
            )
        self.assertNotIn("scale", self.server.status_payload())


class TestSavedShots(Scratch):
    def test_both_backends_store_and_serve_the_yield(self):
        for history in (self.sqlite_history(), self.json_history()):
            with self.subTest(type(history).__name__):
                self.assertNotIn("yield_g", record(history))
                seen = []
                history.link_scale(lambda *span, seen=seen: seen.append(span) or 36.44)
                shot = record(history)
                self.assertEqual(shot["yield_g"], 36.4)
                self.assertNotIn("brew_ratio", shot)
                self.assertLessEqual(*seen[0])
                shot = history.update(shot["id"], {"dose": 18.0})
                self.assertEqual(shot["brew_ratio"], 2.02)
                shot = history.update(shot["id"], {"dose": 20.0})
                self.assertEqual(shot["brew_ratio"], 1.82)
                self.assertNotIn(
                    "brew_ratio", history.update(shot["id"], {"dose": None})
                )
                history.update(shot["id"], {"dose": 18.0})
                with self.assertRaises(ValueError):
                    history.update(shot["id"], {"yield_g": 1})
                history.close()
        self.assertEqual(
            self.rows("SELECT id, yield_g FROM shots"), [(1, None), (2, 36.4)]
        )
        with open(os.path.join(self.dir, "shot_history.json")) as handle:
            text = handle.read()
        self.assertIn('"yield_g":36.4', text)
        self.assertNotIn("brew_ratio", text)
        for history in (self.sqlite_history(), self.json_history()):
            shots = history.list_payload()["shots"]
            self.assertEqual(
                (shots[0]["yield_g"], shots[0]["brew_ratio"]), (36.4, 2.02)
            )
            self.assertNotIn("yield_g", shots[1])

    def test_a_scale_that_fails_never_loses_the_shot(self):
        history = ShotHistory(state_path=None)
        for bad in (mock.Mock(side_effect=OSError("x")), lambda *_: float("nan")):
            history.link_scale(bad)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertNotIn("yield_g", record(history))
        self.assertEqual(history.list_payload()["count"], 2)

    def test_a_bad_stored_yield_is_left_off(self):
        with open(os.path.join(self.dir, "shot_history.json"), "w") as handle:
            shot = {"id": 1, "started_at": "2026-12-10T08:00:00+00:00"}
            shot.update(seconds=27, ml=36, yield_g="heavy")
            json.dump({"version": 1, "shots": [shot]}, handle)
        self.assertNotIn("yield_g", self.json_history().get(1))

    def test_a_yield_no_scale_could_weigh_is_left_off(self):
        with open(os.path.join(self.dir, "shot_history.json"), "w") as handle:
            shot = {"id": 1, "started_at": "2026-12-10T08:00:00+00:00"}
            shot.update(seconds=27, ml=36, dose=0.1, yield_g=1e308)
            json.dump({"version": 1, "shots": [shot]}, handle)
        shot = self.json_history().get(1)
        self.assertEqual(shot["dose"], 0.1)
        self.assertNotIn("yield_g", shot)
        self.assertNotIn("brew_ratio", shot)

    def yield_spans(self, stall_at=None):
        """The spans asked of the scale for a shot whose last pulse is at 120 s.

        With ``stall_at``, no tick runs from then until 122 s.
        """
        clock = Clock()
        meter = mock.Mock(pulses_per_liter=1000.0, pulses=0)
        meter.last_pulse_at.side_effect = lambda now: min(now, 120.0)
        meter.pulses_within.side_effect = lambda now, window: (
            2 if now - window < 120.0 else 0
        )
        meter.count_before.return_value = 0
        meter.flowing_seconds.return_value = 20.0
        spans = []
        history = ShotHistory(state_path=None)
        history.link_scale(lambda *span: spans.append(span))
        classifier = MachineStateClassifier(shot_history=history)
        with mock.patch("baristaos.machine_state.monotonic", clock), mock.patch.object(
            history, "_monotonic", clock
        ):
            while clock.now < 125.0:
                meter.pulses = int((min(clock.now, 120.0) - 100.0) * 2)
                # The head vents after the pulse gate would have closed.
                head = 9.0 if clock.now <= 121.0 else 0.0
                classifier.update(head, 1.2, 2.0, 0.0, flow_sensor=meter)
                clock.now = 122.0 if clock.now == stall_at else clock.now + 0.25
        return spans

    def test_the_water_stops_at_the_last_pulse(self):
        self.assertEqual([end for _, end in self.yield_spans()], [120.0])

    def test_a_stall_over_the_end_still_finds_the_last_pulse(self):
        spans = self.yield_spans(stall_at=117.0)
        self.assertEqual([end for _, end in spans], [120.0])

    def test_the_app_without_a_dashboard_uses_the_scale(self):
        scale = mock.Mock(spec=ScaleService)
        scale.yield_between.return_value = 30.0
        sensor = SimpleNamespace(name="Lamp", message="on", read=lambda: None)
        app = BaristaOS(digital_sensors=[sensor], scale=scale, render_interval=0)
        self.assertEqual(record(app.shot_history)["yield_g"], 30.0)
        app.run(max_ticks=1)
        scale.start.assert_called_once_with()
        scale.stop.assert_called_once_with()
        # Another app may share the scale: only a start is undone.
        app.shutdown()
        scale.stop.assert_called_once_with()
        app.run(max_ticks=1)
        self.assertEqual(scale.start.call_count, 2)
        self.assertEqual(scale.stop.call_count, 2)


class TestMigration(Scratch):
    def version_1(self, marked=True):
        """A database as the release before the scale left it."""
        columns = [name for name in sqlite_store._SHOT_COLUMNS if name != "yield_g"]
        self.execute(
            *sqlite_store._SCHEMA_1,
            "INSERT INTO meta VALUES ('schema_version', 1), ('next_id', 9)",
            f"INSERT INTO shots ({', '.join(columns)}, samples_json) VALUES "
            "(7, '2026-12-10T08:00:00+00:00', 27.0, 36.0, 9.1, 1.2, 1.5, 1, 0, 18.0, "
            "'Kiambu', '2.5', 'Sweet', 4, 1, "
            """'[{"t":0.0,"head_bar":9.0,"boiler_bar":1.2,"flow_mls":1.4}]'), """
            "(8, '2026-12-11T08:00:00+00:00', 26.0, 35.0, 9.0, 1.2, 1.5, 1, 0, NULL, "
            "NULL, NULL, NULL, NULL, NULL, '[]')",
            "INSERT INTO reference_shots VALUES ('kiambu', 7)",
            "INSERT INTO reference_settings VALUES (NULL, 1)",
            "INSERT INTO bean_bags VALUES (1, 'Kiambu', NULL, NULL, 250.0, NULL, 0)",
            "INSERT INTO bean_settings VALUES (2, 1, 3)",
            "PRAGMA user_version = 1",
            f"PRAGMA application_id = {APPLICATION_ID if marked else 0}",
        )

    def everything(self):
        tables = ("reference_shots", "reference_settings", "bean_bags", "bean_settings")
        columns = [name for name in sqlite_store._SHOT_COLUMNS if name != "yield_g"]
        found = {name: self.rows(f"SELECT * FROM {name}") for name in tables}
        found["shots"] = self.rows(
            f"SELECT {', '.join(columns)}, samples_json FROM shots"
        )
        return found

    def test_every_row_is_kept_and_the_yield_is_empty(self):
        for marked in (True, False):
            with self.subTest(marked=marked):
                self.version_1(marked)
                before = self.everything()
                Database(self.path).close()
                self.assertEqual(self.everything(), before)
                self.assertEqual(self.rows("PRAGMA user_version"), [(2,)])
                self.assertEqual(
                    self.rows("SELECT value FROM meta WHERE key = 'schema_version'"),
                    [(2,)],
                )
                self.assertEqual(
                    self.rows("SELECT yield_g FROM shots"), [(None,), (None,)]
                )
                history = self.sqlite_history()
                shot = history.get(7)
                self.assertEqual((shot["dose"], shot["note"]), (18.0, "Sweet"))
                self.assertEqual(len(shot["samples"]), 1)
                self.assertNotIn("yield_g", shot)
                history.link_scale(lambda start, end: 36.0)
                self.assertEqual(record(history)["id"], 9)
                history.close()
                for name in sqlite_store.database_names(self.path):
                    if os.path.exists(name):
                        os.remove(name)

    def test_a_migrated_database_has_a_new_ones_tables(self):
        self.version_1()
        Database(self.path).close()
        connection = sqlite3.connect(self.path)
        self.addCleanup(connection.close)
        self.assertEqual(
            sqlite_store._schema_objects(connection), sqlite_store._our_objects()
        )

    def test_a_migration_that_fails_changes_nothing(self):
        self.version_1()
        before = self.everything()
        with mock.patch.object(sqlite_store, "APPLICATION_ID", APPLICATION_ID):
            with mock.patch.object(
                sqlite_store, "_ADD_YIELD", "ALTER TABLE gone ADD COLUMN x"
            ):
                with self.assertRaises(StorageError):
                    Database(self.path)
        self.assertEqual(self.rows("PRAGMA user_version"), [(1,)])
        self.assertEqual(self.everything(), before)
        Database(self.path).close()
        self.assertEqual(self.rows("PRAGMA user_version"), [(2,)])

    def export(self):
        names = ("shot_history.json", "reference_shots.json", "beans.json")
        paths = [os.path.join(self.dir, name) for name in names]
        out = os.path.join(self.dir, "export")
        export_json(self.path, out, *paths)
        with open(os.path.join(out, names[0]), encoding="utf-8") as handle:
            return json.load(handle)["shots"]

    def test_the_export_keeps_the_yield(self):
        history = self.sqlite_history()
        record(history)
        history.link_scale(lambda start, end: 36.0)
        record(history)
        history.close()
        plain, weighed = self.export()
        self.assertNotIn("yield_g", plain)
        self.assertEqual(weighed["yield_g"], 36.0)
        self.assertNotIn("brew_ratio", weighed)

    def test_the_export_reads_a_version_1_database_without_changing_it(self):
        self.version_1()
        shots = self.export()
        self.assertEqual([shot["id"] for shot in shots], [7, 8])
        self.assertNotIn("yield_g", shots[0])
        self.assertEqual(self.rows("PRAGMA user_version"), [(1,)])


class TestMain(unittest.TestCase):
    """``main.py`` in its own interpreter, with its own home."""

    setUp = TestMainImport.setUp
    _run = TestMainImport._run

    def test_the_file_is_never_another_state_file(self):
        script = (
            _NO_SENSORS
            + _FOLDERS
            + """
state = "~/a/"
for name, words in (
    ("shots.json", "also a state file"),
    ("beans.json.bak", "also a state file"),
    ("sim_baristaos.db", "database"),
    ("flow.json", "also a state file"),
    ("visualizer.json", "also the Visualizer file"),
):
    environ = folder(
        "a",
        VISUALIZER_STATE="~/a/visualizer.json",
        FLOW_CALIBRATION_PATH="~/a/flow.json",
        SHOT_HISTORY_STATE="~/a/shots.json",
        BEAN_BAGS_STATE="~/a/beans.json",
        SCALE_STATE=state + name,
    )
    for enabled in ("true", "false"):
        if enabled == "false" and name == "visualizer.json":
            continue
        try:
            main.build_from_env(sim=True, environ=dict(environ, WEB_ENABLE=enabled))
        except ValueError as error:
            assert "SCALE_STATE" in str(error) and words in str(error), error
        else:
            raise AssertionError((name, enabled))

_, _, _, serve, _ = main.build_from_env(
    sim=True, environ=folder("b", SCALE_STATE="~/b/scale.json")
)
assert serve.scale.state_path.endswith("/b/scale.json")
for clash, words in (
    ({"SCALE_STATE": "~/b/shots2.json", "SHOT_HISTORY_STATE": "~/b/shots2.json"},
     "also a state file"),
    ({"VISUALIZER_STATE": "~/b/scale.json"}, "scale settings file of an open"),
    ({"REFERENCE_SHOTS_STATE": "~/b/scale.json"}, "scale settings file of an open"),
    ({"WATER_TANK_STATE": "~/b/scale.json"}, "scale settings file of an open"),
):
    try:
        main.build_from_env(sim=True, environ=folder("c", **clash))
    except ValueError as error:
        assert words in str(error), (clash, error)
    else:
        raise AssertionError(clash)

# Dashboards on one settings file share the service, so none keeps a scale
# that another has removed.
_, _, _, second, _ = main.build_from_env(
    sim=True, environ=folder("d", SCALE_STATE="~/b/scale.json")
)
assert second is not serve and second.scale is serve.scale
_, _, _, third, _ = main.build_from_env(
    sim=True, environ=folder("e", SCALE_STATE="~/e/scale.json")
)
assert third.scale is not serve.scale
print("scale-files-ok")
"""
        )
        result = self._run(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("scale-files-ok", result.stdout)

    def test_the_default_paths(self):
        import main

        with mock.patch.dict(os.environ):
            os.environ.pop("SCALE_STATE", None)
            self.assertEqual(main._scale_path(False), "~/.baristaos/scale.json")
            self.assertEqual(main._scale_path(True), "~/.baristaos/sim_scale.json")
            os.environ["SCALE_STATE"] = "/srv/s.json"
            self.assertEqual(main._scale_path(True), "/srv/s.json")


del TestMainImport


if __name__ == "__main__":
    unittest.main()
