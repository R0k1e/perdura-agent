"""Plugins are bound, configured, switched off and upgraded, one Command each."""

from pathlib import Path

import pytest
from helpers.context_store import (
    CONTEXT,
    SOURCE,
    ContextStore,
    open_context_store,
)
from helpers.conversation_rows import code_call, code_claim
from helpers.row_commands import commit, refuse
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.security import (
    SecretLocalDecision,
    SecretName,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.configuration_rows import (
    keep_configuration,
    kept_configuration,
)
from perdura.kernel.context.models import ContextPluginConfiguration
from perdura.kernel.context.plugin_commands import (
    BindContextPlugin,
    ConfigureContextPlugin,
    ContextBuiltinPluginUpgrade,
    DisableContextPlugin,
    InferenceBuiltinPluginUpgrade,
    ReleaseContextPlugin,
    ReleaseContextPluginConfiguration,
    RunBuiltinReplacement,
    UpgradeContextBuiltinPlugins,
)
from perdura.kernel.context.plugin_rows import (
    BIND_PLUGIN,
    CONFIGURE_PLUGIN,
    DISABLE_PLUGIN,
    RELEASE_PLUGIN,
    RELEASE_PLUGIN_CONFIGURATION,
    UPGRADE_BUILTIN_PLUGINS,
    plugin_commands,
)
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import (
    CONFIGURATION,
    INFERENCE,
    OPERATION,
    PLUGIN_BINDING,
    PLUGIN_CONFIGURATION,
    PLUGIN_DISABLED,
    SECRET_BINDING,
    ContextTransaction,
    context_of,
    context_record,
)
from perdura.kernel.context.security_commands import ContextSecretChanged
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.syscall.commands import RecordSyscallSuccess
from perdura.primitive.identities import (
    CommandId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    SecretRevision,
)
from pydantic import BaseModel

_IM = PluginName("im")
_OLD, _NEW = "a" * 64, "b" * 64


def _ends_operation(tx: ContextTransaction, data: RecordSyscallSuccess) -> None:
    """The operation line records an end; here only its row shows it."""

    held = tx.get(OPERATION, str(data.operation_id))
    assert held is not None
    tx.put(
        held.model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.SUCCEEDED,
                "terminal_message_id": data.message_id,
                "terminal_at": data.occurred_at,
                "result": data.result,
            }
        )
    )


_COMMANDS = plugin_commands(_ends_operation)


def _binding(name: str, *, digest: str = _OLD, message: str = "bound") -> PluginBinding:
    return PluginBinding(
        name=PluginName(name),
        version=PluginVersion("0.1.0"),
        content_digest=PluginContentDigest(digest),
        binding_message_id=MessageId(message),
    )


def _configured(
    name: str = "im",
    *,
    digest: str = _OLD,
    message: str = "configured",
    values: dict[str, object] | None = None,
) -> ContextPluginConfiguration:
    return ContextPluginConfiguration(
        name=PluginName(name),
        config=ValidatedPluginConfig.model_validate(
            {"content_digest": digest, "values": values or {"region": "eu"}}
        ),
        configuration_message_id=MessageId(message),
    )


def _edit[EditT: BaseModel](
    model: type[EditT], message: str, revision: int, **fields: object
) -> EditT:
    return model.model_validate(
        {
            "context_id": CONTEXT,
            "expected_revision": revision,
            "message_id": MessageId(message),
            "occurred_at": OccurredAt(2.0),
            "source": SOURCE,
            **fields,
        }
    )


def _plugins(rows: RowReader) -> tuple[int, list[str], list[str], list[str]]:
    """The revision, and what is bound, configured and switched off."""

    return (
        context_of(rows).revision,
        [str(row.content_digest) for row in rows.all(PLUGIN_BINDING)],
        [str(row.name) for row in rows.all(PLUGIN_CONFIGURATION)],
        [str(row.name) for row in rows.all(PLUGIN_DISABLED)],
    )


