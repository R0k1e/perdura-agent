"""An unnamed execution shows its workspace goal or the Message it answers."""

from __future__ import annotations

from pathlib import Path

from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.rows import MESSAGE, context_of
from perdura.kernel.execution.agent_projection import message_preview
from perdura.kernel.run.display_name import RunDisplay, inference_display
from perdura.primitive.identities import OperationId


async def _answering(
    tmp_path: Path, text: str
) -> tuple[LivedContext, InferenceAdmission]:
    context = await open_lived_context(tmp_path / "domain.db")
    return context, await context.answers(await context.hears(text))


async def _shown(context: LivedContext, admission: InferenceAdmission) -> RunDisplay:
    return await context.read(lambda rows: inference_display(rows, admission))


async def _preview(context: LivedContext, text: str) -> str:
    def question(rows):
        message = rows.get(MESSAGE, text)
        assert message is not None
        return message_preview(rows, message)

    return await context.read(question)


async def test_an_unnamed_workspace_execution_shows_the_immutable_workspace_goal(
    tmp_path: Path,
) -> None:
    context, admission = await _answering(tmp_path, "Start")
    await context.store.step(
        lambda tx: tx.put(
            tx.context.model_copy(
                update={"layer": AgentRole.WORKSPACE, "instructions": "Ship it"}
            )
        )
    )

    shown = await _shown(
        context, admission.model_copy(update={"communication_origin": None})
    )

    assert shown.recorded is None
    assert shown.name == (await context.read(context_of)).instructions == "Ship it"
    await context.close()


async def test_a_conversation_run_shows_its_trigger_message(tmp_path: Path) -> None:
    context, admission = await _answering(tmp_path, "Summarise the week")

    shown = await _shown(context, admission)

    assert shown.name == await _preview(context, "Summarise the week")
    await context.close()


async def test_a_trigger_message_citing_a_host_path_shows_no_path(
    tmp_path: Path,
) -> None:
    context, admission = await _answering(
        tmp_path,
        "It is written: /private/tmp/host/instance/contexts/abc/workspace/"
        "framework-comparison.md",
    )

    shown = (await _shown(context, admission)).name

    assert "framework-comparison.md" in shown
    assert "/" not in shown
    await context.close()


async def test_a_personal_execution_without_text_shows_the_nearest_earlier_one(
    tmp_path: Path,
) -> None:
    context, first = await _answering(tmp_path, "Plan the launch")
    later = first.model_copy(
        update={
            "origin": first.origin.model_copy(
                update={"operation_id": OperationId("later")}
            ),
            "communication_origin": None,
        }
    )
    await context.store.step(lambda tx: tx.put(later))

    shown = await _shown(context, later)

    assert shown == await _shown(context, first)
    assert shown.name == await _preview(context, "Plan the launch")
    await context.close()
