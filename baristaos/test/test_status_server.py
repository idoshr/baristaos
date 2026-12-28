import os
import tempfile
import unittest
from unittest import mock

from baristaos.analog_sensor.analog_sensor import ADCInterface
from baristaos.analog_sensor.pressure_analog_sensor import PressureAnalogSensor
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.shot_history import ShotHistory
from baristaos.water_tank import WaterTank
from baristaos.web.status_server import StatusServer


class FakeADC(ADCInterface):
    """ADC stub whose voltage is set directly by the test."""

    def __init__(self, voltage=0.0, max_voltage=5.0):
        self._voltage = voltage
        self._max_voltage = max_voltage

    def set(self, voltage):
        self._voltage = voltage

    def read(self):
        return min(self._voltage / self._max_voltage, 1.0)

    @property
    def voltage(self):
        return self._voltage


class FakeClock:
    """Monotonic clock the test advances explicitly."""

    def __init__(self, start=1000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def pulse(sensor, adc, clock, count, server=None, step=0.1):
    """
    Feed `count` complete low->high->low pulses, advancing the clock per sample.

    `server` mirrors the real render loop, which snapshots after every read;
    the recent-water window is derived from those snapshots.
    """
    for _ in range(count):
        for voltage in (3.0, 0.0):
            adc.set(voltage)
            sensor.read()
            if server is not None:
                server.update([sensor])
            clock.advance(step)


class TestStatusServer(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        # Both the sensor and the server read the clock through their own
        # module-level `monotonic` import.
        self.patchers = [
            mock.patch("baristaos.web.status_server.monotonic", self.clock),
            mock.patch("baristaos.machine_state.monotonic", self.clock),
            mock.patch(
                "baristaos.analog_sensor.water_flow_sensor.monotonic", self.clock
            ),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.flow_adc = FakeADC()
        self.flow = WaterFlowAnalogSensor(
            adc=self.flow_adc, name="Brew", pulses_per_liter=100
        )
        # state_path=None keeps the tank counter out of the home directory.
        # state_path=None keeps both logs out of the home directory.
        self.server = StatusServer(
            port=8099,
            tank=WaterTank(state_path=None),
            shot_history=ShotHistory(state_path=None),
        )

    def tick(self):
        self.server.update([self.flow])

    def test_pressure_snapshot_exposes_bar_and_range(self):
        head = PressureAnalogSensor(adc=FakeADC(2.5), name="Head", max_pressure_mpa=2.0)
        self.server.update([head])

        entry = self.server.status_payload()["pressure"][0]
        self.assertEqual(entry["name"], "Head")
        self.assertEqual(entry["max_bar"], 20.0)
        self.assertAlmostEqual(entry["bar"], 10.0, places=1)

    def test_recent_ml_counts_only_water_inside_the_window(self):
        # Baseline snapshot at zero volume, as the render loop does on its
        # first tick before any water is drawn.
        self.tick()
        # 50 pulses = 0.5 L at 100 pulses/L.
        pulse(self.flow, self.flow_adc, self.clock, 50, server=self.server)
        self.tick()
        self.assertAlmostEqual(
            self.server.status_payload()["flow"][0]["recent_ml"], 500.0, places=1
        )

        # Wait out the whole window with no flow: the old water drops out,
        # while the lifetime total keeps it.
        for _ in range(13):
            self.clock.advance(10.0)
            self.tick()

        entry = self.server.status_payload()["flow"][0]
        self.assertEqual(entry["recent_ml"], 0.0)
        self.assertAlmostEqual(entry["total_ml"], 500.0, places=1)

    def test_chart_buckets_sum_to_recent_volume(self):
        pulse(self.flow, self.flow_adc, self.clock, 10, server=self.server)
        self.tick()
        self.clock.advance(30.0)
        pulse(self.flow, self.flow_adc, self.clock, 10, server=self.server)
        self.tick()

        entry = self.server.status_payload()["flow"][0]
        self.assertEqual(len(entry["chart"]), StatusServer.CHART_BUCKETS)
        self.assertAlmostEqual(sum(entry["chart"]), entry["recent_ml"], places=1)
        self.assertGreater(len([b for b in entry["chart"] if b > 0]), 0)

    def test_chart_says_how_much_of_each_bucket_a_shot_used(self):
        samples = [(880.0 + i, i * 0.002) for i in range(121)]  # 2 ml/s
        server = self.server
        # One shot over whole buckets, then one that starts and ends inside
        # a bucket, then one still running.
        spans = [(883.0, 889.0), (902.0, 906.0), (998.0, float("inf"))]
        shot_ml = server._shot_buckets(samples, spans, 1000.0)
        self.assertEqual(len(shot_ml), StatusServer.CHART_BUCKETS)
        expected = {1: 6.0, 2: 6.0, 7: 4.0, 8: 4.0, 39: 4.0}
        for index, ml in enumerate(shot_ml):
            self.assertAlmostEqual(ml, expected.get(index, 0.0), places=1)
        self.assertEqual(sum(server._shot_buckets(samples, [], 1000.0)), 0.0)
        self.assertEqual(sum(server._shot_buckets([], spans, 1000.0)), 0.0)

    def test_history_is_trimmed_to_the_window(self):
        for _ in range(400):
            self.clock.advance(1.0)
            self.tick()

        samples = self.server._flow_history["Brew"]
        max_age = StatusServer.WINDOW_SECONDS + StatusServer.HISTORY_SLACK_SECONDS
        self.assertLessEqual(len(samples), max_age + 2)
        self.assertGreaterEqual(samples[0][0], self.clock.now - max_age - 1)

    def test_room_sensor_publishes_temperature_and_humidity(self):
        class Climate:
            name = "Environment"
            message = "Room: 22.1°C 45.2%"
            temperature = 22.1
            humidity = 45.2

        self.server.update([Climate()])
        entry = self.server.status_payload()["other"][0]
        self.assertEqual(entry["temperature_c"], 22.1)
        self.assertEqual(entry["humidity_pct"], 45.2)

    def test_fahrenheit_climate_is_published_in_celsius(self):
        class Climate:
            name = "Environment"
            message = "Room: 72°F 40%"
            temperature_unit = "°F"

            def temperature(self):
                return 72.0

            def humidity(self):
                return 40

        self.server.update([Climate()])
        entry = self.server.status_payload()["other"][0]
        self.assertEqual(entry["temperature_c"], 22.2)
        self.assertEqual(entry["humidity_pct"], 40.0)

    def test_a_sensor_without_climate_omits_the_fields(self):
        class Lamp:
            name = "Lamp"
            message = "Lamp: on"

        self.server.update([Lamp()])
        entry = self.server.status_payload()["other"][0]
        self.assertNotIn("temperature_c", entry)
        self.assertNotIn("humidity_pct", entry)

    def test_a_failed_climate_sensor_publishes_nulls(self):
        class Climate:
            name = "Environment"
            message = "Room: fault"

            def temperature(self):
                return 22.1

            def humidity(self):
                return 45.0

        self.server.update(
            [Climate()],
            health={
                "Environment": {"ok": False, "last_error": "boom", "last_ok_age_s": 3}
            },
        )
        entry = self.server.status_payload()["other"][0]
        self.assertIsNone(entry["temperature_c"])
        self.assertIsNone(entry["humidity_pct"])

    def test_non_analog_sensors_fall_back_to_their_message(self):
        class Dummy:
            name = "Room"
            message = "Room: 21.0C 40.0%"

        self.server.update([Dummy()])
        self.assertEqual(
            self.server.status_payload()["other"],
            [
                {
                    "name": "Room",
                    "message": "Room: 21.0C 40.0%",
                    "health": {
                        "ok": True,
                        "last_error": None,
                        "last_ok_age_s": None,
                    },
                }
            ],
        )

    def test_payload_carries_machine_state_and_tank(self):
        head = PressureAnalogSensor(adc=FakeADC(2.5), name="Head", max_pressure_mpa=2.0)
        boiler = PressureAnalogSensor(
            adc=FakeADC(1.46), name="Boiler", max_pressure_mpa=0.5
        )
        pulse(self.flow, self.flow_adc, self.clock, 20, server=self.server)
        self.server.update([head, boiler, self.flow])

        # The idle level is latched without counting a pulse, so the tank's
        # baseline lands before the first pulse and every pulse is charged.
        payload = self.server.status_payload()
        self.assertEqual(payload["machine"]["state"], "brewing")
        self.assertAlmostEqual(payload["tank"]["used_ml"], 200.0, places=1)
        self.assertAlmostEqual(payload["tank"]["remaining_ml"], 1800.0, places=1)

    def test_tank_reset_endpoint_zeroes_the_count(self):
        pulse(self.flow, self.flow_adc, self.clock, 20, server=self.server)
        self.assertAlmostEqual(self.server.tank.used_ml, 200.0, places=1)

        client = self.server.app.test_client()

        # A cross-site post cannot set the dashboard header, so it is refused.
        self.assertEqual(client.post("/api/tank/reset").status_code, 403)
        self.assertAlmostEqual(self.server.tank.used_ml, 200.0, places=1)

        response = client.post("/api/tank/reset", headers={"X-Espresso-Dashboard": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["used_ml"], 0.0)
        self.assertEqual(response.get_json()["refills"], 1)
        self.assertEqual(self.server.status_payload()["tank"]["used_ml"], 0.0)

    def test_tank_reset_that_cannot_be_saved_returns_an_error(self):
        from baristaos.water_tank import TankSaveError

        client = self.server.app.test_client()
        with mock.patch.object(
            self.server.tank, "reset", side_effect=TankSaveError("disk full")
        ):
            response = client.post(
                "/api/tank/reset", headers={"X-Espresso-Dashboard": "1"}
            )
        # The dashboard shows "Couldn't save the refill" for any non-OK reply.
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"], "refill not saved")

    def test_a_refill_retried_after_a_failed_save_counts_once(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        tank = WaterTank(
            state_path=os.path.join(directory.name, "tank.json"), save_interval=0.0
        )
        self.addCleanup(tank.close)
        self.server.tank = tank
        client = self.server.app.test_client()
        headers = {"X-Espresso-Dashboard": "1"}
        tank.update(0.0)
        tank.update(250.0)
        tank.save()
        before = tank.refills
        with mock.patch(
            "baristaos.water_tank.atomic_write_json",
            side_effect=OSError("I/O error"),
        ):
            failed = client.post("/api/tank/reset", headers=headers)
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(tank.refills, before)
        self.assertEqual(tank.used_ml, 250.0)
        retried = client.post("/api/tank/reset", headers=headers)
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(retried.get_json()["refills"], before + 1)

    def test_http_routes_serve_page_and_json(self):
        self.tick()
        client = self.server.app.test_client()

        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"<title>BaristaOS</title>", page.data)

        # The service worker is served from the site root, as its scope needs.
        worker = client.get("/sw.js")
        self.assertEqual(worker.status_code, 200)
        self.assertIn(b"espresso-shell", worker.data)

        api = client.get("/api/status")
        self.assertEqual(api.status_code, 200)
        payload = api.get_json()
        self.assertEqual(payload["window_seconds"], StatusServer.WINDOW_SECONDS)
        self.assertEqual(payload["flow"][0]["name"], "Brew")
        self.assertEqual(payload["shots"]["count"], 0)

        self.assertIn(b'id="history-card"', page.data)
        self.assertIn(b"/api/shots/", page.data)
        self.assertIn('id="conn">Connecting…'.encode(), page.data)

        logic = client.get("/dashboard_logic.js")
        self.assertEqual(logic.status_code, 200)
        self.assertIn(b"pillText", logic.data)

        font = client.get("/fonts/manrope.woff2")
        self.assertEqual(font.status_code, 200)
        self.assertIn("woff2", font.content_type)
        self.assertTrue(font.data.startswith(b"wOF2"))

    def test_completed_pull_is_listed_with_curves(self):
        # The classifier keeps its own clock. Share the test clock so the
        # shot timer, the flow-rate window and the curve samples agree.
        with mock.patch("baristaos.machine_state.monotonic", self.clock):
            head_adc = FakeADC(0.5)
            boiler_adc = FakeADC(1.46)
            head = PressureAnalogSensor(adc=head_adc, name="Head", max_pressure_mpa=2.0)
            boiler = PressureAnalogSensor(
                adc=boiler_adc, name="Boiler", max_pressure_mpa=0.5
            )

            def tick():
                head.read()
                boiler.read()
                self.flow.read()
                self.server.update([head, boiler, self.flow])

            for _ in range(8):
                tick()
                self.clock.advance(0.5)
            self.assertEqual(self.server.classifier.state, "ready")

            # 2.3 V on the 0-20 bar head sensor is 9 bar; 1.46 V on the
            # boiler sensor is 1.2 bar. Pulses make the flow rate.
            head_adc.set(2.3)
            for _ in range(25):
                for voltage in (3.0, 0.0):
                    self.flow_adc.set(voltage)
                    tick()
                    self.clock.advance(0.1)

            head_adc.set(0.5)
            self.flow_adc.set(0.0)
            for _ in range(40):
                tick()
                self.clock.advance(0.5)
                if self.server.classifier.state != "brewing":
                    break

        self.assertNotEqual(self.server.classifier.state, "brewing")
        client = self.server.app.test_client()
        listing = client.get("/api/shots")
        self.assertEqual(listing.status_code, 200)
        body = listing.get_json()
        self.assertEqual(body["count"], 1)
        summary = body["shots"][0]
        self.assertNotIn("samples", summary)
        self.assertGreaterEqual(summary["seconds"], 2.0)
        self.assertGreater(summary["ml"], 0.0)
        self.assertGreaterEqual(summary["peak_head_bar"], 8.0)
        self.assertGreater(summary["peak_flow_mls"], 0.0)

        detail = client.get(f"/api/shots/{summary['id']}")
        self.assertEqual(detail.status_code, 200)
        shot = detail.get_json()
        self.assertGreaterEqual(shot["seconds"], 2.0)
        self.assertGreater(shot["ml"], 0.0)
        heads = [point["head_bar"] for point in shot["samples"]]
        flows = [point["flow_mls"] for point in shot["samples"]]
        self.assertTrue(any(value is not None and value >= 8.0 for value in heads))
        self.assertTrue(any(value is not None and value > 0.0 for value in flows))
        self.assertTrue(
            any(
                point["boiler_bar"] is not None and point["boiler_bar"] > 0.5
                for point in shot["samples"]
            )
        )

        recent = client.get("/api/status").get_json()["shots"]["recent"]
        self.assertEqual(recent[0]["id"], summary["id"])
        self.assertNotIn("samples", recent[0])


if __name__ == "__main__":
    unittest.main()
