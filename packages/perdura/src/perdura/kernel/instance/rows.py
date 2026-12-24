"""The kinds of Instance object, the reads over them, and the transaction.

`InstanceRows` reads the rows as the views the product uses. It reads either
what one Command's transaction holds now, or the copy of the last commit that
the Instance owner holds for its readers.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import cached_property
from typing import Protocol, runtime_checkable

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.email import EmailBinding, EmailConnection
from perdura.abi.plugin.gateway import GatewayProfile, GatewaySession
from perdura.abi.plugin.gateway_profile_generation import (
    GatewayProfileRuntimeFailure,
    GatewayProfileRuntimeReady,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextDirectoryRecord,
    ContextTombstone,
    directory_record_context_id,
)
from perdura.kernel.instance.dashboard_seen import (
    DashboardSeenRecord,
    InstanceDashboardSeenState,
)
from perdura.kernel.instance.gateways import InstanceGatewayState
from perdura.kernel.instance.im_discovery_models import IMDiscoveryRecord
from perdura.kernel.instance.plugin_catalog import (
    PluginCatalogPackage,
    RefusedPluginCatalogPackage,
    StoredPluginCatalogPackage,
)
from perdura.kernel.instance.plugins import (
    InstancePluginActivation,
    InstancePluginConfiguration,
    InstancePluginSelection,
    InstancePluginState,
    RefusedInstancePluginConfiguration,
    StoredInstancePluginConfiguration,
)
from perdura.kernel.instance.settings_models import (
    InstanceModelRecord,
    InstanceSecretBinding,
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.kernel.instance.setup import InstanceSetupState
from perdura.kernel.instance.webhook_delivery_state import WebhookDeliveryRecord
from perdura.kernel.instance.webhooks import InstanceWebhookState, WebhookEndpointRecord
from perdura.kernel.messaging.rows import (
    KindTable,
    RowKind,
    RowReader,
    RowStore,
    Transaction,
    row_key,
)
from perdura.kernel.resource.models import ResourceRecord, ResourceScope, ResourceState
from perdura.primitive.identities import (
    InstanceId,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel

LOCAL_INSTANCE_ID = InstanceId("local")
_EMPTY = LogPosition(0)


CONTEXT = RowKind[ContextDirectoryEntry | ContextTombstone](
    "context_entry",
    (ContextDirectoryEntry, ContextTombstone),
    lambda row: (str(directory_record_context_id(row)),),
    annotation=ContextDirectoryRecord,
)
SETUP = RowKind("setup", (InstanceSetupState,), lambda _row: ("singleton",))
SETTINGS = RowKind("settings", (InstanceSettingsState,), lambda _row: ("singleton",))
MODEL = RowKind("model", (InstanceModelRecord,), lambda row: (row.model_id,))
SECRET_BINDING = RowKind(
    "secret_binding", (InstanceSecretBinding,), lambda row: (str(row.name),)
)
DASHBOARD_SEEN = RowKind(
    "dashboard_seen",
    (DashboardSeenRecord,),
    lambda row: (row.kind.value, str(row.context_id), row.subject),
)
# A stored manifest the running build rejects refuses only its package
# (PLUGIN-PACKAGE-REFUSAL-001), never the Instance store.
PLUGIN_PACKAGE = RowKind[PluginCatalogPackage | RefusedPluginCatalogPackage](
    "package",
    (PluginCatalogPackage, RefusedPluginCatalogPackage),
    lambda row: (str(row.name), str(row.version)),
    annotation=StoredPluginCatalogPackage,
)
PLUGIN_BINDING = RowKind("binding", (PluginBinding,), lambda row: (str(row.name),))
PLUGIN_CONFIGURATION = RowKind[
    InstancePluginConfiguration | RefusedInstancePluginConfiguration
](
    "configuration",
    (InstancePluginConfiguration, RefusedInstancePluginConfiguration),
    lambda row: (str(row.name),),
    annotation=StoredInstancePluginConfiguration,
)
PLUGIN_SELECTION = RowKind(
    "selection",
    (InstancePluginSelection,),
    lambda row: (row.slot.value,),
)
PLUGIN_ACTIVATION = RowKind(
    "activation",
    (InstancePluginActivation,),
    lambda row: (str(row.name),),
)
IM_DISCOVERY = RowKind(
    "im_discovery",
    (IMDiscoveryRecord,),
    lambda row: (str(row.header.source_key),),
)
GATEWAY_PROFILE = RowKind(
    "gateway_profile", (GatewayProfile,), lambda row: (str(row.profile_id),)
)
GATEWAY_SESSION = RowKind(
    "gateway_session", (GatewaySession,), lambda row: (str(row.session_id),)
)
GATEWAY_RUNTIME_FAILURE = RowKind(
    "gateway_runtime_failure",
    (GatewayProfileRuntimeFailure,),
    lambda row: (str(row.profile_id),),
)
GATEWAY_RUNTIME_READY = RowKind(
    "gateway_runtime_ready",
    (GatewayProfileRuntimeReady,),
    lambda row: (str(row.profile_id),),
)
EMAIL_CONNECTION = RowKind(
    "email_connection", (EmailConnection,), lambda row: (str(row.connection_id),)
)
EMAIL_BINDING = RowKind(
    "email_binding", (EmailBinding,), lambda row: (str(row.binding_id),)
)
WEBHOOK_ENDPOINT = RowKind(
    "webhook_endpoint",
    (WebhookEndpointRecord,),
    lambda row: (str(row.config.endpoint_id),),
)
WEBHOOK_DELIVERY = RowKind(
    "webhook_delivery",
    (WebhookDeliveryRecord,),
    lambda row: (str(row.received_message_id),),
)
RESOURCE = RowKind("resource", (ResourceRecord,), lambda row: (str(row.resource_id),))

INSTANCE_KINDS = KindTable(
    CONTEXT,
    SETUP,
    SETTINGS,
    MODEL,
    SECRET_BINDING,
    DASHBOARD_SEEN,
    PLUGIN_PACKAGE,
    PLUGIN_BINDING,
    PLUGIN_CONFIGURATION,
    PLUGIN_SELECTION,
    PLUGIN_ACTIVATION,
    IM_DISCOVERY,
    GATEWAY_PROFILE,
    GATEWAY_SESSION,
    GATEWAY_RUNTIME_FAILURE,
    GATEWAY_RUNTIME_READY,
    EMAIL_CONNECTION,
    EMAIL_BINDING,
    WEBHOOK_ENDPOINT,
    WEBHOOK_DELIVERY,
    RESOURCE,
)


class _Rows(Protocol):
    def get[RowT: BaseModel](self, kind: RowKind[RowT], *key: str) -> RowT | None: ...

    def all[RowT: BaseModel](self, kind: RowKind[RowT]) -> tuple[RowT, ...]: ...


class HeldRows:
    """A copy of every row, in the order each was first put. It never changes."""

    def __init__(self, rows: Mapping[str, Mapping[str, BaseModel]]) -> None:
        self._rows = rows

    @classmethod
    def of(cls, *objects: BaseModel) -> HeldRows:
        rows: dict[str, dict[str, BaseModel]] = {}
        for item in objects:
            kind = INSTANCE_KINDS.of(item)
            rows.setdefault(kind.name, {})[kind.key(item)] = item
        return cls(rows)

    def get[RowT: BaseModel](self, kind: RowKind[RowT], *key: str) -> RowT | None:
        row = self._rows.get(kind.name, {}).get(row_key(*key))
        return row if isinstance(row, kind.models) else None

    def all[RowT: BaseModel](self, kind: RowKind[RowT]) -> tuple[RowT, ...]:
        rows = self._rows.get(kind.name, {}).values()
        return tuple(row for row in rows if isinstance(row, kind.models))

    def after(self, changes: Mapping[tuple[str, str], BaseModel | None]) -> HeldRows:
        rows = {kind: dict(held) for kind, held in self._rows.items()}
        for (kind, key), row in changes.items():
            if row is None:
                del rows[kind][key]
            else:
                rows.setdefault(kind, {})[key] = row
        return HeldRows(rows)


class InstanceRows:
    """The Instance's objects at one position, as the views the product reads.

    `host_timezone` is the zone of the Host, used only while no zone was set;
    it is never stored.
    """

    def __init__(
        self,
        rows: _Rows | None = None,
        *,
        log_position: LogPosition = _EMPTY,
        host_timezone: str | None = None,
    ) -> None:
        self._rows = HeldRows({}) if rows is None else rows
        self.log_position = log_position
        self.host_timezone = host_timezone

    @classmethod
    def read(
        cls, store: RowStore, position: LogPosition, *, host_timezone: str | None
    ) -> InstanceRows:
        """Hold every stored row, once each object they make reads.

        A row its kind does not accept, a kind this build does not know, or
        rows that contradict one another refuse the store.
        """

        for name in store.kinds():
            INSTANCE_KINDS.named(name)
        reader = RowReader(store)
        held = HeldRows.of(
            *(row for kind in INSTANCE_KINDS for row in reader.all(kind))
        )
        rows = cls(held, log_position=position, host_timezone=host_timezone)
        _ = (rows.setup, rows.settings, rows.contexts, rows.dashboard_seen)
        _ = (rows.plugins, rows.gateways, rows.webhooks, rows.resources)
        return rows

    def after(self, tx: InstanceTransaction) -> InstanceRows:
        """These held rows once one Command has committed."""

        if not isinstance(self._rows, HeldRows):
            raise ValueError("Only the held copy of the rows follows a commit")
        return InstanceRows(
            self._rows.after(tx.changes),
            log_position=LogPosition(tx.start_position + len(tx.facts)),
            host_timezone=self.host_timezone,
        )

    def _sorted[RowT: BaseModel](self, kind: RowKind[RowT]) -> tuple[RowT, ...]:
        return tuple(sorted(self._rows.all(kind), key=kind.key))

    @cached_property
    def setup(self) -> InstanceSetupState:
        return self._rows.get(SETUP, "singleton") or InstanceSetupState()

    @cached_property
    def settings(self) -> InstanceSettingsState:
        stored = self._rows.get(SETTINGS, "singleton") or InstanceSettingsState()
        return InstanceSettingsState.model_validate(
            {
                **dict(stored),
                "user_timezone": stored.user_timezone or self.host_timezone,
                "models": self._sorted(MODEL),
                "secret_bindings": self._sorted(SECRET_BINDING),
            }
        )

    @cached_property
    def contexts(self) -> ContextDirectory:
        return ContextDirectory.of(self._rows.all(CONTEXT))

    @cached_property
    def dashboard_seen(self) -> InstanceDashboardSeenState:
        return InstanceDashboardSeenState(records=self._sorted(DASHBOARD_SEEN))

    @cached_property
    def plugins(self) -> InstancePluginState:
        packages = self._rows.all(PLUGIN_PACKAGE)
        configurations = self._rows.all(PLUGIN_CONFIGURATION)
        return InstancePluginState(
            packages=tuple(
                row for row in packages if isinstance(row, PluginCatalogPackage)
            ),
            refused_packages=tuple(
                row for row in packages if isinstance(row, RefusedPluginCatalogPackage)
            ),
            bindings=self._rows.all(PLUGIN_BINDING),
            configurations=tuple(
                row
                for row in configurations
                if isinstance(row, InstancePluginConfiguration)
            ),
            refused_configurations=tuple(
                row
                for row in configurations
                if isinstance(row, RefusedInstancePluginConfiguration)
            ),
            selections=self._rows.all(PLUGIN_SELECTION),
            activations=self._rows.all(PLUGIN_ACTIVATION),
        )

    @cached_property
    def gateways(self) -> InstanceGatewayState:
        return InstanceGatewayState(
            profiles=self._sorted(GATEWAY_PROFILE),
            sessions=self._sorted(GATEWAY_SESSION),
            email_connections=self._sorted(EMAIL_CONNECTION),
            email_bindings=self._sorted(EMAIL_BINDING),
            runtime_failures=self._sorted(GATEWAY_RUNTIME_FAILURE),
            runtime_ready=self._sorted(GATEWAY_RUNTIME_READY),
            im_discoveries=self._rows.all(IM_DISCOVERY),
        )

    @cached_property
    def webhooks(self) -> InstanceWebhookState:
        return InstanceWebhookState(
            endpoints=self._sorted(WEBHOOK_ENDPOINT),
            deliveries=self._sorted(WEBHOOK_DELIVERY),
        )

    @cached_property
    def resources(self) -> ResourceState:
        return ResourceState(
            scope=ResourceScope.INSTANCE, records=self._sorted(RESOURCE)
        )


@runtime_checkable
class InstanceCommandData(Protocol):
    """What every Instance Command's data says about the facts it appends."""

    @property
    def message_id(self) -> MessageId: ...

    @property
    def occurred_at(self) -> OccurredAt: ...


