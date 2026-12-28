"""The simulator serves the real status API without a Pi."""

import unittest
from pathlib import Path

from baristaos.sim.machine import Segment, SimulatedMachine, reference_program
from baristaos.sim.session import build_sim_app, collapsed, drive, virtual_clock
from baristaos.test.test_python_support import _run_python

ROOT = Path(__file__).resolve().parents[2]


def _short_program():
    """Fault, then one pull long enough to be saved."""
    segments = []
    cursor = 0.0

    def add(duration, **kwargs):
        nonlocal cursor
        segments.append(Segment(start=cursor, end=cursor + duration, **kwargs))
        cursor += duration

    add(0.4, kind="fault", boiler_bar=1.2, fault=True)
    add(2.0, kind="ready", boiler_bar=1.2)
    add(8.0, kind="shot", head_bar=9.0, boiler_bar=1.2, flow_mls=2.0)
    add(3.0, kind="settle", boiler_bar=1.2, head_bar=0.0, flow_mls=0.0)
    return segments


class TestSimMode(unittest.TestCase):
    def test_shot_head_ramps_instead_of_jumping_to_nine(self):
        machine = SimulatedMachine(seed=1, loop=False)
        shot = next(segment for segment in machine.segments if segment.kind == "shot")

        def bar_at(offset):
            volts = machine.voltage(SimulatedMachine.HEAD, shot.start + offset)
            return (volts - 0.5) * (20.0 / 4.0)

        # Still near zero just after the pump starts, then up to the target.
        self.assertLess(bar_at(0.2), 1.0)
        early = bar_at(1.0)
        mid = bar_at(3.0)
        self.assertGreater(early, bar_at(0.2))
        self.assertLess(early, 3.0)
        self.assertGreater(mid, early)
        self.assertLess(mid, 8.0)
        self.assertGreater(bar_at(6.5), 8.5)
        # A non-shot stretch is unchanged: ready stays at its scripted head.
        ready = next(segment for segment in machine.segments if segment.kind == "ready")
        volts = machine.voltage(SimulatedMachine.HEAD, ready.start + 0.5)
        ready_bar = (volts - 0.5) * 5.0
        self.assertAlmostEqual(ready_bar, ready.head_bar, places=2)

    def test_importing_sim_does_not_load_hardware(self):
        script = r"""
import sys

class _Block:
    def find_spec(self, fullname, path, target=None):
        blocked = (
            "board",
            "busio",
            "gpiozero",
            "spidev",
            "Adafruit_DHT",
            "adafruit_dht",
            "adafruit_ads1x15",
            "luma",
            "luma.core",
            "luma.oled",
            "luma.core.render",
        )
        if fullname in blocked or fullname.startswith("luma."):
            raise ModuleNotFoundError(fullname)
        return None

sys.meta_path.insert(0, _Block())
import main
assert main.client_ha is None
sensors = main.build_analog_devices(adc_type="SIM", flow_sample_interval=None)
assert [s.name for s in sensors] == ["Head", "Boiler", "Brew"]
assert sensors[2].sample_interval is None
print("sim-ok")
"""
        result = _run_python(
            script,
            env={
                "HA_ENABLE": "false",
                "DHT_ENABLE": "false",
                "WEB_ENABLE": "false",
                "DISPLAY_ENABLE": "false",
                "ADC_TYPE": "SIM",
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("sim-ok", result.stdout)

    def test_simulated_shot_shows_on_the_status_api(self):
        machine = SimulatedMachine(seed=59, segments=_short_program(), loop=False)
        with virtual_clock() as clock:
            app = build_sim_app(machine=machine, sample_interval=None, port=0)
            states = drive(app, clock, machine.duration)
            payload = app.web_server.app.test_client().get("/api/status").get_json()
            shots = app.web_server.shot_history.list_payload()
            ha = {state.entity_id for state in app._ha_states()}

        self.assertIn("brewing", states)
        self.assertEqual(
            [row["name"] for row in payload["pressure"]], ["Head", "Boiler"]
        )
        self.assertTrue(payload["pressure"][0]["health"]["ok"])
        self.assertGreater(app._health["Head"].error_count, 0)
        self.assertIn("simulated", app._health["Head"].last_error.lower())
        self.assertEqual(shots["count"], 1)
        shot = shots["shots"][0]
        self.assertGreaterEqual(shot["seconds"], 2.0)
        self.assertGreaterEqual(shot["ml"], 5.0)
        self.assertIn("sensor.espresso_machine_state", ha)
        self.assertIn("sensor.espresso_machine_head_pressure", ha)
        self.assertGreater(app.display.frames, 0)
        self.assertIn("Environment", payload["other"][0]["name"])
        self.assertTrue(payload["other"][0]["health"]["ok"])

    def test_the_water_chart_tells_the_flush_from_the_shots(self):
        machine = SimulatedMachine(seed=59, segments=reference_program(), loop=False)
        flush = next(seg for seg in machine.segments if seg.kind == "flush")
        with virtual_clock() as clock:
            app = build_sim_app(machine=machine, sample_interval=None)
            drive(app, clock, machine.duration)
            entry = app.web_server.status_payload()["flow"][0]
        opened = clock.now - entry["window_seconds"]
        wet = 0
        for index, (ml, shot) in enumerate(zip(entry["chart"], entry["chart_shot_ml"])):
            if not ml:
                self.assertEqual(shot, 0.0)
                continue
            wet += 1
            # Every shot bucket is all shot, including the first water before
            # the group is up to pressure. The flush has none.
            in_flush = opened + (index + 1) * 3.0 > flush.start
            self.assertEqual(shot, 0.0 if in_flush else ml, index)
        self.assertGreater(wet, 25)

    def test_sim_flag_does_not_construct_real_drivers(self):
        """``python main.py --sim`` must not touch a DHT or ADC driver.

        Sensors used to be built at import, before ``--sim`` was parsed, so
        the process logged a missing DHT22 driver and imported it anyway.
        """
        script = r"""
import os
import sys

os.environ.pop("ADC_TYPE", None)
os.environ.pop("DISPLAY_ENABLE", None)
os.environ.pop("SIM_SEED", None)
os.environ["DHT_ENABLE"] = "true"
os.environ["HA_ENABLE"] = "false"
os.environ["WEB_ENABLE"] = "false"
sys.argv = ["main.py", "--sim"]

attempted = []

class _Block:
    def find_spec(self, fullname, path, target=None):
        blocked = (
            "board",
            "busio",
            "gpiozero",
            "spidev",
            "RPi",
            "RPi.GPIO",
            "Adafruit_DHT",
            "adafruit_dht",
            "adafruit_ads1x15",
            "luma",
        )
        if (
            fullname in blocked
            or fullname.startswith("luma.")
            or fullname.startswith("adafruit_")
            or fullname.startswith("RPi")
        ):
            attempted.append(fullname)
            raise ModuleNotFoundError(fullname)
        return None

sys.meta_path.insert(0, _Block())
import main
from baristaos.app import BaristaOS

def _stop(self, max_ticks=None, max_seconds=None):
    names = []
    for sensor in self.all_sensors:
        names.append(type(sensor).__name__)
        stop = getattr(sensor, "stop", None)
        if stop is not None:
            stop()
    display_name = type(self.display).__name__ if self.display else "none"
    print("KINDS", ",".join(names), display_name)
    return 0

BaristaOS.run = _stop
assert main.main(["--sim"]) == 0, "sim startup failed"
assert not attempted, attempted
loaded = sys.modules
for banned in (
    "baristaos.analog_sensor.dht22_sensor",
    "baristaos.analog_sensor.ads1115_analog_sensor",
    "baristaos.analog_sensor.mcp3008_analog_sensor",
):
    assert banned not in loaded, banned
print("sim-flag-ok")
"""
        result = _run_python(script)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("sim-flag-ok", result.stdout)
        self.assertIn("KINDS", result.stdout)
        self.assertIn("SimDHT", result.stdout)
        self.assertIn("SimOLED", result.stdout)
        self.assertNotIn("WARNING", result.stdout)
        self.assertNotIn("DHT22", result.stdout)
        self.assertNotIn("DHT22", result.stderr)

    def test_readme_documents_sim_and_the_hil_script(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("ADC_TYPE=SIM", readme)
        self.assertIn("--sim", readme)
        self.assertIn("hil_checklist.py", readme)
        self.assertIn("dtparam=i2c_arm_baudrate=400000", readme)
        self.assertIn("sample_hz", readme)


class TestReplayGolden(unittest.TestCase):
    def test_three_shots_and_a_flush_match_the_recording(self):
        from baristaos.sim.session import replay_recording

        recording = ROOT / "baristaos" / "test" / "replay" / "session.csv"
        golden_path = ROOT / "baristaos" / "test" / "replay" / "golden.txt"
        self.assertTrue(recording.is_file(), "reference recording is missing")
        app, states = replay_recording(str(recording))
        shots = list(reversed(app.web_server.shot_history.list_payload()["shots"]))
        lines = [
            "shots " + str(len(shots)),
        ]
        for shot in shots:
            lines.append(f"{shot['seconds']:.1f} {shot['ml']:.1f}")
        lines.append("states " + " ".join(collapsed(states)))
        actual = "\n".join(lines) + "\n"
        expected = golden_path.read_text(encoding="utf-8")
        self.assertEqual(actual, expected)


if __name__ == "__main__":
    unittest.main()
