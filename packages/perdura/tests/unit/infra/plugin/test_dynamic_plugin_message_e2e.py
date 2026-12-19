from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.long_context_history import long_context
from helpers.plugin_message_package import (
    canonical_message_package,
    stored_message_declarations,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentViewContext
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
    PluginDefinitionPackageError,
    VerifiedPluginPackage,
)
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.agent.notice.message_transform_pipeline import (
    run_message_presentation_pipeline,
)
from perdura.kernel.context.current_state import (
    assemble_current_context_state,
    plan_context_state_commit,
    plan_initial_context_state,
)
from perdura.kernel.context.messages import CONTEXT_OPENED, ContextOpened
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextRecord,
)
from perdura.kernel.context.plugin_commands import (
    CONTEXT_PLUGIN_BOUND,
    ContextPluginBound,
    apply_context_plugin_edit,
)
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.message_log import MessageLogDecodeFailed
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel

from packages.perdura.tests.helpers.message_log import commit_messages

_PLUGIN_NAME = PluginName("weather")
_PACKAGE_ID = ResourceId("weather-package")
_NAME = parse_message_name("plugin.weather.lookup_completed")

_SOURCE = b"""from pydantic import BaseModel, ConfigDict
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import AgentVisibleMessageMeta, AgentVisibleMessageProjection, MessagePresentation, MessagePresentationRegistration
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_visibility import ContextBroadcastAudience, MessageVisibility, WakeAlways
from perdura.primitive.identities import SchemaVersion

class LookupCompleted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    city: str
    summary: str

class LookupPresentation:
    def __call__(self, message, context):
        return AgentVisibleMessageProjection(data=message.data)

def reduce_lookup(state, message):
    return state

def register(ctx):
    ctx.declare_tool_surface("weather")

def message_definitions(*, scope):
    return (MessageDefinition(name=parse_message_name("plugin.weather.lookup_completed"), scope=scope, payload=LookupCompleted, schema_version=SchemaVersion(1), reducer=reduce_lookup),)

PRESENTER = LookupPresentation()

def message_presentations():
    presenter = PRESENTER
    return (MessagePresentationRegistration(target=parse_message_name("plugin.weather.lookup_completed"), presentation=MessagePresentation(projector=presenter), visibility=MessageVisibility(audience=ContextBroadcastAudience(), wake=WakeAlways())),)
"""


class _Reader:
    def __init__(self, package: VerifiedPluginPackage) -> None:
        self.package = package
        self.read_ids: list[ResourceId] = []

    def read_verified(
        self,
        resource_id: ResourceId,
        state: BaseModel,
    ) -> VerifiedPluginPackage:
        assert isinstance(state, InstanceState)
        assert resource_id == _PACKAGE_ID
        self.read_ids.append(resource_id)
        return self.package


def _loader(
    reader: _Reader,
    *,
    builtin_package_identities: frozenset[
        tuple[PluginName, PluginVersion, PluginContentDigest]
    ] = frozenset(),
) -> PinnedPluginMessageDefinitionPublicationLoader:
    return PinnedPluginMessageDefinitionPublicationLoader(
        reader,
        builtin_package_identities,
        declarations=stored_message_declarations,
        instance_catalog=lambda: _catalog(reader.package.content),
    )


def _manifest() -> bytes:
    return json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "weather",
            "version": "1.0.0",
            "description": "Weather tool",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "definitions": [
                        {
                            "name": "plugin.weather.lookup_completed",
                            "schema_version": 1,
                        }
                    ],
                }
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _package(manifest: bytes) -> bytes:
    return canonical_message_package(manifest, _SOURCE)


def _binding_message(manifest: bytes, package: bytes) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("bound-1"),
            name=CONTEXT_PLUGIN_BOUND,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("context.plugins"),
            ),
            at=OccurredAt(1.0),
        ),
        data=ContextPluginBound(
            context_id=ContextId("weather"),
            expected_revision=0,
            binding=PluginBinding(
                name=_PLUGIN_NAME,
                version=PluginVersion("1.0.0"),
                content_digest=PluginContentDigest(sha256(package).hexdigest()),
                binding_message_id=MessageId("bound-1"),
            ),
        ),
    )


