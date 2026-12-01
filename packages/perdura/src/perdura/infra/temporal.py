"""Host-timezone projections for persisted and diagnostic timestamps."""

from __future__ import annotations

from datetime import UTC, date, datetime

from perdura.abi import temporal as abi_temporal


def normalize_datetime_for_agent(
    value: datetime,
    *,
    timezone_name: str | None,
) -> datetime:
    target_timezone = abi_temporal.resolve_timezone(timezone_name)
    if value.tzinfo is None:
        local_aware_value = value.replace(tzinfo=abi_temporal.resolve_timezone(None))
        return local_aware_value.astimezone(target_timezone)
    return value.astimezone(target_timezone)


def datetime_to_timestamp(value: datetime) -> float:
    normalized_value = value
    if normalized_value.tzinfo is None:
        normalized_value = normalized_value.replace(
            tzinfo=abi_temporal.resolve_timezone(None)
        )
    return normalized_value.timestamp()


def timestamp_to_datetime(
    value: float,
    *,
    timezone_name: str | None,
) -> datetime:
    return normalize_datetime_for_agent(
        datetime.fromtimestamp(value, UTC),
        timezone_name=timezone_name,
    )


def timestamp_to_utc_datetime(value: float) -> datetime:
    return datetime.fromtimestamp(value, UTC)


def render_clock_time(value: float, *, timezone_name: str | None) -> str:
    normalized_value = timestamp_to_datetime(value, timezone_name=timezone_name)
    return normalized_value.strftime("%H:%M:%S")


def render_observation_timestamp(
    value: float,
    *,
    timezone_name: str | None,
) -> str:
    normalized_value = timestamp_to_datetime(value, timezone_name=timezone_name)
    return normalized_value.strftime("%a %Y-%m-%d %H:%M:%S %Z")


def render_utc_iso_timestamp(value: float) -> str:
    utc_value = timestamp_to_utc_datetime(value).replace(microsecond=0)
    return utc_value.strftime("%Y-%m-%dT%H:%M:%SZ")


def render_compact_timestamp(value: float, *, timezone_name: str | None) -> str:
    normalized_value = timestamp_to_datetime(value, timezone_name=timezone_name)
    return normalized_value.strftime("%Y-%m-%d %H:%M %Z")


def project_local_date(value: float, *, timezone_name: str | None) -> date:
    normalized_value = timestamp_to_datetime(value, timezone_name=timezone_name)
    return normalized_value.date()


def start_of_local_day_timestamp(
    value: float,
    *,
    timezone_name: str | None,
) -> float:
    normalized_value = timestamp_to_datetime(value, timezone_name=timezone_name)
    day_start = normalized_value.replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    )
    return day_start.timestamp()


__all__ = [
    "datetime_to_timestamp",
    "normalize_datetime_for_agent",
    "project_local_date",
    "render_clock_time",
    "render_compact_timestamp",
    "render_observation_timestamp",
    "render_utc_iso_timestamp",
    "start_of_local_day_timestamp",
    "timestamp_to_datetime",
    "timestamp_to_utc_datetime",
]
