"""Plugin removal eligibility follows exact Instance and Context references."""

from helpers.context_execution import bind_responsible
from helpers.plugin_removal import (
    TARGET,
    TARGET_VERSION,
    PluginRemovalRuntime,
    binding,
    context_state,
    dashboard_call,
    package,
    use_cases,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.manifest import PluginDependency
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.contracts.dashboard.plugins import (
    PluginCatalogVersionView,
    PluginRemovalRefusalKind,
)
from perdura.kernel.context.code_run_state import InferenceLifecycle, InferencePhase
from perdura.kernel.context.conversation import InferenceInvocation
from perdura.kernel.context.inference_admission import (
    inference_admission_message_definition,
    native_admission_fact,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.plugin_commands import REMOVE_INSTANCE_PLUGIN
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    PluginVersion,
    RunId,
    RuntimeComponentId,
)
from returns.result import Success


def test_catalog_version_view_carries_no_removal_reason_payload() -> None:
    fields = frozenset(PluginCatalogVersionView.model_fields)

    assert "removable" in fields
    assert not any("blocker" in field or "reason" in field for field in fields)


async def test_catalog_projects_an_active_context_binding_as_not_removable() -> None:
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=(
            (
                ContextId("root"),
                context_state(
                    ContextId("root"),
                    pins=(binding(),),
                    bindings=(binding(),),
                ),
            ),
        ),
    )

    view = await use_cases().catalog(runtime)

    version = view.packages[0].versions[0]
    assert version.removable is False
    assert runtime.context_snapshot_calls == [ContextId("root")]


async def test_catalog_projects_a_dependent_package_as_not_removable() -> None:
    runtime = PluginRemovalRuntime(
        packages=(
            package("target", "1.0.0"),
            package(
                "consumer",
                "2.0.0",
                dependencies=(PluginDependency(name="target", version="1.0.0"),),
            ),
        )
    )

    view = await use_cases().catalog(runtime)

    target = next(family for family in view.packages if family.name == TARGET)
    assert target.versions[0].removable is False


async def test_catalog_projects_instance_bindings_under_the_instance_group() -> None:
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        instance_bindings=(binding(),),
    )

    view = await use_cases().catalog(runtime)

    assert tuple(item.name for item in view.bindings.instance) == (TARGET,)
    assert not hasattr(view.bindings, "context")


async def test_removal_refuses_an_absent_package() -> None:
    result = await use_cases().dashboard_remove(
        dashboard_call("remove-ghost"),
        PluginRemovalRuntime(packages=(package("target", "1.0.0"),)),
        name="ghost",
        version="9.9.9",
    )

    refusal = result.unwrap().refusal
    assert refusal is not None
    assert refusal.kind is PluginRemovalRefusalKind.ABSENT


async def test_removal_refuses_a_builtin_package() -> None:
    result = await use_cases(builtins=(("builtin", "1.0.0"),)).dashboard_remove(
        dashboard_call("remove-builtin"),
        PluginRemovalRuntime(),
        name="builtin",
        version="1.0.0",
    )

    refusal = result.unwrap().refusal
    assert refusal is not None
    assert refusal.kind is PluginRemovalRefusalKind.BUILTIN


async def test_removal_refuses_a_package_naming_instance_and_context_owners() -> None:
    binding_value = binding()
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        instance_bindings=(binding_value,),
        contexts=(
            (
                ContextId("root"),
                context_state(
                    ContextId("root"),
                    pins=(binding_value,),
                    bindings=(binding_value,),
                ),
            ),
            (
                ContextId("child"),
                context_state(
                    ContextId("child"),
                    parent_context_id=ContextId("root"),
                ),
            ),
        ),
    )

    result = await use_cases().dashboard_remove(
        dashboard_call("remove-bound"), runtime, name="target", version="1.0.0"
    )

    refusal = result.unwrap().refusal
    assert refusal is not None
    assert refusal.kind is PluginRemovalRefusalKind.BOUND
    assert tuple((item.scope, item.context_id) for item in refusal.references) == (
        (OwnerScopeKind.INSTANCE, None),
        (OwnerScopeKind.CONTEXT, ContextId("root")),
        (OwnerScopeKind.CONTEXT, ContextId("child")),
    )
    assert refusal.model_dump(mode="json")["inferences"] == []
    assert runtime.submitted == []


async def test_child_disablement_stops_its_inherited_context_reference() -> None:
    binding_value = binding()
    child = context_state(
        ContextId("child"),
        parent_context_id=ContextId("root"),
    )
    child = child.model_copy(
        update={
            "record": child.record.model_copy(
                update={"declarations": ContextDeclarations(disabled_plugins=(TARGET,))}
            )
        }
    )
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=(
            (
                ContextId("root"),
                context_state(
                    ContextId("root"),
                    pins=(binding_value,),
                    bindings=(binding_value,),
                ),
            ),
            (
                ContextId("child"),
                child,
            ),
        ),
    )

    result = await use_cases().dashboard_remove(
        dashboard_call("remove-disabled-child"),
        runtime,
        name=TARGET,
        version=TARGET_VERSION,
    )

    refusal = result.unwrap().refusal
    assert refusal is not None
    assert tuple(item.context_id for item in refusal.references) == (ContextId("root"),)


