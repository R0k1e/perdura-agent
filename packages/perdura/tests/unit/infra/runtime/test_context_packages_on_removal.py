"""A removed Plugin package does not block a closed Context or its raw history."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT, open_context_store
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.runtime.context_packages import (
    ContextPackagesUnavailable,
    require_context_packages,
)
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.rows import PLUGIN_BINDING, context_of
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
    RunId,
)

_PLUGIN = PluginName("weather")
_VERSION = PluginVersion("1.0.0")
_DIGEST = PluginContentDigest(sha256(b"weather-package-bytes").hexdigest())
_OTHER_DIGEST = PluginContentDigest(sha256(b"changed-package-bytes").hexdigest())


def _binding(digest: PluginContentDigest = _DIGEST) -> PluginBinding:
    return PluginBinding(
        name=_PLUGIN,
        version=_VERSION,
        content_digest=digest,
        binding_message_id=MessageId("bound-weather"),
    )


def _catalog_with(
    digest: PluginContentDigest = _DIGEST,
    *,
    version: PluginVersion = _VERSION,
) -> InstancePluginState:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": str(_PLUGIN),
            "version": str(version),
            "description": "Weather tools",
            "extensions": {
                "dev.perdura": {"entrypoint": "dev.perdura/plugin.py:register"}
            },
        }
    )
    return InstancePluginState(
        packages=(
            PluginCatalogPackage(
                name=_PLUGIN,
                version=version,
                content_digest=digest,
                package_id=ResourceId("pkg-weather"),
                manifest=manifest,
                admission_message_id=MessageId("admitted-weather"),
                admitted_for=None,
            ),
        )
    )


async def test_removed_package_does_not_block_closed_context_or_raw_history(
    tmp_path: Path,
) -> None:
    """A closed Context with no active Inference stays readable after package removal."""

    path = tmp_path / "domain.db"
    binding = _binding()
    store = await open_context_store(path, binding)
    try:
        # While OPEN, removing the pinned version or replacing its digest is refused.
        for bad_catalog in (
            _catalog_with(_OTHER_DIGEST, version=PluginVersion("2.0.0")),
            _catalog_with(_OTHER_DIGEST),
        ):
            with pytest.raises(ContextPackagesUnavailable) as refused:
                await store.read(
                    lambda rows, catalog=bad_catalog: require_context_packages(
                        rows, catalog, builtin_names=frozenset()
                    )
                )
            assert refused.value.packages == ((_PLUGIN, _VERSION),)

        # Closing the Context releases the requirement on its old binding.
        await store.step(
            lambda tx: tx.put(
                context_of(tx).model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
            )
        )
        for catalog in (
            InstancePluginState(),
            _catalog_with(_OTHER_DIGEST, version=PluginVersion("2.0.0")),
        ):
            await store.read(
                lambda rows, current=catalog: require_context_packages(
                    rows, current, builtin_names=frozenset()
                )
            )
    finally:
        await store.log.close()

    # Raw history stays directly readable from disk without opening the package.
    reopened = await SQLiteMessageLog.open_read_only(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(CONTEXT)),
    )
    try:
        page = await reopened.read_after(LogPosition(0), limit=50)
        assert page
    finally:
        await reopened.close()


async def test_open_context_with_active_inference_reopens_with_its_catalog_package(
    tmp_path: Path,
) -> None:
    """An active Inference requires its exact Catalog package even after close."""

    binding = _binding()
    resolved = resolve_context(
        ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=CONTEXT,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Weather",
                    instructions="",
                    declarations=ContextDeclarations(plugin_bindings=(binding,)),
                ),
            )
        )
    )
    store = await open_context_store(tmp_path / "domain.db", binding)
    try:

        def attach_active(tx) -> None:
            ref = keep_configuration(tx, resolved)
            tx.put(
                queued_inference(
                    "active-inf",
                    configuration_ref=ref,
                    origin=ContextInferenceOrigin(
                        operation_id=OperationId("op-active"),
                        input_message_id=MessageId("in-active"),
                        run_id=RunId("run-active"),
                    ),
                )
            )

        await store.step(attach_active)
        await store.read(
            lambda rows: require_context_packages(
                rows, _catalog_with(_DIGEST), builtin_names=frozenset()
            )
        )
        assert await store.read(lambda rows: rows.all(PLUGIN_BINDING)) == (binding,)

        await store.step(
            lambda tx: tx.put(
                context_of(tx).model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
            )
        )
        with pytest.raises(ContextPackagesUnavailable) as refused:
            await store.read(
                lambda rows: require_context_packages(
                    rows, _catalog_with(_OTHER_DIGEST), builtin_names=frozenset()
                )
            )
        assert refused.value.packages == ((_PLUGIN, _VERSION),)
    finally:
        await store.log.close()
