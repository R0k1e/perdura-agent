"""The Skills a running Inference works with, changed by the code it runs.

The change is written to the latest Inference, and the next one starts with
the Skills this one ended with.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_rows import kept_configuration
from perdura.kernel.context.rows import (
    INFERENCE,
    OPERATION,
    ContextTransaction,
    latest,
)
from perdura.kernel.context.skill.commands import (
    ACTIVATE_INFERENCE_SKILL,
    DEACTIVATE_INFERENCE_SKILL,
    INFERENCE_SKILL_ACTIVATED,
    INFERENCE_SKILL_DEACTIVATED,
    ActivateInferenceSkill,
    DeactivateInferenceSkill,
    InferenceSkillActivated,
    InferenceSkillChange,
    InferenceSkillDeactivated,
    RunSkillRefusalReason,
    RunSkillRefused,
    SkillAvailability,
)
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.kernel.inbox.claims import calling_code
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName


def skill_commands(
    skill_is_effective: SkillAvailability,
) -> dict[CommandName, RowCommand[ContextTransaction]]:
    """The two Skill changes, given how a configuration offers its Skills."""

    def activate(tx: ContextTransaction, data: ActivateInferenceSkill) -> None:
        inference = _calling_inference(tx, data, call="skill_activate")
        if not skill_is_effective(
            kept_configuration(tx, inference.configuration_ref),
            data.plugin_name,
            data.name,
        ):
            raise RunSkillRefused(RunSkillRefusalReason.NOT_EFFECTIVE, data.name)
        pins = inference.effective_skills
        if any(pin.name == data.name for pin in pins):
            raise RunSkillRefused(RunSkillRefusalReason.ALREADY_ACTIVE, data.name)
        _write(
            tx,
            inference,
            (
                *pins,
                ExecutionSkillPin(
                    plugin_name=data.plugin_name,
                    name=data.name,
                    activation_message_id=data.message_id,
                ),
            ),
        )
        tx.fact(
            data.message_id,
            INFERENCE_SKILL_ACTIVATED,
            InferenceSkillActivated(
                context_id=data.context_id,
                inference_id=data.inference_id,
                operation_id=data.operation_id,
                claim_id=data.claim_id,
                name=data.name,
                plugin_name=data.plugin_name,
            ),
            at=data.occurred_at,
            source=data.source,
        )

    return {
        ACTIVATE_INFERENCE_SKILL: row_command(ActivateInferenceSkill, activate),
        DEACTIVATE_INFERENCE_SKILL: row_command(DeactivateInferenceSkill, deactivate),
    }


def deactivate(tx: ContextTransaction, data: DeactivateInferenceSkill) -> None:
    inference = _calling_inference(tx, data, call="skill_deactivate")
    pins = inference.effective_skills
    kept = tuple(pin for pin in pins if pin.name != data.name)
    if len(kept) == len(pins):
        raise RunSkillRefused(RunSkillRefusalReason.NOT_ACTIVE, data.name)
    _write(tx, inference, kept)
    tx.fact(
        data.message_id,
        INFERENCE_SKILL_DEACTIVATED,
        InferenceSkillDeactivated(
            context_id=data.context_id,
            inference_id=data.inference_id,
            operation_id=data.operation_id,
            claim_id=data.claim_id,
            name=data.name,
        ),
        at=data.occurred_at,
        source=data.source,
    )


def _calling_inference(
    tx: ContextTransaction, data: InferenceSkillChange, *, call: str
) -> InferenceAdmission:
    """The latest Inference, when a live call of its code asks for this change."""

    context, inference = tx.context, latest(tx, INFERENCE)
    operation = tx.get(OPERATION, str(data.operation_id))
    claim = None if operation is None else calling_code(tx, operation)
    if (
        data.context_id != context.context_id
        or context.opened_message_id is None
        or context.lifecycle is not ContextLifecycle.OPEN
        or inference is None
        or inference.origin.operation_id != data.inference_id
        or operation is None
        or claim is None
        or claim.claim_id != data.claim_id
        or str(operation.request.name) != call
        or not isinstance(arguments := operation.request.arguments, dict)
        or arguments.get("name") != data.name
    ):
        raise ContextCommandRefused("Skill mutation requires its actual CodeRun call")
    return inference


def _write(
    tx: ContextTransaction,
    inference: InferenceAdmission,
    pins: tuple[ExecutionSkillPin, ...],
) -> None:
    ordered = tuple(sorted(pins, key=lambda pin: pin.name))
    tx.put(inference.model_copy(update={"current_execution_skills": ordered}))


__all__ = ["deactivate", "skill_commands"]
