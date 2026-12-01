"""Instance activation facts stay internal; failures return to the Run call."""

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.plugin.activation_diagnostics import (
    PluginActivationDiagnostic,
    PluginActivationLoadPhase,
)
from perdura.app.plugin.activation import (
    PluginActivationFailedError,
    plugin_activation_failure_details,
)
from perdura.kernel.instance.plugin_definitions import (
    instance_plugin_message_definitions,
)
from perdura.kernel.instance.plugin_messages import (
    INSTANCE_PLUGIN_ACTIVATED,
    INSTANCE_PLUGIN_ACTIVATION_FAILED,
)
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.primitive.identities import MessageId


def _reduce(state, message):
    del message
    return state


def test_activation_outcomes_are_instance_facts_not_run_mailbox_messages():
    definitions = {
        definition.name: definition
        for definition in instance_plugin_message_definitions(_reduce)
    }

    assert definitions[INSTANCE_PLUGIN_ACTIVATED].scope is MessageScope.INSTANCE
    assert definitions[INSTANCE_PLUGIN_ACTIVATION_FAILED].scope is MessageScope.INSTANCE


def test_failed_activation_returns_its_diagnostic_to_the_invoking_run():
    activation = PluginActivationRecord(
        target=PluginActivationTarget(binding_message_id=MessageId("binding")),
        phase=PluginActivationPhase.FAILED,
        outcome_message_id=MessageId("activation-failed"),
        diagnostic=PluginActivationDiagnostic(
            phase=PluginActivationLoadPhase.ENTRYPOINT,
            exception_type="ModuleNotFoundError",
            developer=DeveloperDiagnostic(
                summary="runtime artifact could not be resolved"
            ),
            agent_sentence="The Plugin runtime could not be loaded.",
        ),
    )

    error = PluginActivationFailedError(activation)
    details = plugin_activation_failure_details(error)

    assert details["activation_message_id"] == "activation-failed"
    assert details["agent_sentence"] == "The Plugin runtime could not be loaded."
