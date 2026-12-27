"""``import main`` builds nothing: no HA client, no web server, no state files.

The HA client and the dashboard used to be built at import. A missing
``HA_URL`` crashed ``--replay``, ``--sim`` opened the Pi's own profile, tank
and shot history, and the HA client was built twice.
"""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from baristaos.channeling_guard import ENV_NAMES as CHANNELING_NAMES
from baristaos.machine_thresholds import ENV_NAMES as THRESHOLD_NAMES
from baristaos.shot_targets import ENV_NAMES as TARGET_NAMES

ROOT = Path(__file__).resolve().parents[2]
REAL_FILES = (
    "shot_history.json",
    "water_tank.json",
    "machine_profile.json",
    "reference_shots.json",
    "beans.json",
)
# Cleared so settings in the caller's shell cannot steer the run.
CLEARED = (
    "ADC_TYPE",
    "BEAN_BAGS_STATE",
    "FLOW_CALIBRATION_PATH",
    "SIM_SEED",
    "HA_URL",
    "HA_TOKEN",
    "HA_VERIFY_SSL",
    "MACHINE_PROFILE",
    "MACHINE_PROFILE_STATE",
    "MQTT_STATE",
    "PRESSURE_OFFSET_DIR",
    "REFERENCE_SHOTS_STATE",
    "SCALE_STATE",
    "SHOT_HISTORY_MAX",
    "SHOT_HISTORY_STATE",
    "STORAGE_BACKEND",
    "VISUALIZER_STATE",
    "WATER_TANK_ML",
    "WATER_TANK_STATE",
    "WEB_HOST",
    *TARGET_NAMES,
    *THRESHOLD_NAMES,
) + CHANNELING_NAMES

# Hardware sensor builders that record the call instead of opening drivers.
_NO_SENSORS = """
import main

built = []

def _none(*args, **kwargs):
    built.append("sensors")
    return []

main.build_analog_devices = _none
main.build_digital_sensors = _none
"""

