"""The machine state classifier's thresholds, from environment variables.

They only change how the sensor readings are classified: nothing here
controls the machine. What each threshold does is described on
:class:`~baristaos.machine_state.MachineStateClassifier`, whose values are
the defaults.
"""
import math
import os
from dataclasses import asdict, dataclass, fields, replace
from typing import Mapping, Optional

from baristaos.machine_state import MachineStateClassifier
from baristaos.shot_history import ShotHistory


@dataclass(frozen=True)
class MachineThresholds:
    """The classifier's settings, by the names its constructor uses.

    The constructor also accepts ``pump_head_bar``, ``pressure_hold_seconds``
    and ``max_flowless_brew_seconds``. They no longer change anything, so
    they have no setting here.
    """

    off_bar: float = MachineStateClassifier.OFF_BAR
    machine_on_head_bar: float = MachineStateClassifier.MACHINE_ON_HEAD_BAR
    ready_min_bar: float = MachineStateClassifier.READY_MIN_BAR
    ready_max_bar: float = MachineStateClassifier.READY_MAX_BAR
    steam_drop_bar_per_s: float = MachineStateClassifier.STEAM_DROP_BAR_PER_S
    dwell_seconds: float = MachineStateClassifier.DWELL_SECONDS
    brew_head_bar: float = MachineStateClassifier.BREW_HEAD_BAR
    brew_flow_mls: float = MachineStateClassifier.BREW_FLOW_MLS
    flow_brew_debounce_seconds: float = (
        MachineStateClassifier.FLOW_BREW_DEBOUNCE_SECONDS
    )
    brew_pulse_count: int = MachineStateClassifier.BREW_PULSE_COUNT
    brew_pulse_window: float = MachineStateClassifier.BREW_PULSE_WINDOW
    flow_gap_seconds: float = MachineStateClassifier.FLOW_GAP_SECONDS
    min_shot_ml: float = MachineStateClassifier.MIN_SHOT_ML
    shot_vent_bar: float = MachineStateClassifier.SHOT_VENT_BAR
    shot_merge_seconds: float = MachineStateClassifier.SHOT_MERGE_SECONDS


DEFAULT_THRESHOLDS = MachineThresholds()

# Field -> (environment variable, smallest allowed, largest allowed, the
# smallest is allowed itself). The head sensor reads up to 20 bar.
_ENV = {
    "off_bar": ("THRESHOLD_OFF_BAR", 0.0, 20.0, False),
    "machine_on_head_bar": ("THRESHOLD_ON_HEAD_BAR", 0.0, 20.0, False),
    "ready_min_bar": ("THRESHOLD_READY_MIN_BAR", 0.0, 20.0, False),
    "ready_max_bar": ("THRESHOLD_READY_MAX_BAR", 0.0, 20.0, False),
    "steam_drop_bar_per_s": ("THRESHOLD_STEAM_DROP_BAR_PER_S", 0.0, 20.0, False),
    # Every change of the new state starts the dwell again, and a shot is not
    # saved until it ends: a long one could outlast the scale's weights.
    "dwell_seconds": ("THRESHOLD_DWELL_SECONDS", 0.0, 10.0, True),
    "brew_head_bar": ("THRESHOLD_BREW_HEAD_BAR", 0.0, 20.0, False),
    "brew_flow_mls": ("THRESHOLD_BREW_FLOW_MLS", 0.0, 20.0, False),
    "flow_brew_debounce_seconds": ("THRESHOLD_BREW_FLOW_SECONDS", 0.0, 60.0, True),
    "brew_pulse_count": ("THRESHOLD_BREW_PULSES", 1, 1000, True),
    # "Shot running" stays up this long after the last pulses.
    "brew_pulse_window": ("THRESHOLD_BREW_PULSE_SECONDS", 0.0, 10.0, False),
    "flow_gap_seconds": ("THRESHOLD_FLOW_GAP_SECONDS", 0.0, 60.0, False),
    "min_shot_ml": ("THRESHOLD_MIN_SHOT_ML", 0.0, 1000.0, True),
    "shot_vent_bar": ("THRESHOLD_SHOT_VENT_BAR", 0.0, 20.0, False),
    # A shot is measured from its pulse times, and the meter keeps those for
    # ten minutes: a pause must stay well inside that.
    "shot_merge_seconds": ("THRESHOLD_SHOT_MERGE_SECONDS", 0.0, 60.0, True),
}

