from __future__ import annotations

import pytest
from helpers.instance_rows import InstanceDesk, instance_rows, run_command
from helpers.instance_state import build_empty_instance_settings
from perdura.abi.execution.context import ExecutionContextSettingsPatch
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.settings_fields import SETTINGS_FIELDS
from perdura.abi.notice.message import Message
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.instance.settings import (
    apply_instance_settings_patch,
    instance_execution_settings,
)
from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceModelSettings,
    InstanceSecretBindingRemoved,
    InstanceSecretBindingSet,
    InstanceSettingField,
    InstanceSettingsChanged,
    InstanceSettingsPatch,
    InstanceSettingsState,
    RemoveInstanceSecretBinding,
    SetInstanceSecretBinding,
)
from perdura.kernel.messaging.idempotency import derive_secret_binding_id
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    SecretName,
    SecretRevision,
)
from pydantic import BaseModel, ValidationError


def _run(
    state: InstanceSettingsState, data: BaseModel
) -> tuple[InstanceSettingsState, tuple[Message, ...]]:
    rows, facts = run_command(instance_rows(settings=state), data)
    return rows.settings, facts


def _after(state: InstanceSettingsState, data: BaseModel) -> InstanceSettingsState:
    return _run(state, data)[0]


def _change(patch: InstanceSettingsPatch) -> ChangeInstanceSettings:
    return ChangeInstanceSettings(
        patch=patch,
        message_id=MessageId("settings-1"),
        occurred_at=OccurredAt(10.0),
        caused_by=None,
    )


def _set(name: str, revision: str) -> SetInstanceSecretBinding:
    return SetInstanceSecretBinding(
        binding_identity=derive_secret_binding_id(
            CommandId("snapshot-fixture:test_settings.py"), SecretName(name)
        ),
        name=SecretName(name),
        secret_revision=SecretRevision(revision),
        message_id=MessageId("secret-set-1"),
        occurred_at=OccurredAt(11.0),
        caused_by=None,
    )


def _remove(name: str) -> RemoveInstanceSecretBinding:
    return RemoveInstanceSecretBinding(
        name=SecretName(name),
        message_id=MessageId("secret-remove-1"),
        occurred_at=OccurredAt(12.0),
        caused_by=None,
    )


def test_instance_model_settings_context_window_defaults_to_128000() -> None:
    """TOKEN-BUDGET-003: a model configured without an explicit window still
    participates in the token-based compaction decision instead of comparing
    against nothing."""
    model = InstanceModelSettings(
        model_id="primary",
        model_name="provider/model",
        protocol="provider",
    )

    assert model.context_window == 128_000


def test_instance_model_settings_context_window_rejects_zero() -> None:
    """The bound moves to ge=1: a persisted 0 is now a decode failure rather
    than a division by a zero budget."""
    with pytest.raises(ValidationError):
        InstanceModelSettings(
            model_id="primary",
            model_name="provider/model",
            protocol="provider",
            context_window=0,
        )


def test_settings_patch_rejects_replay_retained_calls() -> None:
    with pytest.raises(ValidationError):
        InstanceSettingsPatch.model_validate({"replay_retained_calls": True})


def test_field_free_instance_settings_changed_rejects_code_context_limit() -> None:
    """TOKEN-BUDGET-004: the live shape has no field, alias, or ignored key for
    the removed setting -- a payload naming it is a decode failure, not a
    silent no-op."""
    with pytest.raises(ValidationError):
        InstanceSettingsChanged.model_validate(
            {"patch": {"seed": 7, "code_context_limit": 32_000}}
        )


