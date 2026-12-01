from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_commands import (
    ActivateInstancePlugin,
    decide_activate_instance_plugin,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.plugin_activation import PluginActivationPhase
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)


def test_instance_activation_records_the_exact_current_target() -> None:
    name = PluginName("memory")
    state = InstancePluginState(
        bindings=(
            PluginBinding(
                name=name,
                version=PluginVersion("1.0.0"),
                content_digest=PluginContentDigest("a" * 64),
                binding_message_id=MessageId("binding-1"),
            ),
        )
    )
    target = state.activation_target(name)
    if target is None:
        raise AssertionError("expected activation target")

    message = decide_activate_instance_plugin(
        ActivateInstancePlugin(
            name=name,
            target=target,
            message_id=MessageId("activated-1"),
            occurred_at=OccurredAt(2.0),
        ),
        state,
    )[0]
    activated = reduce_instance_plugin_message(state, message)

    outcome = activated.activation(name)
    if outcome is None:
        raise AssertionError("expected activation outcome")
    assert outcome.phase is PluginActivationPhase.ACTIVE
    assert outcome.target == target
