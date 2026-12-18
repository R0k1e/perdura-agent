"""Canonical durable Message contract for asynchronous Handle readiness."""

from __future__ import annotations

from perdura.abi.execution.syscall import (
    OPERATION_FAILURE_BY_OUTCOME,
    OperationOutcome,
    OperationState,
)
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageReducer,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
    HandleResultBinding,
)
from perdura.abi.tool.documentation_snapshot import (
    render_next_call_guide,
)
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.kernel.execution.step_interruption import projects_effect_uncertainty
from perdura.primitive.identities import MessageId, SchemaVersion
from pydantic import BaseModel, ConfigDict

HANDLE_READY = parse_message_name("handle.ready")

HANDLE_READY_SCHEMA_VERSION = SchemaVersion(1)
"""The version every `handle.ready` this build writes carries."""
HANDLE_READY_DECODABLE_VERSIONS = frozenset({HANDLE_READY_SCHEMA_VERSION})
"""The versions a stored `handle.ready` may carry and still be read."""


def decode_handle_ready(
    payload: JsonValue, *, schema_version: SchemaVersion
) -> HandleReady:
    """One stored `handle.ready` payload at the accepted schema version."""

    if schema_version not in HANDLE_READY_DECODABLE_VERSIONS:
        raise ValueError(
            "handle.ready schema version is not the accepted revision; "
            f"schema_version={int(schema_version)}"
        )
    return HandleReady.model_validate(payload)


def restates_a_settlement(
    ready: HandleReady,
    caused_by: MessageId | None,
    operations: OperationState,
) -> bool:
    """Whether this readiness restates an Operation that settled before it.

    Only a creator's result Operation is restated: it settles at its child's
    first goal outcome, and each later outcome of the reopened child reaches
    the creator as a readiness its terminal did not cause.
    """

    if not isinstance(ready.identity, ContextGoalIdentity):
        return False
    operation = operations.get(ready.operation_id)
    return (
        operation is not None
        and operation.terminal_message_id is not None
        and caused_by != operation.terminal_message_id
    )


# The visible Handle type [Capabilities] names for each identity kind this
# durable fact can carry, so a guide's target is the same qualified name
# `resolve_callable_contract` resolves against the live catalog rather than a
# second, independent spelling of it.
_HANDLE_TYPE_BY_IDENTITY_KIND: dict[str, str] = {
    "code": "CodeHandle",
    "shell_invocation": "ShellInvocationHandle",
    "mcp_call": "MCPCallHandle",
    "web_download": "WebDownloadHandle",
    "web_search": "WebSearchHandle",
    "runtime_package": "PackageHandle",
    "web_request": "WebRequestHandle",
    "email_connect": "EmailConnectHandle",
    "im_setup": "IMSetupHandle",
    "im_activation": "IMActivationHandle",
    "context_goal": "AgentHandle",
    "browser_wait": "BrowserWaitHandle",
}


