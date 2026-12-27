"""The optional MQTT publisher. No broker, and paho-mqtt is not needed."""

import contextlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import jsonschema
import yaml

from baristaos import mqtt
from baristaos.app import BaristaOS
from baristaos.mqtt import (
    MqttConfig,
    MqttInputError,
    MqttLibraryMissing,
    MqttPublisher,
    MqttSaveError,
    MqttSettings,
    config_from_body,
    discovery_messages,
    state_messages,
)
from baristaos.shot_history import ShotHistory
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer

ROOT = Path(__file__).resolve().parents[2]
HEADER = {"X-Espresso-Dashboard": "1"}
PASSWORD = "crema-s3cret"
BODY = {"host": "broker.local", "username": "ido", "password": PASSWORD}
LAN = {"REMOTE_ADDR": "192.168.1.50"}
AVAILABLE = "baristaos/availability"


def sample(**changes):
    snapshot = {
        "machine": {
            "state": "brewing",
            "label": "Shot running",
            "severity": "good",
            "shot": {"seconds": 12.3, "ml": 14.5},
            "today": {"shots": 4, "ml": 150.0},
            "volume_suspect": False,
        },
        "tank": {
            "remaining_ml": 1500.0,
            "percent": 75,
            "used_ml": 500.0,
            "suspect_adjusted": False,
        },
        "last_shot": {
            "seconds": 27.0,
            "ml": 36.4,
            "bean": "Kiambu",
            "rating": 4,
            "started_at": "2026-12-24T08:00:00+02:00",
            "volume_suspect": False,
            "possible_channeling": False,
        },
    }
    snapshot.update(changes)
    return snapshot


def wait_for(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.005)
    raise AssertionError("timed out")


class Reason:
    def __init__(self, text="Success"):
        self.text = text
        self.is_failure = text != "Success"

    def __str__(self):
        return self.text


class FakeClient:
    """The part of a paho client the publisher uses."""

    def __init__(self, reason="Success", connect_error=None):
        self.reason = Reason(reason)
        self.connect_error = connect_error
        self.on_connect = None
        self.will = None
        self.published = []
        self.answered = False
        self.lost = False
        # True while the socket takes nothing: a message stays in the buffer.
        self.blocked = False
        self.disconnected = False

    def will_set(self, topic, payload, qos, retain):
        self.will = (topic, payload, retain)

    def connect(self, host, port, keepalive):
        assert self.will is not None, "the last will goes with the connect"
        if self.connect_error is not None:
            raise self.connect_error

    def loop(self, timeout):
        if self.lost:
            return 7
        if not self.answered:
            self.answered = True
            self.on_connect(self, None, {}, self.reason, None)
            return 5 if self.reason.is_failure else 0
        time.sleep(min(timeout, 0.005))
        return 0

    def publish(self, topic, payload, qos, retain):
        self.published.append((topic, payload, retain))
        return types.SimpleNamespace(
            rc=7 if self.lost else 0, is_published=lambda: not self.blocked
        )

    def disconnect(self):
        self.disconnected = True

    def want_write(self):
        return False

    def socket(self):
        return None

    def values(self, topic):
        return [payload for name, payload, _ in self.published if name == topic]


