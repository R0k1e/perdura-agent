"""Agent-facing projections of canonical communication content."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.workdir import (
    attachment_absolute_path,
    attachment_basename,
)
from perdura.abi.plugin.channel import (
    AgentInteractionRequest,
    ModelPermissionRequestView,
    ProjectedAttachment,
)
from perdura.abi.plugin.permission import (
    PermissionDisclosure,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.models import (
    InteractionRequestContent,
)


def project_agent_interaction_request(
    content: InteractionRequestContent,
) -> AgentInteractionRequest:
    """Use the Host's disclosure provenance without changing the canonical card."""
    disclosure = content.permission_disclosure
    if disclosure.kind is PermissionDisclosure.MODEL_CONFIGURATION:
        if disclosure.model_id is None:
            raise ValueError("Model disclosure has no actual selected identity")
        return ModelPermissionRequestView(model_id=disclosure.model_id)
    return content.request


MESSAGE_PREVIEW_CHARS = 512


def projected_attachments(
    attachments: tuple[ResourceAttachment, ...],
    *,
    private_root: Path,
) -> tuple[ProjectedAttachment, ...]:
    """State canonical attachments at their absolute capability path.

    The Agent-facing tool projections that read a channel hold the
    Agent-private root. This absolute shape is never persisted.
    """

    return tuple(
        ProjectedAttachment(
            name=attachment_basename(attachment.name),
            path=str(
                attachment_absolute_path(
                    private_root,
                    str(attachment.resource_id),
                    attachment.name,
                )
            ),
        )
        for attachment in attachments
    )


__all__ = [
    "MESSAGE_PREVIEW_CHARS",
    "project_agent_interaction_request",
    "projected_attachments",
]
