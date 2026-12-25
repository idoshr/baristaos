"""Usage stats and the CSV export, worked out from the saved shots.

Both take the summaries ``ShotHistory.list_payload`` serves, so they read
the same on SQLite and on the JSON log, and neither one stores anything.
"""

import csv
import io
import re
from datetime import date, timedelta
from typing import Iterable, Optional

from baristaos.shot_history import _finite_float, _local_day

# How far back the counts go, today and this week included.
DAYS = 7
WEEKS = 8

# The served summary keys, in column order. The curves are left out.
CSV_COLUMNS = (
    "id",
    "started_at",
    "seconds",
    "ml",
    "peak_head_bar",
    "peak_boiler_bar",
    "peak_flow_mls",
    "dose",
    "bean",
    "grind",
    "note",
    "rating",
    "bean_bag_id",
    "clock_synced",
    "simulated",
    "volume_suspect",
    "possible_channeling",
    "channeling_at",
)

# A cell starting with one of these is run as a formula by a spreadsheet.
_FORMULA_STARTS = ("=", "+", "-", "@")
# Half of a character. JSON can carry one, UTF-8 can't encode it.
_SURROGATE = re.compile("[\ud800-\udfff]")


def _average(total: float, count: int) -> Optional[float]:
    return round(total / count, 1) if count else None


def usage_stats(shots: Iterable[dict], today: date) -> dict:
    """Shots per day and week, water used, and the average time and volume.

    ``today`` is the local date. Days are local days and weeks start on
    Monday. Both lists run oldest first and include the empty ones. A shot
    dated outside them, such as one from before the clock was set, still
    counts in the totals. As in today's tally, a volume that is not
    plausible for an espresso is left out of the water and of the average
    volume; ``suspect_shots`` says how many were.
    """
    this_week = today - timedelta(days=today.weekday())
    days = {today - timedelta(days=back): 0 for back in reversed(range(DAYS))}
    weeks = {this_week - timedelta(weeks=back): 0 for back in reversed(range(WEEKS))}
    count = suspect = 0
    seconds = water = 0.0
    for shot in shots:
        count += 1
        seconds += shot["seconds"]
        if shot["volume_suspect"]:
            suspect += 1
        else:
            water += shot["ml"]
        stamp = _local_day(shot["started_at"])
        if stamp is None:
            continue
        day = date(*stamp)
        if day in days:
            days[day] += 1
        week = day - timedelta(days=day.weekday())
        if week in weeks:
            weeks[week] += 1
    return {
        "count": count,
        "water_ml": round(water, 1),
        "suspect_shots": suspect,
        "average_seconds": _average(seconds, count),
        "average_ml": _average(water, count - suspect),
        "days": [{"date": day.isoformat(), "shots": n} for day, n in days.items()],
        "weeks": [{"start": day.isoformat(), "shots": n} for day, n in weeks.items()],
    }


def _cell(value):
    """One CSV value. None is empty, and a flag is ``true`` or ``false``.

    Text a spreadsheet would run as a formula gets a leading apostrophe.
    Anyone on the network can name a bean, and the file is opened on
    someone's computer. A plain number, such as a grind of -2, stays as is.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if (
        isinstance(value, str)
        and value.startswith(_FORMULA_STARTS)
        and _finite_float(value) is None
    ):
        return "'" + value
    return value


def shots_csv(shots: Iterable[dict]) -> bytes:
    """A header row, then one row per summary, in the order given.

    UTF-8 with a byte order mark: without it Excel misreads a bean name
    that isn't plain ASCII. A lone surrogate in saved text becomes U+FFFD,
    so one bad note doesn't stop the download.
    """
    out = io.StringIO(newline="")
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for shot in shots:
        writer.writerow([_cell(shot.get(name)) for name in CSV_COLUMNS])
    return _SURROGATE.sub("\ufffd", out.getvalue()).encode("utf-8-sig")
