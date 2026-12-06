"""``import main`` builds nothing: no HA client, no web server, no state files.

The HA client and the dashboard used to be built at import. A missing
``HA_URL`` crashed ``--replay``, ``--sim`` opened the Pi's own profile, tank
and shot history, and the HA client was built twice.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REAL_FILES = ("shot_history.json", "water_tank.json", "machine_profile.json")
# Cleared so the caller's shell cannot point the run at other files.
CLEARED = (
    "ADC_TYPE",
    "SIM_SEED",
    "HA_URL",
    "HA_TOKEN",
    "SHOT_HISTORY_STATE",
    "WATER_TANK_STATE",
    "MACHINE_PROFILE_STATE",
)

# Stop ``BaristaOS.run`` before it starts sensors or the web server.
_NO_RUN = """
from baristaos.app import BaristaOS

def _stop(self, max_ticks=None, max_seconds=None):
    for sensor in self.all_sensors:
        stop = getattr(sensor, "stop", None)
        if stop is not None:
            stop()
    return 0

BaristaOS.run = _stop
"""


class TestMainImport(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.state = self.home / ".baristaos"

    def _run(self, script, **env):
        merged = {k: v for k, v in os.environ.items() if k not in CLEARED}
        merged.update(
            {
                "HOME": str(self.home),
                "HA_ENABLE": "false",
                "DHT_ENABLE": "false",
                "DISPLAY_ENABLE": "false",
                "WEB_ENABLE": "true",
                "WEB_PORT": "0",
            }
        )
        merged.update(env)
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=ROOT,
            env=merged,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result

    def _real_files(self):
        return [name for name in REAL_FILES if (self.state / name).exists()]

    def test_import_with_web_enabled_creates_no_state(self):
        script = """
import threading
import main

assert main.web_server is None, main.web_server
assert main.client_ha is None, main.client_ha
names = [thread.name for thread in threading.enumerate()]
assert "shot-history" not in names, names
assert "water-tank" not in names, names
print("import-ok")
"""
        result = self._run(script)
        self.assertIn("import-ok", result.stdout)
        self.assertFalse(self.state.exists())

    def test_import_and_replay_survive_incomplete_ha_settings(self):
        script = (
            _NO_RUN
            + """
import main

assert main.client_ha is None
assert main.main(["--replay", "baristaos/test/replay/session.csv"]) == 0
print("replay-ok")
"""
        )
        result = self._run(script, HA_ENABLE="true")
        self.assertIn("replay-ok", result.stdout)
        self.assertEqual(self._real_files(), [])

    def test_sim_uses_sim_files_and_builds_ha_once(self):
        script = (
            _NO_RUN
            + """
import main

assert main.main(["--sim"]) == 0
assert main.client_ha is not None
assert main.web_server is not None
assert main.web_server.shot_history.simulated
print("sim-ok")
"""
        )
        result = self._run(
            script, HA_ENABLE="true", HA_URL="http://ha.invalid", HA_TOKEN="t"
        )
        self.assertIn("sim-ok", result.stdout)
        self.assertEqual(result.stdout.count("Connecting to Home Assistant"), 1)
        self.assertEqual(self._real_files(), [])

    def test_hardware_path_builds_the_web_server_on_demand(self):
        script = """
import main

def _none(*args, **kwargs):
    return []

main.build_analog_devices = _none
main.build_digital_sensors = _none
_, _, _, serve, _ = main.build_from_env(sim=False)
assert serve is not None
assert not serve.shot_history.simulated
print("hw-ok")
"""
        result = self._run(script)
        self.assertIn("hw-ok", result.stdout)


if __name__ == "__main__":
    unittest.main()
