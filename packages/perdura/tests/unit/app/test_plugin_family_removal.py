"""Family removal preflights current Instance and Context Plugin references."""

from helpers.plugin_removal import (
    PluginRemovalRuntime,
    binding,
    context_state,
    dashboard_call,
    package,
    use_cases,
)
from perdura.contracts.dashboard.plugins import (
    PluginFamilyRemovalRefusalKind,
    PluginRemovalRefusalKind,
)
from perdura.kernel.instance.plugin_commands import REMOVE_INSTANCE_PLUGIN
from perdura.primitive.identities import ContextId, PluginVersion


async def test_family_removal_submits_every_version_when_all_are_removable() -> None:
    runtime = PluginRemovalRuntime(
        packages=(package("acme", "1.0.0"), package("acme", "1.1.0"))
    )

    result = await use_cases().dashboard_remove_family(
        dashboard_call("delete-acme"), runtime, name="acme"
    )

    view = result.unwrap()
    assert view.refusal is None
    assert {str(command.data.version) for command in runtime.submitted} == {
        "1.0.0",
        "1.1.0",
    }
    assert all(command.name == REMOVE_INSTANCE_PLUGIN for command in runtime.submitted)
    assert len({command.command_id for command in runtime.submitted}) == 2


async def test_family_removal_is_refused_wholesale_when_one_version_is_bound() -> None:
    runtime = PluginRemovalRuntime(
        packages=(package("acme", "1.0.0"), package("acme", "1.1.0")),
        instance_bindings=(binding("acme", "1.1.0"),),
    )

    result = await use_cases().dashboard_remove_family(
        dashboard_call("delete-acme"), runtime, name="acme"
    )

    view = result.unwrap()
    assert runtime.submitted == []
    assert view.refusal is not None
    assert view.refusal.kind is PluginFamilyRemovalRefusalKind.BLOCKED
    blocked = {item.version: item.refusal.kind for item in view.refusal.blocked}
    assert blocked == {PluginVersion("1.1.0"): PluginRemovalRefusalKind.BOUND}


async def test_family_removal_lists_every_instance_and_context_blocker() -> None:
    context_binding = binding("acme", "1.1.0")
    runtime = PluginRemovalRuntime(
        packages=(package("acme", "1.0.0"), package("acme", "1.1.0")),
        instance_bindings=(binding("acme", "1.0.0"),),
        contexts=(
            (
                ContextId("root"),
                context_state(
                    ContextId("root"),
                    pins=(context_binding,),
                    bindings=(context_binding,),
                ),
            ),
        ),
    )

    result = await use_cases().dashboard_remove_family(
        dashboard_call("delete-acme"), runtime, name="acme"
    )

    view = result.unwrap()
    assert runtime.submitted == []
    assert view.refusal is not None
    assert view.refusal.kind is PluginFamilyRemovalRefusalKind.BLOCKED
    blocked = {item.version: item.refusal.kind for item in view.refusal.blocked}
    assert blocked == {
        PluginVersion("1.0.0"): PluginRemovalRefusalKind.BOUND,
        PluginVersion("1.1.0"): PluginRemovalRefusalKind.BOUND,
    }


async def test_family_removal_refuses_every_builtin_version() -> None:
    runtime = PluginRemovalRuntime()

    result = await use_cases(
        builtins=(("feishu", "1.0.0"), ("feishu", "1.1.0"))
    ).dashboard_remove_family(dashboard_call("delete-feishu"), runtime, name="feishu")

    view = result.unwrap()
    assert runtime.submitted == []
    assert view.refusal is not None
    assert view.refusal.kind is PluginFamilyRemovalRefusalKind.BLOCKED
    reasons = {item.version: item.refusal.kind for item in view.refusal.blocked}
    assert reasons == {
        PluginVersion("1.0.0"): PluginRemovalRefusalKind.BUILTIN,
        PluginVersion("1.1.0"): PluginRemovalRefusalKind.BUILTIN,
    }


async def test_family_removal_of_an_absent_name_reports_absence() -> None:
    runtime = PluginRemovalRuntime(packages=(package("other", "1.0.0"),))

    result = await use_cases().dashboard_remove_family(
        dashboard_call("delete-ghost"), runtime, name="ghost"
    )

    assert runtime.submitted == []
    assert result.unwrap().refusal is not None
    assert result.unwrap().refusal.kind is PluginFamilyRemovalRefusalKind.ABSENT


async def test_family_reason_matches_single_version_live_context_refusal() -> None:
    retained_binding = binding("acme", "1.0.0")
    runtime = PluginRemovalRuntime(
        packages=(package("acme", "1.0.0"),),
        contexts=(
            (
                ContextId("root"),
                context_state(
                    ContextId("root"),
                    pins=(retained_binding,),
                    bindings=(retained_binding,),
                ),
            ),
        ),
    )
    cases = use_cases()

    per_version = (
        await cases.dashboard_remove(
            dashboard_call("remove-acme-1"), runtime, name="acme", version="1.0.0"
        )
    ).unwrap()
    family = (
        await cases.dashboard_remove_family(
            dashboard_call("delete-acme"), runtime, name="acme"
        )
    ).unwrap()

    assert per_version.refusal is not None
    assert per_version.refusal.kind is PluginRemovalRefusalKind.BOUND
    assert family.refusal is not None
    assert family.refusal.kind is PluginFamilyRemovalRefusalKind.BLOCKED
    assert family.refusal.blocked[0].refusal == per_version.refusal
    assert runtime.submitted == []
