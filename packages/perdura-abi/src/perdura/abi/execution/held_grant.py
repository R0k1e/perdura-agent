"""The one entry point that grants a held resource: the holder and its liveness.

A call that names a session, page or connection a driver holds is admitted
here once. The driver reports what its registry knows (who holds the resource,
the resource object, whether it is still serving) and receives a ``HeldGrant``
or a closed ``Refusal``. The resource itself is the one place that reports
closed; no layer composes its own holder or liveness refusal.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.verified_route import (
    HeldGrant,
    Refusal,
    RefusalKind,
    mint_held_grant,
)
from returns.result import Failure, Result, Success


@dataclass(frozen=True, slots=True)
class HeldObservation:
    """What a driver's registry knows about one resource identity.

    ``owner_context_id`` is the Context that held (or, once ended, last held)
    the resource, ``None`` when the registry never knew it. ``resource`` is the
    live registry object, ``None`` once the resource left the registry.
    ``serving`` is false for a resource that is closed or crashed.
    """

    owner_context_id: str | None
    resource: object | None
    serving: bool = True


def grant_held_resource(
    caller_context_id: str, observation: HeldObservation
) -> Result[HeldGrant, Refusal]:
    """Prove the caller holds the resource and the resource is open, once.

    A resource another Context holds, or one no registry ever knew, is out of
    scope: its existence is not reported to a Context that does not hold it.
    A resource the caller held that has since ended is closed.
    """
    if observation.owner_context_id != caller_context_id:
        return Failure(Refusal(RefusalKind.OUT_OF_SCOPE))
    if observation.resource is None or not observation.serving:
        return Failure(Refusal(RefusalKind.RESOURCE_CLOSED))
    return Success(mint_held_grant(caller_context_id, observation.resource))
