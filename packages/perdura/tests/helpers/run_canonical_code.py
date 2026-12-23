"""Real native canonical-source executor with isolated admission ports."""

from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.run_owned_operations import RunOperation
from perdura.abi.execution.syscall import (
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.app.context_actor_access import ContextLogAdvanceSubscription
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.infra.runtime.execution.run_owned_operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt, PositionedMessage
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, StepId

from helpers.long_context_history import long_context
from helpers.run_operation_services import isolated_run_services


@dataclass(frozen=True)
class CanonicalStateReader:
    """One Context's committed state, as the kernel's Handle authorities read it."""

    state: ContextState

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("Unknown Context")
        return self.state

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        raise AssertionError("State reads cannot read unrelated secret facts")


@dataclass
class CanonicalSourcePorts:
    state: ContextState
    coordinator: ContextAdmissionCoordinator

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("Unknown Context")
        return self.state

    async def snapshot(self, caller: ContextCaller) -> ContextState:
        self.coordinator.require_held()
        return self.resident_state(caller.context_id)

    async def current(self, context_id: ContextId) -> ContextState:
        return self.resident_state(context_id)

    async def preparation_state(self, caller: ContextCaller) -> ContextState:
        return await self.snapshot(caller)

    async def submit(self, caller: ContextCaller, command: Command) -> AppendReceipt:
        raise AssertionError(f"Source lookup cannot write: {caller} {command}")

    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        raise AssertionError(
            f"Source lookup cannot write: {context_id} {command} {deadline}"
        )

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        raise AssertionError(f"Source lookup cannot subscribe: {context_id}")

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        raise AssertionError("Source lookup cannot read unrelated secret facts")

    def record_request(
        self, executor: RunOwnedOperationExecutor, arguments: JsonObject
    ) -> None:
        source = self.state.operations.require(executor.operation_id).model_copy(
            update={
                "request": SyscallRequest(
                    name=SyscallName(RunOperation.CANONICAL_CODE.value),
                    result_authority=MessageAuthority.RUNTIME,
                    arguments=arguments,
                )
            }
        )
        self.state = ContextState.model_validate(
            {
                **self.state.model_dump(mode="python"),
                "operations": self.state.operations.model_copy(
                    update={
                        "operations": tuple(
                            source
                            if operation.operation_id == source.operation_id
                            else operation
                            for operation in self.state.operations.operations
                        )
                    }
                ),
            }
        )


def canonical_source_executor(
    root: Path, codes: tuple[str | None, ...], *, runs: int = 1
) -> tuple[RunOwnedOperationExecutor, CanonicalSourcePorts]:
    state = long_context(
        runs=runs, steps_per_run=len(codes) + 1, messages_per_run=0
    ).state
    owner = state.runs[-1]
    steps = list(state.steps)
    for index, code in enumerate(codes):
        position = len(steps) - len(codes) - 1 + index
        step = steps[position]
        if code is None:
            execution = None
        else:
            if step.execution is None:
                raise ValueError("Recorded fixture Step requires execution")
            execution = step.execution.model_copy(update={"canonical_code": code})
        steps[position] = step.model_copy(update={"execution": execution})
    state = ContextState.model_validate(
        {**state.model_dump(mode="python"), "steps": tuple(steps)}
    )
    source = state.operations.operations[-1]
    coordinator = ContextAdmissionCoordinator()
    ports = CanonicalSourcePorts(state, coordinator)
    backend = SecretOperationBackend(
        root / "operations.json", LocalSecretBackend(root / "secrets.json")
    )
    executor = RunOwnedOperationExecutor(
        contexts=ports,
        access=ports,
        commands=ports,
        coordinator=coordinator,
        context_id=state.record.context_id,
        origin_run_id=owner.invocation.run_id,
        origin_step_id=owner.step_ids[-1],
        operation_id=source.operation_id,
        operation_origin=StepOperationOrigin(step_id=owner.step_ids[-1]),
        instance_root=root,
        clock=lambda: OccurredAt(3),
        deadline_factory=lambda: create_local_deadline(10),
        user_timezone="UTC",
        secret_backend=backend,
        services=isolated_run_services(state, root, backend),
    )
    return executor, ports


def recorded_step(
    executor: RunOwnedOperationExecutor, ports: CanonicalSourcePorts, index: int = 0
) -> StepId:
    return run_by_id(ports.state, executor.run_id).step_ids[index]