class TestSettings(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "state" / "mqtt.json"
        self.settings = MqttSettings(state_path=str(self.path))

    def mode(self):
        return stat.S_IMODE(self.path.stat().st_mode)

    def test_saved_owner_only_whatever_the_umask(self):
        old = os.umask(0)
        try:
            self.settings.save(config_from_body(BODY))
        finally:
            os.umask(old)
        self.assertEqual(self.mode(), 0o600)
        self.assertEqual(os.listdir(self.path.parent), ["mqtt.json"])
        again = MqttSettings(state_path=str(self.path)).config()
        self.assertEqual(again, config_from_body(BODY))

    def test_a_file_others_can_read_is_made_private(self):
        self.path.parent.mkdir()
        self.path.write_text(json.dumps(BODY))
        self.path.chmod(0o644)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.settings.config().host, "broker.local")
        self.assertEqual(self.mode(), 0o600)

    def test_public_and_repr_hide_the_password(self):
        config = config_from_body(BODY)
        self.settings.save(config)
        public = self.settings.public()
        self.assertEqual(
            public,
            {
                "configured": True,
                "host": "broker.local",
                "port": 1883,
                "username": "ido",
                "tls": False,
                "topic_prefix": "baristaos",
                "password_saved": True,
            },
        )
        self.assertNotIn(PASSWORD, repr(config) + str(config))

    def test_an_unreadable_file_is_logged_and_never_touched(self):
        self.path.parent.mkdir()
        for text in (
            '{"host": "broker.local", "password": "%s"' % PASSWORD,
            "[]",
            '{"host": ""}',
            '{"version": 99, "host": "broker.local"}',
        ):
            with self.subTest(text=text):
                self.path.write_text(text)
                self.path.chmod(0o600)
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertIsNone(self.settings.config())
                    self.assertEqual(self.settings.public(), {"configured": False})
                    with self.assertRaises(MqttSaveError):
                        self.settings.save(MqttConfig("other"))
                    with self.assertRaises(MqttSaveError):
                        self.settings.clear()
                self.assertIn(str(self.path), output.getvalue())
                self.assertNotIn(PASSWORD, output.getvalue())
                self.assertEqual(self.path.read_text(), text)

    def test_clear_removes_the_file_and_nothing_saved_is_fine(self):
        self.settings.clear()
        self.settings.save(MqttConfig("broker.local"))
        self.settings.clear()
        self.assertFalse(self.path.exists())
        self.assertIsNone(self.settings.config())

    def test_a_write_that_fails_keeps_the_saved_settings(self):
        self.settings.save(MqttConfig("broker.local"))
        with mock.patch("os.replace", side_effect=PermissionError("no")):
            with self.assertRaises(MqttSaveError):
                self.settings.save(MqttConfig("other"))
        self.assertEqual(self.settings.config().host, "broker.local")
        with mock.patch("os.remove", side_effect=PermissionError("no")):
            with self.assertRaises(MqttSaveError):
                self.settings.clear()
        self.assertEqual(self.settings.config().host, "broker.local")

    def test_defaults_and_refused_values(self):
        self.assertEqual(config_from_body({"host": " h "}), MqttConfig("h"))
        self.assertEqual(config_from_body({"host": "h", "tls": True}).port, 8883)
        self.assertEqual(config_from_body({"host": "fe80::1"}).host, "fe80::1")
        for body, field in (
            (None, None),
            ({"host": "h", "extra": 1}, None),
            ({}, "host"),
            ({"host": "mqtt://h"}, "host"),
            ({"host": "a b"}, "host"),
            ({"host": "h:1883"}, "host"),
            ({"host": "h", "port": 0}, "port"),
            ({"host": "h", "port": True}, "port"),
            ({"host": "h", "port": "1883"}, "port"),
            ({"host": "h", "tls": 1}, "tls"),
            ({"host": "h", "username": 5}, "username"),
            ({"host": "h", "username": "u", "password": "a\nb"}, "password"),
            ({"host": "h", "password": "p"}, "username"),
            ({"host": "h", "topic_prefix": "a/#"}, "topic_prefix"),
            ({"host": "h", "topic_prefix": "/a"}, "topic_prefix"),
            ({"host": "h", "topic_prefix": "$SYS"}, "topic_prefix"),
            ({"host": "h", "topic_prefix": ""}, "topic_prefix"),
        ):
            with self.subTest(body=body):
                with self.assertRaises(MqttInputError) as caught:
                    config_from_body(body)
                self.assertEqual(caught.exception.field, field)


