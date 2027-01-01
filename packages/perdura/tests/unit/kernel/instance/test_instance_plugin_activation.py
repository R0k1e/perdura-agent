from helpers.instance_rows import instance_rows, run_command
from perdura.abi.notice.message import Message
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_commands import ActivateInstancePlugin
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.plugin_activation import PluginActivationPhase
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from pydantic import BaseModel


def _run(
    state: InstancePluginState, data: BaseModel
) -> tuple[InstancePluginState, tuple[Message, ...]]:
    rows, facts = run_command(instance_rows(plugins=state), data)
    return rows.plugins, facts


def _after(state: InstancePluginState, data: BaseModel) -> InstancePluginState:
    return _run(state, data)[0]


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

    activated = _after(
        state,
        ActivateInstancePlugin(
            name=name,
            target=target,
            message_id=MessageId("activated-1"),
            occurred_at=OccurredAt(2.0),
        ),
    )

    outcome = activated.activation(name)
    if outcome is None:
        raise AssertionError("expected activation outcome")
    assert outcome.phase is PluginActivationPhase.ACTIVE
    assert outcome.target == target
