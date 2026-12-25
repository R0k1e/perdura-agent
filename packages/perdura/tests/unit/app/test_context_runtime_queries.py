"""Plugin configuration reads distinguish live Context policy from frozen Runs."""

from dataclasses import replace

import anyio
import pytest
from helpers.held_contexts import HeldContext, HeldContexts
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    MessagingAccountPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings import instance_execution_settings_with_origin
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.primitive.identities import ContextId, InferenceAddress, LogPosition
from pydantic import BaseModel

ROOT = ContextId("root")
CHILD = ContextId("child")
_ADMITTED = InferenceAddress("admitted")


class Stored(HeldContexts):
    """A child admitted an Inference before its parent moved to another time zone."""

    def __init__(self) -> None:
        root = ContextRecord(
            context_id=ROOT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Root",
            instructions="",
            declarations=ContextDeclarations(
                settings=ExecutionSettings(user_timezone="UTC")
            ),
        )
        child = ContextRecord(
            context_id=CHILD,
            parent_context_id=ROOT,
            layer=AgentRole.WORKSPACE,
            title="Child",
            instructions="",
        )
        super().__init__((HeldContext(root), HeldContext(child)))
        self.admitted = resolve_context(ContextLineage(nodes=(root, child)))
        self.at(CHILD).write(
            lambda tx: tx.put(
                queued_inference(
                    str(_ADMITTED),
                    context_id=CHILD,
                    configuration_ref=keep_configuration(tx, self.admitted),
                )
            )
        )
        self.declare(ROOT, ExecutionSettings(user_timezone="Asia/Tokyo"), revision=1)

    def declare(
        self, context_id: ContextId, *declared: BaseModel, **fields: object
    ) -> None:
        """What a person changed: declarations, and fields of the Context itself."""

        self.at(context_id).write(
            lambda tx: tx.put(tx.context.model_copy(update=fields), *declared)
        )


@pytest.mark.anyio
async def test_live_configuration_reads_complete_lineage_but_an_inference_uses_its_own_snapshot():
    port = Stored()
    queries = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=Materializer(),
    )
    live = await queries.plugin_configuration(CHILD, None)
    assert live.settings.user_timezone == "Asia/Tokyo"
    assert tuple(item.context_id for item in live.lineage) == (
        ROOT,
        CHILD,
    )
    frozen = await queries.plugin_configuration(CHILD, _ADMITTED)
    assert frozen.settings.user_timezone == "UTC"
    with pytest.raises(LookupError):
        await queries.plugin_configuration(CHILD, InferenceAddress("foreign"))


@pytest.mark.anyio
async def test_runtime_configuration_inside_admission_keeps_current_access_checks():
    port = Stored()
    coordinator = ContextAdmissionCoordinator()
    materializer = Materializer()
    queries = ContextRuntimeQueries(
        port,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    async with coordinator.hold():
        await queries.require_context_access(CHILD)
        live = await queries.plugin_configuration(CHILD, None)
        frozen = await queries.plugin_configuration(CHILD, _ADMITTED)
        assert live.settings.user_timezone == "Asia/Tokyo"
        assert frozen.settings.user_timezone == "UTC"
        with pytest.raises(LookupError):
            await queries.plugin_configuration(CHILD, InferenceAddress("foreign"))
        port.declare(ROOT, lifecycle=ContextLifecycle.CLOSED)
        with pytest.raises(ContextAccessDenied):
            await queries.require_context_access(CHILD)
    assert materializer.configurations == [live, frozen]


@pytest.mark.anyio
async def test_live_resolution_uses_current_instance_defaults_without_mutating_old_reads():
    port = Stored()
    current = [
        instance_execution_settings_with_origin(
            InstanceSettingsState(
                default_model_id="model-earlier",
                explicit_fields=(InstanceSettingField.DEFAULT_MODEL_ID,),
            )
        )
    ]
    queries = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=lambda: current[0],
        materializer=Materializer(),
    )

    earlier = await queries.read_configuration(port.now_at_once(CHILD))
    current[0] = instance_execution_settings_with_origin(
        InstanceSettingsState(
            default_model_id="model-later",
            explicit_fields=(InstanceSettingField.DEFAULT_MODEL_ID,),
        )
    )
    later = await queries.read_configuration(port.now_at_once(CHILD))

    assert earlier.settings.default_model_id == "model-earlier"
    assert later.settings.default_model_id == "model-later"
    assert earlier.scope_for("default_model_id") is OwnerScopeKind.INSTANCE
    assert later.scope_for("default_model_id") is OwnerScopeKind.INSTANCE