class TestRoutes(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name) / "mqtt.json"
        self.server = StatusServer(
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
            mqtt=MqttSettings(state_path=str(self.path)),
        )
        self.http = self.server.app.test_client()
        output = contextlib.redirect_stdout(io.StringIO())
        self.output = output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def post(self, body, **options):
        return self.http.post("/api/mqtt", json=body, headers=HEADER, **options)

    def test_save_read_and_clear_never_return_the_password(self):
        self.assertEqual(self.http.get("/api/mqtt").get_json(), {"configured": False})
        saved = self.post(BODY)
        self.assertEqual(saved.status_code, 200)
        read = self.http.get("/api/mqtt")
        self.assertEqual(read.get_json(), saved.get_json())
        self.assertTrue(read.get_json()["password_saved"])
        cleared = self.http.delete("/api/mqtt", headers=HEADER)
        self.assertEqual(cleared.get_json(), {"configured": False})
        self.assertFalse(self.path.exists())
        everything = saved.get_data(as_text=True) + read.get_data(as_text=True)
        self.assertNotIn(PASSWORD, everything + self.output.getvalue())

    def test_writes_need_the_dashboard_header(self):
        self.assertEqual(self.post(BODY).status_code, 200)
        before = self.path.read_bytes()
        refused = self.http.post("/api/mqtt", json={"host": "other"})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.http.delete("/api/mqtt").status_code, 403)
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_password_needs_a_private_connection(self):
        refused = self.post(BODY, environ_base=LAN)
        self.assertEqual(refused.status_code, 403)
        self.assertIn("Nothing was saved", refused.get_json()["error"])
        self.assertFalse(self.path.exists())
        secure = self.post(BODY, environ_base=LAN, base_url="https://pi.local")
        self.assertEqual(secure.status_code, 200)

    def test_settings_without_a_password_drop_the_saved_one(self):
        # Any device may post these, and could name its own broker.
        self.post(BODY)
        moved = self.post({"host": "other", "username": "ido"}, environ_base=LAN)
        self.assertEqual(moved.status_code, 200)
        self.assertFalse(moved.get_json()["password_saved"])
        self.assertNotIn(PASSWORD, self.path.read_text())

    def test_bad_settings_are_400_and_change_nothing(self):
        for body, field in (({"host": ""}, "host"), ({"host": "h", "port": 0}, "port")):
            answer = self.post(body)
            self.assertEqual(answer.status_code, 400)
            self.assertEqual(answer.get_json()["field"], field)
        self.assertEqual(self.post([]).status_code, 400)
        self.assertFalse(self.path.exists())

    def test_an_unreadable_file_is_409_and_a_failed_write_503(self):
        with mock.patch("os.replace", side_effect=PermissionError("no")):
            self.assertEqual(self.post(BODY).status_code, 503)
        self.path.write_text("not json")
        self.assertEqual(self.post(BODY).status_code, 409)
        self.assertEqual(self.http.delete("/api/mqtt", headers=HEADER).status_code, 409)
        self.assertEqual(self.path.read_text(), "not json")

    def test_the_answers_match_the_openapi_spec(self):
        spec = yaml.safe_load((ROOT / "contracts" / "openapi.yaml").read_text())
        item = spec["paths"]["/api/mqtt"]
        self.assertEqual(set(item), {"get", "post", "delete"})
        ref = {"$ref": "#/components/parameters/DashboardHeader"}
        for method in ("post", "delete"):
            self.assertIn(ref, item[method]["parameters"])
        schemas = spec["components"]["schemas"]
        account = schemas["MqttSettings"]
        self.assertEqual(set(account["properties"]), set(mqtt._FIELDS))
        jsonschema.validate(BODY, account)
        jsonschema.validate({"configured": False}, schemas["MqttStatus"])
        jsonschema.validate(self.post(BODY).get_json(), schemas["MqttStatus"])