async def test_a_plugin_is_bound_switched_off_and_inherited_again(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db", _configured())

    assert await commit(
        store,
        _COMMANDS,
        BIND_PLUGIN,
        _edit(BindContextPlugin, "bound", 0, binding=_binding("im")),
        command_id="bind",
    ) == ("context.plugin_bound",)
    assert await store.read(_plugins) == (1, [_OLD], ["im"], [])

    assert await commit(
        store,
        _COMMANDS,
        DISABLE_PLUGIN,
        _edit(DisableContextPlugin, "disabled", 1, name=_IM),
        command_id="disable",
    ) == ("context.plugin_disabled",)
    assert await store.read(_plugins) == (2, [], ["im"], ["im"])

    rebound = _binding("im", digest=_NEW, message="rebound")
    await store.run(
        _COMMANDS,
        BIND_PLUGIN,
        _edit(BindContextPlugin, "rebound", 2, binding=rebound),
        command_id="rebind",
    )
    assert await store.read(_plugins) == (3, [_NEW], ["im"], [])

    assert await commit(
        store,
        _COMMANDS,
        RELEASE_PLUGIN,
        _edit(ReleaseContextPlugin, "released", 3, name=_IM),
        command_id="release",
    ) == ("context.plugin_released",)
    assert await store.read(_plugins) == (4, [], ["im"], [])

    assert await commit(
        store,
        _COMMANDS,
        RELEASE_PLUGIN_CONFIGURATION,
        _edit(ReleaseContextPluginConfiguration, "unconfigured", 4, name=_IM),
        command_id="unconfigure",
    ) == ("context.plugin_configuration_released",)
    assert await store.read(_plugins) == (5, [], [], [])
    await store.log.close()


async def test_an_edit_needs_the_open_context_at_its_revision(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")

    def edits(revision: int) -> tuple[tuple[object, BaseModel], ...]:
        return (
            (
                BIND_PLUGIN,
                _edit(BindContextPlugin, "bound", revision, binding=_binding("im")),
            ),
            (RELEASE_PLUGIN, _edit(ReleaseContextPlugin, "x", revision, name=_IM)),
            (DISABLE_PLUGIN, _edit(DisableContextPlugin, "x", revision, name=_IM)),
            (
                CONFIGURE_PLUGIN,
                _edit(
                    ConfigureContextPlugin,
                    "configured",
                    revision,
                    configuration=_configured(),
                ),
            ),
            (
                RELEASE_PLUGIN_CONFIGURATION,
                _edit(ReleaseContextPluginConfiguration, "x", revision, name=_IM),
            ),
        )

    for name, data in edits(3):
        await refuse(
            store,
            _COMMANDS,
            name,
            data,
            error=ContextCommandRefused,
            match="owner or revision is stale",
        )
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    for name, data in edits(0):
        await refuse(
            store,
            _COMMANDS,
            name,
            data,
            error=ContextCommandRefused,
            match="not open for Plugin edits",
        )
    await store.log.close()


async def test_binding_and_configuration_cite_their_own_fact(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")

    await refuse(
        store,
        _COMMANDS,
        BIND_PLUGIN,
        _edit(BindContextPlugin, "other", 0, binding=_binding("im")),
        error=ContextCommandRefused,
        match="binding must cite its exact canonical Message",
    )
    await refuse(
        store,
        _COMMANDS,
        CONFIGURE_PLUGIN,
        _edit(ConfigureContextPlugin, "other", 0, configuration=_configured()),
        error=ContextCommandRefused,
        match="configuration must cite its canonical Message",
    )
    await store.log.close()


def _secret(name: str, *, revision: int = 0) -> ContextSecretChanged:
    return ContextSecretChanged(
        context_id=CONTEXT,
        expected_revision=revision,
        name=SecretName(name),
        decision=SecretLocalDecision.BIND,
        binding=InstanceSecretBinding(
            binding_identity=derive_secret_binding_id(
                CommandId(f"prepares-{name}"), SecretName(name)
            ),
            name=SecretName(name),
            revision=SecretRevision("1"),
        ),
    )


async def test_a_configuration_brings_the_secrets_it_names(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db")

    def configures(*changes: ContextSecretChanged) -> ConfigureContextPlugin:
        return _edit(
            ConfigureContextPlugin,
            "configured",
            0,
            configuration=_configured(
                values={"authorization": "Bearer ${perdura.secret:token}"}
            ),
            secret_changes=changes,
        )

    for data, match in (
        (configures(_secret("token"), _secret("token")), "repeats a prepared secret"),
        (configures(_secret("other")), "referenced name"),
        (configures(_secret("token", revision=2)), "exact owner, revision"),
    ):
        await refuse(
            store,
            _COMMANDS,
            CONFIGURE_PLUGIN,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    assert await commit(
        store,
        _COMMANDS,
        CONFIGURE_PLUGIN,
        configures(_secret("token")),
        command_id="configure",
    ) == ("context.plugin_configured",)
    assert await store.read(_plugins) == (1, [], ["im"], [])
    assert await store.read(lambda rows: len(rows.all(SECRET_BINDING))) == 1
    await store.log.close()


def _account(name: str, *, digest: str = _OLD, session: str = "session"):
    return _edit(
        ConfigureContextPlugin,
        "configured",
        0,
        configuration=_configured(
            "comms.example",
            digest=digest,
            values=IMPluginConfig.model_validate(
                {"profiles": ({"name": name, "enabled": True},)}
            ).model_dump(mode="json"),
        ),
        lifecycle_operation_id=OperationId("call-setup"),
        lifecycle_session_id=session,
    )


async def test_an_account_and_the_end_of_its_setup_are_one_commit(
    tmp_path: Path,
) -> None:
    begin = code_call("begin", "im.setup.begin", {"scope": "context", "name": "main"})
    setup = code_call(
        "setup",
        "im.setup.lifecycle",
        {
            "kind": "im_setup_lifecycle",
            "session_id": "session",
            "name": "main",
            "source_operation_id": "call-begin",
            "provider_binding": {"name": "comms.example", "content_digest": _OLD},
        },
    ).model_copy(
        update={
            "origin": begin.origin,
            "host_handle_source_operation_id": begin.operation_id,
        }
    )

    def of_the_tool(row):
        request = row.request.model_copy(
            update={"tool_name": "comms.example.setup.begin"}
        )
        return row.model_copy(update={"request": request})

    store = await open_context_store(
        tmp_path / "domain.db", of_the_tool(begin), of_the_tool(setup)
    )

    for data, match in (
        (_account("main", session="other"), "exact executing setup lifecycle"),
        (_account("other"), "admitted profile identity"),
        (_account("main", digest=_NEW), "admitted provider binding"),
    ):
        await refuse(
            store,
            _COMMANDS,
            CONFIGURE_PLUGIN,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await commit(
        store, _COMMANDS, CONFIGURE_PLUGIN, _account("main"), command_id="configure"
    )
    ended = await store.read(lambda rows: rows.get(OPERATION, "call-setup"))
    assert ended is not None and ended.outcome is OperationOutcome.SUCCEEDED
    assert await store.read(_plugins) == (1, [], ["comms.example"], [])

    # The session has ended: it writes no second account.
    await refuse(
        store,
        _COMMANDS,
        CONFIGURE_PLUGIN,
        _account("main").model_copy(update={"expected_revision": 1}),
        error=ContextCommandRefused,
        match="exact executing setup lifecycle",
    )
    await store.log.close()


async def _position(store: ContextStore) -> LogPosition:
    return await store.log.read_rows(lambda _rows, position: position)


def _replaces(
    configuration: ContextPluginConfiguration | None, refusal: str | None = None
) -> ContextBuiltinPluginUpgrade:
    return ContextBuiltinPluginUpgrade(
        old_binding=_binding("im"),
        new_binding=_binding("im", digest=_NEW, message="upgraded"),
        configuration=configuration,
        refusal=refusal,
    )


async def test_an_upgrade_moves_exactly_what_was_reviewed(tmp_path: Path) -> None:
    gone, inherited = _binding("gone"), _configured("above")
    store = await open_context_store(
        tmp_path / "domain.db",
        _binding("im"),
        _configured(),
        gone,
        _configured("gone"),
        inherited,
    )
    position = await _position(store)

    def upgrades(at: int = position, **fields: object) -> UpgradeContextBuiltinPlugins:
        return _edit(
            UpgradeContextBuiltinPlugins,
            "upgraded",
            0,
            expected_log_position=at,
            **fields,
        )

    moved = _configured(digest=_NEW, message="upgraded")
    for data, match in (
        (
            upgrades(position + 1, upgrades=(_replaces(moved),)),
            "log position is stale",
        ),
        (
            upgrades(upgrades=(_replaces(moved),), releases=(_binding("im"),)),
            "repeats a Plugin name",
        ),
        (
            upgrades(releases=(_binding("gone", digest=_NEW),)),
            "release does not match its exact binding",
        ),
        (
            upgrades(
                upgrades=(
                    _replaces(moved).model_copy(update={"old_binding": _binding("x")}),
                )
            ),
            "does not match its exact preview",
        ),
        (upgrades(upgrades=(_replaces(None),)), "must state why"),
        (
            upgrades(
                upgrades=(
                    _replaces(
                        _configured(
                            digest=_NEW, message="upgraded", values={"region": "us"}
                        )
                    ),
                )
            ),
            "Builtin Plugin upgrade must preserve",
        ),
        (
            upgrades(inherited_configurations=(inherited,)),
            "Inherited Builtin upgrade must preserve",
        ),
    ):
        await refuse(
            store,
            _COMMANDS,
            UPGRADE_BUILTIN_PLUGINS,
            data,
            error=ContextCommandRefused,
            match=match,
        )

    assert await commit(
        store,
        _COMMANDS,
        UPGRADE_BUILTIN_PLUGINS,
        upgrades(
            upgrades=(_replaces(moved),),
            releases=(gone,),
            inherited_configurations=(
                _configured("above", digest=_NEW, message="upgraded"),
            ),
        ),
        command_id="upgrade",
    ) == ("context.builtin_plugins_upgraded",)
    assert await store.read(_plugins) == (1, [_NEW], ["im", "above"], [])
    assert await store.read(
        lambda rows: {
            str(row.config.content_digest) for row in rows.all(PLUGIN_CONFIGURATION)
        }
    ) == {_NEW}
    await store.log.close()


@pytest.mark.parametrize("lifecycle", (ContextLifecycle.OPEN, ContextLifecycle.CLOSED))
async def test_an_upgrade_reaches_a_closed_context_at_its_revision(
    tmp_path: Path, lifecycle: ContextLifecycle
) -> None:
    store = await open_context_store(
        tmp_path / "domain.db",
        _binding("im"),
        _configured(),
    )
    await store.step(
        lambda tx: tx.put(tx.context.model_copy(update={"lifecycle": lifecycle}))
    )

    await commit(
        store,
        _COMMANDS,
        UPGRADE_BUILTIN_PLUGINS,
        _edit(
            UpgradeContextBuiltinPlugins,
            "upgraded",
            0,
            expected_log_position=await _position(store),
            upgrades=(_replaces(None, refusal="region is no longer a field"),),
        ),
        command_id="upgrade",
    )

    # A configuration the new content refuses stays for the old content.
    (left,) = await store.read(lambda rows: rows.all(PLUGIN_CONFIGURATION))
    assert left == _configured()
    revision = 1 if lifecycle is ContextLifecycle.OPEN else 0
    assert await store.read(_plugins) == (revision, [_NEW], ["im"], [])
    await store.log.close()


async def _working(path: Path) -> ContextStore:
    """A Context whose Inference and CodeRun run with two Plugins bound."""

    store = await open_context_store(
        path, _binding("im"), _binding("weixin"), code_claim("run")
    )

    def admits(tx: ContextTransaction) -> None:
        resolved = resolve_context(ContextLineage(nodes=(context_record(tx),)))
        tx.put(
            queued_inference("turn", configuration_ref=keep_configuration(tx, resolved))
        )

    await store.step(admits)
    return store


async def _in_effect(
    store: ContextStore,
) -> tuple[RunConfigurationRef, dict[str, str | None]]:
    """The configuration the running Inference names, and its packages."""

    def reads(rows: RowReader) -> tuple[RunConfigurationRef, ResolvedContext]:
        (inference,) = rows.all(INFERENCE)
        reference = inference.configuration_ref
        return reference, kept_configuration(rows, reference)

    reference, configuration = await store.read(reads)
    return reference, {
        str(plugin.name): None
        if plugin.binding is None
        else str(plugin.binding.content_digest)
        for plugin in configuration.plugins
    }


async def test_an_edit_leaves_the_running_inference_as_it_was_admitted(
    tmp_path: Path,
) -> None:
    store = await _working(tmp_path / "domain.db")
    held = await _in_effect(store)
    assert held[1] == {"im": _OLD, "weixin": _OLD}

    for revision, (name, data) in enumerate(
        (
            (DISABLE_PLUGIN, _edit(DisableContextPlugin, "off", 0, name=_IM)),
            (
                BIND_PLUGIN,
                _edit(
                    BindContextPlugin,
                    "on",
                    1,
                    binding=_binding("im", digest=_NEW, message="on"),
                ),
            ),
            (RELEASE_PLUGIN, _edit(ReleaseContextPlugin, "away", 2, name=_IM)),
        )
    ):
        await store.run(_COMMANDS, name, data, command_id=f"edit-{revision}")
        assert await _in_effect(store) == held
    await store.log.close()


async def test_an_upgrade_moves_the_running_inference_to_the_shipped_packages(
    tmp_path: Path,
) -> None:
    store = await _working(tmp_path / "domain.db")
    admitted, _ = await _in_effect(store)
    position = await _position(store)

    def upgrades(
        *,
        inference: str = "turn",
        released: str = _OLD,
    ) -> UpgradeContextBuiltinPlugins:
        return _edit(
            UpgradeContextBuiltinPlugins,
            "upgraded",
            0,
            expected_log_position=position,
            inference=InferenceBuiltinPluginUpgrade(
                inference_id=OperationId(inference),
                upgrades=(
                    RunBuiltinReplacement(
                        old_binding=_binding("im"),
                        new_binding=_binding("im", digest=_NEW, message="upgraded"),
                    ),
                ),
                releases=(_binding("weixin", digest=released),),
            ),
        )

    for data, match in (
        (upgrades(inference="other"), "requires the unfinished Inference"),
        (
            upgrades(released=_NEW),
            "does not match its exact bindings",
        ),
    ):
        await refuse(
            store,
            _COMMANDS,
            UPGRADE_BUILTIN_PLUGINS,
            data,
            error=ContextCommandRefused,
            match=match,
        )
    await commit(
        store, _COMMANDS, UPGRADE_BUILTIN_PLUGINS, upgrades(), command_id="upgrade"
    )

    reference, packages = await _in_effect(store)
    assert packages == {"im": _NEW, "weixin": None}
    assert reference != admitted
    # The admitted configuration stays: the admission fact names it. What the
    # Context declares did not change, so neither did its revision.
    assert await store.read(lambda rows: len(rows.all(CONFIGURATION))) == 2
    assert (await store.read(_plugins))[0] == 0
    await store.log.close()