ENV_NAMES = tuple(spec[0] for spec in _ENV.values())

# Thresholds that only work in this order, each below the next.
_ORDERED = (
    ("off_bar", "ready_min_bar", "ready_max_bar"),
    ("shot_vent_bar", "brew_head_bar"),
)


def _parse(raw: str, default: float, low: float, high: float, low_ok: bool):
    """``raw`` as the type of ``default``, or None when it is refused."""
    try:
        number = float(raw.strip())
    except ValueError:
        return None
    if not math.isfinite(number) or number > high:
        return None
    if number < low or (number == low and not low_ok):
        return None
    if isinstance(default, int):
        return int(number) if number.is_integer() else None
    return number


def _keep_order(chosen: MachineThresholds, given: Mapping[str, str]):
    """Put each group that is out of order back to its defaults.

    The whole group, because which of its values is the wrong one cannot be
    told. ``given`` holds the values in use that were set, as written.
    """
    for group in _ORDERED:
        values = [getattr(chosen, field) for field in group]
        if all(low < high for low, high in zip(values, values[1:])):
            continue
        written = ", ".join(
            f"{_ENV[field][0]}={given[field]!r}" for field in group if field in given
        )
        defaults = {field: getattr(DEFAULT_THRESHOLDS, field) for field in group}
        print(
            f"WARNING: {written} does not keep "
            f"{' < '.join(_ENV[field][0] for field in group)}; using the defaults "
            f"{', '.join(f'{value:g}' for value in defaults.values())}"
        )
        chosen = replace(chosen, **defaults)
    return chosen


def thresholds_from_env(
    environ: Optional[Mapping[str, str]] = None,
) -> MachineThresholds:
    """Thresholds from the ``THRESHOLD_*`` variables, defaults for the rest.

    An unset or blank variable keeps its default. A value that is not a
    number, or is out of range, is refused: a warning is printed and the
    default is used. So is a combination that cannot work, such as a ready
    minimum at or above the ready maximum.
    """
    env = os.environ if environ is None else environ
    chosen = {}
    given = {}
    for field, (name, low, high, low_ok) in _ENV.items():
        raw = env.get(name)
        if raw is None or str(raw).strip() == "":
            continue
        default = getattr(DEFAULT_THRESHOLDS, field)
        number = _parse(str(raw), default, low, high, low_ok)
        if number is None:
            kind = "whole number" if isinstance(default, int) else "number"
            print(
                f"WARNING: {name}={raw!r} is not a {kind} "
                f"{'>=' if low_ok else '>'} {low:g} and <= {high:g}; "
                f"using the default {default:g}"
            )
            continue
        chosen[field] = number
        given[field] = str(raw)
    return _keep_order(replace(DEFAULT_THRESHOLDS, **chosen), given)


def build_classifier(
    thresholds: MachineThresholds, shot_history: Optional[ShotHistory] = None
) -> MachineStateClassifier:
    """A classifier that uses ``thresholds``."""
    return MachineStateClassifier(
        shot_history=shot_history,
        # Unused, but refused when it is below the brew threshold.
        pump_head_bar=max(
            MachineStateClassifier.PUMP_HEAD_BAR, thresholds.brew_head_bar
        ),
        **asdict(thresholds),
    )


def thresholds_of(classifier: MachineStateClassifier) -> MachineThresholds:
    """The thresholds ``classifier`` uses."""
    return MachineThresholds(
        **{
            field.name: getattr(classifier, field.name)
            for field in fields(MachineThresholds)
        }
    )
