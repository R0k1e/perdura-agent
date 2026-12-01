"""Syscall Message and Command definitions for the owning Job registry."""

from __future__ import annotations

import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context_operations import CONTEXT_CREATION_OPERATIONS
from perdura.abi.execution.syscall import OperationOutcome, OperationState
from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import MessageName
from perdura.abi.tool.handle_ready import ContextGoalIdentity, HandleReady
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    FingerprintProjector,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_AUTHORIZATION,
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RECORD_SYSCALL_TIMED_OUT,
    RESTATE_HANDLE_READY,
    RecordSyscallAuthorization,
    RecordSyscallCancelled,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    RecordSyscallTimedOut,
    RestateHandleReady,
    decide_record_authorization,
    decide_record_cancelled,
    decide_record_execution_started,
    decide_record_failure,
    decide_record_outcome_unknown,
    decide_record_request,
    decide_record_success,
    decide_record_timed_out,
    decide_restate_handle_ready,
)
from perdura.kernel.syscall.messages import (
    SYSCALL_AUTHORIZATION_NOTED,
    SYSCALL_CANCELLED,
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_FAILED,
    SYSCALL_OUTCOME_UNKNOWN,
    SYSCALL_PAYLOADS,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SYSCALL_TIMED_OUT,
    reduce_syscall_message,
)
from perdura.kernel.syscall.readiness import attach_terminal_readiness
from perdura.kernel.syscall.step_decision_command import (
    RECORD_STEP_DECISION_REQUEST,
    RecordStepDecisionRequest,
    StepDecisionRequestFingerprint,
    decide_record_step_decision_request,
    project_step_decision_request_fingerprint,
)
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import PluginName, RunId, SchemaVersion
from pydantic import BaseModel


class SyscallStateSelector(Protocol):
    def __call__(self, state: BaseModel) -> OperationState: ...


class ActiveOperationOriginValidator(Protocol):
    def __call__(
        self,
        command: RecordSyscallRequest | RecordStepDecisionRequest,
        state: BaseModel,
    ) -> bool: ...


class SyscallMessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


class OperationTerminalSettlementPlanner(Protocol):
    """What else the batch that records Operation terminals must commit.

    Given the state a terminal command is decided against and the Messages it
    decided, returns the Messages that settle every held wait those terminals
    complete, so the batch that ends the last awaited Operation also ends the
    wait on it.
    """

    def __call__(
        self,
        state: BaseModel,
        batch: tuple[Message, ...],
    ) -> tuple[Message, ...]: ...


class SyscallVisiblePluginValidator(Protocol):
    def __call__(
        self,
        name: PluginName,
        run_id: RunId,
        state: BaseModel,
    ) -> bool: ...


@dataclass(frozen=True)
class SyscallCommandDependencies:
    state_selector: SyscallStateSelector
    active_origin_validator: ActiveOperationOriginValidator
    visible_plugin_validator: SyscallVisiblePluginValidator
    message_definitions: EffectiveMessageDefinitionRegistry
    terminal_settlement_planner: OperationTerminalSettlementPlanner
    terminal_settlement_message_names: frozenset[MessageName]
    enrich_terminal_records: (
        Callable[[BaseModel, OperationState, tuple[Message, ...]], tuple[Message, ...]]
        | None
    ) = None


@dataclass(frozen=True)
class _Authorizer:
    state_selector: SyscallStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        del data
        self.state_selector(state)
        return True