def test_settings_patch_accepts_only_instance_settings_fields() -> None:
    patch = InstanceSettingsPatch(
        default_model_id="primary",
        seed=7,
        temperature=0.25,
        models=(
            InstanceModelSettings(
                model_id="primary",
                model_name="provider/model",
                protocol="provider",
                api_key_ref=SecretName("PRIMARY_API_KEY"),
            ),
        ),
        context_budget_measured_factor=0.9,
        context_budget_estimated_factor=0.85,
        observation_window=8,
        observation_window_ceiling=24,
        user_timezone="Asia/Shanghai",
        interaction_popup_enabled=False,
        interaction_sound_enabled=True,
        subagents_enabled=False,
        trace_enabled=False,
        retention_max_traces=25,
        retention_max_diagnostics=250,
        evaluation_preset=True,
        sandbox=SandboxMode.READ_ONLY,
        retry={
            "max_attempts": 4,
            "wait_min": 0.5,
            "wait_max": 10.0,
            "wait_multiplier": 2.0,
        },
    )

    reduced = _after(build_empty_instance_settings(), _change(patch))

    assert reduced.default_model_id == "primary"
    assert reduced.models[0].model_id == "primary"
    assert reduced.models[0].protocol == "provider"
    assert reduced.models[0].api_key_ref == SecretName("PRIMARY_API_KEY")
    assert reduced.retry.max_attempts == 4
    assert reduced.interaction_popup_enabled is False
    assert reduced.interaction_sound_enabled is True
    assert reduced.subagents_enabled is False
    assert reduced.trace_enabled is False
    assert reduced.retention_max_traces == 25
    assert reduced.retention_max_diagnostics == 250
    assert reduced.evaluation_preset is True
    assert reduced.sandbox is SandboxMode.READ_ONLY
    instance_fields = {
        InstanceSettingField(field.name)
        for field in SETTINGS_FIELDS
        if OwnerScopeKind.INSTANCE in field.settings_plane_scopes
    }
    assert set(reduced.explicit_fields) == instance_fields - {
        InstanceSettingField.APPROVAL,
        InstanceSettingField.NETWORK,
    }
    assert reduced.secret_bindings == ()

    with pytest.raises(ValidationError):
        InstanceSettingsPatch.model_validate({"strategy_kind": "react"})
    with pytest.raises(ValidationError):
        InstanceSettingsPatch.model_validate(
            {"plugins": {"instances": {"example": {"enabled": True}}}}
        )
    with pytest.raises(ValidationError):
        InstanceModelSettings.model_validate(
            {
                "model_name": "provider/model",
                "model_id": "primary",
                "protocol": "provider",
                "api_key": "plaintext",  # pragma: allowlist secret
            }
        )
    with pytest.raises(ValidationError):
        InstanceModelSettings.model_validate(
            {
                "model_name": "provider/model",
                "model_id": "primary",
                "protocol": "provider",
                "args": ["not", "a", "mapping"],
            }
        )


def test_settings_patch_is_complete_nonempty_and_deterministic() -> None:
    state = InstanceSettingsState(
        seed=1,
        temperature=0.1,
    )
    patch = InstanceSettingsPatch(seed=2, observation_window=20)

    first = apply_instance_settings_patch(state, patch)
    second = apply_instance_settings_patch(state, patch)

    assert first == second
    assert first.seed == 2
    assert first.temperature == 0.1
    assert first.observation_window == 20
    with pytest.raises(ValidationError):
        InstanceSettingsPatch()


def test_timezone_assignment_and_reset_cannot_conflict() -> None:
    with pytest.raises(ValidationError, match=r"USER_TIMEZONE.*assigned and reset"):
        InstanceSettingsPatch(
            user_timezone="Asia/Shanghai",
            reset_fields=(InstanceSettingField.USER_TIMEZONE,),
        )


def test_any_setting_a_scope_owns_can_be_given_up() -> None:
    """Ownership is a property of every setting, not of the timezone alone.

    A scope that set a value must be able to stop owning it; what returning it
    means differs per field — a host-supplied field loses its value, every
    other keeps it — and that difference lives in the reducer, not in a list of
    which fields may be named here.
    """
    state = InstanceSettingsState(
        seed=7,
        explicit_fields=(InstanceSettingField.SEED,),
    )

    reduced = apply_instance_settings_patch(
        state,
        InstanceSettingsPatch(reset_fields=(InstanceSettingField.SEED,)),
    )

    assert reduced.explicit_fields == ()
    assert reduced.seed == 7


def test_timezone_reset_and_other_assignment_are_one_patch() -> None:
    initial = InstanceSettingsState(
        temperature=0.0,
        user_timezone="Asia/Shanghai",
        explicit_fields=(InstanceSettingField.USER_TIMEZONE,),
    )
    change = _change(
        InstanceSettingsPatch(
            temperature=0.5,
            reset_fields=(InstanceSettingField.USER_TIMEZONE,),
        )
    )

    live = _after(initial, change)

    assert live.temperature == 0.5
    assert live.user_timezone is None
    assert set(live.explicit_fields) == {InstanceSettingField.TEMPERATURE}