def _state() -> ContextState:
    return ContextState(
        record=ContextRecord(
            context_id=ContextId("weather"),
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Weather",
            instructions="Forecast",
            opened_message_id=MessageId("opened"),
        ),
    )


def _catalog(package: bytes) -> InstanceState:
    return InstanceState(
        settings=InstanceSettingsState(),
        plugins=InstancePluginState(
            packages=(
                PluginCatalogPackage(
                    name=_PLUGIN_NAME,
                    version=PluginVersion("1.0.0"),
                    content_digest=PluginContentDigest(sha256(package).hexdigest()),
                    package_id=_PACKAGE_ID,
                    manifest=PluginManifest.model_validate_json(_manifest()),
                    admission_message_id=MessageId("catalog-admitted"),
                    admitted_for=None,
                ),
            )
        ),
    )


def _bound_state(binding_message: Message) -> ContextState:
    payload = ContextPluginBound.model_validate(binding_message.data)
    return apply_context_plugin_edit(_state(), payload, binding_message.meta.id)


@pytest.mark.asyncio
async def test_package_decode_and_transform_share_one_exact_definition() -> None:
    manifest = _manifest()
    package = _package(manifest)
    loader = _loader(
        _Reader(
            VerifiedPluginPackage(
                resource_id=_PACKAGE_ID,
                content=package,
                content_digest=sha256(package).hexdigest(),
            )
        )
    )
    loaded = await loader.load(_binding_message(manifest, package), _state())
    definition_registry = MessageDefinitionRegistry()
    for definition in loaded.definitions:
        definition_registry.register(definition)
    for registration in loaded.presentations:
        definition_registry.register_presentation(
            registration.target,
            registration.presentation,
            owner="weather",
            visibility=registration.visibility,
        )
    definition_registry.close()
    effective, _installer = compose_effective_message_definition_registry(
        definition_registry
    )
    definition = effective.resolve_current(_NAME)
    payload = definition.decode_payload(
        {"city": "Shanghai", "summary": "Sunny"},
        from_version=SchemaVersion(1),
    )
    fact = Message(
        meta=MessageMeta(
            id=MessageId("lookup-1"),
            name=_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("weather"),
            ),
            at=OccurredAt(2),
        ),
        data=payload,
    )
    visible = run_message_presentation_pipeline(
        ((SchemaVersion(1), fact),),
        definitions=effective,
        guide_registry=MessageGuideContributionRegistry(),
        context=AgentViewContext(),
    )

    assert fact.meta.name == _NAME
    assert type(fact.data) is definition.payload_model()
    assert visible[0].meta.message_id == MessageId("lookup-1")
    assert visible[0].guide == ()
    assert visible[0].data == {
        "city": "Shanghai",
        "summary": "Sunny",
    }


@pytest.mark.asyncio
async def test_current_context_pins_load_definitions_without_history() -> None:
    manifest = _manifest()
    package = _package(manifest)
    loader = _loader(
        _Reader(
            VerifiedPluginPackage(
                resource_id=_PACKAGE_ID,
                content=package,
                content_digest=sha256(package).hexdigest(),
            )
        )
    )
    binding_message = _binding_message(manifest, package)
    state = _bound_state(binding_message)

    loaded = await loader.load_current(state)

    assert tuple(definition.name for definition in loaded.definitions) == (_NAME,)
    assert tuple(item.target for item in loaded.presentations) == (_NAME,)


@pytest.mark.asyncio
async def test_builtin_identity_skips_context_publication_and_current_materialization() -> (
    None
):
    manifest = _manifest()
    package = _package(manifest)
    digest = PluginContentDigest(sha256(package).hexdigest())
    reader = _Reader(
        VerifiedPluginPackage(
            resource_id=_PACKAGE_ID,
            content=package,
            content_digest=str(digest),
        )
    )
    loader = _loader(
        reader,
        builtin_package_identities=frozenset(
            {(_PLUGIN_NAME, PluginVersion("1.0.0"), digest)}
        ),
    )
    binding_message = _binding_message(manifest, package)
    state = _bound_state(binding_message)

    publication = await loader.load(binding_message, _state())
    current = await loader.load_current(state)

    assert publication.definitions == ()
    assert publication.presentations == ()
    assert current.definitions == ()
    assert current.presentations == ()
    assert reader.read_ids == []


