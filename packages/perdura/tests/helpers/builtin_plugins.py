from __future__ import annotations

import atexit
import shutil
import threading
from collections.abc import Mapping
from concurrent.futures import Future
from contextlib import ExitStack
from pathlib import Path
from types import ModuleType

import pytest
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.implementation import (
    PluginImplementations,
    PluginModuleImport,
)
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.status import PluginLoadStatus, PluginStatus
from perdura.app.tool_module_availability import withdrawn_tool_modules
from perdura.bootstrap import application_host
from perdura.infra.plugin.builtin_declaration_documents import (
    write_builtin_declaration_documents,
)
from perdura.infra.plugin.declaration_store import (
    PluginDeclarationStore,
    shipped_declaration_documents_root,
)
from perdura.infra.plugin.manager import PluginManager, PluginPackage
from perdura.infra.plugin.message_definition_package import (
    LoadedPluginMessageArtifacts,
)
from perdura.infra.plugin.module_loader import PLUGIN_MODULE_LOADER
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    build_canonical_source_members,
    read_plugin_package_contents,
)
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
    load_builtin_plugin_message_artifacts,
    open_builtin_plugin_package_snapshot,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.vfs.dispatcher import VFSDispatcher

from helpers.instance_cache import (
    instance_cache_for_tests,
    plugin_package_root_store_for_tests,
)
from helpers.shell_runtime import default_shell_runtime_services

_BUILTIN_SNAPSHOT_RESOURCES = ExitStack()
atexit.register(_BUILTIN_SNAPSHOT_RESOURCES.close)
_BUILTIN_SNAPSHOT_LOCK = threading.Lock()
_BUILTIN_PLUGIN_PACKAGES: Future[tuple[PluginPackage, ...]] | None = None


def builtins_with_edited_source(
    root: Path,
    packages: tuple[CanonicalPluginPackage, ...],
    names: frozenset[str],
    *,
    replacements: Mapping[str, Mapping[str, tuple[bytes, bytes]]] | None = None,
) -> tuple[CanonicalPluginPackage, ...]:
    """Ship selected Builtins with the same versions and different source bytes.

    `replacements` changes one passage of a file, by Plugin name and file path.
    """
    edited = []
    for package in packages:
        name = package.manifest.name
        if name not in names:
            edited.append(package)
            continue
        members = dict(
            read_plugin_package_contents(
                package.content, expected_digest=package.content_digest
            ).members
        )
        members["dev.perdura/plugin.py"] += b"\n# A different source revision.\n"
        for path, (old, new) in (replacements or {}).get(str(name), {}).items():
            if members[path].count(old) != 1:
                raise ValueError(f"{name}: {path} must hold {old!r} exactly once")
            members[path] = members[path].replace(old, new)
        edited.append(build_canonical_source_members(root / str(name), members))
    return tuple(edited)


def ship_builtins(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    packages: tuple[CanonicalPluginPackage, ...],
) -> None:
    """Start Hosts with `packages` as the installed Builtins.

    A core package's declarations are part of the installed code, so the
    documents of edited core packages are built under `root` beside the shipped
    ones, as an install of that source would.
    """

    documents = root / "documents"
    shutil.copytree(shipped_declaration_documents_root(), documents, dirs_exist_ok=True)
    built = root / "built"
    write_builtin_declaration_documents(
        built,
        tuple(item for item in packages if item.manifest.name in CORE_PLUGINS),
    )
    shutil.copytree(built, documents, dirs_exist_ok=True)
    monkeypatch.setattr(
        plugin_package_root_store_for_tests(),
        "declarations",
        PluginDeclarationStore(instance_cache_for_tests(), shipped_root=documents),
    )
    monkeypatch.setattr(
        application_host, "shipped_builtin_plugin_packages", lambda: packages
    )


def builtin_plugin_package_snapshot() -> tuple[PluginPackage, ...]:
    """Return the immutable Builtin snapshot owned by this test process."""
    global _BUILTIN_PLUGIN_PACKAGES
    with _BUILTIN_SNAPSHOT_LOCK:
        pending = _BUILTIN_PLUGIN_PACKAGES
        owns_attempt = pending is None
        if pending is None:
            pending = Future()
            _BUILTIN_PLUGIN_PACKAGES = pending
    if not owns_attempt:
        return pending.result()
    try:
        packages = _BUILTIN_SNAPSHOT_RESOURCES.enter_context(
            open_builtin_plugin_package_snapshot(
                plugin_package_root_store_for_tests(),
                canonical_builtin_plugin_packages(),
            )
        )
    except BaseException as error:
        with _BUILTIN_SNAPSHOT_LOCK:
            pending.set_exception(error)
            _BUILTIN_PLUGIN_PACKAGES = None
        raise
    pending.set_result(packages)
    return packages


