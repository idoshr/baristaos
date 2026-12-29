import argparse
import os
import sys
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Dict, FrozenSet, Optional, Set, Tuple

from baristaos.alerts import alerts_from_env
from baristaos.analog_sensor.analog_sensor import MedianFilterADC
from baristaos.analog_sensor.pressure_analog_sensor import (
    PressureAnalogSensor,
    pressure_voltages_from_env,
)
from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.app import BaristaOS
from baristaos.bean_bags import DEFAULT_STATE_PATH as DEFAULT_BEANS_PATH
from baristaos.channeling_guard import thresholds_from_env as channeling_from_env
from baristaos.flow_calibration import ENV_PATH as FLOW_CALIBRATION_ENV
from baristaos.flow_calibration import FILENAME as FLOW_CALIBRATION_FILE
from baristaos.flow_calibration import calibration_path, load_pulses_per_liter
from baristaos.heat_soak import minutes_from_env as heat_soak_from_env
from baristaos.json_export import ExportError
from baristaos.json_export import default_folder as default_export_folder
from baristaos.json_export import export_json
from baristaos.machine_profile import DEFAULT_STATE_PATH as DEFAULT_MACHINE_PROFILE_PATH
from baristaos.machine_profile import MachineProfileStore
from baristaos.machine_thresholds import build_classifier
from baristaos.machine_thresholds import thresholds_from_env as machine_from_env
from baristaos.machine_thresholds import thresholds_of
from baristaos.maintenance import Maintenance, limits_from_env, maintenance_path
from baristaos.mqtt import DEFAULT_STATE_PATH as DEFAULT_MQTT_PATH
from baristaos.mqtt import MqttPublisher, MqttSettings
from baristaos.reference_shots import DEFAULT_STATE_PATH as DEFAULT_REFERENCE_PATH
from baristaos.scale import DEFAULT_STATE_PATH as DEFAULT_SCALE_PATH
from baristaos.scale import ScaleService, ScaleSettings
from baristaos.shot_history import DEFAULT_STATE_PATH as DEFAULT_SHOT_HISTORY_PATH
from baristaos.shot_history import ShotHistory
from baristaos.shot_targets import targets_from_env
from baristaos.sqlite_store import SqliteShotHistory, database_names
from baristaos.state_home import expand_state_path
from baristaos.storage import (
    JSON,
    SQLITE,
    database_path,
    open_headless_log,
    open_stores,
    storage_backend,
)
from baristaos.utils import strtobool
from baristaos.visualizer import DEFAULT_STATE_PATH as DEFAULT_VISUALIZER_PATH
from baristaos.visualizer import VisualizerSettings
from baristaos.water_tank import DEFAULT_STATE_PATH, WaterTank
from baristaos.web.status_server import StatusServer

if TYPE_CHECKING:
    from baristaos.home_assistant import Client


def build_home_assistant_client(environ=None):
    """Build the HA client, or return None when Home Assistant is disabled.

    The client module is imported only when publishing is enabled, and the
    connect/read timeout is always passed through so a black-holed host
    cannot block the process that constructed the client.
    """
    env = os.environ if environ is None else environ
    if not strtobool(env.get("HA_ENABLE") or False):
        return None
    url = env.get("HA_URL")
    token = env.get("HA_TOKEN")
    if not url or not token:
        raise ValueError("HA_URL and HA_TOKEN are required")
    verify = strtobool(env.get("HA_VERIFY_SSL") or True)
    from baristaos.home_assistant import DEFAULT_TIMEOUT, Client

    print("Connecting to Home Assistant")
    return Client(f"{url}/api", token, verify_ssl=verify, timeout=DEFAULT_TIMEOUT)


# Set by ``main()`` once the HA client is built. Nothing is built at import:
# a missing HA_URL/HA_TOKEN must not break ``--replay`` or ``import main``.
client_ha: Optional["Client"] = None


# NB ssd1306 devices are monochromatic; a pixel is enabled with
#    white and disabled with black.
# NB the ssd1306 class has no way of knowing the display resolution/size.
def _sim_requested(adc_type=None):
    if adc_type is not None and str(adc_type).upper() == "SIM":
        return True
    return os.environ.get("ADC_TYPE", "").upper() == "SIM"


def build_display(enabled=None, factory=None, sim=None):
    """Open the OLED, or a fake framebuffer when running the simulator."""
    if sim is None:
        sim = _sim_requested()
    if enabled is None:
        # The simulator has no panel, but the draw path still runs.
        default = "true" if sim else "false"
        enabled = strtobool(os.environ.get("DISPLAY_ENABLE") or default)
    if not enabled:
        return None
    if sim and factory is None:
        from baristaos.sim.sensors import SimOLED

        return SimOLED()
    if factory is None:

        def factory():
            from luma.core.interface.serial import i2c
            from luma.oled.device import sh1106

            return sh1106(i2c(port=1, address=0x3C), width=128, height=64, rotate=0)

    try:
        return factory()
    except Exception as error:
        print(f"WARNING: display disabled: {error}")
        return None


def _profile_capacity(store):
    profile = store.active()
    if profile is None:
        return None
    return profile.tank_capacity_ml


# The simulator keeps its own files so it never touches the Pi's.
_SIM_STATE_PATHS = (
    "~/.baristaos/sim_machine_profile.json",
    "~/.baristaos/sim_water_tank.json",
    "~/.baristaos/sim_shot_history.json",
)


def _state_paths(sim):
    """Return the (profile, tank, shot history) state files, sim or real."""
    if sim:
        profile, tank, shots = _SIM_STATE_PATHS
    else:
        profile = DEFAULT_MACHINE_PROFILE_PATH
        tank = DEFAULT_STATE_PATH
        shots = DEFAULT_SHOT_HISTORY_PATH
    return (
        os.environ.get("MACHINE_PROFILE_STATE", profile),
        os.environ.get("WATER_TANK_STATE", tank),
        os.environ.get("SHOT_HISTORY_STATE", shots),
    )


def _reference_path(sim):
    """The reference shots file. Only the dashboard writes it.

    With the dashboard off it is only read, after a failed history load,
    for the shot ids it names (see ``storage.open_headless_log``).
    """
    default = "~/.baristaos/sim_reference_shots.json" if sim else DEFAULT_REFERENCE_PATH
    return os.environ.get("REFERENCE_SHOTS_STATE", default)


def _beans_path(sim):
    """The bean bags file. Only the dashboard writes it.

    With the dashboard off it is still opened for the active bag (see
    ``storage.open_headless_log``), once ``_check_saved_bag_file`` passed.
    """
    default = "~/.baristaos/sim_beans.json" if sim else DEFAULT_BEANS_PATH
    return os.environ.get("BEAN_BAGS_STATE", default)


def _visualizer_path(sim):
    """The Visualizer account file. Only the dashboard reads it."""
    default = "~/.baristaos/sim_visualizer.json" if sim else DEFAULT_VISUALIZER_PATH
    return os.environ.get("VISUALIZER_STATE", default)