async def test_closed_context_historical_pin_does_not_block_removal() -> None:
    binding_value = binding()
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=(
            (
                ContextId("root"),
                context_state(
                    ContextId("root"),
                    pins=(binding_value,),
                    lifecycle="closed",
                ),
            ),
        ),
    )

    result = await use_cases().dashboard_remove(
        dashboard_call("remove-closed-context-pin"),
        runtime,
        name="target",
        version="1.0.0",
    )

    assert result.unwrap().refusal is None
    assert runtime.context_snapshot_calls == [ContextId("root")]
    assert runtime.contexts[ContextId("root")].definition_pins == (
        context_state(
            ContextId("root"), pins=(binding_value,), lifecycle="closed"
        ).definition_pins[0],
    )
    assert len(runtime.submitted) == 1
    assert runtime.submitted[0].name == REMOVE_INSTANCE_PLUGIN


async def test_closed_context_nonterminal_run_snapshot_still_blocks_removal() -> None:
    binding_value = binding()
    closed = context_state(
        ContextId("root"),
        pins=(binding_value,),
        lifecycle="closed",
    )
    record = closed.record.model_copy(
        update={"declarations": ContextDeclarations(plugin_bindings=(binding_value,))}
    )
    configuration = resolve_context(ContextLineage(nodes=(record,)))
    run = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=ContextId("root"),
            run_id=RunId("unfinished"),
            operation_id=OperationId("unfinished-operation"),
        ),
        responsible_endpoint_id=EndpointId("context:root"),
        driver=LlmDriverSpec(description="Removal test Run"),
        configuration=configuration,
        system_recovery_ceiling=3,
    )
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=((ContextId("root"), closed.model_copy(update={"runs": (run,)})),),
    )

    result = await use_cases().dashboard_remove(
        dashboard_call("remove-unsettled-run-snapshot"),
        runtime,
        name="target",
        version="1.0.0",
    )

    refusal = result.unwrap().refusal
    assert refusal is not None
    assert refusal.kind is PluginRemovalRefusalKind.BOUND
    assert refusal.references == ()
    assert tuple(
        (item.context_id, item.inference_id) for item in refusal.inferences
    ) == ((ContextId("root"), InferenceAddress("unfinished")),)
    assert runtime.context_snapshot_calls == [ContextId("root")]
    assert runtime.submitted == []


async def test_removal_refuses_a_package_with_exact_dependents() -> None:
    runtime = PluginRemovalRuntime(
        packages=(
            package("target", "1.0.0"),
            package(
                "consumer",
                "2.0.0",
                dependencies=(PluginDependency(name="target", version="1.0.0"),),
            ),
        )
    )

    result = await use_cases().dashboard_remove(
        dashboard_call("remove-depended-on"),
        runtime,
        name="target",
        version="1.0.0",
    )

    refusal = result.unwrap().refusal
    assert refusal is not None
    assert refusal.kind is PluginRemovalRefusalKind.DEPENDENCY
    assert tuple((item.name, item.version) for item in refusal.dependents) == (
        (PluginName("consumer"), PluginVersion("2.0.0")),
    )
    assert runtime.submitted == []


async def test_an_unreferenced_package_submits_its_exact_removal_command() -> None:
    runtime = PluginRemovalRuntime(packages=(package("target", "1.0.0"),))

    result = await use_cases().dashboard_remove(
        dashboard_call("remove-target"),
        runtime,
        name=str(TARGET),
        version=str(TARGET_VERSION),
    )

    assert isinstance(result, Success)
    view = result.unwrap()
    assert view.name == TARGET
    assert view.version == TARGET_VERSION
    assert view.refusal is None
    assert len(runtime.submitted) == 1
    assert runtime.submitted[0].name == REMOVE_INSTANCE_PLUGIN


async def test_agent_removal_reports_current_context_owners_readably() -> None:
    binding_value = binding()
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=(
            (
                ContextId("root"),
                context_state(
                    ContextId("root"),
                    pins=(binding_value,),
                    bindings=(binding_value,),
                ),
            ),
            (
                ContextId("child"),
                context_state(
                    ContextId("child"),
                    pins=(binding_value,),
                    bindings=(binding_value,),
                    parent_context_id=ContextId("root"),
                ),
            ),
        ),
    )

    try:
        await use_cases().agent_remove_prepared(
            runtime,
            target=use_cases().prepare_plugin_removal(
                runtime, name=TARGET, version=TARGET_VERSION
            ),
            idempotency_key=dashboard_call("agent-remove").idempotency_key,
        )
    except ValueError as error:
        message = str(error)
    else:
        raise AssertionError("A referenced Context package must not be removed")

    assert "context:root" in message
    assert "context:child" in message
    assert "then retry" in message