@dataclass(frozen=True)
class _Decision:
    input_model: type[BaseModel]
    dependencies: SyscallCommandDependencies

    def __call__(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        try:
            decided = self._decide(data, state)
            operations = self.dependencies.state_selector(state)
            if isinstance(data, _TERMINAL_COMMAND_MODELS):
                decided = attach_terminal_readiness(
                    decided, operations.require(data.operation_id)
                )
            for message in decided:
                if message.meta.name in _SYSCALL_MESSAGE_NAMES:
                    operations = reduce_syscall_message(operations, message)
            if not isinstance(data, _TERMINAL_COMMAND_MODELS):
                return decided
            if self.dependencies.enrich_terminal_records is not None:
                decided = self.dependencies.enrich_terminal_records(
                    state, operations, decided
                )
            return (
                *decided,
                *self.dependencies.terminal_settlement_planner(state, decided),
            )
        except (ValueError, LookupError) as error:
            raise ContextCommandRefused(str(error)) from error

    def _decide(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location=(
                f"syscall.definitions.decision model={self.input_model.__qualname__}"
            ),
        )
        selected = self.dependencies.state_selector(state)
        if isinstance(command, RecordStepDecisionRequest):
            return decide_record_step_decision_request(
                command,
                selected,
                origin_is_active=self.dependencies.active_origin_validator(
                    command, state
                ),
            )
        if isinstance(command, RecordSyscallRequest):
            return decide_record_request(
                command,
                origin_is_active=self.dependencies.active_origin_validator(
                    command, state
                ),
            )
        if isinstance(command, RecordSyscallSuccess):
            return decide_record_success(
                command,
                selected,
                visible_payload=_visible_payload(
                    command,
                    state,
                    dependencies=self.dependencies,
                ),
            )
        if isinstance(command, RecordSyscallAuthorization):
            return decide_record_authorization(command, selected)
        if isinstance(command, RecordSyscallExecutionStarted):
            return decide_record_execution_started(command, selected)
        if isinstance(command, RecordSyscallOutcomeUnknown):
            return decide_record_outcome_unknown(
                command,
                selected,
                visible_payload=_visible_payload(
                    command,
                    state,
                    dependencies=self.dependencies,
                ),
            )
        if isinstance(command, RecordSyscallTimedOut):
            return decide_record_timed_out(
                command,
                selected,
                visible_payload=_visible_payload(
                    command,
                    state,
                    dependencies=self.dependencies,
                ),
            )
        if isinstance(command, RecordSyscallCancelled):
            return decide_record_cancelled(
                command,
                selected,
                visible_payload=_visible_payload(
                    command,
                    state,
                    dependencies=self.dependencies,
                ),
            )
        if isinstance(command, RestateHandleReady):
            _require_restatable_readiness(command.ready, selected)
            return decide_restate_handle_ready(command, selected)
        if isinstance(command, RecordSyscallFailure):
            return decide_record_failure(
                command,
                selected,
                visible_payload=_visible_payload(
                    command,
                    state,
                    dependencies=self.dependencies,
                ),
            )
        raise ValueError(
            "syscall.definitions.decision: unregistered command model; "
            f"model={type(command).__qualname__}"
        )


def _require_restatable_readiness(ready: HandleReady, state: OperationState) -> None:
    """Only a creator's settled result Operation is restated, to its owner.

    It settles once, at its child's first goal outcome; a later outcome of the
    reopened child is the one readiness an Operation owes after its terminal.
    """

    operation = state.require(ready.operation_id)
    if (
        operation.request.name not in CONTEXT_CREATION_OPERATIONS
        or not isinstance(ready.identity, ContextGoalIdentity)
        or ready.context_id != operation.context_id
        or ready.owner_run_id != operation.run_id
        or ready.operation != operation.request.name
    ):
        raise ValueError(
            "syscall.restate_handle_ready restates only a creator's result "
            "Operation to its owner; "
            f"operation_id={operation.operation_id!r} "
            f"operation={operation.request.name!r}"
        )


_TERMINAL_COMMAND_MODELS = (
    RecordSyscallSuccess,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallTimedOut,
    RecordSyscallCancelled,
)

_SYSCALL_MESSAGE_NAMES = frozenset(name for name, _ in SYSCALL_PAYLOADS)


@dataclass(frozen=True)
class _TerminalEmissionPolicy:
    input_model: (
        type[RecordSyscallSuccess]
        | type[RecordSyscallFailure]
        | type[RecordSyscallOutcomeUnknown]
        | type[RecordSyscallTimedOut]
        | type[RecordSyscallCancelled]
    )
    internal_name: MessageName
    dependencies: SyscallCommandDependencies

    def __call__(
        self,
        data: BaseModel,
        state: BaseModel,
        message: Message,
    ) -> bool:
        command = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location="syscall.definitions.dynamic_emission.command",
        )
        if message.meta.name in self.dependencies.terminal_settlement_message_names:
            # A settlement is admitted only as the exact Message this command's
            # own decision derives, so the policy cannot drift from the planner.
            return message in _Decision(self.input_model, self.dependencies)(
                data, state
            )
        selected = self.dependencies.state_selector(state)
        operation = selected.require(command.operation_id)
        if message.meta.name == self.internal_name:
            return (
                message.meta.id == command.message_id
                and message.meta.caused_by == operation.request_message_id
            )
        payload = _visible_payload(
            command,
            state,
            dependencies=self.dependencies,
        )
        if payload is None or command.visible_message_id is None:
            return False
        return (
            message.meta.id == command.visible_message_id
            and message.meta.name == command.visible_name
            and message.meta.caused_by == command.message_id
            and message.meta.at == command.occurred_at
            and message.data == payload
        )


