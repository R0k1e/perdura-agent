"""Instance rows for tests: built from views, or changed by real Commands."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from hashlib import sha256

from perdura.abi.notice.message import Message
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.infra.persistence.message_log.object_rows import (
    OBJECT_SCHEMA_SQL,
    SQLiteRows,
)
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.instance.dashboard_seen import InstanceDashboardSeenState
from perdura.kernel.instance.definitions import INSTANCE_COMMANDS
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.plugins import InstancePluginState, PluginCatalogPackage
from perdura.kernel.instance.rows import (
    INSTANCE_KINDS,
    HeldRows,
    InstanceRows,
    InstanceTransaction,
)
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.instance.setup import InstanceSetupState
from perdura.kernel.instance.webhooks import InstanceWebhookState
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.primitive.identities import LogPosition
from pydantic import BaseModel


def _objects(
    *,
    settings: InstanceSettingsState,
    setup: InstanceSetupState,
    contexts: ContextDirectory,
    dashboard_seen: InstanceDashboardSeenState,
    plugins: InstancePluginState,
    gateways: InstanceGatewayState,
    webhooks: InstanceWebhookState,
    resources: ResourceState,
) -> tuple[BaseModel, ...]:
    return (
        settings.model_copy(update={"models": (), "secret_bindings": ()}),
        *settings.models,
        *settings.secret_bindings,
        setup,
        *contexts.entries,
        *contexts.deleted,
        *dashboard_seen.records,
        *plugins.packages,
        *plugins.refused_packages,
        *plugins.bindings,
        *plugins.configurations,
        *plugins.refused_configurations,
        *plugins.selections,
        *plugins.activations,
        *gateways.profiles,
        *gateways.sessions,
        *gateways.runtime_failures,
        *gateways.runtime_ready,
        *gateways.email_connections,
        *gateways.email_bindings,
        *gateways.im_discoveries,
        *webhooks.endpoints,
        *webhooks.deliveries,
        *resources.records,
    )


def package_resources(
    packages: tuple[PluginCatalogPackage, ...], content: bytes
) -> ResourceState:
    """What the Instance holds of these packages, each with the same bytes."""

    digest = ResourceDigest(sha256(content).hexdigest())
    return ResourceState(
        scope=ResourceScope.INSTANCE,
        records=tuple(
            ResourceRecord(
                resource_id=package.package_id,
                digest=digest,
                size=ByteCount(len(content)),
                media_type=MediaType("application/zip"),
                locator=canonical_resource_locator(digest),
            )
            for package in packages
        ),
    )


def instance_rows(
    *,
    settings: InstanceSettingsState | None = None,
    setup: InstanceSetupState | None = None,
    contexts: ContextDirectory | None = None,
    dashboard_seen: InstanceDashboardSeenState | None = None,
    plugins: InstancePluginState | None = None,
    gateways: InstanceGatewayState | None = None,
    webhooks: InstanceWebhookState | None = None,
    resources: ResourceState | None = None,
    log_position: int = 0,
) -> InstanceRows:
    """The rows whose views are the given ones; what is left out is empty."""

    return with_views(
        InstanceRows(),
        settings=settings,
        setup=setup,
        contexts=contexts,
        dashboard_seen=dashboard_seen,
        plugins=plugins,
        gateways=gateways,
        webhooks=webhooks,
        resources=resources,
        log_position=log_position,
    )


def with_views(
    rows: InstanceRows,
    *,
    settings: InstanceSettingsState | None = None,
    setup: InstanceSetupState | None = None,
    contexts: ContextDirectory | None = None,
    dashboard_seen: InstanceDashboardSeenState | None = None,
    plugins: InstancePluginState | None = None,
    gateways: InstanceGatewayState | None = None,
    webhooks: InstanceWebhookState | None = None,
    resources: ResourceState | None = None,
    log_position: int | None = None,
) -> InstanceRows:
    """The same rows with these views in place of their own."""

    return InstanceRows(
        HeldRows.of(
            *_objects(
                settings=settings or rows.settings,
                setup=setup or rows.setup,
                contexts=contexts or rows.contexts,
                dashboard_seen=dashboard_seen or rows.dashboard_seen,
                plugins=plugins or rows.plugins,
                gateways=gateways or rows.gateways,
                webhooks=webhooks or rows.webhooks,
                resources=resources or rows.resources,
            )
        ),
        log_position=rows.log_position
        if log_position is None
        else LogPosition(log_position),
        host_timezone=rows.host_timezone,
    )


class InstanceDesk:
    """An Instance's rows in memory, changed only by its own Commands."""

    def __init__(
        self,
        rows: InstanceRows | None = None,
        *,
        verify_resource: Callable[[ResourceRecord], bool] = lambda _record: True,
    ) -> None:
        rows = rows or InstanceRows()
        self._connection = sqlite3.connect(
            ":memory:", isolation_level=None, check_same_thread=False
        )
        for statement in OBJECT_SCHEMA_SQL.values():
            self._connection.execute(statement)
        self._verify_resource = verify_resource
        self._host_timezone = rows.host_timezone
        self.position = rows.log_position
        for item in _objects(
            settings=rows.settings,
            setup=rows.setup,
            contexts=rows.contexts,
            dashboard_seen=rows.dashboard_seen,
            plugins=rows.plugins,
            gateways=rows.gateways,
            webhooks=rows.webhooks,
            resources=rows.resources,
        ):
            kind = INSTANCE_KINDS.of(item)
            self._store.put(
                kind.name, kind.key(item), item.model_dump_json(by_alias=True), ()
            )

    @property
    def _store(self) -> SQLiteRows:
        return SQLiteRows(self._connection, LogPosition(self.position + 1))

    @property
    def rows(self) -> InstanceRows:
        return InstanceRows.read(
            self._store, self.position, host_timezone=self._host_timezone
        )

    @property
    def held(self) -> HeldRows:
        """The stored rows themselves, without what the Host supplies."""

        reader = RowReader(self._store)
        return HeldRows.of(
            *(row for kind in INSTANCE_KINDS for row in reader.all(kind))
        )

    def run(self, data: BaseModel) -> tuple[Message, ...]:
        """Commit one Command and return the facts it appended.

        A Command that refuses raises its own error and changes nothing.
        """

        (command,) = (
            item for item in INSTANCE_COMMANDS.values() if item.data is type(data)
        )
        tx = InstanceTransaction(
            self._store,
            self.position,
            data,
            verify_resource=self._verify_resource,
            host_timezone=self._host_timezone,
        )
        self._connection.execute("BEGIN")
        try:
            command.write(tx, data)
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        self._connection.execute("COMMIT")
        self.position = LogPosition(self.position + len(tx.facts))
        return tuple(tx.facts)


