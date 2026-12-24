"""Canonical versioned lifecycle transitions for one durable Context owner."""

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.inference_reading import historical_open_runs
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.open_lineage import require_open_ancestors
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    FingerprintProjector,
    default_fingerprint_projector,
)
from perdura.kernel.run.task_grants import end_task_rules
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

REQUEST_CONTEXT_CLOSE = CommandName("context.request_close")
FINALIZE_CONTEXT_CLOSE = CommandName("context.finalize_close")
REOPEN_CONTEXT = CommandName("context.reopen")
CONTEXT_CLOSE_REQUESTED = parse_message_name("context.close_requested")
CONTEXT_RECLAIM_ARCHIVED = parse_message_name("context.reclaim_archived")
CONTEXT_CLOSED = parse_message_name("context.closed")
CONTEXT_REOPENED = parse_message_name("context.reopened")
OPERATOR_LIFECYCLE_COMPONENT = RuntimeComponentId("context.lifecycle.operator")


class _LifecycleChange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)


class ContextCloseRequested(_LifecycleChange):
    pass


class ContextReclaimArchived(_LifecycleChange):
    pass


class ContextClosed(_LifecycleChange):
    pass


class ContextReopened(_LifecycleChange):
    pass


class RequestContextClose(ContextCloseRequested):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource

    @property
    def is_operator_request(self) -> bool:
        return (
            isinstance(self.source, RuntimeMessageSource)
            and self.source.component_id == OPERATOR_LIFECYCLE_COMPONENT
        )


class FinalizeContextClose(ContextClosed):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ReopenContext(ContextReopened):
    """Reopen one closed Context whose every ancestor is open.

    `lineage` is the target's ancestry read under the admission hold; the
    decision validates it as Run admission does. Reopen never cascades.
    """

    lineage: ContextLineage
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


type LifecycleCommand = RequestContextClose | FinalizeContextClose | ReopenContext


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="context.lifecycle.state"
    )


def close_open_revision(record: ContextMetadata) -> int | None:
    """Open revision that began the current close cascade."""
    if record.lifecycle is ContextLifecycle.CLOSING and record.revision >= 1:
        return record.revision - 1
    if record.lifecycle is ContextLifecycle.CLOSED and record.revision >= 2:
        return record.revision - 2
    return None


def apply_context_lifecycle(
    state: ContextState, payload: _LifecycleChange
) -> ContextState:
    record = state.record
    if payload.context_id != record.context_id:
        raise ContextCommandRefused("Lifecycle transition targets another Context")
    if isinstance(payload, ContextReclaimArchived):
        open_revision = close_open_revision(record)
        if (
            open_revision is None
            or not open_revision <= payload.expected_revision <= record.revision
            or state.reclaimed_close_archived
        ):
            raise ContextCommandRefused("Archive does not match the current reclaim")
        # Preserve the closing revision that identifies descendant closes.
        return state.model_copy(update={"reclaimed_close_archived": True})
    if payload.expected_revision != record.revision:
        raise ContextCommandRefused("Context lifecycle revision is stale")
    if record.opened_message_id is None:
        raise ContextCommandRefused("Context has not opened its store")
    if isinstance(payload, ContextCloseRequested):
        if record.lifecycle is not ContextLifecycle.OPEN:
            raise ContextCommandRefused(
                "Context is not open; retry the original close Command"
            )
        lifecycle = ContextLifecycle.CLOSING
    else:
        if state.code_runs.active_inference() is not None or historical_open_runs(
            state
        ):
            raise ContextCommandRefused(
                "Context lifecycle transition requires every owned execution to settle"
            )
        if isinstance(payload, ContextClosed):
            if record.lifecycle is not ContextLifecycle.CLOSING:
                raise ContextCommandRefused(
                    "Only a closing Context can finalize closure"
                )
            lifecycle = ContextLifecycle.CLOSED
            # Workspace grants and task rules end when the Context closes.
            state = end_task_rules(state)
            record = state.record
        elif isinstance(payload, ContextReopened):
            if record.lifecycle is not ContextLifecycle.CLOSED:
                raise ContextCommandRefused("Only a closed Context can be reopened")
            lifecycle = ContextLifecycle.OPEN
        else:
            raise TypeError("Unknown Context lifecycle transition")
    return state.model_copy(
        update={
            "reclaimed_close_archived": (
                state.reclaimed_close_archived and lifecycle is ContextLifecycle.CLOSED
            ),
            "record": record.model_copy(
                update={
                    "lifecycle": lifecycle,
                    "revision": record.revision + 1,
                }
            ),
        }
    )


