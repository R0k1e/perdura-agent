"""Message-native application owner for scoped settings and secret bindings."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from hashlib import sha256
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    MutationCallContext,
    boundary_result,
)
from perdura.app.config.derive import project_model_settings_view
from perdura.app.config.owner_scoped_secrets import (
    build_instance_secret_field_state,
)
from perdura.app.config.ports import ConfigStorage
from perdura.app.config.scoped_settings import (
    ScopedSettingsPatch,
)
from perdura.app.config.scoped_settings_document import (
    build_instance_settings_document,
    build_instance_settings_surfaces,
    require_patch_scope_support,
)
from perdura.app.config.sections.models import model_api_key_env_name
from perdura.app.secret_operations import (
    SecretBindingKey,
    SecretBindingOwnerKind,
    SecretOperationPort,
)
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
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    REMOVE_INSTANCE_SECRET_BINDING_NAME,
    SET_INSTANCE_SECRET_BINDING_NAME,
    ChangeInstanceSettings,
    InstanceModelSettings,
    InstanceRetrySettings,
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
    CommandId,
    ContextId,
    OccurredAt,
    SecretBindingId,
    SecretName,
    SecretRevision,
)
from pydantic import BaseModel, ConfigDict, Field
from returns.result import Result


class PreparedSecretBinding(BaseModel):
    """Volatile opaque evidence for one prepared backend revision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    command_id: CommandId
    name: str
    revision: SecretRevision
    binding_identity: SecretBindingId = Field(min_length=1)


async def remember_always_allow(
    runtime: InstanceSettingsRuntime,
    entries: tuple[AlwaysAllowEntry, ...],
    *,
    seed: str,
) -> None:
    """Store an idempotent union of Always allow entries on the instance."""

    if not entries:
        return
    current = tuple(runtime.state.settings.always_allow)
    merged = tuple(dict.fromkeys((*current, *entries)))
    if merged == current:
        return
    key = IdempotencyKey(sha256(f"always-allow:{seed}".encode()).hexdigest())
    command_id = derive_ingress_command_id(key, CHANGE_INSTANCE_SETTINGS_NAME)
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=CHANGE_INSTANCE_SETTINGS_NAME,
            data=ChangeInstanceSettings(
                patch=InstanceSettingsPatch(always_allow=merged),
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
                caused_by=None,
            ),
        )
    )


class InstanceSettingsRuntime(Protocol):
    @property
    def state(self) -> InstanceState: ...

    def command_time(self) -> OccurredAt: ...

    async def submit_instance(self, command: Command) -> AppendReceipt: ...


class SettingsConfig(Protocol):
    @property
    def storage(self) -> ConfigStorage: ...

    def provider_options_catalog(self) -> ProviderOptionsCatalogView: ...


class SettingsApplicationService(Protocol):
    async def dashboard_options(
        self, context: BoundaryCallContext
    ) -> Result[ProviderOptionsCatalogView, BoundaryError]: ...
    async def dashboard_read_instance(
        self,
        context: BoundaryCallContext,
        runtime: InstanceSettingsRuntime,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]: ...
    async def dashboard_patch_instance(
        self,
        context: MutationCallContext,
        runtime: InstanceSettingsRuntime,
        patch: ScopedSettingsPatch,
    ) -> Result[DashboardScopedSettingsDocumentView, BoundaryError]: ...
    async def dashboard_write_instance_secret(
        self,
        context: MutationCallContext,
        runtime: InstanceSettingsRuntime,
        name: str,
        value: str,
    ) -> Result[SecretLocatorView, BoundaryError]: ...
    async def dashboard_remove_instance_secret(
        self, context: MutationCallContext, runtime: InstanceSettingsRuntime, name: str
    ) -> Result[None, BoundaryError]: ...


async def _await_secret_backend[T](
    operation: Callable[..., T], *arguments: object
) -> T:
    """Run one secret-backend call so a cancelled syscall can stop waiting.

    The default to_thread wait ignores cancellation until the worker finishes,
    so a hung backend would outlive SETTLE and hold the Step until its compute
    deadline.
    """

    return await to_thread.run_sync(operation, *arguments, abandon_on_cancel=True)


