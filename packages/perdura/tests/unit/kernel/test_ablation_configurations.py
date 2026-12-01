"""The ablation configurations are closed, each withdraws one component, and
the default is the complete runtime.

Every switch is on at the default, the shipped configuration resolves to that
default, every other configuration differs from it in exactly one component,
and a combination no configuration names cannot be constructed at all.
"""

from __future__ import annotations

import pytest
from perdura.abi.notice.agent_context import TranscriptPresentation
from perdura.abi.plugin.provider import (
    PromptCacheDirective,
    fingerprint_prompt_cache_prefix,
)
from perdura.kernel.ablation import (
    LADDER_SWITCH_NAMES,
    NON_LADDER_SWITCH_NAMES,
    AblationLevel,
    AblationPolicy,
    ResearchSubAblation,
)
from perdura.kernel.config import RuntimeConfig, StepExecutionConfig
from pydantic import ValidationError

# The component each configuration withdraws, as the switches it turns off.
# The work lifecycle carries its event wake with it.
_WITHDRAWN = {
    AblationLevel.MINUS_N: {"namespace_persistence"},
    AblationLevel.MINUS_L: {"past_is_retrievable"},
    AblationLevel.MINUS_W: {"commitment_authority", "event_wake"},
    AblationLevel.MINUS_PI: {"context_bounded"},
}


def _runtime_config() -> RuntimeConfig:
    return RuntimeConfig(
        step_execution=StepExecutionConfig(runtime_operation_timeout_seconds=300.0),
    )


def test_the_default_runtime_holds_every_component() -> None:
    policy = _runtime_config().ablation

    assert policy.level is AblationLevel.FULL
    assert all(policy.switch_states().values())
    assert set(policy.switch_states()) == set(LADDER_SWITCH_NAMES) | set(
        NON_LADDER_SWITCH_NAMES
    )
    assert policy.research_reason is None


@pytest.mark.parametrize("level", sorted(_WITHDRAWN), ids=str)
def test_each_configuration_withdraws_exactly_one_component(
    level: AblationLevel,
) -> None:
    resolved = AblationPolicy(level=level).switch_states()

    assert {name for name, held in resolved.items() if not held} == _WITHDRAWN[level]


def test_an_ordinary_prefix_is_a_different_cache_identity() -> None:
    projecting = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content="front",
        first_user_prefix="turn",
    )
    omitted = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content="front",
        first_user_prefix="turn",
        transcript_presentation=None,
    )
    ordinary = fingerprint_prompt_cache_prefix(
        system_role="system",
        system_content="front",
        first_user_prefix="turn",
        transcript_presentation=TranscriptPresentation.ORDINARY_TRANSCRIPT.value,
    )

    assert projecting == omitted
    assert ordinary != projecting


def test_a_projecting_cache_directive_omits_the_presentation() -> None:
    fingerprint = "ab" * 32

    with pytest.raises(ValidationError):
        PromptCacheDirective(
            message_index=0,
            content_characters=1,
            fingerprint=fingerprint,
            transcript_presentation=TranscriptPresentation.STATE_PROJECTING,
        )
    recorded = PromptCacheDirective(
        message_index=0,
        content_characters=1,
        fingerprint=fingerprint,
        transcript_presentation=TranscriptPresentation.ORDINARY_TRANSCRIPT,
    )

    assert (
        recorded.transcript_presentation is TranscriptPresentation.ORDINARY_TRANSCRIPT
    )


def test_every_configuration_is_named() -> None:
    assert set(AblationLevel) == {AblationLevel.FULL, *_WITHDRAWN}


def test_a_configuration_outside_the_set_is_refused() -> None:
    with pytest.raises(ValidationError):
        AblationPolicy.model_validate({"level": "c3"})


def test_a_switch_combination_outside_the_set_is_unrepresentable() -> None:
    with pytest.raises(ValidationError):
        AblationPolicy.model_validate(
            {"level": "minus_n", "past_is_retrievable": False}
        )


def test_a_non_component_withdrawal_records_its_reason() -> None:
    policy = AblationPolicy(
        research=ResearchSubAblation(guide=False, reason="appendix A.3"),
    )

    assert policy.guide is False
    assert policy.effect_settlement is True
    assert policy.research_reason == "appendix A.3"
    assert all(policy.switch_states()[name] for name in LADDER_SWITCH_NAMES)


def test_a_non_component_withdrawal_without_a_reason_is_refused() -> None:
    with pytest.raises(ValidationError):
        ResearchSubAblation.model_validate({"guide": False})


def test_an_override_that_withdraws_nothing_is_refused() -> None:
    with pytest.raises(ValidationError):
        ResearchSubAblation(reason="records a change it does not make")


@pytest.mark.parametrize("level", sorted(_WITHDRAWN), ids=str)
def test_a_research_sub_ablation_is_held_at_the_complete_runtime(
    level: AblationLevel,
) -> None:
    with pytest.raises(ValidationError):
        AblationPolicy(
            level=level,
            research=ResearchSubAblation(guide=False, reason="appendix A.3"),
        )
