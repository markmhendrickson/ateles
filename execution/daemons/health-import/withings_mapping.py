"""Map Withings data to Neotoma record rows, from either the live API or the CSV export.

The one-off import read the Withings CSV export; this daily job reads the
live Public API, which names fields differently. Both shapes go through the
builders here so that the same reading gives the SAME ``record_key`` and the
same field values whichever way it arrived. That is what lets the daily job
skip rows the one-off import already wrote.

Identity (carried over from the one-off import, in the shape it STORED):

    exercise_activity      record_key  withings:activity:<from>|<to>|<type>
    sleep_night            record_key  withings:sleep:<from>|<to>
    daily_health_summary   record_key  withings:other:<clock>   (one per scale reading)
    body_measurement       no record_key; identity is the canonical name
                           body_measurement:<source>|<measurement_kind>|<measured_at>
                           with measurement_kind "scale" for scale readings

``<from>`` and ``<to>`` are local ISO times with a numeric offset
(``YYYY-MM-DDTHH:MM:SS+HH:MM``), written by :func:`offset_timestamp`.
``<clock>`` and a scale ``measured_at`` are the local wall clock with a space
and no offset (``YYYY-MM-DD HH:MM:SS``), written by :func:`clock_timestamp`.
"Local" is the one timezone the caller passes in (the job's timezone setting);
this module never guesses one. Change either format there and only there.

Nothing in this module reads a file, the network or the environment.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone, tzinfo
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SOURCE = "withings"

EXERCISE = "exercise_activity"
SLEEP = "sleep_night"
SUMMARY = "daily_health_summary"
BODY = "body_measurement"

RECORD_TYPES = (EXERCISE, SLEEP, SUMMARY, BODY)

# Withings workout category ids (Public API ``getworkouts``) to the activity
# names the CSV export writes in its "Activity type" column.
WORKOUT_CATEGORIES: dict[int, str] = {
    1: "Walk",
    2: "Run",
    3: "Hiking",
    4: "Skating",
    5: "BMX",
    6: "Bicycling",
    7: "Swimming",
    8: "Surfing",
    9: "Kitesurfing",
    10: "Windsurfing",
    11: "Bodyboard",
    12: "Tennis",
    13: "Table tennis",
    14: "Squash",
    15: "Badminton",
    16: "Lift weights",
    17: "Calisthenics",
    18: "Elliptical",
    19: "Pilates",
    20: "Basket-ball",
    21: "Soccer",
    22: "Football",
    23: "Rugby",
    24: "Volley-ball",
    25: "Waterpolo",
    26: "Horse riding",
    27: "Golf",
    28: "Yoga",
    29: "Dancing",
    30: "Boxing",
    31: "Fencing",
    32: "Wrestling",
    33: "Martial arts",
    34: "Skiing",
    35: "Snowboarding",
    36: "Other",
    128: "No activity",
    187: "Rowing",
    188: "Zumba",
    191: "Baseball",
    192: "Handball",
    193: "Hockey",
    194: "Ice hockey",
    195: "Climbing",
    196: "Ice skating",
    272: "Multi-sport",
    306: "Indoor walk",
    307: "Indoor running",
    308: "Indoor cycling",
}

# Scale measure type ids (``getmeas``) to output field names.
MEASURE_TYPES: dict[int, str] = {
    1: "weight_kg",
    8: "fat_mass_kg",
    76: "muscle_mass_kg",
    77: "hydration_kg",
    88: "bone_mass_kg",
}

# weight.csv column to the same field names.
WEIGHT_CSV_COLUMNS: dict[str, str] = {
    "Weight (kg)": "weight_kg",
    "Fat mass (kg)": "fat_mass_kg",
    "Muscle mass (kg)": "muscle_mass_kg",
    "Hydration (kg)": "hydration_kg",
    "Bone mass (kg)": "bone_mass_kg",
}

# sleep.csv column -> field, and the getsummary ``data`` key for the same field.
SLEEP_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("light (s)", "lightsleepduration", "light_s"),
    ("deep (s)", "deepsleepduration", "deep_s"),
    ("rem (s)", "remsleepduration", "rem_s"),
    ("awake (s)", "wakeupduration", "awake_s"),
    ("wake up", "wakeupcount", "wakeup_count"),
    ("Duration to sleep (s)", "durationtosleep", "duration_to_sleep_s"),
    ("Duration to wake up (s)", "durationtowakeup", "duration_to_wake_s"),
    ("Snoring (s)", "snoring", "snoring_s"),
    ("Snoring episodes", "snoringepisodecount", "snoring_episodes"),
    ("Average heart rate", "hr_average", "hr_average"),
    ("Heart rate (min)", "hr_min", "hr_min"),
    ("Heart rate (max)", "hr_max", "hr_max"),
)

# getworkouts ``data`` key (the CSV "Data" column carries the same JSON keys)
# -> field.
WORKOUT_FIELDS: dict[str, str] = {
    "calories": "calories",
    "steps": "steps",
    "distance": "distance_m",
    "elevation": "elevation_m",
    "hr_average": "hr_average",
    "hr_min": "hr_min",
    "hr_max": "hr_max",
    "effduration": "duration_s",
}

# Fields that are whole numbers whichever source they came from: the CSV gives
# them as text, the API as numbers.
_INT_FIELDS = frozenset(
    {"light_s", "deep_s", "rem_s", "awake_s", "wakeup_count", "duration_to_sleep_s",
     "duration_to_wake_s", "snoring_s", "snoring_episodes", "hr_average", "hr_min",
     "hr_max", "steps", "duration_s"}
)


class MappingError(ValueError):
    """A record could not be mapped. The message never carries a reading."""


# ── shared normalisation ─────────────────────────────────────────────────────


def offset_timestamp(moment: datetime, tz: tzinfo) -> str:
    """Activity and sleep stamps: local time in ``tz``, ``T``, seconds, numeric offset."""
    if moment.tzinfo is None:
        raise MappingError("naive timestamp reached offset_timestamp")
    return moment.astimezone(tz).isoformat(timespec="seconds")


def clock_timestamp(moment: datetime, tz: tzinfo) -> str:
    """Scale stamps: local wall clock in ``tz``, space separator, seconds, no offset."""
    if moment.tzinfo is None:
        raise MappingError("naive timestamp reached clock_timestamp")
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")


def _from_epoch(value: Any) -> datetime:
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise MappingError("bad epoch timestamp") from None


def _from_csv_time(value: Any, tz: tzinfo) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise MappingError("empty CSV timestamp")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        raise MappingError("bad CSV timestamp") from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=tz)


def _number(value: Any, field: str) -> float | int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise MappingError(f"non-numeric value for {field}") from None
    if field in _INT_FIELDS:
        return int(round(num))
    return round(num, 3)


def _clean(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


def summary_date(row: Mapping[str, Any]) -> str:
    """The local day a row belongs to (the watermark unit)."""
    stamp = row.get("start") or row.get("measured_at")
    return str(stamp)[:10]


# Fields that compose a body_measurement's canonical name, in order.
BODY_IDENTITY_FIELDS = ("source", "measurement_kind", "measured_at")
SCALE_KIND = "scale"


def identity(row: Mapping[str, Any]) -> str:
    """The value that identifies a stored row of its type.

    ``record_key`` for every type that has one; for body_measurement, which has
    none, the canonical name Neotoma composes from its identity fields.
    """
    if row.get("entity_type") == BODY:
        return canonical_name(row)
    return str(row["record_key"])


def canonical_name(row: Mapping[str, Any]) -> str:
    parts = [row.get(name) for name in BODY_IDENTITY_FIELDS]
    if any(not isinstance(p, str) or not p for p in parts):
        raise MappingError("body measurement without its identity fields")
    return f"{BODY}:" + "|".join(parts)  # type: ignore[arg-type]


# ── builders (one per record type; both sources end here) ────────────────────


def _activity_row(
    start: datetime, end: datetime, activity: str, data: Mapping[str, Any], tz: tzinfo
) -> dict[str, Any]:
    s, e = offset_timestamp(start, tz), offset_timestamp(end, tz)
    fields = {WORKOUT_FIELDS[k]: _number(v, WORKOUT_FIELDS[k]) for k, v in data.items() if k in WORKOUT_FIELDS}
    return {
        "entity_type": EXERCISE,
        "record_key": f"withings:activity:{s}|{e}|{activity}",
        "source": SOURCE,
        "start": s,
        "end": e,
        "activity_type": activity,
        **_clean(fields),
    }


def _sleep_row(start: datetime, end: datetime, fields: Mapping[str, Any], tz: tzinfo) -> dict[str, Any]:
    s, e = offset_timestamp(start, tz), offset_timestamp(end, tz)
    return {
        "entity_type": SLEEP,
        "record_key": f"withings:sleep:{s}|{e}",
        "source": SOURCE,
        "start": s,
        "end": e,
        **_clean(fields),
    }


def _scale_rows(moment: datetime, fields: Mapping[str, Any], tz: tzinfo) -> list[dict[str, Any]]:
    t = clock_timestamp(moment, tz)
    values = _clean(fields)
    if not values:
        return []
    return [
        {"entity_type": SUMMARY, "record_key": f"withings:other:{t}", "source": SOURCE, "measured_at": t,
         **values},
        # No record_key: a body_measurement is identified by its canonical name.
        {"entity_type": BODY, "source": SOURCE, "measurement_kind": SCALE_KIND, "measured_at": t, **values},
    ]


# ── live API shapes ──────────────────────────────────────────────────────────


def activity_from_api(workout: Mapping[str, Any], tz: tzinfo) -> dict[str, Any]:
    category = workout.get("category")
    try:
        activity = WORKOUT_CATEGORIES[int(category)]
    except (TypeError, ValueError, KeyError):
        activity = f"category-{category}"
    return _activity_row(
        _from_epoch(workout.get("startdate")),
        _from_epoch(workout.get("enddate")),
        activity,
        workout.get("data") or {},
        tz,
    )


def sleep_from_api(series: Mapping[str, Any], tz: tzinfo) -> dict[str, Any]:
    data = series.get("data") or {}
    fields = {out: _number(data.get(api_key), out) for _, api_key, out in SLEEP_FIELDS}
    return _sleep_row(_from_epoch(series.get("startdate")), _from_epoch(series.get("enddate")), fields, tz)


def scale_from_api(group: Mapping[str, Any], tz: tzinfo) -> list[dict[str, Any]]:
    # Only a present, empty measures list is an empty group; any other
    # unreadable shape fails the run so the checkpoint cannot pass it.
    if not isinstance(group, Mapping):
        raise MappingError("scale group not an object")
    measures = group.get("measures")
    if not isinstance(measures, list):
        raise MappingError("scale group measures missing or not a list")
    fields: dict[str, Any] = {}
    for measure in measures:
        if not isinstance(measure, Mapping):
            raise MappingError("scale measure not an object")
        name = MEASURE_TYPES.get(measure.get("type"))
        if name is None:
            continue
        try:
            value = int(measure["value"]) * (10 ** int(measure["unit"]))
        except (KeyError, TypeError, ValueError):
            raise MappingError("bad scale measure") from None
        fields[name] = _number(value, name)
    return _scale_rows(_from_epoch(group.get("date")), fields, tz)


# ── CSV export shapes ────────────────────────────────────────────────────────


def activity_from_csv(row: Mapping[str, Any], tz: tzinfo) -> dict[str, Any]:
    raw = row.get("Data") or "{}"
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except ValueError:
        raise MappingError("bad activity Data column") from None
    return _activity_row(
        _from_csv_time(row.get("from"), tz),
        _from_csv_time(row.get("to"), tz),
        str(row.get("Activity type") or "").strip(),
        data,
        tz,
    )


def sleep_from_csv(row: Mapping[str, Any], tz: tzinfo) -> dict[str, Any]:
    fields = {out: _number(row.get(col), out) for col, _, out in SLEEP_FIELDS}
    return _sleep_row(_from_csv_time(row.get("from"), tz), _from_csv_time(row.get("to"), tz), fields, tz)


def scale_from_csv(row: Mapping[str, Any], tz: tzinfo) -> list[dict[str, Any]]:
    fields = {out: _number(row.get(col), out) for col, out in WEIGHT_CSV_COLUMNS.items()}
    return _scale_rows(_from_csv_time(row.get("Date"), tz), fields, tz)


def zone(name: str) -> tzinfo:
    """A timezone by IANA name. No default: an absent or unknown name is an error."""
    if not name:
        raise MappingError("no timezone given")
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        raise MappingError("unknown timezone") from None
