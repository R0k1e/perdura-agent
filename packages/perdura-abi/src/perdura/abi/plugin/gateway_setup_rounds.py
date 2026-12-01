"""What ends one round of a provider setup session, and when it runs out.

A setup session has two waits with different clocks. Obtaining the challenge
is a provider round trip; a person completing it is bounded only by the
provider's own expiry. Each round therefore has its own completion predicate
and its own bound, stated once here so the driver and its tests read the same
rule.

The numbers below have no measured basis in this repository: they are the
owner's decision D3 of the approved specification, recorded as named
constants rather than literals at a call site.
"""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.plugin.gateway import (
    TERMINAL_IM_SETUP_SESSION_STATES,
    IMSetupSessionState,
)

CHALLENGE_ROUND_TIMEOUT_SECONDS = 60.0
"""A challenge that has not arrived within this is a provider hang."""

SETTLEMENT_ROUND_GRACE_SECONDS = 60.0
"""Added to a provider-stated expiry, so the provider ends its own session."""

SETTLEMENT_ROUND_FALLBACK_TIMEOUT_SECONDS = 600.0
"""The bound for a session whose provider states no expiry at all."""

_ACTIONABLE_SETUP_SESSION_STATES = frozenset(
    {
        IMSetupSessionState.WAITING_FOR_SCAN,
        IMSetupSessionState.WAITING_FOR_USER_INPUT,
        IMSetupSessionState.WAITING_FOR_EXTERNAL_VERIFICATION,
    }
)


@unique
class SetupRoundKind(StrEnum):
    """Which of a session's two waits one submitted operation is."""

    CHALLENGE = "challenge"
    SETTLEMENT = "settlement"


def round_is_complete(
    kind: SetupRoundKind,
    state: IMSetupSessionState,
    *,
    new_browser_challenge: bool = False,
) -> bool:
    """Whether *state* ends a round of this kind.

    A settlement can also hand off a follow-up browser challenge.
    """

    if state in TERMINAL_IM_SETUP_SESSION_STATES:
        return True
    if kind is SetupRoundKind.SETTLEMENT:
        return (
            state is IMSetupSessionState.WAITING_FOR_USER_INPUT
            and new_browser_challenge
        )
    return state in _ACTIONABLE_SETUP_SESSION_STATES


def settlement_round_timeout_seconds(
    expire_at_milliseconds: int | None,
    *,
    now: float,
) -> float:
    """How long the settlement round waits for a person to finish.

    A provider that states when its own challenge expires decides this: the
    round outlives that expiry by one grace period, so the session's own
    ``expired`` state is what the Agent reads, not a round timeout. A provider
    that states nothing takes the fixed bound.
    """

    if expire_at_milliseconds is None:
        return SETTLEMENT_ROUND_FALLBACK_TIMEOUT_SECONDS
    remaining = expire_at_milliseconds / 1000 - now + SETTLEMENT_ROUND_GRACE_SECONDS
    if remaining <= 0:
        return SETTLEMENT_ROUND_GRACE_SECONDS
    return remaining


__all__ = [
    "CHALLENGE_ROUND_TIMEOUT_SECONDS",
    "SETTLEMENT_ROUND_FALLBACK_TIMEOUT_SECONDS",
    "SETTLEMENT_ROUND_GRACE_SECONDS",
    "SetupRoundKind",
    "round_is_complete",
    "settlement_round_timeout_seconds",
]
