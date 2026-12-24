import pytest
from helpers.instance_rows import instance_rows, run_command
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message import Message
from perdura.abi.plugin.activation_diagnostics import (
    PluginActivationDiagnostic,
    PluginActivationLoadPhase,
)
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_commands import (
    ActivateInstancePlugin,
    FailInstancePluginActivation,
)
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
from pydantic import BaseModel

_NAME = PluginName("calculator-workbench")
_BINDING = PluginBinding(
    name=_NAME,
    version=PluginVersion("1.0.0"),
    content_digest=PluginContentDigest("a" * 64),
    binding_message_id=MessageId("binding-1"),
)


def _run(
    state: InstancePluginState, data: BaseModel
) -> tuple[InstancePluginState, tuple[Message, ...]]:
    rows, facts = run_command(instance_rows(plugins=state), data)
    return rows.plugins, facts


def _after(state: InstancePluginState, data: BaseModel) -> InstancePluginState:
    return _run(state, data)[0]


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

    active = _after(state, command)

    activation = active.activation(_NAME)
    if activation is None:
        raise AssertionError("expected Instance Plugin activation")
    assert activation.phase is PluginActivationPhase.ACTIVE
    assert activation.target == command.target
    assert activation.outcome_message_id == MessageId("activated-1")
    assert _run(active, command) == (active, ())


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
        _after(_state(), command)


def test_instance_activation_failure_replaces_current_outcome() -> None:
    state = _state()
    target = _target()
    active = _after(
        state,
        ActivateInstancePlugin(
            name=_NAME,
            target=target,
            message_id=MessageId("activated-1"),
            occurred_at=OccurredAt(2.0),
        ),
    )

    failed = _after(
        active,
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
    )

    activation = failed.activation(_NAME)
    if activation is None:
        raise AssertionError("expected failed Instance Plugin activation")
    assert activation.phase is PluginActivationPhase.FAILED
    assert activation.diagnostic is not None
    assert activation.diagnostic.exception_type == "ValueError"