def _mqtt_path(sim):
    """The MQTT settings file. Read with the dashboard on or off."""
    default = "~/.baristaos/sim_mqtt.json" if sim else DEFAULT_MQTT_PATH
    return os.environ.get("MQTT_STATE", default)


def _scale_path(sim):
    """The Bluetooth scale's settings. Read with the dashboard on or off."""
    default = "~/.baristaos/sim_scale.json" if sim else DEFAULT_SCALE_PATH
    return os.environ.get("SCALE_STATE", default)


# The files the dashboard deletes when asked to forget what they hold: the
# server attribute, the setting that names the file, and what an error
# calls it. None of them may be a store's file.
_SETTINGS_FILES = (
    ("visualizer", "VISUALIZER_STATE", "Visualizer file"),
    ("mqtt", "MQTT_STATE", "MQTT settings file"),
    ("scale", "SCALE_STATE", "scale settings file"),
)


def _server_settings_names(server: StatusServer) -> Dict[str, FrozenSet[str]]:
    """What an error calls each settings file of a dashboard -> its names."""
    return {
        label: _state_names(getattr(server, attribute).state_path)
        for attribute, _, label in _SETTINGS_FILES
    }


def _database_path(sim) -> str:
    """The SQLite database: in the shot history file's folder."""
    return database_path(_state_paths(sim)[2], sim)


def _database_names(path: Optional[str]) -> FrozenSet[str]:
    """Every name the database on ``path`` uses: the file, ``-wal`` and ``-shm``.

    Resolved the way ``_state_names`` resolves a store's file. When the
    database is a link, SQLite keeps ``-wal`` and ``-shm`` beside the file
    it leads to, so those names count as well as the ones beside the link.
    """
    names = set()
    if path:
        expanded = expand_state_path(path)
        for base in {expanded, os.path.realpath(expanded)}:
            for name in database_names(base):
                names.add(os.path.realpath(name))
                folder, entry = os.path.split(name)
                names.add(os.path.join(os.path.realpath(folder), entry))
    return frozenset(names)


def _server_database_names(server: StatusServer) -> FrozenSet[str]:
    """The names an open dashboard's database uses. None on the JSON backend.

    The configured name, and the file it led to when the database opened:
    a link moved since then does not move the open connections, nor the
    ``-wal`` and ``-shm`` beside that file.
    """
    history = server.shot_history
    if isinstance(history, SqliteShotHistory):
        return _database_names(history.state_path) | _database_names(
            history.database.real_path
        )
    return frozenset()


def _calibration_claims() -> FrozenSet[str]:
    """The calibration files this build's sensors and earlier ones write."""
    paths = (path for _, path in _calibration_files())
    return _state_names(*paths) | frozenset(_calibration_names)


def _check_database_file(own: FrozenSet[str], path: str) -> None:
    """Refuse a database that is a state file, here or in an open dashboard.

    ``own`` is every name this machine's profile, tank and calibration
    write. The database is in the shot history's folder, so one of those
    files there named like it, or like its ``-wal`` or ``-shm``, would be
    written over. Another open dashboard's database or files are refused
    the same way: one writer per file.
    """
    names = _database_names(path)
    if names & own:
        raise ValueError(
            f"The database {_state_file(path)} (SHOT_HISTORY_STATE's folder) is "
            "also a profile, tank or calibration file of this machine, counting "
            "its -wal and -shm and each file's .bak"
        )
    for other in _web_servers.values():
        if _web_server_is_released(other):
            # Shut down, its database closed too.
            continue
        if names & _server_names(other):
            raise ValueError(
                f"The database {_state_file(path)} is already open by a dashboard "
                "on other state files"
            )
        if names & _server_kept_names(other):
            raise ValueError(
                f"The database {_state_file(path)} is a JSON file an open "
                "dashboard keeps for going back to JSON, counting its -wal and "
                "-shm and each file's .bak"
            )
        # That dashboard deletes one when its settings are removed.
        for label, theirs in _server_settings_names(other).items():
            if names & theirs:
                raise ValueError(
                    f"The database {_state_file(path)} is the {label} of an "
                    "open dashboard, counting its -wal and -shm and each "
                    "file's .bak"
                )
    _check_open_databases(own)


def _check_json_files(own: FrozenSet[str], path: str, json_files) -> None:
    """Keep the JSON files the SQLite backend leaves for going back.

    ``json_files`` holds each JSON store's setting and path. None of them,
    or its ``.bak``, may be the database at ``path`` or its ``-wal`` or
    ``-shm``, or a profile, tank or calibration file (``own``): a write to
    one would replace the shots, references or bags kept there, and opening
    the database could take one as its WAL. Nor may one be a file an open
    dashboard writes, or its Visualizer, MQTT or scale settings file, which it
    can delete. Once this dashboard is open, ``_server_kept_names`` keeps them
    from later ones.
    """
    database = _database_names(path)
    # What an open dashboard writes, or can delete.
    taken: Set[str] = set()
    settings_files: Dict[str, Set[str]] = {
        "MQTT settings file": set(),
        "scale settings file": set(),
    }
    for other in _web_servers.values():
        if not _web_server_is_released(other):
            taken |= _server_names(other) | _state_names(other.visualizer.state_path)
            theirs = _server_settings_names(other)
            for label, files in settings_files.items():
                files |= theirs[label]
    for setting, json_path in json_files:
        names = _state_names(json_path)
        for label, files in settings_files.items():
            if not names & files:
                continue
            raise ValueError(
                f"{setting} {_state_file(json_path)} is the {label} "
                "of an open dashboard, counting each file's .bak: it is kept as "
                "it is for going back to JSON"
            )
        if names & taken:
            raise ValueError(
                f"{setting} {_state_file(json_path)} is a state or Visualizer "
                "file of an open dashboard, counting each file's .bak: it is "
                "kept as it is for going back to JSON"
            )
        if names & database:
            raise ValueError(
                f"{setting} {_state_file(json_path)} is the database "
                f"{_state_file(path)} or its -wal or -shm, counting each file's "
                ".bak: it is kept as it is for going back to JSON"
            )
        if names & own:
            raise ValueError(
                f"{setting} {_state_file(json_path)} is also a profile, tank or "
                "calibration file of this machine, counting each file's .bak: "
                "it is kept as it is for going back to JSON"
            )


def _check_open_databases(own: FrozenSet[str]) -> None:
    """Refuse a state file that is an open dashboard's database, or a JSON
    file an open SQLite dashboard keeps for going back.

    ``own`` is every name this machine's stores write. The ``-wal`` and
    ``-shm`` beside a database count too, and each kept file's ``.bak``.
    """
    for other in _web_servers.values():
        if _web_server_is_released(other):
            continue
        if own & _server_database_names(other):
            raise ValueError(
                f"A state file of this machine is the database "
                f"{_state_file(other.shot_history.state_path)} of an open "
                "dashboard, counting its -wal and -shm"
            )
        if own & _server_kept_names(other):
            raise ValueError(
                "A state file of this machine is a JSON file an open dashboard "
                "keeps for going back to JSON, counting each file's .bak"
            )


