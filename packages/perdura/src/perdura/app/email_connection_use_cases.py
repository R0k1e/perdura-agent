"""Application boundary for InstanceActor-owned Email lifecycle facts."""

from __future__ import annotations

from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass
from functools import partial

from perdura.abi.plugin.email import (
    EmailBinding,
    EmailBindingId,
    EmailConnection,
    MaterializedEmailTransport,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import prepare_email_credentials
from perdura.abi.plugin.messaging_identity import EmailServiceIdentity
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.email_certificates import EmailCertificateSourcePort
from perdura.app.gateway_session_use_cases import BackendGatewayCommandAccess
from perdura.app.secret_materialization import (
    materialize_current_secrets,
    select_messaging_binding_configuration,
    select_messaging_profile,
    select_messaging_secret_bindings,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.secret_reads import read_secrets
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.instance.gateways import (
    REGISTER_EMAIL_CONNECTION,
    REMOVE_EMAIL_BINDING,
    REMOVE_EMAIL_CONNECTION,
    SET_EMAIL_BINDING,
    RegisterEmailConnection,
    RemoveEmailBinding,
    RemoveEmailConnection,
    SetEmailBinding,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.identities import (
    CommandId,
    EmailConnectionId,
    OperationId,
)


@dataclass(frozen=True)
class EmailConnectionUseCases:
    runtime: BackendGatewayCommandAccess
    certificates: EmailCertificateSourcePort | None = None

    async def materialize_retained_transport(
        self,
        connection: EmailConnection,
        *,
        configurations: ContextRuntimeQueries,
        backend: SecretOperationPort,
    ) -> MaterializedEmailTransport:
        """Resume only a current native acquisition, without inventing a new Run."""

        return await read_secrets(
            nullcontext,
            partial(
                self._retained_transport,
                connection,
                configurations=configurations,
                backend=backend,
            ),
        )

    async def _retained_transport(
        self,
        connection: EmailConnection,
        *,
        configurations: ContextRuntimeQueries,
        backend: SecretOperationPort,
    ) -> MaterializedEmailTransport:
        def require_acquisition() -> None:
            current = self.runtime.state.gateways.email_connection(
                connection.connection_id
            )
            if current != connection:
                raise PermissionError("Retained Email acquisition is no longer current")

        require_acquisition()
        account = connection.credential_selection.account
        if account is None:
            raise PermissionError("Retained Email acquisition has no actual account")
        context_id = connection.execution.context_id
        async with (
            configurations.current_lineage(context_id) as lineage,
            AsyncExitStack() as files,
        ):
            configuration = await configurations.prepared_lineage(lineage)
            units = configurations.runtime_for(
                configuration
            ).registry.plugin_config_inheritance_units(account.platform)
            profile, _digest = select_messaging_profile(
                account, configuration=configuration, inheritance_units=units
            )

            def binding_configuration(current):
                return select_messaging_binding_configuration(
                    account,
                    configuration=current,
                    lineage=lineage,
                    inheritance_units=units,
                    resolve_lineage=configurations.resolve_lineage,
                )

            bindings = select_messaging_secret_bindings(
                account,
                configuration=configuration,
                binding_configuration=binding_configuration(configuration),
                instance=self.runtime.state,
                inheritance_units=units,
            )
            selection = PreparedEmailTransport(
                account=account,
                email_address=connection.email_address,
                service=EmailServiceIdentity.model_validate_json(
                    account.service_identity
                ),
                ca_cert_path=str(profile.fields.get("ca_cert_path") or ""),
                credentials=prepare_email_credentials(
                    {**profile.fields, **profile.secret_refs}, bindings
                ),
            )
            if not selection.credentials.fully_referenced:
                # Native Email configuration normalizes these secret fields to
                # actual bindings. A low-level literal utility is not evidence
                # of a retained credential lifetime.
                raise PermissionError(
                    "Retained Email credentials require canonical bound references"
                )
            if selection.secret_selection != connection.credential_selection:
                raise PermissionError("Retained Email credential lifetime changed")
            certificate = None
            if selection.ca_cert_path:
                if self.certificates is None:
                    raise RuntimeError("Email CA capture authority is unavailable")
                certificate = await files.enter_async_context(
                    self.certificates.prepare(
                        connection.execution, selection.ca_cert_path
                    )
                )
            if connection.certificate_selection != (
                certificate.selection if certificate is not None else None
            ):
                raise PermissionError("Retained Email CA source changed")
            if certificate is not None:
                decision = resolve_context_permissions(
                    lineage,
                    (certificate.requirement,),
                    goal_epoch=lineage.nodes[-1].permission_goal_epoch,
                    refusal_aliases=(
                        (certificate.requirement, certificate.refusal_aliases),
                    ),
                )
                if decision.denied:
                    raise PermissionDeniedError(
                        decision.denied,
                        writable_roots_only=decision.writable_roots_only,
                        refusal=decision.refusal,
                    )
                if decision.missing:
                    raise PermissionUnavailableError(
                        decision.missing,
                        reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                    )

            async def authorize(
                requirements: tuple[PermissionRequirement, ...],
                _ownership: tuple[PermissionRequirement, ...],
                disclosure: PermissionDisclosureContext,
            ) -> None:
                require_acquisition()
                # The actual persisted acquisition is positive proof for its
                # existing account and bindings. The same current resolver
                # still applies every NONE; expired positive grants need no ASK.
                decision = resolve_context_permissions(
                    lineage,
                    requirements,
                    goal_epoch=lineage.nodes[-1].permission_goal_epoch,
                    ownership=requirements,
                )
                if decision.denied:
                    raise PermissionDeniedError(
                        decision.denied,
                        disclosure=disclosure,
                        writable_roots_only=decision.writable_roots_only,
                        refusal=decision.refusal,
                    )
                if decision.missing:
                    raise PermissionError(
                        "Retained Email acquisition does not cover this effect"
                    )

            resolver = await materialize_current_secrets(
                connection.credential_selection,
                context_id=context_id,
                current_configuration=lambda: configurations.resolve_lineage(lineage),
                binding_configuration=binding_configuration,
                instance_state=lambda: self.runtime.state,
                inheritance_units=units,
                authorize=authorize,
                backend=backend,
            )
            return MaterializedEmailTransport(
                selection,
                resolver,
                certificate.selection if certificate is not None else None,
                certificate.capture() if certificate is not None else None,
            )

    def connections(
        self, *, name: str | None = None, owner: IMProfileOwner | None = None
    ) -> tuple[EmailConnection, ...]:
        return tuple(
            item
            for item in self.runtime.state.gateways.email_connections
            if (name is None or item.name == name)
            and (owner is None or item.owner == owner)
        )

    def bindings(
        self, *, connection_id: EmailConnectionId | None = None
    ) -> tuple[EmailBinding, ...]:
        return tuple(
            item
            for item in self.runtime.state.gateways.email_bindings
            if connection_id is None or item.connection_id == connection_id
        )

    async def register(
        self, connection: EmailConnection, *, operation_id: OperationId
    ) -> None:
        existing = self.runtime.state.gateways.email_connection(
            connection.connection_id
        )
        if existing == connection:
            return
        if existing is not None:
            raise ValueError(
                "EmailConnectionUseCases.register: identity conflicts; "
                f"connection_id={connection.connection_id!r}"
            )
        command_id = CommandId(
            f"email-connection:{connection.connection_id}:{operation_id}:register"
        )
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=REGISTER_EMAIL_CONNECTION,
                data=RegisterEmailConnection(
                    connection=connection,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )

    async def remove(
        self, connection_id: EmailConnectionId, *, operation_id: OperationId
    ) -> None:
        if self.runtime.state.gateways.email_connection(connection_id) is None:
            return
        command_id = CommandId(
            f"email-connection:{connection_id}:{operation_id}:remove"
        )
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=REMOVE_EMAIL_CONNECTION,
                data=RemoveEmailConnection(
                    connection_id=connection_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )

    async def set_binding(
        self, binding: EmailBinding, *, operation_id: OperationId
    ) -> None:
        existing = self.runtime.state.gateways.email_binding(binding.binding_id)
        if existing == binding:
            return
        if existing is not None:
            raise ValueError(
                "EmailConnectionUseCases.set_binding: binding identity conflicts; "
                f"binding_id={binding.binding_id!r}"
            )
        command_id = CommandId(f"email-binding:{binding.binding_id}:{operation_id}:set")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=SET_EMAIL_BINDING,
                data=SetEmailBinding(
                    binding=binding,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )

    async def remove_binding(
        self, binding_id: EmailBindingId, *, operation_id: OperationId
    ) -> None:
        if self.runtime.state.gateways.email_binding(binding_id) is None:
            return
        command_id = CommandId(f"email-binding:{binding_id}:{operation_id}:remove")
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=REMOVE_EMAIL_BINDING,
                data=RemoveEmailBinding(
                    binding_id=binding_id,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )


__all__ = ["EmailConnectionUseCases"]