async def test_agent_refusal_names_the_context_retaining_current_execution() -> None:
    binding_value = binding()
    closed = context_state(
        ContextId("root"),
        pins=(binding_value,),
        lifecycle=ContextLifecycle.CLOSED,
    )
    record = closed.record.model_copy(
        update={"declarations": ContextDeclarations(plugin_bindings=(binding_value,))}
    )
    configuration = resolve_context(ContextLineage(nodes=(record,)))
    run = RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=ContextId("root"),
            run_id=RunId("run-open"),
            operation_id=OperationId("operation-open"),
        ),
        responsible_endpoint_id=EndpointId("context:root"),
        driver=LlmDriverSpec(description="Removal test Run"),
        configuration=configuration,
        system_recovery_ceiling=3,
    )
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=((ContextId("root"), closed.model_copy(update={"runs": (run,)})),),
    )

    try:
        await use_cases().agent_remove_prepared(
            runtime,
            target=use_cases().prepare_plugin_removal(
                runtime, name=TARGET, version=TARGET_VERSION
            ),
            idempotency_key=dashboard_call("agent-remove-run").idempotency_key,
        )
    except ValueError as error:
        message = str(error)
    else:
        raise AssertionError("A nonterminal Run must retain its exact package")

    assert "context:root" in message
    internal_execution_id = str(run.invocation.run_id)
    assert internal_execution_id not in message
    assert "then retry" in message


async def test_unopened_directory_entry_is_not_a_live_removal_reference() -> None:
    """An intent without an opened store has no Context definition pins to read."""
    runtime = PluginRemovalRuntime(packages=(package("target", "1.0.0"),))
    result = await use_cases().dashboard_remove(
        dashboard_call("remove-target"),
        runtime,
        name="target",
        version="1.0.0",
    )

    assert result.unwrap().refusal is None
    assert runtime.context_snapshot_calls == []


async def test_active_native_inference_retains_its_unbound_exact_package() -> None:
    owner = ContextId("root")
    initial = bind_responsible(
        context_state(owner, pins=(binding(),), bindings=(binding(),))
    )
    endpoint = initial.record.responsible_endpoint_id
    assert endpoint is not None
    invocation = InferenceInvocation(
        context_id=owner,
        operation_id=OperationId("active-native"),
        wake_message_id=initial.record.opened_message_id,
    )
    message = native_admission_fact(
        initial,
        invocation=invocation,
        configuration=resolve_context(ContextLineage(nodes=(initial.record,))),
        model_id="fake-model",
        endpoint_id=endpoint,
        skills=(),
        message_id=MessageId("admitted-native"),
        occurred_at=OccurredAt(3),
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("plugin-removal-test"),
        ),
    )
    admitted = inference_admission_message_definition().reducer(initial, message)
    assert isinstance(admitted, ContextState)
    active = admitted.code_runs.active_inference()
    assert active is not None
    assert not admitted.runs
    detached = admitted.model_copy(
        update={
            "record": admitted.record.model_copy(
                update={
                    "declarations": ContextDeclarations(),
                    "revision": admitted.record.revision + 1,
                }
            )
        }
    )
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=((owner, detached),),
    )
    blocked = (
        (
            await use_cases().dashboard_remove(
                dashboard_call("remove-active-inference"),
                runtime,
                name="target",
                version="1.0.0",
            )
        )
        .unwrap()
        .refusal
    )
    assert blocked is not None
    assert blocked.kind is PluginRemovalRefusalKind.BOUND
    assert blocked.references == ()
    assert tuple(
        (item.context_id, item.inference_id) for item in blocked.inferences
    ) == ((owner, InferenceAddress(str(active.origin.operation_id))),)
    assert runtime.submitted == []

    terminal = detached.model_copy(
        update={
            "code_runs": detached.code_runs.with_inference_lifecycle(
                active.origin.operation_id,
                InferenceLifecycle(
                    phase=InferencePhase.SUCCEEDED,
                    terminal_message_id=MessageId("completed-native"),
                    settled_at=OccurredAt(4),
                ),
            )
        }
    )
    completed = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=((owner, terminal),),
    )
    allowed = (
        await use_cases().dashboard_remove(
            dashboard_call("remove-settled-inference"),
            completed,
            name="target",
            version="1.0.0",
        )
    ).unwrap()
    assert allowed.refusal is None
    assert len(completed.submitted) == 1
    assert completed.submitted[0].name == REMOVE_INSTANCE_PLUGIN
