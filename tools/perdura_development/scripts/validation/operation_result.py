"""The one stdout result of every public delivery operation."""

from __future__ import annotations

import json
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, JsonValue, TypeAdapter, model_validator

SCHEMA_VERSION = 1


class OperationStatus(StrEnum):
    PASSED = "passed"
    INVALID = "invalid"
    FAILED = "failed"
    INFRASTRUCTURE_ERROR = "infrastructure_error"
    CONFLICT = "conflict"


EXIT_CODES: Mapping[OperationStatus, int] = MappingProxyType(
    {
        OperationStatus.PASSED: 0,
        OperationStatus.INVALID: 2,
        OperationStatus.FAILED: 3,
        OperationStatus.INFRASTRUCTURE_ERROR: 4,
        OperationStatus.CONFLICT: 5,
    }
)
VALIDATION_FAILURE_EXIT_CODE = EXIT_CODES[OperationStatus.FAILED]
CONFLICT_EXIT_CODE = EXIT_CODES[OperationStatus.CONFLICT]

_FAILURE_FIELDS = ("cause", "context", "expected", "log")


def status_for_exit_code(exit_code: int) -> OperationStatus:
    """The status an exit code reports; an unmapped code is an infrastructure error."""
    for status, code in EXIT_CODES.items():
        if code == exit_code:
            return status
    return OperationStatus.INFRASTRUCTURE_ERROR


_JSON_FIELDS = TypeAdapter(dict[str, JsonValue])


def json_fields(fields: Mapping[str, object]) -> dict[str, JsonValue]:
    """Operation fields as plain JSON values; paths and enums become strings."""
    return _JSON_FIELDS.validate_json(json.dumps(dict(fields), default=str))


class OperationResult(BaseModel):
    """`schema_version`, `operation`, `status` and `exit_code`, plus the
    operation's own fields; a failure also states its cause, context,
    expected next step and retained log."""

    model_config = ConfigDict(frozen=True, extra="allow")
    __pydantic_extra__: dict[str, JsonValue]

    schema_version: int
    operation: str
    status: OperationStatus
    exit_code: int
    cause: str | None = None
    context: str | None = None
    expected: str | None = None
    log: str | None = None

    @model_validator(mode="after")
    def consistent(self) -> OperationResult:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version: {self.schema_version}")
        if not self.operation:
            raise ValueError("an operation result names its operation")
        if self.exit_code != EXIT_CODES[self.status]:
            raise ValueError(
                f"exit_code {self.exit_code} does not match status {self.status}"
            )
        failed = self.status is not OperationStatus.PASSED
        stated = (self.cause, self.context, self.expected)
        if failed and any(value is None for value in stated):
            raise ValueError(
                "a failed operation states its cause, context and expected"
            )
        if not failed and any(value is not None for value in (*stated, self.log)):
            raise ValueError("a passed operation carries no failure fields")
        return self

    @classmethod
    def build(
        cls,
        operation: str,
        status: OperationStatus,
        fields: Mapping[str, object] | None = None,
        *,
        cause: str | None = None,
        context: str | None = None,
        expected: str | None = None,
        log: str | None = None,
    ) -> OperationResult:
        reserved = set(cls.model_fields) & set(fields or {})
        if reserved:
            raise ValueError(
                f"operation fields shadow the envelope: {sorted(reserved)}"
            )
        return cls(
            schema_version=SCHEMA_VERSION,
            operation=operation,
            status=status,
            exit_code=EXIT_CODES[status],
            cause=cause,
            context=context,
            expected=expected,
            log=log,
            **json_fields(fields or {}),
        )

    def line(self) -> str:
        """The single JSON line written to stdout."""
        payload = self.model_dump(mode="json")
        if self.status is OperationStatus.PASSED:
            for name in _FAILURE_FIELDS:
                payload.pop(name, None)
        return json.dumps(payload, sort_keys=True)

    def diagnostic(self) -> str:
        """The stderr line that accompanies a failed result."""
        return (
            f"location={self.operation} status={self.status} cause={self.cause} "
            f"context={self.context} expected={self.expected}"
            + ("" if self.log is None else f" log={self.log}")
        )
