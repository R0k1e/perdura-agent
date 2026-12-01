"""Failed Instance Plugin activation has one structured diagnostic authority."""

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.plugin.activation_diagnostics import (
    PluginActivationDiagnostic,
    PluginActivationLoadPhase,
)
from perdura.app.plugin.activation import (
    PluginActivationFailedError,
    plugin_activation_failure_details,
)
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationRecord,
    PluginActivationTarget,
)
from perdura.primitive.identities import MessageId


def _failed_activation() -> PluginActivationRecord:
    return PluginActivationRecord(
        target=PluginActivationTarget(binding_message_id=MessageId("binding")),
        phase=PluginActivationPhase.FAILED,
        outcome_message_id=MessageId("activation-failed"),
        diagnostic=PluginActivationDiagnostic(
            phase=PluginActivationLoadPhase.PACKAGE,
            exception_type="ValueError",
            developer=DeveloperDiagnostic(
                summary="package is absent from the Instance Catalog"
            ),
            agent_sentence="The selected Plugin package is unavailable.",
        ),
    )


def test_failed_activation_details_project_the_recorded_instance_outcome():
    error = PluginActivationFailedError(_failed_activation())

    assert plugin_activation_failure_details(error) == {
        "activation_message_id": "activation-failed",
        "phase": "package",
        "exception_type": "ValueError",
        "message": "package is absent from the Instance Catalog",
        "agent_sentence": "The selected Plugin package is unavailable.",
    }


def test_agent_error_uses_the_plain_sentence_and_keeps_internal_context_in_details():
    error = PluginActivationFailedError(_failed_activation())

    assert "The selected Plugin package is unavailable." in str(error)
    assert plugin_activation_failure_details(error)["exception_type"] == "ValueError"


def test_failed_activation_without_diagnostic_still_names_its_canonical_outcome():
    record = _failed_activation().model_copy(update={"diagnostic": None})
    error = PluginActivationFailedError(record)

    assert plugin_activation_failure_details(error) == {
        "activation_message_id": "activation-failed",
        "phase": "unknown",
        "exception_type": "UnknownPluginActivationFailure",
    }
