"""Agent settings reads and edits through native Context control authority."""

from collections.abc import Callable

from perdura.abi.execution.context import (
    ExecutionContextSettingsPatch,
    ExecutionSettings,
)
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.settings_fields import (
    SETTINGS_FIELDS,
    SettingReading,
    settings_schema_fields,
)
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.settings_commands import (
    CHANGE_CONTEXT_SETTINGS,
    ChangeContextSettings,
)
from perdura.kernel.context.settings_reading import read_context_settings
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import CommandId, ContextId, OccurredAt
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


def agent_settings_patch(
    patch: ExecutionContextSettingsPatch,
) -> tuple[ExecutionSettings, tuple[str, ...]]:
    """Validate assignments and resets against the one field-writer inventory."""
    values = patch.model_dump(mode="python", exclude_unset=True)
    values.pop("reset_fields", None)
    concrete = {name: value for name, value in values.items() if value is not None}
    requested = set(concrete) | {field.value for field in patch.reset_fields}
    writable = {
        field.name
        for field in SETTINGS_FIELDS
        if field.agent_writable and OwnerScopeKind.CONTEXT in field.stated_at
    }
    if requested - writable:
        raise ValueError("An Agent cannot edit an operator-owned Context setting")
    reset_values = {field.value: None for field in patch.reset_fields}
    return ExecutionSettings.model_validate({**concrete, **reset_values}), tuple(
        sorted(requested)
    )


class ContextAgentSettings:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        instance: Callable[[], InstanceRows],
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._access = access
        self._configurations = configurations
        self._coordinator = coordinator
        self._instance = instance
        self._clock = clock

    async def schema(self, caller: ContextCaller, context_id: ContextId) -> JsonObject:
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.SETTINGS_SCHEMA, {"context_id": context_id}
            )
            await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            return _JSON_OBJECT.validate_python(
                {
                    "fields": settings_schema_fields(
                        tuple(
                            str(item.model_id)
                            for item in self._instance().settings.models
                        )
                    )
                }
            )

    async def read(
        self, caller: ContextCaller, context_id: ContextId
    ) -> dict[str, SettingReading]:
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.SETTINGS, {"context_id": context_id}
            )
            state = await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            return await self._read_held(state)

    async def _read_held(self, state: ContextNow) -> dict[str, SettingReading]:
        lineage = await self._configurations.lineage_for_held(state)
        return read_context_settings(
            instance=self._instance().settings,
            configuration=self._configurations.resolve_lineage(lineage),
        )

    async def configure(
        self,
        caller: ContextCaller,
        context_id: ContextId,
        patch: ExecutionContextSettingsPatch,
        *,
        reason: str = "",
    ) -> dict[str, SettingReading]:
        values, fields = agent_settings_patch(patch)
        command_id = CommandId(
            derive_intent_digest(
                "context.agent.settings",
                str(caller.context_id),
                str(caller.run_id),
                str(caller.operation_id),
                str(context_id),
            )
        )
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller,
                ContextHostOperation.CONFIGURE,
                {
                    "context_id": context_id,
                    "patch": patch.model_dump(mode="json"),
                    "reason": reason,
                },
            )
            target = await self._access.target(
                caller, context_id, FileAccess.READ_WRITE
            )
            receipt = await self._access.read_target_command_receipt(
                caller, context_id, command_id
            )
            if receipt is None:
                if (
                    values.default_model_id is not None
                    and values.default_model_id
                    not in {
                        str(item.model_id) for item in self._instance().settings.models
                    }
                ):
                    raise ValueError(
                        "Context model must exist in the Instance model catalog"
                    )
                await self._access.submit_target(
                    caller,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CHANGE_CONTEXT_SETTINGS,
                        data=ChangeContextSettings(
                            context_id=context_id,
                            expected_revision=target.record.revision,
                            settings=values,
                            fields=fields,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._clock(),
                            source=EndpointMessageSource(
                                kind=MessageSourceKind.ENDPOINT,
                                endpoint_id=context_endpoint_id(caller.context_id),
                            ),
                        ),
                    ),
                )
            return await self._read_held(
                await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            )