class Materializer:
    def __init__(self):
        self.configurations = []

    async def ensure(self, configuration):
        self.configurations.append(configuration)

    def runtime_for(self, configuration):
        raise AssertionError("This configuration-only test reads no Plugin runtime")


@pytest.mark.anyio
async def test_dispatch_access_rejects_closed_ancestor_but_history_remains_readable():
    port = Stored()
    port.declare(ROOT, lifecycle=ContextLifecycle.CLOSED)
    materializer = Materializer()
    queries = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    with pytest.raises(ContextAccessDenied):
        await queries.require_context_access(CHILD)
    configuration = await queries.plugin_configuration(CHILD, _ADMITTED)
    assert materializer.configurations == [configuration]


@pytest.mark.anyio
async def test_configuration_projection_accepts_newer_runtime_facts_for_same_owner():
    port = Stored()
    stale = replace(port.now_at_once(CHILD), position=LogPosition(1))
    materializer = Materializer()
    queries = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    resolved = await queries.configuration_for(stale)
    assert resolved.settings.user_timezone == "Asia/Tokyo"
    assert materializer.configurations == [resolved]


@pytest.mark.anyio
async def test_configuration_projection_refuses_changed_owner_settings():
    port = Stored()
    current = port.now_at_once(CHILD)
    stale = replace(
        current,
        record=current.record.model_copy(
            update={
                "declarations": ContextDeclarations(
                    settings=ExecutionSettings(user_timezone="Asia/Singapore")
                )
            }
        ),
    )
    materializer = Materializer()
    queries = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    with pytest.raises(ContextCommandRefused):
        await queries.configuration_for(stale)
    assert materializer.configurations == []


@pytest.mark.anyio
async def test_frozen_execution_configuration_ignores_later_context_controls_and_settings():
    port = Stored()
    previous = port.now_at_once(CHILD)
    port.declare(
        CHILD,
        ExecutionSettings(user_timezone="Asia/Singapore"),
        paused=True,
        control_revision=1,
    )
    materializer = Materializer()
    queries = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=materializer,
    )

    configuration = await queries.configuration_for(previous, _ADMITTED)

    assert configuration == port.admitted
    assert configuration.settings.user_timezone == "UTC"
    assert materializer.configurations == [configuration]


