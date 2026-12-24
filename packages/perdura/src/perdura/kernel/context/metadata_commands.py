"""Versioned title and instructions edits on the sole Context command authority.

A title is display metadata: a title-only change reaches no Agent, and an
automatic title -- the one a Context's first Run's naming inference
proposes -- is refused once the Context has a title of any source. An
instructions revision is an appended fact that names the previous text and
wakes the Agent once.
"""

from typing import Self

from perdura.abi.context import ContextLifecycle, ContextTitleSource
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
    MessageSource,
    require_closed_frozen_model_instance,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.context.code_run_definitions import INFERENCE_REQUEST_RECORDED
from perdura.kernel.context.code_run_state import CodeGoalRevision, InferencePhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    TERMINATE_INFERENCE,
    InferenceTerminated,
)
from perdura.kernel.context.interrupted_request import (
    OpenRequestReader,
    interrupted_request,
    no_open_request,
    open_request_resolver,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CHANGE_CONTEXT_METADATA = CommandName("context.change_metadata")
CONTEXT_METADATA_CHANGED = parse_message_name("context.metadata_changed")
_RETIRED_KEYS = {"goal": "instructions", "previous_goal": "previous_instructions"}


class ContextMetadataChanged(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1)
    title_source: ContextTitleSource = ContextTitleSource.UNKNOWN
    # Title-only facts capture the current instructions, which can be empty
    # before a named workspace receives any. Revision requests stay nonblank.
    instructions: str | None = None
    previous_instructions: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_retired_goal(cls, data: object) -> object:
        # Facts recorded while a Context had a goal name the text `goal` and
        # the revised text `previous_goal`.
        if not isinstance(data, dict) or not _RETIRED_KEYS.keys() & data.keys():
            return data
        recorded = dict(data)
        return {_RETIRED_KEYS.get(key, key): value for key, value in recorded.items()}


class ChangeContextMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)
    title: str | None = Field(default=None, min_length=1)
    # Who proposes the title: a person (MANUAL) or the naming inference
    # (AUTO). Read only when a title is supplied.
    title_source: ContextTitleSource = ContextTitleSource.MANUAL
    instructions: str | None = Field(default=None, min_length=1)
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource

    @model_validator(mode="after")
    def _require_metadata_intent(self) -> Self:
        if self.title is None and self.instructions is None:
            raise ValueError("Metadata change requires a title or instructions")
        if self.title is not None and not self.title.strip():
            raise ValueError("Context title must not be blank")
        if self.instructions is not None and not self.instructions.strip():
            raise ValueError("Context instructions must not be blank")
        if self.title is not None and self.title_source is ContextTitleSource.UNKNOWN:
            raise ValueError("A supplied title is either manual or automatic")
        if self.title_source is ContextTitleSource.AUTO and (
            self.title is None or self.instructions is not None
        ):
            raise ValueError("An automatic change proposes a title and nothing else")
        return self


def _state(value: BaseModel) -> ContextState:
    return require_closed_frozen_model_instance(
        value, model_type=ContextState, location="context.metadata.state"
    )


