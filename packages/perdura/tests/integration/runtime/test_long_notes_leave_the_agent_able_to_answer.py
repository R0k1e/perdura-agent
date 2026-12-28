"""An Agent whose own notes outgrow its model still answers and can repair them.

The provider refuses every request longer than the model's window, as a real
one does.
"""

from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import (
    answered,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ProviderRefusal,
    ProviderRequest,
    ScriptedModel,
    ScriptedTurn,
    UnmeasuredInferenceServer,
    code_tool_turn,
    input_text,
    write_scripted_models,
)

pytestmark = pytest.mark.anyio

_WINDOW = 40_000
_CHARS_PER_TOKEN = 3
_TOO_LONG = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": "This model's maximum context length was exceeded",
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)
_REPAIR = """for notes in (me.context.standing, me.context.history):
    for entry in notes:
        if len(entry["text"]) > 50_000:
            assert set(entry["text"][20:]) == {"n"}
            entry["text"] = "Short again"
None"""


def _long(place: str) -> str:
    return (
        "for number in range(3):\n"
        f"    me.context.{place}.append({{'kind': '{place}', "
        "'text': f'Long note {number} '.ljust(150_000, 'n')})\nNone"
    )


class _Notes(UnmeasuredInferenceServer):
    """A model that writes three long notes, then answers, then repairs them."""

    def __init__(self, place: str) -> None:
        super().__init__(())
        self.place = place
        self.written = False
        self.repairs = False
        self.refused = 0
        self.asked = 0

    def _answer_outside_the_script(self, request: ProviderRequest) -> ScriptedTurn:
        assert isinstance(request.payload, dict)
        texts = [str(message["content"]) for message in request.payload["messages"]]
        if sum(map(len, texts)) > _WINDOW * _CHARS_PER_TOKEN:
            self.refused += 1
            return _TOO_LONG
        looped = any(m["role"] == "assistant" for m in request.payload["messages"])
        current = input_text(request.payload)
        if "This inference is Maintenance" in current:
            if looped:
                return "Maintained."
            if not self.written:
                self.written = True
                return code_tool_turn("Take notes.", _long(self.place))
            self.repairs = True
            return code_tool_turn("Repair the notes.", _REPAIR)
        if looped:
            return "Done."
        if "Tidy your notes" in current and not self.written:
            return code_tool_turn("Ask for it.", "await me.maintain('tidy')\nNone")
        if "What is left to do?" in current:
            self.asked += 1
            return code_tool_turn(
                "Repair the notes.", "await me.maintain('repair')\nNone"
            )
        return "Answered."


def _notes(state: ContextView) -> list[str]:
    return [entry.text for entry in (*state.sections.standing, *state.sections.history)]


@pytest.mark.parametrize("place", ["standing", "history"])
async def test_notes_longer_than_the_model_reads_can_be_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    with _Notes(place) as server:
        await write_scripted_models(
            tmp_path, server.port, (ScriptedModel(context_window=_WINDOW),)
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            runtime = host_server_state(host.app)
            await post_directed_message(host, context, "Tidy your notes")
            published = await wait_for_context_state(
                runtime,
                context_id=context,
                predicate=lambda state: state.sections.head.published_version > 0
                and state.active_inference is None,
                what="the long notes",
            )
            assert server.written
            assert any(len(text) > 50_000 for text in _notes(published))
            asked = await post_directed_message(host, context, "What is left to do?")
            state = await wait_for_context_state(
                runtime,
                context_id=context,
                predicate=lambda state: (
                    answered(state, asked)
                    and "Short again" in _notes(state)
                    and state.active_inference is None
                ),
                what="the answer and the repaired notes",
            )
        assert server.asked and server.repairs
        assert server.refused == 0
        assert _notes(state).count("Short again") == 3
