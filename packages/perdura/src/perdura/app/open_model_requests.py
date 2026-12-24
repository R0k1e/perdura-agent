"""The model request each Context has open on this Host.

A control, a goal change or a failure ends an inference while its request may
still run. The command that ends it reads the calls that request made from
here and records them in its own transaction. Nothing here is durable: a Host
that crashes loses the calls of its open requests.
"""

from dataclasses import dataclass, field

from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.interrupted_request import OpenModelRequest
from perdura.kernel.execution.provider_calls import ProviderCallLog
from perdura.primitive.identities import ContextId, OccurredAt


@dataclass(frozen=True)
class _Open:
    origin: ContextInferenceOrigin
    turn: int
    requested_at: OccurredAt
    calls: ProviderCallLog = field(default_factory=ProviderCallLog)


class OpenModelRequests:
    """At most one per Context: its single active inference makes one at a time."""

    def __init__(self) -> None:
        self._open: dict[ContextId, _Open] = {}

    def open(
        self,
        context_id: ContextId,
        origin: ContextInferenceOrigin,
        turn: int,
        requested_at: OccurredAt,
    ) -> ProviderCallLog:
        entry = _Open(origin, turn, requested_at)
        self._open[context_id] = entry
        return entry.calls

    def recorded(self, context_id: ContextId) -> None:
        """Forget a request whose turn is committed.

        One that ended without a record stays for the command that ends its
        inference.
        """

        self._open.pop(context_id, None)

    def __call__(self, context_id: ContextId) -> OpenModelRequest | None:
        entry = self._open.get(context_id)
        if entry is None or not (entry.calls.ended or entry.calls.interrupted):
            return None
        return OpenModelRequest(
            origin=entry.origin,
            turn=entry.turn,
            requested_at=entry.requested_at,
            calls=entry.calls.ended,
            interrupted=entry.calls.interrupted,
        )


__all__ = ["OpenModelRequests"]