def shipped_package_module(package: CanonicalPluginPackage, module: str) -> ModuleType:
    """The module a Host loads from one exact shipped package."""
    (held,) = _BUILTIN_SNAPSHOT_RESOURCES.enter_context(
        open_builtin_plugin_package_snapshot(
            plugin_package_root_store_for_tests(), (package,)
        )
    )
    return PLUGIN_MODULE_LOADER.load_module(
        plugin_package_root_store_for_tests().module_package(
            name=held.manifest.name,
            content_digest=held.content_digest,
            root=held.root,
        ),
        module,
    )


def builtin_plugin_module(name: str, module: str) -> ModuleType:
    """Demand a module from the exact process-owned Builtin source snapshot."""
    package = next(
        package
        for package in builtin_plugin_package_snapshot()
        if str(package.manifest.name) == name
    )
    return PLUGIN_MODULE_LOADER.load_module(
        plugin_package_root_store_for_tests().module_package(
            name=package.manifest.name,
            content_digest=package.content_digest,
            root=package.root,
        ),
        module,
    )


def builtin_implementations(
    name: str,
    *,
    module_loader: PluginModuleImport = PLUGIN_MODULE_LOADER.load_module,
) -> PluginImplementations:
    """Bind a unit's implementation interfaces to its exact Builtin snapshot."""
    package = next(
        package
        for package in builtin_plugin_package_snapshot()
        if str(package.manifest.name) == name
    )
    return PluginImplementations(module_loader=module_loader).for_package(
        plugin_package_root_store_for_tests().module_package(
            name=package.manifest.name,
            content_digest=package.content_digest,
            root=package.root,
        )
    )


def register_standard_plugins(ctx: PluginContext) -> tuple[PluginStatus, ...]:
    runtime_ctx = ctx.for_plugin(
        ctx.plugin_name,
        default_driver_registry=RuntimeDriverRegistry(
            VFSDispatcher(), browser_driver=None
        ),
        default_shell_runtime=default_shell_runtime_services(),
        default_egress=host_configured_egress,
    )
    statuses = PluginManager(
        runtime_ctx,
        package_loader=builtin_plugin_package_snapshot,
    ).load_plugins()
    failures = tuple(
        status for status in statuses if status.status is not PluginLoadStatus.LOADED
    )
    if failures:
        raise AssertionError(
            f"The standard Builtin declaration catalog must load completely: {failures!r}"
        )
    return statuses


def register_builtin_plugin(
    ctx: PluginContext,
    name: str,
) -> tuple[PluginStatus, ...]:
    """Load one builtin through its canonical package entrypoint."""

    return PluginManager(
        ctx,
        package_loader=builtin_plugin_package_snapshot,
    ).load_plugins(target_names=frozenset({name}))


def load_builtin_plugin(ctx: PluginContext, name: str) -> PluginStatus:
    """Load one canonical builtin package without batch-wide validation."""

    package = next(
        (
            candidate
            for candidate in builtin_plugin_package_snapshot()
            if str(candidate.manifest.name) == name
        ),
        None,
    )
    if package is None:
        raise LookupError(f"builtin plugin package is absent; name={name!r}")
    return PluginManager(
        ctx,
        package_loader=lambda: (package,),
    ).load_package(package)


def builtin_plugin_message_artifacts(name: str) -> LoadedPluginMessageArtifacts:
    """Read one builtin's message artifacts from its canonical package root."""

    package = next(
        (
            candidate
            for candidate in builtin_plugin_package_snapshot()
            if str(candidate.manifest.name) == name
        ),
        None,
    )
    if package is None:
        raise LookupError(f"builtin plugin package is absent; name={name!r}")
    return load_builtin_plugin_message_artifacts((package,), scope=MessageScope.CONTEXT)


def builtin_registry() -> PluginRegistry:
    """The effective builtin registry every standard Plugin registers into.

    The permissions tool module is always withdrawn.
    """

    registry = PluginRegistry(
        withdrawn_tool_modules=withdrawn_tool_modules(chromium_ready=True)
    )
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(
                VFSDispatcher(),
                browser_driver=None,
            ),
        )
    )
    return registry