def test_a_settings_change_states_its_patch_in_one_fact() -> None:
    initial = InstanceSettingsState(seed=1)
    change = _change(InstanceSettingsPatch(seed=99, observation_window=25))

    live, (message,) = _run(initial, change)

    assert message.data == InstanceSettingsChanged(patch=change.patch)
    assert live.observation_window == 25
    assert message.meta.id == change.message_id
    assert str(message.meta.name) == "instance.settings_changed"


def test_instance_settings_state_defaults_observation_window_ceiling_to_forty() -> None:
    """Pin the maintenance-cadence ceiling default (CEIL-001/CEIL-002): a
    freshly constructed `InstanceSettingsState`, with no explicit
    `observation_window_ceiling` override, reaches 40 retained-turn floor
    advances before `ceiling_triggered_maintenance_pending`
    (MAINT-001) fires unconditionally, up from the prior default of 30. This
    closes a pre-existing gap where no test pinned the numeric default at
    all, so a future accidental drift is caught here."""

    state = InstanceSettingsState()

    assert state.observation_window_ceiling == 40
    assert state.observation_window == 10


def test_observation_window_ceiling_below_window_is_refused_on_construction() -> None:
    """Authorized follow-up to APPEND-005/006 (product-owner decision,
    resolving the `ceiling-window-bound-not-enforced-at-write-time`
    deviation): `InstanceSettingsState` refuses a ceiling below its window
    directly."""

    with pytest.raises(ValidationError, match="observation_window_ceiling"):
        InstanceSettingsState(observation_window=10, observation_window_ceiling=5)


def test_a_patch_naming_only_the_window_against_an_existing_ceiling_is_refused() -> (
    None
):
    """A patch that names only `observation_window`, pushing it above the
    unchanged, pre-existing `observation_window_ceiling`, is refused by the
    same state-level validator -- `apply_instance_settings_patch` merges the
    patch onto current state and re-validates the whole result."""

    state = InstanceSettingsState(
        observation_window=10,
        observation_window_ceiling=30,
    )
    patch = InstanceSettingsPatch(observation_window=40)

    with pytest.raises(ValidationError, match="observation_window_ceiling"):
        apply_instance_settings_patch(state, patch)


def test_a_patch_naming_only_the_ceiling_against_an_existing_window_is_refused() -> (
    None
):
    """The symmetric case: a patch that only lowers the ceiling below the
    unchanged, pre-existing window is refused the same way."""

    state = InstanceSettingsState(
        observation_window=10,
        observation_window_ceiling=30,
    )
    patch = InstanceSettingsPatch(observation_window_ceiling=5)

    with pytest.raises(ValidationError, match="observation_window_ceiling"):
        apply_instance_settings_patch(state, patch)


def test_change_instance_settings_refuses_a_ceiling_below_window_before_commit() -> (
    None
):
    """The Command validates before it writes, so a `ChangeInstanceSettings` that would produce a bad
    ceiling/window pair never reaches `InstanceSettingsChanged`."""

    state = InstanceSettingsState(
        observation_window=10,
        observation_window_ceiling=30,
    )
    change = _change(InstanceSettingsPatch(observation_window_ceiling=5))

    with pytest.raises(ValidationError, match="observation_window_ceiling"):
        _after(state, change)


def test_interaction_notification_settings_reset_to_builtin_values() -> None:
    state = InstanceSettingsState(
        interaction_popup_enabled=False,
        interaction_sound_enabled=True,
        explicit_fields=(
            InstanceSettingField.INTERACTION_POPUP_ENABLED,
            InstanceSettingField.INTERACTION_SOUND_ENABLED,
        ),
    )

    reduced = apply_instance_settings_patch(
        state,
        InstanceSettingsPatch(
            reset_fields=(
                InstanceSettingField.INTERACTION_POPUP_ENABLED,
                InstanceSettingField.INTERACTION_SOUND_ENABLED,
            )
        ),
    )

    assert reduced.interaction_popup_enabled is True
    assert reduced.interaction_sound_enabled is False
    assert reduced.explicit_fields == ()


