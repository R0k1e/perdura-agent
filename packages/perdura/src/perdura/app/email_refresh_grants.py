"""Update the exact owner-scoped secret selected by a Microsoft mailbox."""

from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from anyio.to_thread import run_sync
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmissionOrigin
from perdura.abi.plugin.email_credentials import (
    MICROSOFT_MAIL_SEND_PERMISSION,
    MICROSOFT_REFRESH_FIELD,
    MICROSOFT_SIGN_IN_FIELD,
    EmailRefreshGrant,
    MicrosoftEmailCredentials,
    MicrosoftSignInRecord,
    MicrosoftSignInRequired,
)
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import MessagingAccountPermissionObject
from perdura.abi.plugin.security import SecretBindingMetadata, SecretLocalDecision
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.kernel.context.security_commands import ChangeContextSecret
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    RuntimeComponentId,
    SecretRevision,
)
from pydantic import ValidationError


class EmailRefreshContextRuntime(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    def new_deadline(self) -> LocalDeadline: ...


class EmailRefreshContextWriter(Protocol):
    async def submit_held(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


@dataclass(frozen=True)
class EmailRefreshGrants:
    coordinator: ContextAdmissionCoordinator
    instance: InstanceSettingsRuntime
    contexts: EmailRefreshContextRuntime
    writer: EmailRefreshContextWriter
    settings: SettingsUseCases
    backend: SecretOperationPort

    def select(
        self,
        account: MessagingAccountPermissionObject,
        credentials: MicrosoftEmailCredentials,
        sign_in: str,
    ) -> EmailRefreshGrant:
        sign_in_binding = credentials.sign_in.binding
        refresh_binding = credentials.refresh.binding
        if (
            sign_in_binding.owner != account.owner
            or refresh_binding.owner != account.owner
        ):
            raise MicrosoftSignInRequired()
        try:
            record = MicrosoftSignInRecord.model_validate_json(sign_in)
        except ValidationError:
            raise MicrosoftSignInRequired(
                missing_permission=MICROSOFT_MAIL_SEND_PERMISSION
            ) from None
        if not record.requested_mail_send:
            raise MicrosoftSignInRequired(
                missing_permission=MICROSOFT_MAIL_SEND_PERMISSION
            )

        async def current() -> tuple[ContextState | None, str]:
            state = (
                None
                if sign_in_binding.owner.scope is OwnerScopeKind.INSTANCE
                else await self.contexts.snapshot(
                    ContextId(sign_in_binding.owner.owner_id)
                )
            )
            revision = self._sign_in_revision(account, state, credentials)
            if await run_sync(self._value, sign_in_binding, state, revision) != sign_in:
                raise MicrosoftSignInRequired()
            return state, await run_sync(self._value, refresh_binding, state)

        async def load() -> str:
            async with self.coordinator.hold():
                _, refresh = await current()
                return refresh

        async def update(previous: str, replacement: str | None) -> None:
            async with self.coordinator.hold():
                state, refresh = await current()
                if refresh != previous:
                    return
                key = IdempotencyKey(f"email-grant:{uuid4().hex}")
                if state is not None:
                    binding = (
                        sign_in_binding if replacement is None else refresh_binding
                    )
                    await self._change_context(
                        state, binding, replacement, CommandId(str(key))
                    )
                elif replacement is None:
                    await self.settings.remove_instance_secret(
                        self.instance, str(sign_in_binding.name), key
                    )
                else:
                    await self.settings.write_instance_secret(
                        self.instance,
                        str(refresh_binding.name),
                        replacement,
                        key,
                    )

        async def invalidate(previous: str) -> None:
            await update(previous, None)

        return EmailRefreshGrant(
            load, update, invalidate, sign_in_name=record.sign_in_name
        )

    def _sign_in_revision(
        self,
        account: MessagingAccountPermissionObject,
        state: ContextState | None,
        credentials: MicrosoftEmailCredentials,
    ) -> SecretRevision:
        configurations = (
            self.instance.state.plugins.configurations
            if state is None
            else state.record.declarations.plugin_configurations
        )
        for configuration in configurations:
            if configuration.name != "email":
                continue
            for admission in configuration.credential_admissions:
                if (
                    admission.account == account
                    and admission.origin
                    is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
                    and admission.authenticated_credential_fields
                    == (MICROSOFT_SIGN_IN_FIELD,)
                    and {
                        entry.field_name: entry.binding
                        for entry in admission.credentials
                    }
                    == {
                        MICROSOFT_SIGN_IN_FIELD: credentials.sign_in.binding,
                        MICROSOFT_REFRESH_FIELD: credentials.refresh.binding,
                    }
                ):
                    for revision in admission.verified_revisions or ():
                        if revision.field_name == MICROSOFT_SIGN_IN_FIELD:
                            return revision.revision
        raise MicrosoftSignInRequired()

    def _value(
        self,
        binding: SecretBindingMetadata,
        state: ContextState | None,
        expected_revision: SecretRevision | None = None,
    ) -> str:
        records = (
            self.instance.state.settings.secret_bindings
            if state is None
            else state.record.declarations.secret_bindings
        )
        revision = next(
            (
                record.revision
                for record in records
                if record.name == binding.name
                and record.binding_identity == binding.binding_identity
            ),
            None,
        )
        if revision is not None and (
            expected_revision is None or revision == expected_revision
        ):
            value = self.backend.resolve(
                SecretBindingKey(
                    owner_kind=SecretBindingOwnerKind(binding.owner.scope.value),
                    owner_id=(
                        str(LOCAL_INSTANCE_ID)
                        if state is None
                        else binding.owner.owner_id
                    ),
                    name=str(binding.name),
                ),
                revision,
            )
            if value:
                return value
        raise MicrosoftSignInRequired()

    async def _change_context(
        self,
        state: ContextState,
        binding: SecretBindingMetadata,
        replacement: str | None,
        command_id: CommandId,
    ) -> None:
        context_id = state.record.context_id
        prepared = (
            ()
            if replacement is None
            else await self.settings.prepare_context_secret_batch(
                context_id=context_id,
                command_id=command_id,
                fields=((str(binding.name), replacement),),
                binding_identities=((binding.name, binding.binding_identity),),
            )
        )
        await self.writer.submit_held(
            context_id,
            Command(
                command_id=command_id,
                name=CommandName("context.change_secret"),
                data=ChangeContextSecret(
                    context_id=context_id,
                    expected_revision=state.record.revision,
                    name=binding.name,
                    decision=SecretLocalDecision.BIND
                    if prepared
                    else SecretLocalDecision.DISABLE,
                    binding=InstanceSecretBinding(
                        name=binding.name,
                        revision=prepared[0].revision,
                        binding_identity=binding.binding_identity,
                    )
                    if prepared
                    else None,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=self.instance.command_time(),
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        component_id=RuntimeComponentId("email"),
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
