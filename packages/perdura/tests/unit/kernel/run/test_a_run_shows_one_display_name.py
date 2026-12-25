"""An unnamed execution shows its workspace goal or the Message it answers."""

from __future__ import annotations

import hashlib
import json

from helpers.communication_state import with_messages
from helpers.history_rows import HeldRows
from helpers.long_context_history import long_context, personal_run_naming_history
from helpers.upgraded_history import upgraded_state
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import INFERENCE
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.run.display_name import InferenceDisplays, RunDisplay
from perdura.kernel.run.models import RunRecord


def _displays(state: ContextState) -> tuple[tuple[InferenceAdmission, RunDisplay], ...]:
    """Every Inference of the Context, oldest first, as its pages name it."""

    def named(
        rows: ContextRows,
    ) -> tuple[tuple[InferenceAdmission, RunDisplay], ...]:
        displays = InferenceDisplays(rows)
        return tuple((item, displays.of(item)) for item in rows.all(INFERENCE))

    return HeldRows.of(state).ask(named)


def _shown(state: ContextState, run: RunRecord) -> RunDisplay:
    """How the Context shows this Run once the upgrade converted it."""

    ((_, display),) = _displays(
        upgraded_state(state.model_copy(update={"runs": (run,)}))
    )
    return display


def test_an_unnamed_workspace_execution_shows_the_immutable_workspace_goal() -> None:
    personal = long_context(runs=1, steps_per_run=1, messages_per_run=1).state
    state = personal.model_copy(
        update={
            "record": personal.record.model_copy(update={"layer": AgentRole.WORKSPACE})
        }
    )
    run = state.runs[0]

    shown = _shown(state, run)
    assert shown.recorded is None
    assert shown.name == state.record.instructions


def test_a_conversation_run_shows_its_trigger_message() -> None:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=1).state
    trigger = state.communication.all_messages()[0]
    run = state.runs[0]
    conversation = run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={
                    "communication_origin": RunCommunicationOrigin(
                        source_context_id=state.record.context_id,
                        channel_id=trigger.channel_id,
                        message_id=trigger.message_id,
                    ),
                }
            )
        }
    )

    assert _shown(state, conversation).name == message_preview_text(
        trigger, communication=state.communication
    )


def test_a_trigger_message_citing_a_host_path_shows_no_path() -> None:
    state = long_context(runs=1, steps_per_run=1, messages_per_run=1).state
    cited = state.communication.all_messages()[0].model_copy(
        update={
            "content": TextMessageContent(
                kind=MessageContentKind.TEXT,
                text="It is written: /private/tmp/host/instance/contexts/abc/workspace/framework-comparison.md",
            )
        }
    )
    state = state.model_copy(
        update={
            "communication": with_messages(
                state.communication, (cited, *state.communication.all_messages()[1:])
            )
        }
    )
    run = state.runs[0]
    conversation = run.model_copy(
        update={
            "invocation": run.invocation.model_copy(
                update={
                    "communication_origin": RunCommunicationOrigin(
                        source_context_id=state.record.context_id,
                        channel_id=cited.channel_id,
                        message_id=cited.message_id,
                    ),
                }
            )
        }
    )

    shown = _shown(state, conversation).name

    assert "framework-comparison.md" in shown
    assert "/" not in shown


def test_a_long_personal_history_keeps_its_recorded_names_and_excerpts() -> None:
    state = personal_run_naming_history(runs=2_000).state
    displays = _displays(upgraded_state(state))
    rows = [
        (
            admission.origin.run_id,
            display.name,
            None if display.recorded is None else display.recorded.source,
            display.excerpt,
        )
        for admission, display in reversed(displays)
    ]
    # Captured from this same generated history before its Runs were converted.
    captured = "56fdcc92d4ff90516111d4214290805799f2b513d72c0b8a65218bb19d84bbba"  # pragma: allowlist secret
    assert (
        hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()
        == captured
    )