def test_secret_set_is_revision_idempotent_and_contains_no_plaintext_field() -> None:
    initial = build_empty_instance_settings()
    command = _set("MODEL_API_KEY", "revision-opaque-1")
    first, (message,) = _run(initial, command)
    payload = InstanceSecretBindingSet.model_validate(message.data)
    second = _after(first, command)

    assert first == second
    assert first.secret_bindings[0].name == SecretName("MODEL_API_KEY")
    assert first.secret_bindings[0].revision == SecretRevision("revision-opaque-1")
    assert first.secret_bindings[0].binding_identity == command.binding_identity
    assert payload.binding_identity == command.binding_identity
    marker = "private-secret-value-must-not-enter-native-facts"
    with pytest.raises(ValidationError):
        SetInstanceSecretBinding.model_validate(
            {**command.model_dump(mode="json"), "value": marker}
        )
    assert marker not in command.model_dump_json()
    assert marker not in payload.model_dump_json()
    assert marker not in first.model_dump_json()


def test_secret_set_replaces_revision_and_keeps_bindings_sorted() -> None:
    state = build_empty_instance_settings()
    beta = _after(state, _set("BETA", "r1"))
    alpha = _after(beta, _set("ALPHA", "r2"))
    updated = _after(alpha, _set("BETA", "r3"))

    assert [binding.name for binding in updated.secret_bindings] == ["ALPHA", "BETA"]
    assert updated.secret_bindings[1].revision == SecretRevision("r3")


def test_secret_remove_requires_an_existing_binding() -> None:
    initial = build_empty_instance_settings()
    command = _remove("MODEL_API_KEY")
    with pytest.raises(ValueError, match="binding does not exist"):
        _after(initial, command)

    set_command = _set("MODEL_API_KEY", "revision-1")
    bound = _after(initial, set_command)
    removed, (message,) = _run(bound, command)

    assert isinstance(message.data, InstanceSecretBindingRemoved)
    assert removed.secret_bindings == ()
    assert str(message.meta.name) == "instance.secret_binding_removed"


def test_secret_payloads_are_frozen_and_extra_forbidden() -> None:
    with pytest.raises(ValidationError):
        InstanceSecretBindingSet.model_validate(
            {"name": "SECRET", "revision": "r1", "plaintext": "hidden"}
        )
    with pytest.raises(ValidationError):
        InstanceSecretBindingRemoved.model_validate(
            {"name": "SECRET", "plaintext_hash": "forbidden"}
        )


def test_instance_execution_settings_carries_the_effective_deadlines() -> None:
    """The two effective timeout values relocated onto ExecutionSettings.

    Deadlines is not a Data Plane section; the
    caller passes the same effective bootstrap value the enforcing port reads,
    and this projection carries it through unchanged, exactly as it already
    does for sandbox_mode. There is no companion per-syscall number.
    """

    settings = instance_execution_settings(
        build_empty_instance_settings(),
        code_program_timeout_seconds=300.0,
    )

    assert settings.code_program_timeout_seconds == 300.0


def test_instance_execution_settings_deadlines_default_to_unstated() -> None:
    """A caller with no effective config to give states neither value.

    Some resolvers (task_owned_operation_executor, python_runtime_composition
    callers with no bootstrap access) build an inherited settings value only
    to read an unrelated field, such as sandbox; they must not be forced
    to fabricate a deadline they do not have.
    """

    settings = instance_execution_settings(build_empty_instance_settings())

    assert settings.code_program_timeout_seconds is None


def test_instance_execution_settings_carries_the_sandbox_in_force() -> None:
    """The caller-supplied sandbox is what a Task runs at until the instance states one."""

    settings = instance_execution_settings(
        build_empty_instance_settings(),
        sandbox=SandboxMode.READ_ONLY,
    )

    assert settings.sandbox is SandboxMode.READ_ONLY


def test_execution_context_settings_patch_rejects_deadline_fields() -> None:
    """Deadlines is readable, not patchable -- the same shape as sandbox.

    Only the operator-owned bootstrap configuration may change either value;
    a Task-owned settings patch naming one is rejected the same way a
    sandbox patch already is.
    """

    with pytest.raises(ValidationError):
        ExecutionContextSettingsPatch.model_validate(
            {"code_program_timeout_seconds": 600.0}
        )


def test_an_instance_mode_is_committed_and_reset_without_changing_other_settings() -> (
    None
):
    initial = InstanceSettingsState()
    selected = _after(
        initial, _change(InstanceSettingsPatch(sandbox=SandboxMode.FULL_ACCESS))
    )
    assert selected.sandbox is SandboxMode.FULL_ACCESS
    # full-access does not select approval never.
    assert selected.approval is ApprovalPolicy.ON_REQUEST
    assert instance_execution_settings(selected).sandbox is SandboxMode.FULL_ACCESS
    released = _after(
        selected,
        _change(InstanceSettingsPatch(reset_fields=(InstanceSettingField.SANDBOX,))),
    )
    assert released == initial


