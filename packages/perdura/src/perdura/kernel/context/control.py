"""Serialized Context scheduling controls."""

from __future__ import annotations

from perdura.abi.context import ContextControlAction, ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.code_run_definitions import INFERENCE_REQUEST_RECORDED
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    TERMINATE_INFERENCE,
    InferenceTerminated,
)
from perdura.kernel.context.inference_reading import (
    controlled_inference,
    historical_runs,
)
from perdura.kernel.context.interrupted_request import (
    OpenRequestReader,
    interrupted_request,
    no_open_request,
    open_request_resolver,
)
from perdura.kernel.context.run_attention import (
    inference_needing_attention,
    latest_inference,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.models import MUTATING_RUN_PHASES, RunRecord
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTROL_CONTEXT = CommandName("context.control")
CONTEXT_CONTROLLED = parse_message_name("context.controlled")


class ControlContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int | None = Field(default=None, ge=0)
    action: ContextControlAction
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ContextControlled(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    action: ContextControlAction
    execution_id: RunId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    inference_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _one_execution(self) -> ContextControlled:
        if self.execution_id is not None and self.inference_id is not None:
            raise ValueError("Context control names one execution identity")
        return self


def _state(state: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.control.state"
    )


def _request(data: BaseModel) -> ControlContext:
    return require_closed_frozen_model_instance(
        data, model_type=ControlContext, location="context.control.input"
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    request, context = _request(data), _state(state)
    return (
        request.context_id == context.record.context_id
        and context.record.lifecycle is ContextLifecycle.OPEN
    )


def _decide(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    request, context = _request(data), _state(state)
    if (
        request.expected_revision is not None
        and context.record.control_revision != request.expected_revision
    ):
        raise ContextCommandRefused("Context control revision is stale")
    if request.action is ContextControlAction.RESUME and not context.record.paused:
        raise ContextCommandRefused("Only a paused Context can resume")
    current = next(
        (
            run
            for run in historical_runs(context)
            if run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
        ),
        None,
    )
    active = context.code_runs.active_inference()
    if request.action is ContextControlAction.RETRY:
        if active is not None:
            raise ContextCommandRefused("The Context is already working")
        failed = inference_needing_attention(context)
        if failed is not None and not context.record.paused and current is None:
            return (
                _controlled(request, context, inference_id=failed.origin.operation_id),
            )
        return (_controlled(request, context, _retried_execution(context, current)),)
    if active is not None:
        controlled = _controlled(
            request, context, inference_id=active.origin.operation_id
        )
        if request.action in {ContextControlAction.PAUSE, ContextControlAction.CANCEL}:
            phase = (
                InferencePhase.PAUSED
                if request.action is ContextControlAction.PAUSE
                else InferencePhase.CANCELLED
            )
            # A later control must not supersede this terminal decision before
            # the execution supervisor sees it.
            command_id = derive_downstream_command_id(
                request.message_id, TERMINATE_INFERENCE
            )
            return (
                controlled,
                *interrupted_request(
                    context,
                    active.origin.operation_id,
                    resolved,
                    at=request.occurred_at,
                    source=request.source,
                ),
                Message(
                    meta=MessageMeta(
                        id=derive_message_id(command_id, 0),
                        name=INFERENCE_TERMINATED,
                        source=request.source,
                        at=request.occurred_at,
                    ),
                    data=InferenceTerminated(
                        context_id=context.record.context_id,
                        inference_id=active.origin.operation_id,
                        phase=phase,
                    ),
                ),
            )
        return (controlled,)
    if request.action is ContextControlAction.RESUME and current is None:
        admission = controlled_inference(context)
        if admission is not None and admission.lifecycle is not None:
            inference_id = (
                admission.origin.operation_id
                if admission.lifecycle.phase is InferencePhase.PAUSED
                else None
            )
            return (_controlled(request, context, inference_id=inference_id),)
        previous_id = context.record.control_execution_id
        if previous_id is not None:
            previous = run_by_id(context, previous_id)
            if previous.phase is RunPhase.PAUSED:
                current = previous
    return (
        _controlled(
            request, context, None if current is None else current.invocation.run_id
        ),
    )


def _retried_execution(context: ContextState, current: RunRecord | None) -> RunId:
    """The failed execution Try again replaces: the Context's latest one.

    An execution the Agent failed itself is answered by a message, not a
    retry.
    """

    if context.record.paused:
        raise ContextCommandRefused("A paused Context resumes instead")
    if current is not None:
        raise ContextCommandRefused("The Context is already working")
    runs = historical_runs(context)
    latest = runs[-1] if runs else None
    native = latest_inference(context)
    if native is not None and (
        latest is None
        or latest.admitted_at is None
        or native.admitted_at > latest.admitted_at
    ):
        raise ContextCommandRefused("Only a Context whose latest work failed retries")
    if latest is None or not run_finally_failed(latest):
        raise ContextCommandRefused("Only a Context whose latest work failed retries")
    if latest.failure_claim_origin is RunFailureClaimOrigin.AGENT_CLAIMED:
        raise ContextCommandRefused(
            "A failure the Agent reported is answered by a message"
        )
    return latest.invocation.run_id


def _controlled(
    request: ControlContext,
    context: ContextState,
    execution_id: RunId | None = None,
    *,
    inference_id: OperationId | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=request.message_id,
            name=CONTEXT_CONTROLLED,
            source=request.source,
            at=request.occurred_at,
        ),
        data=ContextControlled(
            context_id=request.context_id,
            expected_revision=context.record.control_revision,
            action=request.action,
            execution_id=execution_id,
            inference_id=inference_id,
        ),
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    context = _state(state)
    fact = require_closed_frozen_model_instance(
        message.data, model_type=ContextControlled, location="context.control.fact"
    )
    if (
        fact.context_id != context.record.context_id
        or fact.expected_revision != context.record.control_revision
    ):
        raise ValueError("Context control requires its exact observed generation")
    return context.model_copy(
        update={
            "record": context.record.model_copy(
                update={
                    "control_action": fact.action,
                    "control_execution_id": fact.execution_id,
                    "control_inference_id": fact.inference_id,
                    "control_message_id": message.meta.id,
                    "control_occurred_at": message.meta.at,
                    "control_revision": context.record.control_revision + 1,
                    "last_cancel_revision": context.record.control_revision + 1
                    if fact.action is ContextControlAction.CANCEL
                    else context.record.last_cancel_revision,
                    "paused": True
                    if fact.action is ContextControlAction.PAUSE
                    else False
                    if fact.action is ContextControlAction.RESUME
                    else context.record.paused,
                }
            )
        }
    )


def context_control_commands(
    open_request: OpenRequestReader = no_open_request,
) -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=CONTROL_CONTEXT,
            actor_scope=ActorScope.CONTEXT,
            input_model=ControlContext,
            fingerprint_projector=default_fingerprint_projector(ControlContext),
            authorizer=_authorize,
            decision=_decide,
            resolver=open_request_resolver(
                ControlContext, lambda data: data.context_id, open_request
            ),
            emitted_message_names=(
                CONTEXT_CONTROLLED,
                INFERENCE_REQUEST_RECORDED,
                INFERENCE_TERMINATED,
            ),
        ),
    )


def context_control_messages() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=CONTEXT_CONTROLLED,
            scope=MessageScope.CONTEXT,
            payload=ContextControlled,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )
