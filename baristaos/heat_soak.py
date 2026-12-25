"""Heat-soak timer: how long the machine has been on against a target.

An E61 group is a large brass mass that keeps warming long after the boiler
is up to pressure. No sensor reads the group, so this is a timer and an
estimate, not a temperature.
"""
import math
import os
from typing import Mapping, Optional

ENV_NAME = "HEAT_SOAK_MINUTES"
DEFAULT_MINUTES = 25.0


def minutes_from_env(environ: Optional[Mapping[str, str]] = None) -> float:
    """The soak target in minutes from ``HEAT_SOAK_MINUTES``. 0 is off.

    Unset or blank is the default. A value that is not a number, or is
    negative, is refused: a warning is printed and the default is used.
    """
    env = os.environ if environ is None else environ
    raw = env.get(ENV_NAME)
    if raw is None or str(raw).strip() == "":
        return DEFAULT_MINUTES
    try:
        minutes = float(str(raw).strip())
    except ValueError:
        minutes = math.nan
    # Checked in seconds, the unit served: a huge value must not become
    # Infinity there, which is not JSON.
    if not math.isfinite(minutes * 60.0) or minutes < 0:
        print(
            f"WARNING: {ENV_NAME}={raw!r} is not a number >= 0; "
            f"using the default {DEFAULT_MINUTES:g}"
        )
        return DEFAULT_MINUTES
    return minutes


def heat_soak_block(
    target_minutes: float, on_seconds: Optional[float]
) -> Optional[dict]:
    """The ``heat_soak`` block of ``GET /api/status``, or None to omit it.

    ``on_seconds`` is how long the machine has been on, or None while it is
    off or cannot be told.
    """
    if target_minutes <= 0 or on_seconds is None:
        return None
    target = target_minutes * 60.0
    return {
        "target_minutes": target_minutes,
        "elapsed_seconds": round(on_seconds, 1),
        "remaining_seconds": round(max(target - on_seconds, 0.0), 1),
        "ready": on_seconds >= target,
    }
