"""Code changes the Skills of the Inference that runs it, and nobody else does."""

from pathlib import Path

from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.conversation_rows import code_call, code_claim
from helpers.row_commands import commit, refuse
from helpers.work_rows import queued_inference
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context import ExecutionSettings
from perdura.kernel.context.code_run_state import (
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.configuration_rows import keep_configuration
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.context.rows import (
    INFERENCE,
    ContextTransaction,
    context_record,
    latest,
)
from perdura.kernel.context.skill.commands import (
    ACTIVATE_INFERENCE_SKILL,
    DEACTIVATE_INFERENCE_SKILL,
    ActivateInferenceSkill,
    DeactivateInferenceSkill,
    RunSkillRefused,
)
from perdura.kernel.context.skill_rows import skill_commands
from perdura.kernel.execution.skill_pin import ExecutionSkillPin
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
)


def _offered(_configuration: ResolvedContext, _plugin: PluginName, name: str) -> bool:
    return name != "missing"


_COMMANDS = skill_commands(_offered)
_HELD = ExecutionSkillPin(
    plugin_name=PluginName("docs"),
    name="review",
    activation_message_id=MessageId("turn-admitted"),
)


async def _running(path: Path) -> ContextStore:
    """Code of the latest Inference, with one call per change it asks for."""

    calls = (
        code_call("on", "skill_activate", {"name": "draft"}),
        code_call("on-again", "skill_activate", {"name": "review"}),
        code_call("on-missing", "skill_activate", {"name": "missing"}),
        code_call("off", "skill_deactivate", {"name": "review"}),
        code_call("off-absent", "skill_deactivate", {"name": "absent"}),
    )
    claim = code_claim("on")
    store = await open_context_store(
        path,
        claim,
        *(
            call.model_copy(
                update={
                    "origin": call.origin.model_copy(
                        update={"claim_message_id": claim.claim_id}
                    )
                }
            )
            for call in calls
        ),
    )

    def admits(tx: ContextTransaction) -> None:
        resolved = resolve_context(ContextLineage(nodes=(context_record(tx),)))
        tx.put(
            queued_inference(
                "earlier",
                lifecycle=InferenceLifecycle(
                    phase=InferencePhase.SUCCEEDED,
                    settled_at=OccurredAt(1.0),
                    terminal_message_id=MessageId("earlier-ended"),
                ),
            ),
            queued_inference(
                "turn",
                configuration_ref=keep_configuration(tx, resolved),
                execution_skills=(_HELD,),
            ),
        )

    await store.step(admits)
    return store


def _change(
    call: str, name: str, *, inference: str = "turn", context: ContextId = CONTEXT
) -> dict[str, object]:
    return {
        "context_id": context,
        "inference_id": OperationId(inference),
        "operation_id": OperationId(f"call-{call}"),
        "claim_id": MessageId("claim-on"),
        "name": name,
        "message_id": MessageId(f"fact-{call}"),
        "occurred_at": OccurredAt(2.0),
        "source": SOURCE,
    }


def _on(call: str, name: str, **named: object) -> ActivateInferenceSkill:
    return ActivateInferenceSkill.model_validate(
        {**_change(call, name), "plugin_name": PluginName("docs"), **named}
    )


def _off(call: str, name: str, **named: object) -> DeactivateInferenceSkill:
    return DeactivateInferenceSkill.model_validate({**_change(call, name), **named})


async def _skills(store: ContextStore) -> list[tuple[str, str]]:
    inference = await store.read(lambda rows: latest(rows, INFERENCE))
    assert inference is not None
    return [
        (pin.name, str(pin.activation_message_id)) for pin in inference.effective_skills
    ]


async def test_code_switches_a_skill_on_and_off(tmp_path: Path) -> None:
    store = await _running(tmp_path / "domain.db")

    assert await commit(
        store,
        _COMMANDS,
        ACTIVATE_INFERENCE_SKILL,
        _on("on", "draft"),
        command_id="on",
    ) == ("context.inference_skill_activated",)
    assert await _skills(store) == [
        ("draft", "fact-on"),
        ("review", "turn-admitted"),
    ]
    assert await commit(
        store,
        _COMMANDS,
        DEACTIVATE_INFERENCE_SKILL,
        _off("off", "review"),
        command_id="off",
    ) == ("context.inference_skill_deactivated",)
    assert await _skills(store) == [("draft", "fact-on")]
    # What the admission gave stays readable beside what holds now.
    inference = await store.read(lambda rows: latest(rows, INFERENCE))
    assert inference is not None and inference.execution_skills == (_HELD,)
    await store.log.close()


async def test_a_refused_change_says_why(tmp_path: Path) -> None:
    store = await _running(tmp_path / "domain.db")

    for name, data, reason in (
        (
            ACTIVATE_INFERENCE_SKILL,
            _on("on-missing", "missing"),
            "reason=not_effective name=missing",
        ),
        (
            ACTIVATE_INFERENCE_SKILL,
            _on("on-again", "review"),
            "reason=already_active name=review",
        ),
        (
            DEACTIVATE_INFERENCE_SKILL,
            _off("off-absent", "absent"),
            "reason=not_active name=absent",
        ),
    ):
        await refuse(store, _COMMANDS, name, data, error=RunSkillRefused, match=reason)
    await store.log.close()


async def test_a_skill_is_offered_by_what_the_inference_was_admitted_with(
    tmp_path: Path,
) -> None:
    store = await _running(tmp_path / "domain.db")
    # The Context changed since: what offered the Skill is gone from it.
    await store.step(lambda tx: tx.put(ExecutionSettings(user_timezone="Asia/Tokyo")))

    def offered(configuration: ResolvedContext, _plugin: PluginName, _name: str):
        return configuration.settings.user_timezone is None

    await commit(
        store,
        skill_commands(offered),
        ACTIVATE_INFERENCE_SKILL,
        _on("on", "draft"),
        command_id="on",
    )
    assert [name for name, _ in await _skills(store)] == ["draft", "review"]
    await store.log.close()


async def test_only_the_code_that_asks_changes_its_own_inference(
    tmp_path: Path,
) -> None:
    store = await _running(tmp_path / "domain.db")

    async def refused(data: ActivateInferenceSkill | DeactivateInferenceSkill) -> None:
        await refuse(
            store,
            _COMMANDS,
            ACTIVATE_INFERENCE_SKILL
            if isinstance(data, ActivateInferenceSkill)
            else DEACTIVATE_INFERENCE_SKILL,
            data,
            error=ContextCommandRefused,
            match="requires its actual CodeRun call",
        )

    await refused(_on("on", "draft", inference_id=OperationId("earlier")))
    await refused(_on("on", "draft", context_id=ContextId("context-2")))
    await refused(_on("on", "draft", claim_id=MessageId("claim-other")))
    await refused(_on("on", "review"))
    await refused(_on("off", "review"))
    await refused(_on("absent", "draft"))
    await refused(_off("on", "draft"))

    # The code has ended, and its calls with it.
    await store.step(lambda tx: tx.delete(code_claim("on")))
    await refused(_on("on", "draft"))
    await store.step(
        lambda tx: tx.put(
            tx.context.model_copy(update={"lifecycle": ContextLifecycle.CLOSED})
        )
    )
    await refused(_off("off", "review"))
    await store.log.close()
