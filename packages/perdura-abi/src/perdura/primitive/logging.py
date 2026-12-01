"""Dependency-free process logging configuration values."""

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path

PERDURA_LOG_LEVEL_ENV = "PERDURA_LOG_LEVEL"
HOST_LOG_RELATIVE_PATH = Path("_instance/logs/host.log")


class LogLevel(StrEnum):
    TRACE = "TRACE"
    DEBUG = "DEBUG"
    INFO = "INFO"
    SUCCESS = "SUCCESS"
    WARNING = "WARNING"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


# Ranks are simultaneously Loguru severity numbers and standard-library level
# numbers, so one table feeds the Loguru sink and the standard-library floor.
_SEVERITY_RANK: Mapping[LogLevel, int] = {
    LogLevel.TRACE: 5,
    LogLevel.DEBUG: 10,
    LogLevel.INFO: 20,
    LogLevel.SUCCESS: 25,
    LogLevel.WARNING: 30,
    LogLevel.ERROR: 40,
    LogLevel.CRITICAL: 50,
}

DEFAULT_LOG_LEVEL = LogLevel.INFO
DEFAULT_DEPENDENCY_LOG_LEVEL = LogLevel.WARNING


def normalize_log_level(configured_level: str | None) -> LogLevel:
    if configured_level is None:
        return DEFAULT_LOG_LEVEL
    normalized_level = configured_level.strip().upper()
    if normalized_level in LogLevel.__members__:
        return LogLevel[normalized_level]
    return DEFAULT_LOG_LEVEL


def severity_rank(level: LogLevel) -> int:
    return _SEVERITY_RANK[level]


def more_permissive(left: LogLevel, right: LogLevel) -> LogLevel:
    if _SEVERITY_RANK[left] <= _SEVERITY_RANK[right]:
        return left
    return right


__all__ = [
    "DEFAULT_DEPENDENCY_LOG_LEVEL",
    "DEFAULT_LOG_LEVEL",
    "HOST_LOG_RELATIVE_PATH",
    "PERDURA_LOG_LEVEL_ENV",
    "LogLevel",
    "more_permissive",
    "normalize_log_level",
    "severity_rank",
]
