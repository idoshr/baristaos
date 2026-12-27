"""Alerts for the machine becoming ready and the tank running low (#20)."""

import contextlib
import io
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import requests

from baristaos.alerts import (
    READY,
    TANK_LOW,
    Alert,
    AlertSettings,
    AlertWatcher,
    PendingAlerts,
    alerts_from_env,
)
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.app import BaristaOS
from baristaos.home_assistant import Client, HomeAssistantPublisher, State
from baristaos.mqtt import (
    MqttConfig,
    MqttPublisher,
    MqttSettings,
    discovery_messages,
    state_messages,
)
from baristaos.test.test_home_assistant import SteadyADC, _pressure
from baristaos.test.test_mqtt import AVAILABLE, FakeClient, sample, wait_for
from baristaos.water_tank import WaterTank

BOTH = AlertSettings(ready=True, tank_low=True)
TOPIC = "baristaos/alert"
DISCOVERY = "homeassistant/event/baristaos/alert/config"


def kinds(alerts):
    return [alert.kind for alert in alerts]


class QuietCase(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)


class TestSettings(QuietCase):
    def test_both_are_off_by_default(self):
        for env in ({}, {"ALERT_READY": "", "ALERT_TANK_LOW": "  "}):
            self.assertEqual(alerts_from_env(env), AlertSettings(False, False))
        self.assertEqual(AlertSettings().kinds, ())
        self.assertEqual(self.output.getvalue(), "")

    def test_each_has_its_own_setting(self):
        ready = alerts_from_env({"ALERT_READY": " True "})
        self.assertEqual(ready.kinds, (READY,))
        tank = alerts_from_env({"ALERT_TANK_LOW": "on", "ALERT_READY": "off"})
        self.assertEqual(tank.kinds, (TANK_LOW,))

    def test_a_bad_value_warns_and_stays_off(self):
        self.assertEqual(alerts_from_env({"ALERT_READY": "maybe"}), AlertSettings())
        self.assertEqual(self.output.getvalue().count("ALERT_READY='maybe'"), 1)


class TestWatcher(unittest.TestCase):
    def states(self, *states, settings=BOTH):
        watcher = AlertWatcher(settings)
        return [kinds(watcher.update(state, None)) for state in states]

    def test_ready_is_sent_once_per_change(self):
        self.assertEqual(
            self.states("off", "heating", "ready", "ready", "brewing", "ready"),
            [[], [], [READY], [], [], [READY]],
        )

    def test_ready_names_the_state_before_it(self):
        watcher = AlertWatcher(BOTH)
        watcher.update("heating", None)
        (alert,) = watcher.update("ready", None)
        self.assertEqual(alert.body()["previous_state"], "heating")

    def test_a_start_beside_a_ready_machine_is_not_a_change(self):
        self.assertEqual(self.states("unknown", "ready", "ready"), [[], [], []])

    def test_a_sensor_gap_is_not_a_change(self):
        self.assertEqual(
            self.states("heating", "ready", "unknown", None, "ready"),
            [[], [READY], [], [], []],
        )

    def test_low_is_sent_once_until_a_refill(self):
        tank = WaterTank(capacity_ml=1000, state_path=None)
        watcher = AlertWatcher(BOTH)
        sent = []

        def use(total):
            tank.update(total)
            sent.extend(watcher.update(None, tank.snapshot()))

        for total in (0, 800, 849):
            use(total)
        self.assertEqual(sent, [])
        for total in (850, 900, 990):
            use(total)
        self.assertEqual(kinds(sent), [TANK_LOW])
        self.assertEqual(sent[0].body()["percent"], 15.0)
        self.assertIn("15% left", sent[0].message)
        tank.reset()
        use(1000)
        use(1900)
        self.assertEqual(kinds(sent), [TANK_LOW, TANK_LOW])

    def test_a_start_with_a_low_tank_or_no_size_sends_nothing(self):
        low = {"low": True, "percent": 3.0, "remaining_ml": 30.0}
        unknown = {"low": None, "percent": None, "remaining_ml": None}
        watcher = AlertWatcher(BOTH)
        for tank in (unknown, low, unknown, low):
            self.assertEqual(watcher.update(None, tank), [])

    def test_an_alert_that_is_off_is_not_sent(self):
        only_tank = AlertSettings(tank_low=True)
        self.assertEqual(self.states("off", "ready", settings=only_tank), [[], []])
        watcher = AlertWatcher(AlertSettings(ready=True))
        for low in (False, True):
            tank = {"low": low, "percent": 10.0, "remaining_ml": 100.0}
            self.assertEqual(watcher.update(None, tank), [])