@pytest.mark.asyncio
async def test_a_pinned_catalog_version_the_catalog_lacks_is_refused() -> None:
    reader, loader = _missing_pin_loader()
    # The Catalog holds weather, only at another version: re-admitting the
    # exact package recovers this pin, so it stays a loud refusal.
    state = _pinned_state(name="weather", version="9.9.9")
    with pytest.raises(PluginDefinitionPackageError, match="absent or changed"):
        await loader.load_current(state)
    assert reader.read_ids == []


@pytest.mark.asyncio
async def test_a_pin_nothing_in_the_host_answers_installs_no_definitions() -> None:
    reader, loader = _missing_pin_loader()
    # No Builtin and no Catalog package answers the name: a Builtin the Host
    # no longer ships. It installs nothing and never blocks opening.
    state = _pinned_state(name="missing-package", version="1.0.0")
    loaded = await loader.load_current(state)
    assert loaded.definitions == ()
    assert reader.read_ids == []


def _missing_pin_loader():
    package = _package(_manifest())
    reader = _Reader(
        VerifiedPluginPackage(
            resource_id=_PACKAGE_ID,
            content=package,
            content_digest=sha256(package).hexdigest(),
        )
    )
    return reader, _loader(reader)


def _pinned_state(*, name: str, version: str):
    binding = PluginBinding(
        name=PluginName(name),
        version=PluginVersion(version),
        content_digest=PluginContentDigest("b" * 64),
        binding_message_id=MessageId("missing-binding"),
    )
    return _state().model_copy(
        update={
            "record": _state().record.model_copy(
                update={"declarations": ContextDeclarations(plugin_bindings=(binding,))}
            ),
            "definition_pins": (ContextDefinitionPin.from_binding(binding),),
        }
    )


@pytest.mark.asyncio
async def test_removed_package_does_not_block_context_restart_or_raw_history(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    package = _package(manifest)
    reader = _Reader(
        VerifiedPluginPackage(
            resource_id=_PACKAGE_ID,
            content=package,
            content_digest=sha256(package).hexdigest(),
        )
    )
    binding_message = _binding_message(manifest, package)
    bound = _bound_state(binding_message)
    bound_registry = MessageDefinitionRegistry()
    loaded = await _loader(reader).load(binding_message, _state())
    for definition in loaded.definitions:
        bound_registry.register(definition)
    bound_registry.close()
    bound_definitions, _installer = compose_effective_message_definition_registry(
        bound_registry
    )

    message_definition = loaded.definitions[0]
    message = Message(
        meta=MessageMeta(
            id=MessageId("lookup-history"),
            name=_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("weather"),
            ),
            at=OccurredAt(2.0),
        ),
        data=message_definition.decode_payload(
            {"city": "Shanghai", "summary": "Sunny"},
            from_version=SchemaVersion(1),
        ),
    )
    path = tmp_path / "context.db"
    log = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=bound_definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(ContextId("weather"))),
        initial_plan=plan_initial_context_state(_state()),
    )
    await commit_messages(
        log,
        command_id=CommandId("record-weather"),
        command_fingerprint=CommandFingerprint("d" * 64),
        expected_position=LogPosition(0),
        messages=(message,),
    )
    await log.close()

    closed_record = bound.record.model_copy(
        update={"lifecycle": ContextLifecycle.CLOSED}
    )
    closed = bound.model_copy(update={"record": closed_record})
    assert closed.definition_pins == bound.definition_pins
    empty_catalog = InstanceState(
        settings=InstanceSettingsState(),
        plugins=InstancePluginState(),
    )
    removed_loader = PinnedPluginMessageDefinitionPublicationLoader(
        reader,
        frozenset(),
        declarations=stored_message_declarations,
        instance_catalog=lambda: empty_catalog,
    )
    current = await removed_loader.load_current(closed)
    assert current.definitions == ()
    assert current.presentations == ()
    assert reader.read_ids == [_PACKAGE_ID]

    empty_registry = MessageDefinitionRegistry()
    empty_registry.close()
    definitions_after_removal, _installer = (
        compose_effective_message_definition_registry(empty_registry)
    )
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=definitions_after_removal,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(ContextId("weather"))),
        validate_history=True,
    )
    history = await reopened.read_history(after=LogPosition(0), limit=10)
    assert len(history.records) == 1
    record = history.records[0]
    assert record.message_name == str(_NAME)
    assert record.data == {"city": "Shanghai", "summary": "Sunny"}
    with pytest.raises(
        MessageLogDecodeFailed, match=r"plugin\.weather\.lookup_completed"
    ):
        await reopened.read_by_name(_NAME, after=LogPosition(0), limit=10)
    await reopened.close()


