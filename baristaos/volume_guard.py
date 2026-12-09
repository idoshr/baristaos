"""Flag a shot whose volume cannot be an espresso.

The flag is derived when a shot is served. It is not written back over a
saved record, so an old log keeps the numbers it was given.
"""

from typing import Optional, Sequence

# Above a real espresso pour at the head pressure a shot actually reaches.
# Shot 76 (November) peaked at 1.36 ml/s. Shots 79 and 80 held about 12 ml/s
# at about 12 bar, and saved 711 ml and 328 ml.
SUSPECT_FLOW_MLS = 8.0
SUSPECT_HEAD_BAR = 8.0
SUSPECT_HOLD_SECONDS = 3.0
SUSPECT_VOLUME_ML = 150.0


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def reading_is_high(flow_mls, head_bar) -> bool:
    """True when this sample is above both suspect thresholds."""
    flow = _number(flow_mls)
    head = _number(head_bar)
    if flow is None or head is None:
        return False
    return flow > SUSPECT_FLOW_MLS and head > SUSPECT_HEAD_BAR


def held_high(samples: Optional[Sequence[dict]], hold_seconds: float) -> bool:
    """True when high flow and high head last ``hold_seconds`` without a break.

    A gap between two high samples counts as held: nothing in the gap showed
    the pour drop back under the thresholds.
    """
    start = None
    for sample in samples or ():
        if not isinstance(sample, dict):
            start = None
            continue
        # A filled point repeats the last reading across a stall. It is
        # not an observation, so it neither continues nor breaks a hold.
        if sample.get("filled") is True:
            continue
        if not reading_is_high(sample.get("flow_mls"), sample.get("head_bar")):
            start = None
            continue
        moment = _number(sample.get("t"))
        if moment is None:
            continue
        if start is None:
            start = moment
        elif moment - start >= hold_seconds:
            return True
    return False


def shot_volume_suspect(ml, samples=None) -> bool:
    """True when the saved volume, or a sustained high pour, is not plausible."""
    volume = _number(ml)
    if volume is not None and volume > SUSPECT_VOLUME_ML:
        return True
    return held_high(samples, SUSPECT_HOLD_SECONDS)