class TestMessages(unittest.TestCase):
    def test_discovery_describes_every_entity(self):
        messages = discovery_messages("home/bar", "1.2.3")
        units = {}
        for topic, payload in messages.items():
            key = re.fullmatch(
                r"homeassistant/sensor/baristaos/(\w+)/config", topic
            ).group(1)
            config = json.loads(payload)
            units[key] = config.get("unit_of_measurement")
            self.assertEqual(config["unique_id"], f"baristaos_{key}")
            self.assertEqual(config["state_topic"], f"home/bar/{key}/state")
            self.assertEqual(
                config["availability"][0]["topic"], "home/bar/availability"
            )
            self.assertEqual(config["device"]["name"], "BaristaOS")
            self.assertEqual(config["device"]["sw_version"], "1.2.3")
            self.assertTrue(config["device"]["model"])
            self.assertNotRegex(payload, r"(?i)\bpull|entity_picture")
        self.assertEqual(
            units,
            {
                "machine_state": None,
                "shot_timer": "s",
                "water_tank": "mL",
                "water_tank_percent": "%",
                "shots_today": None,
                "last_shot": "s",
            },
        )

    def test_states_from_a_running_shot(self):
        messages = state_messages("baristaos", sample())
        states = {
            topic.split("/")[1]: payload
            for topic, payload in messages.items()
            if topic.endswith("/state")
        }
        self.assertEqual(
            states,
            {
                "machine_state": "brewing",
                "shot_timer": "12.3",
                "water_tank": "1500.0",
                "water_tank_percent": "75",
                "shots_today": "4",
                "last_shot": "27.0",
            },
        )
        last = json.loads(messages["baristaos/last_shot/attributes"])
        self.assertEqual(
            (last["ml"], last["bean"], last["rating"]), (36.4, "Kiambu", 4)
        )
        self.assertNotIn("possible_channeling", last)

    def test_a_tank_with_no_size_and_no_shots_are_unknown(self):
        tank = {"remaining_ml": None, "percent": None, "used_ml": 20.0}
        messages = state_messages("b", sample(tank=tank, last_shot=None))
        for key in ("water_tank", "water_tank_percent", "last_shot"):
            self.assertEqual(messages[f"b/{key}/state"], "None")
        self.assertEqual(messages["b/last_shot/attributes"], "{}")

    def test_a_flagged_shot_says_possible_channeling(self):
        shot = dict(sample()["last_shot"], possible_channeling=True)
        messages = state_messages("b", sample(last_shot=shot))
        last = json.loads(messages["b/last_shot/attributes"])
        self.assertIs(last["possible_channeling"], True)


