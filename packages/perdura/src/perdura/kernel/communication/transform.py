"""Pure communication Message presentation and guide contribution."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal, Protocol

from perdura.abi.execution.workdir import (
    PRIVATE_ATTACHMENTS_ROOT_RELATIVE,
    attachment_absolute_path,
    attachment_basename,
    attachment_relative_path,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    AgentVisibleMessageProjection,
    normalize_agent_visible_data,
)
from perdura.abi.plugin.channel import (
    AgentInteractionRequest,
    ModelPermissionRequestView,
    ProjectedAttachment,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
    interaction_answer,
)
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    ContextPermissionObject,
    FilesystemPermissionObject,
    McpServerPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    NetworkEndpointPermissionObject,
    PermissionDisclosure,
    PermissionLevel,
    PermissionObject,
    PluginBindingPermissionObject,
    SecretBindingPermissionObject,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.message_sender import (
    context_sender_guide,
    is_sent_by_viewer,
    other_context_sender,
)
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.primitive.identities import (
    ChannelId,
    MessageId,
)
from perdura.primitive.text import clip_cell
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_serializer,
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


def resolve_communication_projection(
    message: Message,
    payload: MessagePosted,
    context: AgentViewContext,
) -> AuthorizedCommunicationProjection:
    """Project authorized parent-preview and attachment data without I/O."""

    return AuthorizedCommunicationProjection(
        message_id=message.meta.id,
        channel_id=payload.channel_id,
        parent_message_id=message.meta.reply_to,
        parent_preview=_bounded_parent_preview(message, context),
        attachments=payload.attachments,
    )


def _bounded_parent_preview(
    message: Message,
    context: AgentViewContext,
) -> CommunicationParentPreview | None:
    parent_id = message.meta.reply_to
    if parent_id is None:
        return None
    matches = tuple(
        preview
        for preview in context.bounded_parent_previews
        if isinstance(preview, CommunicationParentPreview)
        and preview.parent_message_id == parent_id
    )
    if len(matches) != 1:
        raise ValueError(
            "resolve_communication_projection: expected one bounded parent preview; "
            f"message_id={message.meta.id!r} parent_id={parent_id!r} "
            f"matches={len(matches)}"
        )
    return matches[0]


class VisibleCommunicationParentPreview(BaseModel):
    """Bounded reply context with no routing identity in visible data."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1, max_length=512)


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


class VisibleApprovalPermission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    target: str
    level: PermissionLevel
    reason: str


class VisibleApprovalRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    intent: Literal[InteractionIntent.APPROVAL] = InteractionIntent.APPROVAL
    title: str | None
    permissions: tuple[VisibleApprovalPermission, ...]


def _approval_target(target: PermissionObject, context: AgentViewContext) -> str:
    match target:
        case FilesystemPermissionObject():
            return str(target.path)
        case NetworkEndpointPermissionObject():
            return f"{target.host}:{target.port}"
        case ContextPermissionObject():
            return next(
                (
                    name.public_path
                    for name in context.handle_names
                    if name.identity_value("context_id") == target.context_id
                ),
                "me.context"
                if context.viewer_endpoint_id == context_endpoint_id(target.context_id)
                else "the selected Agent",
            )
        case ChannelPermissionObject():
            return next(
                (
                    name.public_path
                    for name in context.handle_names
                    if name.identity_value("channel_id") == target.channel_id
                ),
                "the selected Channel",
            )
        case McpServerPermissionObject():
            return f"MCP server {target.name!r}"
        case PluginBindingPermissionObject():
            return f"plugin {target.package_name!r}"
        case SecretBindingPermissionObject():
            return f"secret {str(target.name)!r}"
        case MessagingAccountPermissionObject():
            return f"{target.platform} account {target.profile_name!r}"
        case MessagingCounterpartPermissionObject():
            return f"{target.counterpart_kind.value} {target.counterpart_id!r}"
        case _:
            return target.kind.value.replace("_", " ")


def _approval_reason(reason: str, context: AgentViewContext) -> str:
    prefix = "Permission required for "
    if not reason.startswith(prefix):
        return reason
    operation = reason.removeprefix(prefix).splitlines()[0]
    snapshot = context.tool_docs_snapshot
    if snapshot is None:
        return "Permission for the requested effect"
    names = {
        spec.qualified_name
        for spec in snapshot.tool_specs
        if spec.execution is not None and operation in spec.execution.kernel_ops
    }
    names.update(
        f"{handle.handle_type}.{method.name}"
        for handle in snapshot.handle_specs
        for method in handle.methods
        if operation in method.kernel_ops
    )
    return "Permission for " + (
        next(iter(names)) if len(names) == 1 else "the requested effect"
    )


