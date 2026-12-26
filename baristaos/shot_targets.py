"""Shot targets: the time window and volume a saved shot is compared with.

The dashboard marks the time window and turns both into a dial-in hint after
each saved shot. They only change what is shown: nothing here controls the
machine, and no saved shot is changed.
"""
import math
import os
from dataclasses import dataclass
from typing import Mapping, Optional

from baristaos.machine_profile import SHOT_TIME_HIGH_S, SHOT_TIME_LOW_S

LOW_NAME = "SHOT_TIME_LOW_S"
HIGH_NAME = "SHOT_TIME_HIGH_S"
VOLUME_NAME = "SHOT_TARGET_ML"
ENV_NAMES = (LOW_NAME, HIGH_NAME, VOLUME_NAME)


@dataclass(frozen=True)
class ShotTargets:
    """The time window in seconds, and the volume in ml or None for none."""

    low_s: float = SHOT_TIME_LOW_S
    high_s: float = SHOT_TIME_HIGH_S
    volume_ml: Optional[float] = None


DEFAULT_TARGETS = ShotTargets()


def _raw(env: Mapping[str, str], name: str) -> Optional[str]:
    """The value as set, or None when it is unset or blank."""
    raw = env.get(name)
    return None if raw is None or str(raw).strip() == "" else str(raw)


def _number(raw: str) -> float:
    """The number ``raw`` holds, or NaN when it is not a finite one."""
    try:
        value = float(raw.strip())
    except ValueError:
        return math.nan
    return value if math.isfinite(value) else math.nan


def _window_from_env(env: Mapping[str, str]) -> tuple[float, float]:
    """The time window. A bad edge, or edges the wrong way round, is one
    warning and the whole default window: half of a window the user did not
    ask for would only mislead."""
    default = (SHOT_TIME_LOW_S, SHOT_TIME_HIGH_S)
    raw_low, raw_high = _raw(env, LOW_NAME), _raw(env, HIGH_NAME)
    low = default[0] if raw_low is None else _number(raw_low)
    high = default[1] if raw_high is None else _number(raw_high)
    # False for NaN too.
    if 0 < low < high:
        return low, high
    given = ", ".join(
        f"{name}={raw!r}"
        for name, raw in ((LOW_NAME, raw_low), (HIGH_NAME, raw_high))
        if raw is not None
    )
    print(
        f"WARNING: {given} does not give a shot time window with "
        f"0 < {LOW_NAME} < {HIGH_NAME}; "
        f"using the default {default[0]:g} to {default[1]:g} s"
    )
    return default


def _volume_from_env(env: Mapping[str, str]) -> Optional[float]:
    raw = _raw(env, VOLUME_NAME)
    if raw is None:
        return None
    volume = _number(raw)
    if volume == 0:
        return None
    if volume > 0:
        return volume
    print(
        f"WARNING: {VOLUME_NAME}={raw!r} is not a number >= 0; "
        "using the default, no volume target"
    )
    return None


def targets_from_env(environ: Optional[Mapping[str, str]] = None) -> ShotTargets:
    """The targets from ``SHOT_TIME_LOW_S``, ``SHOT_TIME_HIGH_S`` and
    ``SHOT_TARGET_ML``.

    Unset or blank is the default: 25 to 30 s, and no volume target. A
    volume of 0 is no target too. A bad value is refused: a warning is
    printed and the default is used.
    """
    env = os.environ if environ is None else environ
    low, high = _window_from_env(env)
    return ShotTargets(low, high, _volume_from_env(env))


def target_settings(targets: ShotTargets) -> dict:
    """The targets as ``globals`` carries them. No volume target, no key."""
    settings = {
        "shot_time_low_s": targets.low_s,
        "shot_time_high_s": targets.high_s,
    }
    if targets.volume_ml is not None:
        settings["shot_target_ml"] = targets.volume_ml
    return settings
