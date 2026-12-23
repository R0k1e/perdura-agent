"""An unnamed execution shows its workspace goal or the Message it answers."""

from __future__ import annotations

import hashlib
import json

from helpers.communication_state import with_messages
from helpers.long_context_history import long_context, personal_run_naming_history
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.context.conversation import RunCommunicationOrigin
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.legacy.runs import recorded_name
from perdura.kernel.run.display_name import (
    run_display,
    run_displays,
)


def test_an_unnamed_workspace_execution_shows_the_immutable_workspace_goal() -> None:
    personal = long_context(runs=1, steps_per_run=1, messages_per_run=1).state
    state = personal.model_copy(
        update={
            "record": personal.record.model_copy(update={"layer": AgentRole.WORKSPACE})
        }
    )
    run = state.runs[0]

    assert recorded_name(state, run.invocation.run_id) is None
    assert run_display(state, run).name == state.record.instructions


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

    assert run_display(state, conversation).name == message_preview_text(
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

    shown = run_display(state, conversation).name

    assert "framework-comparison.md" in shown
    assert "/" not in shown


def test_a_long_personal_history_keeps_its_recorded_names_and_excerpts() -> None:
    state = personal_run_naming_history(runs=2_000).state
    displays = tuple(run_displays(state))
    rows = [
        (
            run.invocation.run_id,
            display.name,
            None if display.recorded is None else display.recorded.source,
            display.excerpt,
        )
        for run, display in reversed(displays)
    ]
    # Captured by the previous implementation from this same generated history.
    captured = "56fdcc92d4ff90516111d4214290805799f2b513d72c0b8a65218bb19d84bbba"  # pragma: allowlist secret
    assert (
        hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode()).hexdigest()
        == captured
    )
    for run, display in displays:
        assert run_display(state, run).name == display.name
        assert run_display(state, run).excerpt == display.excerpt
