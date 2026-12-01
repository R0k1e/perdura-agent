from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from perdura.abi.temporal import (
    admit_duration_seconds,
    admit_instant_datetime,
    admit_instant_epoch_seconds,
    drop_explicit_utc_offset,
    render_iso_timestamp,
)
from perdura.infra.temporal import (
    datetime_to_timestamp,
    normalize_datetime_for_agent,
    project_local_date,
    render_clock_time,
    render_compact_timestamp,
    render_observation_timestamp,
    render_utc_iso_timestamp,
    start_of_local_day_timestamp,
    timestamp_to_datetime,
    timestamp_to_utc_datetime,
)


def test_render_clock_time_uses_explicit_timezone() -> None:
    timestamp = render_clock_time(
        datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Shanghai",
    )

    assert timestamp == "08:00:00"


def test_render_observation_timestamp_uses_explicit_timezone() -> None:
    timestamp = render_observation_timestamp(
        datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Shanghai",
    )

    assert timestamp == "Sun 2026-06-07 08:00:00 CST"


def test_normalize_datetime_for_agent_converts_aware_datetime() -> None:
    now_utc = datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC)

    normalized = normalize_datetime_for_agent(
        now_utc,
        timezone_name="Asia/Kolkata",
    )

    assert normalized.isoformat() == "2026-06-07T05:30:00+05:30"


def test_normalize_datetime_for_agent_interprets_naive_datetime_as_utc() -> None:
    naive_value = datetime(2026, 6, 7, 8, 0, 0)

    normalized = normalize_datetime_for_agent(
        naive_value,
        timezone_name="UTC",
    )

    expected = naive_value.replace(tzinfo=UTC)
    assert normalized == expected


def test_timestamp_to_datetime_converts_to_agent_timezone() -> None:
    normalized = timestamp_to_datetime(
        datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Kolkata",
    )

    assert normalized.isoformat() == "2026-06-07T05:30:00+05:30"