# Dashboards on their own folders under HOME, and a check that one is
# refused with an error that says why.
_FOLDERS = """
import os
from baristaos.state_home import expand_state_path


def folder(name, **settings):
    os.makedirs(expand_state_path(f"~/{name}"), exist_ok=True)
    environ = {
        "MACHINE_PROFILE_STATE": f"~/{name}/profile.json",
        "WATER_TANK_STATE": f"~/{name}/tank.json",
        "SHOT_HISTORY_STATE": f"~/{name}/shots.json",
        "REFERENCE_SHOTS_STATE": f"~/{name}/refs.json",
        "BEAN_BAGS_STATE": f"~/{name}/beans.json",
        "VISUALIZER_STATE": f"~/{name}/visualizer.json",
    }
    environ.update(settings)
    return environ


def refused(environ, words):
    try:
        main.build_from_env(sim=True, environ=environ)
    except ValueError as error:
        assert words in str(error), error
    else:
        raise AssertionError(f"not refused: {environ}")
"""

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

    def _run(self, script, backend="json", **env):
        """Run ``script`` in a fresh interpreter. ``backend`` None leaves the
        storage setting unset, which is SQLite. The other tests here check
        the JSON files, so they pin the JSON backend."""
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
        if backend is not None:
            merged["STORAGE_BACKEND"] = backend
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
        self.assertNotIn("Connecting to Home Assistant", result.stdout)

    def test_sim_uses_sim_files_and_builds_ha_once(self):
        script = (
            _NO_RUN
            + """
import main

assert main.main(["--sim"]) == 0
assert main.client_ha is not None
assert main.web_server is not None
assert main.web_server.shot_history.simulated
references = main.web_server.references.state_path
assert references.endswith("/.baristaos/sim_reference_shots.json"), references
beans = main.web_server.beans.state_path
assert beans.endswith("/.baristaos/sim_beans.json"), beans
account = main.web_server.visualizer.state_path
assert account.endswith("/.baristaos/sim_visualizer.json"), account
print("sim-ok")
"""
        )
        result = self._run(
            script, HA_ENABLE="true", HA_URL="http://ha.invalid", HA_TOKEN="t"
        )
        self.assertIn("sim-ok", result.stdout)
        self.assertEqual(result.stdout.count("Connecting to Home Assistant"), 1)
        self.assertEqual(self._real_files(), [])

    def test_hardware_path_builds_one_server_on_the_real_files(self):
        script = (
            _NO_SENSORS
            + """
_, _, _, serve, _ = main.build_from_env(sim=False)
_, _, _, again, _ = main.build_from_env(sim=False)
assert again is serve, "a second build opened the state files again"
assert not serve.shot_history.simulated
parts = (serve.shot_history, serve.tank, serve.profiles, serve.references)
for part in parts + (serve.beans,):
    print("PATH", part.state_path)
# Each new shot is linked to the active bag.
assert serve.shot_history._bag_source == serve.beans.active_id
# The Visualizer file is read on use: building the dashboard writes nothing.
import os
account = serve.visualizer.state_path
assert account.endswith("/.baristaos/visualizer.json"), account
assert not os.path.exists(account), account
print("hw-ok")
"""
        )
        result = self._run(script)
        self.assertIn("hw-ok", result.stdout)
        paths = sorted(
            Path(line.split(" ", 1)[1]).name
            for line in result.stdout.splitlines()
            if line.startswith("PATH ")
        )
        self.assertEqual(paths, sorted(REAL_FILES))
        for line in result.stdout.splitlines():
            if line.startswith("PATH "):
                self.assertEqual(Path(line[5:]).parent, self.state)

    def test_a_cached_server_is_not_reused_closed_or_with_other_settings(self):
        script = (
            _NO_SENSORS
            + """
_, _, _, serve, _ = main.build_from_env(sim=False)
try:
    main.build_from_env(sim=False, environ={"WEB_PORT": "9000"})
except ValueError as error:
    assert "already open" in str(error), error
else:
    raise AssertionError("a second port got the first server back")
try:
    main.build_from_env(sim=False, environ={"SHOT_HISTORY_MAX": "7"})
except ValueError:
    pass
else:
    raise AssertionError("a second SHOT_HISTORY_MAX got the first server back")
# The log caches each shot's channeling flag: other thresholds, other log.
try:
    main.build_from_env(sim=False, environ={"CHANNELING_DROP_BAR": "2.5"})
except ValueError as error:
    assert "CHANNELING_*" in str(error), error
else:
    raise AssertionError("other channeling thresholds got the first server back")
# The page judges every shot by the targets: other targets, other server.
try:
    main.build_from_env(sim=False, environ={"SHOT_TARGET_ML": "36"})
except ValueError as error:
    assert "SHOT_TARGET_ML" in str(error), error
else:
    raise AssertionError("another volume target got the first server back")
# The open server classifies with its own thresholds.
try:
    main.build_from_env(sim=False, environ={"THRESHOLD_READY_MIN_BAR": "0.9"})
except ValueError as error:
    assert "THRESHOLD_*" in str(error), error
else:
    raise AssertionError("another ready band got the first server back")
# The same thresholds written another way are the same thresholds.
_, _, _, same, _ = main.build_from_env(
    sim=False,
    environ={
        "CHANNELING_DROP_BAR": "1.50",
        "CHANNELING_TAIL_SECONDS": "",
        "THRESHOLD_READY_MIN_BAR": "0.80",
    },
)
assert same is serve, "the default thresholds did not get the open server"
import os

# Another reference file on the same shot log: refused, not a second
# set of tank and shot-history writers on the same files.
try:
    main.build_from_env(
        sim=False, environ={"REFERENCE_SHOTS_STATE": "~/.baristaos/other_refs.json"}
    )
except ValueError as error:
    assert "REFERENCE_SHOTS_STATE" in str(error), error
else:
    raise AssertionError("a second reference file got a server")
# Other shot files but the same reference file: one writer per file.
try:
    main.build_from_env(
        sim=False, environ={"SHOT_HISTORY_STATE": "~/.baristaos/other_shots.json"}
    )
except ValueError as error:
    assert "already open" in str(error), error
else:
    raise AssertionError("two servers share one reference file")
from baristaos.state_home import expand_state_path
assert not os.path.exists(expand_state_path("~/.baristaos/other_shots.json"))
# A reference file that is this dashboard's own shot log: refused before
# any store opens, so the shot log is never written as references.
others = {
    "MACHINE_PROFILE_STATE": "~/.baristaos/p2.json",
    "WATER_TANK_STATE": "~/.baristaos/t2.json",
    "SHOT_HISTORY_STATE": "~/.baristaos/s2.json",
}
try:
    main.build_from_env(
        sim=False, environ=dict(others, REFERENCE_SHOTS_STATE="~/.baristaos/s2.json")
    )
except ValueError as error:
    assert "also a state file" in str(error), error
else:
    raise AssertionError("the shot log was taken as the reference file")
# The open dashboard's reference file through a linked folder: the same file.
state = expand_state_path("~/.baristaos")
link = state + "-link"
os.symlink(state, link)
try:
    main.build_from_env(
        sim=False,
        environ=dict(others, REFERENCE_SHOTS_STATE=link + "/reference_shots.json"),
    )
except ValueError as error:
    assert "already open" in str(error), error
else:
    raise AssertionError("a linked folder hid a shared reference file")
# A shot log that is the open dashboard's reference file.
try:
    main.build_from_env(
        sim=False,
        environ=dict(
            others,
            SHOT_HISTORY_STATE="~/.baristaos/reference_shots.json",
            REFERENCE_SHOTS_STATE="~/.baristaos/r2.json",
        ),
    )
except ValueError as error:
    assert "reference file of an open dashboard" in str(error), error
else:
    raise AssertionError("a shot log took the open reference file")
# Each store keeps a .bak beside its file, and a write replaces it: a file
# that is another store's .bak, or has one as its own, is the same clash.
clashes = (
    # This dashboard: the reference file is the shot log's .bak, and back.
    (dict(others, REFERENCE_SHOTS_STATE="~/.baristaos/s2.json.bak"), "also a state file"),
    (
        dict(
            others,
            SHOT_HISTORY_STATE="~/.baristaos/r2.json.bak",
            REFERENCE_SHOTS_STATE="~/.baristaos/r2.json",
        ),
        "also a state file",
    ),
    # The open dashboard: its shot log's .bak, its reference file's .bak.
    (
        dict(others, REFERENCE_SHOTS_STATE="~/.baristaos/shot_history.json.bak"),
        "already open",
    ),
    (
        dict(
            others,
            SHOT_HISTORY_STATE="~/.baristaos/reference_shots.json.bak",
            REFERENCE_SHOTS_STATE="~/.baristaos/r2.json",
        ),
        "reference file of an open dashboard",
    ),
)
for environ, refused in clashes:
    try:
        main.build_from_env(sim=False, environ=environ)
    except ValueError as error:
        assert refused in str(error), error
    else:
        raise AssertionError(f"a .bak clash got a server: {environ}")

# Another bean bags file on the same shot log: refused like references.
try:
    main.build_from_env(
        sim=False, environ={"BEAN_BAGS_STATE": "~/.baristaos/other_beans.json"}
    )
except ValueError as error:
    assert "BEAN_BAGS_STATE" in str(error), error
else:
    raise AssertionError("a second bean bags file got a server")
# The bean bags file follows the same rules, after the reference file.
fresh_refs = dict(others, REFERENCE_SHOTS_STATE="~/.baristaos/r2.json")
bean_clashes = (
    # This dashboard: its shot log, its reference file, and their .bak.
    (dict(fresh_refs, BEAN_BAGS_STATE="~/.baristaos/s2.json"), "also a state file"),
    (dict(fresh_refs, BEAN_BAGS_STATE="~/.baristaos/r2.json"), "also a state file"),
    (
        dict(fresh_refs, BEAN_BAGS_STATE="~/.baristaos/r2.json.bak"),
        "also a state file",
    ),
    # The open dashboard: its bean bags file, its shot log.
    (fresh_refs, "already open"),
    (
        dict(fresh_refs, BEAN_BAGS_STATE="~/.baristaos/shot_history.json"),
        "already open",
    ),
    # A shot log that is the open dashboard's bean bags file, or its .bak.
    (
        dict(
            fresh_refs,
            SHOT_HISTORY_STATE="~/.baristaos/beans.json",
            BEAN_BAGS_STATE="~/.baristaos/b2.json",
        ),
        "bean bags file of an open dashboard",
    ),
    (
        dict(
            fresh_refs,
            SHOT_HISTORY_STATE="~/.baristaos/beans.json.bak",
            BEAN_BAGS_STATE="~/.baristaos/b2.json",
        ),
        "bean bags file of an open dashboard",
    ),
)
for environ, refused in bean_clashes:
    try:
        main.build_from_env(sim=False, environ=environ)
    except ValueError as error:
        assert refused in str(error), (environ, error)
        if refused != "bean bags file of an open dashboard":
            assert "BEAN_BAGS_STATE" in str(error), error
    else:
        raise AssertionError(f"a bean bags clash got a server: {environ}")
for name in ("p2.json", "t2.json", "s2.json", "r2.json", "b2.json"):
    assert not os.path.exists(expand_state_path("~/.baristaos/" + name)), name

# The app shut down: its writers are stopped, so a new build opens anew.
serve.shot_history.close()
serve.tank.close()
serve.maintenance.close()
_, _, _, fresh, _ = main.build_from_env(sim=False, environ={"WEB_PORT": "9000"})
assert fresh is not serve, "a closed server was handed out again"
assert fresh.port == 9000
fresh.tank.update(0.0)
fresh.tank.save(timeout=2.0)
fresh.shot_history.close()
fresh.tank.close()
print("cache-ok")
"""
        )
        result = self._run(script)
        self.assertIn("cache-ok", result.stdout)

    def test_with_the_dashboard_off_shots_still_go_to_the_saved_bag(self):
        self.state.mkdir(parents=True)
        beans = self.state / "sim_beans.json"
        beans.write_text(
            json.dumps(
                {
                    "version": 1,
                    "next_id": 3,
                    "active_id": 2,
                    "low_shots": 3,
                    "bags": [
                        {"id": 1, "name": "Old", "weight_g": 250},
                        {"id": 2, "name": "Kiambu", "weight_g": 250},
                    ],
                }
            )
        )
        before = beans.read_bytes()
        script = """
from baristaos.app import BaristaOS

def _report(self, max_ticks=None, max_seconds=None):
    print("BAG", self.shot_history._bag_source())
    for sensor in self.all_sensors:
        stop = getattr(sensor, "stop", None)
        if stop is not None:
            stop()
    return 0

BaristaOS.run = _report
import main

assert main.main(["--sim"]) == 0
assert main.web_server is None
print("headless-ok")
"""
        result = self._run(script, WEB_ENABLE="false")
        self.assertIn("headless-ok", result.stdout)
        self.assertIn("BAG 2", result.stdout)
        # Read only: the bag file is not written.
        self.assertEqual(beans.read_bytes(), before)
        self.assertFalse((self.state / "sim_beans.json.bak").exists())

    def test_with_the_dashboard_off_a_failed_load_keeps_reference_ids_free(self):
        self.state.mkdir(parents=True)
        (self.state / "sim_shot_history.json").write_text("{not json")
        references = self.state / "sim_reference_shots.json"
        references.write_text(
            json.dumps({"version": 1, "beans": {"kenya": 81}, "default": 90})
        )
        before = references.read_bytes()
        script = """
from baristaos.app import BaristaOS

def _report(self, max_ticks=None, max_seconds=None):
    history = self.shot_history
    print("LOADED", history.loaded)
    history.open()
    history.sample(0.0, 9.0, 1.2, 1.5)
    print("ID", history.commit(28.0, 36.0)["id"])
    history.close()
    for sensor in self.all_sensors:
        stop = getattr(sensor, "stop", None)
        if stop is not None:
            stop()
    return 0

BaristaOS.run = _report
import main

assert main.main(["--sim"]) == 0
assert main.web_server is None
print("headless-ok")
"""
        result = self._run(script, WEB_ENABLE="false")
        self.assertIn("headless-ok", result.stdout)
        self.assertIn("LOADED False", result.stdout)
        # The new shot skips every id a kept reference names.
        self.assertIn("ID 91", result.stdout)
        # Read only: the reference file is not written or moved aside.
        self.assertEqual(references.read_bytes(), before)
        names = sorted(path.name for path in self.state.iterdir())
        self.assertFalse(
            [name for name in names if name.startswith("sim_reference_shots.json.")],
            names,
        )

    def test_with_the_dashboard_off_sqlite_never_reads_the_json_references(self):
        # The JSON files from before the upgrade, the log unreadable: the
        # SQLite log loads, so the reference file is not read for its ids.
        self.state.mkdir(parents=True)
        (self.state / "sim_shot_history.json").write_text("{not json")
        references = self.state / "sim_reference_shots.json"
        references.write_text(
            json.dumps({"version": 1, "beans": {"kenya": 81}, "default": 90})
        )
        before = references.read_bytes()
        script = """
from unittest import mock

from baristaos.app import BaristaOS

def _report(self, max_ticks=None, max_seconds=None):
    history = self.shot_history
    print("LOADED", history.loaded)
    history.open()
    history.sample(0.0, 9.0, 1.2, 1.5)
    print("ID", history.commit(28.0, 36.0)["id"])
    history.close()
    for sensor in self.all_sensors:
        stop = getattr(sensor, "stop", None)
        if stop is not None:
            stop()
    return 0

BaristaOS.run = _report
import main

with mock.patch(
    "baristaos.storage.saved_shot_ids", side_effect=AssertionError("read")
):
    assert main.main(["--sim"]) == 0
assert main.web_server is None
print("headless-ok")
"""
        result = self._run(script, backend=None, WEB_ENABLE="false")
        self.assertIn("headless-ok", result.stdout)
        self.assertIn("LOADED True", result.stdout)
        self.assertIn("ID 1", result.stdout)
        self.assertEqual(references.read_bytes(), before)
        self.assertTrue((self.state / "sim_baristaos.db").exists())

    def test_with_the_dashboard_off_the_bag_file_is_no_other_stores(self):
        # The bags file is still opened with the dashboard off, and a file
        # it cannot read is moved aside: refused before anything is built.
        script = """
import os

import main
from baristaos.state_home import expand_state_path

profile, tank, shots = main._state_paths(True)
for path in (shots, shots + ".bak", profile, tank + ".bak"):
    try:
        main.build_from_env(
            sim=True, environ={"WEB_ENABLE": "false", "BEAN_BAGS_STATE": path}
        )
    except ValueError as error:
        assert "BEAN_BAGS_STATE" in str(error), error
        assert "also a state file of this machine" in str(error), error
    else:
        raise AssertionError("a clashing bags file was opened: " + path)
assert not os.path.exists(expand_state_path(shots)), "a store was opened"
own = main.build_from_env(sim=True, environ={"WEB_ENABLE": "false"})
assert own[3] is None
print("refused-ok")
"""
        result = self._run(script)
        self.assertIn("refused-ok", result.stdout)
        self.assertEqual(self._real_files(), [])

    def test_with_the_dashboard_off_the_bag_file_is_not_the_reference_file(self):
        # The bags loader would move the reference file aside: it is not
        # bags. Refused before it is opened, on the Pi's files and the
        # simulator's, and for a REFERENCE_SHOTS_STATE set elsewhere.
        self.state.mkdir(parents=True)
        saved = json.dumps({"version": 1, "beans": {"kenya": 81}, "default": 90})
        for name in ("reference_shots.json", "sim_reference_shots.json"):
            (self.state / name).write_text(saved)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "refs.json").write_text(saved)
        script = (
            _NO_SENSORS
            + """
from baristaos.state_home import expand_state_path

def refused(sim, environ):
    environ = dict(environ, WEB_ENABLE="false")
    try:
        main.build_from_env(sim=sim, environ=environ)
    except ValueError as error:
        assert "BEAN_BAGS_STATE" in str(error), error
        assert "also a state file of this machine" in str(error), error
    else:
        raise AssertionError(f"a bags file on the references was opened: {environ}")

for sim, name in ((True, "sim_reference_shots.json"), (False, "reference_shots.json")):
    assert main._reference_path(sim) == "~/.baristaos/" + name, sim
    for bags in ("~/.baristaos/" + name, "~/.baristaos/" + name + ".bak"):
        refused(sim, {"BEAN_BAGS_STATE": bags})
        refused(sim, {"BEAN_BAGS_STATE": expand_state_path(bags)})
    custom = "~/elsewhere/refs.json"
    for bags in (custom, custom + ".bak"):
        refused(sim, {"REFERENCE_SHOTS_STATE": custom, "BEAN_BAGS_STATE": bags})
assert built == [], built
# The whole start stops there too, before the shot log opens.
import os
os.environ["WEB_ENABLE"] = "false"
os.environ["BEAN_BAGS_STATE"] = "~/.baristaos/sim_reference_shots.json"
try:
    main.main(["--sim"])
except ValueError as error:
    assert "BEAN_BAGS_STATE" in str(error), error
else:
    raise AssertionError("main ran with the bags on the reference file")
print("reference-ok")
"""
        )
        result = self._run(script)
        self.assertIn("reference-ok", result.stdout, result.stderr)
        # Nothing was read as bags: no file moved aside, rewritten or added.
        self.assertEqual(
            sorted(path.name for path in self.state.iterdir()),
            ["reference_shots.json", "sim_reference_shots.json"],
        )
        for path in (
            self.state / "reference_shots.json",
            self.state / "sim_reference_shots.json",
            elsewhere / "refs.json",
        ):
            self.assertEqual(path.read_text(), saved, path)
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ["refs.json"])

    def test_on_json_no_state_file_is_the_database_or_its_wal_or_shm(self):
        # SQLite is the default: a JSON store, Visualizer or calibration
        # file on its database would replace the shots kept there. Refused
        # with the dashboard on and off, the database where SQLite would
        # put it: in the shot history's folder, sim_ in the simulator.
        script = (
            _NO_SENSORS
            + """
from baristaos.state_home import expand_state_path

STORES = (
    "MACHINE_PROFILE_STATE",
    "WATER_TANK_STATE",
    "SHOT_HISTORY_STATE",
    "REFERENCE_SHOTS_STATE",
    "BEAN_BAGS_STATE",
    "FLOW_CALIBRATION_PATH",
)
checked = 0
for sim, name in ((True, "sim_baristaos.db"), (False, "baristaos.db")):
    for folder in ("~/.baristaos", "~/elsewhere"):
        database = f"{folder}/{name}"
        assert main._database_path(sim) == expand_state_path(
            f"~/.baristaos/{name}"
        ), sim
        for web in ("true", "false"):
            variables = STORES + (("VISUALIZER_STATE",) if web == "true" else ())
            for variable in variables:
                for suffix in ("", "-wal", "-shm"):
                    environ = {
                        "WEB_ENABLE": web,
                        "SHOT_HISTORY_STATE": f"{folder}/shots.json",
                        variable: database + suffix,
                    }
                    try:
                        main.build_from_env(sim=sim, environ=environ)
                    except ValueError as error:
                        message = str(error)
                        assert variable in message, (environ, message)
                        assert "is the database" in message, (environ, message)
                        assert "STORAGE_BACKEND=sqlite" in message, message
                    else:
                        raise AssertionError(f"accepted: {environ}, sim={sim}")
                    checked += 1
assert checked == 2 * 2 * (6 + 7) * 3, checked
assert built == [], built
# The database follows the shot history's folder: another folder's name
# is not this one's database.
main.build_from_env(
    sim=True,
    environ={
        "WEB_ENABLE": "false",
        "SHOT_HISTORY_STATE": "~/elsewhere/shots.json",
        "BEAN_BAGS_STATE": "~/.baristaos/sim_baristaos.db-wal",
    },
)
print("database-ok")
"""
        )
        result = self._run(script)
        self.assertIn("database-ok", result.stdout, result.stderr)
        # Refused before anything opened: no database, no store file.
        self.assertFalse(self.state.exists())
        self.assertFalse((self.home / "elsewhere").exists())

    def test_on_json_an_open_dashboard_does_not_skip_the_database_check(self):
        # The calibration files are not part of what an open dashboard is
        # reused for, so a later build that puts one on the database must
        # be refused too, not handed the open dashboard and its sensors.
        script = (
            _NO_SENSORS
            + """
import os

from baristaos.state_home import expand_state_path

for sim, name in ((False, "baristaos.db"), (True, "sim_baristaos.db")):
    _, _, _, serve, _ = main.build_from_env(sim=sim)
    assert serve is not None
    database = expand_state_path("~/.baristaos/" + name)
    for suffix in ("", "-wal", "-shm"):
        environ = {"FLOW_CALIBRATION_PATH": database + suffix}
        try:
            main.build_from_env(sim=sim, environ=environ)
        except ValueError as error:
            assert "FLOW_CALIBRATION_PATH" in str(error), error
            assert "is the database" in str(error), error
        else:
            raise AssertionError(f"the open dashboard was reused: {environ}")
    # The same settings still get the open dashboard.
    _, _, _, again, _ = main.build_from_env(sim=sim)
    assert again is serve, sim
    serve.shot_history.close()
    serve.tank.close()
    for suffix in ("", "-wal", "-shm"):
        assert not os.path.exists(database + suffix), database + suffix
print("cached-ok")
"""
        )
        result = self._run(script)
        self.assertIn("cached-ok", result.stdout, result.stderr)

    def test_a_refused_build_drops_only_its_own_calibration_claims(self):
        # A build refused before its sensors exist opened no calibration
        # file. Its claims go, so a corrected retry in the same process is
        # not refused for them; an earlier build's claims stay.
        script = (
            _NO_SENSORS
            + """
from baristaos.state_home import expand_state_path

database = expand_state_path("~/.baristaos/baristaos.db")
flow = expand_state_path("~/.baristaos/flow.json")
for backend in ("json", "sqlite"):
    for web in ("true", "false"):
        before = set(main._calibration_names)
        environ = {
            "STORAGE_BACKEND": backend,
            "WEB_ENABLE": web,
            "FLOW_CALIBRATION_PATH": database,
        }
        try:
            main.build_from_env(sim=False, environ=environ)
        except ValueError as error:
            assert "database" in str(error), (environ, error)
        else:
            raise AssertionError(f"accepted: {environ}")
        assert main._calibration_names == before, (environ, main._calibration_names)
        assert database not in main._calibration_names, environ
# Corrected, the retry goes through, and keeps its claim.
_, _, _, serve, _ = main.build_from_env(
    sim=False, environ={"STORAGE_BACKEND": "sqlite", "FLOW_CALIBRATION_PATH": flow}
)
assert serve is not None
assert flow in main._calibration_names
# A later refused build drops its own claim and keeps that one.
other = expand_state_path("~/.baristaos/other_flow.json")
try:
    main.build_from_env(
        sim=False, environ={"FLOW_CALIBRATION_PATH": other, "WEB_PORT": "abc"}
    )
except ValueError:
    pass
else:
    raise AssertionError("WEB_PORT=abc was accepted")
assert other not in main._calibration_names
assert flow in main._calibration_names
serve.shot_history.close()
serve.tank.close()
assert built == ["sensors", "sensors"], built
print("claims-ok")
"""
        )
        result = self._run(script, backend=None)
        self.assertIn("claims-ok", result.stdout, result.stderr)

    def test_bad_web_setting_fails_before_the_sensors_are_built(self):
        script = (
            _NO_SENSORS
            + """
try:
    main.build_from_env(sim=False)
except ValueError:
    pass
else:
    raise AssertionError("WEB_PORT=abc was accepted")
assert built == [], built
print("order-ok")
"""
        )
        result = self._run(script, WEB_PORT="abc")
        self.assertIn("order-ok", result.stdout)

    def test_the_visualizer_file_is_never_another_stores_file(self):
        # Clearing the account deletes its file, so it is never a state file.
        script = (
            _NO_SENSORS
            + """
import os
from baristaos.state_home import expand_state_path

_, _, _, serve, _ = main.build_from_env(sim=False)
# The open dashboard with another account file: refused, not a second server.
try:
    main.build_from_env(
        sim=False, environ={"VISUALIZER_STATE": "~/.baristaos/other_v.json"}
    )
except ValueError as error:
    assert "VISUALIZER_STATE" in str(error), error
else:
    raise AssertionError("a second Visualizer file got the open server")
others = {
    "MACHINE_PROFILE_STATE": "~/.baristaos/p2.json",
    "WATER_TANK_STATE": "~/.baristaos/t2.json",
    "SHOT_HISTORY_STATE": "~/.baristaos/s2.json",
    "REFERENCE_SHOTS_STATE": "~/.baristaos/r2.json",
    "BEAN_BAGS_STATE": "~/.baristaos/b2.json",
}
clashes = (
    # This dashboard's own files and their .bak.
    (dict(others, VISUALIZER_STATE="~/.baristaos/s2.json"), "also a state file"),
    (dict(others, VISUALIZER_STATE="~/.baristaos/b2.json.bak"), "also a state file"),
    (dict(others, VISUALIZER_STATE="~/.baristaos/r2.json"), "also a state file"),
    # The sensors' calibration files: Remove would delete them.
    (dict(others, VISUALIZER_STATE="~/.baristaos/flow.json"), "also a state file"),
    (
        dict(others, VISUALIZER_STATE="~/.baristaos/pressure_head.json"),
        "also a state file",
    ),
    (
        dict(others, VISUALIZER_STATE="~/.baristaos/pressure_boiler.json"),
        "also a state file",
    ),
    # The open dashboard's files.
    (
        dict(others, VISUALIZER_STATE="~/.baristaos/shot_history.json"),
        "already open",
    ),
    (dict(others, VISUALIZER_STATE="~/.baristaos/beans.json.bak"), "already open"),
    # A shot log that is the open dashboard's Visualizer file.
    (
        dict(
            others,
            SHOT_HISTORY_STATE="~/.baristaos/visualizer.json",
            VISUALIZER_STATE="~/.baristaos/v2.json",
        ),
        "Visualizer file of an open dashboard",
    ),
)
for environ, refused in clashes:
    try:
        main.build_from_env(sim=False, environ=environ)
    except ValueError as error:
        assert refused in str(error), (environ, error)
    else:
        raise AssertionError(f"a Visualizer clash got a server: {environ}")
for name in ("p2.json", "t2.json", "s2.json", "r2.json", "b2.json", "v2.json"):
    assert not os.path.exists(expand_state_path("~/.baristaos/" + name)), name
# Other state files sharing the default account file: fine, it is not cached.
_, _, _, second, _ = main.build_from_env(sim=False, environ=others)
assert second is not serve
assert second.visualizer.state_path == serve.visualizer.state_path
print("visualizer-clash-ok")
"""
        )
        result = self._run(script)
        self.assertIn("visualizer-clash-ok", result.stdout)

    def test_a_calibration_file_and_an_account_file_never_meet(self):
        # A build's environ steers its calibration paths, so they are checked
        # across builds, whichever came first.
        script = (
            _NO_SENSORS
            + """
others = {
    "MACHINE_PROFILE_STATE": "~/.baristaos/p2.json",
    "WATER_TANK_STATE": "~/.baristaos/t2.json",
    "SHOT_HISTORY_STATE": "~/.baristaos/s2.json",
    "REFERENCE_SHOTS_STATE": "~/.baristaos/r2.json",
    "BEAN_BAGS_STATE": "~/.baristaos/b2.json",
}

def refused(environ, words):
    try:
        main.build_from_env(sim=False, environ=environ)
    except ValueError as error:
        assert words in str(error), (environ, error)
    else:
        raise AssertionError(f"accepted: {environ}")

# An earlier build's flow calibration is never a later dashboard's account.
_, _, _, serve, _ = main.build_from_env(
    sim=False,
    environ={
        "FLOW_CALIBRATION_PATH": "~/.baristaos/own_flow.json",
        "VISUALIZER_STATE": "~/.baristaos/v1.json",
    },
)
refused(
    dict(others, VISUALIZER_STATE="~/.baristaos/own_flow.json"),
    "calibration file of sensors built in this process",
)
refused(
    dict(others, VISUALIZER_STATE="~/.baristaos/own_flow.json.bak"),
    "calibration file of sensors built in this process",
)
# Nor is the open dashboard's account a later build's calibration: with
# the same dashboard, already open...
refused(
    {
        "FLOW_CALIBRATION_PATH": "~/.baristaos/v1.json",
        "VISUALIZER_STATE": "~/.baristaos/v1.json",
    },
    "FLOW_CALIBRATION_PATH puts a calibration file at",
)
# ...or with no dashboard at all.
refused(
    {
        "WEB_ENABLE": "false",
        "PRESSURE_OFFSET_DIR": "~/.baristaos",
        "FLOW_CALIBRATION_PATH": "~/.baristaos/v1.json.bak",
    },
    "Visualizer file of an open dashboard",
)
_, _, _, second, _ = main.build_from_env(
    sim=False,
    environ=dict(others, VISUALIZER_STATE="~/.baristaos/pz/pressure_head.json"),
)
refused(
    {"WEB_ENABLE": "false", "PRESSURE_OFFSET_DIR": "~/.baristaos/pz"},
    "PRESSURE_OFFSET_DIR puts a calibration file at",
)
assert sorted(main._web_servers.values(), key=id) == sorted([serve, second], key=id)
print("calibration-claims-ok")
"""
        )
        result = self._run(script)
        self.assertIn("calibration-claims-ok", result.stdout)

    def test_sim_dashboard_honours_shot_history_max(self):
        script = """
import main

devices, _, _, serve, _ = main.build_from_env(sim=True)
assert serve.shot_history.simulated
assert serve.shot_history.max_shots == 5, serve.shot_history.max_shots
for sensor in devices:
    stop = getattr(sensor, "stop", None)
    if stop is not None:
        stop()
print("sim-max-ok")
"""
        result = self._run(script, SHOT_HISTORY_MAX="5")
        self.assertIn("sim-max-ok", result.stdout)
        self.assertEqual(self._real_files(), [])

    def test_sqlite_is_the_default_and_leaves_the_json_files_alone(self):
        self.state.mkdir(parents=True)
        old = {
            "sim_shot_history.json": '{"version": 1, "next_id": 2, "shots": []}',
            "sim_reference_shots.json": '{"version": 1, "references": {}}',
            "sim_beans.json": '{"version": 1, "next_id": 1, "bags": []}',
        }
        for name, text in old.items():
            (self.state / name).write_text(text)
        before = {
            name: ((self.state / name).read_bytes(), (self.state / name).stat())
            for name in old
        }
        script = """
import main
from baristaos.sqlite_store import SqliteShotHistory

devices, _, _, serve, _ = main.build_from_env(sim=True)
assert isinstance(serve.shot_history, SqliteShotHistory), serve.shot_history
for part in (serve.shot_history, serve.references, serve.beans):
    print("PATH", part.state_path)
assert serve.shot_history._bag_source == serve.beans.active_id
note = serve.shot_history.status_summary()["before_upgrade"]
assert note == {"folders": ["~/.baristaos"], "setting": "STORAGE_BACKEND=json"}, note
serve.shot_history.close()
serve.tank.close()
for sensor in devices:
    stop = getattr(sensor, "stop", None)
    if stop is not None:
        stop()
print("default-ok")
"""
        result = self._run(script, backend=None)
        self.assertIn("default-ok", result.stdout)
        paths = {
            line.split(" ", 1)[1]
            for line in result.stdout.splitlines()
            if line.startswith("PATH ")
        }
        self.assertEqual(paths, {str(self.state / "sim_baristaos.db")})
        for name, (data, stat) in before.items():
            with self.subTest(name=name):
                self.assertEqual((self.state / name).read_bytes(), data)
                self.assertEqual(
                    (self.state / name).stat().st_mtime_ns, stat.st_mtime_ns
                )
        names = sorted(path.name for path in self.state.iterdir())
        self.assertNotIn("sim_shot_history.json.bak", names)
        self.assertNotIn("sim_beans.json.bak", names)
        self.assertEqual(self._real_files(), [])

    def test_an_unknown_backend_is_refused_before_anything_opens(self):
        script = (
            _NO_SENSORS
            + """
for web in ("true", "false"):
    for sim in (True, False):
        try:
            main.build_from_env(sim=sim, environ={"WEB_ENABLE": web})
        except ValueError as error:
            assert "STORAGE_BACKEND" in str(error), error
        else:
            raise AssertionError("STORAGE_BACKEND=postgres was accepted")
assert built == [], built
try:
    main.main(["--sim"])
except ValueError as error:
    assert "STORAGE_BACKEND" in str(error), error
else:
    raise AssertionError("main ran with STORAGE_BACKEND=postgres")
print("backend-ok")
"""
        )
        result = self._run(script, backend="postgres")
        self.assertIn("backend-ok", result.stdout)
        self.assertFalse(self.state.exists())

    def test_with_the_dashboard_off_sqlite_shots_still_go_to_the_saved_bag(self):
        seed = """
import main
from baristaos.storage import open_stores

stores = open_stores("sqlite", main._state_paths(True)[2], "unused", "unused", True)
stores.beans.add({"name": "Old", "weight_g": 250})
kiambu = stores.beans.add({"name": "Kiambu", "weight_g": 250})
stores.beans.select(kiambu)
stores.close()
print("ACTIVE", kiambu)
"""
        seeded = self._run(seed, backend=None)
        active = [
            line.split()[1]
            for line in seeded.stdout.splitlines()
            if line.startswith("ACTIVE ")
        ]
        self.assertEqual(active, ["2"])
        script = """
from baristaos.app import BaristaOS

def _report(self, max_ticks=None, max_seconds=None):
    print("BAG", self.shot_history._bag_source())
    print("KIND", type(self.shot_history).__name__)
    for sensor in self.all_sensors:
        stop = getattr(sensor, "stop", None)
        if stop is not None:
            stop()
    return 0

BaristaOS.run = _report
import main

assert main.main(["--sim"]) == 0
assert main.web_server is None
print("headless-ok")
"""
        result = self._run(script, backend=None, WEB_ENABLE="false")
        self.assertIn("headless-ok", result.stdout)
        self.assertIn("BAG 2", result.stdout)
        self.assertIn("KIND SqliteShotHistory", result.stdout)
        self.assertFalse((self.state / "sim_beans.json").exists())

    def test_no_state_file_is_the_database_or_its_wal_or_shm(self):
        script = """
import os

import main
from baristaos.state_home import expand_state_path

database = expand_state_path("~/.baristaos/sim_baristaos.db")
for web in ("true", "false"):
    for variable in ("MACHINE_PROFILE_STATE", "WATER_TANK_STATE"):
        for suffix in ("", "-wal", "-shm"):
            try:
                main.build_from_env(
                    sim=True, environ={"WEB_ENABLE": web, variable: database + suffix}
                )
            except ValueError as error:
                assert "database" in str(error), error
            else:
                raise AssertionError(variable + suffix + " was the database")
for suffix in ("", "-wal", "-shm"):
    try:
        main.build_from_env(sim=True, environ={"VISUALIZER_STATE": database + suffix})
    except ValueError as error:
        assert "VISUALIZER_STATE" in str(error), error
    else:
        raise AssertionError("the Visualizer file was the database" + suffix)
assert not os.path.exists(database), "the database was opened"
print("database-names-ok")
"""
        result = self._run(script, backend=None)
        self.assertIn("database-names-ok", result.stdout)

    def test_one_database_gets_one_dashboard(self):
        script = (
            _NO_SENSORS
            + """
import os

from baristaos.state_home import expand_state_path

_, _, _, serve, _ = main.build_from_env(sim=False)
database = expand_state_path("~/.baristaos/baristaos.db")
assert serve.shot_history.state_path == database, serve.shot_history.state_path
# The same files on the JSON backend: refused, not a second shot log.
try:
    main.build_from_env(sim=False, environ={"STORAGE_BACKEND": "json"})
except ValueError as error:
    assert "STORAGE_BACKEND" in str(error), error
else:
    raise AssertionError("another backend got the open server")
# Another shot file in the same folder is the same database.
try:
    main.build_from_env(
        sim=False, environ={"SHOT_HISTORY_STATE": "~/.baristaos/other_shots.json"}
    )
except ValueError as error:
    assert "already open" in str(error), error
else:
    raise AssertionError("two dashboards share one database")
# A JSON dashboard whose files are this database: refused too.
for variable in ("REFERENCE_SHOTS_STATE", "BEAN_BAGS_STATE", "WATER_TANK_STATE"):
    try:
        main.build_from_env(
            sim=False,
            environ={
                "STORAGE_BACKEND": "json",
                "SHOT_HISTORY_STATE": "~/.baristaos/json_shots.json",
                "MACHINE_PROFILE_STATE": "~/.baristaos/json_profile.json",
                variable: database + "-wal",
            },
        )
    except ValueError as error:
        assert "already open" in str(error) or "database" in str(error), error
    else:
        raise AssertionError(variable + " was an open database")
assert not os.path.exists(expand_state_path("~/.baristaos/json_shots.json"))
serve.shot_history.close()
serve.tank.close()
serve.maintenance.close()
# Closed: the next build opens the database again.
_, _, _, fresh, _ = main.build_from_env(sim=False)
assert fresh is not serve
fresh.shot_history.close()
fresh.tank.close()
print("one-database-ok")
"""
        )
        result = self._run(script, backend=None)
        self.assertIn("one-database-ok", result.stdout)
        # The tank and profile are written; no JSON store was opened.
        for name in ("shot_history.json", "reference_shots.json", "beans.json"):
            self.assertFalse((self.state / name).exists(), name)
        self.assertTrue((self.state / "baristaos.db").exists())

    def test_no_calibration_file_is_the_database(self):
        script = """
import os

import main
from baristaos.state_home import expand_state_path

database = expand_state_path("~/.baristaos/sim_baristaos.db")
for web in ("true", "false"):
    for suffix in ("", "-wal", "-shm"):
        try:
            main.build_from_env(
                sim=True,
                environ={"WEB_ENABLE": web, "FLOW_CALIBRATION_PATH": database + suffix},
            )
        except ValueError as error:
            assert "calibration" in str(error), error
        else:
            raise AssertionError("the flow calibration was the database" + suffix)
assert not os.path.exists(database), "the database was opened"
# The other way round: a dashboard holds the database, then sensors are
# built with a calibration file on it.
devices, _, _, serve, _ = main.build_from_env(sim=True)
for suffix in ("", "-wal"):
    os.environ["FLOW_CALIBRATION_PATH"] = database + suffix
    try:
        main._claim_calibration_files()
    except ValueError as error:
        assert "database of an open dashboard" in str(error), error
    else:
        raise AssertionError("a calibration file took the open database")
del os.environ["FLOW_CALIBRATION_PATH"]
serve.shot_history.close()
serve.tank.close()
for sensor in devices:
    stop = getattr(sensor, "stop", None)
    if stop is not None:
        stop()
print("calibration-ok")
"""
        result = self._run(script, backend=None)
        self.assertIn("calibration-ok", result.stdout)

    def test_the_visualizer_file_is_never_a_json_file_kept_for_going_back(self):
        script = """
import os

import main
from baristaos.state_home import expand_state_path

for name in (
    "sim_shot_history.json",
    "sim_shot_history.json.bak",
    "sim_reference_shots.json",
    "sim_beans.json.bak",
):
    path = expand_state_path("~/.baristaos/" + name)
    try:
        main.build_from_env(sim=True, environ={"VISUALIZER_STATE": path})
    except ValueError as error:
        assert "VISUALIZER_STATE" in str(error), error
    else:
        raise AssertionError("the Visualizer file was " + name)
assert not os.path.exists(expand_state_path("~/.baristaos/sim_baristaos.db"))
print("way-back-ok")
"""
        result = self._run(script, backend=None)
        self.assertIn("way-back-ok", result.stdout)

    def test_sqlite_does_not_read_shot_history_max(self):
        script = """
import main
from baristaos.shot_history import ShotHistory

devices, _, _, serve, _ = main.build_from_env(sim=True)
assert serve.shot_history.max_shots == ShotHistory.MAX_SHOTS
# Another value, or a bad one, is the same open dashboard.
for value in ("7", "abc"):
    _, _, _, again, _ = main.build_from_env(
        sim=True, environ={"SHOT_HISTORY_MAX": value}
    )
    assert again is serve, value
serve.shot_history.close()
serve.tank.close()
for sensor in devices:
    stop = getattr(sensor, "stop", None)
    if stop is not None:
        stop()
print("max-ok")
"""
        result = self._run(script, backend=None, SHOT_HISTORY_MAX="0")
        self.assertIn("max-ok", result.stdout)

    def test_a_shutdown_closes_the_database_and_a_rebuild_opens_it(self):
        script = """
import os

from baristaos.app import BaristaOS

histories = []

def _shut_down(self, max_ticks=None, max_seconds=None):
    # What run() does once its loop ends.
    histories.append(self.shot_history)
    self.shutdown()
    return 0

BaristaOS.run = _shut_down
import main

assert main.main(["--sim"]) == 0
first = main.web_server
assert main.main(["--sim"]) == 0
assert main.web_server is not first, "the closed dashboard was reused"
os.environ["WEB_ENABLE"] = "false"
assert main.main(["--sim"]) == 0
assert len(histories) == 3
for history in histories:
    assert history.closed, history
    assert history.database.closed, history
print("shutdown-ok")
"""
        result = self._run(script, backend=None)
        self.assertIn("shutdown-ok", result.stdout)
        self.assertEqual(
            sorted(p.name for p in self.state.glob("sim_baristaos.db*")),
            ["sim_baristaos.db"],
        )

    def test_sqlite_keeps_the_json_files_off_the_database_and_other_writers(self):
        script = (
            _NO_SENSORS
            + """
import os
from baristaos.state_home import expand_state_path

def refused(environ, words):
    for web in ("true", "false"):
        try:
            main.build_from_env(sim=True, environ=dict(environ, WEB_ENABLE=web))
        except ValueError as error:
            assert words in str(error), (environ, web, error)
        else:
            raise AssertionError(f"accepted: {environ}, WEB_ENABLE={web}")

os.makedirs(expand_state_path("~/.baristaos"))
log = expand_state_path("~/.baristaos/sim_baristaos.db-wal")
with open(log, "w") as handle:
    handle.write('{"version": 1, "shots": []}')
# The old shot log as the database's WAL: opening it would take the log.
refused(
    {"SHOT_HISTORY_STATE": "~/.baristaos/sim_baristaos.db-wal"},
    "SHOT_HISTORY_STATE",
)
# A reference or bags file, or its .bak, that is the database or a sidecar.
refused(
    {"REFERENCE_SHOTS_STATE": "~/.baristaos/sim_baristaos.db"},
    "REFERENCE_SHOTS_STATE",
)
refused(
    {"BEAN_BAGS_STATE": "~/.baristaos/sim_baristaos.db-shm"},
    "BEAN_BAGS_STATE",
)
# The tank writing over the bags kept for going back.
refused(
    {"WATER_TANK_STATE": "~/.baristaos/b.json", "BEAN_BAGS_STATE": "~/.baristaos/b.json"},
    "BEAN_BAGS_STATE",
)
refused(
    {"MACHINE_PROFILE_STATE": "~/.baristaos/r.json.bak", "REFERENCE_SHOTS_STATE": "~/.baristaos/r.json"},
    "REFERENCE_SHOTS_STATE",
)
with open(log) as handle:
    assert handle.read() == '{"version": 1, "shots": []}'
assert not os.path.exists(expand_state_path("~/.baristaos/sim_baristaos.db"))
assert not main._web_servers, main._web_servers
print("json-files-ok")
"""
        )
        result = self._run(script, backend=None)
        self.assertIn("json-files-ok", result.stdout)

    def test_a_headless_database_is_never_an_open_dashboards_account_file(self):
        script = (
            _NO_SENSORS
            + """
import os
from baristaos.state_home import expand_state_path

os.makedirs(expand_state_path("~/other"))
_, _, _, serve, _ = main.build_from_env(
    sim=True, environ={"VISUALIZER_STATE": "~/other/sim_baristaos.db"}
)
assert serve is not None
try:
    main.build_from_env(
        sim=True,
        environ={
            "WEB_ENABLE": "false",
            "SHOT_HISTORY_STATE": "~/other/sim_shot_history.json",
        },
    )
except ValueError as error:
    assert "Visualizer file of an open dashboard" in str(error), error
else:
    raise AssertionError("the open dashboard's account file became a database")
assert not os.path.exists(expand_state_path("~/other/sim_baristaos.db"))
print("account-file-ok")
"""
        )
        result = self._run(script, backend=None)
        self.assertIn("account-file-ok", result.stdout)

    def test_an_open_sqlite_dashboards_json_files_stay_kept(self):
        script = (
            _NO_SENSORS
            + _FOLDERS
            + """
kept = '{"version": 1, "beans": {}, "default": 7}'
# A keeps its JSON bags where a later database's -shm would be.
environ = folder("a", BEAN_BAGS_STATE="~/f/sim_baristaos.db-shm")
with open(expand_state_path("~/a/refs.json"), "w") as handle:
    handle.write(kept)
_, _, _, serve, _ = main.build_from_env(sim=True, environ=environ)
assert serve is not None
words = "keeps for going back"
# Removing this account would delete A's references.
refused(folder("b", VISUALIZER_STATE="~/a/refs.json"), words)
# A JSON store, or a tank, would write over them, or over their .bak.
refused(folder("c", STORAGE_BACKEND="json", BEAN_BAGS_STATE="~/a/refs.json.bak"), words)
refused(folder("d", WATER_TANK_STATE="~/a/shots.json"), words)
# This database's -shm would be A's JSON bags.
refused(folder("f"), words)
# Another SQLite dashboard may keep the same file: neither writes it.
_, _, _, other, _ = main.build_from_env(
    sim=True, environ=folder("e", REFERENCE_SHOTS_STATE="~/a/refs.json")
)
assert other is not None and other is not serve
with open(expand_state_path("~/a/refs.json")) as handle:
    assert handle.read() == kept
for name in "bcdf":
    assert not os.path.exists(expand_state_path(f"~/{name}/sim_baristaos.db")), name
print("kept-ok")
"""
        )
        result = self._run(script, backend=None)
        self.assertIn("kept-ok", result.stdout, result.stderr)

    def test_a_sqlite_dashboard_keeps_no_file_an_open_one_writes(self):
        script = (
            _NO_SENSORS
            + _FOLDERS
            + """
_, _, _, serve, _ = main.build_from_env(
    sim=True, environ=folder("b", STORAGE_BACKEND="json")
)
assert serve is not None
words = "state or Visualizer file of an open dashboard"
refused(folder("a", REFERENCE_SHOTS_STATE="~/b/visualizer.json"), words)
refused(folder("c", BEAN_BAGS_STATE="~/b/refs.json"), words)
for name in "ac":
    assert not os.path.exists(expand_state_path(f"~/{name}/sim_baristaos.db")), name
print("writers-ok")
"""
        )
        result = self._run(script, backend=None)
        self.assertIn("writers-ok", result.stdout, result.stderr)

    def test_a_failed_headless_start_closes_what_it_opened(self):
        script = """
import main
from baristaos import storage
from baristaos.sqlite_store import StorageError

opened = []
tanks = []
sensors = []
stopped = []
open_history = storage.open_shot_history
build = main.build_from_env

def spy_build(*args, **kwargs):
    built = build(*args, **kwargs)
    devices, digital = built[0], built[1]
    for sensor in (*devices, *digital):
        stop = getattr(sensor, "stop", None)
        if stop is None:
            continue
        sensors.append(sensor)

        def spy_stop(stop=stop, sensor=sensor):
            stopped.append(sensor)
            stop()

        sensor.stop = spy_stop
    return built

def spy(*args, **kwargs):
    history = open_history(*args, **kwargs)
    opened.append(history)
    return history

class Tank(main.WaterTank):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tanks.append(self)

def unreadable_bags(history, beans_path):
    raise StorageError("Could not read the bean bags")

storage.open_shot_history = spy
main.WaterTank = Tank
storage.saved_bag_source = unreadable_bags
main.build_from_env = spy_build
try:
    main.main(["--sim"])
except StorageError:
    pass
else:
    raise AssertionError("the start did not fail")
assert len(opened) == 1, opened
assert opened[0].closed and opened[0].database.closed
assert len(tanks) == 1 and tanks[0].closed
# The sampler threads already ran: they are stopped too.
assert sensors and stopped == sensors[::-1], (sensors, stopped)
print("cleanup-ok")
"""
        result = self._run(script, backend=None, WEB_ENABLE="false")
        self.assertIn("cleanup-ok", result.stdout)

    def test_a_write_that_outlives_the_shutdown_keeps_the_database_claimed(self):
        script = """
import os
import threading
import time
from contextlib import contextmanager

import main
from baristaos.shot_history import ShotHistory

first = main.build_web_server(sim=True)
history = first.shot_history
database = history.database
real = database.transaction
entered = threading.Event()
release = threading.Event()

@contextmanager
def stuck():
    with real() as connection:
        entered.set()
        release.wait(10.0)
        yield connection

database.transaction = stuck
history.flush = lambda timeout=5.0: ShotHistory.flush(history, 0.2)
history.open()
history.sample(0.0, 9.0, 1.0, 2.0)
history.commit(25.0, 36.0, wait=False)
assert entered.wait(5.0)
# The app's shutdown: the close times out with the writer mid-transaction.
try:
    history.close()
except TimeoutError:
    pass
else:
    raise AssertionError("the close did not time out")
first.tank.close()
first.maintenance.close()
assert not database.closed
for web in ("true", "false"):
    os.environ["WEB_ENABLE"] = web
    try:
        main.build_from_env(sim=True)
    except ValueError as error:
        assert "database" in str(error), error
    else:
        raise AssertionError("a store opened the database still being written")
os.environ["WEB_ENABLE"] = "true"
# The writer closes the database once it stops. Hold that close midway.
connection = database._writer
closing = threading.Event()
finish = threading.Event()

class SlowClose:
    def __getattr__(self, name):
        return getattr(connection, name)

    def close(self):
        closing.set()
        finish.wait(10.0)
        connection.close()

database._writer = SlowClose()
release.set()
assert closing.wait(10.0)
try:
    main.build_web_server(sim=True)
except ValueError as error:
    assert "database" in str(error), error
else:
    raise AssertionError("a rebuild opened the database while it was closing")
finish.set()
deadline = time.monotonic() + 10.0
while not database.closed and time.monotonic() < deadline:
    time.sleep(0.02)
assert database.closed
second = main.build_web_server(sim=True)
assert second is not first
assert second.shot_history.list_payload()["count"] == 1
second.shot_history.close()
second.tank.close()
print("claim-ok")
"""
        result = self._run(script, backend=None)
        self.assertIn("claim-ok", result.stdout)


