"""Rocket Appartamento heat exchanger, sampled at 1 Hz through /api/status.

t = 0 is 15:03:46 IST on 8 December 2026. The off baseline, the power-on
auto-fill, and the idle warm-up are that morning's diagnostic log. The
saved shot from the fill (6.6 s, 31.1 ml, peak flow 5.59 ml/s, peak head
3.04 bar) is the bug, not a target. t = 90 was missing and is the previous
sample carried forward.

The normal shot is synthetic. Device history shot 76 is 36.7 s and 17.5 ml,
with peak head 12.45 bar, peak boiler 1.29 bar and peak flow 1.36 ml/s.
The full curve was not attached. A flat 1.2 ml/s for 36.7 s would be about
44 ml, so this curve stays near 0.47 ml/s and touches 1.36 ml/s once.
Shot 75 was 41.3 s and 24.1 ml with the same peaks, and is not replayed.
"""

OFF_END_SECONDS = 82

# (t, head_bar, boiler_bar, flow_mls)
FILL_SAMPLES = (
    (83, 0.0, 0.0, 1.2),
    (84, 1.14, 0.0, 4.4),
    (85, 1.67, 0.0, 4.1),
    (86, 2.45, 0.01, 3.9),
    (87, 1.62, 0.0, 5.3),
    (88, 3.04, 0.0, 5.6),
    (89, 2.43, 0.0, 1.2),
    (90, 2.43, 0.0, 1.2),
    (91, 2.43, 0.0, 0.0),
)

# (t, head_bar, boiler_bar). Flow is 0 on every warm-up sample.
WARMUP_KEYS = (
    (92, 2.20, 0.0),
    (160, 2.30, 0.0),
    (165, 2.73, 0.0),
    (198, 3.65, 0.0),
    (231, 6.38, 0.0),
    (265, 9.87, 0.0),
    (298, 10.02, 0.0),
    (430, 9.60, 0.0),
    (431, 9.60, 0.23),
    (464, 9.50, 0.46),
    (498, 9.40, 0.76),
    (531, 9.50, 1.06),
    (564, 9.60, 1.29),
    (600, 9.80, 1.20),
    (640, 9.50, 1.33),
    (670, 9.60, 1.14),
    (700, 9.70, 1.22),
)

SHOT_76_SECONDS = 36.7
SHOT_76_ML = 17.5
SHOT_76_PEAK_HEAD = 12.45
SHOT_76_PEAK_BOILER = 1.29
SHOT_76_PEAK_FLOW = 1.36


def off_samples():
    """t = 0 through 82, all zeros, as logged."""
    return tuple((t, 0.0, 0.0, 0.0) for t in range(OFF_END_SECONDS + 1))


def _lerp(keys, t):
    if t <= keys[0][0]:
        return keys[0][1], keys[0][2]
    if t >= keys[-1][0]:
        return keys[-1][1], keys[-1][2]
    for left, right in zip(keys, keys[1:]):
        if left[0] <= t <= right[0]:
            span = right[0] - left[0]
            mix = 0.0 if span == 0 else (t - left[0]) / span
            head = left[1] + (right[1] - left[1]) * mix
            boiler = left[2] + (right[2] - left[2]) * mix
            return head, boiler
    return keys[-1][1], keys[-1][2]


def warmup_samples():
    """1 Hz from the first warm-up key through the last. Flow stays 0."""
    start, end = WARMUP_KEYS[0][0], WARMUP_KEYS[-1][0]
    rows = []
    for t in range(start, end + 1):
        head, boiler = _lerp(WARMUP_KEYS, t)
        rows.append((t, head, boiler, 0.0))
    return tuple(rows)


def synthetic_shot_76():
    """0.1 s samples inside shot 76's recorded bounds.

    The first 1.0 s is above the flow threshold so the debounce can elapse.
    The following 36.7 s is the saved shot: one sample at 1.36 ml/s, the
    rest sharing the volume so the integral is 17.5 ml. Head peaks at
    12.45 bar and the boiler at 1.29 bar, then eases back slowly enough
    that the drop is not steam. The tail vents the head so the shot closes.
    """
    step = 0.1
    counted = 367  # 36.7 s at 0.1 s, after the opening brewing sample
    peak_at = 80  # index within the counted window
    flows = [0.0] * counted
    share = (SHOT_76_ML / step - SHOT_76_PEAK_FLOW) / (counted - 1)
    for index in range(counted):
        flows[index] = SHOT_76_PEAK_FLOW if index == peak_at else share
    # Put any rounding residue on a non-peak sample.
    residue = SHOT_76_ML / step - sum(flows)
    flows[-1] += residue

    samples = []
    # Debounce second, still real flow, not yet part of the saved volume.
    for index in range(11):
        samples.append((round(index * step, 1), 9.0, 1.20, 0.45))
    for index, flow in enumerate(flows):
        t = round(1.0 + (index + 1) * step, 1)
        # 0 .. 1 across the counted window.
        along = index / (counted - 1)
        if along < 0.45:
            head = 9.0 + (SHOT_76_PEAK_HEAD - 9.0) * (along / 0.45)
        else:
            head = SHOT_76_PEAK_HEAD - (SHOT_76_PEAK_HEAD - 10.0) * (
                (along - 0.45) / 0.55
            )
        if index == peak_at:
            head = SHOT_76_PEAK_HEAD
        # Rise to 1.29 bar over 2 s, hold, then fall back over 12 s.
        if 100 <= index <= 120:
            boiler = 1.20 + (SHOT_76_PEAK_BOILER - 1.20) * ((index - 100) / 20)
        elif 120 < index <= 140:
            boiler = SHOT_76_PEAK_BOILER
        elif 140 < index <= 260:
            boiler = SHOT_76_PEAK_BOILER - (SHOT_76_PEAK_BOILER - 1.20) * (
                (index - 140) / 120
            )
        else:
            boiler = 1.20
        samples.append((t, head, boiler, flow))
    # Vent. The boiler's smoothed fall has to settle, then the ready
    # state has to hold for the dwell, before the shot is saved.
    last = samples[-1][0]
    for index in range(1, 31):
        samples.append((round(last + index * step, 1), 0.2, 1.20, 0.0))
    return tuple(samples)
