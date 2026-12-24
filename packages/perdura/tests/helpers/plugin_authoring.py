"""Plugin sources and Agent Plugin operations, through the path the product uses."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.plugin_operations import (
    PluginExactPackageRequest,
    PluginPathRequest,
)
from perdura.abi.execution.run_owned_operations import PluginOperation
from perdura.abi.json import JsonObject
from perdura.abi.tool.availability import AgentRole
from perdura.app.plugin.catalog import PluginCatalogRuntime
from perdura.app.plugin.library import install_facts
from perdura.app.plugin.package import PortablePluginPackage
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_scaffold import (
    PluginScaffoldCapability,
    PluginScaffoldRequest,
    render_plugin_scaffold,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_plugin_package,
    read_canonical_plugin_package,
)
from perdura.infra.runtime.execution.live_step_context import LiveStepKernelContext
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId, PluginName, PluginVersion


def write_plugin_source(
    root: Path,
    *,
    name: str,
    version: str = "1.0.0",
    capabilities: tuple[PluginScaffoldCapability, ...] = (),
) -> Path:
    """Write one scaffolded package source below ``root`` and return its directory."""
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName(name),
            version=PluginVersion(version),
            capabilities=capabilities,
        )
    )
    source = root / name
    for file in scaffold.files:
        path = source / file.relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(file.content, encoding="utf-8")
    return source.resolve()


def write_plugin_zip(package: CanonicalPluginPackage, directory: Path) -> Path:
    """Write the package's canonical bytes as a ZIP file."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{package.manifest.name}-{package.manifest.version}.zip"
    path.write_bytes(package.content)
    return path.resolve()


async def install_plugin_package(
    use_cases: PluginUseCases,
    runtime: PluginCatalogRuntime,
    package: PortablePluginPackage,
    *,
    context_id: ContextId,
    idempotency_key: str,
    content_digest: str | None = None,
) -> JsonObject:
    """Install one captured package as the Agent's install call does."""
    return await use_cases.agent_install_captured(
        runtime,
        package=package,
        context_id=context_id,
        expected_name=package.manifest.name,
        expected_version=package.manifest.version,
        expected_content_digest=content_digest or package.content_digest,
        expected_facts=install_facts(package),
        idempotency_key=IdempotencyKey(idempotency_key),
    )


async def install_plugin_source(
    use_cases: PluginUseCases,
    runtime: PluginCatalogRuntime,
    path: str | Path,
    *,
    context_id: ContextId,
    idempotency_key: str,
) -> JsonObject:
    """Install the source directory or ZIP file at ``path``."""
    source = Path(path)
    package = (
        read_canonical_plugin_package(source)
        if source.is_file()
        else build_canonical_plugin_package(source)
    )
    return await install_plugin_package(
        use_cases,
        runtime,
        package,
        context_id=context_id,
        idempotency_key=idempotency_key,
    )


async def author_plugin(
    use_cases: PluginUseCases,
    runtime: PluginCatalogRuntime,
    ctx: LiveStepKernelContext,
    *,
    operation: PluginOperation,
    request: PluginExactPackageRequest | PluginPathRequest,
) -> JsonObject:
    """Prepare and perform one authoring call of a workspace Agent."""
    prepared = await use_cases.prepare_agent_plugin_authoring(
        runtime,
        operation=operation,
        request=request,
        role=AgentRole.WORKSPACE,
        filesystem_projection=ctx.filesystem_projection,
        ctx=ctx,
    )
    try:
        result = await prepared.invoke(ctx)
    finally:
        prepared.close()
    assert isinstance(result, dict)
    return result