@pytest.mark.anyio
async def test_held_configuration_query_uses_the_existing_coordinator_once():
    port = Stored()
    coordinator = ContextAdmissionCoordinator()
    materializer = Materializer()
    queries = ContextRuntimeQueries(
        port,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    state = port.now_at_once(CHILD)
    async with coordinator.hold():
        resolved = await queries.configuration_for_held(state, _ADMITTED)
    assert resolved == port.admitted
    assert materializer.configurations == [resolved]


@pytest.mark.anyio
async def test_held_lineage_query_accepts_newer_runtime_facts_for_same_owner():
    port = Stored()
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        port,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=Materializer(),
    )
    state = replace(port.now_at_once(CHILD), position=LogPosition(1))

    async with coordinator.hold():
        lineage = await queries.lineage_for_held(state)

    assert tuple(item.context_id for item in lineage.nodes) == (
        ROOT,
        CHILD,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("run_id", [None, _ADMITTED])
async def test_canonical_configuration_read_preserves_provenance_without_resources(
    run_id,
):
    port = Stored()
    coordinator = ContextAdmissionCoordinator()
    materializer = Materializer()
    queries = ContextRuntimeQueries(
        port,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=materializer,
    )
    state = port.now_at_once(CHILD)
    read = await queries.read_configuration(state, run_id)
    async with coordinator.hold():
        held = await queries.read_configuration_held(state, run_id)
    assert held == read
    assert materializer.configurations == []
    prepared = await queries.configuration_for(state, run_id)
    assert prepared == read
    assert materializer.configurations == [prepared]
    with pytest.raises(LookupError):
        await queries.read_configuration(state, InferenceAddress("foreign"))


@pytest.mark.anyio
async def test_live_permission_lineage_reuses_current_admission_and_fresh_records():
    port = Stored()
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        port,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=Materializer(),
    )
    live = ContextLivePermissions(CHILD, queries)
    requirement = PermissionRequirement(
        object=ContextPermissionObject(instance_id=LOCAL_INSTANCE_ID, context_id=CHILD),
        level=PermissionLevel.READ,
    )
    async with coordinator.hold():
        assert coordinator.held_by_current_task()
        initial = await live.resolve((requirement,), ownership=(requirement,))
        assert not initial.denied and not initial.missing
        assert coordinator.held_by_current_task()
        rule = ObjectPermissionRule(
            id="current-parent-none",
            object=requirement.object,
            level=PermissionLevel.NONE,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=ROOT,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        port.declare(ROOT, rule)
        account = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            owner=IMProfileOwner.context(CHILD),
            platform="example",
            profile_name="main",
            account_identity="acct",
            service_identity="https://example.test",
        )
        account_requirement = PermissionRequirement(
            object=account, level=PermissionLevel.READ
        )
        assert (await live.resolve((account_requirement,))).missing == (
            account_requirement,
        )
        account_rule = ObjectPermissionRule(
            id="current-account",
            object=account,
            level=PermissionLevel.READ,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=ROOT,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        port.declare(ROOT, account_rule)
        current = await live.resolve((requirement,))
        owned = await live.resolve((account_requirement,))
        assert current.allowed == (requirement,)
        assert current.denied == current.missing == ()
        assert owned.allowed == (account_requirement,)
        assert owned.denied == owned.missing == ()
        assert coordinator.held_by_current_task()
    assert not coordinator.held_by_current_task()
    assert (await live.resolve((requirement,))).allowed == (requirement,)
    assert (await live.resolve((account_requirement,))).allowed == (
        account_requirement,
    )
    secure = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=Materializer(),
        security=HostSecurity(network=False, approval=ApprovalPolicy.NEVER),
    )
    endpoint = PermissionRequirement(
        object=NetworkEndpointPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            namespace=NetworkNamespace.HOST,
            host="api.example.com",
            port=443,
        ),
        level=PermissionLevel.READ_WRITE,
    )
    offline = await ContextLivePermissions(CHILD, secure).resolve(
        (requirement, endpoint)
    )
    assert offline.allowed == (requirement,)
    assert offline.denied == (endpoint,)
    assert offline.missing == offline.asks == ()


@pytest.mark.anyio
async def test_file_authority_survives_an_unrelated_context_record_update():
    port = Stored()
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        port,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=Materializer(),
    )
    state = port.now_at_once(CHILD)
    entered = anyio.Event()

    async def freeze():
        entered.set()
        policy = await queries.runtime_file_policy(state)
        assert policy.context_id == state.record.context_id
        assert policy.lineage.nodes[-1].title == "Renamed"

    async with anyio.create_task_group() as group:
        async with coordinator.hold():
            group.start_soon(freeze)
            await entered.wait()
            port.declare(CHILD, title="Renamed")


@pytest.mark.anyio
async def test_execution_file_authority_joins_concurrent_admission_before_reading():
    port = Stored()
    coordinator = ContextAdmissionCoordinator()
    queries = ContextRuntimeQueries(
        port,
        coordinator=coordinator,
        defaults=ExecutionSettings(),
        materializer=Materializer(),
    )
    entered = anyio.Event()
    completed = anyio.Event()

    async def freeze():
        entered.set()
        current, policy = await queries.runtime_file_authority(CHILD)
        assert current.record == policy.lineage.nodes[-1]
        assert policy.goal_epoch == 1
        assert current.record.title == "Concurrent change"
        completed.set()

    async with anyio.create_task_group() as group:
        async with coordinator.hold():
            group.start_soon(freeze)
            await entered.wait()
            port.declare(CHILD, title="Concurrent change", permission_goal_epoch=1)
            assert not completed.is_set()
        await completed.wait()


@pytest.mark.anyio
async def test_file_authority_refuses_a_stale_permission_epoch_and_closed_lineage():
    port = Stored()
    queries = ContextRuntimeQueries(
        port,
        coordinator=ContextAdmissionCoordinator(),
        defaults=ExecutionSettings(),
        materializer=Materializer(),
    )
    state = port.now_at_once(CHILD)
    port.declare(CHILD, permission_goal_epoch=1)
    with pytest.raises(ContextCommandRefused):
        await queries.runtime_file_policy(state)
    port.declare(ROOT, lifecycle=ContextLifecycle.CLOSED)
    with pytest.raises(ContextCommandRefused):
        await queries.runtime_file_authority(CHILD)
