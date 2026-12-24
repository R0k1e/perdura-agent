"""Plugin library application authority."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from anyio import to_thread
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.agent_failure import OperationRefused
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.plugin_operations import (
    PluginExactPackageRequest,
    PluginNewRequest,
    PluginPathRequest,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.execution.workdir import (
    PRIVATE_PACKAGES_ROOT_RELATIVE,
    PRIVATE_PLUGINS_ROOT_RELATIVE,
)
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.catalog import (
    PluginAdmissionStatus,
    PluginArtifactLocation,
    PluginInstallFacts,
    PluginMutationState,
)
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    PluginRequestAction,
    PluginRequestFacts,
    PluginRequestSource,
)
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.ui import plugin_display_name
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    ConflictBoundaryError,
    InternalBoundaryError,
    MutationCallContext,
    NotFoundBoundaryError,
    ValidationBoundaryError,
    boundary_result,
    boundary_result_passthrough,
)
from perdura.app.plugin.catalog import (
    PluginCatalogRuntime,
    PluginLibraryRuntime,
    ResolvedCatalogPackage,
    _catalog_package,
    _components,
)
from perdura.app.plugin.command_keys import _derived_key
from perdura.app.plugin.package import (
    PluginArchiveFile,
    PluginArchiveWrite,
    PortablePluginPackage,
)
from perdura.app.plugin_host.validation.model import RuleSeverity
from perdura.app.plugin_scaffold import (
    PluginScaffoldCapability,
    PluginScaffoldRequest,
    render_plugin_scaffold,
)
from perdura.contracts.dashboard.plugins import (
    DashboardPluginPackageExport,
    PluginAdmissionReceipt,
    PluginFamilyRemovalAbsentRefusal,
    PluginFamilyRemovalBlockedRefusal,
    PluginFamilyRemovalBlockedVersion,
    PluginFamilyRemovalResultView,
    PluginInferenceReference,
    PluginOwnerReference,
    PluginPackageReference,
    PluginRemovalAbsentRefusal,
    PluginRemovalBoundRefusal,
    PluginRemovalBuiltinRefusal,
    PluginRemovalDependencyRefusal,
    PluginRemovalRefusal,
    PluginRemovalResultView,
    PluginRemovalSkillPinnedRefusal,
    PluginSkillReference,
)
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
    inference_public_id,
)
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.inference_reading import active_execution_configurations
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.plugin_commands import (
    ADMIT_INSTANCE_PLUGIN,
    REMOVE_INSTANCE_PLUGIN,
    AdmitInstancePlugin,
    RemoveInstancePlugin,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from returns.result import Failure, Result, Success

if TYPE_CHECKING:
    from perdura.app.plugin.use_cases import PluginUseCases


def _admission_warning_messages(package: PortablePluginPackage) -> tuple[str, ...]:
    return tuple(warning.remediation.problem for warning in package.admission_warnings)


def _admission_refusal_message(error: BoundaryError) -> str:
    """Restate one admission refusal for a caller whose contract is an exception."""

    if isinstance(error, InternalBoundaryError):
        return error.message
    return error.problem.message


def _format_owner_reference(reference: PluginOwnerReference) -> str:
    if reference.scope is OwnerScopeKind.INSTANCE:
        return OwnerScopeKind.INSTANCE.value
    return f"{OwnerScopeKind.CONTEXT.value}:{reference.context_id}"


def _format_skill_references(references: tuple[PluginSkillReference, ...]) -> str:
    return ", ".join(
        f"{_format_owner_reference(reference.owner)}:{reference.skill_name}"
        for reference in references
    )


def _removal_refusal_message(
    name: PluginName,
    version: PluginVersion,
    refusal: PluginRemovalRefusal,
) -> str:
    """Render one refusal for the Agent plane, which carries text rather than views.

    The Dashboard never sees this string: it receives the refusal itself and renders
    its own sentence.
    """
    identity = f"name={name!r} version={version!r}"
    if isinstance(refusal, PluginRemovalAbsentRefusal):
        return f"instance.plugins.remove package is absent; {identity}"
    if isinstance(refusal, PluginRemovalBuiltinRefusal):
        return f"instance.plugins.remove cannot remove a Built-in package; {identity}"
    if isinstance(refusal, PluginRemovalBoundRefusal):
        owners = ", ".join(
            _format_owner_reference(reference) for reference in refusal.references
        )
        execution_owners = ", ".join(
            f"context:{context_id}"
            for context_id in dict.fromkeys(
                reference.context_id for reference in refusal.inferences
            )
        )
        references = ", ".join(value for value in (owners, execution_owners) if value)
        return (
            "instance.plugins.remove package is bound or used by current execution; "
            f"{identity} references={references}; "
            "disable or close the listed Contexts; wait for their current work to settle "
            "(closing their Contexts requests cancellation); unbind the Instance "
            "if listed, then retry"
        )
    if isinstance(refusal, PluginRemovalSkillPinnedRefusal):
        return (
            "instance.plugins.remove package is pinned by ACTIVE Task Skills; "
            f"{identity} references={_format_skill_references(refusal.references)}"
        )
    dependents = ", ".join(
        f"{dependent.name}@{dependent.version}" for dependent in refusal.dependents
    )
    return (
        "instance.plugins.remove package has dependent Catalog packages; "
        f"{identity} dependents={dependents}"
    )


async def dashboard_remove(
    self: PluginUseCases,
    context: MutationCallContext,
    runtime: PluginLibraryRuntime,
    *,
    name: str,
    version: str,
) -> Result[PluginRemovalResultView, BoundaryError]:
    plugin_name = PluginName(name)
    plugin_version = PluginVersion(version)

    async def operation() -> PluginRemovalResultView:
        catalog = self.catalog_packages(runtime)
        refusal = await _removal_refusal(
            self, runtime, catalog, plugin_name, plugin_version
        )
        if refusal is None:
            await _submit_removal(
                self,
                runtime,
                name=plugin_name,
                version=plugin_version,
                idempotency_key=context.idempotency_key,
            )
        return PluginRemovalResultView(
            name=plugin_name,
            version=plugin_version,
            refusal=refusal,
        )

    return await boundary_result(operation)


async def dashboard_remove_family(
    self: PluginUseCases,
    context: MutationCallContext,
    runtime: PluginLibraryRuntime,
    *,
    name: str,
) -> Result[PluginFamilyRemovalResultView, BoundaryError]:
    """Delete every installed version of a family, atomically.

    The family is removed only when every one of its versions is individually
    removable under the single removal authority (`_removal_refusal`). If any
    version is blocked, nothing is removed and the refusal enumerates every
    blocked version with its per-version reason.
    """
    plugin_name = PluginName(name)

    async def operation() -> PluginFamilyRemovalResultView:
        catalog = self.catalog_packages(runtime)
        versions = tuple(
            package.version
            for package in (*catalog, *runtime.state.plugins.refused_packages)
            if package.name == plugin_name
        )
        if not versions:
            return PluginFamilyRemovalResultView(
                name=plugin_name,
                refusal=PluginFamilyRemovalAbsentRefusal(),
            )
        blocked = tuple(
            [
                PluginFamilyRemovalBlockedVersion(version=version, refusal=refusal)
                for version in versions
                if (
                    refusal := await _removal_refusal(
                        self, runtime, catalog, plugin_name, version
                    )
                )
                is not None
            ]
        )
        if blocked:
            return PluginFamilyRemovalResultView(
                name=plugin_name,
                refusal=PluginFamilyRemovalBlockedRefusal(blocked=blocked),
            )
        for version in versions:
            await _submit_removal(
                self,
                runtime,
                name=plugin_name,
                version=version,
                idempotency_key=IdempotencyKey(f"{context.idempotency_key}:{version}"),
            )
        return PluginFamilyRemovalResultView(name=plugin_name, refusal=None)

    return await boundary_result(operation)


async def dashboard_export_package(
    self: PluginUseCases,
    context: BoundaryCallContext,
    runtime: PluginLibraryRuntime,
    *,
    name: str,
    version: str,
) -> Result[DashboardPluginPackageExport, BoundaryError]:
    """Render one exact Catalog package as its canonical transport archive."""

    del context

    async def operation() -> Result[DashboardPluginPackageExport, BoundaryError]:
        package = _catalog_package(
            self,
            runtime,
            PluginName(name),
            PluginVersion(version),
        )
        if package is None:
            return Failure(
                NotFoundBoundaryError(
                    problem=BoundaryProblem(
                        message=(
                            "PluginUseCases.dashboard_export_package Catalog "
                            "package is absent; "
                            f"name={name!r} version={version!r}"
                        ),
                        detail={"name": name, "version": version},
                    )
                )
            )
        return Success(
            DashboardPluginPackageExport(
                name=package.name,
                version=package.version,
                content_digest=package.content_digest,
                filename=self._package_archive.package_filename(
                    name=package.name,
                    version=package.version,
                ),
                content=package.content,
            )
        )

    return await boundary_result_passthrough(operation)


async def dashboard_admit_package(
    self: PluginUseCases,
    context: MutationCallContext,
    runtime: PluginCatalogRuntime,
    *,
    content: bytes,
) -> Result[PluginAdmissionReceipt, BoundaryError]:
    """Admit one operator-supplied package to the Instance Catalog.

    Identity is read out of the package: the request asserts nothing about
    name, version or digest, so there is nothing for it to disagree about.
    """

    async def operation() -> Result[PluginAdmissionReceipt, BoundaryError]:
        parsed = self._package_archive.read_content(content)
        if isinstance(parsed, Failure):
            return Failure(parsed.failure())
        return await _admit_canonical_package(
            self,
            runtime,
            package=parsed.unwrap(),
            operation="dashboard.plugins.admit_package",
            idempotency_key=context.idempotency_key,
            # The Dashboard upload plane is an operator acting outside any
            # Job; retain no Job provenance for this admission.
            admitted_for=None,
        )

    return await boundary_result_passthrough(operation)


def require_workspace_for_app_authoring(
    role: AgentRole, *, manifest: PluginManifest | None = None
) -> None:
    """New drafts are Apps. Existing packages declare their App profile."""
    if role is AgentRole.PERSONAL and (
        manifest is None
        or (manifest.ui is not None and manifest.ui.command_app is not None)
    ):
        raise OperationRefused(
            "An App is built in a workspace. Open a workspace for it with workspace.open()."
        )


async def prepare_agent_authoring(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    operation: PluginOperation,
    request: PluginExactPackageRequest | PluginPathRequest,
    role: AgentRole,
    filesystem_projection: ContextFilesystemProjection,
    ctx: StepKernelCtx,
) -> PreparedEffectPort:
    """Freeze authoring inputs; only the returned effect may write output."""
    source_requirements = ()
    source_aliases = ()
    root = filesystem_projection.shared_root
    if operation is PluginOperation.NEW and type(request) is PluginNewRequest:
        require_workspace_for_app_authoring(role)
        if (
            self._registry.plugin_package(str(request.name), str(request.version))
            is not None
        ):
            raise ValueError(
                "workspace.plugins.dev.new Catalog identity already exists"
            )
        scaffold = render_plugin_scaffold(
            PluginScaffoldRequest(
                name=request.name,
                version=request.version,
                template=request.template,
                capabilities=(PluginScaffoldCapability.DASHBOARD,),
            )
        )
        intent = PluginArchiveWrite(
            destination=str(root / PRIVATE_PLUGINS_ROOT_RELATIVE / str(request.name)),
            directory=True,
            name=request.name,
            version=request.version,
            files=tuple(
                PluginArchiveFile(
                    path=file.relative_path, content=file.content.encode("utf-8")
                )
                for file in scaffold.files
            ),
        )
    elif (
        operation is PluginOperation.CHECKOUT
        and type(request) is PluginExactPackageRequest
    ):
        package = _catalog_package(self, runtime, request.name, request.version)
        if package is None:
            raise ValueError(
                "workspace.plugins.dev.checkout requires an exact Catalog package"
            )
        require_workspace_for_app_authoring(role, manifest=package.manifest)
        intent = PluginArchiveWrite(
            destination=str(root / PRIVATE_PLUGINS_ROOT_RELATIVE / str(request.name)),
            directory=True,
            name=request.name,
            version=request.version,
            files=self._package_archive.package_files(package),
        )
    elif operation is PluginOperation.PACK and type(request) is PluginPathRequest:
        captured = await self._package_archive.capture_agent_source(
            ctx=ctx, path=request.path, draft_only=True
        )
        source_requirements = captured.requirements
        source_aliases = captured.refusal_aliases
        package = captured.package
        require_workspace_for_app_authoring(role, manifest=package.manifest)
        filename = self._package_archive.package_filename(
            name=package.manifest.name, version=package.manifest.version
        )
        intent = PluginArchiveWrite(
            destination=str(root / PRIVATE_PACKAGES_ROOT_RELATIVE / filename),
            directory=False,
            name=package.manifest.name,
            version=package.manifest.version,
            files=(PluginArchiveFile(path="", content=package.content),),
            content_digest=package.content_digest,
            components=tuple(
                component.value for component in _components(self, package)
            ),
        )
    else:
        raise TypeError("Plugin authoring operation and typed request do not match")
    write = await self._package_archive.prepare_agent_write(ctx=ctx, intent=intent)

    async def invoke(value: PluginArchiveWrite, current: StepKernelCtx) -> JsonObject:
        if value != intent:
            raise ValueError("Prepared Plugin authoring intent changed")
        await current.require_permissions(
            (*source_requirements, *write.requirements),
            ownership=write.ownership,
            refusal_aliases=(*source_aliases, *write.refusal_aliases),
        )
        result = await write.invoke(current)
        return validate_json_object_projection(
            result, location="Plugin.authoring.result"
        )

    return PreparedEffect(
        provider_input=intent,
        _execute=invoke,
        requirements=(*source_requirements, *write.requirements),
        ownership=write.ownership,
        refusal_aliases=(*source_aliases, *write.refusal_aliases),
        _close=write.close,
    )


def agent_checkout(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    filesystem_projection: ContextFilesystemProjection,
    name: PluginName,
    version: PluginVersion,
) -> JsonObject:
    package = _catalog_package(self, runtime, name, version)
    if package is None:
        raise ValueError(
            "workspace.plugins.dev.checkout requires an exact Catalog package; "
            f"name={name!r} version={version!r}"
        )
    return self._package_archive.checkout(
        package=package,
        private_root=filesystem_projection.shared_root,
    )


def agent_new(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    filesystem_projection: ContextFilesystemProjection,
    name: PluginName,
    version: PluginVersion,
) -> JsonObject:
    del runtime
    if self._registry.plugin_package(str(name), str(version)) is not None:
        raise ValueError(
            "workspace.plugins.dev.new Catalog identity already exists; "
            f"name={name!r} version={version!r}"
        )
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=name,
            version=version,
            capabilities=(PluginScaffoldCapability.DASHBOARD,),
        )
    )
    return self._package_archive.initialize(
        private_root=filesystem_projection.shared_root,
        scaffold=scaffold,
    )


def agent_pack(
    self: PluginUseCases,
    *,
    filesystem_projection: ContextFilesystemProjection,
    path: str,
) -> JsonObject:
    package = self._package_archive.build_task_draft(
        filesystem_projection=filesystem_projection,
        raw_path=path,
    )
    package_path = self._package_archive.write_task_package(
        package,
        private_root=filesystem_projection.shared_root,
    )
    return {
        "name": package.manifest.name,
        "version": package.manifest.version,
        "path": package_path,
        "content_digest": package.content_digest,
        "components": [component.value for component in _components(self, package)],
    }


def agent_prepare_install(
    self: PluginUseCases,
    *,
    filesystem_projection: ContextFilesystemProjection,
    path: str,
) -> JsonObject:
    package = self._package_archive.read_task_install_source(
        filesystem_projection=filesystem_projection,
        raw_path=path,
    )
    return {
        "name": package.manifest.name,
        "version": package.manifest.version,
        "content_digest": package.content_digest,
        "facts": install_facts(package).model_dump(mode="json"),
    }


def install_facts(package: PortablePluginPackage) -> PluginInstallFacts:
    """What the package asks for, as its manifest states it."""

    extensions = package.manifest.extensions
    perdura = None if extensions is None else extensions.dev_perdura
    description = package.manifest.description
    if perdura is None:
        return PluginInstallFacts(description=description, ui=False)
    return PluginInstallFacts(
        description=description,
        ui=perdura.ui is not None,
        ui_ports=() if perdura.ui is None else perdura.ui.ports,
        required_config=tuple(field.name for field in perdura.config.required),
        plugin_dependencies=tuple(
            f"{dependency.name}@{dependency.version}"
            for dependency in perdura.plugin_dependencies
        ),
        python_dependencies=tuple(
            f"{dependency.package}{dependency.version}"
            for dependency in perdura.python_dependencies
        ),
    )


def plugin_request_facts(
    package: PortablePluginPackage,
    *,
    action: PluginRequestAction,
    source: PluginRequestSource,
) -> PluginRequestFacts:
    """The package as the approval card words it, from its own manifest."""

    manifest = package.manifest
    return PluginRequestFacts(
        action=action,
        display_name=plugin_display_name(str(manifest.name).replace("-", " ")),
        description=manifest.display_description,
        version=manifest.version,
        source=source,
        content_digest=package.content_digest,
    )


async def agent_install(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    filesystem_projection: ContextFilesystemProjection,
    context_id: ContextId,
    path: str,
    expected_name: PluginName,
    expected_version: PluginVersion,
    expected_content_digest: PluginContentDigest,
    expected_facts: PluginInstallFacts,
    idempotency_key: IdempotencyKey,
) -> JsonObject:
    portable = self._package_archive.read_task_install_source(
        filesystem_projection=filesystem_projection,
        raw_path=path,
    )
    return await agent_install_captured(
        self,
        runtime,
        package=portable,
        context_id=context_id,
        expected_name=expected_name,
        expected_version=expected_version,
        expected_content_digest=expected_content_digest,
        expected_facts=expected_facts,
        idempotency_key=idempotency_key,
    )


async def agent_install_captured(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    package: PortablePluginPackage,
    context_id: ContextId,
    expected_name: PluginName,
    expected_version: PluginVersion,
    expected_content_digest: PluginContentDigest,
    expected_facts: PluginInstallFacts,
    idempotency_key: IdempotencyKey,
) -> JsonObject:
    """Admit exactly the authorized source snapshot, without reopening a path."""
    portable = package
    name = portable.manifest.name
    version = portable.manifest.version
    facts = install_facts(portable)
    if facts != expected_facts:
        raise ValueError(
            "workspace.plugins.install approved package facts do not match the "
            f"captured source; expected={expected_facts!r} "
            f"actual={facts!r}"
        )
    if (name, version, portable.content_digest) != (
        expected_name,
        expected_version,
        expected_content_digest,
    ):
        raise ValueError(
            "workspace.plugins.install expected package identity does not match the "
            "captured source; "
            f"expected_name={expected_name!r} actual_name={name!r} "
            f"expected_version={expected_version!r} actual_version={version!r} "
            f"expected_content_digest={expected_content_digest!r} "
            f"actual_content_digest={portable.content_digest!r}"
        )
    admission = await _admit_canonical_package(
        self,
        runtime,
        package=portable,
        operation="workspace.plugins.install",
        workspace_authored=True,
        idempotency_key=idempotency_key,
        # Retain the acting Job as provenance for the admission record.
        # Visibility is shared; effective reach still comes only from the
        # explicit binding scope and its existing permission checks.
        admitted_for=context_id,
    )
    if isinstance(admission, Failure):
        raise ValueError(_admission_refusal_message(admission.failure()))
    receipt = admission.unwrap()
    return {
        "name": receipt.name,
        "version": receipt.version,
        "content_digest": receipt.content_digest,
        "artifact_location": receipt.artifact_location.value,
        "status": receipt.status.value,
    }


async def admission_refusal(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    package: PortablePluginPackage,
    *,
    operation: str,
    workspace_authored: bool = False,
    run_package_code: bool = True,
) -> BoundaryError | None:
    """Why the Catalog would refuse this package, for its import and its preview.

    A preview passes `run_package_code=False`: only admission runs the code of
    a package, so a failing `register()` is still first seen there.
    """

    name = package.manifest.name
    version = package.manifest.version
    # Identity is decided before content: a Built-in name can never be
    # admitted, so what the package contains cannot change the answer.
    builtin = self._registry.plugin_package(str(name), str(version))
    if builtin is not None:
        return ConflictBoundaryError(
            problem=BoundaryProblem(
                message=(
                    f"{operation} cannot shadow a Built-in Catalog package; "
                    f"name={name!r} version={version!r}"
                ),
                detail={"name": str(name), "version": str(version)},
            )
        )
    invalid_source = await _invalid_plugin_source_refusal(
        self,
        package,
        self.catalog_packages(runtime),
        operation=operation,
        workspace_authored=workspace_authored,
        run_package_code=run_package_code,
    )
    if invalid_source is not None:
        return invalid_source
    existing = runtime.state.plugins.package(name, version)
    if existing is not None and existing.content_digest != package.content_digest:
        return ConflictBoundaryError(
            problem=BoundaryProblem(
                message=(
                    f"{operation} immutable version conflict; "
                    f"name={name!r} version={version!r} "
                    f"existing_digest={existing.content_digest!r} "
                    f"received_digest={package.content_digest!r}"
                ),
                detail={
                    "name": str(name),
                    "version": str(version),
                    "existing_digest": str(existing.content_digest),
                    "received_digest": str(package.content_digest),
                },
            )
        )
    return None


async def _admit_canonical_package(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    package: PortablePluginPackage,
    operation: str,
    idempotency_key: IdempotencyKey,
    admitted_for: ContextId | None,
    workspace_authored: bool = False,
) -> Result[PluginAdmissionReceipt, BoundaryError]:
    """Admit one validated canonical package to the Instance Catalog.

    Source-neutral by construction: a caller has proven only that canonical
    package bytes exist, never where they came from. The retained
    ``admitted_for`` field is historical provenance for already persisted
    admission Messages; it is not a live visibility or binding authority.
    """
    name = package.manifest.name
    version = package.manifest.version
    refusal = await admission_refusal(
        self,
        runtime,
        package,
        operation=operation,
        workspace_authored=workspace_authored,
    )
    if refusal is not None:
        return Failure(refusal)
    existing = runtime.state.plugins.package(name, version)
    if existing is not None:
        return Success(
            PluginAdmissionReceipt(
                name=name,
                version=version,
                content_digest=package.content_digest,
                artifact_location=PluginArtifactLocation.CATALOG,
                status=PluginAdmissionStatus.ALREADY_INSTALLED,
                warnings=_admission_warning_messages(package),
            )
        )
    package_record = runtime.instance_resource_service().prepare(
        idempotency_key=_derived_key(idempotency_key, "package-resource"),
        data=package.content,
        media_type=MediaType("application/zip"),
    )
    command_id = derive_ingress_command_id(idempotency_key, ADMIT_INSTANCE_PLUGIN)
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=ADMIT_INSTANCE_PLUGIN,
            data=AdmitInstancePlugin(
                name=name,
                version=version,
                content_digest=package.content_digest,
                package=package_record,
                manifest=package.manifest,
                message_id=derive_message_id(command_id, 1),
                resource_message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
                admitted_for=admitted_for,
            ),
        )
    )
    return Success(
        PluginAdmissionReceipt(
            name=name,
            version=version,
            content_digest=package.content_digest,
            artifact_location=PluginArtifactLocation.CATALOG,
            status=PluginAdmissionStatus.INSTALLED,
            warnings=_admission_warning_messages(package),
        )
    )


async def admit_declared_package(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    source: Path,
    context_id: ContextId,
    idempotency_key: IdempotencyKey,
) -> PluginAdmissionReceipt:
    """Admit one run-declared Plugin package at run start.

    ``source`` is a host-absolute package source: either a package source
    directory or a canonical ZIP. The package archive authority already
    normalizes either shape into the same canonical package, so both are
    accepted here. The caller is run start, where no agent is acting, so
    this files no access request and requires no Tool permission: admission
    authority follows the package's origin. An executable general Plugin
    is supplied under the authenticated external caller's authority. Catalog
    visibility is shared after admission; binding it into ``job_id`` is
    Phase 4's `agent_activate` call, not this method's concern.
    """
    # `build`/`read` raise ValueError naming the resolved source path and
    # the exact violation (package_archive.py); that is the boundary
    # contract for an invalid declared package, so it is not re-wrapped
    # here.
    package = (
        self._package_archive.build(source)
        if source.is_dir()
        else self._package_archive.read(source)
    )
    admission = await _admit_canonical_package(
        self,
        runtime,
        package=package,
        operation="run.declared_plugin",
        idempotency_key=idempotency_key,
        admitted_for=(
            None
            if package.manifest.entrypoint is not None or package.manifest.definitions
            else context_id
        ),
    )
    if isinstance(admission, Failure):
        raise ValueError(
            "run-declared Plugin package was refused; "
            f"source={str(source)!r} "
            f"violation={_admission_refusal_message(admission.failure())}"
        )
    return admission.unwrap()


@dataclass(frozen=True)
class PreparedPluginRemoval:
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest


def prepare_plugin_removal(
    self: PluginUseCases,
    runtime: PluginLibraryRuntime,
    *,
    name: PluginName,
    version: PluginVersion,
) -> PreparedPluginRemoval:
    package = next(
        (
            item
            for item in self.catalog_packages(runtime)
            if (item.name, item.version) == (name, version)
        ),
        None,
    )
    if package is not None:
        return PreparedPluginRemoval(name, version, package.content_digest)
    refused = runtime.state.plugins.refused_package(name, version)
    if refused is None:
        raise ValueError(
            _removal_refusal_message(name, version, PluginRemovalAbsentRefusal())
        )
    return PreparedPluginRemoval(name, version, refused.content_digest)


async def agent_remove_prepared(
    self: PluginUseCases,
    runtime: PluginLibraryRuntime,
    *,
    target: PreparedPluginRemoval,
    idempotency_key: IdempotencyKey,
) -> JsonObject:
    current = prepare_plugin_removal(
        self, runtime, name=target.name, version=target.version
    )
    if current != target:
        raise ValueError("Plugin Catalog package changed after removal preparation")
    catalog = self.catalog_packages(runtime)
    refusal = await _removal_refusal(
        self, runtime, catalog, target.name, target.version
    )
    if refusal is not None:
        raise ValueError(_removal_refusal_message(target.name, target.version, refusal))
    await _submit_removal(
        self,
        runtime,
        name=target.name,
        version=target.version,
        idempotency_key=idempotency_key,
    )
    return {
        "name": target.name,
        "version": target.version,
        "status": PluginMutationState.REMOVED.value,
    }


async def agent_remove(
    self: PluginUseCases,
    runtime: PluginLibraryRuntime,
    *,
    name: PluginName,
    version: PluginVersion,
    idempotency_key: IdempotencyKey,
) -> JsonObject:
    target = prepare_plugin_removal(self, runtime, name=name, version=version)
    return await agent_remove_prepared(
        self, runtime, target=target, idempotency_key=idempotency_key
    )


async def _submit_removal(
    self: PluginUseCases,
    runtime: PluginCatalogRuntime,
    *,
    name: PluginName,
    version: PluginVersion,
    idempotency_key: IdempotencyKey,
) -> None:
    """Emit the removal command for a package already proven admissible."""
    command_id = derive_ingress_command_id(idempotency_key, REMOVE_INSTANCE_PLUGIN)
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=REMOVE_INSTANCE_PLUGIN,
            data=RemoveInstancePlugin(
                name=name,
                version=version,
                message_id=derive_message_id(command_id, 0),
                resource_message_id=derive_message_id(command_id, 1),
                occurred_at=runtime.command_time(),
            ),
        )
    )


async def _package_removable(
    self: PluginUseCases,
    runtime: PluginLibraryRuntime,
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    version: PluginVersion,
) -> bool:
    """Whether the Catalog listing may offer removal for this exact package.

    The listing states admissibility only; the reason a package is inadmissible
    belongs to the removal operation and is never projected onto the Catalog.
    """
    return await _removal_refusal(self, runtime, catalog, name, version) is None


async def _removal_refusal(
    self: PluginUseCases,
    runtime: PluginLibraryRuntime,
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    version: PluginVersion,
) -> PluginRemovalRefusal | None:
    """The single authority on why an exact package may not be removed.

    Live Context declarations and unsettled Run snapshots keep an exact
    package installed. Settled Context and Run history retains its pins
    without keeping the Catalog package installed.
    """
    package = next(
        (
            candidate
            for candidate in catalog
            if candidate.name == name and candidate.version == version
        ),
        None,
    )
    if package is None:
        # A refused package, or a stored one whose content cannot be read.
        # Nothing depends on a refused package; only live pins keep it.
        unreadable = runtime.state.plugins.package(name, version)
        stored = unreadable or runtime.state.plugins.refused_package(name, version)
        if stored is None:
            return PluginRemovalAbsentRefusal()
        binding_references, inference_references = await _binding_references(
            runtime, name, version, stored.content_digest
        )
        if binding_references or inference_references:
            return PluginRemovalBoundRefusal(
                references=binding_references, inferences=inference_references
            )
        if unreadable is None:
            return None
        return _dependency_refusal(catalog, name, version)
    if package.artifact_location is PluginArtifactLocation.BUILTIN:
        return PluginRemovalBuiltinRefusal()
    binding_references, inference_references = await _binding_references(
        runtime,
        name,
        version,
        package.content_digest,
    )
    if binding_references or inference_references:
        return PluginRemovalBoundRefusal(
            references=binding_references,
            inferences=inference_references,
        )
    return _dependency_refusal(catalog, name, version)


def _dependency_refusal(
    catalog: tuple[ResolvedCatalogPackage, ...],
    name: PluginName,
    version: PluginVersion,
) -> PluginRemovalRefusal | None:
    dependents = tuple(
        PluginPackageReference(name=candidate.name, version=candidate.version)
        for candidate in catalog
        if (candidate.name, candidate.version) != (name, version)
        and any(
            dependency.name == name and dependency.version == version
            for dependency in candidate.manifest.plugin_dependencies
        )
    )
    if dependents:
        return PluginRemovalDependencyRefusal(dependents=dependents)
    return None


async def _binding_references(
    runtime: PluginLibraryRuntime,
    name: PluginName,
    version: PluginVersion,
    content_digest: PluginContentDigest,
) -> tuple[tuple[PluginOwnerReference, ...], tuple[PluginInferenceReference, ...]]:
    references: list[PluginOwnerReference] = []
    inference_references: list[PluginInferenceReference] = []
    binding = runtime.state.plugins.binding(name)
    if (
        binding is not None
        and binding.version == version
        and binding.content_digest == content_digest
    ):
        references.append(PluginOwnerReference(scope=OwnerScopeKind.INSTANCE))
    states: dict[ContextId, ContextState] = {}
    for entry in runtime.state.contexts.entries:
        if entry.phase is not ContextProvisioningPhase.READY:
            continue
        state = await runtime.context_snapshot(entry.intent.context_id)
        if state.record.context_id != entry.intent.context_id:
            raise ValueError("Plugin retention scan returned a different Context")
        states[state.record.context_id] = state

    for state in states.values():
        context_is_live = state.record.lifecycle in {
            ContextLifecycle.OPEN,
            ContextLifecycle.CLOSING,
        }
        current_binding = False
        if context_is_live:
            lineage = []
            seen: set[ContextId] = set()
            current: ContextState | None = state
            while current is not None:
                context_id = current.record.context_id
                if context_id in seen:
                    raise ValueError("Plugin retention scan found a Context cycle")
                seen.add(context_id)
                lineage.append(current.record)
                parent_id = current.record.parent_context_id
                current = None if parent_id is None else states.get(parent_id)
                if parent_id is not None and current is None:
                    raise ValueError(
                        "Plugin retention scan is missing a Context ancestor: "
                        f"context_id={context_id!r} parent_context_id={parent_id!r}"
                    )
            effective = resolve_context(ContextLineage(nodes=tuple(reversed(lineage))))
            current_binding = any(
                plugin.name == name
                and plugin.binding is not None
                and plugin.binding.version == version
                and plugin.binding.content_digest == content_digest
                for plugin in effective.plugins
            )
        if current_binding:
            references.append(
                PluginOwnerReference(
                    scope=OwnerScopeKind.CONTEXT,
                    context_id=state.record.context_id,
                )
            )
        for execution, configuration in active_execution_configurations(state):
            if any(
                plugin.name == name
                and plugin.binding is not None
                and plugin.binding.version == version
                and plugin.binding.content_digest == content_digest
                for plugin in configuration.plugins
            ):
                inference_references.append(
                    PluginInferenceReference(
                        context_id=state.record.context_id,
                        inference_id=inference_public_id(execution.origin)
                        if isinstance(execution, InferenceAdmission)
                        else InferenceAddress(str(execution.invocation.run_id)),
                    )
                )
    return tuple(references), tuple(inference_references)


async def _invalid_plugin_source_refusal(
    self: PluginUseCases,
    portable: PortablePluginPackage,
    catalog: tuple[ResolvedCatalogPackage, ...],
    *,
    operation: str,
    workspace_authored: bool,
    run_package_code: bool,
) -> BoundaryError | None:
    """Full admission gate for one brand-new, not-yet-catalogued package.

    Runs once, against the immutable package content, before it is ever
    trusted: the manifest, layout, dependency, and sandboxed register()
    contract rules are all collected (no first-error-stop), and the
    entrypoint's register() executes only inside the archive's isolated
    subprocess sandbox, never in this host process. This subsumes
    dependency checking, so it replaces (not supplements)
    `require_satisfied_dependencies` at install time; that narrower,
    environment-relative recheck remains the authority at activation
    time, when the package is already admitted and immutable.
    """
    available = frozenset((package.name, package.version) for package in catalog)
    violations = await to_thread.run_sync(
        partial(
            self._package_archive.validate_source,
            portable,
            available_plugins=available,
            workspace_authored=workspace_authored,
            run_package_code=run_package_code,
        )
    )
    blocking = tuple(
        violation
        for violation in violations
        if violation.severity is RuleSeverity.ERROR
    )
    if not blocking:
        return None
    problems = tuple(violation.remediation.problem for violation in blocking)
    return ValidationBoundaryError(
        problem=BoundaryProblem(
            message=(
                f"{operation} plugin validation failed; "
                f"name={portable.manifest.name!r} "
                f"version={portable.manifest.version!r} "
                f"problems={problems!r}"
            ),
            detail={
                "name": str(portable.manifest.name),
                "version": str(portable.manifest.version),
                "problems": list(problems),
                "rules": [violation.rule_id.value for violation in blocking],
            },
        )
    )