# One decoded visible payload per Command value, for the state it was decoded
# against. The decision decodes it, and the emission policy then checks the
# decided Message against the same Command and state: the decode and its
# consistency checks run once per commit, not once per reader.
_VISIBLE_PAYLOADS: DerivedIndex[
    BaseModel, tuple[weakref.ref[BaseModel], BaseModel | None]
] = DerivedIndex()


def _visible_payload(
    command: (
        RecordSyscallSuccess
        | RecordSyscallFailure
        | RecordSyscallOutcomeUnknown
        | RecordSyscallTimedOut
        | RecordSyscallCancelled
    ),
    state: BaseModel,
    *,
    dependencies: SyscallCommandDependencies,
) -> BaseModel | None:
    held = _VISIBLE_PAYLOADS.held(command)
    if held is not None and held[0]() is state:
        return held[1]
    payload = _decoded_visible_payload(command, state, dependencies=dependencies)
    _VISIBLE_PAYLOADS.remember(command, (weakref.ref(state), payload))
    return payload


def _decoded_visible_payload(
    command: (
        RecordSyscallSuccess
        | RecordSyscallFailure
        | RecordSyscallOutcomeUnknown
        | RecordSyscallTimedOut
        | RecordSyscallCancelled
    ),
    state: BaseModel,
    *,
    dependencies: SyscallCommandDependencies,
) -> BaseModel | None:
    if command.visible_name is None:
        return None
    if command.visible_schema_version is None:
        raise ValueError("syscall visible emission requires an exact schema version")
    operation = dependencies.state_selector(state).require(command.operation_id)
    definition = dependencies.message_definitions.resolve(
        command.visible_name,
        command.visible_schema_version,
    )
    if definition.scope is not MessageScope.CONTEXT:
        raise ValueError(
            "syscall visible emission requires a JOB MessageDefinition; "
            f"name={command.visible_name!r} scope={definition.scope.value!r}"
        )
    if command.visible_name == HANDLE_READY:
        payload = definition.decode_payload(
            command.visible_payload,
            from_version=command.visible_schema_version,
        )
        ready = require_closed_frozen_model_instance(
            payload,
            model_type=HandleReady,
            location="syscall.definitions.handle_ready",
        )
        if ready.operation_id != command.operation_id:
            raise ValueError(
                "handle.ready operation_id mismatch; "
                f"expected={command.operation_id!r} actual={ready.operation_id!r}"
            )
        if ready.owner_run_id != operation.run_id:
            raise ValueError(
                "handle.ready owner_run_id mismatch; "
                f"expected={operation.run_id!r} actual={ready.owner_run_id!r}"
            )
        request_arguments = operation.request.arguments
        expected_identity = (
            request_arguments.get("identity")
            if isinstance(request_arguments, dict)
            else None
        )
        identity_matches = ready.identity.model_dump(mode="json") == expected_identity
        if (
            expected_identity is None
            and operation.request.name in CONTEXT_CREATION_OPERATIONS
        ):
            # Context creation learns its target identity after provisioning.
            # Context goal completion verifies the exact creator Operation
            # before submitting this fact; other Handles match their request.
            identity_matches = isinstance(ready.identity, ContextGoalIdentity)
        if not identity_matches:
            raise ValueError(
                "handle.ready public identity mismatch; "
                f"operation_id={command.operation_id!r} "
                f"expected={expected_identity!r} "
                f"actual={ready.identity.model_dump(mode='json')!r}"
            )
        if ready.operation != operation.request.name:
            raise ValueError(
                "handle.ready operation mismatch; "
                f"expected={operation.request.name!r} actual={ready.operation!r}"
            )
        if isinstance(command, RecordSyscallSuccess) and ready.status not in {
            OperationOutcome.SUCCEEDED,
            OperationOutcome.FAILED,
        }:
            raise ValueError(
                "handle.ready success command requires succeeded or failed status; "
                f"operation_id={command.operation_id!r} status={ready.status.value!r}"
            )
        if (
            not isinstance(command, RecordSyscallSuccess)
            and ready.status is OperationOutcome.SUCCEEDED
        ):
            raise ValueError(
                "handle.ready failure command cannot declare succeeded; "
                f"operation_id={command.operation_id!r}"
            )
        return ready
    raw_name = str(command.visible_name)
    parts = raw_name.split(".")
    if len(parts) != 3 or parts[0] != "plugin" or parts[2] != "tool_result":
        raise ValueError(
            "syscall visible emission requires plugin.<name>.tool_result; "
            f"name={raw_name!r}"
        )
    name = PluginName(parts[1])
    if operation.run_id is None:
        raise ValueError("Plugin visible results require an actual owning Run")
    if not dependencies.visible_plugin_validator(name, operation.run_id, state):
        raise ValueError(
            "syscall visible emission requires an active task Plugin; "
            f"name={name!r} run_id={operation.run_id!r}"
        )
    payload = definition.decode_payload(
        command.visible_payload,
        from_version=command.visible_schema_version,
    )
    payload_data = payload.model_dump(mode="python")
    if payload_data.get("operation_id") != command.operation_id:
        raise ValueError(
            "syscall visible payload operation_id mismatch; "
            f"expected={command.operation_id!r} "
            f"actual={payload_data.get('operation_id')!r}"
        )
    expected_terminal = (
        command.result if isinstance(command, RecordSyscallSuccess) else command.error
    )
    terminal_field = "result" if isinstance(command, RecordSyscallSuccess) else "error"
    if payload_data.get(terminal_field) != expected_terminal.model_dump(mode="python"):
        raise ValueError(
            "syscall visible payload terminal mismatch; "
            f"field={terminal_field!r} operation_id={command.operation_id!r}"
        )
    return payload