def _visible_request(
    content: InteractionRequestContent, context: AgentViewContext
) -> AgentInteractionRequest | VisibleApprovalRequest:
    request = project_agent_interaction_request(content)
    if not isinstance(request, ApprovalRequest):
        return request
    return VisibleApprovalRequest(
        title=request.title,
        permissions=tuple(
            VisibleApprovalPermission(
                target=_approval_target(requirement.object, context),
                level=requirement.level,
                reason=_approval_reason(permission.reason, context),
            )
            for permission in request.permissions
            for requirement in permission.requirements
        ),
    )


class VisibleInteractionRequestContent(BaseModel):
    """Interaction request content without the private target Task identity.

    An approval's button labels are each surface's own wording, localized
    where it renders the card; the Agent reads what it asked, never what the
    person's buttons say.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageContentKind.INTERACTION_REQUEST]
    request: AgentInteractionRequest | VisibleApprovalRequest

    @field_serializer("request")
    def _without_surface_labels(
        self, request: AgentInteractionRequest | VisibleApprovalRequest
    ) -> JsonObject:
        dumped: JsonObject = request.model_dump(mode="json")
        if isinstance(request, ApprovalRequest):
            for label in _APPROVAL_SURFACE_LABELS:
                dumped.pop(label)
        return dumped


_APPROVAL_SURFACE_LABELS = ("approve_label", "always_label", "deny_label")


class VisibleInteractionResponseContent(BaseModel):
    """An interaction answer, stated as the value its request Handle's ``get()`` returns.

    The reply is the delivery of the request's result, so it states the answer
    once, in the one shape ``interaction_answer`` gives the Handle's ``get()``
    (INTERACTION-ANSWER-IS-ITS-RESULT), not the wire response it was built from.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[MessageContentKind.INTERACTION_RESPONSE]
    answer: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="communication.interaction_answer"),
    ]


VisibleCommunicationContent = Annotated[
    TextMessageContent
    | MediaMessageContent
    | VisibleInteractionRequestContent
    | VisibleInteractionResponseContent,
    Field(discriminator="kind"),
]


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


