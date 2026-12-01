"""User workspace identity read from each Context's recorded layer."""

from collections.abc import Iterable

from perdura.abi.tool.availability import AgentRole
from perdura.primitive.identities import ContextId


def workspace_of(layers: Iterable[tuple[ContextId, AgentRole]]) -> ContextId | None:
    """The root-most Context in a lineage that recorded itself a workspace.

    Personal has no workspace; a workspace and every child below it share it.
    Provisioning admits a workspace only directly below Personal.
    """

    return next(
        (context_id for context_id, layer in layers if layer is AgentRole.WORKSPACE),
        None,
    )