class TestPublisher(unittest.TestCase):
    def setUp(self):
        self.clients = []
        self.queue = []
        self.snapshot = sample()
        self.settings = MqttSettings(state_path=None)
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def publisher(self, **options):
        def factory(config):
            client = self.queue.pop(0) if self.queue else FakeClient()
            self.clients.append(client)
            return client

        options.setdefault("client_factory", factory)
        options.setdefault("min_backoff", 0.01)
        publisher = MqttPublisher(
            self.settings, lambda: self.snapshot, interval=0.01, **options
        )
        self.addCleanup(publisher.stop)
        return publisher

    def online(self, index=0):
        wait_for(
            lambda: len(self.clients) > index
            and self.clients[index].values(AVAILABLE) == ["online"]
        )
        return self.clients[index]

    def test_nothing_runs_until_a_broker_is_saved(self):
        publisher = self.publisher()
        publisher.start()
        self.assertIsNone(publisher._thread)
        self.assertEqual(self.clients, [])
        self.settings.save(MqttConfig("broker.local"))
        self.online()

    def test_everything_is_retained_and_sent_only_on_change(self):
        self.settings.save(MqttConfig("broker.local"))
        self.publisher().start()
        client = self.online()
        self.assertEqual(client.will, (AVAILABLE, "offline", True))
        self.assertTrue(all(retain for _, _, retain in client.published))
        # Discovery, then the states, then online.
        topics = [topic for topic, _, _ in client.published]
        self.assertTrue(topics[0].startswith("homeassistant/"))
        self.assertEqual(topics[-1], AVAILABLE)
        self.assertEqual(len(topics), len(set(topics)))
        count = len(topics)
        time.sleep(0.1)
        self.assertEqual(len(client.published), count)
        tank = dict(self.snapshot["tank"], remaining_ml=1400.0)
        self.snapshot = sample(tank=tank)
        wait_for(lambda: len(client.published) > count)
        time.sleep(0.05)
        self.assertEqual(
            client.published[count:], [("baristaos/water_tank/state", "1400.0", True)]
        )

    def test_a_reconnect_publishes_everything_again(self):
        self.settings.save(MqttConfig("broker.local"))
        self.publisher().start()
        first = self.online()
        before = list(first.published)
        first.lost = True
        second = self.online(1)
        self.assertEqual(second.published, before)
        # No goodbye on the lost one, so the broker sends the last will.
        self.assertFalse(first.disconnected)

    def test_a_stop_says_offline_and_leaves_discovery(self):
        self.settings.save(MqttConfig("broker.local"))
        publisher = self.publisher()
        publisher.start()
        client = self.online()
        publisher.stop()
        self.assertEqual(client.published[-1], (AVAILABLE, "offline", True))
        self.assertTrue(client.disconnected)
        cleared = [t for t, payload, _ in client.published if not payload]
        self.assertEqual(cleared, [])

    def test_new_settings_move_it_and_clearing_ends_it(self):
        self.settings.save(MqttConfig("one"))
        self.publisher().start()
        first = self.online()
        self.settings.save(MqttConfig("two", topic_prefix="other"))
        wait_for(lambda: len(self.clients) == 2)
        self.assertEqual(first.values(AVAILABLE), ["online", "offline"])
        second = self.clients[1]
        wait_for(lambda: second.values("other/availability") == ["online"])
        self.settings.clear()
        wait_for(lambda: second.disconnected)
        self.assertEqual(second.values("other/availability"), ["online", "offline"])
        time.sleep(0.05)
        self.assertEqual(len(self.clients), 2)

    def test_a_change_from_another_dashboard_on_the_file_reaches_it(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = os.path.join(scratch, "mqtt.json")
            self.settings = MqttSettings(state_path=path)
            self.publisher().start()
            unrelated = MqttSettings(state_path=os.path.join(scratch, "other.json"))
            unrelated.on_change = mock.Mock()
            sharing = MqttSettings(state_path=path)
            sharing.save(MqttConfig("broker.local"))
            client = self.online()
            sharing.clear()
            wait_for(lambda: client.disconnected)
            unrelated.on_change.assert_not_called()
            unrelated.save(MqttConfig("elsewhere"))
            unrelated.on_change.assert_called_once_with()
            time.sleep(0.05)
            self.assertEqual(len(self.clients), 1)

    def test_a_thread_that_cannot_start_is_logged_and_tried_again(self):
        publisher = self.publisher()
        publisher.start()
        failing = mock.patch.object(
            threading.Thread, "start", side_effect=RuntimeError("can't start")
        )
        with failing:
            self.settings.save(MqttConfig("broker.local"))
        self.assertIn("MQTT could not start: can't start", self.output.getvalue())
        publisher.stop()  # Nothing to join.
        publisher.start()
        self.online()

    def test_a_thread_that_outlives_its_stop_never_connects_again(self):
        connecting, answer = threading.Event(), threading.Event()
        self.addCleanup(answer.set)
        slow = FakeClient()

        def connect(host, port, keepalive):
            connecting.set()
            answer.wait(5)

        slow.connect = connect
        self.queue = [slow]
        self.settings.save(MqttConfig("broker.local"))
        publisher = self.publisher()
        publisher.start()
        self.assertTrue(connecting.wait(5))
        old = publisher._thread
        with mock.patch.object(threading.Thread, "join"):  # It timed out.
            publisher.stop()
        publisher.start()
        self.online(1)
        answer.set()
        old.join(5)
        self.assertFalse(old.is_alive())
        self.assertTrue(slow.disconnected)
        self.assertEqual(slow.published, [])
        self.assertEqual(len(self.clients), 2)
        self.assertTrue(publisher._thread.is_alive())

    def test_failures_back_off_and_never_log_the_password(self):
        self.queue = [
            FakeClient(connect_error=OSError(f"refused {PASSWORD}")),
            FakeClient(connect_error=OSError("refused")),
            FakeClient(reason="Not authorized"),
        ]
        waits = []
        publisher = self.publisher(min_backoff=0.01, max_backoff=0.02)
        run = publisher._run

        def recorded_run(stop, wake):
            wait = wake.wait

            def recorded(timeout=None):
                waits.append(timeout)
                return wait(timeout)

            wake.wait = recorded
            run(stop, wake)

        publisher._run = recorded_run
        self.settings.save(config_from_body(BODY))
        publisher.start()
        self.online(3)
        self.assertEqual(waits, [0.01, 0.02, 0.02])
        log = self.output.getvalue()
        self.assertIn("refused the login: Not authorized", log)
        self.assertIn("OSError", log)
        self.assertNotIn(PASSWORD, log)

    def test_a_broker_that_never_answers_is_given_up_on(self):
        silent = FakeClient()
        silent.loop = lambda timeout: time.sleep(0.005) or 0
        self.queue = [silent]
        self.settings.save(MqttConfig("broker.local"))
        publisher = self.publisher()
        publisher.CONNACK_TIMEOUT = 0.03
        publisher.start()
        self.online(1)
        self.assertIn("did not answer", self.output.getvalue())

    def test_a_snapshot_that_fails_does_not_end_the_connection(self):
        self.settings.save(MqttConfig("broker.local"))
        publisher = self.publisher()
        good = publisher.source
        publisher.source = mock.Mock(side_effect=ValueError("no reading"))
        publisher.start()
        client = self.online()
        self.assertEqual(client.values("baristaos/machine_state/state"), [])
        publisher.source = good
        wait_for(lambda: client.values("baristaos/machine_state/state"))
        self.assertEqual(len(self.clients), 1)
        self.assertEqual(self.output.getvalue().count("no reading"), 1)

    def test_a_missing_library_is_logged_once_and_nothing_else(self):
        self.settings.save(MqttConfig("broker.local"))
        with mock.patch.dict(sys.modules, {"paho.mqtt.client": None, "paho": None}):
            with self.assertRaises(MqttLibraryMissing):
                mqtt.paho_client(MqttConfig("broker.local"))
            publisher = self.publisher(client_factory=mqtt.paho_client)
            publisher.start()
            wait_for(lambda: "not installed" in self.output.getvalue())
            time.sleep(0.05)
            self.assertTrue(publisher._thread.is_alive())
            publisher.stop()
        self.assertEqual(self.output.getvalue().count("not installed"), 1)

    def test_the_paho_client_gets_the_login_and_a_steady_id(self):
        paho = types.ModuleType("paho.mqtt.client")
        paho.CallbackAPIVersion = types.SimpleNamespace(VERSION2="v2")
        paho.Client = mock.Mock()
        modules = {
            "paho": types.ModuleType("paho"),
            "paho.mqtt": types.ModuleType("paho.mqtt"),
            "paho.mqtt.client": paho,
        }
        modules["paho.mqtt"].client = paho
        modules["paho"].mqtt = modules["paho.mqtt"]
        with mock.patch.dict(sys.modules, modules):
            client = mqtt.paho_client(config_from_body(dict(BODY, tls=True)))
            mqtt.paho_client(MqttConfig("elsewhere"))
        client.username_pw_set.assert_called_once_with("ido", PASSWORD)
        client.tls_set.assert_called_once_with()
        first, second = paho.Client.call_args_list
        self.assertEqual(first, second)
        self.assertLessEqual(len(first.args[1]), 23)


class TestApp(unittest.TestCase):
    def test_the_app_publishes_its_own_machine_tank_and_newest_shot(self):
        history = ShotHistory(state_path=None)
        settings = MqttSettings(state_path=None)
        settings.save(MqttConfig("broker.local"))
        client = FakeClient()
        publisher = MqttPublisher(settings, client_factory=lambda config: client)
        sensor = mock.Mock(spec=["name", "read", "message", "stop"], message="x")
        sensor.name = "Room"
        app = BaristaOS(
            digital_sensors=[sensor],
            tank=WaterTank(capacity_ml=2000, state_path=None),
            shot_history=history,
            render_interval=0.005,
            mqtt=publisher,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            app.run(max_seconds=0.3)
        self.assertEqual(client.values(AVAILABLE), ["online", "offline"])
        self.assertEqual(client.values("baristaos/water_tank/state"), ["2000.0"])
        self.assertEqual(client.values("baristaos/last_shot/state"), ["None"])
        names = [thread.name for thread in threading.enumerate()]
        self.assertNotIn("mqtt-publisher", names)

    def test_every_run_stops_the_publisher_it_started(self):
        mqtt = mock.Mock(spec=MqttPublisher)
        sensor = mock.Mock(spec=["name", "read", "message", "stop"], message="x")
        sensor.name = "Room"
        app = BaristaOS(digital_sensors=[sensor], render_interval=0.005, mqtt=mqtt)
        for _ in range(2):
            mqtt.reset_mock()
            with contextlib.redirect_stdout(io.StringIO()):
                app.run(max_ticks=1)
            self.assertEqual(mqtt.method_calls, [mock.call.start(), mock.call.stop()])


class TestStartup(unittest.TestCase):
    """``main.py`` in its own interpreter, with its own home."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)

    def run_script(self, script, **env):
        merged = {
            key: value
            for key, value in os.environ.items()
            if not key.endswith(("_STATE", "_PATH", "_DIR"))
        }
        merged.update(
            PATH=os.environ.get("PATH", ""),
            HOME=str(self.home),
            HA_ENABLE="false",
            WEB_PORT="0",
            WEB_ENABLE="true",
            STORAGE_BACKEND="sqlite",
        )
        merged.update(env)
        done = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            env=merged,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout

    SIM = """
import sys, threading
sys.modules["paho"] = None  # As on a core install, without the extra.
from baristaos.app import BaristaOS
run = BaristaOS.run
def short(self, **_):
    run(self, max_seconds=0.5)
    print("mqtt thread", self._mqtt._generation, self.ticks > 0)
BaristaOS.run = short
import main
assert main.main(["--sim"]) == 0
"""

    def test_a_core_install_starts_with_and_without_settings(self):
        for web in ("true", "false"):
            with self.subTest(web=web):
                self.assertNotIn("paho-mqtt", self.run_script(self.SIM, WEB_ENABLE=web))
        state = self.home / ".baristaos"
        self.assertFalse((state / "sim_mqtt.json").exists())
        (state / "sim_mqtt.json").write_text('{"host": "127.0.0.1"}')
        for web in ("true", "false"):
            with self.subTest(web=web, configured=True):
                printed = self.run_script(self.SIM, WEB_ENABLE=web)
                self.assertEqual(printed.count("paho-mqtt is not installed"), 1)

    def test_the_file_is_never_another_state_file(self):
        script = """
import os
import main

def refused(environ, words):
    try:
        main.build_from_env(sim=True, environ=environ)
    except ValueError as error:
        assert words in str(error), (environ, error)
    else:
        raise AssertionError(f"accepted: {environ}")

HOME = "~/.baristaos/"
for web in ("true", "false"):
    for backend in ("sqlite", "json"):
        base = {"WEB_ENABLE": web, "STORAGE_BACKEND": backend}
        for name in (
            "sim_shot_history.json",
            "sim_beans.json.bak",
            "sim_reference_shots.json",
            "sim_water_tank.json",
            "sim_machine_profile.json",
            "sim_baristaos.db-wal",
            "flow.json",
            "pressure_head.json",
        ):
            refused(dict(base, MQTT_STATE=HOME + name), "MQTT_STATE")
    refused({"WEB_ENABLE": web, "MQTT_STATE": HOME + "sim_visualizer.json"},
            "also the Visualizer file")
    refused({"WEB_ENABLE": web, "SCALE_STATE": HOME + "sim_visualizer.json"},
            "also the Visualizer file")
    refused({"WEB_ENABLE": web, "SCALE_STATE": HOME + "sim_mqtt.json"},
            "also the MQTT settings file")
assert not os.path.exists(os.path.expanduser(HOME + "sim_baristaos.db"))

os.environ["WEB_ENABLE"] = "true"
_, _, _, serve, _ = main.build_from_env(sim=True)
assert serve.mqtt.state_path.endswith("sim_mqtt.json"), serve.mqtt.state_path
refused({"MQTT_STATE": HOME + "other.json"}, "MQTT_STATE")

def folder(**settings):
    environ = {
        "MACHINE_PROFILE_STATE": "~/two/profile.json",
        "WATER_TANK_STATE": "~/two/tank.json",
        "SHOT_HISTORY_STATE": "~/two/shots.json",
        "REFERENCE_SHOTS_STATE": "~/two/refs.json",
        "BEAN_BAGS_STATE": "~/two/beans.json",
    }
    return dict(environ, **settings)

mine = HOME + "sim_mqtt.json"
other = "~/two/mqtt.json"
words = "MQTT settings file of an open dashboard"
refused(folder(WATER_TANK_STATE=mine, MQTT_STATE=other), words)
refused(folder(BEAN_BAGS_STATE=mine, MQTT_STATE=other), "MQTT settings file")
refused(folder(VISUALIZER_STATE=mine, MQTT_STATE=other), words)
refused(folder(SCALE_STATE=mine, MQTT_STATE=other), words)
refused(folder(MQTT_STATE=HOME + "sim_scale.json", SCALE_STATE="~/two/s.json"),
        "scale settings file of an open dashboard")
refused(folder(MQTT_STATE=HOME + "sim_visualizer.json",
               VISUALIZER_STATE="~/two/v.json"),
        "Visualizer file of an open dashboard")
os.environ["FLOW_CALIBRATION_PATH"] = mine
try:
    main._claim_calibration_files()
except ValueError as error:
    assert words in str(error), error
else:
    raise AssertionError("a calibration file on the MQTT settings")
print("clash-ok")
"""
        self.assertIn("clash-ok", self.run_script(script))

    def test_a_closed_dashboards_old_file_is_free_without_the_dashboard(self):
        script = """
import os
import main

old = "~/.baristaos/sim_water_tank.json"
headless = {
    "WEB_ENABLE": "false",
    "MQTT_STATE": old,
    "WATER_TANK_STATE": "~/two/tank.json",
}
_, _, _, serve, _ = main.build_from_env(sim=True)
try:
    main.build_from_env(sim=True, environ=headless)
except ValueError as error:
    assert "already open" in str(error), error
else:
    raise AssertionError("accepted an open dashboard's tank file")
serve.tank.close()
serve.maintenance.close()
serve.stores.close()
main.build_from_env(sim=True, environ=headless)
print("free-ok")
"""
        for backend in ("sqlite", "json"):
            with self.subTest(backend=backend):
                printed = self.run_script(script, STORAGE_BACKEND=backend)
                self.assertIn("free-ok", printed)

    def test_a_tank_write_that_outlives_its_dashboard_keeps_the_file(self):
        script = """
import threading
import main
from baristaos import water_tank

entered, release = threading.Event(), threading.Event()
write = water_tank.atomic_write_json

def slow(path, payload):
    entered.set()
    assert release.wait(20)
    write(path, payload)

headless = {
    "WEB_ENABLE": "false",
    "MQTT_STATE": "~/.baristaos/sim_water_tank.json",
    "WATER_TANK_STATE": "~/two/tank.json",
}
_, _, _, serve, _ = main.build_from_env(sim=True)
serve.tank.flush()
water_tank.atomic_write_json = slow
serve.tank.update(0.0)
serve.tank.update(5.0)
serve.stores.close()
serve.maintenance.close()
# The tank is still open, so its file is still taken.
try:
    main.build_from_env(sim=True, environ=headless)
except ValueError as error:
    assert "already open" in str(error), error
else:
    raise AssertionError("accepted the file of an open tank")
try:
    serve.tank.close(timeout=0.2)
except TimeoutError:
    pass
else:
    raise AssertionError("the write finished")
assert entered.is_set()
for environ, words in ((headless, "already open"), ({}, "water tank file")):
    try:
        main.build_from_env(sim=True, environ=environ)
    except ValueError as error:
        assert words in str(error), error
    else:
        raise AssertionError("accepted a file still being written")
release.set()
serve.tank._writer.join(10)
main.build_from_env(sim=True, environ=headless)
print("held-ok")
"""
        for backend in ("sqlite", "json"):
            with self.subTest(backend=backend):
                printed = self.run_script(script, STORAGE_BACKEND=backend)
                self.assertIn("held-ok", printed)

    def test_the_paths(self):
        import main

        env = {k: v for k, v in os.environ.items() if k != "MQTT_STATE"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(main._mqtt_path(False), "~/.baristaos/mqtt.json")
            self.assertEqual(main._mqtt_path(True), "~/.baristaos/sim_mqtt.json")
        with mock.patch.dict(os.environ, {"MQTT_STATE": "/srv/m.json"}):
            self.assertEqual(main._mqtt_path(True), "/srv/m.json")


if __name__ == "__main__":
    unittest.main()
