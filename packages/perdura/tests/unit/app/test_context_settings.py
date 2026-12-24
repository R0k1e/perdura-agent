"""Native settings retain the existing control registry and frozen provenance."""

import pytest
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.abi.tool.availability import AgentRole
from perdura.app.config.owner_scoped_secrets import ScopedSecretFieldState
from perdura.app.config.scoped_settings import (
    ScopedModelsSettingsPatch,
    ScopedProfileSettingsPatch,
    ScopedSettingsPatch,
)
from perdura.app.config.scoped_settings_document import (
    build_context_settings_document,
    context_settings_intent,
)
from perdura.app.context_settings_use_cases import ContextSecretDecisionRequest
from perdura.contracts.dashboard.settings import ProviderOptionsCatalogView
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.primitive.identities import ContextId, InferenceAddress


def test_frozen_document_uses_exact_owner_revision_and_same_field_controls():
    parent = ContextRecord(
        context_id=ContextId("root"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Root",
        instructions="",
        revision=3,
        declarations=ContextDeclarations(
            settings=ExecutionSettings(user_timezone="Asia/Tokyo")
        ),
    )
    child = ContextRecord(
        context_id=ContextId("leaf"),
        parent_context_id=parent.context_id,
        layer=AgentRole.WORKSPACE,
        title="Leaf",
        instructions="",
        revision=7,
    )
    frozen = resolve_context(ContextLineage(nodes=(parent, child)))
    document = build_context_settings_document(
        configuration=frozen,
        context_id=child.context_id,
        inference_id=InferenceAddress("run"),
        read_only=True,
        provider_options_catalog=ProviderOptionsCatalogView(protocol_details=()),
        instance_model_ids=(),
        secret_field_state=ScopedSecretFieldState(),
    )
    assert document.revision == 7
    assert document.read_only
    assert document.lineage == frozen.lineage
    fields = {str(item.key): item for item in document.fields}
    timezone = fields["profile.user_timezone"]
    assert timezone.control_kind == "timezone"
    assert timezone.local_value is None
    assert timezone.effective_value == "Asia/Tokyo"
    assert timezone.origin == frozen.lineage[0]
    assert "profile.locale" not in fields
    assert all(not item.editable for item in document.fields)
    assert not any(str(item.key).startswith("system.") for item in document.fields)


def test_context_patch_preserves_explicit_null_and_rejects_instance_model_registry():
    values, fields = context_settings_intent(
        ScopedSettingsPatch(profile=ScopedProfileSettingsPatch(user_timezone=None))
    )
    assert fields == ("user_timezone",)
    assert values.user_timezone is None
    with pytest.raises(ValueError, match="unsupported"):
        context_settings_intent(
            ScopedSettingsPatch(models=ScopedModelsSettingsPatch(models=()))
        )


def test_secret_decision_validates_without_disclosing_plaintext_in_repr():
    request = ContextSecretDecisionRequest(
        expected_revision=3,
        decision=SecretLocalDecision.BIND,
        value="private-test-value",
    )
    _value_to_redact_1 = "private-test-value"
    assert _value_to_redact_1 not in repr(request)
    with pytest.raises(ValueError, match="plaintext"):
        ContextSecretDecisionRequest(
            expected_revision=3,
            decision=SecretLocalDecision.DISABLE,
            value="private-test-value",
        )
    with pytest.raises(ValueError, match="nonempty"):
        ContextSecretDecisionRequest(
            expected_revision=3, decision=SecretLocalDecision.BIND
        )
