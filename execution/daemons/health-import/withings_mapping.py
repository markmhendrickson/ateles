"""Map Withings data to Neotoma record rows, from either the live API or the CSV export.

The one-off import read the Withings CSV export; this daily job reads the
live Public API, which names fields differently. Both shapes go through the
builders here so that the same reading gives the SAME ``record_key`` and the
same field values whichever way it arrived. That is what lets the daily job
skip rows the one-off import already wrote.

This module maps scale readings only. Workouts and sleep are not imported by
the daily job yet.

Identity (carried over from the one-off import, in the shape it STORED):

    daily_health_summary   record_key  withings:other:<clock>   (one per scale reading)
    body_measurement       no record_key; identity is the canonical name
                           body_measurement:<source>|<measurement_kind>|<measured_at>
                           with measurement_kind "scale" for scale readings

``<clock>`` and a scale ``measured_at`` are the local wall clock with a space
and no offset (``YYYY-MM-DD HH:MM:SS``), written by :func:`clock_timestamp`.
"Local" is the one timezone the caller passes in (the job's timezone setting);
this module never guesses one. Change the format there and only there.

The one exception is the hour a daylight-saving change repeats: the same wall
clock names two instants there. The first occurrence keeps the plain clock,
which is the stamp the one-off CSV import stored (its export times carry no
offset, so they resolve to the first occurrence); that is the explicit match
path for rows it already wrote. The second occurrence appends its UTC offset
(``YYYY-MM-DD HH:MM:SS+01:00``), so two separate readings in that hour keep
two identities instead of merging into one.

Nothing in this module reads a file, the network or the environment.
"""

from __future__ import annotations

from datetime import datetime, timezone, tzinfo
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SOURCE = "withings"

SUMMARY = "daily_health_summary"
BODY = "body_measurement"

RECORD_TYPES = (SUMMARY, BODY)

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


class MappingError(ValueError):
    """A record could not be mapped. The message never carries a reading."""


# ── shared normalisation ─────────────────────────────────────────────────────


def clock_timestamp(moment: datetime, tz: tzinfo) -> str:
    """Scale stamps: local wall clock in ``tz``, space separator, seconds, no offset.

    The second occurrence of a repeated daylight-saving hour carries its UTC
    offset as well, so it never collides with the first (see module docstring).
    """
    if moment.tzinfo is None:
        raise MappingError("naive timestamp reached clock_timestamp")
    local = moment.astimezone(tz)
    clock = local.strftime("%Y-%m-%d %H:%M:%S")
    if local.fold and local.utcoffset() != local.replace(fold=0).utcoffset():
        clock += local.isoformat()[19:]  # "+HH:MM", the offset only
    return clock


def _integer(value: Any) -> int | None:
    """``value`` when it is a JSON integer, else None. ``bool`` is an ``int`` in Python; it is refused."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _from_epoch(value: Any) -> datetime:
    if _integer(value) is None:
        raise MappingError("bad epoch timestamp")
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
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


def _number(value: Any, field: str) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise MappingError(f"non-numeric value for {field}") from None
    return round(num, 3)


def _clean(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


def summary_date(row: Mapping[str, Any]) -> str:
    """The local day a row belongs to (the watermark unit)."""
    return str(row.get("measured_at"))[:10]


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


# ── builder (both sources end here) ──────────────────────────────────────────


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
        # Withings documents type, value and unit as integers; anything else,
        # a boolean or a numeric string included, is unreadable.
        kind, raw, unit = (_integer(measure.get(k)) for k in ("type", "value", "unit"))
        if kind is None:
            raise MappingError("bad scale measure type")
        name = MEASURE_TYPES.get(kind)
        if name is None:
            continue
        if raw is None or unit is None:
            raise MappingError("bad scale measure")
        fields[name] = _number(raw * (10**unit), name)
    return _scale_rows(_from_epoch(group.get("date")), fields, tz)


# ── CSV export shapes ────────────────────────────────────────────────────────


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
