"""Current Instance and Context fixtures for Plugin removal use cases."""

from __future__ import annotations

from unittest.mock import MagicMock

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.plugin.endpoint import EndpointKind
from perdura.abi.plugin.manifest import PluginDependency, PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.config.service import ConfigService
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.kernel.communication.models import ContextEndpointDescriptor
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import ContextTransaction, context_record
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    PrincipalId,
    RequestId,
    ResourceId,
)

from helpers.held_contexts import HeldContext, HeldContexts
from helpers.instance_rows import instance_rows, package_resources
from helpers.instance_state import build_empty_instance_settings
from helpers.work_rows import queued_inference

TARGET = PluginName("target")
TARGET_VERSION = PluginVersion("1.0.0")
TARGET_DIGEST = PluginContentDigest("a" * 64)


def binding(name: str = "target", version: str = "1.0.0") -> PluginBinding:
    return PluginBinding(
        name=PluginName(name),
        version=PluginVersion(version),
        content_digest=(
            TARGET_DIGEST if name == "target" else PluginContentDigest("b" * 64)
        ),
        binding_message_id=MessageId(f"{name}-{version}-bound"),
    )


def package(
    name: str,
    version: str,
    *,
    dependencies: tuple[PluginDependency, ...] = (),
) -> PluginCatalogPackage:
    digest = str(TARGET_DIGEST if name == "target" else PluginContentDigest("b" * 64))
    return PluginCatalogPackage(
        name=PluginName(name),
        version=PluginVersion(version),
        content_digest=PluginContentDigest(digest),
        package_id=ResourceId(f"plugin-{name}-{version}"),
        manifest=manifest(name, version, dependencies=dependencies),
        admission_message_id=MessageId(f"{name}-{version}-admitted"),
        admitted_for=None,
    )


def manifest(
    name: str,
    version: str,
    *,
    dependencies: tuple[PluginDependency, ...] = (),
) -> PluginManifest:
    return PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": version,
            "description": name,
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "plugin_dependencies": dependencies,
                }
            },
        }
    )


def held_context(
    context_id: ContextId,
    *,
    bindings: tuple[PluginBinding, ...] = (),
    disabled: tuple[PluginName, ...] = (),
    lifecycle: ContextLifecycle = ContextLifecycle.OPEN,
    parent_context_id: ContextId | None = None,
) -> HeldContext:
    return HeldContext(
        ContextRecord(
            context_id=context_id,
            parent_context_id=parent_context_id,
            layer=AgentRole.PERSONAL
            if parent_context_id is None
            else AgentRole.WORKSPACE,
            title=str(context_id),
            instructions="Plugin removal test Context",
            lifecycle=lifecycle,
            opened_message_id=MessageId(f"{context_id}-opened"),
            declarations=ContextDeclarations(
                plugin_bindings=bindings, disabled_plugins=disabled
            ),
        )
    )


def runs_with(
    context: HeldContext, name: str, *bindings: PluginBinding
) -> InferenceAdmission:
    """An Inference that began while the Context had these bindings."""

    record = context.ask(context_record)
    given = resolve_context(
        ContextLineage(
            nodes=(
                record.model_copy(
                    update={
                        "parent_context_id": None,
                        "declarations": ContextDeclarations(plugin_bindings=bindings),
                    }
                ),
            )
        )
    )
    admitted: list[InferenceAdmission] = []

    def admit(tx: ContextTransaction) -> None:
        admitted.append(
            queued_inference(
                name,
                context_id=context.context_id,
                configuration_ref=keep_configuration(tx, given),
            )
        )
        tx.put(*admitted)

    context.write(admit)
    return admitted[0]


def _context_endpoint(context_id: ContextId) -> ContextEndpointDescriptor:
    return ContextEndpointDescriptor(
        kind=EndpointKind.CONTEXT,
        context_id=context_id,
        display_name=str(context_id),
        role="Research",
        driver=LlmDriverSpec(description="Removal test Context"),
    )


def context_directory(
    context_ids: tuple[ContextId, ...],
) -> ContextDirectory:
    if not context_ids:
        return ContextDirectory()
    root_id = context_ids[0]
    entries: list[ContextDirectoryEntry] = []
    for index, context_id in enumerate(context_ids):
        parent = None if index == 0 else root_id
        endpoint = None if parent is None else _context_endpoint(parent)
        intent = ContextProvisioningIntent(
            context_id=context_id,
            parent_context_id=parent,
            layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
            operation_id=OperationId(f"provision-{context_id}"),
            title=str(context_id),
            instructions="Plugin removal test Context",
            initial_responsible=_context_endpoint(context_id),
            initial_declarations=ContextRecord(
                context_id=context_id,
                parent_context_id=parent,
                layer=AgentRole.PERSONAL if parent is None else AgentRole.WORKSPACE,
                title=str(context_id),
                instructions="Plugin removal test Context",
            ).declarations,
            parent_endpoint=endpoint,
        )
        entries.append(
            ContextDirectoryEntry(
                intent=intent,
                provisioning_message_id=MessageId(f"{context_id}-provisioned"),
                phase=ContextProvisioningPhase.READY,
                opened_message_id=MessageId(f"{context_id}-opened"),
            )
        )
    return ContextDirectory(personal_context_id=root_id, entries=tuple(entries))


_PACKAGE = b"portable-plugin"


class PluginRemovalRuntime(HeldContexts):
    def __init__(
        self,
        *,
        packages: tuple[PluginCatalogPackage, ...] = (),
        instance_bindings: tuple[PluginBinding, ...] = (),
        contexts: tuple[HeldContext, ...] = (),
    ) -> None:
        super().__init__(contexts)
        context_ids = tuple(item.context_id for item in contexts)
        self.state = instance_rows(
            settings=build_empty_instance_settings(),
            contexts=context_directory(context_ids),
            plugins=InstancePluginState(
                packages=packages,
                bindings=instance_bindings,
            ),
            resources=package_resources(packages, _PACKAGE),
        )
        self.submitted: list[Command] = []
        resource_service = MagicMock(spec=ResourceApplicationService)
        resource_service.content.return_value = _PACKAGE
        self._resource_service = resource_service

    def command_time(self) -> OccurredAt:
        return OccurredAt(1.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        self.submitted.append(command)
        return AppendReceipt(
            first_position=LogPosition(len(self.submitted)),
            last_position=LogPosition(len(self.submitted)),
            message_ids=(getattr(command.data, "message_id", MessageId("removed")),),
        )

    def instance_resource_service(self) -> ResourceApplicationService:
        return self._resource_service


def use_cases(*, builtins: tuple[tuple[str, str], ...] = ()) -> PluginUseCases:
    registry = MagicMock()
    registry.list_plugin_packages.return_value = tuple(
        MagicMock(
            root=f"/builtin/{name}/{version}",
            manifest=manifest(name, version),
            content_digest=PluginContentDigest("c" * 64),
            content=b"builtin-plugin",
        )
        for name, version in builtins
    )
    return PluginUseCases(
        registry,
        MagicMock(spec=ConfigService),
        MagicMock(spec=SettingsUseCases),
        MagicMock(spec=SetupDashboardPort),
        MagicMock(),
        MagicMock(),
        MagicMock(),
        MagicMock(),
    )


def dashboard_call(key: str) -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            principal_id=PrincipalId("local:operator"),
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            request_id=RequestId(key),
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(key),
    )


__all__ = [
    "TARGET",
    "TARGET_DIGEST",
    "TARGET_VERSION",
    "PluginRemovalRuntime",
    "binding",
    "dashboard_call",
    "held_context",
    "package",
    "runs_with",
    "use_cases",
]