class InstanceTransaction(Transaction):
    """One Instance Command's reads and writes."""

    kinds = INSTANCE_KINDS

    def __init__(
        self,
        store: RowStore,
        position: LogPosition,
        data: BaseModel,
        *,
        verify_resource: Callable[[ResourceRecord], bool],
        host_timezone: str | None = None,
    ) -> None:
        super().__init__(store, position)
        if not isinstance(data, InstanceCommandData):
            raise TypeError("An Instance Command names its Message and its time")
        self.message_id = data.message_id
        self.occurred_at = data.occurred_at
        self.verify_resource = verify_resource
        self._host_timezone = host_timezone

    @property
    def rows(self) -> InstanceRows:
        """The views over what this transaction holds now."""

        return InstanceRows(
            self, log_position=self.start_position, host_timezone=self._host_timezone
        )

    def put_settings(self, settings: InstanceSettingsState) -> None:
        """Store the settings, each model as its own row.

        A zone is stored only when it was set, so an Instance that set none
        follows the Host it runs on.
        """

        kept = {model.model_id for model in settings.models}
        self.delete(*(row for row in self.all(MODEL) if row.model_id not in kept))
        self.put(*settings.models)
        zone_was_set = InstanceSettingField.USER_TIMEZONE in settings.explicit_fields
        self.put(
            settings.model_copy(
                update={
                    "user_timezone": settings.user_timezone if zone_was_set else None,
                    "models": (),
                    "secret_bindings": (),
                }
            )
        )

    def fact(
        self,
        name: MessageName,
        payload: BaseModel,
        *,
        message_id: MessageId | None = None,
        component: str = "actor:backend",
        authority: MessageAuthority = MessageAuthority.RUNTIME,
        caused_by: MessageId | None = None,
    ) -> None:
        """Append one fact, in the order the Command states them."""

        self.append(
            Message(
                meta=MessageMeta(
                    id=self.message_id if message_id is None else message_id,
                    name=name,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=authority,
                        component_id=RuntimeComponentId(component),
                    ),
                    at=self.occurred_at,
                    caused_by=caused_by,
                ),
                data=payload,
            )
        )


__all__ = [
    "INSTANCE_KINDS",
    "LOCAL_INSTANCE_ID",
    "HeldRows",
    "InstanceRows",
    "InstanceTransaction",
]
