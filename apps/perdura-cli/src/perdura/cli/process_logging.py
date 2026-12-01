"""Process-global logging policy owned by the CLI entry boundary."""

from __future__ import annotations

import logging
import os
import sys
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from loguru import logger
from opentelemetry import trace
from perdura.primitive.durable_io import make_directories
from perdura.primitive.logging import (
    DEFAULT_DEPENDENCY_LOG_LEVEL,
    HOST_LOG_RELATIVE_PATH,
    PERDURA_LOG_LEVEL_ENV,
    LogLevel,
    more_permissive,
    normalize_log_level,
    severity_rank,
)
from perdura.primitive.text_redaction import sanitize_diagnostic_text
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from loguru import BasicHandlerConfig, FileHandlerConfig, HandlerConfig, Record


class HostProcessLoggingPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rotation: str = "16 MB"
    retention: int = 5
    compression: str = "zip"
    dependency_level: LogLevel = DEFAULT_DEPENDENCY_LOG_LEVEL


DEFAULT_HOST_PROCESS_LOGGING_POLICY = HostProcessLoggingPolicy()
_LOG_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{extra[record_source]}</cyan> - "
    "request_id={extra[request_id]} "
    "trace_id={extra[trace_id]} "
    "span_id={extra[span_id]} "
    "context_id={extra[context_id]} "
    "run_id={extra[run_id]} "
    "step_id={extra[step_id]} "
    "operation_id={extra[operation_id]} "
    "process_id={process.id} - "
    "<level>{message}</level>{extra[sanitized_exception]}\n"
)


def _sanitize_log_text(value: str) -> str:
    return sanitize_diagnostic_text(value)


def _patch_record(record: Record) -> None:
    extra = record["extra"]
    bound_source = extra.get("record_source")
    module_name = record["name"] or "-"
    extra["record_source"] = bound_source or (
        f"{module_name}:{record['function']}:{record['line']}"
    )
    for field in (
        "request_id",
        "context_id",
        "run_id",
        "step_id",
        "operation_id",
    ):
        value = extra.get(field)
        rendered = str(value) if value is not None else ""
        extra[field] = _sanitize_log_text(rendered) if rendered else "-"
    span_context = trace.get_current_span().get_span_context()
    if span_context.is_valid:
        extra["trace_id"] = format(span_context.trace_id, "032x")
        extra["span_id"] = format(span_context.span_id, "016x")
        return
    extra["trace_id"] = "-"
    extra["span_id"] = "-"


def _sanitize_record(record: Record) -> None:
    record["message"] = _sanitize_log_text(str(record["message"]))
    extra = record["extra"]
    exception = record.get("exception")
    sanitized_exception = str(extra.get("sanitized_exception", ""))
    if (
        exception is not None
        and exception.type is not None
        and exception.value is not None
    ):
        rendered = "".join(
            traceback.format_exception(
                exception.type,
                exception.value,
                exception.traceback,
            )
        )
        sanitized_exception = f"\n{_sanitize_log_text(rendered)}"
        record["exception"] = None
    extra["sanitized_exception"] = sanitized_exception


def _sanitized_format(record: Record) -> str:
    _sanitize_record(record)
    return _LOG_FORMAT


_CORRELATION_FIELDS = (
    "request_id",
    "trace_id",
    "span_id",
    "context_id",
    "run_id",
    "step_id",
    "operation_id",
)


def _console_format(record: Record) -> str:
    """The human console line: correlation fields appear only when they carry a value."""

    _sanitize_record(record)
    extra = record["extra"]
    correlation = "".join(
        f"{name}={{extra[{name}]}} "
        for name in _CORRELATION_FIELDS
        if extra[name] != "-"
    )
    return (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{extra[record_source]}</cyan> - "
        f"{correlation}"
        "process_id={process.id} - "
        "<level>{message}</level>{extra[sanitized_exception]}\n"
    )


DEPENDENCY_RECORD_KEY = "dependency_record"


class _InterceptHandler(logging.Handler):
    # Implicit dependency: product code logs through Loguru, so every record
    # arriving here originates outside the product namespace and is marked as
    # such for the admission filter.
    def emit(self, record: logging.LogRecord) -> None:
        candidate = record.levelname.upper()
        level: str | int = (
            candidate if candidate in LogLevel.__members__ else record.levelno
        )
        logger.bind(
            record_source=f"{record.name}:{record.funcName}:{record.lineno}",
            **{DEPENDENCY_RECORD_KEY: True},
        ).opt(exception=record.exc_info).log(level, record.getMessage())


def _build_admission_filter(
    app_level: LogLevel,
    dependency_level: LogLevel,
) -> Callable[[Record], bool]:
    app_rank = severity_rank(app_level)
    dependency_rank = severity_rank(dependency_level)

    def admits(record: Record) -> bool:
        if record["extra"].get(DEPENDENCY_RECORD_KEY, False):
            return record["level"].no >= dependency_rank
        return record["level"].no >= app_rank

    return admits


def _intercept_standard_logging(dependency_level: LogLevel) -> None:
    logging.basicConfig(
        handlers=[_InterceptHandler()],
        level=severity_rank(dependency_level),
        force=True,
    )
    for logger_name in tuple(logging.root.manager.loggerDict):
        standard_logger = logging.getLogger(logger_name)
        standard_logger.handlers.clear()
        standard_logger.setLevel(logging.NOTSET)
        standard_logger.propagate = True


def configure_process_logging(
    *,
    instance_dir: Path | None = None,
    policy: HostProcessLoggingPolicy = DEFAULT_HOST_PROCESS_LOGGING_POLICY,
) -> None:
    app_level = normalize_log_level(os.environ.get(PERDURA_LOG_LEVEL_ENV))
    # The sink admits whatever either floor can admit; the filter is the single
    # authority that decides which floor owns a given record.
    sink_level = more_permissive(app_level, policy.dependency_level)
    admits = _build_admission_filter(app_level, policy.dependency_level)
    stderr_handler: BasicHandlerConfig = {
        "sink": sys.stderr,
        "level": sink_level,
        "filter": admits,
        "backtrace": False,
        "diagnose": False,
        "format": _console_format,
    }
    handlers: list[HandlerConfig] = [stderr_handler]
    if instance_dir is not None:
        log_path = instance_dir / HOST_LOG_RELATIVE_PATH
        make_directories(log_path.parent)
        file_handler: FileHandlerConfig = {
            "sink": log_path,
            "level": sink_level,
            "filter": admits,
            "backtrace": False,
            "diagnose": False,
            "format": _sanitized_format,
            "encoding": "utf-8",
            "enqueue": True,
            "rotation": policy.rotation,
            "retention": policy.retention,
            "compression": policy.compression,
        }
        handlers.append(file_handler)
    logger.configure(handlers=handlers, patcher=_patch_record)
    _intercept_standard_logging(policy.dependency_level)


__all__ = [
    "HOST_LOG_RELATIVE_PATH",
    "HostProcessLoggingPolicy",
    "_sanitize_log_text",
    "configure_process_logging",
]