class SettingsUseCases:
    """Commit opaque scoped secret bindings after idempotent backend operations."""

    def __init__(self, backend: SecretOperationPort, config: SettingsConfig) -> None:
        self._backend = backend
        self._config = config

    async def prepare_context_secret_batch(
        self,
        *,
        context_id: ContextId,
        command_id: CommandId,
        fields: tuple[tuple[str, str], ...],
        binding_identities: tuple[tuple[SecretName, SecretBindingId], ...],
    ) -> tuple[PreparedSecretBinding, ...]:
        """Prepare bytes after the caller's Context admission, before its commit."""
        return await self._prepare_secret_batch(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=str(context_id),
            command_id=command_id,
            fields=fields,
            binding_identities=binding_identities,
        )

    async def prepare_generated_context_secret(
        self,
        *,
        context_id: ContextId,
        command_id: CommandId,
        name: str,
        binding_identity: SecretBindingId,
    ) -> tuple[PreparedSecretBinding, ...]:
        """Prepare an automatically generated credential without exporting plaintext."""
        if not name or name != name.strip() or not str(binding_identity).strip():
            raise ValueError(
                "Generated secret requires a canonical name and actual binding identity"
            )
        binding = SecretBindingKey(
            owner_kind=SecretBindingOwnerKind.CONTEXT,
            owner_id=str(context_id),
            name=name,
        )
        receipt = await to_thread.run_sync(
            self._backend.set_generated, command_id, binding
        )
        if receipt.binding != binding or receipt.revision is None:
            raise RuntimeError(
                "Generated Context credential requires its exact opaque binding"
            )
        return (
            PreparedSecretBinding(
                command_id=command_id,
                name=name,
                revision=receipt.revision,
                binding_identity=binding_identity,
            ),
        )

    async def finalize_secret_batch(
        self,
        prepared: tuple[PreparedSecretBinding, ...],
    ) -> None:
        """Finalize prepared revisions after the owning Actor receipt exists."""

        for item in prepared:
            await _await_secret_backend(self._backend.mark_committed, item.command_id)

    async def _prepare_secret_batch(
        self,
        *,
        owner_kind: SecretBindingOwnerKind,
        owner_id: str,
        command_id: CommandId,
        fields: tuple[tuple[str, str], ...],
        binding_identities: tuple[tuple[SecretName, SecretBindingId], ...],
    ) -> tuple[PreparedSecretBinding, ...]:
        if not fields:
            raise ValueError(
                "SettingsUseCases._prepare_secret_batch: at least one field is required; "
                f"owner_kind={owner_kind.value!r} owner_id={owner_id!r}"
            )
        requested_names = tuple(name for name, _value in fields)
        identities = dict(binding_identities)
        if (
            len(identities) != len(binding_identities)
            or len(set(requested_names)) != len(requested_names)
            or set(identities) != set(requested_names)
        ):
            raise ValueError(
                "Prepared secret bindings require one exact identity for every field"
            )
        if any(not name or name != name.strip() for name in requested_names) or any(
            not str(identity).strip() for identity in identities.values()
        ):
            raise ValueError(
                "Prepared secret bindings require canonical names and non-empty identities"
            )
        requests = tuple(
            (
                SecretBindingKey(
                    owner_kind=owner_kind,
                    owner_id=owner_id,
                    name=name,
                ),
                plaintext,
            )
            for name, plaintext in fields
        )
        receipts = await _await_secret_backend(
            self._backend.set_batch,
            command_id,
            requests,
        )
        if len(receipts) != len(fields):
            raise RuntimeError(
                "SettingsUseCases._prepare_secret_batch: backend returned an incomplete batch; "
                f"owner_kind={owner_kind.value!r} owner_id={owner_id!r} "
                f"expected={len(fields)!r} actual={len(receipts)!r}"
            )
        prepared: list[PreparedSecretBinding] = []
        for (name, _plaintext), receipt in zip(fields, receipts, strict=True):
            revision = receipt.revision
            if revision is None:
                raise RuntimeError(
                    "SettingsUseCases._prepare_secret_batch: backend returned no revision; "
                    f"owner_kind={owner_kind.value!r} owner_id={owner_id!r} name={name!r}"
                )
            prepared.append(
                PreparedSecretBinding(
                    command_id=command_id,
                    name=name,
                    revision=revision,
                    binding_identity=identities[SecretName(name)],
                )
            )
        return tuple(prepared)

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
            surfaces=build_instance_settings_surfaces(),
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
        normalized_patch = await self._bind_model_secrets(
            runtime,
            patch,
            idempotency_key,
        )
        instance_patch = _instance_patch(normalized_patch)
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
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.INSTANCE,
                owner_id="local",
                name=name,
            ),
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
        patch: ScopedSettingsPatch,
        idempotency_key: IdempotencyKey,
    ) -> ScopedSettingsPatch:
        models_patch = patch.models
        if models_patch is None or models_patch.models is None:
            return patch
        current_refs = {
            model.model_id: None
            if model.api_key_ref is None
            else str(model.api_key_ref)
            for model in runtime.state.settings.models
        }
        normalized_models: list[ModelEntryPatch] = []
        for model in models_patch.models:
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
                await self._set_instance_secret(
                    runtime,
                    name=secret_ref,
                    plaintext=model.api_key,
                    idempotency_key=operation_key,
                )
            normalized_models.append(
                model.model_copy(update={"api_key": None, "api_key_ref": secret_ref})
            )
        return patch.model_copy(
            update={
                "models": models_patch.model_copy(
                    update={"models": tuple(normalized_models)}
                )
            }
        )

    async def _set_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        *,
        name: str,
        plaintext: str,
        idempotency_key: IdempotencyKey,
    ) -> None:
        command_id = derive_ingress_command_id(
            idempotency_key,
            SET_INSTANCE_SECRET_BINDING_NAME,
        )
        canonical_name = SecretName(name.strip())
        existing = next(
            (
                item
                for item in runtime.state.settings.secret_bindings
                if item.name == canonical_name
            ),
            None,
        )
        binding_identity = (
            existing.binding_identity
            if existing is not None
            else derive_secret_binding_id(command_id, canonical_name)
        )
        receipt = await _await_secret_backend(
            self._backend.set,
            command_id,
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.INSTANCE,
                owner_id="local",
                name=name,
            ),
            plaintext,
        )
        if receipt.revision is None:
            raise RuntimeError(
                "SettingsUseCases._set_instance_secret: backend returned no "
                f"revision; name={name!r}"
            )
        await runtime.submit_instance(
            Command(
                command_id=command_id,
                name=SET_INSTANCE_SECRET_BINDING_NAME,
                data=SetInstanceSecretBinding(
                    name=canonical_name,
                    secret_revision=receipt.revision,
                    binding_identity=binding_identity,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=runtime.command_time(),
                    caused_by=None,
                ),
            )
        )
        await to_thread.run_sync(self._backend.mark_committed, command_id)

    async def write_instance_secret(
        self,
        runtime: InstanceSettingsRuntime,
        name: str,
        plaintext: str,
        idempotency_key: IdempotencyKey,
    ) -> SecretLocatorView:
        await self._set_instance_secret(
            runtime,
            name=name,
            plaintext=plaintext,
            idempotency_key=idempotency_key,
        )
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
        command_id = derive_ingress_command_id(
            idempotency_key,
            REMOVE_INSTANCE_SECRET_BINDING_NAME,
        )
        await to_thread.run_sync(
            self._backend.remove,
            command_id,
            SecretBindingKey(
                owner_kind=SecretBindingOwnerKind.INSTANCE,
                owner_id="local",
                name=name,
            ),
        )
        await runtime.submit_instance(
            Command(
                command_id=command_id,
                name=REMOVE_INSTANCE_SECRET_BINDING_NAME,
                data=RemoveInstanceSecretBinding(
                    name=SecretName(name),
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=runtime.command_time(),
                    caused_by=None,
                ),
            )
        )
        await to_thread.run_sync(self._backend.mark_committed, command_id)


