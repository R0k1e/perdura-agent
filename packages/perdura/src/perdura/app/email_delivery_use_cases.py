"""Current authority and credential lifetimes for committed email attempts."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass

from perdura.abi.plugin.email import (
    EmailDeliveryRoute,
    EmailOutboundMessage,
    MaterializedEmailTransport,
    PreparedEmailTransport,
)
from perdura.abi.plugin.email_credentials import prepare_email_credentials
from perdura.abi.plugin.endpoint import email_endpoint_id, parse_endpoint_id
from perdura.abi.plugin.messaging_identity import EmailServiceIdentity
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionDeniedError,
    PermissionDisclosureContext,
    PermissionLevel,
    PermissionRequirement,
    PermissionUnavailableError,
    PermissionUnavailableReason,
)
from perdura.abi.plugin.secret_materialization import SecretMaterializationRequest
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.email_certificates import EmailCertificateSourcePort
from perdura.app.gateway_session_use_cases import BackendGatewayCommandAccess
from perdura.app.provider_request import SendAttempt
from perdura.app.secret_materialization import (
    authorize_current_secrets,
    materialize_current_secrets,
    select_messaging_binding_configuration,
    select_messaging_profile,
    select_messaging_secret_bindings,
)
from perdura.app.secret_operations import SecretOperationPort
from perdura.app.secret_reads import read_secrets
from perdura.kernel.communication.messages import EmailDeliveryTarget
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ResolvedContext


@dataclass(frozen=True)
class EmailDeliveryUseCases:
    runtime: BackendGatewayCommandAccess
    configurations: ContextRuntimeQueries
    backend: SecretOperationPort
    certificates: EmailCertificateSourcePort | None = None

    async def materialize(
        self,
        *,
        route: EmailDeliveryRoute,
        account: MessagingAccountPermissionObject,
        credential_selection: SecretMaterializationRequest,
        message: EmailOutboundMessage,
        native_delivery: SendAttempt | None = None,
    ) -> MaterializedEmailTransport:
        async def attempt() -> MaterializedEmailTransport:
            async with self._admission(
                native_delivery=native_delivery,
                route=route,
                account=account,
                credential_selection=credential_selection,
                message=message,
            ) as (_selection, resolve):
                return await resolve()

        return await read_secrets(nullcontext, attempt)

    async def authorize(
        self,
        *,
        route: EmailDeliveryRoute,
        account: MessagingAccountPermissionObject,
        credential_selection: SecretMaterializationRequest,
        message: EmailOutboundMessage,
        native_delivery: SendAttempt | None = None,
    ) -> None:
        async with self._admission(
            native_delivery=native_delivery,
            route=route,
            account=account,
            credential_selection=credential_selection,
            message=message,
        ):
            return None

    @asynccontextmanager
    async def _admission(
        self,
        *,
        route: EmailDeliveryRoute,
        account: MessagingAccountPermissionObject,
        credential_selection: SecretMaterializationRequest,
        message: EmailOutboundMessage,
        native_delivery: SendAttempt | None = None,
    ) -> AsyncIterator[
        tuple[
            PreparedEmailTransport, Callable[[], Awaitable[MaterializedEmailTransport]]
        ]
    ]:
        if (
            credential_selection.account != account
            or credential_selection.service is not None
        ):
            raise PermissionError(
                "Committed Email credentials differ from the frozen account"
            )
        if account.owner != route.owner or account.profile_name != route.name:
            raise PermissionError(
                "Committed Email route differs from its frozen account"
            )
        configurations = self.configurations
        async with AsyncExitStack() as files:
            native_ownership: tuple[PermissionRequirement, ...] = ()
            if native_delivery is None:
                lineage = await files.enter_async_context(
                    configurations.current_lineage(route.execution.context_id)
                )
            else:
                lineage = await files.enter_async_context(
                    configurations.current_delivery(native_delivery)
                )
                target = native_delivery.provider_target
                if (
                    native_delivery.context_id != route.execution.context_id
                    or not isinstance(target, EmailDeliveryTarget)
                    or target.account != account
                    or target.credential_selection != credential_selection
                    or target.route != route
                    or target.subject != message.subject
                    or target.to_endpoint_ids
                    != tuple(email_endpoint_id(item.address) for item in message.to)
                    or target.cc_endpoint_ids
                    != tuple(email_endpoint_id(item.address) for item in message.cc)
                    or target.bcc_endpoint_ids
                    != tuple(email_endpoint_id(item.address) for item in message.bcc)
                    or target.reply_to_endpoint_ids
                    != tuple(
                        email_endpoint_id(item.address) for item in message.reply_to
                    )
                    or target.html != message.html
                    or target.in_reply_to != message.in_reply_to
                    or target.references != message.references
                ):
                    raise PermissionError(
                        "Email attempt differs from its canonical queued effect"
                    )
                counterparts = []
                for endpoint in (
                    *target.to_endpoint_ids,
                    *target.cc_endpoint_ids,
                    *target.bcc_endpoint_ids,
                ):
                    parsed = parse_endpoint_id(endpoint)
                    if parsed is None or parsed.mailbox_address is None:
                        raise PermissionError(
                            "Canonical email effect has no exact mailbox"
                        )
                    counterparts.append(
                        PermissionRequirement(
                            object=MessagingCounterpartPermissionObject(
                                instance_id=target.account.instance_id,
                                account=target.account,
                                counterpart_kind=MessagingCounterpartKind.EMAIL,
                                counterpart_id=parsed.mailbox_address,
                            ),
                            level=PermissionLevel.READ_WRITE,
                        )
                    )
                native_ownership = (
                    PermissionRequirement(
                        object=target.account, level=PermissionLevel.READ_WRITE
                    ),
                    *counterparts,
                )
            configuration = await configurations.prepared_lineage(lineage)
            units = configurations.runtime_for(
                configuration
            ).registry.plugin_config_inheritance_units("email")
            profile, _digest = select_messaging_profile(
                account, configuration=configuration, inheritance_units=units
            )

            def binding_configuration(
                current: ResolvedContext,
            ) -> ResolvedContext | None:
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
                email_address=account.account_identity,
                service=EmailServiceIdentity.model_validate_json(
                    account.service_identity
                ),
                ca_cert_path=str(profile.fields.get("ca_cert_path") or ""),
                credentials=prepare_email_credentials(
                    {**profile.fields, **profile.secret_refs}, bindings
                ),
            )
            if not selection.credentials.fully_referenced:
                raise PermissionError(
                    "Committed Email credentials require exact bound references"
                )
            if selection.secret_selection != credential_selection:
                raise PermissionError("Committed Email credential lifetime changed")
            certificate = None
            if selection.ca_cert_path:
                if self.certificates is None:
                    raise RuntimeError("Email CA capture authority is unavailable")
                certificate = await files.enter_async_context(
                    self.certificates.prepare(route.execution, selection.ca_cert_path)
                )
            if route.certificate_selection != (
                certificate.selection if certificate is not None else None
            ):
                raise PermissionError("Committed Email CA source changed")
            requirements = tuple(
                dict.fromkeys(
                    (
                        PermissionRequirement(
                            object=account, level=PermissionLevel.READ_WRITE
                        ),
                        *(
                            (certificate.requirement,)
                            if certificate is not None
                            else ()
                        ),
                        *(
                            PermissionRequirement(
                                object=MessagingCounterpartPermissionObject(
                                    instance_id=account.instance_id,
                                    account=account,
                                    counterpart_kind=MessagingCounterpartKind.EMAIL,
                                    counterpart_id=address.address,
                                ),
                                level=PermissionLevel.READ_WRITE,
                            )
                            for address in (*message.to, *message.cc, *message.bcc)
                        ),
                    )
                )
            )

            def require_current(
                requested: tuple[PermissionRequirement, ...],
                disclosure: PermissionDisclosureContext | None = None,
                *,
                ownership: tuple[PermissionRequirement, ...] = (),
            ) -> None:
                complete = tuple(dict.fromkeys((*requirements, *requested)))
                decision = resolve_context_permissions(
                    lineage,
                    complete,
                    goal_epoch=lineage.nodes[-1].permission_goal_epoch,
                    ownership=(*native_ownership, *ownership),
                    refusal_aliases=(
                        ((certificate.requirement, certificate.refusal_aliases),)
                        if certificate is not None
                        else ()
                    ),
                )
                if decision.denied:
                    if disclosure is None:
                        raise PermissionDeniedError(
                            decision.denied,
                            writable_roots_only=decision.writable_roots_only,
                            refusal=decision.refusal,
                        )
                    raise PermissionDeniedError(
                        decision.denied,
                        disclosure=disclosure,
                        writable_roots_only=decision.writable_roots_only,
                        refusal=decision.refusal,
                    )
                if decision.missing:
                    if disclosure is None:
                        raise PermissionUnavailableError(
                            decision.missing,
                            reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                        )
                    raise PermissionUnavailableError(
                        decision.missing,
                        reason=PermissionUnavailableReason.SOURCE_NOT_LIVE,
                        disclosure=disclosure,
                    )

            require_current(())

            async def authorize(
                requested: tuple[PermissionRequirement, ...],
                ownership: tuple[PermissionRequirement, ...],
                disclosure: PermissionDisclosureContext,
            ) -> None:
                require_current(requested, disclosure, ownership=ownership)

            # Recipient and File admission precede even metadata-only credential
            # admission. Only the shared selector's proven Secret defaults apply.
            await authorize_current_secrets(
                credential_selection,
                context_id=route.execution.context_id,
                current_configuration=lambda: configurations.resolve_lineage(lineage),
                binding_configuration=binding_configuration,
                instance_state=lambda: self.runtime.state,
                inheritance_units=units,
                authorize=authorize,
            )

            async def resolve() -> MaterializedEmailTransport:
                resolver = await materialize_current_secrets(
                    credential_selection,
                    context_id=route.execution.context_id,
                    current_configuration=lambda: configurations.resolve_lineage(
                        lineage
                    ),
                    binding_configuration=binding_configuration,
                    instance_state=lambda: self.runtime.state,
                    inheritance_units=units,
                    authorize=authorize,
                    backend=self.backend,
                )
                require_current(())
                return MaterializedEmailTransport(
                    selection,
                    resolver,
                    certificate.selection if certificate is not None else None,
                    certificate.capture() if certificate is not None else None,
                )

            yield selection, resolve
