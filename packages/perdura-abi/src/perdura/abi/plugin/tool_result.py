"""Exact Plugin-owned visible projections for recorded tool syscalls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from perdura.abi.execution.agent_failure import agent_error_text
from perdura.abi.execution.syscall import SyscallError, SyscallResult
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    revalidate_closed_frozen_model,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    MessageGuideContribution,
    MessagePresentation,
    MessagePresentationRegistration,
    normalize_agent_visible_data,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    OperationOriginRunAudience,
    WakeNever,
)
from perdura.abi.plugin.capability import (
    published_requestable_alternatives,
    published_requestable_permissions,
)
from perdura.abi.plugin.permission import PermissionRequest
from perdura.abi.tool.async_result import HandleNotReady
from perdura.abi.tool.documentation_snapshot import (
    render_next_call_guide,
    resolve_recorded_call_name,
)
from perdura.primitive.identities import OperationId, PluginName, SchemaVersion
from pydantic import (
    BaseModel,
    ConfigDict,
    JsonValue,
    field_validator,
    model_validator,
)

# The one name of the call that asks a person for a permission, in the form
# every guide names a Handle method: its Handle type, then the method. The
# docs snapshot resolves it to the method's contract, and the Agent calls it on
# a Handle of that type it holds. `UserChannelReplyHandle` and
# `IMSessionHandle` share this contract (`contract_shared_with`).
ESCALATION_CONTRACT = "UserChannelHandle.request_approval"
PERMISSION_DENIAL_CONTRIBUTOR_ID = "permission-denial-next-call"


class PluginToolResultPayload(BaseModel):
    """One visible projection causally anchored to an internal syscall terminal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    tool_name: str
    result: SyscallResult | None = None
    error: SyscallError | None = None

    @field_validator("tool_name")
    @classmethod
    def _validate_tool_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("PluginToolResultPayload.tool_name must be non-empty")
        return normalized

    @model_validator(mode="after")
    def _require_one_terminal(self) -> PluginToolResultPayload:
        if (self.result is None) == (self.error is None):
            raise ValueError(
                "PluginToolResultPayload requires exactly one result or error"
            )
        return self


