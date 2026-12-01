from __future__ import annotations

from helpers.instance_state import build_empty_instance_settings
from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.instance.settings import (
    apply_instance_settings_patch,
    decide_instance_secret_binding_set,
    reduce_instance_secret_binding_set,
)
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsPatch,
    InstanceSettingsState,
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


@given(
    seed=st.integers(),
    observation_window=st.integers(min_value=1, max_value=10_000),
    ceiling_headroom=st.integers(min_value=0, max_value=10_000),
)
def test_patch_application_is_deterministic_and_idempotent(
    seed: int,
    observation_window: int,
    ceiling_headroom: int,
) -> None:
    """`observation_window_ceiling` is patched alongside `observation_window`,
    always at least as large, so the generated pair always satisfies
    `InstanceSettingsState`'s own ceiling-vs-window validator (authorized
    follow-up to APPEND-005/006, resolving
    `ceiling-window-bound-not-enforced-at-write-time`)."""

    state = build_empty_instance_settings()
    patch = InstanceSettingsPatch(
        seed=seed,
        observation_window=observation_window,
        observation_window_ceiling=observation_window + ceiling_headroom,
    )

    once = apply_instance_settings_patch(state, patch)
    twice = apply_instance_settings_patch(once, patch)

    assert once == twice
    assert apply_instance_settings_patch(state, patch) == once


@given(timezone=st.sampled_from(("UTC", "Asia/Shanghai", "Europe/London")))
def test_timezone_reset_is_deterministic_and_removes_ownership(timezone: str) -> None:
    state = InstanceSettingsState(
        user_timezone=timezone,
        explicit_fields=(InstanceSettingField.USER_TIMEZONE,),
    )
    patch = InstanceSettingsPatch(reset_fields=(InstanceSettingField.USER_TIMEZONE,))

    once = apply_instance_settings_patch(state, patch)
    twice = apply_instance_settings_patch(once, patch)

    assert once == twice
    assert once.user_timezone is None
    assert InstanceSettingField.USER_TIMEZONE not in once.explicit_fields


@given(
    names=st.lists(
        st.from_regex(r"[A-Z][A-Z0-9_]{0,20}", fullmatch=True),
        min_size=1,
        max_size=20,
        unique=True,
    )
)
def test_secret_binding_reduction_has_canonical_order(names: list[str]) -> None:
    state = build_empty_instance_settings()
    reduced = state
    for index, name in enumerate(names):
        command = SetInstanceSecretBinding(
            binding_identity=derive_secret_binding_id(
                CommandId("snapshot-fixture:test_instance_settings_reducer.py"),
                SecretName(name),
            ),
            name=SecretName(name),
            secret_revision=SecretRevision(f"opaque-{index}"),
            message_id=MessageId(f"message-{index}"),
            occurred_at=OccurredAt(float(index)),
            caused_by=None,
        )
        payload = decide_instance_secret_binding_set(command, reduced)
        reduced = reduce_instance_secret_binding_set(reduced, payload)

    assert [binding.name for binding in reduced.secret_bindings] == sorted(names)
