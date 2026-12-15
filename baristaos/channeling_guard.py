"""Flag a shot whose curve shows a sign of channeling.

Water that finds an easy path through the puck shows on the curves as a
sudden fall in head pressure, or a sudden rise in flow while pressure holds
or falls. This module looks for either one during extraction only.

The flag is derived when a shot is served, like ``volume_suspect``. It is
not written back over a saved record, so an old log keeps the numbers it
was given and still gets the flag.

Extraction is the stretch between two points on the curve:

- It starts ``settle_seconds`` after head pressure first reaches
  ``brew_bar``. Preinfusion is below that level. The settle covers the
  flow meter's 1 s window filling as the pour starts.
- It ends ``tail_seconds`` before the shot ends, which is the shot's
  ``seconds`` or the last reading, whichever is earlier. The fall in
  pressure and the change in flow as a shot is stopped are in that tail.
  ``seconds`` is flowing time and leaves out a pause, while each sample's
  ``t`` runs on through it, so each pause before the end is added back.

Samples arrive at about 3 Hz. Each series is smoothed with a median of
three readings, so a change must last at least two readings to count. A
single-sample spike is noise, not a channel. The first and last readings
have one neighbour each, so they never count on their own. Points marked
``filled`` repeat the last reading across a stall and are skipped: they
are not observations. A shot whose volume is suspect has unreliable flow,
so only its pressure is checked.
"""

import math
import os
from dataclasses import dataclass, fields
from typing import Mapping, Optional, Sequence

# A flow rise counts only while pressure is flat or falling. Flat allows
# this much rise for sensor noise. More pressure pushes more flow through
# a sound puck, so a flow rise with a real pressure rise is not a channel.
FLAT_BAR = 0.5

TIP = "Check puck prep: distribution, tamp and dose."

# The log stores nothing while a shot is paused, and it bridges a render
# stall longer than a second with ``filled`` points
# (``MachineStateClassifier.STALL_GAP_SECONDS``). So a longer gap between
# two points of the curve is a pause.
PAUSE_GAP_SECONDS = 1.0


@dataclass(frozen=True)
class ChannelingThresholds:
    """Where extraction is on the curve, and how large a change counts.

    The defaults come from the replay shots in ``contracts/replay``,
    ``baristaos/test/replay`` and ``tests/fixtures``. Inside the window,
    the largest natural pressure fall there is 0.63 bar within 2 s after
    smoothing, and the largest flow rise on a reliable volume is 0.34 ml/s,
    two steps of the 0.17 ml/s meter. Stopping a shot drops 1.6 to 2.1 bar,
    starting 1.0 to 1.5 s before the end.
    """

    brew_bar: float = 6.0
    settle_seconds: float = 2.0
    tail_seconds: float = 3.0
    window_seconds: float = 1.5
    drop_bar: float = 1.5
    flow_rise_mls: float = 1.0


DEFAULT_THRESHOLDS = ChannelingThresholds()

# Field -> (environment variable, smallest allowed, largest allowed, the
# smallest is allowed itself). The head sensor reads up to 20 bar.
_ENV = {
    "brew_bar": ("CHANNELING_BREW_BAR", 0.0, 20.0, False),
    "settle_seconds": ("CHANNELING_SETTLE_SECONDS", 0.0, 30.0, True),
    "tail_seconds": ("CHANNELING_TAIL_SECONDS", 0.0, 30.0, True),
    # Below 0.5 s a 3 Hz curve has no two readings inside the window.
    "window_seconds": ("CHANNELING_WINDOW_SECONDS", 0.5, 10.0, True),
    "drop_bar": ("CHANNELING_DROP_BAR", 0.0, 20.0, False),
    "flow_rise_mls": ("CHANNELING_FLOW_RISE_MLS", 0.0, 20.0, False),
}

ENV_NAMES = tuple(spec[0] for spec in _ENV.values())


def _parse_env_value(raw: str, low: float, high: float, low_ok: bool):
    try:
        number = float(str(raw).strip())
    except ValueError:
        return None
    if not math.isfinite(number) or number > high:
        return None
    if number < low or (number == low and not low_ok):
        return None
    return number


def thresholds_from_env(
    environ: Optional[Mapping[str, str]] = None,
) -> ChannelingThresholds:
    """Thresholds from ``CHANNELING_*`` variables, defaults for the rest.

    An unset or blank variable keeps its default. A value that is not a
    number, or is out of range, is refused: a warning is printed and the
    default is used, so a typo cannot switch the check off.
    """
    env = os.environ if environ is None else environ
    chosen = {}
    for field in fields(ChannelingThresholds):
        name, low, high, low_ok = _ENV[field.name]
        default = getattr(DEFAULT_THRESHOLDS, field.name)
        raw = env.get(name)
        if raw is None or str(raw).strip() == "":
            chosen[field.name] = default
            continue
        number = _parse_env_value(raw, low, high, low_ok)
        if number is None:
            sign = ">=" if low_ok else ">"
            print(
                f"WARNING: {name}={raw!r} is not a number {sign} {low:g} and "
                f"<= {high:g}; using the default {default:g}"
            )
            chosen[field.name] = default
        else:
            chosen[field.name] = number
    return ChannelingThresholds(**chosen)


def _number(value) -> Optional[float]:
    """A finite float, or None. ``True`` is not a reading."""
    kind = type(value)
    if kind is float:
        return value if math.isfinite(value) else None
    if kind is int:
        return float(value)
    return None


def _median3(values: list) -> list:
    """Median of each reading and its two neighbours. The ends stay as read."""
    if len(values) < 3:
        return list(values)
    out = [values[0]]
    for index in range(1, len(values) - 1):
        a, b, c = values[index - 1], values[index], values[index + 1]
        out.append(max(min(a, b), min(max(a, b), c)))
    out.append(values[-1])
    return out


