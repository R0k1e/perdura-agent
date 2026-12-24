"""Ask that a Context's next inference run as Maintenance."""

from __future__ import annotations

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.app.code_run_submission import CodeSubmissionWriter
from perdura.kernel.context.context_editing import (
    REQUEST_MAINTENANCE,
    RequestMaintenance,
)
from perdura.kernel.context.context_sections import (
    MAINTENANCE_REASON_CHARS,
    MaintenanceRequest,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-maintenance"),
)


async def request_maintenance(
    writer: CodeSubmissionWriter,
    *,
    context_id: ContextId,
    request_id: MessageId,
    reason: str,
    occurred_at: OccurredAt,
    deadline: LocalDeadline,
) -> None:
    """Record one request; the scheduler starts Maintenance when the lane is free.

    ``request_id`` names the request, so a retry records it once.
    """

    await writer.submit(
        context_id,
        Command(
            command_id=CommandId(str(request_id)),
            name=REQUEST_MAINTENANCE,
            data=RequestMaintenance(
                request=MaintenanceRequest(
                    request_id=request_id,
                    reason=reason.strip()[:MAINTENANCE_REASON_CHARS] or "requested",
                    at=occurred_at,
                    urgent=True,
                ),
                message_id=request_id,
                occurred_at=occurred_at,
                source=_SOURCE,
            ),
        ),
        deadline=deadline,
    )


__all__ = ["request_maintenance"]
