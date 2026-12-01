import pytest
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.activation_diagnostics import (
    PluginActivationDiagnostic,
    PluginActivationLoadPhase,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_commands import (
    ActivateInstancePlugin,
    FailInstancePluginActivation,
    decide_activate_instance_plugin,
    decide_fail_instance_plugin_activation,
)
from perdura.kernel.instance.plugin_messages import reduce_instance_plugin_message
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationTarget,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)

_NAME = PluginName("calculator-workbench")
_BINDING = PluginBinding(
    name=_NAME,
    version=PluginVersion("1.0.0"),
    content_digest=PluginContentDigest("a" * 64),
    binding_message_id=MessageId("binding-1"),
)


def _state() -> InstancePluginState:
    return InstancePluginState(bindings=(_BINDING,))


def _target() -> PluginActivationTarget:
    target = _state().activation_target(_NAME)
    if target is None:
        raise AssertionError("expected Instance Plugin activation target")
    return target


def test_instance_activation_success_is_canonical_and_idempotent() -> None:
    state = _state()
    command = ActivateInstancePlugin(
        name=_NAME,
        target=_target(),
        message_id=MessageId("activated-1"),
        occurred_at=OccurredAt(2.0),
    )

    messages = decide_activate_instance_plugin(command, state)
    active = reduce_instance_plugin_message(state, messages[0])

    activation = active.activation(_NAME)
    if activation is None:
        raise AssertionError("expected Instance Plugin activation")
    assert activation.phase is PluginActivationPhase.ACTIVE
    assert activation.target == command.target
    assert activation.outcome_message_id == MessageId("activated-1")
    assert decide_activate_instance_plugin(command, active) == ()


def test_instance_activation_rejects_a_stale_binding_target() -> None:
    command = ActivateInstancePlugin(
        name=_NAME,
        target=_target().model_copy(
            update={"binding_message_id": MessageId("stale-binding")}
        ),
        message_id=MessageId("activated-stale"),
        occurred_at=OccurredAt(2.0),
    )

    with pytest.raises(ValueError, match="stale activation target"):
        decide_activate_instance_plugin(command, _state())


def test_instance_activation_failure_replaces_current_outcome() -> None:
    state = _state()
    target = _target()
    activated_message = decide_activate_instance_plugin(
        ActivateInstancePlugin(
            name=_NAME,
            target=target,
            message_id=MessageId("activated-1"),
            occurred_at=OccurredAt(2.0),
        ),
        state,
    )[0]
    active = reduce_instance_plugin_message(state, activated_message)
    failed_message = decide_fail_instance_plugin_activation(
        FailInstancePluginActivation(
            name=_NAME,
            target=target,
            diagnostic=PluginActivationDiagnostic(
                phase=PluginActivationLoadPhase.ENTRYPOINT,
                exception_type="ValueError",
                developer=DeveloperDiagnostic(summary="registration failed"),
                agent_sentence="registration failed",
            ),
            message_id=MessageId("failed-1"),
            occurred_at=OccurredAt(3.0),
        ),
        active,
    )[0]

    failed = reduce_instance_plugin_message(active, failed_message)
    activation = failed.activation(_NAME)
    if activation is None:
        raise AssertionError("expected failed Instance Plugin activation")
    assert activation.phase is PluginActivationPhase.FAILED
    assert activation.diagnostic is not None
    assert activation.diagnostic.exception_type == "ValueError"