def test_project_local_date_uses_target_timezone() -> None:
    projected = project_local_date(
        datetime(2026, 6, 7, 23, 30, 0, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Shanghai",
    )

    assert projected.isoformat() == "2026-06-08"


def test_datetime_and_utc_timestamp_conversion_preserve_the_instant() -> None:
    source = datetime(2026, 6, 7, 0, 0, 0, 123456, tzinfo=UTC)

    timestamp = datetime_to_timestamp(source)

    assert timestamp_to_utc_datetime(timestamp) == source


def test_render_iso_timestamp_uses_target_timezone_without_microseconds() -> None:
    rendered = render_iso_timestamp(
        datetime(2026, 6, 7, 0, 0, 0, 123456, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Kolkata",
    )

    assert rendered == "2026-06-07T05:30:00+05:30"


def test_render_utc_iso_timestamp_uses_z_suffix() -> None:
    rendered = render_utc_iso_timestamp(
        datetime(2026, 6, 7, 0, 0, 0, 123456, tzinfo=UTC).timestamp()
    )

    assert rendered == "2026-06-07T00:00:00Z"


def test_render_compact_timestamp_uses_target_timezone() -> None:
    rendered = render_compact_timestamp(
        datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Shanghai",
    )

    assert rendered == "2026-06-07 08:00 CST"


def test_drop_explicit_utc_offset_removes_a_positive_offset() -> None:
    localized = render_iso_timestamp(
        datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Kolkata",
    )

    assert localized == "2026-06-07T05:30:00+05:30"
    assert drop_explicit_utc_offset(localized) == "2026-06-07T05:30:00"


def test_drop_explicit_utc_offset_removes_the_utc_offset_too() -> None:
    localized = render_iso_timestamp(
        datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp(),
        timezone_name=None,
    )

    assert localized == "2026-06-07T00:00:00+00:00"
    assert drop_explicit_utc_offset(localized) == "2026-06-07T00:00:00"


def test_drop_explicit_utc_offset_performs_no_second_conversion() -> None:
    """The wall-clock fields are unchanged; only the offset suffix is removed."""

    localized = render_iso_timestamp(
        datetime(2026, 6, 7, 0, 0, 0, tzinfo=UTC).timestamp(),
        timezone_name="Asia/Shanghai",
    )
    stripped = drop_explicit_utc_offset(localized)

    assert datetime.fromisoformat(stripped) == datetime.fromisoformat(
        localized
    ).replace(tzinfo=None)


def test_drop_explicit_utc_offset_rejects_a_naive_value() -> None:
    with pytest.raises(ValueError, match="explicit timezone"):
        drop_explicit_utc_offset("2026-06-07T00:00:00")


def test_start_of_local_day_timestamp_uses_target_timezone() -> None:
    source = datetime(2026, 6, 7, 23, 30, 0, tzinfo=UTC).timestamp()

    day_start = start_of_local_day_timestamp(
        source,
        timezone_name="Asia/Shanghai",
    )

    assert timestamp_to_utc_datetime(day_start) == datetime(
        2026,
        6,
        7,
        16,
        0,
        tzinfo=UTC,
    )


_INSTANT = datetime(2026, 9, 19, 1, 45, 14, tzinfo=timezone(timedelta(hours=8)))
_INSTANT_EPOCH = _INSTANT.timestamp()


@pytest.mark.parametrize(
    "value",
    [
        _INSTANT_EPOCH,
        int(_INSTANT_EPOCH),
        "2026-09-19T01:45:14+08:00",
        "2026-09-18T17:45:14Z",
        "2026-09-18T17:45:14+00:00",
        "2026-09-19T01:45:14.000+08:00",
        _INSTANT,
        _INSTANT.astimezone(UTC),
    ],
    ids=["float", "int", "offset", "z", "utc", "fraction", "aware", "aware_utc"],
)
def test_every_accepted_form_of_one_instant_admits_to_the_same_epoch_seconds(
    value: object,
) -> None:
    assert admit_instant_epoch_seconds(value, parameter="until") == _INSTANT_EPOCH


def test_an_aware_datetime_plus_a_timedelta_admits_to_the_shifted_instant() -> None:
    later = _INSTANT + timedelta(seconds=300)

    assert admit_instant_epoch_seconds(later, parameter="until") == (
        _INSTANT_EPOCH + 300
    )


@pytest.mark.parametrize(
    "value",
    [
        "2026-09-19T01:45:14",
        "2026-09-19",
        "not a time",
        "",
        datetime(2026, 9, 19, 1, 45, 14),
        date(2026, 9, 19),
        True,
        float("nan"),
        float("inf"),
        -1.0,
        [1.0],
        None,
        b"2026-09-19T01:45:14+08:00",
    ],
    ids=[
        "naive_string",
        "date_only_string",
        "garbage",
        "empty",
        "naive_datetime",
        "date",
        "bool",
        "nan",
        "inf",
        "negative",
        "list",
        "none",
        "bytes",
    ],
)
def test_an_instant_that_is_not_one_of_the_three_forms_is_a_value_error_naming_them(
    value: object,
) -> None:
    with pytest.raises(ValueError) as refusal:
        admit_instant_epoch_seconds(value, parameter="until")

    message = str(refusal.value)
    assert "until" in message
    assert "epoch seconds" in message
    assert "UTC offset" in message
    assert "datetime" in message


def test_a_refused_naive_value_states_that_it_has_no_instant() -> None:
    with pytest.raises(ValueError, match="no instant"):
        admit_instant_epoch_seconds("2026-09-19T01:45:14", parameter="fire_at")


def test_a_naive_value_is_refused_under_any_process_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as scoped:
        for zone in ("UTC", "Asia/Shanghai", "America/Los_Angeles"):
            scoped.setenv("TZ", zone)
            time.tzset()
            with pytest.raises(ValueError, match="no instant"):
                admit_instant_epoch_seconds(
                    datetime(2026, 3, 8, 2, 30, 0), parameter="until"
                )
    time.tzset()


_EAST = timezone(timedelta(hours=8))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-31", datetime(2026, 12, 31, tzinfo=UTC)),
        (date(2026, 12, 31), datetime(2026, 12, 31, tzinfo=UTC)),
        ("2026-12-31T23:30:00+08:00", datetime(2026, 12, 31, 23, 30, tzinfo=_EAST)),
        (
            datetime(2026, 12, 31, 23, 30, tzinfo=_EAST),
            datetime(2026, 12, 31, 23, 30, tzinfo=_EAST),
        ),
        (
            datetime(2026, 12, 31, 23, 30, tzinfo=UTC).timestamp(),
            datetime(2026, 12, 31, 23, 30, tzinfo=UTC),
        ),
    ],
    ids=["date_string", "date", "offset_string", "aware", "epoch_is_utc"],
)
def test_an_instant_is_kept_and_a_calendar_date_is_the_utc_start_of_its_day(
    value: object, expected: datetime
) -> None:
    admitted = admit_instant_datetime(value, parameter="stale_after")

    assert admitted == expected
    assert admitted.utcoffset() is not None


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-31T23:30:00",
        datetime(2026, 12, 31, 23, 30),
        "20261231",
        "soon",
        True,
        None,
    ],
    ids=["naive_string", "naive_datetime", "basic_date", "garbage", "bool", "none"],
)
def test_an_instant_or_date_refuses_a_naive_or_unrecognised_value(
    value: object,
) -> None:
    with pytest.raises(ValueError, match="stale_after"):
        admit_instant_datetime(value, parameter="stale_after")


@pytest.mark.parametrize("value", [1, 0.5, 300, 2.5e9])
def test_a_duration_is_a_positive_finite_number_of_seconds(value: float) -> None:
    assert admit_duration_seconds(value, parameter="timeout") == float(value)


@pytest.mark.parametrize(
    "value",
    [0, -1, 0.0, float("nan"), float("inf"), True, "30", None, timedelta(seconds=30)],
    ids=[
        "zero",
        "negative",
        "zero_float",
        "nan",
        "inf",
        "bool",
        "string",
        "none",
        "timedelta",
    ],
)
def test_a_duration_that_is_not_positive_finite_seconds_is_a_value_error(
    value: object,
) -> None:
    with pytest.raises(ValueError):
        admit_duration_seconds(value, parameter="timeout")


class _SandboxDatetime(datetime):
    """Stands in for the sandbox's `datetime` shim: a subclass of the real class."""


def test_a_datetime_subclass_admits_like_the_real_class() -> None:
    subclassed = _SandboxDatetime(2026, 9, 19, 1, 45, 14, tzinfo=_INSTANT.tzinfo)

    assert admit_instant_epoch_seconds(subclassed, parameter="until") == _INSTANT_EPOCH
    assert admit_instant_epoch_seconds(
        _SandboxDatetime.fromisoformat("2026-09-19T01:45:14+08:00"), parameter="until"
    ) == (_INSTANT_EPOCH)