@pytest.mark.asyncio
async def test_a_context_with_history_beyond_its_current_steps_reopens_with_its_plugin(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    package = _package(manifest)
    loader = _loader(
        _Reader(
            VerifiedPluginPackage(
                resource_id=_PACKAGE_ID,
                content=package,
                content_digest=sha256(package).hexdigest(),
            )
        )
    )
    # Settled Runs of several completed Steps: current state keeps only some.
    aged = long_context(runs=3, steps_per_run=4, messages_per_run=1).state
    binding = PluginBinding(
        name=_PLUGIN_NAME,
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest(sha256(package).hexdigest()),
        binding_message_id=MessageId("bound-1"),
    )
    bound = aged.model_copy(
        update={
            "record": aged.record.model_copy(
                update={"declarations": ContextDeclarations(plugin_bindings=(binding,))}
            ),
            "definition_pins": (ContextDefinitionPin.from_binding(binding),),
        }
    )
    context_id = bound.record.context_id
    owner_id = ActorStateOwnerId(str(context_id))
    empty = ContextState(
        record=bound.record.model_copy(
            update={
                "opened_message_id": None,
                "responsible_endpoint_id": None,
                "declarations": ContextDeclarations(),
            }
        )
    )
    path = tmp_path / "domain.db"
    store = await SQLiteMessageLog.create_exclusive(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=owner_id,
        initial_plan=plan_initial_context_state(empty),
    )
    try:
        await store.commit_batch(
            command_id=CommandId("aged"),
            command_name=CommandName("history.probe"),
            command_fingerprint=CommandFingerprint("a" * 64),
            messages=(
                Message(
                    meta=MessageMeta(
                        name=CONTEXT_OPENED,
                        id=MessageId("aged"),
                        at=OccurredAt(9999),
                        source=RuntimeMessageSource(
                            kind=MessageSourceKind.RUNTIME,
                            content_authority=MessageAuthority.RUNTIME,
                            component_id=RuntimeComponentId("history-probe"),
                        ),
                    ),
                    data=ContextOpened(
                        context_id=context_id,
                        provisioning_message_id=MessageId("provisioned"),
                        responsible_endpoint_id=context_endpoint_id(context_id),
                    ),
                ),
            ),
            next_state=bound,
            state_plan=plan_context_state_commit(
                empty,
                bound,
                resulting_position=LogPosition(empty.log_position + 1),
                owner_id=owner_id,
            ),
        )
    finally:
        await store.close()

    reopened = await SQLiteMessageLog.open(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=owner_id,
        validate_history=False,
        existing_only=True,
    )
    try:
        current = assemble_current_context_state(await reopened.read_current_state())
    finally:
        await reopened.close()
    assert isinstance(current, CurrentContextState)
    assert len(current.current_steps) < len(bound.steps)

    loaded = await loader.load_current(current)

    assert tuple(definition.name for definition in loaded.definitions) == (_NAME,)
    assert tuple(item.target for item in loaded.presentations) == (_NAME,)