__all__ = ["InstanceSettingsRuntime", "SettingsUseCases"]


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


_PROFILE_SETTING_FIELDS: Mapping[str, InstanceSettingField] = {
    "user_timezone": InstanceSettingField.USER_TIMEZONE,
}

_EXECUTION_SCALAR_SETTING_FIELDS: Mapping[str, InstanceSettingField] = {
    "temperature": InstanceSettingField.TEMPERATURE,
    "seed": InstanceSettingField.SEED,
    "context_budget_measured_factor": InstanceSettingField.CONTEXT_BUDGET_MEASURED_FACTOR,
    "context_budget_estimated_factor": (
        InstanceSettingField.CONTEXT_BUDGET_ESTIMATED_FACTOR
    ),
    "code_context_keep_steps": InstanceSettingField.CODE_CONTEXT_KEEP_STEPS,
    "observation_window": InstanceSettingField.OBSERVATION_WINDOW,
    "observation_window_ceiling": InstanceSettingField.OBSERVATION_WINDOW_CEILING,
    "sandbox": InstanceSettingField.SANDBOX,
    "approval": InstanceSettingField.APPROVAL,
    "network": InstanceSettingField.NETWORK,
    "subagents_enabled": InstanceSettingField.SUBAGENTS_ENABLED,
}

