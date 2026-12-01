"""Runtime materialization of committed plugin artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path

from anyio import to_thread
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.activation_diagnostics import (
    PluginActivationDiagnostic,
    PluginActivationLoadPhase,
)
from perdura.abi.plugin.ownership import (
    INSTANCE_OWNER_ID,
    OwnerScopeKind,
    PluginInstanceKey,
)
from perdura.app.plugin_host.activation import PluginActivationRuntimeContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import (
    PluginDiagnostic,
    PluginLoadPhase,
    PluginLoadStatus,
    PluginStatus,
)
from perdura.infra.plugin.artifact_materializer import (
    ResolvedPluginPackage,
)
from perdura.infra.plugin.install import PluginContextFactory
from perdura.infra.plugin.manager import (
    PluginManager,
    PluginPackage,
    PluginRequiredConfigMissingError,
)
from perdura.infra.plugin.message_definition_package import (
    ResourcePluginPackageReader,
)
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.instance_lifecycle import (
    InstanceLifecycle,
)
from perdura.kernel.instance.definition_state import (
    instance_state as narrow_instance_state,
)
from perdura.kernel.instance.plugin_commands import (
    ACTIVATE_INSTANCE_PLUGIN,
    FAIL_INSTANCE_PLUGIN_ACTIVATION,
    ActivateInstancePlugin,
    FailInstancePluginActivation,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.kernel.resource.models import ResourceScope, ResourceState
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    PluginName,
)
from pydantic import BaseModel


def instance_resource_state(state: BaseModel, scope: ResourceScope) -> ResourceState:
    if scope is not ResourceScope.INSTANCE:
        raise ValueError("Instance package reader requires Instance resource scope")
    return narrow_instance_state(state, location="instance_plugin_resource").resources


@dataclass(frozen=True)
class PinnedPluginRuntimeLifecycle:
    runtime: InstanceLifecycle
    instance_resources_root: Path
    package_roots: PluginPackageRootStore
    registry: PluginRegistry
    context_factory: PluginContextFactory

    async def prepare_activation(
        self,
        *,
        name: PluginName,
    ) -> PluginActivationRecord:
        target = self._activation_target(
            name=name,
        )
        binding = self.runtime.state.plugins.binding(name)
        if binding is None:
            raise ValueError(
                "PinnedPluginRuntimeLifecycle activation binding is absent; "
                f"scope=instance name={name!r}"
            )
        owner_key = PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id=INSTANCE_OWNER_ID,
            name=str(name),
            plugin_version=str(binding.version),
        )
        current = self._activation_record(
            name=name,
        )
        if (
            current is not None
            and current.target == target
            and self.registry.has_owner(owner_key.registry_key)
        ):
            return current
        await self._release_scope_slot(owner_key)
        phase = PluginActivationLoadPhase.PACKAGE
        # Set only when the load status carries a diagnostic that is already
        # the plain, field-naming sentence an Agent-visible activation
        # failure should read (MBX-011); every other failure keeps the
        # generic default of reusing the developer-log message.
        known_agent_sentence: str | None = None
        try:
            package = await to_thread.run_sync(
                partial(self._resolved_package, name=name)
            )
            canonical_package = CanonicalPluginPackage(
                manifest=package.manifest,
                content=package.content,
                content_digest=package.content_digest,
            )
            package_root = await to_thread.run_sync(
                self.package_roots.hold_for_lifetime,
                canonical_package,
            )
            phase = PluginActivationLoadPhase.ENTRYPOINT
            builtin_registration = self.registry.plugin_package(
                str(name), str(binding.version)
            )
            registration_owner = owner_key.registry_key
            catalog_entry = self.runtime.state.plugins.package(name, binding.version)
            if (
                catalog_entry is None
                and builtin_registration is not None
                and builtin_registration.content_digest == binding.content_digest
                and self.registry.has_owner(str(name))
            ):
                status = PluginStatus(
                    status=PluginLoadStatus.LOADED,
                    phase=PluginLoadPhase.REGISTERED,
                    provided_surfaces=builtin_registration.provided_surfaces,
                    diagnostics=builtin_registration.validation_diagnostics,
                )
                registration_owner = str(name)
            else:
                declarations, module_package = await to_thread.run_sync(
                    partial(
                        self.package_roots.declaration_document,
                        canonical_package,
                        workspace_authored=catalog_entry is not None
                        and catalog_entry.admitted_for is not None,
                    )
                )
                status = PluginManager(
                    self.context_factory(owner_key),
                    package_loader=lambda: (),
                ).load_package(
                    PluginPackage(
                        manifest=package.manifest,
                        root=package_root,
                        lease_lock=module_package.lease_lock,
                        content=package.content,
                        content_digest=package.content_digest,
                        declarations=declarations,
                    )
                )
            if status.status is not PluginLoadStatus.LOADED:
                diagnostic = status.diagnostics[0]
                if (
                    diagnostic.exception_type
                    == PluginRequiredConfigMissingError.__name__
                ):
                    known_agent_sentence = diagnostic.message
                raise RuntimeError(f"{diagnostic.exception_type}: {diagnostic.message}")
            phase = PluginActivationLoadPhase.CALLBACKS
            await self.registry.activate_owner(
                registration_owner,
                PluginActivationRuntimeContext(
                    owner_kind=OwnerScopeKind.INSTANCE,
                    owner_id=owner_key.owner_id,
                    name=str(name),
                    plugin_version=str(binding.version),
                ),
            )
            self.registry.mark_owner_loaded(owner_key.registry_key)
        except Exception as error:
            await self.registry.shutdown_owner(owner_key.registry_key)
            self.registry.unregister_owner(owner_key.registry_key)
            if (
                current is not None
                and current.target == target
                and current.phase is PluginActivationPhase.FAILED
            ):
                return current
            await self._submit_activation_failure(
                name=name,
                target=target,
                diagnostic=PluginActivationDiagnostic(
                    phase=phase,
                    exception_type=type(error).__name__,
                    developer=DeveloperDiagnostic(
                        summary=f"Plugin activation failed: {type(error).__name__}: {error}"[
                            :1024
                        ]
                    ),
                    agent_sentence=stated_text_sentence(
                        None,
                        known_agent_sentence or str(error),
                        FailureClause.DID_NOT_COMPLETE,
                        subject="Loading this Plugin",
                    )[:1024],
                ),
            )
            return self._required_activation_record(
                name=name,
            )
        if (
            current is not None
            and current.target == target
            and current.phase is PluginActivationPhase.ACTIVE
        ):
            return current
        await self._submit_activation_success(
            name=name,
            target=target,
        )
        return self._required_activation_record(
            name=name,
        )

    async def deactivate(self, *, name: PluginName, version: str) -> None:
        key = PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id=INSTANCE_OWNER_ID,
            name=str(name),
            plugin_version=version,
        )
        diagnostics = await self._release_scope_slot(key)
        if diagnostics:
            raise RuntimeError(f"Instance Plugin shutdown failed: {diagnostics!r}")

    async def _release_scope_slot(
        self,
        owner_key: PluginInstanceKey,
    ) -> tuple[PluginDiagnostic, ...]:
        """Release the one binding slot this Plugin name holds at this scope.

        A scope holds at most one binding per Plugin name, so a re-bind and a
        deactivation release the same slot: every registration owner of this
        name at this scope, whatever version it pinned, and every contribution
        each of them made.
        """

        driver_registry = self.context_factory.driver_registry
        diagnostics: tuple[PluginDiagnostic, ...] = ()
        owners = (
            *self.registry.loaded_owners_in_scope(owner_key.scope_key),
            owner_key.registry_key,
        )
        for owner in dict.fromkeys(owners):
            diagnostics = (*diagnostics, *await self.registry.shutdown_owner(owner))
            driver_registry.release_owner(owner)
            self.registry.unregister_owner(owner)
        return diagnostics

    def _activation_target(self, *, name: PluginName) -> PluginActivationTarget:
        target = self.runtime.state.plugins.activation_target(name)
        if target is None:
            raise ValueError(f"Instance Plugin activation target is absent: {name}")
        return target

    def _activation_record(self, *, name: PluginName) -> PluginActivationRecord | None:
        return self.runtime.state.plugins.activation(name)

    def _required_activation_record(
        self, *, name: PluginName
    ) -> PluginActivationRecord:
        record = self._activation_record(name=name)
        if record is None:
            raise RuntimeError(
                f"Instance Plugin activation outcome did not commit: {name}"
            )
        return record

    def _resolved_package(self, *, name: PluginName) -> ResolvedPluginPackage:
        state = self.runtime.state
        binding = state.plugins.binding(name)
        if binding is None:
            raise ValueError(f"Instance Plugin binding is absent: {name}")
        package = state.plugins.package(name, binding.version)
        if package is None:
            registration = self.registry.plugin_package(str(name), str(binding.version))
            if (
                registration is None
                or registration.content_digest != binding.content_digest
            ):
                raise ValueError(
                    f"Exact Instance builtin package is unavailable: {name}"
                )
            return ResolvedPluginPackage(
                name=name,
                version=binding.version,
                content=registration.content,
                content_digest=registration.content_digest,
                manifest=registration.manifest,
            )
        if package.content_digest != binding.content_digest:
            raise ValueError(
                f"Instance Catalog package does not match its binding: {name}"
            )
        verified = ResourcePluginPackageReader(
            state_selector=instance_resource_state,
            store=ContentAddressedResourceStore(self.instance_resources_root),
            scope=ResourceScope.INSTANCE,
        ).read_verified(package.package_id, state)
        return ResolvedPluginPackage(
            name=name,
            version=binding.version,
            content=verified.content,
            content_digest=package.content_digest,
            manifest=package.manifest,
        )

    async def _submit_activation_success(
        self,
        *,
        name: PluginName,
        target: PluginActivationTarget,
    ) -> MessageId:
        command_id = _activation_command_id(name, target, "active")
        message_id = derive_message_id(command_id, 0)
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=ACTIVATE_INSTANCE_PLUGIN,
                data=ActivateInstancePlugin(
                    name=name,
                    target=target,
                    message_id=message_id,
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )
        return message_id

    async def _submit_activation_failure(
        self,
        *,
        name: PluginName,
        target: PluginActivationTarget,
        diagnostic: PluginActivationDiagnostic,
    ) -> MessageId:
        command_id = _activation_command_id(name, target, "failed")
        message_id = derive_message_id(command_id, 0)
        await self.runtime.submit_instance(
            Command(
                command_id=command_id,
                name=FAIL_INSTANCE_PLUGIN_ACTIVATION,
                data=FailInstancePluginActivation(
                    name=name,
                    target=target,
                    diagnostic=diagnostic,
                    message_id=message_id,
                    occurred_at=self.runtime.command_time(),
                ),
            )
        )
        return message_id


def _activation_command_id(
    name: PluginName,
    target: PluginActivationTarget,
    outcome: str,
) -> CommandId:
    return CommandId(
        derive_intent_digest(
            "plugin-activation-outcome",
            OwnerScopeKind.INSTANCE.value,
            INSTANCE_OWNER_ID,
            str(name),
            str(target.binding_message_id),
            *(str(item) for item in target.configuration_message_ids),
            outcome,
        )
    )


__all__ = ["PinnedPluginRuntimeLifecycle", "instance_resource_state"]
