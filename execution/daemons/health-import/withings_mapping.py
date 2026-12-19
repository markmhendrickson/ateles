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

Every field of an API group that mapping uses is checked before anything is
mapped: the group's category, its date and each measure's type, value and
unit must be plain integers (a boolean, numeric string or float is refused).
A user objective (category 2) is skipped and counted, as is a measure of a
type this module does not map; anything unreadable raises
:class:`MappingError`.

Nothing in this module reads a file, the network or the environment.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime, tzinfo
from math import isfinite
from typing import Any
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
        return datetime.fromtimestamp(value, tz=UTC)
    except (TypeError, ValueError, OverflowError):
        raise MappingError("bad epoch timestamp") from None


def _from_csv_time(value: Any, tz: tzinfo) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise MappingError("empty CSV timestamp")
    try:
        parsed = datetime.fromisoformat(text)  # accepts a trailing "Z" on Python 3.11+
    except ValueError:
        raise MappingError("bad CSV timestamp") from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=tz)


def _number(value: Any, field: str) -> float | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        raise MappingError(f"non-numeric value for {field}") from None
    if not isfinite(num):
        raise MappingError(f"non-numeric value for {field}")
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


# ``getmeas`` group categories. Only a real measurement is mapped; a user
# objective (a target weight, say) is skipped and counted, never stored as a
# reading. Any other value is unreadable.
CATEGORY_MEASURE = 1
CATEGORY_OBJECTIVE = 2

# Sane bounds for a group's ``date`` (epoch seconds): 2000-01-01 up to, not
# including, 2100-01-01 UTC. Fixed, so this module never reads a clock.
EARLIEST_EPOCH = 946_684_800
LATEST_EPOCH = 4_102_444_800

# Withings scales a measure's value by 10**unit; documented units are small
# negative powers. A unit outside this range is unreadable, and refusing it
# also keeps the scaling from overflowing a float.
UNIT_RANGE = range(-12, 13)


class SkippedGroup(MappingError):
    """A well-formed group that is not a scale reading (a user objective).

    A subclass of :class:`MappingError`, so a caller that does not count
    skips fails closed rather than mapping the group.
    """


@dataclass
class ApiScaleMapping:
    """Rows mapped from a ``getmeas`` page and what was skipped, by reason."""

    rows: list[dict[str, Any]] = dataclass_field(default_factory=list)
    skipped_groups: Counter[str] = dataclass_field(default_factory=Counter)
    skipped_measures: int = 0


def _group_epoch(value: Any) -> datetime:
    epoch = _integer(value)
    if epoch is None or not EARLIEST_EPOCH <= epoch < LATEST_EPOCH:
        raise MappingError("bad epoch timestamp")
    return _from_epoch(epoch)


def _scaled_number(raw: int, unit: int, field: str) -> float:
    # A large JSON integer can overflow when Python converts it to a float for
    # a negative exponent, before _number gets a chance to check the result.
    try:
        scaled = raw * (10**unit)
    except (ArithmeticError, TypeError, ValueError):
        raise MappingError(f"non-numeric value for {field}") from None
    number = _number(scaled, field)
    if number is None:
        raise MappingError(f"non-numeric value for {field}")
    return number


def _scale_fields(group: Any) -> tuple[datetime, dict[str, Any], int]:
    """Validate every field of one ``getmeas`` group that mapping uses.

    Returns the reading's moment, its mapped fields and how many measures of
    an unknown type were skipped. Raises :class:`SkippedGroup` for a user
    objective and :class:`MappingError` for anything unreadable.
    """
    if not isinstance(group, Mapping):
        raise MappingError("scale group not an object")
    # Withings documents category as an integer; a boolean, a numeric string,
    # a float, null or an absent key is unreadable, not a measurement.
    category = _integer(group.get("category"))
    if category not in (CATEGORY_MEASURE, CATEGORY_OBJECTIVE):
        raise MappingError("bad scale group category")
    moment = _group_epoch(group.get("date"))
    # Only a present, empty measures list is an empty group; any other
    # unreadable shape fails the run so the checkpoint cannot pass it.
    measures = group.get("measures")
    if not isinstance(measures, list):
        raise MappingError("scale group measures missing or not a list")
    fields: dict[str, Any] = {}
    unknown = 0
    for measure in measures:
        if not isinstance(measure, Mapping):
            raise MappingError("scale measure not an object")
        # Withings documents type, value and unit as integers; anything else,
        # a boolean or a numeric string included, is unreadable. All three are
        # checked before the type decides whether the measure is mapped.
        kind, raw, unit = (_integer(measure.get(k)) for k in ("type", "value", "unit"))
        if kind is None or raw is None or unit is None or unit not in UNIT_RANGE:
            raise MappingError("bad scale measure")
        name = MEASURE_TYPES.get(kind)
        value = _scaled_number(raw, unit, name or "scale measure")
        if name is None:
            unknown += 1  # a type this module does not map; counted, not stored
            continue
        fields[name] = value
    if category == CATEGORY_OBJECTIVE:
        raise SkippedGroup("objective group")
    return moment, fields, unknown


def scale_from_api(group: Mapping[str, Any], tz: tzinfo) -> list[dict[str, Any]]:
    """Rows for one ``getmeas`` group.

    Raises :class:`SkippedGroup` for a user objective and :class:`MappingError`
    for an unreadable group; measures of an unknown type are left out. Use
    :func:`scale_from_api_groups` to map a page and count what was skipped.
    """
    moment, fields, _unknown = _scale_fields(group)
    return _scale_rows(moment, fields, tz)


def scale_from_api_groups(groups: Any, tz: tzinfo) -> ApiScaleMapping:
    """Map every group of a ``getmeas`` page, skipping and counting non-readings.

    A user objective is skipped and counted by reason; a measure of an unknown
    type is skipped and counted. Anything unreadable raises
    :class:`MappingError`, so nothing from the page is mapped.
    """
    # Absent is unreadable, not "no readings".
    if not isinstance(groups, list):
        raise MappingError("scale groups missing or not a list")
    result = ApiScaleMapping()
    for group in groups:
        try:
            moment, fields, unknown = _scale_fields(group)
        except SkippedGroup as skip:
            result.skipped_groups[str(skip)] += 1
            continue
        result.skipped_measures += unknown
        result.rows.extend(_scale_rows(moment, fields, tz))
    return result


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
