"""Shot targets: what the dashboard compares a shot with.

The time window and volume give the dial-in hint after each saved shot, the
head pressure band is marked on the meter, and the dose fills in the shot
form. They only change what is shown: nothing here controls the machine, and
no saved shot is changed.
"""
import math
import os
from dataclasses import dataclass
from typing import Mapping, Optional

from baristaos.machine_profile import (
    HEAD_TARGET_HIGH_BAR,
    HEAD_TARGET_LOW_BAR,
    SHOT_TIME_HIGH_S,
    SHOT_TIME_LOW_S,
)
from baristaos.shot_history import DOSE_MAX_G

LOW_NAME = "SHOT_TIME_LOW_S"
HIGH_NAME = "SHOT_TIME_HIGH_S"
VOLUME_NAME = "SHOT_TARGET_ML"
HEAD_LOW_NAME = "HEAD_TARGET_LOW_BAR"
HEAD_HIGH_NAME = "HEAD_TARGET_HIGH_BAR"
DOSE_NAME = "DEFAULT_DOSE_G"
ENV_NAMES = (
    LOW_NAME,
    HIGH_NAME,
    VOLUME_NAME,
    HEAD_LOW_NAME,
    HEAD_HIGH_NAME,
    DOSE_NAME,
)


@dataclass(frozen=True)
class ShotTargets:
    """The time window in seconds, the volume in ml or None for none, the
    head pressure band in bar, and the usual dose in grams or None."""

    low_s: float = SHOT_TIME_LOW_S
    high_s: float = SHOT_TIME_HIGH_S
    volume_ml: Optional[float] = None
    head_low_bar: float = HEAD_TARGET_LOW_BAR
    head_high_bar: float = HEAD_TARGET_HIGH_BAR
    dose_g: Optional[float] = None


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


def _band_from_env(
    env: Mapping[str, str],
    names: tuple[str, str],
    default: tuple[float, float],
    what: str,
    unit: str,
) -> tuple[float, float]:
    """A low and high edge. A bad edge, or edges the wrong way round, is one
    warning and the whole default band: half of a band the user did not ask
    for would only mislead."""
    raw_low, raw_high = _raw(env, names[0]), _raw(env, names[1])
    low = default[0] if raw_low is None else _number(raw_low)
    high = default[1] if raw_high is None else _number(raw_high)
    # False for NaN too.
    if 0 < low < high:
        return low, high
    given = ", ".join(
        f"{name}={raw!r}"
        for name, raw in zip(names, (raw_low, raw_high))
        if raw is not None
    )
    print(
        f"WARNING: {given} does not give a {what} with "
        f"0 < {names[0]} < {names[1]}; "
        f"using the default {default[0]:g} to {default[1]:g} {unit}"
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


def _dose_from_env(env: Mapping[str, str]) -> Optional[float]:
    raw = _raw(env, DOSE_NAME)
    if raw is None:
        return None
    dose = _number(raw)
    if dose == 0:
        return None
    # Saved doses keep one decimal, so one that rounds to 0 is no dose.
    if 0 < round(dose, 1) and dose <= DOSE_MAX_G:
        return round(dose, 1)
    print(
        f"WARNING: {DOSE_NAME}={raw!r} is not a number from 0 to "
        f"{DOSE_MAX_G:g}; using the default, no usual dose"
    )
    return None


def targets_from_env(environ: Optional[Mapping[str, str]] = None) -> ShotTargets:
    """The targets from ``SHOT_TIME_LOW_S``, ``SHOT_TIME_HIGH_S``,
    ``SHOT_TARGET_ML``, ``HEAD_TARGET_LOW_BAR``, ``HEAD_TARGET_HIGH_BAR`` and
    ``DEFAULT_DOSE_G``.

    Unset or blank is the default: 25 to 30 s, 8 to 10 bar, no volume target
    and no usual dose. A volume or dose of 0 is none too. A bad value is
    refused: a warning is printed and the default is used.
    """
    env = os.environ if environ is None else environ
    low, high = _band_from_env(
        env,
        (LOW_NAME, HIGH_NAME),
        (SHOT_TIME_LOW_S, SHOT_TIME_HIGH_S),
        "shot time window",
        "s",
    )
    head_low, head_high = _band_from_env(
        env,
        (HEAD_LOW_NAME, HEAD_HIGH_NAME),
        (HEAD_TARGET_LOW_BAR, HEAD_TARGET_HIGH_BAR),
        "head pressure target",
        "bar",
    )
    return ShotTargets(
        low, high, _volume_from_env(env), head_low, head_high, _dose_from_env(env)
    )


def target_settings(targets: ShotTargets) -> dict:
    """The targets as ``globals`` carries them. No volume or dose, no key."""
    settings = {
        "shot_time_low_s": targets.low_s,
        "shot_time_high_s": targets.high_s,
        "head_target_low_bar": targets.head_low_bar,
        "head_target_high_bar": targets.head_high_bar,
    }
    if targets.volume_ml is not None:
        settings["shot_target_ml"] = targets.volume_ml
    if targets.dose_g is not None:
        settings["default_dose_g"] = targets.dose_g
    return settings
