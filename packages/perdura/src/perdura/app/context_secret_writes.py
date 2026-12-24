"""Host-side writes of one Context secret, beside the settings and Agent paths."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionCommands
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.kernel.context.resolution import ContextLineage, ResolvedContext
from perdura.kernel.context.security_commands import ChangeContextSecret
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_message_id,
    derive_secret_binding_id,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    RuntimeComponentId,
    SecretBindingId,
    SecretName,
)


class ContextSnapshots(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    def new_deadline(self) -> LocalDeadline: ...


class ContextConfigurations(Protocol):
    def current_lineage(
        self, context_id: ContextId
    ) -> AbstractAsyncContextManager[ContextLineage]: ...

    def resolve_lineage(self, lineage: ContextLineage) -> ResolvedContext: ...


@dataclass(frozen=True)
class ContextSecretWriter:
    """Commit a value the Host obtained for a Context; the caller holds admission."""

    instance: InstanceSettingsRuntime
    contexts: ContextSnapshots
    commands: ContextExecutionCommands
    settings: SettingsUseCases
    component: RuntimeComponentId

    async def change_held(
        self,
        state: ContextState,
        *,
        name: SecretName,
        binding_identity: SecretBindingId,
        value: str | None,
        command_id: CommandId,
    ) -> None:
        """Bind `value` under `name`, or disable the name when there is none."""

        context_id = state.record.context_id
        prepared = (
            ()
            if value is None
            else await self.settings.prepare_context_secret_batch(
                context_id=context_id,
                command_id=command_id,
                fields=((str(name), value),),
                binding_identities=((name, binding_identity),),
            )
        )
        await self.commands.submit_held(
            context_id,
            Command(
                command_id=command_id,
                name=CommandName("context.change_secret"),
                data=ChangeContextSecret(
                    context_id=context_id,
                    expected_revision=state.record.revision,
                    name=name,
                    decision=SecretLocalDecision.BIND
                    if prepared
                    else SecretLocalDecision.DISABLE,
                    binding=InstanceSecretBinding(
                        name=name,
                        revision=prepared[0].revision,
                        binding_identity=binding_identity,
                    )
                    if prepared
                    else None,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.instance.command_time(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        component_id=self.component,
                        content_authority=MessageAuthority.RUNTIME,
                    ),
                ),
            ),
            deadline=self.contexts.new_deadline(),
        )
        if prepared:
            settled = await self.contexts.snapshot(context_id)
            await self.settings.finalize_secret_batch(
                prepared, before=state.record, after=settled.record
            )


@dataclass(frozen=True)
class PersonalContextSecrets:
    """Secrets of the Personal Context, which every workspace descends from.

    A workspace inherits such a secret by the ordinary lineage rule, unless it
    disables the name or a permission rule forbids it.
    """

    coordinator: ContextAdmissionCoordinator
    writer: ContextSecretWriter
    configurations: ContextConfigurations

    async def store(self, name: str, value: str, command_id: CommandId) -> None:
        async with self.coordinator.hold():
            state = await self._personal()
            canonical = SecretName(name)
            await self.writer.change_held(
                state,
                name=canonical,
                binding_identity=next(
                    (
                        item.binding_identity
                        for item in state.record.declarations.secret_bindings
                        if item.name == canonical
                    ),
                    derive_secret_binding_id(command_id, canonical),
                ),
                value=value,
                command_id=command_id,
            )

    async def holds(self, name: str) -> bool:
        declared = (await self._personal()).record.declarations
        return any(item.name == name for item in declared.secret_bindings)

    async def reaches(self, name: str, context_id: ContextId) -> bool:
        """Whether `name` means the Personal secret to this Context.

        It does not once the Context disabled the name or bound its own value.
        """

        async with self.configurations.current_lineage(context_id) as lineage:
            personal = self.writer.instance.state.contexts.personal_context_id
            return any(
                item.name == name
                and item.binding is not None
                and item.origin.context_id == personal
                for item in self.configurations.resolve_lineage(lineage).secrets
            )

    async def _personal(self) -> ContextState:
        context_id = self.writer.instance.state.contexts.personal_context_id
        if context_id is None:
            raise LookupError("This Instance has no Personal Context yet")
        return await self.writer.contexts.snapshot(context_id)


__all__ = [
    "ContextConfigurations",
    "ContextSecretWriter",
    "ContextSnapshots",
    "PersonalContextSecrets",
]