class TestPending(QuietCase):
    def test_an_old_alert_is_dropped_and_logged(self):
        pending = PendingAlerts("MQTT")
        old = Alert(READY, "t", "m", created=time.monotonic() - 301)
        fresh = Alert(TANK_LOW, "t", "m")
        pending.add(old)
        pending.add(fresh)
        self.assertIs(pending.next(), fresh)
        self.assertIs(pending.next(), fresh)
        self.assertEqual(self.output.getvalue().count("was not sent"), 1)

    def test_alerts_of_one_kind_are_all_kept_oldest_first(self):
        pending = PendingAlerts("MQTT")
        first, second = Alert(READY, "t", "m"), Alert(READY, "t", "m")
        pending.add(first)
        pending.add(second)
        self.assertIs(pending.next(), first)
        pending.done(first)
        self.assertIs(pending.next(), second)
        pending.done(second)
        self.assertIsNone(pending.next())

    def test_old_alerts_do_not_pile_up_while_nothing_is_sent(self):
        pending = PendingAlerts("MQTT")
        for _ in range(3):
            pending.add(Alert(READY, "t", "m", created=time.monotonic() - 301))
        self.assertEqual(len(pending._alerts), 1)
        self.assertEqual(self.output.getvalue().count("was not sent"), 2)


