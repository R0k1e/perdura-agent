"""Timestamp rendering used by plugin-visible projections."""

import re
from datetime import UTC, date, datetime, tzinfo
from math import isfinite
from typing import NewType
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from perdura.abi.execution.agent_failure import OperationRefused

AgentVisibleTimestamp = NewType("AgentVisibleTimestamp", str)


def resolve_timezone(timezone_name: str | None) -> tzinfo:
    if timezone_name is None or timezone_name.strip() == "":
        return UTC
    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        raise ValueError(
            "abi.temporal.resolve_timezone: unknown IANA timezone; "
            f"timezone_name={timezone_name!r}"
        ) from None


def validate_agent_visible_timestamp(value: object) -> AgentVisibleTimestamp:
    if type(value) is not str:
        raise ValueError(
            "abi.temporal.validate_agent_visible_timestamp: expected a timezone-"
            f"qualified ISO-8601 string; value={value!r}"
        )
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(
            "abi.temporal.validate_agent_visible_timestamp: invalid ISO-8601 "
            f"timestamp; value={value!r}"
        ) from error
    if parsed.utcoffset() is None:
        raise ValueError(
            "abi.temporal.validate_agent_visible_timestamp: timestamp must carry "
            f"an explicit timezone; value={value!r}"
        )
    if parsed.microsecond != 0 or value != parsed.isoformat(timespec="seconds"):
        raise ValueError(
            "abi.temporal.validate_agent_visible_timestamp: timestamp must use "
            f"seconds without fractional precision; value={value!r}"
        )
    return AgentVisibleTimestamp(value)


def render_iso_timestamp(value: float, *, timezone_name: str | None) -> str:
    normalized = datetime.fromtimestamp(value, UTC).astimezone(
        resolve_timezone(timezone_name)
    )
    return normalized.replace(microsecond=0).isoformat()


def drop_explicit_utc_offset(value: str) -> str:
    """Reformat an already timezone-qualified ISO-8601 string without its offset.

    ``value`` was already produced by ``render_iso_timestamp`` (or is any
    ``AgentVisibleTimestamp``-shaped string ``validate_agent_visible_timestamp``
    accepts): its wall-clock fields already state the correct local time in
    the resolved timezone, so this performs no second conversion -- only a
    reparse and removal of the now-redundant offset suffix, for a caller
    whose surrounding context already states that timezone once (for
    example ``me.settings.user_timezone``, or the UTC default when unset)
    rather than repeating it on every rendered timestamp. Use
    ``render_iso_timestamp`` for any value another consumer -- Dashboard, a
    durable Message field -- reads independently of that stated timezone;
    this is a display-only reformatting, never the durable form.
    """

    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError(
            "abi.temporal.drop_explicit_utc_offset: value must carry an "
            f"explicit timezone; value={value!r}"
        )
    return parsed.replace(tzinfo=None).isoformat(timespec="seconds")


_INSTANT_FORMS = (
    "epoch seconds (a finite, non-negative int or float), an ISO-8601 string that "
    'carries a UTC offset such as "2026-09-19T08:30:00+08:00", or a datetime with '
    "a tzinfo"
)
_NAIVE_HINT = (
    ' A naive value has no instant: read one from item.meta["at"] or '
    "me.started_at, build one with datetime.now(tz), or use a relative "
    "timeout in seconds instead."
)
_CALENDAR_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _refuse_instant(
    function: str, parameter: str, value: object, *, naive: bool
) -> ValueError:
    return ValueError(
        f"abi.temporal.{function}: {parameter} must be {_INSTANT_FORMS}."
        f"{_NAIVE_HINT if naive else ''} value={value!r}"
    )


def _aware_datetime(function: str, parameter: str, value: object) -> datetime:
    """The aware datetime an Agent-written instant names, else ``ValueError``.

    A number is epoch seconds and is read in UTC; a string must parse as
    ISO-8601 and carry an offset; a datetime must carry a tzinfo. A naive
    string or datetime names no instant and is refused, never read in a
    guessed timezone.
    """

    if isinstance(value, bool):
        raise _refuse_instant(function, parameter, value, naive=False)
    if isinstance(value, int | float):
        if not isfinite(value) or value < 0:
            raise _refuse_instant(function, parameter, value, naive=False)
        return datetime.fromtimestamp(value, UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            raise _refuse_instant(function, parameter, value, naive=False) from None
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise _refuse_instant(function, parameter, value, naive=False)
    if parsed.utcoffset() is None:
        raise _refuse_instant(function, parameter, value, naive=True)
    return parsed


def admit_instant_epoch_seconds(value: object, *, parameter: str) -> float:
    """Admit one Agent-written absolute instant as Unix epoch seconds.

    Every instant an Agent can read (``item.meta["at"]``, ``me.started_at``,
    a ``timestamp`` float) is accepted here, so what it reads it can write back.
    """

    function = "admit_instant_epoch_seconds"
    epoch = _aware_datetime(function, parameter, value).timestamp()
    if epoch < 0:
        raise _refuse_instant(function, parameter, value, naive=False)
    return epoch


def admit_instant_datetime(value: object, *, parameter: str) -> datetime:
    """Admit an Agent-written instant, or a calendar date as the start of its day.

    A plain ``YYYY-MM-DD`` string or ``date`` names no clock time and is not
    naive: it is the start of that day in UTC. Any other member of the instant
    family is the instant it names.
    """

    if isinstance(value, str) and _CALENDAR_DATE.fullmatch(value.strip()):
        try:
            day = date.fromisoformat(value.strip())
        except ValueError:
            raise _refuse_instant(
                "admit_instant_datetime", parameter, value, naive=False
            ) from None
        return datetime(day.year, day.month, day.day, tzinfo=UTC)
    if isinstance(value, date) and not isinstance(value, datetime):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    return _aware_datetime("admit_instant_datetime", parameter, value)


def admit_duration_seconds(value: object, *, parameter: str) -> float:
    """Admit one Agent-written duration: a positive finite number of seconds."""

    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not isfinite(value)
        or value <= 0
    ):
        raise OperationRefused(
            f"{parameter} must be a positive, finite number of seconds.",
            details={"value": repr(value)},
        )
    return float(value)


__all__ = [
    "AgentVisibleTimestamp",
    "admit_duration_seconds",
    "admit_instant_datetime",
    "admit_instant_epoch_seconds",
    "drop_explicit_utc_offset",
    "render_iso_timestamp",
    "resolve_timezone",
    "validate_agent_visible_timestamp",
]