_NOTIFICATION_SETTING_FIELDS: Mapping[str, InstanceSettingField] = {
    "interaction_popup_enabled": InstanceSettingField.INTERACTION_POPUP_ENABLED,
    "interaction_sound_enabled": InstanceSettingField.INTERACTION_SOUND_ENABLED,
}


class _DeclaredInstanceSettings:
    """What one scoped patch asks the Instance to change.

    A scoped patch distinguishes three states per field, and all three have to
    survive the crossing: absent from `model_fields_set` asks for nothing,
    a value sets the field, and a declared `None` gives up ownership of it —
    the only way a scope stops owning a value it once set.
    """

    def __init__(self) -> None:
        self._values: dict[str, object] = {}
        self._reset_fields: list[InstanceSettingField] = []

    def declare(
        self,
        name: str,
        setting_field: InstanceSettingField,
        value: object,
    ) -> None:
        if value is None:
            self._reset_fields.append(setting_field)
            return
        self._values[name] = value

    def set_value(self, name: str, value: object) -> None:
        self._values[name] = value

    def patch(self) -> InstanceSettingsPatch | None:
        payload: dict[str, object] = dict(self._values)
        if self._reset_fields:
            payload["reset_fields"] = tuple(self._reset_fields)
        if not payload:
            return None
        return InstanceSettingsPatch.model_validate(payload)


def _instance_patch(patch: ScopedSettingsPatch) -> InstanceSettingsPatch | None:
    declared = _DeclaredInstanceSettings()
    if patch.profile is not None:
        for name, setting_field in _PROFILE_SETTING_FIELDS.items():
            if name in patch.profile.model_fields_set:
                declared.declare(name, setting_field, getattr(patch.profile, name))
    if patch.models is not None:
        if "default_model_id" in patch.models.model_fields_set:
            declared.declare(
                "default_model_id",
                InstanceSettingField.DEFAULT_MODEL_ID,
                patch.models.default_model_id,
            )
        if "models" in patch.models.model_fields_set:
            models = patch.models.models
            declared.declare(
                "models",
                InstanceSettingField.MODELS,
                None
                if models is None
                else tuple(_instance_model_settings(model) for model in models),
            )
    if patch.execution is not None:
        for name, setting_field in _EXECUTION_SCALAR_SETTING_FIELDS.items():
            if name in patch.execution.model_fields_set:
                declared.declare(name, setting_field, getattr(patch.execution, name))
        if "always_allow" in patch.execution.model_fields_set:
            grants = patch.execution.always_allow
            if grants is not None:
                declared.set_value("always_allow", grants)
        if "retry" in patch.execution.model_fields_set:
            retry = patch.execution.retry
            declared.declare(
                "retry",
                InstanceSettingField.RETRY,
                None
                if retry is None
                else InstanceRetrySettings.model_validate(
                    retry.model_dump(mode="python")
                ),
            )
    if patch.diagnostics is not None:
        for name in patch.diagnostics.model_fields_set:
            declared.declare(
                name, InstanceSettingField(name), getattr(patch.diagnostics, name)
            )
    if patch.notifications is not None:
        for name, setting_field in _NOTIFICATION_SETTING_FIELDS.items():
            if name in patch.notifications.model_fields_set:
                declared.declare(
                    name,
                    setting_field,
                    getattr(patch.notifications, name),
                )
    return declared.patch()


def _instance_model_settings(model: ModelEntryPatch) -> InstanceModelSettings:
    return InstanceModelSettings.model_validate(
        {
            "model_id": model.model_id,
            "model_name": model.model_name,
            "protocol": model.protocol,
            "api_base": model.api_base or None,
            "api_key_ref": model.api_key_ref,
            "stream": model.stream,
            "context_window": model.context_window,
            "input_price_per_1m": model.input_price_per_1m,
            "output_price_per_1m": model.output_price_per_1m,
            "args": model.args,
            "reasoning_effort": model.reasoning_effort,
            "supports_image_input": model.supports_image_input,
            "supports_pdf_input": model.supports_pdf_input,
            "supports_audio_input": model.supports_audio_input,
            "supports_video_input": model.supports_video_input,
        }
    )