class HandleReadyProjection(BaseModel):
    """A Handle's outcome, delivered value and source call location.

    Persisted message waits still match operation_id in this shared projection.
    Removing that field requires migrating their predicates first. A value
    omitted here is read through the Handle's declared result-reading method.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: str
    handle: str | None = None
    # Absent when effect settlement is off and the outcome is unknown: the
    # recorded outcome stays, and the projection does not invent another one.
    status: OperationOutcome | None = None
    error_sentence: str | None = None
    handle_type: str | None = None
    result: JsonValue = None
    call: str | None = None
    step: int | None = None
    line: int | None = None


# A condition wait's result says whether its condition already held when the
# wait started; a wake for one that did is not the event a wait observes.
# The result key is read, never the Handle's kind.
_HELD_AT_START_KEY = "held_at_start"
_HELD_AT_START_GUIDE = (
    "This condition already held when the wait started, so this wake is not a "
    "new event. To observe a change, scope the predicate to the region being "
    "watched, or read the baseline first and pass it in arg."
)


class HandleReadyPresentation:
    def __call__(
        self,
        message: Message,
        context: AgentViewContext,
    ) -> AgentVisibleMessageProjection:
        return _project(message, context)


def handle_result_binding(
    message: Message,
    context: AgentViewContext,
) -> HandleResultBinding | None:
    """The binding the Step input holds for this readiness, if any."""

    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=HandleReady,
        location="operation.handle_ready.binding",
    )
    operation_id = str(payload.operation_id)
    matches = tuple(
        binding
        for binding in context.handle_results
        if binding.operation_id == operation_id
    )
    if len(matches) > 1:
        raise ValueError(
            "handle_ready.handle_result_binding: expected at most one binding "
            f"per readiness; operation_id={operation_id!r} matches={len(matches)}"
        )
    return matches[0] if matches else None


def handle_ready_guide(
    message: Message,
    context: AgentViewContext,
) -> tuple[str, ...]:
    """Describe exceptional outcomes, or name an unread result's reader.

    AgentHandle reads through result(); every other Handle is awaited. A
    delivered value needs no second read, and a cancelled result owes none.
    """

    snapshot = context.tool_docs_snapshot
    if snapshot is None:
        return ()
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=HandleReady,
        location="operation.handle_ready.guide",
    )
    binding = handle_result_binding(message, context)
    if binding is not None and binding.delivered is not None:
        # The value is here, so no call is left to make for it.
        delivered = binding.delivered.value
        if isinstance(delivered, dict) and delivered.get(_HELD_AT_START_KEY) is True:
            return (_HELD_AT_START_GUIDE,)
        return ()
    handle_type = handle_type_for_identity_kind(payload.identity.kind.value)
    if handle_type is None:
        return ()
    # A recorded operation is not a Python binding. Recommend a call only
    # when the same name lookup the projection uses can see the Handle.
    reachable = _reachable_handle_name(payload, context) is not None
    if payload.status is OperationOutcome.SUCCEEDED:
        if not reachable:
            return ()
        if handle_type != "AgentHandle":
            return ("Await the Handle to read its committed result.",)
        # The Handle type's methods and signatures were taught when it first
        # reached the Task, so the guide names the call and not its contract
        # (GTE-READY-001).
        return render_next_call_guide(
            snapshot,
            f"{handle_type}.result",
            "Read its committed result.",
            name_only=True,
        )
    if payload.status is OperationOutcome.CANCELLED:
        # It was stopped and owes nothing: awaiting would raise, and there is no
        # call this outcome obliges.
        return ()
    if payload.status is OperationOutcome.OUTCOME_UNKNOWN and not (
        projects_effect_uncertainty(snapshot.withdrawn_modules)
    ):
        return ()
    failure_entry = OPERATION_FAILURE_BY_OUTCOME.get(payload.status)
    if failure_entry is None:
        return ()
    _, exception_type = failure_entry
    # One call and one reason. How to catch a typed operation failure, and
    # what an outcome_unknown status obliges before a retry, are the same on
    # every occurrence, so they are rules and live in the static instruction
    # (GUIDE-DENSITY-001).
    reason = (
        f"It ended with status={payload.status.value}; its result read raises "
        f"{exception_type.__name__}. You can catch that public exception to inspect "
        "the failure. Check the actual external state before repeating the effect; "
        "a timeout or unknown outcome does not prove it did not happen."
    )
    if not reachable:
        return (reason,)
    history_guide = render_next_call_guide(
        snapshot,
        f"{handle_type}.history",
        reason,
    )
    if history_guide:
        return history_guide
    return (reason,)


def handle_ready_message_definition(
    reducer: MessageReducer,
) -> MessageDefinition:
    return MessageDefinition(
        name=HANDLE_READY,
        scope=MessageScope.CONTEXT,
        payload=HandleReady,
        schema_version=HANDLE_READY_SCHEMA_VERSION,
        reducer=reducer,
    )


def _validated_message(message: Message) -> Message:
    if type(message) is not Message or message.meta.name != HANDLE_READY:
        raise ValueError(
            "HandleReadyPresentation: expected exact handle.ready Message; "
            f"type={type(message).__qualname__!r} name={message.meta.name!r}"
        )
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=HandleReady,
        location="operation.handle_ready.payload",
    )
    return Message.model_validate(
        {
            "meta": message.meta.model_dump(mode="python", round_trip=True),
            "data": payload,
        }
    )


def handle_type_for_identity_kind(kind: str) -> str | None:
    """The visible Handle type ``[Capabilities]`` names for one identity kind."""

    return _HANDLE_TYPE_BY_IDENTITY_KIND.get(kind)


def _reachable_handle_name(
    payload: HandleReady, context: AgentViewContext
) -> str | None:
    """The public path of this operation's current Handle binding, if one exists.

    The lookup is the projection's: a saved ``HandleNameBinding`` whose
    operation id matches, or an ``AgentHandle`` whose context id matches.
    A result binding and the operation's recorded identity are not a name.
    """

    operation_id = str(payload.operation_id)
    identity = payload.identity.model_dump(mode="json")
    return next(
        (
            name.public_path
            for name in context.handle_names
            if name.identity_value("operation_id") == operation_id
            or (
                name.handle_type == "AgentHandle"
                and name.identity_value("context_id") == identity.get("context_id")
            )
        ),
        None,
    )


def _project(
    source: Message, context: AgentViewContext
) -> AgentVisibleMessageProjection:
    message = _validated_message(source)
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=HandleReady,
        location="operation.handle_ready.projection",
    )
    binding = handle_result_binding(message, context)
    fields: dict[str, object] = {
        "operation_id": str(payload.operation_id),
        "handle": _reachable_handle_name(payload, context),
        "handle_type": handle_type_for_identity_kind(payload.identity.kind.value),
        "call": None if binding is None else binding.call,
        "step": None if binding is None else binding.step,
        "line": None if binding is None else binding.line,
    }
    if binding is not None and binding.delivered is not None:
        fields["result"] = binding.delivered.value
    snapshot = context.tool_docs_snapshot
    show_uncertainty = projects_effect_uncertainty(
        None if snapshot is None else snapshot.withdrawn_modules
    )
    if payload.status is not OperationOutcome.OUTCOME_UNKNOWN or show_uncertainty:
        fields["status"] = payload.status
        fields["error_sentence"] = payload.error_summary
    if fields["handle"] is None:
        fields.pop("handle")
    projection = HandleReadyProjection.model_validate(fields)
    # `result` is stated only when delivered: a result that is JSON null is a
    # result, and its absence says there is none to read here.
    return AgentVisibleMessageProjection(
        data=projection.model_dump(mode="json", exclude_unset=True)
    )


__all__ = [
    "HANDLE_READY",
    "HandleReadyPresentation",
    "HandleReadyProjection",
    "handle_ready_guide",
    "handle_ready_message_definition",
    "handle_result_binding",
    "handle_type_for_identity_kind",
    "restates_a_settlement",
]
