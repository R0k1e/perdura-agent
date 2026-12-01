"""ZMTP heartbeat settings for the host/sandbox command channel.

Both ends of that channel must agree, and both derive their figures from the
one configured tolerance for silence, so this derivation lives in one place
rather than once per end.

The heartbeat is serviced by libzmq's I/O thread. That is the whole reason it
is here: the sandbox dispatches every control command except ``exec`` inline on
its ZMQ reader loop, so a command whose cost scales with what the Agent
accumulated blocks the very loop that would answer for it. A peer that has
stopped answering the heartbeat has stopped for good; a peer that answers it
while its reader is blocked is working.
"""

from __future__ import annotations

from dataclasses import dataclass

_MILLISECONDS_PER_SECOND = 1000

# Three chances to answer inside the tolerated silence, so a peer that has
# stopped is dropped within that tolerance rather than at some multiple of it.
_INTERVALS_PER_SILENCE_TIMEOUT = 3


@dataclass(frozen=True)
class ZmqHeartbeat:
    """The two ZMTP heartbeat socket options, in milliseconds."""

    interval_ms: int
    timeout_ms: int


def heartbeat_for(silence_timeout_s: float) -> ZmqHeartbeat:
    """Derive both heartbeat figures from the tolerated silence."""

    if silence_timeout_s <= 0.0:
        raise ValueError(
            "location=zmq_heartbeat.heartbeat_for "
            "cause=the tolerated silence must be positive, because a heartbeat "
            "derived from it would otherwise expire before it could be answered "
            f"context=silence_timeout_s={silence_timeout_s!r} expected=> 0"
        )
    timeout_ms = int(silence_timeout_s * _MILLISECONDS_PER_SECOND)
    return ZmqHeartbeat(
        interval_ms=max(1, timeout_ms // _INTERVALS_PER_SILENCE_TIMEOUT),
        timeout_ms=timeout_ms,
    )


# The message type the host sends to ask whether a peer is still addressable.
# With ZMQ_ROUTER_MANDATORY the send itself is the question and libzmq is the
# answer, so the frame carries no work; the sandbox registers a handler that
# does nothing, which is the contract stated in one place for both ends.
LIVENESS_PROBE_MESSAGE_TYPE = "liveness_probe"


__all__ = ["LIVENESS_PROBE_MESSAGE_TYPE", "ZmqHeartbeat", "heartbeat_for"]