def _check_dashboard_off_files(sim) -> None:
    """Check the files a machine without the dashboard opens, before any opens.

    Also refuses a bad ``STORAGE_BACKEND``.
    """
    profile_path, tank_path, shot_path = _state_paths(sim)
    _check_maintenance_file(sim)
    if storage_backend() == SQLITE:
        own = _machine_names(profile_path, tank_path) | _calibration_claims()
        _check_json_files(own, _database_path(sim), _json_files(sim))
        _check_database_file(own, _database_path(sim))
    else:
        _check_off_the_database(
            _database_path(sim),
            (
                ("MACHINE_PROFILE_STATE", profile_path),
                ("WATER_TANK_STATE", tank_path),
                ("WATER_TANK_STATE", maintenance_path(tank_path)),
                *_json_files(sim),
                ("MQTT_STATE", _mqtt_path(sim)),
                ("SCALE_STATE", _scale_path(sim)),
                *_calibration_files(),
            ),
        )
        _check_saved_bag_file(sim)
        _check_open_databases(
            _machine_names(profile_path, tank_path)
            | _state_names(shot_path, _beans_path(sim))
        )
    # The MQTT settings and the scale are used without the dashboard too.
    own = (
        _machine_names(profile_path, tank_path)
        | _state_names(
            *(path for _, path in _json_files(sim)),
            *(path for _, path in _calibration_files()),
        )
        | _database_names(_database_path(sim))
    )
    _check_settings_file(own, _mqtt_path(sim), "mqtt")
    _check_settings_file(own, _scale_path(sim), "scale")
    _check_settings_files_differ(
        _mqtt_path(sim), _scale_path(sim), _visualizer_path(sim)
    )


def _json_files(sim) -> Tuple[Tuple[str, str], ...]:
    """The JSON stores' settings and paths, kept for going back from SQLite."""
    return (
        ("SHOT_HISTORY_STATE", _state_paths(sim)[2]),
        ("REFERENCE_SHOTS_STATE", _reference_path(sim)),
        ("BEAN_BAGS_STATE", _beans_path(sim)),
    )


def _check_off_the_database(path: str, files) -> None:
    """On the JSON backend, keep every state file off the SQLite database.

    ``path`` is the database the SQLite backend uses: ``baristaos.db``, or
    ``sim_baristaos.db`` in the simulator, in the shot history's folder.
    ``files`` holds each setting and the file it names. None of them, or
    its ``.bak``, may be that database or its ``-wal`` or ``-shm``: SQLite
    is the default, and a JSON write there would replace the shots kept in
    it, or leave SQLite a file it refuses to open. Nothing is opened here,
    and the database is not created.
    """
    database = _database_names(path)
    for setting, file_path in files:
        if _state_names(file_path) & database:
            raise ValueError(
                f"{setting} {_state_file(file_path)} is the database "
                f"{_state_file(path)} or its -wal or -shm, counting each "
                "file's .bak: it is kept for STORAGE_BACKEND=sqlite"
            )


def _check_maintenance_file(sim) -> None:
    """Refuse a state or calibration file that is the maintenance file.

    The counters' file has no setting of its own: it is named after the
    tank's. Checked with either backend, before anything is opened, and
    against open dashboards both ways. Two dashboards on one tank file share
    this file's name as they share the tank's.
    """
    profile_path, tank_path, _ = _state_paths(sim)
    path = maintenance_path(tank_path)
    names = _state_names(path)
    files = (
        ("MACHINE_PROFILE_STATE", profile_path),
        # Only a link can make the tank's own file the one named after it.
        ("WATER_TANK_STATE", tank_path),
        *_json_files(sim),
        *_calibration_files(),
    )
    for setting, other in files:
        if names & _state_names(other):
            raise ValueError(
                f"{setting} {_state_file(other)} is also the maintenance file "
                f"kept beside WATER_TANK_STATE, {_state_file(path)}, counting "
                "each file's .bak"
            )
    if names & _calibration_names:
        raise ValueError(
            f"The maintenance file kept beside WATER_TANK_STATE, "
            f"{_state_file(path)}, is a calibration file of sensors built in "
            "this process, counting each file's .bak"
        )
    for server in _web_servers.values():
        if _web_server_is_released(server):
            continue
        if names & _server_store_names(server):
            raise ValueError(
                f"The maintenance file kept beside WATER_TANK_STATE, "
                f"{_state_file(path)}, is already open by a dashboard on other "
                "state files, counting each file's .bak"
            )
        theirs = _state_names(server.maintenance.state_path)
        for setting, other in files:
            if theirs & _state_names(other):
                raise ValueError(
                    f"{setting} {_state_file(other)} is the maintenance file of "
                    "an open dashboard, counting each file's .bak"
                )


def _check_saved_bag_file(sim) -> None:
    """With the dashboard off, refuse a bean bags file another store writes.

    ``storage.open_headless_log`` still opens that file, and loading a file
    it cannot read moves it aside, so it must not be the profile, the tank,
    the shot log or the reference shots file, or a ``.bak`` of one. The same
    rule the dashboard applies. Checked before anything is opened.
    """
    path = _beans_path(sim)
    if _state_names(path) & _state_names(*_state_paths(sim), _reference_path(sim)):
        raise ValueError(
            f"BEAN_BAGS_STATE {_state_file(path)} is also a state file "
            "of this machine, counting each file's .bak"
        )


def _shot_history_max(backend: str = JSON) -> int:
    """The JSON log's cap. SQLite keeps every shot: the setting is not read,
    and the log gets the default, which it does not use."""
    if backend != JSON:
        return ShotHistory.MAX_SHOTS
    return int(os.environ.get("SHOT_HISTORY_MAX", ShotHistory.MAX_SHOTS))


_web_servers: Dict[Tuple[str, ...], StatusServer] = {}
# The attribute on an open SQLite dashboard that holds the JSON files it
# keeps for going back, each with its .bak. While it is open, no other
# store, database or Visualizer file may be one of them. Two SQLite
# dashboards may keep the same ones: neither writes them.
_KEPT_JSON = "_kept_json_names"


def _server_kept_names(server: StatusServer) -> FrozenSet[str]:
    """The JSON files an open SQLite dashboard keeps, or none."""
    return getattr(server, _KEPT_JSON, frozenset())