def run_command(
    rows: InstanceRows, data: BaseModel
) -> tuple[InstanceRows, tuple[Message, ...]]:
    """Commit one Command on these rows; return the rows after it and its facts."""

    desk = InstanceDesk(rows)
    facts = desk.run(data)
    return desk.rows, facts


def after_commands(rows: InstanceRows, *data: BaseModel) -> InstanceRows:
    """The rows once every one of these Commands has committed, in order."""

    desk = InstanceDesk(rows)
    for item in data:
        desk.run(item)
    return desk.rows


def instance_receipt(rows: InstanceRows, facts: tuple[Message, ...]) -> AppendReceipt:
    """What the store returns for the Command that left these rows."""

    return AppendReceipt(
        first_position=LogPosition(rows.log_position - len(facts) + 1),
        last_position=rows.log_position,
        message_ids=tuple(fact.meta.id for fact in facts),
    )


def views(rows: InstanceRows) -> tuple[object, ...]:
    """Everything these rows say, comparable across a restart."""

    return (
        rows.log_position,
        rows.settings,
        rows.setup,
        rows.contexts,
        rows.dashboard_seen,
        rows.plugins,
        rows.gateways,
        rows.webhooks,
        rows.resources,
    )


__all__ = [
    "InstanceDesk",
    "after_commands",
    "instance_receipt",
    "instance_rows",
    "run_command",
    "views",
    "with_views",
]