class TestReferencePath(unittest.TestCase):
    def test_sim_has_its_own_file_and_the_variable_overrides_both(self):
        import main

        env = {k: v for k, v in os.environ.items() if k != "REFERENCE_SHOTS_STATE"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                main._reference_path(False), "~/.baristaos/reference_shots.json"
            )
            self.assertEqual(
                main._reference_path(True), "~/.baristaos/sim_reference_shots.json"
            )
        with mock.patch.dict(os.environ, {"REFERENCE_SHOTS_STATE": "/srv/refs.json"}):
            self.assertEqual(main._reference_path(True), "/srv/refs.json")
            self.assertEqual(main._reference_path(False), "/srv/refs.json")


class TestBeansPath(unittest.TestCase):
    def test_sim_has_its_own_file_and_the_variable_overrides_both(self):
        import main

        env = {k: v for k, v in os.environ.items() if k != "BEAN_BAGS_STATE"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(main._beans_path(False), "~/.baristaos/beans.json")
            self.assertEqual(main._beans_path(True), "~/.baristaos/sim_beans.json")
        with mock.patch.dict(os.environ, {"BEAN_BAGS_STATE": "/srv/beans.json"}):
            self.assertEqual(main._beans_path(True), "/srv/beans.json")
            self.assertEqual(main._beans_path(False), "/srv/beans.json")


class TestDatabasePath(unittest.TestCase):
    def test_beside_the_shot_history_and_sim_has_its_own(self):
        import main
        from baristaos.state_home import expand_state_path

        env = {k: v for k, v in os.environ.items() if k != "SHOT_HISTORY_STATE"}
        with mock.patch.dict(os.environ, env, clear=True):
            folder = os.path.dirname(expand_state_path("~/.baristaos/x.json"))
            self.assertEqual(
                main._database_path(False), os.path.join(folder, "baristaos.db")
            )
            self.assertEqual(
                main._database_path(True), os.path.join(folder, "sim_baristaos.db")
            )
        with mock.patch.dict(os.environ, {"SHOT_HISTORY_STATE": "/srv/bar/shots.json"}):
            self.assertEqual(main._database_path(False), "/srv/bar/baristaos.db")
            self.assertEqual(main._database_path(True), "/srv/bar/sim_baristaos.db")
        home = os.path.expanduser("~")
        with mock.patch.dict(os.environ, {"SHOT_HISTORY_STATE": "~/elsewhere/s.json"}):
            self.assertEqual(
                main._database_path(False),
                os.path.join(home, "elsewhere", "baristaos.db"),
            )

    def test_its_names_are_the_file_its_wal_and_its_shm(self):
        import main

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = os.path.realpath(scratch.name)
        path = os.path.join(folder, "baristaos.db")
        self.assertEqual(
            main._database_names(path),
            frozenset({path, path + "-wal", path + "-shm"}),
        )
        self.assertEqual(main._database_names(None), frozenset())

    def test_a_linked_database_counts_the_wal_and_shm_beside_its_target(self):
        import main

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = os.path.realpath(scratch.name)
        os.mkdir(os.path.join(folder, "elsewhere"))
        target = os.path.join(folder, "elsewhere", "real.db")
        link = os.path.join(folder, "baristaos.db")
        os.symlink(target, link)
        names = main._database_names(link)
        for name in (target, target + "-wal", target + "-shm"):
            self.assertIn(name, names)
        for name in (link + "-wal", link + "-shm"):
            self.assertIn(name, names)

    def test_an_open_database_keeps_the_file_its_link_led_to(self):
        import types

        import main
        from baristaos.sqlite_store import Database, SqliteShotHistory

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = os.path.realpath(scratch.name)
        first = os.path.join(folder, "a.db")
        second = os.path.join(folder, "b.db")
        link = os.path.join(folder, "baristaos.db")
        os.symlink(first, link)
        history = SqliteShotHistory(Database(link))
        self.addCleanup(history.close)
        server = types.SimpleNamespace(shot_history=history)
        # The link moves; the open connections stay on a.db.
        os.remove(link)
        os.symlink(second, link)
        names = main._server_database_names(server)
        for name in (first, first + "-wal", first + "-shm"):
            self.assertIn(name, names)
        for name in (second, second + "-wal", link + "-wal"):
            self.assertIn(name, names)


class TestVisualizerPath(unittest.TestCase):
    def test_sim_has_its_own_file_and_the_variable_overrides_both(self):
        import main

        env = {k: v for k, v in os.environ.items() if k != "VISUALIZER_STATE"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                main._visualizer_path(False), "~/.baristaos/visualizer.json"
            )
            self.assertEqual(
                main._visualizer_path(True), "~/.baristaos/sim_visualizer.json"
            )
        with mock.patch.dict(os.environ, {"VISUALIZER_STATE": "/srv/v.json"}):
            self.assertEqual(main._visualizer_path(True), "/srv/v.json")
            self.assertEqual(main._visualizer_path(False), "/srv/v.json")


class TestCalibrationClaims(unittest.TestCase):
    """Sensors built on their own check the open accounts too."""

    def setUp(self):
        import main

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        for name, value in (("_web_servers", {}), ("_calibration_names", set())):
            patcher = mock.patch.object(main, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        environ = mock.patch.dict(
            os.environ,
            {
                "FLOW_CALIBRATION_PATH": str(self.dir / "flow.json"),
                "PRESSURE_OFFSET_DIR": str(self.dir),
            },
        )
        environ.start()
        self.addCleanup(environ.stop)

    @staticmethod
    def _no_adc(pin, gain):
        raise OSError("no ADC here")

    def _open_dashboard(self, account):
        from types import SimpleNamespace

        import main

        server = SimpleNamespace(
            visualizer=SimpleNamespace(state_path=str(account)),
            mqtt=SimpleNamespace(state_path=None),
            scale=SimpleNamespace(state_path=None),
            tank=SimpleNamespace(closed=False),
            shot_history=SimpleNamespace(closed=False),
            maintenance=SimpleNamespace(released=True, state_path=None),
        )
        main._web_servers[("p", "t", str(account))] = server
        return server

    def test_an_open_account_file_stops_the_sensors_first(self):
        import main

        self._open_dashboard(self.dir / "pressure_boiler.json")
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "PRESSURE_OFFSET_DIR"):
                main.build_analog_devices(adc_type="ADS1115", adc_builder=self._no_adc)
        self.assertFalse((self.dir / "flow.json").exists())
        self.assertEqual(main._calibration_names, set())

    def test_a_closed_dashboard_no_longer_holds_its_file(self):
        import main

        server = self._open_dashboard(self.dir / "flow.json")
        server.tank.closed = True
        server.tank.writing = False
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main.build_analog_devices(adc_type="ADS1115", adc_builder=self._no_adc),
                [],
            )
        self.assertIn(os.path.realpath(self.dir / "flow.json"), main._calibration_names)
        # And the next dashboard cannot take it as its account.
        with self.assertRaisesRegex(ValueError, "calibration file"):
            main._check_visualizer_file(frozenset(), str(self.dir / "flow.json.bak"))


