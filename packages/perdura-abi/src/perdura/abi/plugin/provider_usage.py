"""Provider usage and failure vocabulary shared by the plugin and syscall ABIs.

These types are defined here, below both `perdura.abi.plugin.provider` and
`perdura.abi.execution.syscall`, because a failed model inference's
`SyscallError` carries the usage its provider calls measured, and the provider
ABI already depends on the syscall ABI through its plugin imports.
`perdura.abi.plugin.provider` remains the provider ABI surface that exports
them.
"""

from __future__ import annotations

import math
from enum import StrEnum, unique

from pydantic import BaseModel, ConfigDict, Field, model_validator


@unique
class CostBasis(StrEnum):
    """How a reported cost was obtained.

    A price-table figure and a local estimate answer different questions and
    must never be summed as one number. NONE means the cost is unknown, which
    is not the same as a cost of zero.
    """

    NONE = "none"
    PRICE_TABLE = "price_table"
    ESTIMATED = "estimated"


class UsageMetrics(BaseModel):
    """Token usage and cost returned by one provider call or aggregate.

    input_tokens counts every input token including the cached ones, so a
    cache-hit rate is comparable across providers. Adapters convert to this
    convention at their boundary.

    Every token field is ``None`` when a provider did not report it, or when
    this adapter does not collect it -- distinct from an explicit provider-
    reported ``0``. No adapter may substitute an estimate for a missing count.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    input_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    cache_write_input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    reasoning_tokens: int | None = Field(default=None, ge=0)
    total_cost: float = Field(default=0.0, ge=0.0)
    cost_basis: CostBasis = CostBasis.NONE

    @model_validator(mode="after")
    def _validate_usage(self) -> UsageMetrics:
        if (
            self.cached_input_tokens is not None
            and self.input_tokens is not None
            and self.cached_input_tokens > self.input_tokens
        ):
            raise ValueError(
                "UsageMetrics.cached_input_tokens cannot exceed input_tokens; "
                f"cached={self.cached_input_tokens} input={self.input_tokens}"
            )
        uncached_input_tokens = self.uncached_input_tokens
        if (
            self.cache_write_input_tokens is not None
            and uncached_input_tokens is not None
            and self.cache_write_input_tokens > uncached_input_tokens
        ):
            raise ValueError(
                "UsageMetrics.cache_write_input_tokens cannot exceed uncached input; "
                f"writes={self.cache_write_input_tokens} "
                f"uncached={uncached_input_tokens} input={self.input_tokens} "
                f"cached={self.cached_input_tokens}"
            )
        if not math.isfinite(self.total_cost):
            raise ValueError(
                f"UsageMetrics.total_cost must be finite; actual={self.total_cost!r}"
            )
        if self.cost_basis is CostBasis.NONE and self.total_cost != 0.0:
            raise ValueError(
                "UsageMetrics.total_cost requires a basis; "
                f"cost={self.total_cost!r} basis={self.cost_basis.value!r}"
            )
        return self

    @property
    def uncached_input_tokens(self) -> int | None:
        """The input that was not served from cache, or None when unknown.

        A missing `cached_input_tokens` is read as zero here: it narrows what
        `input_tokens` counts, not a component this figure must itself carry,
        so its absence should not make an otherwise-known uncached count
        unknown too.
        """
        if self.input_tokens is None:
            return None
        return max(0, self.input_tokens - (self.cached_input_tokens or 0))

    @property
    def measured(self) -> UsageMetrics | None:
        """This usage when the provider reported any part of it, else None.

        A failed call attaches usage only when something was measured, so an
        adapter's empty accumulator never reads as a measurement.
        """
        reported = (
            self.input_tokens,
            self.cached_input_tokens,
            self.cache_write_input_tokens,
            self.output_tokens,
            self.total_tokens,
            self.reasoning_tokens,
        )
        if all(value is None for value in reported) and (
            self.cost_basis is CostBasis.NONE
        ):
            return None
        return self

    @property
    def cache_hit_rate(self) -> float | None:
        if not self.input_tokens:
            return None
        return (self.cached_input_tokens or 0) / self.input_tokens

    # No __add__: perdura.kernel.task.usage.total_usage is the single aggregation
    # authority, because it alone excludes a missing component from a sum
    # instead of treating it as zero. A second summing method on this model
    # would be a second authority for the same fact.


class ProviderErrorCategory(StrEnum):
    """Closed Provider failure domains used by reliability policy."""

    AUTHENTICATION = "authentication"
    TRANSPORT = "transport"
    CAPACITY = "capacity"
    RESPONSE = "response"
    CONFIGURATION = "configuration"


class ProviderErrorCode(StrEnum):
    """Stable cross-Provider failure codes."""

    AUTHENTICATION_FAILED = "authentication_failed"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    TRANSPORT_FAILED = "transport_failed"
    INVALID_RESPONSE = "invalid_response"
    EMPTY_COMPLETION = "empty_completion"
    INVALID_CONFIGURATION = "invalid_configuration"
    # A provider refused the request because the client identity Perdura
    # presents is older than the provider accepts for this model. Not
    # retryable and not the operator's model settings: only a Perdura update
    # that presents a current identity answers it.
    CLIENT_OUTDATED = "client_outdated"
    UNAVAILABLE = "unavailable"
    # A provider rejected the request because the assembled prompt exceeds the
    # model's context window. Non-retryable as itself -- an identical prompt
    # retried unchanged fails identically -- but not terminal: the runtime
    # answers it by compacting Code History and retrying the Step.
    CONTEXT_OVERFLOW = "context_overflow"


class ProviderAttempt(BaseModel):
    """One provider call inside a request that did not produce its outcome.

    Adapters and the retry wrapper record each earlier upstream call in call
    order, so the usage a provider billed for those calls is kept on the
    request's outcome. ``usage`` is
    None when that call measured nothing; it is never estimated.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: ProviderErrorCode
    cause: str | None = Field(default=None, min_length=1)
    usage: UsageMetrics | None = None


__all__ = [
    "CostBasis",
    "ProviderAttempt",
    "ProviderErrorCategory",
    "ProviderErrorCode",
    "UsageMetrics",
]
