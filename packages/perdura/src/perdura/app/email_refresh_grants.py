"""Update the exact owner-scoped secret selected by a Microsoft mailbox."""

from dataclasses import dataclass
from uuid import uuid4

from anyio.to_thread import run_sync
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
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_secret_writes import (
    ContextConfigurations,
    ContextSecretWriter,
    ContextSnapshots,
)
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.app.settings_use_cases import InstanceSettingsRuntime, SettingsUseCases
from perdura.kernel.context.authorization import require_not_forbidden
from perdura.kernel.context.now import ContextNow
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    SecretRevision,
)
from pydantic import ValidationError


@dataclass(frozen=True)
class EmailRefreshGrants:
    coordinator: ContextAdmissionCoordinator
    instance: InstanceSettingsRuntime
    contexts: ContextSnapshots
    writer: ContextSecretWriter
    settings: SettingsUseCases
    backend: SecretOperationPort
    configurations: ContextConfigurations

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

        async def current() -> tuple[ContextNow | None, str]:
            state = (
                None
                if sign_in_binding.owner.scope is OwnerScopeKind.INSTANCE
                else await self.contexts.now(ContextId(sign_in_binding.owner.owner_id))
            )
            revision = self._sign_in_revision(account, state, credentials)
            if await run_sync(self._value, sign_in_binding, state, revision) != sign_in:
                raise MicrosoftSignInRequired()
            return state, await run_sync(self._value, refresh_binding, state)

        async def load() -> str:
            async with self.coordinator.hold():
                state, refresh = await current()
                if state is not None:
                    async with self.configurations.current_lineage(
                        state.record.context_id
                    ) as lineage:
                        require_not_forbidden(
                            lineage,
                            secret_binding_object(LOCAL_INSTANCE_ID, sign_in_binding),
                            secret_binding_object(LOCAL_INSTANCE_ID, refresh_binding),
                        )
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
                    await self.writer.change_held(
                        state,
                        name=binding.name,
                        binding_identity=binding.binding_identity,
                        value=replacement,
                        command_id=CommandId(str(key)),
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
        state: ContextNow | None,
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
        state: ContextNow | None,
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
