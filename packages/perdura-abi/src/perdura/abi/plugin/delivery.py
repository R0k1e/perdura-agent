"""Provider-owned delivery control policy."""

from __future__ import annotations

from enum import StrEnum, unique
from math import isfinite
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


@unique
class DeliveryErrorCategory(StrEnum):
    TIMEOUT = "timeout"
    TRANSPORT_UNAVAILABLE = "transport_unavailable"
    RATE_LIMITED = "rate_limited"
    AUTHENTICATION = "authentication"
    VALIDATION = "validation"
    POLICY = "policy"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    PROVIDER_REJECTION = "provider_rejection"


class ProviderDeliveryFailure(BaseModel):
    """The adapter's evidence about one unsuccessful provider attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: DeliveryErrorCategory
    detail: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    possibly_delivered: bool
    retry_after_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = (
        None
    )


class ProviderDeliveryError(Exception):
    def __init__(self, failure: ProviderDeliveryFailure) -> None:
        self.failure = failure
        super().__init__(failure.detail)


class ProviderDeliveryPartialError(Exception):
    """A failed multipart send whose earlier parts reached the provider."""

    def __init__(self, cause: Exception) -> None:
        self.cause = cause
        super().__init__(f"provider delivery partially completed: {cause}")


class DeliveryPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    timeout_seconds: Annotated[float, Field(gt=0)]
    max_attempts: Annotated[int, Field(ge=1)]
    backoff_seconds: tuple[Annotated[float, Field(ge=0)], ...]
    bulkhead_max_concurrency: Annotated[int, Field(ge=1)] = 4
    breaker_failure_threshold: Annotated[int, Field(ge=1)] = 5
    breaker_open_seconds: Annotated[float, Field(gt=0)] = 30.0

    @model_validator(mode="after")
    def _validate_finite_policy(self) -> Self:
        if len(self.backoff_seconds) != self.max_attempts - 1:
            raise ValueError(
                "DeliveryPolicy.backoff_seconds requires one delay per retry"
            )
        finite_values = (self.timeout_seconds, self.breaker_open_seconds)
        if any(not isfinite(value) for value in finite_values) or any(
            not isfinite(delay) for delay in self.backoff_seconds
        ):
            raise ValueError("DeliveryPolicy values must be finite")
        return self

    def retry_delay_after(self, attempt: int) -> float | None:
        if attempt >= self.max_attempts:
            return None
        return self.backoff_seconds[attempt - 1]


__all__ = [
    "DeliveryErrorCategory",
    "DeliveryPolicy",
    "ProviderDeliveryError",
    "ProviderDeliveryFailure",
    "ProviderDeliveryPartialError",
]
