"""Pure canonical-Message to agent-visible projection contracts."""

from __future__ import annotations

import math
from enum import StrEnum, unique
from typing import Annotated, Literal, Protocol, Self, runtime_checkable

from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageAuthority,
    MessageSource,
    RuntimeMessageSource,
    require_closed_frozen_model,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_visibility import MessageVisibility
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.temporal import (
    AgentVisibleTimestamp,
    validate_agent_visible_timestamp,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.shape_documentation import shape_doc_from_model
from perdura.primitive.identities import (
    ContextId,
    DeliveryId,
    EndpointId,
    MessageId,
    PluginName,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializeAsAny,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic import JsonValue as PydanticJsonValue

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)


def normalize_agent_visible_data(
    model: BaseModel,
) -> JsonObject:
    """Freeze one validated projection model into the public JSON shape."""

    require_closed_frozen_model(model, location="AgentVisibleMessage.data")
    return _JSON_OBJECT_ADAPTER.validate_python(model.model_dump(mode="json"))


def _require_model_tuple(value: object, *, field_name: str) -> object:
    if not isinstance(value, tuple):
        raise ValueError(f"{field_name} must be a tuple of validated Pydantic models")
    for item in value:
        if not isinstance(item, BaseModel):
            raise ValueError(f"{field_name} requires a validated Pydantic model")
        require_closed_frozen_model(item, location=field_name)
    return value


def _require_optional_model(value: object, *, field_name: str) -> object:
    if value is None:
        return value
    if not isinstance(value, BaseModel):
        raise ValueError(f"{field_name} requires a validated Pydantic model")
    require_closed_frozen_model(value, location=field_name)
    return value


class EndpointAuthorityBinding(BaseModel):
    """One registered endpoint's resolved authority, bounded projection input.

    `AgentViewContext` carries a tuple of these rather than a `dict`: schema
    closure rejects mutable/open containers,
    so a tuple of frozen models is the only admissible shape for the
    endpoint-to-authority bindings `_visible_meta` reads.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    endpoint_id: EndpointId
    authority: MessageAuthority
    context_id: ContextId | None = None


class WorkItemGoalBinding(BaseModel):
    """One WorkItem identity paired with the goal that addresses it.

    A Work lifecycle fact's canonical payload is nothing but identifiers, and
    the address the Agent actually holds for a WorkItem is its goal, on the
    Handle bound under a public name. This binding is supplied at projection
    time, the same shape `endpoint_authorities` already uses, so the pure
    projection resolves the goal without reaching for Job state
    (IDENTIFIER-POLICY-003).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    work_item_id: str = Field(min_length=1)
    goal: str
    # The owning Task and whether the item is still open: what a guide needs
    # to speak about the viewing Task's own open commitments without reading
    # Job state.
    context_id: str = ""
    is_open: bool = False


class DeliveredHandleResult(BaseModel):
    """The value an asynchronous Handle's ``get()`` returns, delivered unread.

    A wrapper rather than a bare value so that a result which is JSON ``null``
    stays distinct from no delivered result at all.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: Annotated[
        PydanticJsonValue,
        ExternalProtocolData(protocol="handle.result.value"),
    ]


class HandleResultBinding(BaseModel):
    """One ``handle.ready`` in a batch's input, paired with what it delivers.

    The readiness payload carries no result: the Operation's recorded terminal
    result is the authority, projected through the Handle type's own result
    projection when the Step input is built. ``call``, ``step`` and
    ``line`` name the call that created the Handle and are ``None`` when not
    recorded.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: str = Field(min_length=1)
    message_id: MessageId | None = None
    context_id: ContextId | None = None
    outcome: OperationOutcome | None = None
    handle_type: str | None = None
    delivered: DeliveredHandleResult | None = None
    call: str | None = None
    step: int | None = None
    line: int | None = None


class DeliveryModelDisclosureBinding(BaseModel):
    """One projected delivery tied to its canonical Host-private model request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    model_id: str = Field(min_length=1)


class IMActivationActionReason(StrEnum):
    BOT_FIRST_UNAVAILABLE = "bot_first_unavailable"


class IMActivationRequiredUserAction(StrEnum):
    SEND_FIRST_MESSAGE = "send_first_message"


class IMActivationUserAction(BaseModel):
    """A pending IM connection needs a user action, stated without UI language."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    platform: str = Field(min_length=1)
    name: str = Field(min_length=1)
    reason: IMActivationActionReason = IMActivationActionReason.BOT_FIRST_UNAVAILABLE
    required_user_action: IMActivationRequiredUserAction = (
        IMActivationRequiredUserAction.SEND_FIRST_MESSAGE
    )


class IMActivationUserActionBinding(BaseModel):
    """One existing delivery notice joined to its still-pending IM activation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    delivery_id: DeliveryId
    action: IMActivationUserAction


class HandleNameBinding(BaseModel):
    """A canonical Handle identity paired with its current public name."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    handle_type: str
    public_path: str
    identity: tuple[tuple[str, str], ...]

    def identity_value(self, key: str) -> str | None:
        return next((value for name, value in self.identity if name == key), None)


class AgentViewContext(BaseModel):
    """Bounded immutable values available to pure projection code."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    viewer_role: AgentRole | None = None
    handle_names: tuple[HandleNameBinding, ...] = ()
    bounded_parent_previews: tuple[SerializeAsAny[BaseModel], ...] = ()
    media_budget: SerializeAsAny[BaseModel] | None = None
    timezone_policy: SerializeAsAny[BaseModel] | None = None
    tool_docs_snapshot: ToolDocsSnapshot | None = None
    # Every currently registered endpoint's resolved MessageAuthority, the
    # sole input _visible_meta reads to project an EndpointMessageSource's
    # authority (MESSAGE-AUTHORITY-003).
    endpoint_authorities: tuple[EndpointAuthorityBinding, ...] = ()
    # The endpoint identity of the Task whose Step this projection serves,
    # `None` for a projection serving no Task (the glance projection). Carried
    # here for the same reason `endpoint_authorities` is: a pure projection
    # states whose view it renders only from the context it was given, never by
    # deriving the viewer's identity from the payload it is projecting.
    viewer_endpoint_id: EndpointId | None = None
    # The endpoint of the viewing Task's parent Task, the Task whose task
    # description it was created with; `None` for a root Task. A message from
    # it is agent data, and this is what lets a projection name its sender as
    # the parent.
    requester_endpoint_id: EndpointId | None = None
    # Every WorkItem this Job currently holds, keyed by identity and carrying
    # the goal that replaces it in a visible Work lifecycle projection.
    work_item_goals: tuple[WorkItemGoalBinding, ...] = ()
    # Every handle.ready in this batch's inbox messages, paired with the result
    # it delivers and the call that created its Handle -- what
    # `HandleReadyPresentation` and `handle_ready_guide` read, supplied the same
    # way `work_item_goals` is.
    handle_results: tuple[HandleResultBinding, ...] = ()
    delivery_model_disclosures: tuple[DeliveryModelDisclosureBinding, ...] = ()
    im_activation_user_actions: tuple[IMActivationUserActionBinding, ...] = ()
    # Applied mount capability roots, so a job.changed mount line can list
    # what that binding now holds without a second Agent Step. Empty when
    # the projection has no Task filesystem (glance).

    @field_validator("bounded_parent_previews", mode="before")
    @classmethod
    def _require_validated_model_tuples(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        field_name = info.field_name or "AgentViewContext value"
        return _require_model_tuple(value, field_name=field_name)

    @field_validator("work_item_goals", mode="before")
    @classmethod
    def _require_validated_work_item_goals(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        field_name = info.field_name or "AgentViewContext value"
        return _require_model_tuple(value, field_name=field_name)

    @field_validator(
        "endpoint_authorities",
        "handle_results",
        "delivery_model_disclosures",
        "im_activation_user_actions",
        mode="before",
    )
    @classmethod
    def _require_validated_endpoint_authorities(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        field_name = info.field_name or "AgentViewContext value"
        return _require_model_tuple(value, field_name=field_name)

    @field_validator("media_budget", "timezone_policy", mode="before")
    @classmethod
    def _require_validated_optional_models(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        field_name = info.field_name or "AgentViewContext value"
        return _require_optional_model(value, field_name=field_name)


MESSAGE_POSTED: MessageName = parse_message_name("communication.message_posted")
"""The name of a communication Message posted through a Channel."""


@unique
class MailboxItemKind(StrEnum):
    """Whether a mailbox item is a Channel message or a record.

    Only a message carries reply capability; every tool result,
    receipt, report and guide is a record. The kind is derived from the name
    and is never stored.
    """

    MESSAGE = "message"
    RECORD = "record"


def mailbox_item_kind(name: str) -> MailboxItemKind:
    """The one decision of message versus record, over a mailbox item's name.

    Taken by name because three representations ask it: the canonical
    Message the Host binds reply Handles over, the visible projection the
    prompt renders, and the sandbox item whose meta is a mapping.
    """

    if name == MESSAGE_POSTED:
        return MailboxItemKind.MESSAGE
    return MailboxItemKind.RECORD


def resolve_message_source_authority(
    source: MessageSource,
    endpoint_authorities: tuple[EndpointAuthorityBinding, ...],
) -> MessageAuthority:
    """The one resolver total over canonical state (MESSAGE-AUTHORITY-002).

    A pure ABI-level function over ``MessageSource``/``EndpointAuthorityBinding``
    alone, so a Plugin-owned guide contributor may resolve authority without
    importing kernel.

    A `RuntimeMessageSource` resolves to the content authority its producer
    declared, `RUNTIME` or `EXTERNAL`. An `EndpointMessageSource` is looked
    up in the supplied bindings, each already resolved by
    `resolve_endpoint_authority` for a currently registered endpoint; an
    endpoint with no registered descriptor -- absent from the bindings --
    raises a boundary `ValueError` naming it. There is no default member, no
    fallback, and no unresolved state.
    """

    if isinstance(source, RuntimeMessageSource):
        return source.content_authority
    for binding in endpoint_authorities:
        if binding.endpoint_id == source.endpoint_id:
            return binding.authority
    raise ValueError(
        "resolve_message_source_authority: no registered endpoint descriptor; "
        f"endpoint_id={source.endpoint_id!r}"
    )


def viewer_open_work_items(
    context: AgentViewContext,
) -> tuple[WorkItemGoalBinding, ...]:
    """The viewing Task's own open WorkItems, as the context binds them.

    A pure ABI-level helper over ``AgentViewContext``/``WorkItemGoalBinding``
    alone, so both a kernel guide contributor and a Plugin-owned guide
    contributor (which may not import kernel, per the architecture DAG) can
    share one authority instead of each re-deriving it.
    """

    viewer = context.viewer_endpoint_id
    if viewer is None:
        return ()
    return tuple(
        binding
        for binding in context.work_item_goals
        if binding.is_open
        and binding.context_id
        and context_endpoint_id(binding.context_id) == viewer
    )


class AgentVisibleMessageMeta(BaseModel):
    """Canonical identity and causality visible for one mailbox message."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    name: MessageName
    source: MessageSource
    authority: MessageAuthority
    sender_context_id: ContextId | None = None
    at: AgentVisibleTimestamp
    reply_to: MessageId | None = None
    caused_by: MessageId | None = None

    @field_validator("at", mode="before")
    @classmethod
    def _validate_at(cls, value: object) -> AgentVisibleTimestamp:
        return validate_agent_visible_timestamp(value)


# The Agent reads a mailbox item's ``meta`` as a plain dict, ``item.meta["at"]``
# (``_RuntimeMailboxItem.meta`` returns ``model_dump(mode="json")``), so this is
# the one list of its keys. Every Agent-visible text that names ``meta`` renders
# it through ``inline_shape_text`` rather than typing the keys again. ``at`` is an
# ISO-8601 string in the Task's timezone, never a number. ``reply_to`` and
# ``caused_by`` default to ``None`` on the model, so the derivation marks them
# optional; the dump still always carries both keys.
MAILBOX_META_SHAPE = shape_doc_from_model(
    AgentVisibleMessageMeta,
    name="MailboxMetaDict",
    summary="Identity and causality of one mailbox item, read as item.meta.",
    descriptions={
        "message_id": "This message's canonical identity.",
        "name": "The stable semantic type of the fact, such as tool.result.",
        "source": (
            "Who produced it: kind 'endpoint' with an endpoint_id, or kind "
            "'runtime' with a component_id."
        ),
        "authority": (
            "What its content may do: 'user', 'external', 'runtime' or 'agent'."
        ),
        "sender_context_id": "The registered sending agent Context, or None for another source.",
        "at": (
            "When it happened, an ISO-8601 string in the Task's timezone -- a "
            "string, not a number, so it supports no arithmetic."
        ),
        "reply_to": "The message this one replies to, or None; always present.",
        "caused_by": "The message that caused this one, or None; always present.",
    },
    type_text={
        "sender_context_id": "str | None",
        "message_id": "str",
        "name": "str",
        "source": "dict[str, str]",
        "authority": "Literal['user', 'external', 'runtime', 'agent']",
        "at": "str",
        "reply_to": "str | None",
        "caused_by": "str | None",
    },
)


class AgentVisibleMessageMemoryHit(BaseModel):
    """One automatic recall hit attached to a single mailbox message.

    Distinct from `perdura.abi.plugin.memory_records.MemoryRecord`: this is the
    bounded, durable-stable excerpt the Agent sees, not the durable record itself.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    """The store the hit came from. A hit recorded before the instance store
    existed came from the Job's own, the only store there was."""
    path: str
    title: str
    excerpt: str
    score: float
    tags: tuple[str, ...] = ()
    markers: tuple[str, ...] = ()
    """The status the concept carries (`memory_record_markers`); empty for a
    plain one, and for a hit recorded before markers existed."""

    @model_validator(mode="after")
    def _require_path(self) -> Self:
        if not self.path.strip():
            raise ValueError(
                "AgentVisibleMessageMemoryHit._require_path: path must be a "
                f"non-empty concept path; actual={self.path!r}"
            )
        return self

    @field_validator("score")
    @classmethod
    def _require_finite_score(cls, value: float) -> float:
        if math.isnan(value) or math.isinf(value):
            raise ValueError(
                "AgentVisibleMessageMemoryHit.score must be a finite number; "
                f"actual={value!r}"
            )
        return value


@unique
class AgentContentBlockKind(StrEnum):
    """Discriminator for one neutral Provider-message content block.

    The one enum authority for the `type` discriminator every neutral content
    block (plain text, `media_ref`) spells across the main Agent loop. A `StrEnum`
    member compares and serializes as its value, so every JSON boundary that
    reads or writes this discriminator keeps emitting the exact wire strings
    `"text"`/`"media_ref"` unchanged.
    """

    TEXT = "text"
    MEDIA_REF = "media_ref"


class MediaRefBlock(BaseModel):
    """One neutral media content block, the one media contract the main Agent
    loop carries to every provider adapter.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal[AgentContentBlockKind.MEDIA_REF] = AgentContentBlockKind.MEDIA_REF
    path: str = Field(min_length=1)
    filename: str = ""
    media_type: str = Field(min_length=1)
    sha256: str = Field(min_length=1)
    source_path: str = Field(min_length=1)
    # Stable identity of the immutable bytes materialized at ``path``.
    resource_id: str = Field(min_length=1)
    # The 1-based page a shown PDF asked for and the PDF's page count; the
    # shared media planner selects the sent pages from them. Unset for a block
    # that names no page.
    page: int | None = Field(default=None, ge=1)
    page_count: int | None = Field(default=None, ge=1)


class AgentVisibleMessage(BaseModel):
    """Pure disposable mailbox projection with five visible sections."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    meta: AgentVisibleMessageMeta
    data: JsonObject
    guide: tuple[str, ...] = ()
    memory: tuple[AgentVisibleMessageMemoryHit, ...] = ()
    # Ordered neutral media blocks a producer (e.g. a future `file.show`
    # projection) attaches to this exact message. Never rendered into `data`
    # or flattened text; a Provider adapter's own input assembly is the sole
    # consumer.
    media: tuple[MediaRefBlock, ...] = ()

    @field_validator("data", mode="before")
    @classmethod
    def _normalize_validated_data(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        if isinstance(value, BaseModel):
            return normalize_agent_visible_data(value)
        if not isinstance(value, dict):
            raise ValueError(
                "AgentVisibleMessage.data requires one JSON object; "
                f"actual_type={type(value).__name__!r}"
            )
        return _JSON_OBJECT_ADAPTER.validate_python(value)


def is_tool_result_envelope(data: JsonObject) -> bool:
    """Whether one visible payload is a tool result's envelope.

    The envelope is the shape `tool_result_family` projects: the called tool's
    name beside the result's own `gist`. Both members are required, because a
    payload that merely happens to carry a `gist` field is not one.
    """

    return isinstance(data.get("tool"), str) and "gist" in data


def agent_visible_gist(data: JsonObject) -> JsonValue:
    """The body an Agent reads for one visible Message -- the single rule.

    A tool result is read as the result, not as the envelope carrying it, so
    a tool-result envelope yields its inner `gist`; every other visible
    payload is its own gist. Both the sandbox mailbox item (`item.gist`) and
    the binding a Work wait's `cel_condition` is evaluated over call this, so
    an Agent can test a condition against an item it already holds
    (WAIT-VIEW-002-THE-GIST-RULE-HAS-ONE-AUTHORITY).
    """

    if is_tool_result_envelope(data):
        return data["gist"]
    return data


@runtime_checkable
class ContextGoalReference(Protocol):
    """The current Context signature anchored to its committed opening Message."""

    @property
    def context_id(self) -> ContextId: ...

    @property
    def opened_message_id(self) -> MessageId: ...


@runtime_checkable
class AgentVisibleMessageCarrier(Protocol):
    """A sandbox-visible mailbox item exposing its identity through JSON meta.

    Every real caller of this Protocol (a Work ref, a `reply_to` anchor)
    receives its value from Agent code such as `me.mailbox[step][index]`,
    which is always a runtime mailbox item (`_RuntimeMailboxItem` in
    `perdura.infra.runtime.sandbox.bootstrap`): its `meta` is a JSON-object
    projection, not the frozen `AgentVisibleMessageMeta` model, and the body
    is `gist`.

    The kernel-side `AgentVisibleMessage`/`Message` model keeps `meta` as that
    frozen model and is read through plain attribute access; it is a different,
    correctly-typed access form and does not need to satisfy this Protocol,
    because it never crosses into Agent code unwrapped.
    """

    @property
    def meta(self) -> JsonObject: ...


class AgentVisibleMessageProjection(BaseModel):
    """Structured visible projection before guide assembly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    data: JsonObject
    # Ordered neutral media blocks this projection contributes to its
    # eventual `AgentVisibleMessage.media`. Defaults empty so every existing
    # `project()` implementation, which never passes `media=`, keeps
    # producing a text-only projection untouched.
    media: tuple[MediaRefBlock, ...] = ()

    @field_validator("data", mode="before")
    @classmethod
    def _normalize_validated_data(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        return AgentVisibleMessage._normalize_validated_data(value, info)


@runtime_checkable
class MessageProjector(Protocol):
    """Project one canonical Message to zero or one visible data object."""

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection | None: ...


class MessagePresentation(BaseModel):
    """The structured projection authority for one canonical Message."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    projector: MessageProjector


class MessagePresentationRegistration(BaseModel):
    """One exact Message target, its presentation, and who it is for.

    `visibility` has no default: a registration that states how a Message is
    rendered without stating which Tasks receive it is unrepresentable, which
    is what removes "registered but can never arrive" as a reachable state.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    target: MessageName
    presentation: MessagePresentation
    visibility: MessageVisibility
    tool_result_plugin: PluginName | None = None


@runtime_checkable
class MessageGuideContributor(Protocol):
    """One synchronous pure instruction projection for a canonical Message."""

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> tuple[str, ...]: ...


class MessageGuideContribution(BaseModel):
    """One named guide contribution targeting an exact canonical Message.

    ``injection_rule`` is the author's static statement of the trigger — this
    contributor runs when a Message of ``target`` is projected to the Agent —
    and of what the contribution adds. The prose the contributor produces is
    computed per Message against live state and cannot be stated in advance;
    the rule can, and a bare ``contributor_id`` says nothing a reader can act on.
    """

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        arbitrary_types_allowed=True,
    )

    target: MessageName
    contributor_id: str
    contributor: MessageGuideContributor
    injection_rule: str

    @model_validator(mode="after")
    def _require_contributor_id(self) -> Self:
        normalized = self.contributor_id.strip()
        if not normalized or normalized != self.contributor_id:
            raise ValueError(
                "MessageGuideContribution.contributor_id must be non-empty "
                "normalized text"
            )
        return self

    @model_validator(mode="after")
    def _require_injection_rule(self) -> Self:
        normalized = self.injection_rule.strip()
        if not normalized or normalized != self.injection_rule:
            raise ValueError(
                "MessageGuideContribution.injection_rule must be non-empty "
                "normalized text; "
                f"target={self.target!r} contributor_id={self.contributor_id!r} "
                f"actual={self.injection_rule!r}"
            )
        return self


__all__ = [
    "MAILBOX_META_SHAPE",
    "MESSAGE_POSTED",
    "AgentContentBlockKind",
    "AgentViewContext",
    "AgentVisibleMessage",
    "AgentVisibleMessageCarrier",
    "AgentVisibleMessageMemoryHit",
    "AgentVisibleMessageMeta",
    "AgentVisibleMessageProjection",
    "DeliveredHandleResult",
    "DeliveryModelDisclosureBinding",
    "EndpointAuthorityBinding",
    "HandleResultBinding",
    "IMActivationActionReason",
    "IMActivationRequiredUserAction",
    "IMActivationUserAction",
    "IMActivationUserActionBinding",
    "MailboxItemKind",
    "MediaRefBlock",
    "MessageGuideContribution",
    "MessageGuideContributor",
    "MessagePresentation",
    "MessagePresentationRegistration",
    "MessageProjector",
    "WorkItemGoalBinding",
    "agent_visible_gist",
    "is_tool_result_envelope",
    "mailbox_item_kind",
    "resolve_message_source_authority",
    "viewer_open_work_items",
]
