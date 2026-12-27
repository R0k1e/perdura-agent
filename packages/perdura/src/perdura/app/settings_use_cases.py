"""Message-native application owner for scoped settings and secret bindings."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Protocol

from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.app.always_allow_settings import (
    change_always_allow,
    complete_always_allow,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.config.derive import (
    instance_model_settings,
    project_model_settings_view,
)
from perdura.app.config.owner_scoped_secrets import (
    build_instance_secret_field_state,
)
from perdura.app.config.scoped_settings import (
    ScopedSettingsPatch,
)
from perdura.app.config.scoped_settings_document import (
    SettingsConfig,
    build_instance_settings_document,
    require_patch_scope_support,
)
from perdura.app.config.sections.models import model_api_key_env_name
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
from perdura.app.secret_writes import SecretValues, write_secrets
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelSettingsView,
)
from perdura.contracts.config.sections.secrets import SecretLocatorView
from perdura.contracts.dashboard.scopes import (
    ConfigValueSource,
    DashboardScopedSettingsDocumentView,
)
from perdura.contracts.dashboard.settings import ProviderOptionsCatalogView
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    REMOVE_INSTANCE_SECRET_BINDING_NAME,
    SET_INSTANCE_SECRET_BINDING_NAME,
    ChangeInstanceSettings,
    InstanceModelSettings,
    InstanceSettingField,
    InstanceSettingsPatch,
    RemoveInstanceSecretBinding,
    SetInstanceSecretBinding,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_intent_digest,
    derive_message_id,
    derive_secret_binding_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    OccurredAt,
    SecretName,
)
from pydantic import BaseModel
from returns.result import Result


class InstanceSettingsRuntime(Protocol):
    @property
    def state(self) -> InstanceRows: ...

    def command_time(self) -> OccurredAt: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...


class SettingsUseCases:
    """Commit opaque scoped secret bindings after idempotent backend operations."""

    def __init__(self, backend: SecretOperationPort, config: SettingsConfig) -> None:
        self._backend = backend
        self._config = config

    async def write_context_secrets[T](
        self,
        hold: Callable[[], AbstractAsyncContextManager[None]],
        attempt: Callable[[SecretValues], Awaitable[T]],
    ) -> T:
        """Commit a Context command that binds values; see ``write_secrets``."""

        return await write_secrets(self._backend, hold, attempt)

    async def dashboard_options(
        self, context: BoundaryCallContext
    ) -> Result[ProviderOptionsCatalogView, BoundaryError]:
        del context

        async def operation() -> ProviderOptionsCatalogView:
            return self.options(self._config)

        return await boundary_result(operation)

    async def dashboard_read_instance(
        self,
        context: BoundaryCallContext,
        runtime: InstanceSettingsRuntime,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]:
        del context

        async def operation() -> DashboardScopedSettingsDocumentView:
            return self.read_instance(runtime, self._config)

        return await boundary_result(operation)

    async def dashboard_patch_instance(
        self,
        context: MutationCallContext,
        runtime: InstanceSettingsRuntime,
        patch: ScopedSettingsPatch,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]:
        return await boundary_result(
            lambda: self.patch_instance_and_read(
                runtime,
                self._config,
                patch,
                context.idempotency_key,
            )
        )

    async def dashboard_write_instance_secret(
        self,
        context: MutationCallContext,
        runtime: InstanceSettingsRuntime,
        name: str,
        value: str,
    ) -> Result[SecretLocatorView, BoundaryError]:
        return await boundary_result(
            lambda: self.write_instance_secret(
                runtime, name, value, context.idempotency_key
            )
        )

    async def dashboard_remove_instance_secret(
        self, context: MutationCallContext, runtime: InstanceSettingsRuntime, name: str
    ) -> Result[None, BoundaryError]:
        async def operation() -> None:
            await self.remove_instance_secret(runtime, name, context.idempotency_key)

        return await boundary_result(operation)

    def options(self, config: SettingsConfig) -> ProviderOptionsCatalogView:
        return config.provider_options_catalog()

    def read_instance(
        self,
        runtime: InstanceSettingsRuntime,
        config: SettingsConfig,
    ) -> DashboardScopedSettingsDocumentView:
        return build_instance_settings_document(
            config_service=config,
            instance_settings=runtime.state.settings,
            secret_field_state=build_instance_secret_field_state(
                {
                    str(binding.name): self._require_instance_secret(
                        runtime, str(binding.name)
                    )
                    for binding in runtime.state.settings.secret_bindings
                }
            ),
        )

    async def patch_instance_and_read(
        self,
        runtime: InstanceSettingsRuntime,
        config: SettingsConfig,
        patch: ScopedSettingsPatch,
        idempotency_key: IdempotencyKey,
    ) -> DashboardScopedSettingsDocumentView:
        require_patch_scope_support(scope=OwnerScopeKind.INSTANCE, patch=patch)
        await self.patch_instance(runtime, patch, idempotency_key)
        return self.read_instance(runtime, config)

    async def patch_instance(
        self,
        runtime: InstanceSettingsRuntime,
        patch: ScopedSettingsPatch,
        idempotency_key: IdempotencyKey,
    ) -> None:
        require_patch_scope_support(scope=OwnerScopeKind.INSTANCE, patch=patch)
        if patch.revoke_always_allow:
            await change_always_allow(
                runtime, idempotency_key, remove=patch.revoke_always_allow
            )
        stated = patch.stated()
        allowed = stated.get("always_allow")
        if isinstance(allowed, tuple):
            stated["always_allow"] = complete_always_allow(
                tuple(
                    entry for entry in allowed if isinstance(entry, AlwaysAllowEntry)
                ),
                runtime.state.settings.always_allow,
            )
        entries = stated.get("models")
        if isinstance(entries, tuple):
            stated["models"] = await self._bind_model_secrets(
                runtime,
                tuple(entry for entry in entries if isinstance(entry, ModelEntryPatch)),
                idempotency_key,
            )
        instance_patch = _instance_patch(stated)
        if instance_patch is None:
            return
        command_id = derive_ingress_command_id(
            idempotency_key,
            CHANGE_INSTANCE_SETTINGS_NAME,
        )
        await runtime.submit_instance(
            Command(
                command_id=command_id,
                name=CHANGE_INSTANCE_SETTINGS_NAME,
                data=ChangeInstanceSettings(
                    patch=instance_patch,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=runtime.command_time(),
                    caused_by=None,
                ),
            )
        )

    def read_instance_models(
        self,
        runtime: InstanceSettingsRuntime,
    ) -> ModelSettingsView:
        return project_model_settings_view(runtime.state.settings)

    def read_instance_secret_values(
        self,
        runtime: InstanceSettingsRuntime,
    ) -> dict[str, str]:
        return {
            str(binding.name): self._require_instance_secret(
                runtime,
                str(binding.name),
            )
            for binding in runtime.state.settings.secret_bindings
        }

    def resolve_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        name: str | None,
    ) -> str | None:
        if name is None or name.strip() == "":
            return None
        binding = next(
            (
                item
                for item in runtime.state.settings.secret_bindings
                if str(item.name) == name
            ),
            None,
        )
        if binding is None:
            return None
        return self._require_instance_secret(runtime, name)

    def _require_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        name: str,
    ) -> str:
        binding = next(
            item
            for item in runtime.state.settings.secret_bindings
            if str(item.name) == name
        )
        value = self._backend.resolve(
            _instance_binding(name),
            binding.revision,
        )
        if value is None:
            raise RuntimeError(
                "SettingsUseCases._require_instance_secret: committed binding "
                f"does not resolve; name={name!r} revision={binding.revision!r}"
            )
        return value

    async def _bind_model_secrets(
        self,
        runtime: InstanceSettingsRuntime,
        entries: tuple[ModelEntryPatch, ...],
        idempotency_key: IdempotencyKey,
    ) -> tuple[InstanceModelSettings, ...]:
        current_refs = {
            model.model_id: None
            if model.api_key_ref is None
            else str(model.api_key_ref)
            for model in runtime.state.settings.models
        }
        bound: list[InstanceModelSettings] = []
        for model in entries:
            secret_ref = _requested_model_secret_ref(model, current_refs)
            if model.api_key is not None and model.api_key.strip() != "":
                secret_ref = model_api_key_env_name(model.model_id)
                operation_key = IdempotencyKey(
                    derive_intent_digest(
                        "global-model-secret",
                        str(idempotency_key),
                        model.model_id,
                    )
                )
                await self._write_instance_secret(
                    runtime, secret_ref, model.api_key, operation_key
                )
            bound.append(instance_model_settings(model, api_key_ref=secret_ref))
        return tuple(bound)

    async def change_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        values: SecretValues,
        name: str,
        plaintext: str | None,
        idempotency_key: IdempotencyKey,
    ) -> None:
        """Bind a value to the Instance, or remove the binding when there is none."""

        command_name = (
            REMOVE_INSTANCE_SECRET_BINDING_NAME
            if plaintext is None
            else SET_INSTANCE_SECRET_BINDING_NAME
        )
        command_id = derive_ingress_command_id(idempotency_key, command_name)
        canonical_name = SecretName(name.strip())
        binding = _instance_binding(name)
        revision = (
            None
            if plaintext is None
            else values.stored(command_id, (binding, plaintext))[0]
        )
        existing = next(
            (
                item
                for item in runtime.state.settings.secret_bindings
                if item.name == canonical_name
            ),
            None,
        )
        if existing is not None:
            values.replaces(binding, existing.revision)
        message_id = derive_message_id(command_id, 0)
        await runtime.submit_instance(
            Command(
                command_id=command_id,
                name=command_name,
                data=RemoveInstanceSecretBinding(
                    name=canonical_name,
                    message_id=message_id,
                    occurred_at=runtime.command_time(),
                    caused_by=None,
                )
                if revision is None
                else SetInstanceSecretBinding(
                    name=canonical_name,
                    secret_revision=revision,
                    binding_identity=derive_secret_binding_id(
                        command_id, canonical_name
                    )
                    if existing is None
                    else existing.binding_identity,
                    message_id=message_id,
                    occurred_at=runtime.command_time(),
                    caused_by=None,
                ),
            )
        )
        values.committed(
            {
                _instance_binding(str(item.name)): item.revision
                for item in runtime.state.settings.secret_bindings
            }
        )

    async def _write_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        name: str,
        plaintext: str | None,
        idempotency_key: IdempotencyKey,
    ) -> None:
        await write_secrets(
            self._backend,
            nullcontext,
            lambda values: self.change_instance_secret(
                runtime, values, name, plaintext, idempotency_key
            ),
        )

    async def write_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        name: str,
        plaintext: str,
        idempotency_key: IdempotencyKey,
    ) -> SecretLocatorView:
        await self._write_instance_secret(runtime, name, plaintext, idempotency_key)
        return SecretLocatorView(
            key=name,
            configured=True,
            source=ConfigValueSource.INSTANCE,
            local_decision=SecretLocalDecision.BIND,
            effective_source=ConfigValueSource.INSTANCE,
        )

    async def remove_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        name: str,
        idempotency_key: IdempotencyKey,
    ) -> None:
        await self._write_instance_secret(runtime, name, None, idempotency_key)


def _instance_binding(name: str) -> SecretBindingKey:
    return SecretBindingKey(
        owner_kind=SecretBindingOwnerKind.INSTANCE, owner_id="local", name=name
    )


__all__ = ["InstanceSettingsRuntime", "SettingsConfig", "SettingsUseCases"]


def _requested_model_secret_ref(
    model: ModelEntryPatch,
    current_refs: dict[str, str | None],
) -> str | None:
    if "api_key_ref" in model.model_fields_set:
        value = model.api_key_ref
        if value is None or value.strip() == "":
            return None
        return value.strip()
    return current_refs.get(model.model_id)


def _instance_patch(stated: Mapping[str, object]) -> InstanceSettingsPatch | None:
    """The Instance change a patch asks for; None gives up ownership of a field."""

    payload: dict[str, object] = {
        name: value.model_dump(mode="python") if isinstance(value, BaseModel) else value
        for name, value in stated.items()
        if value is not None
    }
    released = tuple(
        InstanceSettingField(name)
        for name, value in stated.items()
        if value is None and name in InstanceSettingField
    )
    if released:
        payload["reset_fields"] = released
    return InstanceSettingsPatch.model_validate(payload) if payload else None