def build_web_server(sim=False):
    """Build the mobile status dashboard on the sim's or the Pi's state files.

    Called from ``build_from_env`` once ``--sim`` is known, so a simulator
    run never opens the real profile, tank or shot history. A process gets
    one open server per set of state files: a second call returns the first,
    so two tank or shot-history writers never share a file. A second call
    with a different STORAGE_BACKEND, WEB_HOST, WEB_PORT, SHOT_HISTORY_MAX
    (read with JSON only), REFERENCE_SHOTS_STATE, BEAN_BAGS_STATE,
    VISUALIZER_STATE, MQTT_STATE, SCALE_STATE, CHANNELING_* or THRESHOLD_*,
    HEAT_SOAK_MINUTES, SHOT_TIME_LOW_S, SHOT_TIME_HIGH_S, SHOT_TARGET_ML,
    HEAD_TARGET_LOW_BAR, HEAD_TARGET_HIGH_BAR, DEFAULT_DOSE_G,
    BACKFLUSH_AFTER_* or DESCALE_AFTER_* raises ``ValueError`` rather than
    quietly returning a server without them. So does a reference, bean bags
    or Visualizer file that shares a name with a state file, this
    server's or another open one's, counting the ``.bak`` each store keeps
    beside its file: a write to one would replace the other. With SQLite,
    the database and its ``-wal`` and ``-shm`` count as state files, and so
    do the profile, tank and calibration files that must not be them. The
    reference and bean bags files are not opened, but the Visualizer file
    may not be one of the JSON files either: they are the way back. While
    it is open, a later dashboard's stores, database or Visualizer file may
    not be one of them, and they may not be a file an open dashboard writes
    or its Visualizer file. With JSON, no store, Visualizer or calibration
    file may be the database SQLite would use, or its ``-wal`` or ``-shm``.
    A Visualizer file is not a calibration file of
    this build or an earlier one either. Two dashboards may share a Visualizer file: it is read on
    each use, never cached. The MQTT and scale settings files follow every
    rule the Visualizer file does, and no two of the three are one file. Two
    dashboards on one scale settings file share one ``ScaleService``: it
    caches the settings, and a scale talks to one connection at a time.
    Once that server's stores are closed (the app shut down), a call builds a
    new one. With SQLite that waits until its database is closed too: a
    write that outlived the shutdown closes it when it ends, and until then
    the old server keeps every claim and a call for its files raises
    ``ValueError``.
    """
    # Parse settings before anything opens a file or starts a writer.
    backend = storage_backend()
    host = os.environ.get("WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("WEB_PORT", 8080))
    max_shots = _shot_history_max(backend)
    channeling = channeling_from_env()
    thresholds = machine_from_env()
    heat_soak_minutes = heat_soak_from_env()
    shot_targets = targets_from_env()
    limits = limits_from_env()
    profile_path, tank_path, shot_path = _state_paths(sim)
    reference_path = _reference_path(sim)
    beans_path = _beans_path(sim)
    db_path = _database_path(sim) if backend == SQLITE else None
    if db_path is not None:
        # The references and bags are in the database.
        reference_file = beans_file = _state_file(db_path)
    else:
        reference_file = _state_file(reference_path)
        beans_file = _state_file(beans_path)
    visualizer_path = _visualizer_path(sim)
    visualizer_file = _state_file(visualizer_path)
    mqtt_path = _mqtt_path(sim)
    mqtt_file = _state_file(mqtt_path)
    scale_path = _scale_path(sim)
    scale_file = _state_file(scale_path)
    if db_path is None:
        # No store, Visualizer or calibration file is where SQLite keeps
        # the database: switching back to it would open that file. Checked
        # before an open dashboard is handed back, since the calibration
        # files are not part of what it is reused for.
        _check_off_the_database(
            _database_path(sim),
            (
                ("MACHINE_PROFILE_STATE", profile_path),
                ("WATER_TANK_STATE", tank_path),
                ("WATER_TANK_STATE", maintenance_path(tank_path)),
                *_json_files(sim),
                ("VISUALIZER_STATE", visualizer_path),
                ("MQTT_STATE", mqtt_path),
                ("SCALE_STATE", scale_path),
                *_calibration_files(),
            ),
        )
    key = tuple(
        os.path.abspath(os.path.expanduser(path))
        for path in (profile_path, tank_path, shot_path)
    )
    for held_key, held_server in list(_web_servers.items()):
        if _web_server_is_released(held_server):
            del _web_servers[held_key]
    cached = _web_servers.get(key)
    if cached is not None and _web_server_is_closed(cached):
        raise ValueError(
            "the dashboard on these state files shut down, but a write that "
            f"outlived it still has {_held_file(cached)} open"
        )
    if cached is not None:
        # The shot log caches each shot's channeling flag, so other
        # thresholds need their own log, not new values on this one.
        wanted = (
            backend,
            host,
            port,
            max_shots,
            reference_file,
            beans_file,
            visualizer_file,
            mqtt_file,
            scale_file,
            channeling,
            thresholds,
            heat_soak_minutes,
            shot_targets,
            limits,
        )
        held = (
            _server_backend(cached),
            cached.host,
            cached.port,
            _server_max_shots(cached),
            _state_file(cached.references.state_path),
            _state_file(cached.beans.state_path),
            _state_file(cached.visualizer.state_path),
            _state_file(cached.mqtt.state_path),
            _state_file(cached.scale.state_path),
            cached.shot_history.channeling,
            thresholds_of(cached.classifier),
            cached.heat_soak_minutes,
            cached.shot_targets,
            cached.maintenance.limits,
        )
        if wanted != held:
            raise ValueError(
                "a dashboard on these state files is already open with "
                "STORAGE_BACKEND, WEB_HOST, WEB_PORT, SHOT_HISTORY_MAX, "
                "REFERENCE_SHOTS_STATE, BEAN_BAGS_STATE, VISUALIZER_STATE, "
                "MQTT_STATE, SCALE_STATE, CHANNELING_*, THRESHOLD_*, "
                "HEAT_SOAK_MINUTES, "
                "SHOT_TIME_LOW_S / SHOT_TIME_HIGH_S / SHOT_TARGET_ML / "
                "HEAD_TARGET_LOW_BAR / HEAD_TARGET_HIGH_BAR / DEFAULT_DOSE_G, "
                f"BACKFLUSH_AFTER_*, DESCALE_AFTER_* = {held}, not {wanted}"
            )
        return cached
    _check_maintenance_file(sim)
    if db_path is not None:
        # The shot log, references and bags are one database. No profile,
        # tank or calibration file here, or in another open dashboard, may
        # be it, and none of them or the database may be a JSON file.
        machine = _machine_names(profile_path, tank_path) | _calibration_claims()
        _check_json_files(machine, db_path, _json_files(sim))
        _check_database_file(machine, db_path)
        # The JSON files stay reserved: they are the way back.
        own = (
            _machine_names(profile_path, tank_path)
            | _state_names(shot_path, reference_path, beans_path)
            | _database_names(db_path)
        )
    else:
        # One writer per file: no name the reference or bean bags store
        # writes is a name another store writes, here or in another open
        # dashboard.
        _check_dashboard_files(
            _machine_names(profile_path, tank_path) | _state_names(shot_path),
            (
                ("REFERENCE_SHOTS_STATE", reference_path),
                ("BEAN_BAGS_STATE", beans_path),
            ),
        )
        own = _machine_names(profile_path, tank_path) | _state_names(
            shot_path, reference_path, beans_path
        )
        _check_open_databases(own)
    # The dashboard can delete the Visualizer, MQTT and scale settings files,
    # so none is ever a store's file or a calibration file, nor another one.
    own |= _state_names(*(path for _, path in _calibration_files()))
    _check_visualizer_file(own, visualizer_path)
    _check_settings_file(own, mqtt_path, "mqtt")
    _check_settings_file(own, scale_path, "scale")
    _check_settings_files_differ(mqtt_path, scale_path, visualizer_path)
    profiles = MachineProfileStore(
        state_path=profile_path,
        read_env=True,
        environ=os.environ,
        tank_state_path=tank_path,
    )
    # Stop the writers already started if a later step raises.
    with ExitStack() as cleanup:
        stores = open_stores(
            backend,
            shot_path,
            reference_path,
            beans_path,
            sim,
            max_shots=max_shots,
            channeling=channeling,
        )
        cleanup.callback(stores.close)
        tank = WaterTank(
            capacity_ml=_profile_capacity(profiles),
            state_path=tank_path,
        )
        cleanup.callback(tank.close)
        maintenance = Maintenance(maintenance_path(tank_path), limits)
        cleanup.callback(maintenance.close)
        server = StatusServer(
            host=host,
            port=port,
            tank=tank,
            profiles=profiles,
            stores=stores,
            classifier=build_classifier(thresholds, stores.shot_history),
            visualizer=VisualizerSettings(state_path=visualizer_path),
            mqtt=MqttSettings(state_path=mqtt_path),
            scale=_scale_service(scale_path),
            heat_soak_minutes=heat_soak_minutes,
            shot_targets=shot_targets,
            maintenance=maintenance,
        )
        cleanup.pop_all()
    _web_servers[key] = server
    if db_path is not None:
        setattr(server, _KEPT_JSON, _state_names(shot_path, reference_path, beans_path))
    return server


# The dashboard's own stores beside the profile, tank and shot log: the
# server attribute that holds each, and what an error calls its file.
_DASHBOARD_STORES = (
    ("references", "reference file"),
    ("beans", "bean bags file"),
)


def _check_dashboard_files(own: FrozenSet[str], stores) -> None:
    """Refuse a reference or bean bags file that another store also writes.

    ``own`` is every name this dashboard's profile, tank and shot log write.
    ``stores`` pairs each setting's name with its path, in the order of
    ``_DASHBOARD_STORES``. Checked against this dashboard first, then each
    open one, the reference file before the bean bags file.
    """
    claimed = set(own)
    for variable, path in stores:
        names = _state_names(path)
        if names & claimed:
            raise ValueError(
                f"{variable} {_state_file(path)} is also a state file "
                "of this dashboard, counting each file's .bak"
            )
        claimed |= names
    for other in _web_servers.values():
        theirs = {
            attribute: getattr(other, attribute).state_path
            for attribute, _ in _DASHBOARD_STORES
        }
        taken = _server_names(other)
        for (variable, path), (attribute, label) in zip(stores, _DASHBOARD_STORES):
            if _state_names(path) & taken:
                raise ValueError(
                    f"{variable} {_state_file(path)} is already open "
                    "by a dashboard on other state files, counting each file's .bak"
                )
            if _state_names(theirs[attribute]) & own:
                raise ValueError(
                    f"{_state_file(theirs[attribute])} is the {label} of an "
                    "open dashboard, counting each file's .bak"
                )


def _scale_service(path: str) -> ScaleService:
    """The service of an open dashboard on this settings file, or a new one."""
    for other in _web_servers.values():
        if _state_file(other.scale.state_path) == _state_file(path):
            return other.scale
    return ScaleService(ScaleSettings(state_path=path))


def _check_visualizer_file(own: FrozenSet[str], path: str) -> None:
    """Refuse a Visualizer file that is a state file. See ``_check_settings_file``."""
    _check_settings_file(own, path, "visualizer")


def _check_settings_files_differ(
    mqtt_path: str, scale_path: str, visualizer_path: str
) -> None:
    """Refuse one file for two kinds of settings, with the dashboard on or off."""
    for variable, path, other, label in (
        ("MQTT_STATE", mqtt_path, visualizer_path, "Visualizer file"),
        ("SCALE_STATE", scale_path, visualizer_path, "Visualizer file"),
        ("SCALE_STATE", scale_path, mqtt_path, "MQTT settings file"),
    ):
        if _state_names(path) & _state_names(other):
            raise ValueError(
                f"{variable} {_state_file(path)} is also the {label}, counting "
                "each file's .bak"
            )


def _check_settings_file(own: FrozenSet[str], path: str, kind: str) -> None:
    """Refuse a Visualizer, MQTT or scale settings file that is a state file,
    here or in an open dashboard.

    ``kind`` is its attribute in ``_SETTINGS_FILES``. The dashboard deletes
    the file when its settings are removed, so it must never be the shot log
    or another store's file, a calibration file, or a ``.bak`` of one.
    ``own`` is every name this dashboard's other stores and this build's
    sensor calibration write; ``_calibration_names`` adds the calibration
    of every earlier build in this process. A file that another open
    dashboard uses for the same settings is fine.
    """
    names = _state_names(path)
    variable = next(row[1] for row in _SETTINGS_FILES if row[0] == kind)
    if names & own:
        raise ValueError(
            f"{variable} {_state_file(path)} is also a state file "
            "of this dashboard, counting each file's .bak"
        )
    if names & _calibration_names:
        raise ValueError(
            f"{variable} {_state_file(path)} is a calibration file of "
            "sensors built in this process, counting each file's .bak"
        )
    for other in _web_servers.values():
        if _web_server_is_released(other):
            continue
        taken = _server_names(other)
        if names & taken:
            raise ValueError(
                f"{variable} {_state_file(path)} is already open "
                "by a dashboard on other state files, counting each file's .bak"
            )
        # Removing the settings deletes the file.
        if names & _server_kept_names(other):
            raise ValueError(
                f"{variable} {_state_file(path)} is a JSON file an open "
                "dashboard keeps for going back to JSON, counting each file's .bak"
            )
        for attribute, _, label in _SETTINGS_FILES:
            their_path = getattr(other, attribute).state_path
            theirs = _state_names(their_path)
            if theirs & own and theirs != names:
                raise ValueError(
                    f"{_state_file(their_path)} is the {label} of an open "
                    "dashboard, counting each file's .bak"
                )
            if attribute != kind and theirs & names:
                raise ValueError(
                    f"{variable} {_state_file(path)} is the {label} of an "
                    "open dashboard, counting each file's .bak"
                )


# Every name the calibrated sensors of a real-machine build in this process
# write: the flow and pressure files and their .bak. Remove deletes the
# Visualizer file and a learned offset replaces its file, so no file is
# both, whichever build came first. Kept for the life of the process: a
# sensor has no close this could follow.
_calibration_names: Set[str] = set()


def _calibration_files() -> Tuple[Tuple[str, str], ...]:
    """The calibration files the sensors would use now, each with its setting."""
    return (
        ("FLOW_CALIBRATION_PATH", calibration_path()),
        ("PRESSURE_OFFSET_DIR", _pressure_offset_path("Head")),
        ("PRESSURE_OFFSET_DIR", _pressure_offset_path("Boiler")),
    )


def _claim_calibration_files() -> None:
    """Refuse calibration files an open dashboard keeps its account or
    database in.

    Called before the sensors open their files, on every real-machine
    build: with or without a dashboard, and when the dashboard is one
    already open. The files are then remembered, so a later dashboard
    cannot take one as its Visualizer file either.
    """
    files = _calibration_files()
    for other in _web_servers.values():
        if _web_server_is_released(other):
            continue
        # The maintenance counters are written while the dashboard is open.
        settings_files = {
            **_server_settings_names(other),
            "maintenance file": _state_names(other.maintenance.state_path),
        }
        database = _server_database_names(other)
        for variable, path in files:
            for label, theirs in settings_files.items():
                if _state_names(path) & theirs:
                    raise ValueError(
                        f"{variable} puts a calibration file at "
                        f"{_state_file(path)}, the {label} of an open "
                        "dashboard, counting each file's .bak"
                    )
            if _state_names(path) & database:
                raise ValueError(
                    f"{variable} puts a calibration file at {_state_file(path)}, "
                    "the database of an open dashboard, counting its -wal "
                    "and -shm"
                )
            if _state_names(path) & _server_kept_names(other):
                raise ValueError(
                    f"{variable} puts a calibration file at {_state_file(path)}, "
                    "a JSON file an open dashboard keeps for going back to "
                    "JSON, counting each file's .bak"
                )
    _calibration_names.update(_state_names(*(path for _, path in files)))


def _state_file(path: Optional[str]) -> Optional[str]:
    """A state file as one name, links resolved. None when kept in memory."""
    return os.path.realpath(expand_state_path(path)) if path else None


def _state_names(*paths: Optional[str]) -> FrozenSet[str]:
    """Every name stores on ``paths`` replace: each file and its ``.bak``.

    A name that is a link counts twice: as the file it leads to, and as the
    entry itself in its resolved folder. A write replaces the entry, so a
    link can become a plain file there while the old target stays as it
    was, and both must stay claimed.
    """
    names = set()
    for path in paths:
        if path:
            expanded = expand_state_path(path)
            for name in (expanded, expanded + ".bak"):
                names.add(os.path.realpath(name))
                folder, entry = os.path.split(name)
                names.add(os.path.join(os.path.realpath(folder), entry))
    return frozenset(names)


def _machine_names(profile_path, tank_path) -> FrozenSet[str]:
    """Every name the profile, the tank and the maintenance counters write."""
    return _state_names(profile_path, tank_path, maintenance_path(tank_path))


def _server_names(server: StatusServer) -> FrozenSet[str]:
    """Every name an open dashboard's stores write, its database included."""
    return _server_store_names(server) | _state_names(server.maintenance.state_path)


def _server_store_names(server: StatusServer) -> FrozenSet[str]:
    """``_server_names`` without the maintenance counters' file."""
    names = _state_names(
        server.profiles.state_path,
        server.tank.state_path,
        server.shot_history.state_path,
        *(getattr(server, attribute).state_path for attribute, _ in _DASHBOARD_STORES),
    )
    return names | _server_database_names(server)


def _server_backend(server: StatusServer) -> str:
    return server.stores.backend


def _web_server_is_closed(server: StatusServer) -> bool:
    stores = (server.tank, server.shot_history)
    return any(getattr(store, "closed", False) for store in stores)


def _tank_is_held(server: StatusServer) -> bool:
    """True while a dashboard's tank can still write its file."""
    return not server.tank.closed or server.tank.writing


def _held_file(server: StatusServer) -> str:
    """What a dashboard that shut down still holds, for an error message."""
    if _tank_is_held(server):
        return f"the water tank file {_state_file(server.tank.state_path)}"
    if not server.maintenance.released:
        return f"the maintenance file {_state_file(server.maintenance.state_path)}"
    return f"the database {_state_file(server.shot_history.state_path)}"


def _web_server_is_released(server: StatusServer) -> bool:
    """True once a dashboard that shut down no longer holds its files.

    A SQLite writer still in a transaction when ``close()`` timed out keeps
    the database open and closes it when it stops. Until then the dashboard
    keeps its claims, so no other store opens its database. The same goes
    for a tank that is still open, or whose writer outlived its ``close()``,
    and for the maintenance counters, which close after the tank: until then
    a reset or a write would replace a newer file.
    """
    if not _web_server_is_closed(server):
        return False
    if _tank_is_held(server) or not server.maintenance.released:
        return False
    history = server.shot_history
    return not isinstance(history, SqliteShotHistory) or history.database.closed


def _server_max_shots(server: StatusServer) -> Optional[int]:
    history = server.shot_history
    return None if history is None else history.max_shots


# Mobile status dashboard, served on the local network. Set by ``main()``.
web_server: Optional[StatusServer] = None


_UNSET = object()


def _dht_enabled() -> bool:
    return bool(strtobool(os.environ.get("DHT_ENABLE") or True))


def expected_sensors(sim: bool = False) -> list:
    """The sensors these settings ask for, for the dashboard to check.

    A sensor that could not be built is only a warning in the log, so the
    dashboard compares this list with the ones it gets readings from. The
    simulator always has a room sensor, whatever DHT_ENABLE says.
    """
    expected = [
        {
            "name": name,
            "kind": kind,
            "input": f"ADC channel {channel}",
            "setting": "ADC_TYPE",
        }
        for channel, (name, kind) in enumerate(
            (("Head", "pressure"), ("Boiler", "pressure"), ("Brew", "flow"))
        )
    ]
    if sim or _dht_enabled():
        expected.append(
            {
                "name": "Environment",
                "kind": "climate",
                "input": f"GPIO {os.environ.get('DHT_PIN') or 4}",
                "setting": "DHT_ENABLE",
            }
        )
    return expected


def build_digital_sensors(enabled=None, pin=None, factory=None, sim=None):
    """Build the DHT22, or a fake climate sensor in the simulator."""
    if sim is None:
        sim = _sim_requested()
    if enabled is None:
        enabled = _dht_enabled()
    if not enabled:
        return []
    if sim and factory is None:
        from baristaos.sim.machine import SimulatedMachine
        from baristaos.sim.sensors import SimDHT

        seed = int(os.environ.get("SIM_SEED") or 59)
        return [SimDHT(SimulatedMachine(seed=seed), name="Environment")]
    if pin is None:
        pin = int(os.environ.get("DHT_PIN") or 4)
    try:
        if factory is not None:
            return [factory()]
        from baristaos.analog_sensor.dht22_sensor import DHT22Sensor

        return [DHT22Sensor(pin=pin, name="Environment")]
    except Exception as error:
        print(f"WARNING: DHT22 disabled: {error}")
        return []


def _flow_sample_interval(explicit=_UNSET):
    # The render loop alone (10 Hz) misses espresso-rate pulses. The
    # default is 5 ms so a 6 ml/s pour at 30% duty still lands on a sample.
    if explicit is not _UNSET:
        return explicit
    return float(
        os.environ.get("FLOW_SAMPLE_INTERVAL")
        or WaterFlowAnalogSensor.DEFAULT_SAMPLE_INTERVAL
    )


def _default_adc(adc_type, pin, gain):
    if str(adc_type).upper() == "SIM":
        raise ValueError("SIM mode is built in build_analog_devices, not per pin")
    if adc_type == "ADS1115":
        from baristaos.analog_sensor.ads1115_analog_sensor import ADS1115ADC

        return ADS1115ADC(pin=pin, gain=gain)
    from baristaos.analog_sensor.mcp3008_analog_sensor import MCP3008ADC

    return MCP3008ADC(pin=pin)


def _pressure_offset_setting(name: str) -> str:
    """The pressure offset file as ``PRESSURE_OFFSET_DIR`` names it."""
    directory = os.environ.get("PRESSURE_OFFSET_DIR", "~/.baristaos")
    return os.path.join(directory, f"pressure_{name.lower()}.json")


def _pressure_offset_path(name: str) -> str:
    from baristaos.state_home import expand_state_path

    return expand_state_path(_pressure_offset_setting(name))


def build_analog_devices(adc_type=None, flow_sample_interval=_UNSET, adc_builder=None):
    """
    Build the head, boiler and flow sensors.

    One channel that fails to construct (missing ADC, bad wiring) is skipped
    with a warning so the others still run. The flow channel is not median
    filtered: that filter drops one-sample pulses.
    """
    if adc_type is None:
        adc_type = os.environ.get("ADC_TYPE", "ADS1115")
    interval = _flow_sample_interval(flow_sample_interval)
    if _sim_requested(adc_type) and adc_builder is None:
        from baristaos.sim.machine import SimulatedMachine
        from baristaos.sim.session import build_sim_sensors

        seed = int(os.environ.get("SIM_SEED") or 59)
        return build_sim_sensors(
            SimulatedMachine(seed=seed, loop=True),
            sample_interval=interval,
        )
    _claim_calibration_files()
    if adc_builder is None:

        def adc_builder(pin, gain):
            return _default_adc(adc_type, pin, gain)

    sensors = []

    def attempt(name, factory):
        try:
            sensors.append(factory())
        except Exception as error:
            print(f"WARNING: {name} sensor disabled: {error}")

    pressure_gain = 2 / 3

    def pressure(name, pin, max_pressure_mpa):
        min_voltage, max_voltage = pressure_voltages_from_env(name)
        return PressureAnalogSensor(
            adc=MedianFilterADC(adc_builder(pin, pressure_gain)),
            name=name,
            max_pressure_mpa=max_pressure_mpa,
            state_path=_pressure_offset_path(name),
            min_voltage=min_voltage,
            max_voltage=max_voltage,
        )

    attempt("Head", lambda: pressure("Head", 0, 2.0))
    attempt("Boiler", lambda: pressure("Boiler", 1, 0.5))
    attempt(
        "Brew",
        lambda: WaterFlowAnalogSensor(
            adc=adc_builder(2, 1),
            name="Brew",
            pulses_per_liter=load_pulses_per_liter(),
            sample_interval=interval,
        ),
    )
    return sensors


def _web_enabled() -> bool:
    # Unset or empty means on, like the other ``*_ENABLE`` settings.
    return bool(strtobool(os.environ.get("WEB_ENABLE") or True))


@contextmanager
def _temporary_environ(environ):
    """Apply ``environ`` for one build, then put ``os.environ`` back."""
    if environ is None:
        yield
        return
    previous = {key: os.environ.get(key) for key in environ}
    for key, value in environ.items():
        os.environ[str(key)] = str(value)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def build_from_env(environ=None, sim=None, recorder=None):
    """Build sensors, display, the optional web server and the HA client.

    ``environ`` replaces those keys in ``os.environ`` for this call only.
    The render loop is not started. ``sim`` forces simulator mode the same
    way ``--sim`` does.
    """
    with _temporary_environ(environ):
        if sim is None:
            sim = _sim_requested()
        if sim:
            os.environ["ADC_TYPE"] = "SIM"
        ha = build_home_assistant_client()
        # Before the dashboard, so a calibration file that is an open
        # dashboard's Visualizer file fails before anything new is opened.
        claimed = frozenset(_calibration_names)
        if not sim:
            _claim_calibration_files()
        # The dashboard comes before the sensors, so a bad WEB_PORT,
        # SHOT_HISTORY_MAX or machine profile fails before any driver is
        # opened or sampler thread started.
        try:
            serve = build_web_server(sim=sim) if _web_enabled() else None
            if serve is None:
                _check_dashboard_off_files(sim)
        except BaseException:
            # Refused before any sensor opened a calibration file: drop the
            # claims this build added, so a corrected retry is not refused
            # for them. An earlier build's claims stay.
            _calibration_names.intersection_update(claimed)
            raise
        if serve is not None:
            # Set on a reused dashboard too: the sensors are built again.
            serve.expected_sensors = expected_sensors(sim)
        if sim:
            from baristaos.sim.machine import SimulatedMachine
            from baristaos.sim.sensors import SimDHT
            from baristaos.sim.session import build_sim_sensors

            seed = int(os.environ.get("SIM_SEED") or 59)
            machine = SimulatedMachine(seed=seed, loop=True)
            devices = build_sim_sensors(
                machine,
                recorder=recorder,
                sample_interval=_flow_sample_interval(),
            )
            digital = [SimDHT(machine)]
            panel = build_display(sim=True)
        else:
            devices = build_analog_devices()
            digital = build_digital_sensors()
            panel = build_display()
        return devices, digital, panel, serve, ha


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="BaristaOS monitor")
    parser.add_argument(
        "--sim",
        action="store_true",
        help="Fake sensors and a scripted machine (same as ADC_TYPE=SIM)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Simulator seed (default SIM_SEED or 59)",
    )
    parser.add_argument(
        "--record",
        metavar="CSV",
        help="Write raw t,ch,volts samples while running",
    )
    parser.add_argument(
        "--replay",
        metavar="CSV",
        help="Replay a t,ch,volts recording and print the shots",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    export = commands.add_parser(
        EXPORT_JSON,
        help="Write the SQLite shots, reference shots and bean bags as the "
        "previous release's JSON files, to roll back. Stop the service first.",
        description="Write the shots, reference shots and bean bags in the "
        "SQLite database as the JSON files the previous release loads, in a "
        "new folder. Run it with the service stopped. No file that exists is "
        "replaced, and the database is kept.",
    )
    export.add_argument(
        "--out",
        metavar="FOLDER",
        help="A folder that does not exist yet. Default: json-export-<time> "
        "beside the database",
    )
    export.add_argument(
        "--sim",
        dest="export_sim",
        action="store_true",
        help="Export the simulator's database (same as ADC_TYPE=SIM)",
    )
    return parser.parse_args(argv)


EXPORT_JSON = "export-json"


def export_json_files(sim, out=None) -> int:
    """``main.py export-json``: the SQLite stores as the JSON backend's files.

    The database and the file names are the ones these settings use:
    ``SHOT_HISTORY_STATE`` (the database is in its folder),
    ``REFERENCE_SHOTS_STATE``, ``BEAN_BAGS_STATE``, and the simulator's
    names with ``sim``. ``visualizer.json``, ``mqtt.json`` and ``scale.json`` are not
    part of it. Nothing is moved: not even a legacy state folder, which the service moves on its
    next start. Returns the exit status.
    """
    database = database_path(_state_paths(sim)[2], sim, move_legacy=False)
    cap = _rollback_cap()
    try:
        result = export_json(
            database,
            out or default_export_folder(database),
            _state_paths(sim)[2],
            _reference_path(sim),
            _beans_path(sim),
            previous_cap=cap or ShotHistory.MAX_SHOTS,
            others=(
                ("MACHINE_PROFILE_STATE", _state_paths(sim)[0]),
                ("WATER_TANK_STATE", _state_paths(sim)[1]),
                ("WATER_TANK_STATE", maintenance_path(_state_paths(sim)[1]) or ""),
                ("VISUALIZER_STATE", _visualizer_path(sim)),
                ("MQTT_STATE", _mqtt_path(sim)),
                ("SCALE_STATE", _scale_path(sim)),
                # As the settings name them: calibration_path() would move
                # a legacy folder.
                (
                    FLOW_CALIBRATION_ENV,
                    os.environ.get(FLOW_CALIBRATION_ENV)
                    or os.path.join("~/.baristaos", FLOW_CALIBRATION_FILE),
                ),
                ("PRESSURE_OFFSET_DIR", _pressure_offset_setting("Head")),
                ("PRESSURE_OFFSET_DIR", _pressure_offset_setting("Boiler")),
            ),
        )
    except ExportError as error:
        print(f"Export stopped: {error}", file=sys.stderr)
        return 1
    print(f"Exported {result.database} to {result.folder}:")
    nouns = ("shot", "reference shot", "bean bag")
    for exported, noun in zip(result.files, nouns):
        print(
            f"  {os.path.basename(exported.path)}: {_counted(exported.count, noun)}. "
            f"To roll back, it goes to {exported.rollback_path} "
            f"({exported.setting})"
        )
    if result.skipped:
        print(
            f"Left out {_counted(result.skipped, 'shot')} that could not be "
            "read. The dashboard does not show them either."
        )
    if cap is None:
        print(
            f"SHOT_HISTORY_MAX {os.environ['SHOT_HISTORY_MAX']!r} is not a "
            "whole number of at least 1. The JSON backend does not start "
            "with it: fix it before rolling back."
        )
    elif result.past_previous_cap:
        where = "the default; SHOT_HISTORY_MAX changes it"
        if "SHOT_HISTORY_MAX" in os.environ:
            where = "SHOT_HISTORY_MAX"
        print(
            f"The previous release keeps the last {cap} shots ({where}). "
            f"When it loads this shot log it keeps the newest {cap} and "
            "counts the older shots' doses in their bags. The database still "
            "has every shot."
        )
    print(
        "The database and the JSON files already in place were not changed. "
        "To roll back, keep the service stopped, keep a copy of the old JSON "
        "files, and copy these into place. See Rolling back to the JSON "
        "files in the README."
    )
    return 0


def _rollback_cap() -> Optional[int]:
    """``SHOT_HISTORY_MAX`` as the JSON backend reads it: the shots the
    rollback keeps. None when the JSON backend would refuse the value."""
    try:
        cap = _shot_history_max(JSON)
    except ValueError:
        return None
    return cap if cap >= 1 else None


def _counted(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def main(argv=None):
    global client_ha, web_server
    from baristaos.state_home import state_dir

    args = parse_args(argv)
    sim = args.sim or _sim_requested()
    if args.command == EXPORT_JSON:
        return export_json_files(sim or args.export_sim, args.out)
    state_dir()
    if args.seed is not None:
        os.environ["SIM_SEED"] = str(args.seed)
    if args.replay:
        from baristaos.sim.session import collapsed, replay_recording

        app, states = replay_recording(args.replay)
        shots = app.web_server.shot_history.list_payload()
        print(f"shots {shots['count']}")
        for shot in reversed(shots["shots"]):
            print(f"  {shot['seconds']} s  {shot['ml']} ml")
        print("states " + " ".join(collapsed(states)))
        return 0
    recorder = None
    if args.record:
        from baristaos.sim.adc import CsvRecorder

        recorder = CsvRecorder(args.record)
    try:
        # Sensors are built here, after ``--sim`` is known. Building them at
        # import tried the real DHT and ADC drivers before the flag was parsed
        # and printed a missing-driver warning for a simulator run.
        devices, digital, panel, serve, ha = build_from_env(sim=sim, recorder=recorder)
        client_ha, web_server = ha, serve
        # Stop the writers this run starts if a later step raises. Once the
        # app is built, its shutdown closes them.
        with ExitStack() as cleanup:
            # The sensors sample already: stop them too, as shutdown would.
            for sensor in (*devices, *digital):
                stop = getattr(sensor, "stop", None)
                if stop is not None:
                    cleanup.callback(stop)
            if serve is None:
                # The dashboard is off, but the machine, tank and shot log
                # still run. Sim uses its own files so it does not clobber
                # the Pi's.
                profile_path, tank_path, shot_path = _state_paths(sim)
                profiles = MachineProfileStore(
                    state_path=profile_path,
                    read_env=True,
                    environ=os.environ,
                    tank_state_path=tank_path,
                )
                tank = WaterTank(
                    capacity_ml=_profile_capacity(profiles),
                    state_path=tank_path,
                )
                cleanup.callback(tank.close)
                maintenance = Maintenance(maintenance_path(tank_path))
                cleanup.callback(maintenance.close)
                backend = storage_backend()
                # Linked to the saved bag, with the references only read.
                history = open_headless_log(
                    backend,
                    shot_path,
                    _reference_path(sim),
                    _beans_path(sim),
                    sim,
                    max_shots=_shot_history_max(backend),
                    channeling=channeling_from_env(),
                )
                cleanup.callback(history.close)
                classifier = build_classifier(machine_from_env(), history)
                profiles.apply(tank)
            else:
                tank = serve.tank
                maintenance = serve.maintenance
                history = serve.shot_history
                classifier = serve.classifier
            se = BaristaOS(
                analog_devices=devices,
                digital_sensors=digital,
                client_ha=ha,
                display=panel,
                web_server=serve,
                tank=tank,
                shot_history=history,
                classifier=classifier,
                maintenance=maintenance,
                # Idle, and paho-mqtt not imported, until a broker is set up.
                mqtt=MqttPublisher(
                    serve.mqtt
                    if serve is not None
                    else MqttSettings(state_path=_mqtt_path(sim))
                ),
                scale=(
                    serve.scale
                    if serve is not None
                    else ScaleService(ScaleSettings(state_path=_scale_path(sim)))
                ),
                alerts=alerts_from_env(),
            )
            cleanup.pop_all()
        se.run()
    finally:
        if recorder is not None:
            recorder.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
# sudo ip route add 192.168.68.56 via 192.168.68.1 dev wlan0
