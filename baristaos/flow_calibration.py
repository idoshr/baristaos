"""Pulses per litre for the brew meter, kept beside the other saved state.

``main.py`` used to construct the flow sensor with the class default and
no file, so a reinstall had nothing to carry forward. The file is
``flow.json`` in the state directory (``~/.baristaos`` for the user the
service runs as). An existing file is never replaced.
"""

import os
from typing import Optional

from baristaos.analog_sensor.water_flow_sensor import WaterFlowAnalogSensor
from baristaos.json_store import atomic_write_json, load_json
from baristaos.state_home import expand_state_path, state_dir

FILENAME = "flow.json"
ENV_VALUE = "FLOW_PULSES_PER_LITER"
ENV_PATH = "FLOW_CALIBRATION_PATH"


def calibration_path(path: Optional[str] = None) -> str:
    """Where the calibration file lives. An explicit path wins over the env."""
    chosen = path if path is not None else os.environ.get(ENV_PATH)
    if chosen:
        return expand_state_path(chosen)
    return os.path.join(state_dir(), FILENAME)


def _positive(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number <= 0 or number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _read_file(path: str):
    """Return ``(pulses or None, file_exists)``. A bad file still exists."""
    if not os.path.exists(path):
        return None, False
    try:
        payload = load_json(path)
    except (OSError, ValueError, UnicodeError):
        return None, True
    if not isinstance(payload, dict):
        return None, True
    return _positive(payload.get("pulses_per_liter")), True


def _env_value(environ) -> Optional[float]:
    if environ is None or ENV_VALUE not in environ:
        return None
    raw = environ.get(ENV_VALUE)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return _positive(float(str(raw).strip()))
    except ValueError:
        return None


def load_pulses_per_liter(
    path: Optional[str] = None,
    environ=None,
    write: bool = True,
) -> float:
    """The constant the flow sensor should use, and a file when one is missing.

    ``FLOW_PULSES_PER_LITER`` overrides the file for this process and does
    not rewrite it. A missing file is created with the value in force so
    the path is visible and the next start without the variable still has
    it. A file that cannot be read is left in place.
    """
    if environ is None:
        environ = os.environ
    target = calibration_path(path)
    stored, exists = _read_file(target)
    override = _env_value(environ)
    default = float(WaterFlowAnalogSensor.DEFAULT_PULSES_PER_LITER)
    if override is not None:
        chosen = override
        source = ENV_VALUE
    elif stored is not None:
        chosen = stored
        source = "file"
    else:
        chosen = default
        source = "default"
    if write and not exists:
        try:
            atomic_write_json(target, {"pulses_per_liter": chosen})
        except OSError as error:
            print(f"WARNING: flow calibration was not written to {target}: {error}")
        else:
            source = f"{source}, written to"
    print(f"Flow calibration: {chosen:g} pulses per litre ({source} {target})")
    return chosen
