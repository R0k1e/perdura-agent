"""Bind opaque Context credentials using the existing prepared-secret transaction."""

from collections.abc import Callable

from perdura.abi.context_secrets import ContextSecretBindingView
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.notice.message import EndpointMessageSource, MessageSourceKind
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretBindingMetadata,
    SecretLocalDecision,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.security_commands import ChangeContextSecret
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    OccurredAt,
    SecretBindingId,
    SecretName,
)


def context_secret_write_command_id(
    caller: ContextCaller, context_id: ContextId
) -> CommandId:
    return CommandId(
        derive_intent_digest(
            "context.agent.store_secret", caller.model_dump_json(), str(context_id)
        )
    )


class ContextAgentSecrets:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        configurations: ContextRuntimeQueries,
        coordinator: ContextAdmissionCoordinator,
        settings: SettingsUseCases,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._access = access
        self._configurations = configurations
        self._coordinator = coordinator
        self._settings = settings
        self._clock = clock

    async def list(
        self, caller: ContextCaller, context_id: ContextId
    ) -> tuple[ContextSecretBindingView, ...]:
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller, ContextHostOperation.SECRETS, {"context_id": context_id}
            )
            state = await self._access.target(caller, context_id, FileAccess.READ_ONLY)
            configuration = self._configurations.resolve_lineage(
                await self._configurations.lineage_for_held(state)
            )
            return tuple(
                ContextSecretBindingView(
                    name=item.name,
                    reference=None
                    if item.binding is None
                    else OpaqueSecretRef(name=str(item.name)),
                    origin=item.origin,
                )
                for item in configuration.secrets
            )

    async def delete(
        self, caller: ContextCaller, context_id: ContextId, name: SecretName
    ) -> None:
        """Remove a secret this Context stores itself, as the person's removal does.

        Only the caller's own binding goes; an inherited one stays with the
        Context that declares it.
        """

        command_id = CommandId(
            derive_intent_digest(
                "context.agent.delete_secret",
                caller.model_dump_json(),
                str(context_id),
                str(name),
            )
        )
        async with self._coordinator.hold():
            await self._access.validate_call(
                caller,
                ContextHostOperation.DELETE_SECRET,
                {"context_id": context_id, "name": name},
            )
            if context_id != caller.context_id:
                raise PermissionError("An Agent deletes only its own Context's secrets")
            target = await self._access.target(
                caller, context_id, FileAccess.READ_WRITE
            )
            if (
                await self._access.read_target_command_receipt(
                    caller, context_id, command_id
                )
                is not None
            ):
                return
            if all(
                item.name != name for item in target.record.declarations.secret_bindings
            ):
                raise ValueError(
                    f"This space stores no secret named {name!r}; "
                    "workspace.secrets.list() names the ones it holds"
                )
            await self._access.submit_target(
                caller,
                context_id,
                Command(
                    command_id=command_id,
                    name=CommandName("context.change_secret"),
                    data=ChangeContextSecret(
                        context_id=context_id,
                        expected_revision=target.record.revision,
                        name=name,
                        decision=SecretLocalDecision.INHERIT,
                        binding=None,
                        message_id=derive_message_id(command_id, 0),
                        occurred_at=self._clock(),
                        source=EndpointMessageSource(
                            kind=MessageSourceKind.ENDPOINT,
                            endpoint_id=context_endpoint_id(caller.context_id),
                        ),
                    ),
                ),
            )

    async def store(
        self,
        caller: ContextCaller,
        context_id: ContextId,
        name: SecretName,
        secret_value: str,
        *,
        binding: SecretBindingMetadata,
        expected_binding_identity: SecretBindingId | None,
        ctx: StepKernelCtx,
    ) -> OpaqueSecretRef:
        command_id = context_secret_write_command_id(caller, context_id)

        async def admitted_target() -> ContextNow:
            return await self._store_target_held(
                caller,
                context_id,
                name,
                secret_value,
                binding=binding,
                expected_binding_identity=expected_binding_identity,
                ctx=ctx,
            )

        async with self._coordinator.hold():
            await admitted_target()
        # The store may answer only after a person did, so nobody waits for it
        # here. It names every value anew: this one replaces none, and is in
        # force only once the command below commits against the same binding.
        prepared = await self._settings.prepare_context_secret_batch(
            context_id=context_id,
            command_id=command_id,
            fields=((str(name), secret_value),),
            binding_identities=((name, binding.binding_identity),),
        )
        async with self._coordinator.hold():
            target = await admitted_target()
            receipt = await self._access.read_target_command_receipt(
                caller, context_id, command_id
            )
            if receipt is None:
                await self._access.submit_target(
                    caller,
                    context_id,
                    Command(
                        command_id=command_id,
                        name=CommandName("context.change_secret"),
                        data=ChangeContextSecret(
                            context_id=context_id,
                            expected_revision=target.record.revision,
                            name=name,
                            decision=SecretLocalDecision.BIND,
                            binding=InstanceSecretBinding(
                                name=name,
                                revision=prepared[0].revision,
                                binding_identity=binding.binding_identity,
                            ),
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self._clock(),
                            source=EndpointMessageSource(
                                kind=MessageSourceKind.ENDPOINT,
                                endpoint_id=context_endpoint_id(caller.context_id),
                            ),
                        ),
                    ),
                )
            settled = await self._access.target(
                caller, context_id, FileAccess.READ_WRITE
            )
        # Whoever holds the admission from here on reads the new revision.
        await self._settings.finalize_secret_batch(
            prepared, before=target.record, after=settled.record
        )
        if all(
            item.revision != prepared[0].revision
            for item in settled.record.declarations.secret_bindings
        ):
            # Only a repeated write reaches this: its command committed
            # another value, or a later write replaced it.
            raise PermissionError(
                "The secret changed after this write; the given value is not stored"
            )
        return OpaqueSecretRef(name=str(name))

    async def _store_target_held(
        self,
        caller: ContextCaller,
        context_id: ContextId,
        name: SecretName,
        secret_value: str,
        *,
        binding: SecretBindingMetadata,
        expected_binding_identity: SecretBindingId | None,
        ctx: StepKernelCtx,
    ) -> ContextNow:
        """The Context whose binding is still the prepared one, if the call may write."""

        await self._access.validate_call(
            caller,
            ContextHostOperation.STORE_SECRET,
            {"context_id": context_id, "name": name, "secret_value": secret_value},
        )
        target = await self._access.target(caller, context_id, FileAccess.READ_WRITE)
        if (
            (ctx.context_id, ctx.run_id, ctx.operation_id)
            != (caller.context_id, caller.run_id, caller.operation_id)
            or binding.owner != IMProfileOwner.context(caller.context_id)
            or context_id != caller.context_id
            or binding.name != name
        ):
            raise PermissionError("Prepared secret storage belongs to another caller")
        current = next(
            (
                item
                for item in target.record.declarations.secret_bindings
                if item.name == name
            ),
            None,
        )
        if (
            None if current is None else current.binding_identity
        ) != expected_binding_identity:
            raise PermissionError(
                "Secret binding changed; prepare the current binding before writing"
            )
        if current is not None and current.binding_identity != binding.binding_identity:
            raise PermissionError(
                "A value rotation cannot replace its binding lifetime"
            )
        context_write = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=context_id
            ),
            level=PermissionLevel.READ_WRITE,
        )
        secret_write = PermissionRequirement(
            object=secret_binding_object(ctx.instance_id, binding),
            level=PermissionLevel.READ_WRITE,
        )
        await ctx.require_permissions(
            (context_write, secret_write),
            ownership=(context_write, secret_write)
            if expected_binding_identity is None
            else (context_write,),
            reason="Store the exact prepared secret binding without exporting its value",
        )
        return target