class DurableCommunicationMessageProjection(BaseModel):
    """Closed per-Message action data with a location-independent attachment path.

    Routing stays in private runtime state. ``attachments[].path`` is the
    workspace-relative suffix. The absolute capability path is computed when
    the mailbox is rendered, from the Task private root, and is not stored.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    content: VisibleCommunicationContent
    attachments: tuple[DurableProjectedAttachment, ...]
    parent_preview: VisibleCommunicationParentPreview | None


class AuthorizedCommunicationContextResolver(Protocol):
    """Resolve only capabilities already authorized for the frozen agent view."""

    def __call__(
        self,
        message: Message,
        payload: MessagePosted,
        context: AgentViewContext,
    ) -> AuthorizedCommunicationProjection: ...


class CommunicationMessagePresentation:
    """Exact per-Message communication projection."""

    def __init__(
        self,
        *,
        context_resolver: AuthorizedCommunicationContextResolver = resolve_communication_projection,
    ) -> None:
        self._context_resolver = context_resolver

    def __call__(
        self,
        source: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        message = _validated_message(source)
        payload = _payload(message)
        raw_resolution = self._context_resolver(message, payload, context)
        resolved = _validated_resolution(raw_resolution)
        _validate_resolution(message, payload, resolved, context)
        sent_by_viewer = is_sent_by_viewer(payload, context)
        projection = DurableCommunicationMessageProjection(
            content=_visible_content(
                payload.content, message_id=message.meta.id, context=context
            ),
            attachments=durable_attachments(resolved.attachments),
            parent_preview=(
                VisibleCommunicationParentPreview(
                    text=clip_cell(
                        resolved.parent_preview.text,
                        (
                            _OWN_MESSAGE_PARENT_PREVIEW_CHARS
                            if sent_by_viewer
                            else MESSAGE_PREVIEW_CHARS
                        ),
                    )
                )
                if resolved.parent_preview is not None
                else None
            ),
        )
        return AgentVisibleMessageProjection(
            data=normalize_agent_visible_data(projection)
        )


# The Agent wrote its own reply, so the preview of what it answered only has to
# identify the parent; its opening words do (GTE-PREVIEW-001). Every other
# viewer states what a reply answers in full, up to MESSAGE_PREVIEW_CHARS.
_OWN_MESSAGE_PARENT_PREVIEW_CHARS = 80
MESSAGE_PREVIEW_CHARS = 512


def communication_message_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """State the one fact this item needs beyond what its body already says.

    A Task's own posted message enters its own inbox and wakes it
    (``kernel/job/task_inbox_projection.py``), so the item that woke the Task
    may be its own words coming back (``is_sent_by_viewer``). The sender's
    own receipt carries no guide (GTE-RECEIPT-001): the static
    instruction states once what a receipt is, and the sender is never told to
    reply to itself.

    An item another Task sent -- the viewing Task's parent or a child -- is
    ``agent`` data and names its sender instead (``context_sender_guide``): it is
    answered with ``reply(text)`` and carries none of the user interaction
    methods, because only a user approves.

    For an ordinary inbound item, answering it is ``reply(text)`` on this
    item -- that is how the requester receives the answer. Yes/no and
    irreversible authorization the Agent needs FROM them still go through
    ``request_confirmation`` on this item. ``reply(...)`` is an in-band send
    and does not wait for or collect an answer. The per-message guide states
    the answer path before confirmation so a requester receives the result.
    """

    channel_route = (
        "Reply to this message with await me.mailbox[step][i].reply(text).",
    )
    payload = _payload(message)
    if context.viewer_endpoint_id is None or is_sent_by_viewer(payload, context):
        return ()
    if isinstance(payload.content, InteractionResponseContent) and isinstance(
        payload.content.response, ApprovalResponse
    ):
        if payload.content.response.decision is ApprovalDecision.DENY:
            return (
                "Permission was denied. The refused effect did not run; "
                "change the operation or report the blocker, without bypassing the refusal.",
            )
        return (
            "Permission was approved for that exact request. A call that stopped "
            "waiting for it did not run and was not replayed; call it again if "
            "the operation is still needed.",
        )
    if other_context_sender(payload, context) is not None:
        return context_sender_guide(payload, context)
    return channel_route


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


def _visible_content(
    content: MessageContent, *, message_id: MessageId, context: AgentViewContext
) -> VisibleCommunicationContent:
    if isinstance(content, TextMessageContent):
        return content
    if isinstance(content, MediaMessageContent):
        return content
    if isinstance(content, InteractionRequestContent):
        return VisibleInteractionRequestContent(
            kind=content.kind,
            request=_visible_request(content, context),
        )
    return VisibleInteractionResponseContent(
        kind=content.kind,
        answer=interaction_answer(
            response_message_id=str(message_id), response=content.response
        ),
    )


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


def _validate_resolution(
    message: Message,
    payload: MessagePosted,
    resolved: AuthorizedCommunicationProjection,
    context: AgentViewContext,
) -> None:
    expected_identity = (
        message.meta.id,
        payload.channel_id,
        message.meta.reply_to,
        payload.attachments,
    )
    actual_identity = (
        resolved.message_id,
        resolved.channel_id,
        resolved.parent_message_id,
        resolved.attachments,
    )
    if actual_identity != expected_identity:
        raise ValueError(
            "CommunicationMessagePresentation.project: resolver changed canonical "
            f"identity; expected={expected_identity!r} actual={actual_identity!r}"
        )
    if (
        resolved.parent_preview is not None
        and resolved.parent_preview not in context.bounded_parent_previews
    ):
        raise ValueError(
            "CommunicationMessagePresentation.project: parent preview must be present "
            "in AgentViewContext.bounded_parent_previews; "
            f"message_id={message.meta.id!r}"
        )


def _validated_resolution(
    resolution: AuthorizedCommunicationProjection,
) -> AuthorizedCommunicationProjection:
    """Reconstruct scalar fields without erasing concrete capability types."""

    return AuthorizedCommunicationProjection.model_validate(
        {
            "message_id": resolution.message_id,
            "channel_id": resolution.channel_id,
            "parent_message_id": resolution.parent_message_id,
            "parent_preview": resolution.parent_preview,
            "attachments": resolution.attachments,
        }
    )


__all__ = [
    "MESSAGE_PREVIEW_CHARS",
    "AuthorizedCommunicationContextResolver",
    "AuthorizedCommunicationProjection",
    "CommunicationMessagePresentation",
    "CommunicationParentPreview",
    "DurableCommunicationMessageProjection",
    "DurableProjectedAttachment",
    "VisibleCommunicationContent",
    "VisibleCommunicationParentPreview",
    "VisibleInteractionRequestContent",
    "communication_message_guide",
    "durable_attachments",
    "expand_attachment_paths",
    "project_agent_interaction_request",
    "projected_attachments",
]
