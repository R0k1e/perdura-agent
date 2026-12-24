"""Plugin removal eligibility follows exact Instance and Context references."""

from helpers.plugin_removal import (
    TARGET,
    TARGET_VERSION,
    PluginRemovalRuntime,
    binding,
    dashboard_call,
    held_context,
    package,
    runs_with,
    use_cases,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.manifest import PluginDependency
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.contracts.dashboard.plugins import (
    PluginCatalogVersionView,
    PluginRemovalRefusalKind,
)
from perdura.kernel.context.code_run_state import InferenceLifecycle, InferencePhase
from perdura.kernel.instance.plugin_commands import REMOVE_INSTANCE_PLUGIN
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    PluginName,
    PluginVersion,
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
            held_context(
                ContextId("root"),
                bindings=(binding(),),
            ),
        ),
    )

    view = await use_cases().catalog(runtime)

    version = view.packages[0].versions[0]
    assert version.removable is False
    assert runtime.asked == [ContextId("root")]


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
            held_context(
                ContextId("root"),
                bindings=(binding_value,),
            ),
            held_context(
                ContextId("child"),
                parent_context_id=ContextId("root"),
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
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=(
            held_context(
                ContextId("root"),
                bindings=(binding_value,),
            ),
            held_context(
                ContextId("child"),
                disabled=(TARGET,),
                parent_context_id=ContextId("root"),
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


async def test_a_closed_context_that_still_names_the_package_does_not_block_removal() -> (
    None
):
    binding_value = binding()
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),),
        contexts=(
            held_context(
                ContextId("root"),
                bindings=(binding_value,),
                lifecycle=ContextLifecycle.CLOSED,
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
    assert runtime.asked == [ContextId("root")]
    assert len(runtime.submitted) == 1
    assert runtime.submitted[0].name == REMOVE_INSTANCE_PLUGIN


async def test_a_running_inference_of_a_closed_context_still_blocks_removal() -> None:
    closed = held_context(ContextId("root"), lifecycle=ContextLifecycle.CLOSED)
    runs_with(closed, "unfinished", binding())
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),), contexts=(closed,)
    )

    result = await use_cases().dashboard_remove(
        dashboard_call("remove-while-it-runs"),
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
    assert runtime.asked == [ContextId("root")]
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
            held_context(
                ContextId("root"),
                bindings=(binding_value,),
            ),
            held_context(
                ContextId("child"),
                bindings=(binding_value,),
                parent_context_id=ContextId("root"),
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
    closed = held_context(ContextId("root"), lifecycle=ContextLifecycle.CLOSED)
    running = runs_with(closed, "run-open", binding())
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),), contexts=(closed,)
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
        raise AssertionError("A running Inference must retain its exact package")

    assert "context:root" in message
    assert str(running.origin.operation_id) not in message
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
    assert runtime.asked == []


async def test_an_inference_keeps_a_package_its_context_no_longer_names_until_it_ends() -> (
    None
):
    owner = held_context(ContextId("root"))
    running = runs_with(owner, "active", binding())
    runtime = PluginRemovalRuntime(
        packages=(package("target", "1.0.0"),), contexts=(owner,)
    )

    async def refusal(key: str):
        removed = await use_cases().dashboard_remove(
            dashboard_call(key), runtime, name="target", version="1.0.0"
        )
        return removed.unwrap().refusal

    blocked = await refusal("remove-active-inference")
    assert blocked is not None
    assert blocked.kind is PluginRemovalRefusalKind.BOUND
    assert blocked.references == ()
    assert tuple(
        (item.context_id, item.inference_id) for item in blocked.inferences
    ) == ((ContextId("root"), InferenceAddress("active")),)
    assert runtime.submitted == []

    ended = running.model_copy(
        update={
            "lifecycle": InferenceLifecycle(
                phase=InferencePhase.SUCCEEDED,
                terminal_message_id=MessageId("completed"),
                settled_at=OccurredAt(4),
            )
        }
    )
    owner.write(lambda tx: tx.put(ended))
    assert await refusal("remove-settled-inference") is None
    assert [command.name for command in runtime.submitted] == [REMOVE_INSTANCE_PLUGIN]