def _readings(samples, stop: Optional[float]):
    """Times, heads and flows of the real readings, in order.

    A reading needs a time and a head pressure. Its flow may be None.
    Reading stops at the first one past ``stop``, which is kept as the
    last neighbour of the median.
    """
    times: list = []
    heads: list = []
    flows: list = []
    for sample in samples or ():
        if not isinstance(sample, dict) or sample.get("filled") is True:
            continue
        moment = _number(sample.get("t"))
        head = _number(sample.get("head_bar"))
        if moment is None or head is None:
            continue
        if times and moment <= times[-1]:
            # Out of order or repeated: not a step forward on the curve.
            continue
        times.append(moment)
        heads.append(head)
        flows.append(_number(sample.get("flow_mls")))
        if stop is not None and moment > stop:
            break
    return times, heads, flows


def _pour_end(samples, seconds: Optional[float]) -> Optional[float]:
    """The shot's ``seconds`` on the samples' clock, or None without it.

    ``seconds`` is flowing time, so a pause is left out of it, but the
    samples' ``t`` runs on through one. Each pause that starts before the
    end moves the end later by the length of its gap. That also adds back
    up to one reading of flowing time, which the tail covers. A curve that
    runs on after the shot, as some old records do, has no gap before the
    end and keeps it.
    """
    if seconds is None:
        return None
    end = seconds
    previous = None
    for sample in samples or ():
        moment = _number(sample.get("t")) if isinstance(sample, dict) else None
        if moment is None or (previous is not None and moment <= previous):
            continue
        if previous is not None:
            if previous >= end:
                break
            if moment - previous > PAUSE_GAP_SECONDS:
                end += moment - previous
        previous = moment
    return end


def _extraction(times, heads, seconds, thresholds: ChannelingThresholds):
    """``(start, end)`` of extraction on the curve, or None when there is none.

    ``heads`` are already smoothed, so one high reading in preinfusion
    does not start extraction early.
    """
    start = None
    for moment, head in zip(times, heads):
        if head >= thresholds.brew_bar:
            start = moment + thresholds.settle_seconds
            break
    if start is None:
        return None
    end = times[-1] if seconds is None else min(times[-1], seconds)
    end -= thresholds.tail_seconds
    if end <= start:
        return None
    return start, end


def channeling_at(
    samples: Optional[Sequence[dict]],
    seconds=None,
    volume_suspect: bool = False,
    thresholds: ChannelingThresholds = DEFAULT_THRESHOLDS,
) -> Optional[float]:
    """Seconds into the shot where channeling first shows, or None.

    ``seconds`` is the saved shot duration, which leaves out pauses. It is
    put on the samples' clock first. The time returned is a sample's ``t``:
    the reading where pressure had fallen by ``drop_bar``, or flow had risen
    by ``flow_rise_mls``, within ``window_seconds``.
    """
    limit = _pour_end(samples, _number(seconds))
    times, raw_heads, raw_flows = _readings(samples, limit)
    if len(times) < 3:
        return None
    heads = _median3(raw_heads)
    span = _extraction(times, heads, limit, thresholds)
    if span is None:
        return None
    found = _first_drop(times, heads, span, thresholds)
    if not volume_suspect:
        rise = _first_flow_rise(times, raw_heads, raw_flows, span, thresholds)
        if rise is not None and (found is None or rise < found):
            found = rise
    return None if found is None else round(found, 2)


def _first_change(times, span, window_seconds, changed) -> Optional[float]:
    """The first reading where ``changed(earlier, later)`` holds inside the window.

    Both readings sit inside extraction, at most ``window_seconds`` apart.
    The median leaves the first and last readings of the series as read,
    so neither counts on its own. A change that lasts two readings still
    shows on the reading before the last.
    """
    start, end = span
    window = window_seconds + 1e-9
    for later in range(1, len(times) - 1):
        moment = times[later]
        if moment < start:
            continue
        if moment > end:
            break
        earlier = later - 1
        while earlier >= 1 and times[earlier] >= start:
            if moment - times[earlier] > window:
                break
            if changed(earlier, later):
                return moment
            earlier -= 1
    return None


def _first_drop(times, heads, span, thresholds) -> Optional[float]:
    need = thresholds.drop_bar - 1e-9
    return _first_change(
        times,
        span,
        thresholds.window_seconds,
        lambda earlier, later: heads[earlier] - heads[later] >= need,
    )


def _first_flow_rise(times, raw_heads, raw_flows, span, thresholds):
    """Flow up by ``flow_rise_mls`` while pressure is flat or falling."""
    kept = [index for index, flow in enumerate(raw_flows) if flow is not None]
    if len(kept) < 3:
        return None
    flow_times = [times[index] for index in kept]
    heads = _median3([raw_heads[index] for index in kept])
    flows = _median3([raw_flows[index] for index in kept])
    need = thresholds.flow_rise_mls - 1e-9

    def rose(earlier, later):
        flat = heads[later] - heads[earlier] <= FLAT_BAR + 1e-9
        return flat and flows[later] - flows[earlier] >= need

    return _first_change(flow_times, span, thresholds.window_seconds, rose)


def channeling_fields(
    samples: Optional[Sequence[dict]],
    seconds=None,
    volume_suspect: bool = False,
    thresholds: ChannelingThresholds = DEFAULT_THRESHOLDS,
) -> dict:
    """The served keys: ``possible_channeling``, and ``channeling_at`` when true."""
    moment = channeling_at(samples, seconds, volume_suspect, thresholds)
    if moment is None:
        return {"possible_channeling": False}
    return {"possible_channeling": True, "channeling_at": moment}
