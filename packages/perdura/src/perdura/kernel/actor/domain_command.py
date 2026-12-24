"""Private stateless mandatory domain-Command write path."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Protocol, TypedDict, runtime_checkable

from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.context.history_not_loaded import ContextHistoryNotLoaded
from perdura.kernel.messaging.actor_current_state import ActorStateCommitPlan
from perdura.kernel.messaging.command import (
    ActorScope,
    Command,
    CommandDefinition,
    CommandDefinitionRegistry,
)
from perdura.kernel.messaging.command_refusal import (
    CommandDecisionRefused,
    CommandRefusal,
)
from perdura.kernel.messaging.definition_installation import (
    CommittedMessageDefinitionInstaller,
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_publication import (
    MessageDefinitionPublicationLoader,
    install_committed_definition_publications,
    prepare_definition_publications,
)
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandIdReuseDetected,
    ConcurrentWriterDetected,
    MessageLog,
    PositionedMessage,
)
from perdura.primitive.identities import LogPosition, SchemaVersion
from pydantic import BaseModel, ConfigDict, model_validator
from returns.result import Result

type DomainCommandResult = tuple[AppendReceipt, CommittedDomainBatch | None]


class _ContextCommitArguments(TypedDict, total=False):
    next_state: BaseModel


class DomainCommandError(RuntimeError):
    """A Command cannot enter the owning Actor's append path."""


class CommandScopeMismatch(DomainCommandError):
    """The resolved Command targets another Actor scope."""


class MessageScopeMismatch(DomainCommandError):
    """A decided Message targets another MessageLog scope."""


class CommandAuthorizationDenied(CommandRefusal, DomainCommandError):
    """The registered pure authorizer rejected the Command."""


@contextmanager
def _decision_phase(command: Command) -> Iterator[None]:
    """Refuse one request for a domain error raised before any append.

    Nothing is written while a Command is authorized, decided or pre-reduced,
    so an untyped ``ValueError`` or ``LookupError`` there refuses its request
    instead of faulting the owner; a typed refusal keeps its own type. A
    decision on a view that lacks history it reads stops with
    ``ContextHistoryNotLoaded``: its owner reads that history and decides again.
    """

    try:
        yield
    except (CommandRefusal, ContextHistoryNotLoaded):
        raise
    except (ValueError, LookupError) as error:
        raise CommandDecisionRefused(
            "domain_command.py:_process_domain_command decision refused; "
            f"command_id={command.command_id!r} command_name={command.name!r} "
            f"cause={type(error).__name__}: {error}"
        ) from error


class ObserverPublishFailure(BaseModel):
    """A best-effort availability hint could not reach one observer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    location: str
    reason: str
    through_position: LogPosition


class CommittedDomainBatch(BaseModel):
    """Exact just-committed frames retained for process-local supervisors."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    receipt: AppendReceipt
    frames: tuple[PositionedMessage, ...]

    @model_validator(mode="after")
    def _validate_frames(self) -> CommittedDomainBatch:
        expected_positions = tuple(
            LogPosition(self.receipt.first_position + offset)
            for offset in range(len(self.receipt.message_ids))
        )
        actual_positions = tuple(
            position for position, _version, _message in self.frames
        )
        actual_ids = tuple(
            message.meta.id for _position, _version, message in self.frames
        )
        if (
            actual_positions != expected_positions
            or actual_ids != self.receipt.message_ids
            or len(self.frames) != len(self.receipt.message_ids)
        ):
            raise ValueError(
                "CommittedDomainBatch.frames: frames must exactly match receipt; "
                f"expected_positions={expected_positions!r} "
                f"actual_positions={actual_positions!r} "
                f"expected_ids={self.receipt.message_ids!r} "
                f"actual_ids={actual_ids!r}"
            )
        return self


class StateInstaller[StateT: BaseModel](Protocol):
    def __call__(self, state: StateT) -> None: ...


class StateCommitPlanner[StateT: BaseModel](Protocol):
    def __call__(
        self,
        previous: StateT,
        resulting: StateT,
        *,
        resulting_position: LogPosition,
    ) -> ActorStateCommitPlan: ...


class ReducedMessageProjector(Protocol):
    def __call__(
        self,
        state: BaseModel,
        *,
        position: LogPosition,
        schema_version: SchemaVersion,
        message: Message,
        definitions: EffectiveMessageDefinitionRegistry,
    ) -> BaseModel: ...