_TRANSITIONS = (
    (
        REQUEST_CONTEXT_CLOSE,
        RequestContextClose,
        CONTEXT_CLOSE_REQUESTED,
        ContextCloseRequested,
    ),
    (FINALIZE_CONTEXT_CLOSE, FinalizeContextClose, CONTEXT_CLOSED, ContextClosed),
    (REOPEN_CONTEXT, ReopenContext, CONTEXT_REOPENED, ContextReopened),
)


def _require_reopen_lineage(state: ContextState, lineage: ContextLineage) -> None:
    if lineage.nodes[-1] != state.record:
        raise ContextCommandRefused("Reopen lineage is stale for its owning Context")
    require_open_ancestors(lineage.nodes[:-1])


def _fingerprint_projector(
    model: type[LifecycleCommand], payload_type: type[_LifecycleChange]
) -> FingerprintProjector:
    if model is not ReopenContext:
        return default_fingerprint_projector(model)

    def project(data: BaseModel) -> BaseModel:
        value = require_closed_frozen_model_instance(
            data, model_type=ReopenContext, location="context.reopen.input"
        )
        return payload_type(
            context_id=value.context_id, expected_revision=value.expected_revision
        )

    # The lineage is read again on a retry and is checked, not requested:
    # the same reopen retried after it committed names the same transition.
    return FingerprintProjector(
        projection_model=payload_type,
        covered_input_fields=tuple(model.model_fields),
        project=project,
    )


def lifecycle_command_definitions() -> tuple[CommandDefinition, ...]:
    def authorize(data: BaseModel, state: BaseModel) -> bool:
        return (
            isinstance(
                data,
                (
                    RequestContextClose,
                    FinalizeContextClose,
                    ReopenContext,
                ),
            )
            and data.context_id == _state(state).record.context_id
        )

    def decision_for(
        model: type[LifecycleCommand],
        payload_type: type[_LifecycleChange],
        name: MessageName,
    ) -> Callable[[BaseModel, BaseModel], tuple[Message, ...]]:
        def decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
            value = require_closed_frozen_model_instance(
                data, model_type=model, location=str(name)
            )
            current = _state(state)
            archive_reclaim = (
                isinstance(value, RequestContextClose)
                and current.record.lifecycle is not ContextLifecycle.OPEN
                and value.is_operator_request
            )
            fact_name = CONTEXT_RECLAIM_ARCHIVED if archive_reclaim else name
            fact_type = ContextReclaimArchived if archive_reclaim else payload_type
            payload = fact_type(
                context_id=value.context_id,
                expected_revision=value.expected_revision,
            )
            if isinstance(value, ReopenContext):
                _require_reopen_lineage(current, value.lineage)
            if isinstance(value, FinalizeContextClose) and current.code_runs.pending:
                raise ContextCommandRefused(
                    "Context closure requires every submitted CodeRun to settle"
                )
            apply_context_lifecycle(current, payload)
            return (
                Message(
                    meta=MessageMeta(
                        id=value.message_id,
                        name=fact_name,
                        at=value.occurred_at,
                        source=value.source,
                    ),
                    data=payload,
                ),
            )

        return decide

    return tuple(
        CommandDefinition(
            name=command_name,
            actor_scope=ActorScope.CONTEXT,
            input_model=model,
            fingerprint_projector=_fingerprint_projector(model, payload_type),
            authorizer=authorize,
            decision=decision_for(model, payload_type, message_name),
            emitted_message_names=(
                (message_name, CONTEXT_RECLAIM_ARCHIVED)
                if command_name == REQUEST_CONTEXT_CLOSE
                else (message_name,)
            ),
        )
        for command_name, model, message_name, payload_type in _TRANSITIONS
    )


def lifecycle_message_definitions() -> tuple[MessageDefinition, ...]:
    payloads: dict[MessageName, type[_LifecycleChange]] = {
        name: payload_type for _, _, name, payload_type in _TRANSITIONS
    }
    payloads[CONTEXT_RECLAIM_ARCHIVED] = ContextReclaimArchived

    def reduce(state: BaseModel, message: Message) -> BaseModel:
        payload_type = payloads.get(message.meta.name)
        if payload_type is None:
            raise ValueError("Context lifecycle reducer received another fact")
        payload = require_closed_frozen_model_instance(
            message.data, model_type=payload_type, location=str(message.meta.name)
        )
        return apply_context_lifecycle(_state(state), payload)

    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload_type,
            schema_version=SchemaVersion(1),
            reducer=reduce,
        )
        for name, payload_type in payloads.items()
    )