def syscall_message_definitions(
    reducer: SyscallMessageReducer,
) -> tuple[MessageDefinition, ...]:
    """Every canonical Syscall fact at schema version 1."""

    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=reducer,
        )
        for name, payload in SYSCALL_PAYLOADS
    )


def syscall_command_definitions(
    dependencies: SyscallCommandDependencies,
) -> tuple[CommandDefinition, ...]:
    specifications = (
        (RECORD_SYSCALL_REQUEST, RecordSyscallRequest, (SYSCALL_REQUESTED,), None),
        (
            RECORD_STEP_DECISION_REQUEST,
            RecordStepDecisionRequest,
            (SYSCALL_REQUESTED,),
            None,
        ),
        (
            RECORD_SYSCALL_AUTHORIZATION,
            RecordSyscallAuthorization,
            (SYSCALL_AUTHORIZATION_NOTED,),
            None,
        ),
        (
            RECORD_SYSCALL_EXECUTION_STARTED,
            RecordSyscallExecutionStarted,
            (SYSCALL_EXECUTION_STARTED,),
            None,
        ),
        (
            RECORD_SYSCALL_OUTCOME_UNKNOWN,
            RecordSyscallOutcomeUnknown,
            (),
            _TerminalEmissionPolicy(
                RecordSyscallOutcomeUnknown,
                SYSCALL_OUTCOME_UNKNOWN,
                dependencies,
            ),
        ),
        (
            RECORD_SYSCALL_TIMED_OUT,
            RecordSyscallTimedOut,
            (),
            _TerminalEmissionPolicy(
                RecordSyscallTimedOut,
                SYSCALL_TIMED_OUT,
                dependencies,
            ),
        ),
        (
            RECORD_SYSCALL_CANCELLED,
            RecordSyscallCancelled,
            (),
            _TerminalEmissionPolicy(
                RecordSyscallCancelled,
                SYSCALL_CANCELLED,
                dependencies,
            ),
        ),
        (RESTATE_HANDLE_READY, RestateHandleReady, (HANDLE_READY,), None),
        (
            RECORD_SYSCALL_SUCCESS,
            RecordSyscallSuccess,
            (),
            _TerminalEmissionPolicy(
                RecordSyscallSuccess,
                SYSCALL_SUCCEEDED,
                dependencies,
            ),
        ),
        (
            RECORD_SYSCALL_FAILURE,
            RecordSyscallFailure,
            (),
            _TerminalEmissionPolicy(
                RecordSyscallFailure,
                SYSCALL_FAILED,
                dependencies,
            ),
        ),
    )
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.CONTEXT,
            input_model=input_model,
            fingerprint_projector=_fingerprint_projector(input_model),
            authorizer=_Authorizer(dependencies.state_selector),
            decision=_Decision(input_model, dependencies),
            emitted_message_names=emitted,
            dynamic_emitted_message_policy=dynamic_policy,
        )
        for name, input_model, emitted, dynamic_policy in specifications
    )


def _fingerprint_projector(input_model: type[BaseModel]) -> FingerprintProjector:
    """The decision request names its retained body's digest; every other
    command projects its whole input."""

    if input_model is not RecordStepDecisionRequest:
        return default_fingerprint_projector(input_model)
    return FingerprintProjector(
        projection_model=StepDecisionRequestFingerprint,
        covered_input_fields=tuple(RecordStepDecisionRequest.model_fields),
        project=project_step_decision_request_fingerprint,
    )


__all__ = [
    "ActiveOperationOriginValidator",
    "SyscallCommandDependencies",
    "SyscallMessageReducer",
    "SyscallStateSelector",
    "syscall_command_definitions",
    "syscall_message_definitions",
]