def test_resetting_subagents_enabled_restores_the_default() -> None:
    initial = InstanceSettingsState()
    hidden = _after(initial, _change(InstanceSettingsPatch(subagents_enabled=False)))
    assert hidden.subagents_enabled is False
    assert InstanceSettingField.SUBAGENTS_ENABLED in hidden.explicit_fields
    released = _after(
        hidden,
        _change(
            InstanceSettingsPatch(
                reset_fields=(InstanceSettingField.SUBAGENTS_ENABLED,)
            )
        ),
    )
    assert released.subagents_enabled is True
    assert InstanceSettingField.SUBAGENTS_ENABLED not in released.explicit_fields
    assert released == initial


def test_a_model_keeps_its_definition_identity_until_it_is_redefined() -> None:
    initial = InstanceSettingsState()
    definition = InstanceModelSettings(
        model_id="search",
        model_name="provider/search",
        protocol="provider",
        api_key_ref=SecretName("SEARCH_API_KEY"),
    )
    change = _change(InstanceSettingsPatch(models=(definition,)))
    live = _after(initial, change)
    record = live.models[0]
    assert record.definition_message_id == change.message_id

    # A new settings change with the same definition retains its lifetime.
    unchanged = _after(
        live, change.model_copy(update={"message_id": MessageId("same-definition")})
    )
    assert unchanged.models[0].definition_message_id == change.message_id
    bound = _after(unchanged, _set("SEARCH_API_KEY", "revision-1"))
    rotated = _after(bound, _set("SEARCH_API_KEY", "revision-2"))
    assert (
        rotated.secret_bindings[0].binding_identity
        == bound.secret_bindings[0].binding_identity
    )
    assert rotated.secret_bindings[0].revision != bound.secret_bindings[0].revision
    assert rotated.models[0].definition_message_id == change.message_id

    redefine = _change(
        InstanceSettingsPatch(
            models=(definition.model_copy(update={"model_name": "provider/new"}),)
        )
    ).model_copy(update={"message_id": MessageId("new-definition")})
    changed = _after(rotated, redefine)
    assert changed.models[0].definition_message_id == redefine.message_id
    removed = _after(
        changed,
        _change(InstanceSettingsPatch(models=())).model_copy(
            update={"message_id": MessageId("remove-model")}
        ),
    )
    assert removed.models == ()
    recreated = _after(
        removed, change.model_copy(update={"message_id": MessageId("recreate-model")})
    )
    assert recreated.models[0].definition_message_id == MessageId("recreate-model")
    with pytest.raises(ValidationError):
        InstanceSettingsPatch.model_validate(
            {"models": [record.model_dump(mode="json")]}
        )


def test_a_stored_retention_key_under_its_earlier_name_still_loads() -> None:
    stored = build_empty_instance_settings().model_dump(mode="json")
    stored.pop("retention_max_diagnostics")
    stored["retention_max_traces"] = 250
    stored["explicit_fields"] = ["retention_max_traces"]

    loaded = InstanceSettingsState.model_validate(stored)

    assert loaded.retention_max_traces == 250
    assert loaded.explicit_fields == (InstanceSettingField.RETENTION_MAX_TRACES,)


def test_a_released_fact_about_the_retired_window_still_reads() -> None:
    retired = "code_context_keep_steps"
    fact = InstanceSettingsChanged.model_validate(
        {"patch": {"seed": 7, retired: 6, "reset_fields": [retired, "temperature"]}}
    )

    assert fact.patch == InstanceSettingsPatch(
        seed=7, reset_fields=(InstanceSettingField.TEMPERATURE,)
    )


def test_the_host_zone_is_read_but_never_stored() -> None:
    """A zone is stored only when it was set, so the Instance follows its Host."""

    desk = InstanceDesk(InstanceRows(host_timezone="Asia/Shanghai"))
    desk.run(_change(InstanceSettingsPatch(seed=7)))
    assert desk.rows.settings.user_timezone == "Asia/Shanghai"
    assert InstanceRows(desk.held).settings.user_timezone is None

    desk.run(_change(InstanceSettingsPatch(user_timezone="Europe/London")))
    assert InstanceRows(desk.held).settings.user_timezone == "Europe/London"