class EventClient:
    """A Home Assistant client that records events and can fail them."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.tries = 0
        self.events = []
        self.states = []
        self.order = []

    def set_state(self, state):
        self.states.append(state.state)
        self.order.append("state")

    def fire_event(self, event_type, data):
        self.order.append(data["alert"])
        self.tries += 1
        if self.errors:
            raise self.errors.pop(0)
        self.events.append((event_type, data))


class TestRest(QuietCase):
    def publisher(self, client):
        publisher = HomeAssistantPublisher(client, min_backoff=0.01, max_backoff=0.02)
        self.addCleanup(publisher.stop)
        publisher.start()
        return publisher

    def test_a_later_ready_does_not_replace_the_warm_up_alert(self):
        client = EventClient()
        publisher = HomeAssistantPublisher(client, min_backoff=0.01, max_backoff=0.02)
        self.addCleanup(publisher.stop)
        for previous in ("heating", "brewing"):
            publisher.alert(Alert(READY, "t", "m", {"previous_state": previous}))
        publisher.start()
        wait_for(lambda: len(client.events) == 2)
        self.assertEqual(
            [data["previous_state"] for _, data in client.events],
            ["heating", "brewing"],
        )

    def test_the_client_posts_an_event(self):
        client = Client("http://ha.local:8123/api", "token")
        with mock.patch.object(client._session, "post") as post:
            client.fire_event("baristaos_alert", {"alert": READY})
        self.assertEqual(
            post.call_args.args, ("http://ha.local:8123/api/events/baristaos_alert",)
        )
        self.assertEqual(post.call_args.kwargs["json"], {"alert": READY})
        post.return_value.raise_for_status.assert_called_once_with()

    def test_an_alert_is_fired_once(self):
        client = EventClient()
        publisher = self.publisher(client)
        publisher.alert(Alert(READY, "Machine ready", "Text", {"previous_state": "x"}))
        wait_for(lambda: client.events)
        time.sleep(0.05)
        self.assertEqual(
            client.events,
            [
                (
                    "baristaos_alert",
                    {
                        "alert": READY,
                        "title": "Machine ready",
                        "message": "Text",
                        "previous_state": "x",
                    },
                )
            ],
        )

    def test_a_failure_is_logged_and_tried_again_beside_the_states(self):
        client = EventClient(*[ConnectionError("down")] * 3)
        publisher = self.publisher(client)
        publisher.alert(Alert(READY, "t", "m"))
        publisher.submit([State("sensor.espresso_machine_state", "ready")])
        wait_for(lambda: client.events and client.states)
        self.assertEqual(client.tries, 4)
        self.assertEqual(len(client.events), 1)
        self.assertIn("alert machine_ready failed: down", self.output.getvalue())

    def test_an_alert_with_no_answer_is_not_sent_twice(self):
        client = EventClient(requests.exceptions.ReadTimeout("slow"))
        publisher = HomeAssistantPublisher(client)
        self.addCleanup(publisher.stop)
        publisher.alert(Alert(READY, "t", "m"))
        publisher.alert(Alert(TANK_LOW, "t", "m"))
        publisher.submit([State("sensor.espresso_machine_state", "ready")])
        publisher.start()
        wait_for(lambda: client.events)
        time.sleep(0.05)
        # The states don't wait for a second alert that could be as slow.
        self.assertEqual(client.order, [READY, "state", TANK_LOW])
        self.assertEqual(client.events[0][1]["alert"], TANK_LOW)
        self.assertIn("got no answer", self.output.getvalue())

    def test_an_answer_that_stalls_or_breaks_off_is_not_sent_twice(self):
        for stall in (True, False):
            with self.subTest(stall=stall):
                requests_seen = []
                release = threading.Event()

                class Handler(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers["Content-Length"]))
                        requests_seen.append(self.path)
                        self.send_response(200)
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        self.wfile.write(b"5\r\nhe")
                        self.wfile.flush()
                        if stall:
                            release.wait(5)
                        self.close_connection = True

                    def log_message(self, *args):
                        pass

                server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                self.addCleanup(server.server_close)
                self.addCleanup(server.shutdown)
                self.addCleanup(release.set)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                client = Client(
                    f"http://127.0.0.1:{server.server_port}/api",
                    "token",
                    timeout=(1.0, 0.1),
                )
                publisher = self.publisher(client)
                publisher.alert(Alert(READY, "t", "m"))
                wait_for(lambda: "got no answer" in self.output.getvalue())
                time.sleep(0.1)
                self.assertEqual(len(requests_seen), 1)
                self.output.truncate(0)


class TestMqtt(QuietCase):
    def setUp(self):
        super().setUp()
        self.settings = MqttSettings(state_path=None)
        self.clients = []

    def publisher(self, *queued):
        queue = list(queued)

        def factory(config):
            self.clients.append(queue.pop(0) if queue else FakeClient())
            return self.clients[-1]

        publisher = MqttPublisher(
            self.settings,
            sample,
            client_factory=factory,
            interval=0.01,
            min_backoff=0.01,
        )
        publisher.alert_kinds = BOTH.kinds
        self.addCleanup(publisher.stop)
        return publisher

    def test_discovery_has_the_entity_only_with_an_alert_on(self):
        self.assertNotIn(DISCOVERY, discovery_messages("baristaos"))
        messages = discovery_messages("baristaos", alert_kinds=(TANK_LOW,))
        config = json.loads(messages[DISCOVERY])
        self.assertEqual(config["event_types"], [TANK_LOW])
        self.assertEqual(config["state_topic"], TOPIC)
        self.assertNotIn(TOPIC, state_messages("baristaos", sample()))

    def test_an_alert_is_published_once_and_not_retained(self):
        self.settings.save(MqttConfig("broker.local"))
        publisher = self.publisher()
        publisher.start()
        publisher.alert(Alert(TANK_LOW, "Water tank low", "Text", {"percent": 15.0}))
        wait_for(lambda: self.clients and self.clients[0].values(TOPIC))
        time.sleep(0.05)
        client = self.clients[0]
        ((_, payload, retain),) = [m for m in client.published if m[0] == TOPIC]
        self.assertFalse(retain)
        self.assertEqual(
            json.loads(payload),
            {
                "event_type": TANK_LOW,
                "title": "Water tank low",
                "message": "Text",
                "percent": 15.0,
            },
        )
        topics = [topic for topic, _, _ in client.published]
        self.assertLess(topics.index(DISCOVERY), topics.index(TOPIC))

    def test_an_alert_waits_for_a_broker_that_is_down(self):
        self.settings.save(MqttConfig("broker.local"))
        publisher = self.publisher(FakeClient(connect_error=OSError("refused")))
        publisher.start()
        publisher.alert(Alert(READY, "t", "m"))
        wait_for(lambda: len(self.clients) > 1 and self.clients[1].values(TOPIC))
        self.assertEqual(self.clients[0].values(TOPIC), [])
        self.assertIn("refused", self.output.getvalue())

    def test_an_alert_after_a_change_goes_to_the_new_broker(self):
        self.settings.save(MqttConfig("a.local"))
        publisher = self.publisher()
        publisher._interval = 60
        publisher.start()
        wait_for(lambda: self.clients and self.clients[0].values(AVAILABLE))
        old = self.clients[0]
        loop = old.loop

        def change_during_the_wait(timeout):
            old.loop = loop
            publisher._interval = 0.01
            self.settings.save(MqttConfig("b.local"))
            publisher.alert(Alert(READY, "t", "m"))
            return loop(timeout)

        old.loop = change_during_the_wait
        wait_for(lambda: len(self.clients) > 1 and self.clients[1].values(TOPIC))
        self.assertEqual(old.values(TOPIC), [])

    def test_a_change_just_before_a_send_does_not_use_the_old_broker(self):
        self.settings.save(MqttConfig("a.local"))
        publisher = self.publisher()
        real = publisher._alerts.next
        changes = []

        def change():
            self.settings.save(MqttConfig("b.local"))
            publisher.alert(Alert(READY, "t", "m"))

        def change_first():
            # The change has to wait for a send that has already started.
            if not changes:
                changes.append(threading.Thread(target=change))
                changes[0].start()
                changes[0].join(0.2)
            return real()

        publisher._alerts.next = change_first
        publisher.start()
        wait_for(lambda: any(client.values(TOPIC) for client in self.clients))
        changes[0].join()
        self.assertEqual(self.clients[0].values(TOPIC), [])
        self.assertEqual(len(self.clients[1].values(TOPIC)), 1)

    def blocked(self):
        """A publisher whose first connection holds an alert in its buffer."""
        self.settings.save(MqttConfig("a.local"))
        first = FakeClient()
        first.blocked = True
        publisher = self.publisher(first)
        publisher.start()
        publisher.alert(Alert(READY, "t", "m"))
        publisher.alert(Alert(TANK_LOW, "t", "m"))
        wait_for(lambda: first.values(TOPIC))
        time.sleep(0.05)
        # Not sent twice, and the next one waits.
        self.assertEqual(len(first.values(TOPIC)), 1)
        return publisher, first

    def test_an_alert_still_in_the_buffer_is_sent_again_after_a_drop(self):
        _, first = self.blocked()
        first.lost = True
        wait_for(lambda: len(self.clients) > 1)
        wait_for(lambda: len(self.clients[1].values(TOPIC)) == 2)
        self.assertEqual(self.clients[1].values(TOPIC)[0], first.values(TOPIC)[0])

    def test_an_alert_that_left_the_buffer_is_not_sent_again(self):
        publisher, first = self.blocked()
        first.blocked = False
        wait_for(lambda: len(first.values(TOPIC)) == 2)
        # The same when it leaves with the last bytes of a connection.
        first.blocked = True
        publisher.alert(Alert(READY, "t", "m"))
        wait_for(lambda: len(first.values(TOPIC)) == 3)
        first.disconnect = lambda: setattr(first, "blocked", False)
        self.settings.save(MqttConfig("b.local"))
        wait_for(lambda: len(self.clients) > 1 and self.clients[1].values(AVAILABLE))
        time.sleep(0.05)
        self.assertEqual(self.clients[1].values(TOPIC), [])

    def test_an_alert_does_not_outlive_a_broker_removed_as_it_is_queued(self):
        self.settings.save(MqttConfig("a.local"))
        publisher = self.publisher()
        publisher.start()
        wait_for(lambda: self.clients and self.clients[0].values(AVAILABLE))
        old = publisher._alerts
        add = old.add

        def remove_first(alert):
            self.settings.clear()
            add(alert)

        old.add = remove_first
        publisher.alert(Alert(READY, "t", "m"))
        self.settings.save(MqttConfig("b.local"))
        wait_for(lambda: len(self.clients) > 1 and self.clients[1].values(AVAILABLE))
        time.sleep(0.05)
        self.assertEqual([c.values(TOPIC) for c in self.clients], [[], []])

    def test_nothing_is_kept_without_a_broker(self):
        publisher = self.publisher()
        publisher.start()
        publisher.alert(Alert(READY, "t", "m"))
        self.settings.save(MqttConfig("broker.local"))
        wait_for(lambda: self.clients and len(self.clients[0].published) > 5)
        time.sleep(0.05)
        self.assertEqual(self.clients[0].values(TOPIC), [])


class TestApp(QuietCase):
    def app(self, alerts, devices=None, **options):
        self.tank = WaterTank(capacity_ml=1000, state_path=None)
        app = BaristaOS(
            analog_devices=devices or [_pressure("Boiler")],
            tank=self.tank,
            render_interval=0,
            alerts=alerts,
            **options,
        )
        return app

    def queued(self, app):
        """Record what the app hands its Home Assistant publisher."""
        sent = []
        app._publisher.alert = lambda alert: sent.append(alert.kind)
        return sent

    def test_both_publishers_get_each_alert(self):
        mqtt = mock.Mock(spec=MqttPublisher)
        app = self.app(BOTH, client_ha=EventClient(), mqtt=mqtt)
        sent = self.queued(app)
        self.assertEqual(mqtt.alert_kinds, BOTH.kinds)
        # Each value is what the classifier would have published.
        app.classifier.update = lambda *args, **kwargs: None
        for state, total in (("heating", 0), ("ready", 0), ("ready", 900)):
            app.classifier.state = state
            self.tank.update(total)
            app._tick()
        self.assertEqual(sent, [READY, TANK_LOW])
        self.assertEqual(
            [call.args[0].kind for call in mqtt.alert.call_args_list], sent
        )

    def test_off_or_not_configured_sends_nothing(self):
        for alerts in (None, AlertSettings()):
            mqtt = mock.Mock(spec=MqttPublisher)
            app = self.app(alerts, client_ha=EventClient(), mqtt=mqtt)
            sent = self.queued(app)
            app.classifier.update = lambda *args, **kwargs: None
            for state in ("heating", "ready"):
                app.classifier.state = state
                app._tick()
            self.assertEqual((sent, mqtt.method_calls), ([], []))
        # On, with no publisher at all.
        app = self.app(BOTH)
        app.classifier.update = lambda *args, **kwargs: None
        for state in ("heating", "ready"):
            app.classifier.state = state
            app._tick()

    def ticker(self, *devices):
        app = self.app(BOTH, list(devices), client_ha=EventClient())
        sent = self.queued(app)
        clock = [1000.0]

        def tick(state, seconds=0.1, **ok):
            for name, value in ok.items():
                app._health[name].ok = value
            clock[0] += seconds
            app.classifier.state = state
            app._send_alerts(clock[0])
            return sent

        return tick

    def test_a_failing_boiler_sensor_is_not_a_ready_machine(self):
        # Without a boiler reading the classifier says ready, machine off
        # or not, and the wrong state stays published for the dwell.
        tick = self.ticker(_pressure("Head"), _pressure("Boiler"))
        tick("off")
        tick("ready", Boiler=False)
        tick("ready", 60)
        # The first good reading can come long after the last failed one.
        tick("ready", 60, Boiler=True)
        tick("ready", 0.7)
        tick("off")
        self.assertEqual(tick("off", 5), [])
        # A failing head sensor doesn't hold back the warm-up.
        tick("heating", Head=False)
        self.assertEqual(tick("ready", 60), [READY])

    def test_a_sensor_that_fails_during_a_shot_does_not_end_it(self):
        for name in ("Head", "Brew"):
            with self.subTest(sensor=name):
                flow = WaterFlowAnalogSensor(
                    adc=SteadyADC(), name="Brew", sample_interval=None
                )
                tick = self.ticker(_pressure("Head"), _pressure("Boiler"), flow)
                tick("ready")
                tick("brewing")
                tick("ready", 5, **{name: False})
                tick("ready", **{name: True})
                self.assertEqual(tick("brewing"), [])
                tick("brewing", 5)
                self.assertEqual(tick("ready"), [READY])

    def test_a_sensor_that_stays_broken_after_a_shot_ends_with_the_next_state(self):
        tick = self.ticker(_pressure("Head"), _pressure("Boiler"))
        tick("brewing")
        self.assertEqual(tick("ready", 5, Head=False), [])
        tick("heating")
        tick("ready")
        self.assertEqual(tick("ready", 5), [READY])

    def test_ready_right_after_a_shot_waits_for_the_head_sensor(self):
        # "steaming": the sensor fails before the shot was ever seen.
        for before in ("brewing", "steaming", "overpressure"):
            with self.subTest(before=before):
                tick = self.ticker(_pressure("Head"), _pressure("Boiler"))
                tick(before)
                tick("ready", Head=False)
                tick("ready", 60)
                self.assertEqual(tick("ready", Head=True), [])
                self.assertEqual(tick("ready", 5), [READY])

    def test_a_pressure_sensor_that_is_not_the_head_holds_nothing_back(self):
        tick = self.ticker(_pressure("Head"), _pressure("Boiler"), _pressure("Inlet"))
        tick("brewing", Inlet=False)
        self.assertEqual(tick("ready"), [READY])


if __name__ == "__main__":
    unittest.main()
