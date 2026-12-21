"""Tests for the pure Withings mapping (execution/daemons/health-import/withings_mapping.py).

They live here, not beside the module, so the existing ``execution/scripts``
CI step runs them. The module's folder name has a hyphen, so it is loaded by
file path. Only the mapping is exercised; nothing here imports the daily job.

Every reading here is synthetic and generated in this file.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO_ROOT / "execution" / "daemons" / "health-import" / "withings_mapping.py"


def _load() -> ModuleType:
    name = "withings_mapping"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


wm = _load()

TZ = wm.zone("Europe/Berlin")  # any zone with a daylight-saving change works
DATE = 1773900000  # 2026-03-19, synthetic


def _epoch(dt: datetime) -> int:
    return int(dt.timestamp())


def _group(**overrides: Any) -> dict[str, Any]:
    group: dict[str, Any] = {"date": DATE, "category": 1, "measures": [{"type": 1, "value": 70000, "unit": -3}]}
    group.update(overrides)
    return group


def _measure(**overrides: Any) -> dict[str, Any]:
    measure: dict[str, Any] = {"type": 1, "value": 70000, "unit": -3}
    measure.update(overrides)
    return measure


def _without(mapping: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in mapping.items() if k != key}


# ── mapping: key parity between the live API and the CSV export ─────────────


def test_api_and_csv_give_same_keys_and_values_for_overlapping_data():
    api_scale = {
        "date": _epoch(datetime(2026, 3, 1, 6, 30, tzinfo=UTC)),
        "category": 1,
        "measures": [{"type": 1, "value": 72350, "unit": -3}, {"type": 8, "value": 1510, "unit": -2},
                     {"type": 88, "value": 31, "unit": -1}],
    }
    # weight.csv writes local wall-clock time with no offset.
    csv_scale = {"Date": "2026-03-01 07:30:00", "Weight (kg)": "72.35", "Fat mass (kg)": "15.1",
                 "Bone mass (kg)": "3.1", "Muscle mass (kg)": ""}
    api_rows, csv_rows = wm.scale_from_api(api_scale, TZ), wm.scale_from_csv(csv_scale, TZ)
    assert api_rows == csv_rows
    assert [r["entity_type"] for r in api_rows] == [wm.SUMMARY, wm.BODY]


def test_record_key_formats():
    rows = wm.scale_from_api(_group(), TZ)
    by_type = {r["entity_type"]: r for r in rows}
    assert set(by_type) == {wm.SUMMARY, wm.BODY}
    assert by_type[wm.SUMMARY]["record_key"].startswith("withings:other:")
    body = by_type[wm.BODY]
    assert "record_key" not in body
    assert body["measurement_kind"] == "scale" and body["source"] == "withings"
    assert wm.identity(body) == f"body_measurement:withings|scale|{body['measured_at']}"


# ── identity is built in exactly the shape the one-off import stored ────────


def _local(stamp: str) -> int:
    """Epoch of a stored wall-clock stamp (no offset) in the test zone."""
    return int(datetime.fromisoformat(stamp).replace(tzinfo=TZ).timestamp())


# Synthetic stored values; the second and third cross a daylight-saving change.
STORED_SCALE_CLOCK = ["2026-01-10 07:30:00", "2026-03-29 03:30:00", "2026-10-25 07:30:00"]


@pytest.mark.parametrize("clock", STORED_SCALE_CLOCK)
def test_scale_key_and_canonical_name_round_trip_from_stored_shape(clock):
    summary, body = wm.scale_from_api(_group(date=_local(clock)), TZ)
    assert summary["record_key"] == f"withings:other:{clock}"
    assert wm.identity(body) == f"body_measurement:withings|scale|{clock}"
    assert body["measured_at"] == clock and body["weight_kg"] == 70.0


REPEATED_HOUR = [datetime(2026, 10, 25, 0, 30, tzinfo=UTC),  # 02:30 summer time
                 datetime(2026, 10, 25, 1, 30, tzinfo=UTC)]  # 02:30 again, winter time


def test_two_readings_in_the_repeated_daylight_saving_hour_keep_two_identities():
    groups = [_group(date=_epoch(m), measures=[{"type": 1, "value": 70000 + i, "unit": -3}])
              for i, m in enumerate(REPEATED_HOUR)]
    rows = wm.scale_from_api_groups(groups, TZ).rows
    first, second = rows[:2], rows[2:]
    # The first occurrence keeps the stored plain clock; the second carries its offset.
    assert first[0]["record_key"] == "withings:other:2026-10-25 02:30:00"
    assert second[0]["record_key"] == "withings:other:2026-10-25 02:30:00+01:00"
    assert wm.identity(second[1]) == "body_measurement:withings|scale|2026-10-25 02:30:00+01:00"
    assert wm.summary_date(second[1]) == "2026-10-25"
    assert len({(r["entity_type"], wm.identity(r)) for r in rows}) == 4, "a separate reading was merged away"


def test_csv_reading_in_the_repeated_hour_matches_the_first_occurrence():
    # The CSV export has no offset; the one-off import stored the plain clock.
    csv_rows = wm.scale_from_csv({"Date": "2026-10-25 02:30:00", "Weight (kg)": "70"}, TZ)
    api_rows = wm.scale_from_api(_group(date=_epoch(REPEATED_HOUR[0])), TZ)
    assert [wm.identity(r) for r in csv_rows] == [wm.identity(r) for r in api_rows]


# ── strict validation of every field an API group uses ──────────────────────

# One bad value per field. Withings documents each as an integer; Python would
# convert every one of these silently.
BAD_INTEGERS = {"a boolean": True, "a numeric string": "1", "a float": 1.0, "null": None}

UNREADABLE_GROUPS: dict[str, Any] = {
    "group not an object": "group",
    "measures missing": _without(_group(), "measures"),
    "measures null": _group(measures=None),
    "measures not a list": _group(measures={"type": 1, "value": 7, "unit": 0}),
    "measure not an object": _group(measures=["weight"]),
    # category: only the integer 1 is a measurement
    **{f"category {label}": _group(category=bad) for label, bad in BAD_INTEGERS.items()},
    "category false": _group(category=False),
    "category missing": _without(_group(), "category"),
    "category unknown integer": _group(category=3),
    # date: a strict integer in a sane range
    **{f"date {label}": _group(date=bad) for label, bad in BAD_INTEGERS.items()},
    "date a numeric epoch string": _group(date=str(DATE)),
    "date a float epoch": _group(date=float(DATE)),
    "date missing": _without(_group(), "date"),
    "date zero": _group(date=0),
    "date negative": _group(date=-1),
    "date before 2000": _group(date=wm.EARLIEST_EPOCH - 1),
    "date from 2100": _group(date=wm.LATEST_EPOCH),
    "date out of any range": _group(date=10**20),
    # unit: a power of ten Withings could plausibly send; a huge one would overflow
    "measure unit far too large": _group(measures=[_measure(value=1, unit=400)]),
    "measure unit far too small": _group(measures=[_measure(value=1, unit=-400)]),
}
for _field in ("type", "value", "unit"):
    for _label, _bad in BAD_INTEGERS.items():
        UNREADABLE_GROUPS[f"measure {_field} {_label}"] = _group(measures=[_measure(**{_field: _bad})])
    UNREADABLE_GROUPS[f"measure {_field} missing"] = _group(measures=[_without(_measure(), _field)])
    # A bad value on a measure of an unknown type is still unreadable.
    if _field != "type":
        UNREADABLE_GROUPS[f"unknown-type measure {_field} a numeric string"] = _group(
            measures=[_measure(), _measure(type=999, **{_field: "1"})])


@pytest.mark.parametrize("group", UNREADABLE_GROUPS.values(), ids=UNREADABLE_GROUPS.keys())
def test_unreadable_measure_group_raises_a_mapping_error(group):
    with pytest.raises(wm.MappingError) as raised:
        wm.scale_from_api(group, TZ)
    assert not isinstance(raised.value, wm.SkippedGroup)


@pytest.mark.parametrize("group", UNREADABLE_GROUPS.values(), ids=UNREADABLE_GROUPS.keys())
def test_unreadable_group_in_a_page_maps_nothing(group):
    with pytest.raises(wm.MappingError) as raised:
        wm.scale_from_api_groups([_group(), group], TZ)
    assert not isinstance(raised.value, wm.SkippedGroup)


UNREADABLE_OBJECTIVES = {
    "date missing": _without(_group(category=wm.CATEGORY_OBJECTIVE), "date"),
    "date malformed": _group(category=wm.CATEGORY_OBJECTIVE, date="yesterday"),
    "measures missing": _without(_group(category=wm.CATEGORY_OBJECTIVE), "measures"),
    "measures malformed": _group(category=wm.CATEGORY_OBJECTIVE, measures={}),
    "measure malformed": _group(category=wm.CATEGORY_OBJECTIVE, measures=[_measure(value=None)]),
    "unknown measure malformed": _group(category=wm.CATEGORY_OBJECTIVE,
                                         measures=[_measure(type=999, unit="0")]),
    "measure overflows": _group(category=wm.CATEGORY_OBJECTIVE,
                                measures=[_measure(value=10**400)]),
}


@pytest.mark.parametrize("group", UNREADABLE_OBJECTIVES.values(), ids=UNREADABLE_OBJECTIVES.keys())
def test_unreadable_objective_fails_the_whole_page(group):
    with pytest.raises(wm.MappingError) as raised:
        wm.scale_from_api_groups([_group(), group], TZ)
    assert not isinstance(raised.value, wm.SkippedGroup)


BAD_NUMERIC_MEASURES = {
    "raw integer overflows scaling": _measure(value=10**400),
    "unknown type raw integer overflows scaling": _measure(type=999, value=10**400),
    "unit far too large": _measure(unit=10**400),
    "unit boolean": _measure(unit=True),
    "unit NaN": _measure(unit=float("nan")),
    "unit numeric string": _measure(unit="-3"),
    "unit null": _measure(unit=None),
    "unit nested list": _measure(unit=[-3]),
    "value boolean": _measure(value=True),
    "value NaN": _measure(value=float("nan")),
    "value numeric string": _measure(value="70000"),
    "value null": _measure(value=None),
    "value nested list": _measure(value=[70000]),
}


@pytest.mark.parametrize("measure", BAD_NUMERIC_MEASURES.values(), ids=BAD_NUMERIC_MEASURES.keys())
def test_bad_numeric_measure_fails_the_page_with_only_mapping_error(measure):
    with pytest.raises(wm.MappingError) as raised:
        wm.scale_from_api_groups([_group(), _group(measures=[measure])], TZ)
    assert type(raised.value) is wm.MappingError


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_nonfinite_csv_measure_is_a_mapping_error(value):
    with pytest.raises(wm.MappingError):
        wm.scale_from_csv({"Date": "2026-03-19 07:00:00", "Weight (kg)": value}, TZ)


def test_objective_group_is_never_mapped_as_a_reading():
    with pytest.raises(wm.SkippedGroup):
        wm.scale_from_api(_group(category=wm.CATEGORY_OBJECTIVE), TZ)


def test_objective_group_in_a_page_is_skipped_and_counted():
    real = _group(measures=[{"type": 1, "value": 72000, "unit": -3}])
    objective = _group(date=DATE + 60, category=wm.CATEGORY_OBJECTIVE,
                       measures=[{"type": 1, "value": 65000, "unit": -3}])
    result = wm.scale_from_api_groups([real, objective, objective], TZ)
    assert [r["weight_kg"] for r in result.rows] == [72.0, 72.0]  # summary and body of the real reading
    assert sum(result.skipped_groups.values()) == 2
    assert 65.0 not in {r.get("weight_kg") for r in result.rows}


def test_skipped_group_is_a_mapping_error():
    # A caller that only catches MappingError still refuses an objective.
    assert issubclass(wm.SkippedGroup, wm.MappingError)


def test_unknown_measure_type_is_skipped_and_counted_not_mapped():
    group = _group(measures=[_measure(), _measure(type=999, value=5, unit=0), _measure(type=11, value=60, unit=0)])
    result = wm.scale_from_api_groups([group], TZ)
    assert result.skipped_measures == 2
    for row in result.rows:
        assert set(row) - {"entity_type", "record_key", "source", "measurement_kind", "measured_at"} == {"weight_kg"}


def test_known_types_map_to_their_fields():
    measures = [{"type": t, "value": 1000 + t, "unit": -2} for t in wm.MEASURE_TYPES]
    body = wm.scale_from_api(_group(measures=measures), TZ)[1]
    for kind, name in wm.MEASURE_TYPES.items():
        assert body[name] == round((1000 + kind) / 100, 3)


def test_date_bounds_are_inclusive_at_the_start_and_exclusive_at_the_end():
    assert wm.scale_from_api(_group(date=wm.EARLIEST_EPOCH), TZ)
    assert wm.scale_from_api(_group(date=wm.LATEST_EPOCH - 1), TZ)


def test_page_that_is_not_a_list_is_unreadable():
    for page in (None, {}, "groups"):
        with pytest.raises(wm.MappingError):
            wm.scale_from_api_groups(page, TZ)


def test_measure_group_with_an_empty_measures_list_is_empty():
    assert wm.scale_from_api(_group(measures=[]), TZ) == []
    result = wm.scale_from_api_groups([_group(measures=[])], TZ)
    assert result.rows == [] and not result.skipped_groups and result.skipped_measures == 0


def test_mapping_error_message_carries_no_reading():
    with pytest.raises(wm.MappingError) as raised:
        wm.scale_from_api(_group(measures=[_measure(value="71234")]), TZ)
    assert "71234" not in str(raised.value)


def test_zone_has_no_default():
    for name in ("", "Not/AZone"):
        with pytest.raises(wm.MappingError):
            wm.zone(name)


# ── workouts and sleep ───────────────────────────────────────────────────────


def _offset(stamp: str) -> int:
    return int(datetime.fromisoformat(stamp).timestamp())


def test_api_and_csv_give_same_keys_and_values_for_overlapping_workouts_and_nights():
    start = datetime(2026, 3, 1, 7, 0, tzinfo=UTC)  # 08:00 local (UTC+1 in winter)
    api_workout = {
        "category": 1,
        "startdate": _epoch(start),
        "enddate": _epoch(start.replace(minute=45)),
        "data": {"calories": 120.5, "steps": 4100, "distance": 3200.0, "unknown_field": 7},
    }
    csv_workout = {
        "from": "2026-03-01T08:00:00+01:00",
        "to": "2026-03-01T08:45:00+01:00",
        "Activity type": "Walk",
        "Data": json.dumps({"calories": 120.5, "steps": 4100, "distance": 3200}),
    }
    assert wm.activity_from_api(api_workout, TZ) == wm.activity_from_csv(csv_workout, TZ)

    api_night = {
        "startdate": _epoch(datetime(2026, 2, 28, 22, 30, tzinfo=UTC)),
        "enddate": _epoch(datetime(2026, 3, 1, 6, 15, tzinfo=UTC)),
        "data": {"lightsleepduration": 14400, "deepsleepduration": 5400, "remsleepduration": 6000,
                 "wakeupduration": 900, "wakeupcount": 2, "hr_average": 54, "hr_min": 48, "hr_max": 70},
    }
    csv_night = {
        "from": "2026-02-28T23:30:00+01:00",
        "to": "2026-03-01T07:15:00+01:00",
        "light (s)": "14400", "deep (s)": "5400", "rem (s)": "6000", "awake (s)": "900",
        "wake up": "2", "Average heart rate": "54", "Heart rate (min)": "48", "Heart rate (max)": "70",
        "Snoring (s)": "",
    }
    assert wm.sleep_from_api(api_night, TZ) == wm.sleep_from_csv(csv_night, TZ)


# Synthetic stored values; the second and third of each cross a daylight-saving change.
STORED_ACTIVITY = [
    "withings:activity:2026-01-10T08:00:00+01:00|2026-01-10T08:45:00+01:00|Walk",
    "withings:activity:2026-03-29T01:30:00+01:00|2026-03-29T03:30:00+02:00|Run",
    "withings:activity:2026-10-25T02:30:00+02:00|2026-10-25T02:30:00+01:00|Walk",
]
STORED_SLEEP = [
    "withings:sleep:2026-01-09T23:30:00+01:00|2026-01-10T07:15:00+01:00",
    "withings:sleep:2026-03-28T23:30:00+01:00|2026-03-29T07:15:00+02:00",
    "withings:sleep:2026-10-24T23:30:00+02:00|2026-10-25T07:15:00+01:00",
]


@pytest.mark.parametrize("stored", STORED_ACTIVITY)
def test_activity_key_round_trips_from_stored_shape(stored):
    start, end, activity = stored.removeprefix("withings:activity:").split("|")
    category = {v: k for k, v in wm.WORKOUT_CATEGORIES.items()}[activity]
    workout = {"category": category, "startdate": _offset(start), "enddate": _offset(end), "data": {}}
    assert wm.activity_from_api(workout, TZ)["record_key"] == stored


@pytest.mark.parametrize("stored", STORED_SLEEP)
def test_sleep_key_round_trips_from_stored_shape(stored):
    start, end = stored.removeprefix("withings:sleep:").split("|")
    night = {"startdate": _offset(start), "enddate": _offset(end), "data": {}}
    assert wm.sleep_from_api(night, TZ)["record_key"] == stored


def test_workout_elevation_is_stored_as_floors_climbed_from_either_source():
    # Withings documents getworkouts ``elevation`` as floors climbed, not metres.
    api = wm.activity_from_api(
        {"category": 1, "startdate": DATE, "enddate": DATE + 3600, "data": {"elevation": 12, "steps": 900}}, TZ
    )
    assert api["floors_climbed"] == 12
    assert isinstance(api["floors_climbed"], int)
    assert "elevation_m" not in api
    start, end = api["start"], api["end"]
    csv = wm.activity_from_csv(
        {"from": start, "to": end, "Activity type": api["activity_type"],
         "Data": json.dumps({"elevation": 12.0, "steps": 900})},
        TZ,
    )
    assert csv == api


def test_effective_duration_is_not_mapped():
    row = wm.activity_from_api(
        {"category": 1, "startdate": DATE, "enddate": DATE + 3600, "data": {"effduration": 3000}}, TZ
    )
    assert "duration_s" not in row
    assert "effduration" not in wm.WORKOUT_FIELDS


def test_unknown_workout_category_keeps_its_id_in_the_key():
    workout = {"category": 999, "startdate": DATE, "enddate": DATE + 60, "data": {}}
    assert wm.activity_from_api(workout, TZ)["record_key"].endswith("|category-999")


def _workout(**overrides: Any) -> dict[str, Any]:
    workout: dict[str, Any] = {"category": 1, "startdate": DATE, "enddate": DATE + 3600, "data": {"steps": 10}}
    workout.update(overrides)
    return workout


def _night(**overrides: Any) -> dict[str, Any]:
    night: dict[str, Any] = {"startdate": DATE, "enddate": DATE + 28800, "data": {"hr_average": 55}}
    night.update(overrides)
    return night


# One unreadable shape per case. Each must raise; none may map as "no values".
UNREADABLE_SERIES_RECORDS = {
    "record not an object": lambda make: ["night"],
    "data missing": lambda make: _without(make(), "data"),
    "data null": lambda make: make(data=None),
    "data a list": lambda make: make(data=[["steps", 10]]),
    "data a string": lambda make: make(data="{}"),
    "data a boolean": lambda make: make(data=False),
    "startdate missing": lambda make: _without(make(), "startdate"),
    "startdate a boolean": lambda make: make(startdate=True),
    "startdate a string": lambda make: make(startdate=str(DATE)),
    "enddate a float": lambda make: make(enddate=float(DATE + 60)),
    "enddate before startdate": lambda make: make(enddate=DATE - 1),
    "startdate out of range": lambda make: make(startdate=0),
    "value a boolean": lambda make: make(data={"steps": True, "hr_average": True}),
    "value not numeric": lambda make: make(data={"steps": "many", "hr_average": "fast"}),
}


@pytest.mark.parametrize("case", UNREADABLE_SERIES_RECORDS.values(), ids=UNREADABLE_SERIES_RECORDS.keys())
@pytest.mark.parametrize("builder,make", [(wm.activity_from_api, _workout), (wm.sleep_from_api, _night)],
                         ids=["workout", "night"])
def test_unreadable_workout_or_night_raises_a_mapping_error(case, builder, make):
    with pytest.raises(wm.MappingError):
        builder(case(make), TZ)


@pytest.mark.parametrize("category", list(BAD_INTEGERS.values()) + [...], ids=list(BAD_INTEGERS) + ["missing"])
def test_workout_category_must_be_a_plain_integer(category):
    workout = _without(_workout(), "category") if category is ... else _workout(category=category)
    with pytest.raises(wm.MappingError):
        wm.activity_from_api(workout, TZ)


@pytest.mark.parametrize("records", [None, {"startdate": DATE}, "[]"], ids=["null", "an object", "a string"])
@pytest.mark.parametrize("page_mapper", [wm.activities_from_api, wm.sleeps_from_api], ids=["workouts", "nights"])
def test_workout_or_night_list_that_is_not_a_list_is_unreadable(records, page_mapper):
    with pytest.raises(wm.MappingError):
        page_mapper(records, TZ)


@pytest.mark.parametrize("page_mapper,make", [(wm.activities_from_api, _workout), (wm.sleeps_from_api, _night)],
                         ids=["workouts", "nights"])
def test_one_unreadable_record_maps_nothing_from_the_list(page_mapper, make):
    with pytest.raises(wm.MappingError):
        page_mapper([make(), make(data=None), make()], TZ)


def test_empty_data_container_and_empty_list_are_genuinely_empty():
    assert wm.activities_from_api([], TZ) == [] and wm.sleeps_from_api([], TZ) == []
    row = wm.sleep_from_api(_night(data={}), TZ)
    assert set(row) == {"entity_type", "record_key", "source", "start", "end"}


def test_csv_activity_data_column_that_is_not_an_object_is_unreadable():
    row = {"from": "2026-03-01T08:00:00+01:00", "to": "2026-03-01T08:45:00+01:00",
           "Activity type": "Walk", "Data": "[1, 2]"}
    with pytest.raises(wm.MappingError):
        wm.activity_from_csv(row, TZ)


_ABSENT = object()  # marks a CSV column left out of the row entirely


def _with(row: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    for key, value in overrides.items():
        if value is _ABSENT:
            row.pop(key, None)
        else:
            row[key] = value
    return row


def _csv_activity(**overrides: Any) -> dict[str, Any]:
    return _with({"from": "2026-03-01T08:00:00+01:00", "to": "2026-03-01T08:45:00+01:00",
                  "Activity type": "Walk", "Data": json.dumps({"calories": 10.5, "steps": 100})}, overrides)


def _csv_night(**overrides: Any) -> dict[str, Any]:
    return _with({"from": "2026-02-28T23:30:00+01:00", "to": "2026-03-01T07:15:00+01:00", "wake up": "2"},
                 overrides)


def _csv_weight(**overrides: Any) -> dict[str, Any]:
    return _with({"Date": "2026-03-01 08:00:00", "Weight (kg)": "70.5"}, overrides)


# Each value is judged as given, never after a falsy default has turned it
# into an empty object or an empty string.
_NOT_AN_OBJECT = [_ABSENT, None, "", 0, False, [], "   ", [{"steps": 1}], "Walk", "[1, 2]", "{bad json", 7]
_NOT_AN_OBJECT_IDS = ["missing", "null", "empty-string", "zero", "false", "empty-list", "whitespace", "list",
                      "non-empty-string", "json-list", "bad-json", "number"]


@pytest.mark.parametrize("value", _NOT_AN_OBJECT, ids=_NOT_AN_OBJECT_IDS)
def test_csv_activity_data_that_is_not_an_object_is_refused_not_defaulted(value):
    with pytest.raises(wm.MappingError):
        wm.activity_from_csv(_csv_activity(Data=value), TZ)


@pytest.mark.parametrize("value", [json.dumps({"steps": 100}), {"steps": 100}], ids=["json-text", "parsed-object"])
def test_csv_activity_data_object_is_mapped(value):
    row = wm.activity_from_csv(_csv_activity(Data=value), TZ)
    assert row["steps"] == 100 and row["activity_type"] == "Walk"


def test_csv_activity_data_empty_object_is_genuinely_empty():
    row = wm.activity_from_csv(_csv_activity(Data="{}"), TZ)
    assert set(row) == {"entity_type", "record_key", "source", "start", "end", "activity_type"}


@pytest.mark.parametrize("value", [_ABSENT, None, "", 0, False, [], "   ", ["Walk"], {"name": "Walk"}],
                         ids=["missing", "null", "empty-string", "zero", "false", "empty-list", "whitespace",
                              "list", "object"])
def test_csv_activity_type_missing_or_not_text_is_refused(value):
    with pytest.raises(wm.MappingError):
        wm.activity_from_csv(_csv_activity(**{"Activity type": value}), TZ)


_NOT_A_TIMESTAMP = [_ABSENT, None, "", 0, False, [], "   ", ["2026-03-01T08:00:00+01:00"], "not a time",
                    {"at": "2026-03-01T08:00:00+01:00"}, 20260301]
_NOT_A_TIMESTAMP_IDS = ["missing", "null", "empty-string", "zero", "false", "empty-list", "whitespace", "list",
                        "non-empty-string", "object", "integer-date"]


@pytest.mark.parametrize("value", _NOT_A_TIMESTAMP, ids=_NOT_A_TIMESTAMP_IDS)
@pytest.mark.parametrize("column", ["from", "to"])
def test_csv_activity_timestamp_not_text_is_refused(column, value):
    with pytest.raises(wm.MappingError):
        wm.activity_from_csv(_csv_activity(**{column: value}), TZ)


@pytest.mark.parametrize("value", _NOT_A_TIMESTAMP, ids=_NOT_A_TIMESTAMP_IDS)
@pytest.mark.parametrize("column", ["from", "to"])
def test_csv_sleep_timestamp_not_text_is_refused(column, value):
    with pytest.raises(wm.MappingError):
        wm.sleep_from_csv(_csv_night(**{column: value}), TZ)


@pytest.mark.parametrize("value", _NOT_A_TIMESTAMP, ids=_NOT_A_TIMESTAMP_IDS)
def test_csv_scale_date_not_text_is_refused(value):
    with pytest.raises(wm.MappingError):
        wm.scale_from_csv(_csv_weight(Date=value), TZ)


def test_csv_rows_with_text_timestamps_still_map():
    assert wm.activity_from_csv(_csv_activity(), TZ)["activity_type"] == "Walk"
    assert wm.sleep_from_csv(_csv_night(), TZ)["wakeup_count"] == 2
    assert wm.scale_from_csv(_csv_weight(), TZ)
