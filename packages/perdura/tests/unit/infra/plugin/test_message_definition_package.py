from __future__ import annotations

import asyncio
import json
import threading
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from anyio import CancelScope
from helpers.context_execution import bind_responsible
from helpers.instance_state import build_empty_instance_state
from helpers.plugin_message_package import (
    WEATHER_ENTRYPOINT,
    canonical_message_package,
    stored_message_declarations,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.resource import MediaType
from perdura.abi.tool.availability import AgentRole
from perdura.infra.plugin.message_definition_package import (
    PinnedPluginMessageDefinitionPublicationLoader,
    PluginDefinitionPackageError,
    ResourcePluginPackageReader,
    StoredPluginMessageDeclarationReader,
    VerifiedPluginPackage,
)
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.code_run_state import InferenceLifecycle, InferencePhase
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.inference_admission import (
    InferenceAdmitted,
    inference_admission_message_definition,
    native_admission_fact,
)
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.context.models import (
    ContextDeclarations,
    ContextDefinitionPin,
    ContextRecord,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.plugin_catalog import PluginCatalogPackage
from perdura.kernel.instance.plugin_messages import (
    InstancePluginBound,
)
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_publication import (
    prepare_definition_publications,
)
from perdura.kernel.messaging.definition_publication_names import (
    INSTANCE_PLUGIN_BOUND,
    RUN_ADMITTED,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.resource.models import (
    ResourceRecord,
    ResourceScope,
    ResourceState,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    ResourceId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ValidationError

_PLUGIN_NAME = PluginName("weather")
_PACKAGE_ID = ResourceId("plugin-package")
_MESSAGE_NAME = parse_message_name("plugin.weather.forecast_ready")


class _Reader:
    def __init__(self, package: VerifiedPluginPackage) -> None:
        self.package = package
        self.read_ids: list[ResourceId] = []
        self.states: list[BaseModel] = []

    def read_verified(
        self,
        resource_id: ResourceId,
        state: BaseModel,
    ) -> VerifiedPluginPackage:
        self.read_ids.append(resource_id)
        self.states.append(state)
        return self.package


def _loader(reader: _Reader) -> PinnedPluginMessageDefinitionPublicationLoader:
    return PinnedPluginMessageDefinitionPublicationLoader(
        reader, frozenset(), declarations=stored_message_declarations
    )


def _manifest(*, name: str = "weather", version: int = 1) -> bytes:
    definitions = [{"name": "plugin.weather.forecast_ready", "schema_version": 1}]
    if version != 1:
        definitions.append(
            {"name": "plugin.weather.forecast_ready", "schema_version": version}
        )
    return json.dumps(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": name,
            "version": "1.0.0",
            "description": "Weather messages",
            "extensions": {
                "dev.perdura": {
                    "abi": 1,
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "definitions": definitions,
                }
            },
        },
        sort_keys=True,
    ).encode("utf-8")


def _package(manifest: bytes, *, entrypoint: bytes = WEATHER_ENTRYPOINT) -> bytes:
    return canonical_message_package(manifest, entrypoint)


def _package_without_entrypoint(manifest: bytes) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, mode="w", compression=ZIP_DEFLATED) as archive:
        archive.writestr("plugin.json", manifest)
        archive.writestr("SKILL.md", "# Weather\n")
    return buffer.getvalue()


def _message(manifest: bytes, package: bytes) -> Message:
    del manifest
    return Message(
        meta=MessageMeta(
            id=MessageId("publication-1"),
            name=INSTANCE_PLUGIN_BOUND,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("instance:plugins"),
            ),
            at=OccurredAt(1.0),
        ),
        data=InstancePluginBound(
            name=_PLUGIN_NAME,
            version=PluginVersion("1.0.0"),
            content_digest=sha256(package).hexdigest(),
        ),
    )


def _verified(package_bytes: bytes) -> VerifiedPluginPackage:
    return VerifiedPluginPackage(
        resource_id=_PACKAGE_ID,
        content=package_bytes,
        content_digest=sha256(package_bytes).hexdigest(),
    )


def _state(
    manifest: bytes,
    package: bytes,
    *,
    resources: ResourceState | None = None,
) -> InstanceState:
    parsed_manifest = PluginManifest.model_validate(json.loads(manifest))
    catalog_package = PluginCatalogPackage(
        name=_PLUGIN_NAME,
        version=PluginVersion("1.0.0"),
        content_digest=sha256(package).hexdigest(),
        package_id=_PACKAGE_ID,
        manifest=parsed_manifest,
        admission_message_id=MessageId("admission-1"),
        admitted_for=None,
    )
    return InstanceState(
        settings=build_empty_instance_state().settings,
        plugins=InstancePluginState(packages=(catalog_package,)),
        resources=resources or ResourceState(scope=ResourceScope.INSTANCE),
    )


def _instance_resources(state: BaseModel, scope: ResourceScope) -> ResourceState:
    if not isinstance(state, InstanceState) or scope is not ResourceScope.INSTANCE:
        raise ValueError(
            "test_message_definition_package._instance_resources requires "
            "InstanceState and INSTANCE scope"
        )
    return state.resources


@pytest.mark.asyncio
@pytest.mark.parametrize("publication", ["committed", "current"])
@pytest.mark.parametrize("cancel_during_admission", [False, True])
async def test_pinned_message_metadata_keeps_the_loop_available_during_cold_declarations(
    publication: str,
    cancel_during_admission: bool,
) -> None:
    manifest = _manifest()
    package = _package(manifest)
    verified = _verified(package)
    admitted = stored_message_declarations(verified)
    state = _state(manifest, package)
    state = state.model_copy(
        update={
            "plugins": state.plugins.model_copy(
                update={
                    "bindings": (
                        PluginBinding(
                            name=_PLUGIN_NAME,
                            version=PluginVersion("1.0.0"),
                            content_digest=PluginContentDigest(verified.content_digest),
                            binding_message_id=MessageId("binding-1"),
                        ),
                    )
                }
            )
        }
    )
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    entered = asyncio.Event()
    release = threading.Event()

    class DeclarationStore:
        def hold_for_lifetime(self, package: CanonicalPluginPackage) -> Path:
            assert package.content_digest == admitted[0].content_digest
            return admitted[1].root

        def declaration_document(
            self, package: CanonicalPluginPackage
        ) -> tuple[PluginDeclarationDocument, PluginModulePackage]:
            assert package.content_digest == admitted[0].content_digest
            loop.call_soon_threadsafe(entered.set)
            if threading.get_ident() == loop_thread:
                raise RuntimeError("Cold declaration admission blocked the event loop")
            if not release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise TimeoutError("Test did not release declaration admission")
            return admitted

    loader = PinnedPluginMessageDefinitionPublicationLoader(
        _Reader(verified),
        frozenset(),
        declarations=StoredPluginMessageDeclarationReader(DeclarationStore()),
    )
    cancellation = CancelScope()

    async def publish():
        with cancellation:
            return await (
                loader.load(_message(manifest, package), state)
                if publication == "committed"
                else loader.load_current(state)
            )

    task = asyncio.create_task(publish())
    try:
        await asyncio.wait_for(
            entered.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        if task.done():
            await task
        if cancel_during_admission:
            cancellation.cancel()
        canary = asyncio.Event()
        loop.call_soon(canary.set)
        await asyncio.wait_for(
            canary.wait(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
        )
        assert not task.done()
    finally:
        release.set()
        if not task.done():
            await task
    artifacts = task.result()
    if artifacts is not None:
        assert tuple(item.name for item in artifacts.definitions) == (_MESSAGE_NAME,)


@pytest.mark.asyncio
async def test_retained_context_definition_pin_reads_exact_instance_cas_package(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    package = _package(
        manifest,
        entrypoint=WEATHER_ENTRYPOINT,
    )
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(package)
    record = ResourceRecord(
        resource_id=_PACKAGE_ID,
        digest=stored.digest,
        size=stored.size,
        media_type=MediaType("application/zip"),
        locator=stored.locator,
    )
    catalog = _state(
        manifest,
        package,
        resources=ResourceState(scope=ResourceScope.INSTANCE, records=(record,)),
    )
    context_id = ContextId("research")
    state = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Research",
            instructions="Read",
        ),
        definition_pins=(
            ContextDefinitionPin(
                name=_PLUGIN_NAME,
                version=PluginVersion("1.0.0"),
                content_digest=PluginContentDigest(sha256(package).hexdigest()),
            ),
        ),
    )
    reader = ResourcePluginPackageReader(
        state_selector=_instance_resources,
        store=store,
        scope=ResourceScope.INSTANCE,
    )
    loader = PinnedPluginMessageDefinitionPublicationLoader(
        reader,
        frozenset(),
        instance_catalog=lambda: catalog,
        declarations=stored_message_declarations,
    )
    retained_only = await loader.load_current(state)
    assert retained_only.definitions == ()
    binding = PluginBinding(
        binding_message_id=MessageId("binding-1"),
        name=_PLUGIN_NAME,
        version=PluginVersion("1.0.0"),
        content_digest=PluginContentDigest(sha256(package).hexdigest()),
    )
    state = state.model_copy(
        update={
            "record": state.record.model_copy(
                update={
                    "declarations": ContextDeclarations(plugin_bindings=(binding,)),
                }
            ),
        }
    )
    artifacts = await loader.load_current(state)
    assert tuple(definition.name for definition in artifacts.definitions) == (
        _MESSAGE_NAME,
    )
    assert artifacts.definitions[0].scope is MessageScope.CONTEXT
    # A name nothing in the Host answers any more installs no definitions
    # (CONTEXT-BUILTIN-UPGRADE-001 v3); the start re-pin releases its binding.
    catalog = catalog.model_copy(update={"plugins": InstancePluginState()})
    assert (await loader.load_current(state)).definitions == ()


@pytest.mark.asyncio
async def test_resource_reader_resolves_record_only_from_supplied_state(
    tmp_path: Path,
) -> None:
    manifest = _manifest()
    package = _package(manifest)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(package)
    record = ResourceRecord(
        resource_id=_PACKAGE_ID,
        digest=stored.digest,
        size=stored.size,
        media_type=MediaType("application/zip"),
        locator=stored.locator,
    )
    state = _state(
        manifest,
        package,
        resources=ResourceState(
            scope=ResourceScope.INSTANCE,
            records=(record,),
        ),
    )
    reader = ResourcePluginPackageReader(
        state_selector=_instance_resources,
        store=store,
        scope=ResourceScope.INSTANCE,
    )
    loader = _loader(reader)

    publication = await loader.load(_message(manifest, package), state)

    assert publication.definitions[0].name == _MESSAGE_NAME

    with pytest.raises(ResourceNotRegistered, match="plugin-package"):
        await loader.load(_message(manifest, package), _state(manifest, package))


@pytest.mark.asyncio
async def test_runtime_register_and_complete_definition_entrypoints_coexist() -> None:
    manifest = _manifest()
    package = _package(manifest)
    reader = _Reader(_verified(package))
    loader = _loader(reader)

    state = _state(manifest, package)
    publication = await loader.load(_message(manifest, package), state)

    assert reader.read_ids == [_PACKAGE_ID]
    assert reader.states == [state]
    assert publication.message.meta.id == MessageId("publication-1")
    assert len(publication.definitions) == 1
    definition = publication.definitions[0]
    assert definition.name == _MESSAGE_NAME
    assert definition.schema_version == SchemaVersion(1)
    assert definition.scope is MessageScope.INSTANCE
    assert definition.payload_model().__name__ == "ForecastReady"
    assert callable(definition.reducer)
    assert len(publication.presentations) == 1
    assert publication.presentations[0].target == _MESSAGE_NAME


@pytest.mark.asyncio
async def test_current_instance_binding_without_catalog_package_is_isolated() -> None:
    package = _package(_manifest())
    reader = _Reader(_verified(package))
    loader = _loader(reader)
    state = InstanceState(
        settings=build_empty_instance_state().settings,
        plugins=InstancePluginState(
            bindings=(
                PluginBinding(
                    name=PluginName("retired-provider"),
                    version=PluginVersion("1.0.0"),
                    content_digest=PluginContentDigest("a" * 64),
                    binding_message_id=MessageId("retired-binding"),
                ),
            )
        ),
    )

    loaded = await loader.load_current(state)

    assert loaded.definitions == ()
    assert loaded.presentations == ()
    assert reader.read_ids == []


@pytest.mark.asyncio
async def test_loader_rejects_manifest_definition_version_without_fallback() -> None:
    manifest = _manifest(version=2)
    loader = _loader(_Reader(_verified(_package(manifest))))

    with pytest.raises(
        PluginDefinitionPackageError,
        match="entrypoint refs mismatch",
    ):
        package = _package(manifest)
        await loader.load(_message(manifest, package), _state(manifest, package))


@pytest.mark.asyncio
async def test_loader_refuses_invalid_publication_payload() -> None:
    manifest = _manifest()
    package = _package(manifest)
    reader = _Reader(_verified(package))
    message = _message(manifest, package)
    invalid = Message(
        meta=message.meta,
        data=message.data.model_copy(update={"version": 1}),
    )

    with pytest.raises(ValidationError) as failure:
        await _loader(reader).load(invalid, _state(manifest, package))

    assert [(error["loc"], error["type"]) for error in failure.value.errors()] == [
        (("version",), "value_error")
    ]
    assert reader.read_ids == []


@pytest.mark.asyncio
async def test_loader_rejects_unverified_package_content_digest() -> None:
    manifest = _manifest()
    package = _package(manifest)
    corrupted = VerifiedPluginPackage(
        resource_id=_PACKAGE_ID,
        content=package,
        content_digest="0" * 64,
    )
    reader = _Reader(corrupted)

    with pytest.raises(PluginDefinitionPackageError):
        await _loader(reader).load(
            _message(manifest, package), _state(manifest, package)
        )

    assert reader.read_ids == [_PACKAGE_ID]


@pytest.mark.asyncio
async def test_loader_requires_fixed_entrypoint_file() -> None:
    manifest = _manifest()
    buffer = BytesIO()
    with ZipFile(buffer, mode="w") as archive:
        archive.writestr("plugin.json", manifest)
        archive.writestr("other.py", WEATHER_ENTRYPOINT)
    package = buffer.getvalue()
    loader = _loader(_Reader(_verified(package)))

    with pytest.raises(PluginDefinitionPackageError, match="requires its module file"):
        await loader.load(_message(manifest, package), _state(manifest, package))


@pytest.mark.asyncio
async def test_loader_accepts_skill_package_without_message_entrypoint() -> None:
    manifest_data = json.loads(_manifest())
    manifest_data["extensions"]["dev.perdura"]["definitions"] = []
    manifest_data["extensions"]["dev.perdura"].pop("entrypoint")
    manifest = json.dumps(manifest_data, sort_keys=True).encode("utf-8")
    package = _package_without_entrypoint(manifest)
    loader = _loader(_Reader(_verified(package)))

    publication = await loader.load(
        _message(manifest, package), _state(manifest, package)
    )

    assert publication.definitions == ()
    assert publication.presentations == ()


@pytest.mark.asyncio
@pytest.mark.parametrize("native", (False, True))
async def test_first_inherited_run_installs_exact_catalog_definitions_without_a_local_binding(
    tmp_path: Path, native: bool
) -> None:
    manifest = _manifest()
    package = _package(manifest)
    store = ContentAddressedResourceStore(tmp_path / "catalog")
    stored = store.put(package)
    resource = ResourceRecord(
        resource_id=_PACKAGE_ID,
        digest=stored.digest,
        size=stored.size,
        media_type=MediaType("application/zip"),
        locator=stored.locator,
    )
    catalog = _state(
        manifest,
        package,
        resources=ResourceState(scope=ResourceScope.INSTANCE, records=(resource,)),
    )
    parent = ContextRecord(
        context_id=ContextId("parent"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Parent",
        instructions="",
        declarations=ContextDeclarations(
            plugin_bindings=(
                PluginBinding(
                    name=_PLUGIN_NAME,
                    version=PluginVersion("1.0.0"),
                    content_digest=PluginContentDigest(sha256(package).hexdigest()),
                    binding_message_id=MessageId("parent-binding"),
                ),
            )
        ),
    )
    child = ContextRecord(
        context_id=ContextId("child"),
        parent_context_id=parent.context_id,
        layer=AgentRole.WORKSPACE,
        title="Child",
        instructions="",
        opened_message_id=MessageId("child-opened"),
    )
    state = bind_responsible(
        ContextState(
            record=child,
        )
    )
    configuration = resolve_context(ContextLineage(nodes=(parent, state.record)))
    endpoint_id = state.record.responsible_endpoint_id
    assert endpoint_id is not None
    descriptor = state.communication.endpoint(endpoint_id).endpoint.descriptor
    admitted = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=child.context_id,
            run_id=RunId("first"),
            operation_id=OperationId("invoke"),
        ),
        configuration=configuration,
        responsible_endpoint_id=endpoint_id,
        driver=descriptor.driver,
        system_recovery_ceiling=3,
    )
    message = Message(
        meta=MessageMeta(
            id=MessageId("admitted"),
            name=RUN_ADMITTED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
            at=OccurredAt(3),
        ),
        data=RunAdmitted(run=admitted),
    )
    if native:
        message = native_admission_fact(
            state,
            invocation=InferenceInvocation(
                context_id=child.context_id,
                operation_id=admitted.invocation.operation_id,
                wake_message_id=child.opened_message_id,
            ),
            configuration=configuration,
            model_id="fake-model",
            endpoint_id=endpoint_id,
            skills=(),
            message_id=message.meta.id,
            occurred_at=message.meta.at,
            source=message.meta.source,
        )
    loader = PinnedPluginMessageDefinitionPublicationLoader(
        ResourcePluginPackageReader(
            state_selector=_instance_resources,
            store=store,
            scope=ResourceScope.INSTANCE,
        ),
        frozenset(),
        declarations=stored_message_declarations,
        instance_catalog=lambda: catalog,
    )
    bootstrap = MessageDefinitionRegistry()
    bootstrap.close()
    definitions, installer = compose_effective_message_definition_registry(bootstrap)
    (publication,) = await prepare_definition_publications(
        (message,), state, loader, installer
    )
    installer.install(committed_position=LogPosition(1), publication=publication)
    assert definitions.resolve_current(_MESSAGE_NAME).scope is MessageScope.CONTEXT
    assert state.record.declarations.plugin_bindings == ()

    if native:
        assert isinstance(message.data, InferenceAdmitted)
        bad = message.model_copy(
            update={"data": message.data.model_copy(update={"configuration": None})}
        )
        with pytest.raises(
            PluginDefinitionPackageError, match="exact admitted configuration"
        ):
            await prepare_definition_publications((bad,), state, loader, installer)
        projected = inference_admission_message_definition().reducer(state, message)
        assert isinstance(projected, ContextState)
        assert not projected.runs
        active = projected.code_runs.active_inference()
        assert active is not None
        assert tuple(
            item.name for item in (await loader.load_current(projected)).definitions
        ) == (_MESSAGE_NAME,)
        settled = projected.model_copy(
            update={
                "code_runs": projected.code_runs.with_inference_lifecycle(
                    active.origin.operation_id,
                    InferenceLifecycle(
                        phase=InferencePhase.SUCCEEDED,
                        terminal_message_id=MessageId("terminal"),
                        settled_at=OccurredAt(4),
                    ),
                )
            }
        )
        assert (await loader.load_current(settled)).definitions == ()
