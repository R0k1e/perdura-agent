"""Public-boundary harness for the configured GitHub Plugin marketplace source.

Composes the real `PluginUseCases`, `SignedExternalPluginCatalog`,
`CompositeExternalPluginCatalog` and `GithubMarketplaceCatalogSource` over a
caller-supplied `httpx` transport, and an Instance runtime whose Plugin
Catalog evolves through canonical commands.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import httpx
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.config.service import ConfigService
from perdura.app.plugin.use_cases import PluginUseCases
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.app.setup_dashboard_service import SetupDashboardPort
from perdura.infra.plugin.asset_grants import SignedPluginAssetGrantAuthority
from perdura.infra.plugin.external_catalog.candidate_signing import (
    SignedExternalPluginCandidateAuthority,
)
from perdura.infra.plugin.external_catalog.catalog import SignedExternalPluginCatalog
from perdura.infra.plugin.external_catalog.composite import (
    CompositeExternalPluginCatalog,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    MARKETPLACE_MANIFEST_LIMIT,
    MARKETPLACE_MANIFEST_URLS,
    GithubMarketplaceCatalogSource,
)
from perdura.infra.plugin.external_catalog.manifest_cache import (
    MarketplaceManifestCache,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter
from perdura.infra.plugin.validation_rules import EnvironmentPluginDependencyValidator
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.process_scratch import PROCESS_SCRATCH_AREA
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.plugin_commands import (
    AdmitInstancePlugin,
    decide_admit_instance_plugin,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    LogPosition,
    OccurredAt,
    RequestId,
    ResourceId,
)

from helpers.instance_cache import instance_cache_for_tests
from helpers.instance_state import build_empty_instance_settings
from helpers.process_scratch import process_scratch_for_tests

_INSTANCE_PLUGIN_MESSAGE_PREFIX = "instance.plugin_"


class ContentResources:
    """Content-addressed byte store behind the instance Resource surface."""

    def __init__(self, root: Path) -> None:
        self._store = ContentAddressedResourceStore(root)
        self._records: dict[ResourceId, ResourceRecord] = {}

    def prepare(
        self,
        *,
        idempotency_key: IdempotencyKey,
        data: bytes,
        media_type: object,
    ) -> ResourceRecord:
        written = self._store.put(data)
        record = ResourceRecord(
            resource_id=derive_resource_id(idempotency_key),
            digest=written.digest,
            size=written.size,
            media_type=media_type,
            locator=written.locator,
        )
        self._records[record.resource_id] = record
        return record

    def read(self, resource_id: ResourceId) -> bytes:
        return self._store.read(self._records[resource_id])


class CatalogRuntime:
    """Instance runtime whose Plugin Catalog evolves through canonical commands."""

    def __init__(self, resource_root: Path) -> None:
        self._plugins = InstancePluginState()
        self._resources = ContentResources(resource_root)
        self._time = 3.0

    @property
    def state(self) -> InstanceState:
        return InstanceState(
            settings=build_empty_instance_settings(), plugins=self._plugins
        )

    def command_time(self) -> OccurredAt:
        self._time += 1.0
        return OccurredAt(self._time)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        if not isinstance(data, AdmitInstancePlugin):
            raise AssertionError(f"unexpected instance command: {command.name}")
        messages = decide_admit_instance_plugin(
            data, self._plugins, package_integrity_verified=True
        )
        for message in messages:
            if str(message.meta.name).startswith(_INSTANCE_PLUGIN_MESSAGE_PREFIX):
                self._plugins = reduce_instance_plugin_message(self._plugins, message)
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(max(len(messages), 1)),
            message_ids=tuple(message.meta.id for message in messages),
        )

    def instance_resource_service(self) -> ContentResources:
        return self._resources


def storage_guard() -> None:
    instance_cache_for_tests().area(PROCESS_SCRATCH_AREA).require_available()


def manifest_cache() -> MarketplaceManifestCache:
    return MarketplaceManifestCache(
        process_scratch_for_tests().directory("marketplace-manifests-"),
        configured_urls=MARKETPLACE_MANIFEST_URLS,
        body_limit=MARKETPLACE_MANIFEST_LIMIT,
        storage_guard=storage_guard,
    )


def use_cases_for(transport: httpx.AsyncBaseTransport) -> PluginUseCases:
    package_archive = CanonicalPluginArchiveAdapter(
        process_scratch_for_tests(),
        validate_declarations=validate_plugin_declaration_shape,
    )
    external_catalog = SignedExternalPluginCatalog(
        CompositeExternalPluginCatalog(
            (
                GithubMarketplaceCatalogSource(
                    package_archive,
                    transport=transport,
                    storage_guard=storage_guard,
                    manifest_cache=manifest_cache(),
                    extract_root=process_scratch_for_tests().directory(
                        "github-marketplace-"
                    ),
                ),
            )
        ),
        SignedExternalPluginCandidateAuthority.create(),
    )
    return PluginUseCases(
        PluginRegistry(),
        MagicMock(spec=ConfigService),
        MagicMock(spec=SettingsUseCases),
        MagicMock(spec=SetupDashboardPort),
        MagicMock(),
        package_archive,
        SignedPluginAssetGrantAuthority.create(),
        EnvironmentPluginDependencyValidator(),
        external_catalog=external_catalog,
    )


def mutation_context(idempotency_key: str) -> MutationCallContext:
    return MutationCallContext(
        call=BoundaryCallContext(
            request_id=RequestId("marketplace-request"),
            principal_id=None,
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            trace_context=BoundaryTraceContext(),
        ),
        idempotency_key=IdempotencyKey(idempotency_key),
    )


def boundary_context() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("marketplace-query"),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )
