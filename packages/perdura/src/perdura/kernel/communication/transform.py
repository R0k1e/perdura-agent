"""Pure communication Message presentation and guide contribution."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.workdir import (
    PRIVATE_ATTACHMENTS_ROOT_RELATIVE,
    attachment_absolute_path,
    attachment_basename,
    attachment_relative_path,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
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
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
)
from perdura.primitive.identities import (
    ChannelId,
    MessageId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    model_validator,
)


class CommunicationParentPreview(BaseModel):
    """One bounded, derived parent preview with canonical parent identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    parent_message_id: MessageId
    text: str = Field(min_length=1, max_length=512)


class AuthorizedCommunicationProjection(BaseModel):
    """Resolver output after parent-preview and attachment authorization.

    The channel handle is not part of this projection: it is a runtime capability
    reconstructed from message ids when the mailbox is built, not a value carried
    through the pure Transform.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    channel_id: ChannelId
    parent_message_id: MessageId | None
    parent_preview: CommunicationParentPreview | None
    attachments: tuple[ResourceAttachment, ...]

    @model_validator(mode="after")
    def _validate_parent_preview(self) -> AuthorizedCommunicationProjection:
        if self.parent_message_id is None and self.parent_preview is not None:
            raise ValueError(
                "AuthorizedCommunicationProjection.parent_preview: preview requires "
                "a parent MessageId"
            )
        if self.parent_message_id is not None:
            if self.parent_preview is None:
                raise ValueError(
                    "AuthorizedCommunicationProjection.parent_preview: reply requires "
                    f"a bounded preview; parent={self.parent_message_id!r}"
                )
            if self.parent_preview.parent_message_id != self.parent_message_id:
                raise ValueError(
                    "AuthorizedCommunicationProjection.parent_preview: parent "
                    "identity mismatch; "
                    f"parent={self.parent_message_id!r} "
                    f"preview_parent={self.parent_preview.parent_message_id!r}"
                )
        return self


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


class DurableProjectedAttachment(BaseModel):
    """One attachment as every Agent-visible message projection states it.

    Location-independent counterpart to ``ProjectedAttachment``: an Agent
    reads an absolute capability path, but a projection must not depend on a
    root the store does not own (``instance_root`` is never persisted), and a
    wait condition reads the same projection with no Task filesystem at all.
    ``path`` carries the same
    workspace-relative value operation payload v4 already stores for every
    attachment recorded before this projection existed, so no migration is
    needed to keep old and new rows in one shape; the field is named ``path``
    rather than ``private_path`` so a mailbox attachment is read through one
    key name whether the item belongs to the current Step (the live
    ``ProjectedAttachment.path``) or to a retained prior Step rebuilt from
    this durable model (RENDERED-PATH-003).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    path: str


MESSAGE_PREVIEW_CHARS = 512


def durable_attachments(
    attachments: tuple[ResourceAttachment, ...],
) -> tuple[DurableProjectedAttachment, ...]:
    """State each attachment by its location-independent suffix.

    Needs only the stored attachment, so a Message is presentable wherever it
    is read, including a wait condition that holds no Task filesystem. The
    absolute capability path is joined on when a Task's mailbox is rendered
    (``expand_attachment_paths``) and is never written into the projection.
    """

    return tuple(
        DurableProjectedAttachment(
            name=attachment_basename(attachment.name),
            path=attachment_relative_path(str(attachment.resource_id), attachment.name),
        )
        for attachment in attachments
    )


def projected_attachments(
    attachments: tuple[ResourceAttachment, ...],
    *,
    private_root: Path,
) -> tuple[ProjectedAttachment, ...]:
    """State canonical attachments at their absolute capability path.

    The Agent-facing tool projections that read a channel during a Step hold
    the Task-private root and name the same path the rendered mailbox names
    for a ``durable_attachments`` suffix. This absolute shape is never
    persisted.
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


def _absolute_capability_path(path: str, private_root: str) -> str:
    """Expand a stored attachment suffix with the Task private root.

    An absolute path is already the capability path and stays as written.
    Any other path is left unchanged, so a non-attachment field is not joined
    onto the private root.
    """

    if not private_root:
        return path
    candidate = Path(path)
    if candidate.is_absolute():
        return path
    parts = candidate.parts
    if len(parts) < 3 or parts[-3] != PRIVATE_ATTACHMENTS_ROOT_RELATIVE:
        return path
    return str(Path(private_root).resolve() / candidate)


def expand_attachment_paths(data: JsonObject, *, private_root: str) -> JsonObject:
    """Mailbox data with attachment suffixes expanded for this rendering."""

    attachments = data.get("attachments")
    if not isinstance(attachments, list) or not attachments:
        return data
    rewritten: list[JsonValue] = []
    changed = False
    for item in attachments:
        if not isinstance(item, dict):
            rewritten.append(item)
            continue
        path = item.get("path")
        if not isinstance(path, str):
            rewritten.append(item)
            continue
        absolute = _absolute_capability_path(path, private_root)
        if absolute == path:
            rewritten.append(item)
            continue
        changed = True
        updated: JsonObject = dict(item)
        updated["path"] = absolute
        rewritten.append(updated)
    if not changed:
        return data
    rendered: JsonObject = dict(data)
    rendered["attachments"] = rewritten
    return rendered


def _validated_message(message: Message) -> Message:
    if type(message) is not Message or message.meta.name != MESSAGE_POSTED:
        raise ValueError(
            "CommunicationMessagePresentation: expected exact canonical "
            "communication.message_posted Message; "
            f"actual_type={type(message).__module__}.{type(message).__qualname__} "
            f"name={message.meta.name!r}"
        )
    payload = _payload(message)
    return Message.model_validate(
        {
            "meta": message.meta.model_dump(mode="python", round_trip=True),
            "data": payload,
        }
    )


def _payload(message: Message) -> MessagePosted:
    return require_closed_frozen_model_instance(
        message.data,
        model_type=MessagePosted,
        location=(
            f"CommunicationMessagePresentation.message.data message_id={message.meta.id!r}"
        ),
    )


__all__ = [
    "MESSAGE_PREVIEW_CHARS",
    "AuthorizedCommunicationProjection",
    "CommunicationParentPreview",
    "DurableProjectedAttachment",
    "durable_attachments",
    "expand_attachment_paths",
    "project_agent_interaction_request",
    "projected_attachments",
]