class LogAdvanceObserver(Protocol):
    """A body-free process-local notification sink."""

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]: ...


@runtime_checkable
class CommittedLogAdvanceObserver(LogAdvanceObserver, Protocol):
    """A sink that also takes the names of the Messages a commit appended.

    Names say which kinds of record advanced, never their content, so a reader
    can narrow what it re-reads. A sink without this method receives `publish`.
    """

    def publish_committed(
        self,
        through_position: LogPosition,
        message_names: frozenset[MessageName],
    ) -> Result[None, ObserverPublishFailure]: ...


def _validate_command_scope(
    command: Command,
    definition: CommandDefinition,
    actor_scope: ActorScope,
) -> None:
    if definition.actor_scope is actor_scope:
        return
    raise CommandScopeMismatch(
        "domain_command.py:_validate_command_scope resolved another Actor scope; "
        f"command_id={command.command_id!r} command_name={command.name!r} "
        f"expected_scope={actor_scope.value!r} "
        f"actual_scope={definition.actor_scope.value!r}"
    )


def _pre_reduce[StateT: BaseModel](
    *,
    state: StateT,
    state_type: type[StateT],
    messages: tuple[Message, ...],
    message_definitions: EffectiveMessageDefinitionRegistry,
    message_scope: MessageScope,
    starting_position: LogPosition,
    reduced_message_projector: ReducedMessageProjector | None = None,
) -> tuple[StateT, tuple[PositionedMessage, ...]]:
    projector = (
        retain_reduced_state
        if reduced_message_projector is None
        else reduced_message_projector
    )
    next_state = state
    frames: list[PositionedMessage] = []
    for offset, message in enumerate(messages, start=1):
        definition = message_definitions.resolve_current(message.meta.name)
        if definition.scope is not message_scope:
            raise MessageScopeMismatch(
                "domain_command.py:_pre_reduce resolved another MessageLog scope; "
                f"message_id={message.meta.id!r} message_name={message.meta.name!r} "
                f"expected_scope={message_scope.value!r} "
                f"actual_scope={definition.scope.value!r}"
            )
        validated_payload = message_definitions.validate_current_payload(
            message.meta.name,
            message.data,
        )
        validated_message = Message(meta=message.meta, data=validated_payload)
        reduced_state = definition.reducer(next_state, validated_message)
        position = LogPosition(starting_position + offset)
        projected_state = projector(
            reduced_state,
            position=position,
            schema_version=definition.schema_version,
            message=validated_message,
            definitions=message_definitions,
        )
        next_state = require_closed_frozen_model_instance(
            projected_state,
            model_type=state_type,
            location=(
                "domain_command.py:_pre_reduce reducer result "
                f"message_id={validated_message.meta.id!r}"
            ),
        )
        frames.append((position, definition.schema_version, validated_message))
    return next_state, tuple(frames)


