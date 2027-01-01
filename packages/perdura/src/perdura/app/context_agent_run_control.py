"""Control Actor-current Context work through its canonical command."""

from collections.abc import Callable

from perdura.abi.context import ContextControlAction
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.kernel.context.control import CONTROL_CONTEXT, ControlContext
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
)


class ContextAgentRunControl:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._access = access
        self._coordinator = coordinator
        self._clock = clock

    async def control(
        self,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        action: ContextControlAction,
    ) -> JsonObject:
        operation = ContextHostOperation(f"agents.{action.value}")
        if context_id == caller.context_id:
            # An Agent ends its own execution with return or RunFailed;
            # controls act on Agents below it.
            raise ContextAccessDenied(
                f"An Agent does not {action.value} its own Context: end the "
                "execution with return, or raise RunFailed"
            )
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller,
                operation,
                {"context_id": context_id},
            )
            await self._access.target(caller, context_id, FileAccess.READ_WRITE)
            command_id = CommandId(
                derive_intent_digest(
                    "context.agent.control", caller.model_dump_json(), str(context_id)
                )
            )
            await self._access.submit_target(
                caller,
                context_id,
                Command(
                    command_id=command_id,
                    name=CONTROL_CONTEXT,
                    data=ControlContext(
                        context_id=context_id,
                        action=action,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=EndpointMessageSource(
                            kind=MessageSourceKind.ENDPOINT,
                            endpoint_id=context_endpoint_id(caller.context_id),
                        ),
                    ),
                ),
            )
            target = await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            return {
                "context_id": context_id,
                "paused": target.record.paused,
            }