def _request(value: BaseModel) -> ChangeContextMetadata:
    return require_closed_frozen_model_instance(
        value, model_type=ChangeContextMetadata, location="context.metadata.input"
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    request, owner = _request(data), _state(state)
    return (
        request.context_id == owner.record.context_id
        and owner.record.opened_message_id is not None
        and owner.record.lifecycle is ContextLifecycle.OPEN
    )


def _apply(
    state: ContextState, fact: ContextMetadataChanged, at: OccurredAt
) -> ContextState:
    record = state.record
    if fact.context_id != record.context_id:
        raise ContextCommandRefused("Metadata edit targets another Context")
    if fact.expected_revision != record.revision:
        raise ContextCommandRefused("Context metadata revision is stale")
    if (
        record.opened_message_id is None
        or record.lifecycle is not ContextLifecycle.OPEN
    ):
        raise ContextCommandRefused("Only an open Context may change metadata")
    if fact.title is not None and not fact.title.strip():
        raise ContextCommandRefused("Context title must not be blank")
    if fact.previous_instructions is not None and (
        fact.instructions is None or not fact.instructions.strip()
    ):
        raise ContextCommandRefused("Context instructions must not be blank")
    if fact.title_source is ContextTitleSource.AUTO and record.title is not None:
        raise ContextCommandRefused("The Context already has a recorded title")
    updates: dict[str, object] = {
        "title": record.title if fact.title is None else fact.title,
        "title_source": record.title_source
        if fact.title is None
        else fact.title_source,
        "revision": record.revision + 1,
    }
    if fact.previous_instructions is not None:
        updates["instructions"] = fact.instructions
        # A refusal answered work under the previous instructions.
        updates["refusals_ended_at"] = at
        code_runs = state.code_runs
        state = state.model_copy(
            update={
                "code_runs": code_runs.model_copy(
                    update={
                        "goal_revision": CodeGoalRevision(
                            value=code_runs.goal_revision.value + 1
                        )
                    }
                )
            }
        )
        record = state.record
    return state.model_copy(
        update={
            "record": revalidate_replaced_nodes(
                record.model_copy(update=updates),
                previous=record,
                model_type=ContextRecord,
                location="context.metadata.updated_record",
            )
        }
    )


def _decide(
    data: BaseModel, state: BaseModel, resolved: BaseModel | None = None
) -> tuple[Message, ...]:
    request, owner = _request(data), _state(state)
    revised = (
        request.instructions is not None
        and request.instructions != owner.record.instructions
    )
    if request.title is None and not revised:
        if request.instructions is not None:
            raise ContextCommandRefused("Context instructions are unchanged")
        raise ContextCommandRefused("Metadata change requires a title or instructions")
    fact = ContextMetadataChanged(
        context_id=request.context_id,
        expected_revision=request.expected_revision,
        title=owner.record.title if request.title is None else request.title,
        title_source=owner.record.title_source
        if request.title is None
        else request.title_source,
        instructions=request.instructions if revised else None,
        previous_instructions=owner.record.instructions if revised else None,
    )
    applied = _apply(owner, fact, request.occurred_at)
    fact = fact.model_copy(
        update={
            "title": applied.record.title,
            "instructions": applied.record.instructions,
        }
    )
    messages = (
        Message(
            meta=MessageMeta(
                id=request.message_id,
                name=CONTEXT_METADATA_CHANGED,
                source=request.source,
                at=request.occurred_at,
            ),
            data=fact,
        ),
    )
    active = owner.code_runs.active_inference()
    if revised and active is not None:
        command_id = derive_downstream_command_id(
            request.message_id, TERMINATE_INFERENCE
        )
        messages = (
            *messages,
            *interrupted_request(
                owner,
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
                    context_id=request.context_id,
                    inference_id=active.origin.operation_id,
                    phase=InferencePhase.CANCELLED,
                ),
            ),
        )
    return messages


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if message.meta.name != CONTEXT_METADATA_CHANGED:
        raise ValueError("Metadata reducer received another fact")
    fact = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextMetadataChanged,
        location="context.metadata.fact",
    )
    return _apply(_state(state), fact, message.meta.at)


def metadata_command_definitions(
    open_request: OpenRequestReader = no_open_request,
) -> tuple[CommandDefinition, ...]:
    return (
        CommandDefinition(
            name=CHANGE_CONTEXT_METADATA,
            actor_scope=ActorScope.CONTEXT,
            input_model=ChangeContextMetadata,
            fingerprint_projector=default_fingerprint_projector(ChangeContextMetadata),
            authorizer=_authorize,
            decision=_decide,
            resolver=open_request_resolver(
                ChangeContextMetadata, lambda data: data.context_id, open_request
            ),
            emitted_message_names=(
                CONTEXT_METADATA_CHANGED,
                INFERENCE_REQUEST_RECORDED,
                INFERENCE_TERMINATED,
            ),
        ),
    )


def metadata_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        MessageDefinition(
            name=CONTEXT_METADATA_CHANGED,
            scope=MessageScope.CONTEXT,
            payload=ContextMetadataChanged,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        ),
    )