class PluginToolResultAgentView(BaseModel):
    """The Agent-visible view of one tool result: the call and its outcome.

    MBX-004/MBX-014, ``agent_projections.toml`` invariant 1. ``tool`` is the
    callable exactly as ``[Capabilities]`` would name it: a module tool's own
    catalog ``qualified_name``, or ``HandleType.method`` for a Handle method,
    resolved from the persisted ``PluginToolResultPayload.tool_name`` through
    :func:`resolve_recorded_call_name` when a docs snapshot is available (it
    is not in Glance's narrower context, so the recorded name passes through
    verbatim there). ``gist`` is what the tool authored for this row: the
    return value for a callable that declared ``value``, the tool's digest for
    one that declared ``digest``. The persisted ``SyscallResult.value`` is that
    gist; the only thing done to it here is that every Handle inside it is
    projected to its state fields (see :func:`_project_returned_value`),
    never its raw identity model.
    ``operation_id`` is deliberately absent here: the one case an Agent must
    pass it back -- a permission escalation -- is served by
    :func:`plugin_tool_result_permission_denial_guides`, which reads it off
    the persisted ``PluginToolResultPayload`` rather than off this view.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool: str
    gist: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="plugin.tool_result.agent_view.gist"),
    ] = None
    error: str | None = None


@dataclass(frozen=True)
class PluginToolResultPresentation:
    """Pure exact presentation owned by one pinned Plugin package."""

    name: PluginName

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        payload = self._payload(message)
        view = _agent_view(payload, context)
        return AgentVisibleMessageProjection(data=normalize_agent_visible_data(view))

    def _payload(self, message: Message) -> PluginToolResultPayload:
        expected_name = plugin_tool_result_message_name(self.name)
        if message.meta.name != expected_name:
            raise ValueError(
                "PluginToolResultPresentation received another Plugin Message; "
                f"expected={expected_name!r} actual={message.meta.name!r}"
            )
        return revalidate_closed_frozen_model(
            message.data,
            model_type=PluginToolResultPayload,
            location=f"PluginToolResultPresentation[{self.name}].payload",
        )


def _agent_view(
    payload: PluginToolResultPayload,
    context: AgentViewContext,
) -> PluginToolResultAgentView:
    tool = _resolved_tool_name(payload.tool_name, context)
    if payload.error is not None:
        # The row is where this failure is stated, so it always states it.
        return PluginToolResultAgentView(
            tool=tool, error=agent_error_text(payload.error, stated_by_row=False)
        )
    if payload.result is None:
        raise ValueError(
            "PluginToolResultPresentation: payload carries neither result nor "
            f"error; tool_name={payload.tool_name!r}"
        )
    return PluginToolResultAgentView(
        tool=tool,
        gist=_project_returned_value(payload.result.value),
    )


def _resolved_tool_name(tool_name: str, context: AgentViewContext) -> str:
    """The call as ``[Capabilities]`` would name it, when a snapshot is in hand.

    Glance builds a narrower ``AgentViewContext`` with no ``tool_docs_snapshot``
    (``app/glance_use_cases.py``), so the recorded name passes through
    unresolved there rather than failing.
    """

    snapshot = context.tool_docs_snapshot
    if snapshot is None:
        return tool_name
    return resolve_recorded_call_name(snapshot, tool_name) or tool_name


def _project_returned_value(value: JsonValue) -> JsonValue:
    """Project every Handle inside a returned value to its state, recursively.

    A Handle crosses the syscall boundary as
    ``BaseHandle.tool_result_data()``'s JSON shape
    (``kernel/task/public_value_projection.py:project_agent_json``): a
    dict marked ``_is_handle=True`` that also carries the Handle's raw
    identity fields (a WorkItem's ``work_item_id`` among them) and its
    ``handle_states``. MBX-004 forbids the identity fields reaching the
    Agent; this keeps only the Handle's type and its declared state --
    ``HandleStates.projection()``, the same reference/session/result
    vocabulary ``[Handles]`` reads -- wherever such a dict appears, returned
    alone, inside a list, or nested in a mapping (MBX-011).
    """

    if isinstance(value, dict):
        if value.get("_is_handle") is True:
            return _project_handle_node(value)
        return {key: _project_returned_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_project_returned_value(item) for item in value]
    return value


def _project_handle_node(node: dict[str, JsonValue]) -> JsonValue:
    handle_type = node.get("handle_type", node.get("type"))
    projected: dict[str, JsonValue] = {"type": handle_type}
    states = node.get("handle_states")
    if isinstance(states, dict):
        projected.update(states)
    return projected


@dataclass(frozen=True)
class PluginToolResultPermissionDenialGuide:
    """The one call a refusal that published a permission already determines.

    Registered for every Plugin that emits a tool result, so a Plugin acquires
    this guide by publishing a refusal at all rather than by declaring one. The
    permission list is serialized from the ``PermissionRequest`` models the
    refusal itself published, so what the Agent reads is what
    ``request_approval`` validates.
    """

    name: PluginName

    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> tuple[str, ...]:
        if message.meta.name != plugin_tool_result_message_name(self.name):
            return ()
        payload = revalidate_closed_frozen_model(
            message.data,
            model_type=PluginToolResultPayload,
            location=f"PluginToolResultPermissionDenialGuide[{self.name}].payload",
        )
        return plugin_tool_result_permission_denial_guides(payload, context)


def build_plugin_tool_result_permission_denial_guide_contribution(
    name: PluginName,
) -> MessageGuideContribution:
    """Declare the permission-denial guide for one Plugin's tool-result fact."""

    return MessageGuideContribution(
        target=plugin_tool_result_message_name(name),
        contributor_id=PERMISSION_DENIAL_CONTRIBUTOR_ID,
        contributor=PluginToolResultPermissionDenialGuide(name),
        injection_rule=(
            f"Runs when a plugin.{name}.tool_result Message is projected to "
            "the Agent. Canonical object refusals distinguish retained approval "
            "requests from explicit none and unavailable authority. A pending "
            "answer never replays the failed invocation; after approval the "
            "Agent must issue a new call. Model-configuration refusals disclose "
            "no endpoint, credential, or reconstructed permission request. "
            "For other refusals whose error published a non-empty "
            "requestable_permissions, adds the one request_approval call that "
            "asks for every permission it published; for one that published "
            "alternatives instead, adds one call per alternative. States that "
            "granting it is the user's action. Adds nothing to an outcome that "
            "published none."
        ),
    )


def plugin_tool_result_permission_denial_guides(
    payload: PluginToolResultPayload,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """The escalation one tool outcome's own published permission determines.

    A refusal carried as ``error`` ended the call, and the permissions it
    published are the whole of what the call needs. It names no Plugin,
    because the answer never depended on one.
    """

    error = payload.error
    if error is not None and error.code == "object_permission_denied":
        return ("Change the operation or report the blocker.",)
    if error is not None and error.code == "object_permission_unavailable":
        return (
            "No approval request was created. You can change the operation or report "
            "the blocker to your Requester.",
        )
    snapshot = context.tool_docs_snapshot
    permissions = published_requestable_permissions(error=payload.error)
    if error is not None and error.code == "object_permission_required":
        # The refusal's own sentence states that the request is pending and
        # to call again after the answer; this adds only what it cannot.
        return (
            "An approval answer will wake you; after approval, call again. "
            "While the answer is pending, a repeat of the refused effect is refused "
            "again and another permission question reuses the pending card. Independent work can continue.",
        )
    if snapshot is None:
        return ()
    if not permissions:
        alternatives = published_requestable_alternatives(error=payload.error)
        if not alternatives:
            return ()
        calls = "; or ".join(
            request_approval_call((permission,)) for permission in alternatives
        )
        return render_next_call_guide(
            snapshot,
            ESCALATION_CONTRACT,
            (
                f"{_resolved_tool_name(payload.tool_name, context)} was refused "
                "because this Context holds no permission for it, and the refusal "
                "does not show which access was denied. Ask for the one that "
                f"matches what the call was doing: {calls}. Granting it is the "
                "user's action. You can change the operation, "
                "request the matching permission, or report the blocker to your Requester."
            ),
        )
    call = request_approval_call(permissions)
    return render_next_call_guide(
        snapshot,
        ESCALATION_CONTRACT,
        (
            f"{_resolved_tool_name(payload.tool_name, context)} was refused "
            "because this Context holds no permission for it, and the refusal "
            "published the permission that would lift it. Asking is one "
            f"method call on a user channel Handle this Context holds: {call}. "
            "Granting it is the user's action. "
            "You can change the operation, request "
            "permission, or report the blocker to your Requester."
        ),
    )


def request_approval_call(permissions: tuple[PermissionRequest, ...]) -> str:
    """The one ``request_approval`` call that asks for every listed permission.

    The sole construction of that call's text: a tool-result refusal's guide
    and a shell invocation's boundary failure both state it through here.
    """

    literal = [permission.model_dump(mode="json") for permission in permissions]
    return f"{ESCALATION_CONTRACT}(permissions={literal!r})"


def plugin_tool_result_message_name(name: PluginName) -> MessageName:
    return parse_message_name(f"plugin.{name}.tool_result")


def build_plugin_tool_result_definition(
    name: PluginName,
    *,
    scope: MessageScope,
) -> MessageDefinition:
    """Build the pinned package's one exact tool-result fact definition."""

    return MessageDefinition(
        name=plugin_tool_result_message_name(name),
        scope=scope,
        payload=PluginToolResultPayload,
        schema_version=SchemaVersion(1),
        reducer=_no_state_authority,
    )


def build_plugin_tool_result_presentation(name: PluginName) -> MessagePresentation:
    presenter = PluginToolResultPresentation(name)
    return MessagePresentation(projector=presenter)


def repeats_what_the_code_holds(payload: PluginToolResultPayload) -> bool:
    """Whether this tool result only repeats what the calling code already holds.

    Two shapes, both read from the recorded payload and neither from a Handle
    kind or Plugin:

    - a returned value that is one Handle whose declared result state is still
      ``pending``, with nothing published beside it: the call only
      acknowledged the submission, and the code holds the Handle;
    - a ``HandleNotReady`` read: the code holds the exception, and an uncaught
      one is stated by the Step's own report.
    """

    if payload.error is not None:
        details = payload.error.details
        return (
            isinstance(details, dict)
            and details.get("exception_type") == HandleNotReady.__name__
        )
    if payload.result is None:
        return False
    value = payload.result.value
    if not isinstance(value, dict) or value.get("_is_handle") is not True:
        return False
    states = value.get("handle_states")
    return isinstance(states, dict) and states.get("result") == "pending"


def _admits_what_the_code_does_not_hold(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    del context
    # The Message being admitted was validated at the domain-command boundary
    # as exactly this payload model; only a payload of another model is read
    # through validation into it.
    data = message.data
    payload = (
        data
        if isinstance(data, PluginToolResultPayload)
        else revalidate_closed_frozen_model(
            data,
            model_type=PluginToolResultPayload,
            location="plugin.tool_result.admit",
        )
    )
    return not repeats_what_the_code_holds(payload)


_ACKNOWLEDGEMENT_RULE = (
    "Admits every tool result except one whose value is a single Handle still "
    "pending with nothing published beside it, and one that failed with "
    "HandleNotReady: the calling code already holds both."
)

TOOL_RESULT_ADMIT = MessageVisibilityCondition(
    predicate=_admits_what_the_code_does_not_hold,
    rule=_ACKNOWLEDGEMENT_RULE,
)


@dataclass(frozen=True)
class _BothAdmit:
    plugin_admit: MessageVisibilityCondition

    def __call__(self, message: Message, context: MessageVisibilityContext) -> bool:
        return _admits_what_the_code_does_not_hold(
            message, context
        ) and self.plugin_admit.predicate(message, context)


# A tool result belongs to the Task whose Step issued the syscall it reports,
# and the payload deliberately carries no Task: a visible projection that
# restated the owner would be a second, forgeable copy of what the recorded
# OperationRecord already holds. It is the Task's own Step reporting what that
# Step just did, never an arrival from outside it, so it never wakes.
PLUGIN_TOOL_RESULT_VISIBILITY = MessageVisibility(
    audience=OperationOriginRunAudience(operation_field="operation_id"),
    admit=TOOL_RESULT_ADMIT,
    wake=WakeNever(),
)


def build_plugin_tool_result_presentation_registration(
    name: PluginName,
    *,
    admit: MessageVisibilityCondition | None = None,
) -> MessagePresentationRegistration:
    """Build one Plugin's tool-result registration, its audience unchanged.

    Every registration refuses a row that only repeats what the calling code
    holds (``TOOL_RESULT_ADMIT``). ``admit`` narrows delivery further, for the
    rare Plugin whose own tool result duplicates a fact another Agent-visible
    item already carries under specific payload values
    (MBX-010: a successful
    ``show``'s own ``observation.show`` or ``plugin.tool-file.shown`` already
    shows the content). Both conditions must admit; a Plugin cannot opt out of
    the shared one.
    """

    visibility = (
        PLUGIN_TOOL_RESULT_VISIBILITY
        if admit is None
        else PLUGIN_TOOL_RESULT_VISIBILITY.model_copy(
            update={
                "admit": MessageVisibilityCondition(
                    predicate=_BothAdmit(admit),
                    rule=f"{_ACKNOWLEDGEMENT_RULE} {admit.rule}",
                )
            }
        )
    )
    return MessagePresentationRegistration(
        target=plugin_tool_result_message_name(name),
        presentation=build_plugin_tool_result_presentation(name),
        visibility=visibility,
        tool_result_plugin=name,
    )


def _no_state_authority(state: BaseModel, message: Message) -> BaseModel:
    """Visible projections never become a second operation-state authority."""

    del message
    return state


__all__ = [
    "ESCALATION_CONTRACT",
    "PERMISSION_DENIAL_CONTRIBUTOR_ID",
    "PLUGIN_TOOL_RESULT_VISIBILITY",
    "TOOL_RESULT_ADMIT",
    "PluginToolResultAgentView",
    "PluginToolResultPayload",
    "PluginToolResultPermissionDenialGuide",
    "PluginToolResultPresentation",
    "build_plugin_tool_result_definition",
    "build_plugin_tool_result_permission_denial_guide_contribution",
    "build_plugin_tool_result_presentation",
    "build_plugin_tool_result_presentation_registration",
    "plugin_tool_result_message_name",
    "plugin_tool_result_permission_denial_guides",
    "request_approval_call",
]