class TestStateNames(unittest.TestCase):
    def test_a_linked_calibration_stays_claimed_once_a_write_replaces_the_link(self):
        import main

        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        folder = Path(scratch.name)
        (folder / "target.json").write_text("{}")
        os.symlink(folder / "target.json", folder / "pressure_head.json")
        os.symlink(folder / "pressure_head.json", folder / "account-link.json")
        claimed = mock.patch.object(main, "_calibration_names", set())
        claimed.start()
        self.addCleanup(claimed.stop)
        with mock.patch.dict(
            os.environ,
            {
                "FLOW_CALIBRATION_PATH": str(folder / "flow.json"),
                "PRESSURE_OFFSET_DIR": str(folder),
            },
        ), mock.patch.object(main, "_web_servers", {}):
            with contextlib.redirect_stdout(io.StringIO()):
                main.build_analog_devices(
                    adc_type="ADS1115", adc_builder=TestCalibrationClaims._no_adc
                )
        # A learned offset is written over the entry: the link becomes a file.
        os.remove(folder / "pressure_head.json")
        (folder / "pressure_head.json").write_text('{"offset_voltage": 0.5}')
        for account in ("account-link.json", "pressure_head.json", "target.json"):
            with self.subTest(account=account):
                with self.assertRaisesRegex(ValueError, "calibration file"):
                    main._check_visualizer_file(frozenset(), str(folder / account))


class TestWebEnabled(unittest.TestCase):
    def test_empty_or_unset_means_on(self):
        import main

        for value in (None, ""):
            env = dict(os.environ)
            env.pop("WEB_ENABLE", None)
            if value is not None:
                env["WEB_ENABLE"] = value
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertTrue(main._web_enabled(), repr(value))
        with mock.patch.dict(os.environ, {"WEB_ENABLE": "false"}):
            self.assertFalse(main._web_enabled())


if __name__ == "__main__":
    unittest.main()