async def _process_domain_command[StateT: BaseModel](
    *,
    command: Command,
    state: StateT,
    state_type: type[StateT],
    installed_position: LogPosition,
    actor_scope: ActorScope,
    message_scope: MessageScope,
    commands: CommandDefinitionRegistry,
    message_definitions: EffectiveMessageDefinitionRegistry,
    publication_loader: MessageDefinitionPublicationLoader,
    publication_installer: CommittedMessageDefinitionInstaller,
    message_log: MessageLog,
    state_commit_planner: StateCommitPlanner[StateT],
    reduced_message_projector: ReducedMessageProjector | None = None,
    install_state: StateInstaller[StateT],
    prepare_state_for_new_command: Callable[[], Awaitable[StateT]] | None = None,
) -> DomainCommandResult:
    """Validate, pre-reduce, append, and install without owning state."""

    validated_command, command_definition, validated_input = (
        commands._validated_command_parts(command)
    )
    _validate_command_scope(validated_command, command_definition, actor_scope)
    fingerprint = commands._fingerprint_from_validated(
        validated_command,
        command_definition,
        validated_input,
    )
    committed = await message_log.read_command_receipt(validated_command.command_id)
    if committed is not None:
        if committed.command_fingerprint != fingerprint:
            raise CommandIdReuseDetected(
                command_id=validated_command.command_id,
                command_name=validated_command.name,
                stored_fingerprint=committed.command_fingerprint,
                requested_fingerprint=fingerprint,
            )
        return committed.receipt, None
    if prepare_state_for_new_command is not None:
        state = await prepare_state_for_new_command()
    with _decision_phase(validated_command):
        authorized = commands._authorize_validated(
            validated_command,
            command_definition,
            validated_input,
            state,
        )
    if not authorized:
        raise CommandAuthorizationDenied(
            "domain_command.py:_process_domain_command authorization denied; "
            f"command_id={validated_command.command_id!r} "
            f"command_name={validated_command.name!r}"
        )
    captured_position = await message_log.high_water()
    if captured_position != installed_position:
        raise ConcurrentWriterDetected(
            expected_position=installed_position,
            actual_position=captured_position,
        )
    # A Command whose definition declares a resolver (e.g. work.complete's
    # CompleteWorkItem, kernel/job/work/definitions.py) needs one committed
    # Message's real content resolved from the durable log before its pure
    # decision runs. This is the one impure boundary in the generic pipeline
    # with both an unvalidated Command and message_log, so it is the only
    # place that resolution can happen.
    resolved = (
        await command_definition.resolver(validated_input, message_log)
        if command_definition.resolver is not None
        else None
    )
    with _decision_phase(validated_command):
        messages = commands._decide_validated(
            validated_command,
            command_definition,
            validated_input,
            state,
            resolved=resolved,
        )
        tombstones = (
            command_definition.tombstones(validated_input, state)
            if command_definition.tombstones is not None
            else ()
        )
    for tombstone in tombstones:
        tombstone_definition = message_definitions.resolve_current(tombstone.name)
        if type(tombstone.data) is not tombstone_definition.payload_model():
            raise ValueError(
                "domain_command.py:_process_domain_command: a tombstone carries "
                "its definition's payload; "
                f"name={tombstone.name!r} message_id={tombstone.message_id!r}"
            )
    publications = await prepare_definition_publications(
        messages,
        state,
        publication_loader,
        publication_installer,
    )
    with _decision_phase(validated_command):
        reduced_state, committed_frames = _pre_reduce(
            state=state,
            state_type=state_type,
            messages=messages,
            message_definitions=message_definitions,
            message_scope=message_scope,
            starting_position=captured_position,
            reduced_message_projector=reduced_message_projector,
        )
    resulting_position = LogPosition(captured_position + len(messages))
    installed_state_candidate = reduced_state.model_copy(
        update={"log_position": resulting_position}
    )
    installed_state = revalidate_replaced_nodes(
        installed_state_candidate,
        previous=state,
        model_type=state_type,
        location="domain_command.py:_process_domain_command final state",
    )
    state_plan = state_commit_planner(
        state,
        installed_state,
        resulting_position=resulting_position,
    )
    context_arguments: _ContextCommitArguments = (
        {"next_state": installed_state} if message_scope is MessageScope.CONTEXT else {}
    )
    receipt = await message_log.commit_batch(
        command_id=validated_command.command_id,
        command_name=validated_command.name,
        command_fingerprint=fingerprint,
        # The Messages `_pre_reduce` validated, not the decided ones: the store
        # writes what the boundary checked and does not check it again.
        messages=tuple(message for _position, _version, message in committed_frames),
        state_plan=state_plan,
        tombstones=tombstones,
        **context_arguments,
    )
    if receipt.last_position != resulting_position:
        raise RuntimeError(
            "domain_command.py:_process_domain_command: committed receipt diverged "
            "from the precomputed Actor state; "
            f"command_id={validated_command.command_id!r} "
            f"planned_position={resulting_position} "
            f"committed_position={receipt.last_position}"
        )
    install_state(installed_state)
    install_committed_definition_publications(
        receipt=receipt,
        messages=messages,
        publications=publications,
        installer=publication_installer,
    )
    return receipt, CommittedDomainBatch(receipt=receipt, frames=committed_frames)


def retain_reduced_state(
    state: BaseModel,
    *,
    position: LogPosition,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> BaseModel:
    del position, schema_version, message, definitions
    return state


__all__ = [
    "CommandAuthorizationDenied",
    "CommandScopeMismatch",
    "CommittedDomainBatch",
    "CommittedLogAdvanceObserver",
    "DomainCommandError",
    "DomainCommandResult",
    "LogAdvanceObserver",
    "MessageScopeMismatch",
    "ObserverPublishFailure",
    "ReducedMessageProjector",
    "StateCommitPlanner",
    "StateInstaller",
    "retain_reduced_state",
]
