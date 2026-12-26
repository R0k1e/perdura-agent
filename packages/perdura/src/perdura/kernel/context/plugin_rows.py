"""The Commands on the Plugins a Context binds, configures and switches off.

A Context's own binding replaces the inherited one, and switching a Plugin off
hides it here and below. An Inference keeps the packages it was admitted with:
binding, releasing or switching off a Plugin applies from the next one on. Only
an upgrade of the Builtins, when the Host starts another release, changes the
configuration of the unfinished Inference, because the old content is gone.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationOutcome, SyscallResult
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.security import (
    SecretLocalDecision,
    substitute_secret_references,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_rows import (
    keep_configuration,
    kept_configuration,
)
from perdura.kernel.context.current_state_records import (
    ContextPluginDisabled as DisabledPlugin,
)
from perdura.kernel.context.declaration_commands import write_secret_decision
from perdura.kernel.context.first_rows import write_first_rows
from perdura.kernel.context.im_setup_rows import require_admitted_setup
from perdura.kernel.context.inference_commands import active_inference
from perdura.kernel.context.models import (
    ContextMetadata,
    ContextPluginConfiguration,
    ContextRecord,
)
from perdura.kernel.context.plugin_commands import (
    CONTEXT_BUILTIN_PLUGINS_UPGRADED,
    CONTEXT_PLUGIN_CONFIGURATION_RELEASED,
    CONTEXT_PLUGIN_CONFIGURED,
    CONTEXT_PLUGIN_DISABLED,
    CONTEXT_PLUGIN_RELEASED,
    BindContextPlugin,
    ConfigureContextPlugin,
    ContextBuiltinPluginsUpgraded,
    ContextBuiltinPluginUpgrade,
    ContextPluginBound,
    ContextPluginConfigurationReleased,
    ContextPluginConfigured,
    ContextPluginDisabled,
    ContextPluginEdit,
    ContextPluginReleased,
    DisableContextPlugin,
    InferenceBuiltinPluginUpgrade,
    ReleaseContextPlugin,
    ReleaseContextPluginConfiguration,
    UpgradeContextBuiltinPlugins,
)
from perdura.kernel.context.resolution import with_builtin_bindings
from perdura.kernel.context.rows import (
    PLUGIN_BINDING,
    PLUGIN_CONFIGURATION,
    PLUGIN_DISABLED,
    ContextTransaction,
    context_record,
)
from perdura.kernel.messaging.definition_publication_names import CONTEXT_PLUGIN_BOUND
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowPage, StoredRow
from perdura.kernel.syscall.commands import OperationEnd, RecordOperation
from perdura.kernel.syscall.operation_rows import record_operation
from perdura.primitive.identities import CommandName, LogPosition, MessageId, PluginName
from perdura.primitive.json import canonical_json
from pydantic import BaseModel

UPGRADE_BUILTIN_PLUGINS = CommandName("context.upgrade_builtin_plugins")
CONFIGURE_PLUGIN = CommandName("context.configure_plugin")
RELEASE_PLUGIN_CONFIGURATION = CommandName("context.release_plugin_configuration")
BIND_PLUGIN = CommandName("context.bind_plugin")
RELEASE_PLUGIN = CommandName("context.release_plugin")
DISABLE_PLUGIN = CommandName("context.disable_plugin")


def _edit(
    tx: ContextTransaction,
    data: ContextPluginEdit,
    *,
    in_any_lifecycle: bool = False,
    revises: bool = True,
) -> None:
    """Check the owner and the revision this was decided on, and count it.

    The revision of a closing or closed Context names its archive, so nothing
    changes it until the Context is reopened.
    """

    context = tx.context
    if (data.context_id, data.expected_revision) != (
        context.context_id,
        context.revision,
    ):
        raise ContextCommandRefused(
            "Context Plugin declaration owner or revision is stale"
        )
    is_open = context.lifecycle is ContextLifecycle.OPEN
    if context.opened_message_id is None or not (is_open or in_any_lifecycle):
        raise ContextCommandRefused("Context is not open for Plugin edits")
    if is_open and revises:
        tx.put(context.model_copy(update={"revision": context.revision + 1}))


def _payload[FactT: BaseModel](model: type[FactT], data: BaseModel) -> FactT:
    return model.model_validate(
        {name: getattr(data, name) for name in model.model_fields}
    )


def bind_plugin(tx: ContextTransaction, data: BindContextPlugin) -> None:
    _edit(tx, data)
    if data.binding.binding_message_id != data.message_id:
        raise ContextCommandRefused(
            "Plugin binding must cite its exact canonical Message"
        )
    tx.delete(tx.get(PLUGIN_DISABLED, str(data.binding.name)))
    tx.put(data.binding)
    tx.fact(
        data.message_id,
        CONTEXT_PLUGIN_BOUND,
        _payload(ContextPluginBound, data),
        at=data.occurred_at,
        source=data.source,
    )


def release_plugin(tx: ContextTransaction, data: ReleaseContextPlugin) -> None:
    """Take the inherited binding again; the own configuration stays."""

    _edit(tx, data)
    tx.delete(
        tx.get(PLUGIN_BINDING, str(data.name)), tx.get(PLUGIN_DISABLED, str(data.name))
    )
    tx.fact(
        data.message_id,
        CONTEXT_PLUGIN_RELEASED,
        _payload(ContextPluginReleased, data),
        at=data.occurred_at,
        source=data.source,
    )


def disable_plugin(tx: ContextTransaction, data: DisableContextPlugin) -> None:
    """Hide the Plugin here and below; the own configuration stays."""

    _edit(tx, data)
    tx.delete(tx.get(PLUGIN_BINDING, str(data.name)))
    tx.put(DisabledPlugin(name=data.name))
    tx.fact(
        data.message_id,
        CONTEXT_PLUGIN_DISABLED,
        _payload(ContextPluginDisabled, data),
        at=data.occurred_at,
        source=data.source,
    )


def release_configuration(
    tx: ContextTransaction, data: ReleaseContextPluginConfiguration
) -> None:
    _edit(tx, data)
    tx.delete(tx.get(PLUGIN_CONFIGURATION, str(data.name)))
    tx.fact(
        data.message_id,
        CONTEXT_PLUGIN_CONFIGURATION_RELEASED,
        _payload(ContextPluginConfigurationReleased, data),
        at=data.occurred_at,
        source=data.source,
    )


def configure_plugin(tx: ContextTransaction, data: ConfigureContextPlugin) -> None:
    """Write a configuration and the secrets prepared for it."""

    _edit(tx, data)
    if data.configuration.configuration_message_id != data.message_id:
        raise ContextCommandRefused(
            "Plugin configuration must cite its canonical Message"
        )
    _write_prepared_secrets(tx, data)
    tx.put(data.configuration)
    tx.fact(
        data.message_id,
        CONTEXT_PLUGIN_CONFIGURED,
        _payload(ContextPluginConfigured, data),
        at=data.occurred_at,
        source=data.source,
    )


def _write_prepared_secrets(
    tx: ContextTransaction, data: ConfigureContextPlugin
) -> None:
    referenced: set[str] = set()

    def observe(name: str) -> str:
        referenced.add(name)
        return name

    # The one reference grammar, read without the secrets themselves.
    substitute_secret_references(data.configuration.config.values, resolve=observe)
    changes = data.secret_changes
    if len({change.name for change in changes}) != len(changes):
        raise ContextCommandRefused("Plugin configuration repeats a prepared secret")
    for change in changes:
        if (
            change.context_id != data.context_id
            or change.expected_revision != data.expected_revision
            or change.decision is not SecretLocalDecision.BIND
            or change.name not in referenced
        ):
            raise ContextCommandRefused(
                "Plugin prepared secrets require the exact owner, revision, "
                "bind decision and referenced name"
            )
        write_secret_decision(tx, change)


def upgrade_builtins(
    tx: ContextTransaction, data: UpgradeContextBuiltinPlugins
) -> None:
    """Move what the running release replaced or no longer ships.

    It was decided on one exact state of this Context and is refused on any
    other.
    """

    _edit(tx, data, in_any_lifecycle=True, revises=data.changes_declarations)
    if data.expected_log_position != tx.start_position:
        raise ContextCommandRefused("Builtin Plugin upgrade log position is stale")
    names = (
        *(item.old_binding.name for item in data.upgrades),
        *(item.name for item in data.releases),
        *(item.name for item in data.inherited_configurations),
    )
    if len(names) != len(frozenset(names)):
        raise ContextCommandRefused("Builtin Plugin upgrade repeats a Plugin name")
    for configuration in data.inherited_configurations:
        _repin_inherited(tx, configuration, data.message_id)
    for item in data.upgrades:
        _upgrade(tx, item, data.message_id)
    for released in data.releases:
        if tx.get(PLUGIN_BINDING, str(released.name)) != released:
            raise ContextCommandRefused(
                "Builtin Plugin release does not match its exact binding"
            )
        tx.delete(released, tx.get(PLUGIN_CONFIGURATION, str(released.name)))
    if data.runs:
        raise ContextCommandRefused(
            "Builtin Plugin upgrade requires distinct unfinished Runs"
        )
    if data.inference is not None:
        _upgrade_inference(tx, data.inference, data.message_id)
    tx.fact(
        data.message_id,
        CONTEXT_BUILTIN_PLUGINS_UPGRADED,
        _payload(ContextBuiltinPluginsUpgraded, data),
        at=data.occurred_at,
        source=data.source,
    )


def _repin_inherited(
    tx: ContextTransaction,
    replacement: ContextPluginConfiguration,
    message_id: MessageId,
) -> None:
    """Move a configuration to the new content of a Plugin bound above."""

    name = str(replacement.name)
    bound = tx.get(PLUGIN_BINDING, name)
    previous = tx.get(PLUGIN_CONFIGURATION, name)
    if (
        (
            bound is not None
            and bound.content_digest != replacement.config.content_digest
        )
        or tx.get(PLUGIN_DISABLED, name) is not None
        or previous is None
        or previous.config.content_digest == replacement.config.content_digest
        or not _same_but_repinned(previous, replacement, message_id)
    ):
        raise ContextCommandRefused(
            "Inherited Builtin upgrade must preserve its exact configuration"
        )
    tx.put(replacement)


def _upgrade(
    tx: ContextTransaction, item: ContextBuiltinPluginUpgrade, message_id: MessageId
) -> None:
    """Replace one own binding, and move its configuration if it is accepted."""

    old, new, replacement = item.old_binding, item.new_binding, item.configuration
    if (
        tx.get(PLUGIN_BINDING, str(old.name)) != old
        or new.name != old.name
        or new.binding_message_id != message_id
        or (new.version, new.content_digest) == (old.version, old.content_digest)
    ):
        raise ContextCommandRefused(
            "Builtin Plugin upgrade does not match its exact preview"
        )
    previous = tx.get(PLUGIN_CONFIGURATION, str(old.name))
    if previous is None:
        if replacement is not None:
            raise ContextCommandRefused(
                "Builtin Plugin upgrade cannot add configuration"
            )
    elif replacement is None:
        if item.refusal is None and previous.config.content_digest == (
            old.content_digest
        ):
            raise ContextCommandRefused(
                "Builtin Plugin upgrade must state why it leaves a configuration"
            )
    elif (
        item.refusal is not None
        or replacement.config.content_digest != new.content_digest
        or not _same_but_repinned(previous, replacement, message_id)
    ):
        raise ContextCommandRefused(
            "Builtin Plugin upgrade must preserve its exact configuration"
        )
    tx.put(new)
    if replacement is not None:
        tx.put(replacement)


def _same_but_repinned(
    previous: ContextPluginConfiguration,
    replacement: ContextPluginConfiguration,
    message_id: MessageId,
) -> bool:
    return (
        replacement.name == previous.name
        and replacement.configuration_message_id == message_id
        and canonical_json(replacement.config.values)
        == canonical_json(previous.config.values)
        and replacement.config.removals == previous.config.removals
        and replacement.credential_admissions == previous.credential_admissions
    )


def _upgrade_inference(
    tx: ContextTransaction,
    upgrade: InferenceBuiltinPluginUpgrade,
    message_id: MessageId,
) -> None:
    """Give the unfinished Inference the Builtins of the running release.

    Its new configuration is kept beside the admitted one, which the fact of
    its admission still names.
    """

    active = active_inference(tx)
    if active is None or active.origin.operation_id != upgrade.inference_id:
        raise ContextCommandRefused(
            "Builtin Plugin upgrade requires the unfinished Inference"
        )
    configuration = kept_configuration(tx, active.configuration_ref)
    bound: dict[PluginName, PluginBinding] = {
        plugin.name: plugin.binding
        for plugin in configuration.plugins
        if plugin.binding is not None
    }
    replaced = (*(item.old_binding for item in upgrade.upgrades), *upgrade.releases)
    if (
        len({binding.name for binding in replaced}) != len(replaced)
        or any(bound.get(binding.name) != binding for binding in replaced)
        or any(
            item.new_binding.name != item.old_binding.name
            or item.new_binding.binding_message_id != message_id
            for item in upgrade.upgrades
        )
    ):
        raise ContextCommandRefused(
            "Run Builtin upgrade does not match its exact bindings"
        )
    changed = with_builtin_bindings(
        configuration,
        replacements={item.old_binding: item.new_binding for item in upgrade.upgrades},
        released=frozenset(binding.name for binding in upgrade.releases),
    )
    reference = keep_configuration(tx, changed)
    tx.put(active.model_copy(update={"configuration_ref": reference}))


def configure(tx: ContextTransaction, data: ConfigureContextPlugin) -> None:
    """Configure, and end the account setup this completes with it."""

    configure_plugin(tx, data)
    setup_id = data.lifecycle_operation_id
    if setup_id is None:
        return
    require_admitted_setup(tx, data, setup_id)
    completes = derive_downstream_command_id(
        data.message_id, CommandName("context.configure_plugin.complete_im_setup")
    )
    record_operation(
        tx,
        RecordOperation(
            operation_id=setup_id,
            occurred_at=data.occurred_at,
            end=OperationEnd(
                outcome=OperationOutcome.SUCCEEDED, result=SyscallResult(value={})
            ),
            end_message_id=derive_message_id(completes, 0),
        ),
    )


type DeclaredPluginEdit = (
    BindContextPlugin
    | ConfigureContextPlugin
    | ReleaseContextPlugin
    | DisableContextPlugin
)


def record_after(record: ContextRecord, data: DeclaredPluginEdit) -> ContextRecord:
    """What the Context would declare after this Command, which stores nothing.

    The Command itself runs, on rows that hold only what the record says.
    """

    tx = ContextTransaction(_DraftRows(), LogPosition(0))
    write_first_rows(
        tx,
        ContextMetadata.model_validate(
            record.model_dump(mode="python", exclude={"declarations"})
        ),
        record.declarations,
    )
    if isinstance(data, BindContextPlugin):
        bind_plugin(tx, data)
    elif isinstance(data, ConfigureContextPlugin):
        configure_plugin(tx, data)
    elif isinstance(data, ReleaseContextPlugin):
        release_plugin(tx, data)
    else:
        disable_plugin(tx, data)
    return context_record(tx)


class _DraftRows:
    """The few rows of one Context's declarations, in memory."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], StoredRow] = {}
        self._put = 0

    def get(self, kind: str, key: str) -> StoredRow | None:
        return self._rows.get((kind, key))

    def named(self, kind: str, keys: Sequence[str]) -> Iterable[StoredRow]:
        return tuple(row for key in keys if (row := self.get(kind, key)) is not None)

    def select(self, kind: str, page: RowPage) -> Iterable[StoredRow]:
        if page != RowPage():
            raise ValueError("Declarations are read whole")
        return tuple(row for row in self._rows.values() if row.kind == kind)

    def select_kinds(self, kinds: tuple[str, ...]) -> Iterable[StoredRow]:
        wanted = frozenset(kinds)
        return tuple(row for row in self._rows.values() if row.kind in wanted)

    def kinds(self) -> Iterable[str]:
        return {row.kind for row in self._rows.values()}

    def values(self, kind: str, lookup: str) -> Iterable[str]:
        raise ValueError("Declarations are read whole")

    def identities(self, kind: str) -> Iterable[str]:
        raise ValueError("Declarations are read whole")

    def count(self, kind: str, lookup: tuple[str, str], after: int) -> int:
        raise ValueError("Declarations are read whole")

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterable[tuple[int, str]]:
        raise ValueError("Declarations are read whole")

    def lookups(self, kind: str, number: int) -> Iterable[tuple[str, str]]:
        raise ValueError("Declarations are read whole")

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        held = self._rows.get((kind, key))
        self._put += 1
        number = self._put if held is None else held.number
        self._rows[kind, key] = StoredRow(number, kind, key, body)

    def delete(self, kind: str, key: str) -> None:
        self._rows.pop((kind, key), None)


PLUGIN_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    UPGRADE_BUILTIN_PLUGINS: row_command(
        UpgradeContextBuiltinPlugins, upgrade_builtins
    ),
    CONFIGURE_PLUGIN: row_command(ConfigureContextPlugin, configure),
    RELEASE_PLUGIN_CONFIGURATION: row_command(
        ReleaseContextPluginConfiguration, release_configuration
    ),
    BIND_PLUGIN: row_command(BindContextPlugin, bind_plugin),
    RELEASE_PLUGIN: row_command(ReleaseContextPlugin, release_plugin),
    DISABLE_PLUGIN: row_command(DisableContextPlugin, disable_plugin),
}


__all__ = [
    "BIND_PLUGIN",
    "CONFIGURE_PLUGIN",
    "DISABLE_PLUGIN",
    "PLUGIN_COMMANDS",
    "RELEASE_PLUGIN",
    "RELEASE_PLUGIN_CONFIGURATION",
    "UPGRADE_BUILTIN_PLUGINS",
    "record_after",
]
