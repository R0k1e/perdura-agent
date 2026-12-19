"""A conversation stays readable after native code or a later turn takes its input.

A real Host runs the CodeRun path with a scripted model. The person answers
every kind of card a CodeRun can ask, through the HTTP requests the Dashboard
sends, and the conversation is read back before and after a Host restart.
"""

import threading
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import (
    permitted_workspace_context,
    personal_context_id,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")

_OPTIONS = "[{'value': 'a', 'label': 'A'}, {'value': 'b', 'label': 'B'}]"
_CONFIRM = "me.dashboard.request_confirmation('Pay?', 'Pay the invoice?')"
_INPUT = (
    "me.dashboard.request_input('Buyer', 'Who pays?', "
    "fields=[{'key': 'buyer', 'label': 'Buyer'}])"
)
_SECRET = (
    "me.dashboard.request_secret('Token', 'Enter it.', "
    "fields=['TOKEN'], scope='context')"
)

# Each card, its answer, and what the Dashboard's answer request returns.
_CARDS: tuple[tuple[str, dict[str, object], dict[str, object]], ...] = (
    (
        _CONFIRM,
        {"response": {"intent": "confirmation", "confirmed": True}},
        {"decision": "confirmed"},
    ),
    (
        _CONFIRM,
        {"response": {"intent": "confirmation", "confirmed": False}},
        {"decision": "cancelled"},
    ),
    (
        _INPUT,
        {
            "response": {
                "intent": "collect_input",
                "answers": [{"field_key": "buyer", "value": "Finance"}],
            }
        },
        {"count": 1},
    ),
    (
        _INPUT,
        {"response": {"intent": "collect_input", "rejected": True}},
        {"count": 0},
    ),
    (
        _SECRET,
        {
            "scope": "context",
            "answers": [{"field_key": "TOKEN", "value": "disposable-token"}],
        },
        {"count": 1},
    ),
    (_SECRET, {"rejected": True}, {"count": 0}),
    (
        "me.dashboard.request_choice('Pick', 'Pick one.', question='Which?', "
        f"options={_OPTIONS})",
        {"response": {"intent": "choose_one", "selected_value": "a"}},
        {"selected_value": "a"},
    ),
    (
        "me.dashboard.request_choices('Pick', 'Pick any.', question='Which?', "
        f"options={_OPTIONS})",
        {"response": {"intent": "choose_many", "selected_values": ["a", "b"]}},
        {"count": 2},
    ),
)

_HELD = "I will wait for the answer."


class _HoldingInference(QueuedInferenceServer):
    """Keeps the inference that asks for the held turn open until released."""

    def __init__(self, *responses: ScriptedTurn) -> None:
        super().__init__(responses)
        self.holding = threading.Event()
        self.release = threading.Event()

    def _select_response(self) -> ScriptedTurn:
        turn = super()._select_response()
        if turn == _HELD:
            self.holding.set()
            self.release.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        return turn


def _quiet(state: ContextState) -> bool:
    """Nothing runs and every input has the consumer it will ever have."""

    return (
        not state.code_runs.pending
        and all(run.phase in SETTLED_RUN_PHASES for run in state.runs)
        and all(
            item.assigned_run_id is not None or item.claimed
            for item in state.conversation_inputs
        )
    )


async def _conversation(host: LaneHost, context: str) -> dict[str, dict[str, object]]:
    """The whole conversation as the Dashboard loads it, by message id."""

    channel = operator_channel_id(ContextId(context))
    path = f"contexts/{context}/channels/{channel}/messages"
    page = await host.http.get(f"/ui-api/v1/{path}")
    assert page.status_code == 200, page.text
    public = await host.http.get(f"/api/v1/{path}")
    assert public.status_code == 200, public.text
    messages = {str(row["message_id"]): row for row in page.json()["messages"]}
    assert [row["message_id"] for row in public.json()["messages"]] == list(messages)
    return messages


def _deliveries(message: dict[str, object]) -> list[dict[str, object]]:
    rows = message["run_inbox_deliveries"]
    assert isinstance(rows, list)
    return rows


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The card programs are this module's constants and only ask the person.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("workspace", [False, True], ids=["personal", "workspace"])
async def test_every_card_is_answered_and_its_conversation_loads_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workspace: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with QueuedInferenceServer(["Noted."] * 40) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        answers: list[str] = []
        async with open_lane_host(tmp_path) as host:
            context = (
                await permitted_workspace_context(host)
                if workspace
                else await personal_context_id(host)
            )
            server = host_server_state(host.app)
            channel = operator_channel_id(ContextId(context))
            for index, (card, answer, expected) in enumerate(_CARDS):
                asked = f"ask-card-{index}"
                inference.answer_when(
                    asked, execute_python_turn("Ask the person.", f"await {card}")
                )
                await post_directed_message(host, context, asked)
                waiting = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state, count=index + 1: len(_cards(state)) == count
                    or len(state.code_runs.settled) == count,
                    what=f"card {index} to be asked",
                )
                assert len(_cards(waiting)) == index + 1, [
                    run.traceback or run.detail for run in waiting.code_runs.settled
                ]
                request = _cards(waiting)[-1]
                action = "respond" if "response" in answer else "respond-secret"
                replied = await host.http.post(
                    f"/ui-api/v1/contexts/{context}/channels/messages/{action}",
                    json={
                        "channel_id": str(channel),
                        "reply_to_message_id": str(request),
                        **answer,
                    },
                    headers=headers(f"answer-{index}", f"answer-{index}"),
                )
                assert replied.status_code == 200, replied.text
                receipt = replied.json()
                assert receipt["run_id"] is None
                assert expected.items() <= receipt.items()
                answers.append(receipt["message_id"])
                settled = await wait_for_context_state(
                    server,
                    context_id=context,
                    predicate=lambda state, count=index + 1: len(
                        state.code_runs.settled
                    )
                    == count
                    and _quiet(state),
                    what=f"the code that asked card {index} to end",
                )
                run = settled.code_runs.settled[-1]
                # Storing a secret changes the Context's declarations, which
                # decides by itself whether running code may continue.
                if card != _SECRET or "rejected" in answer:
                    assert run.outcome is CodeRunOutcome.SUCCEEDED, (
                        run.traceback or run.detail
                    )
                await _conversation(host, context)
            before = await _conversation(host, context)
            for identity in answers:
                for row in _deliveries(before[identity]):
                    assert row["phase"] == "consumed"
                    # Whichever Run held the answer, the receiver it names is
                    # the inference that took exactly this answer.
                    receiver = next(
                        run
                        for run in settled.runs
                        if run.invocation.operation_id == row["inference_operation_id"]
                    )
                    origin = receiver.invocation.communication_origin
                    assert origin is not None
                    assert origin.message_id == identity

        async with open_lane_host(tmp_path) as host:
            after = await _conversation(host, context)
            assert before.keys() <= after.keys()
            for identity in answers:
                assert _deliveries(after[identity]) == _deliveries(before[identity])


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Each program is a literal that only sends, awaits or subscribes to messages.",
)
def _asking_program(kind: str | None) -> str:
    """Code that asks for a file and leaves the answer to this kind of consumer."""

    if kind == "code":
        return (
            "question = await me.dashboard.send('Which file?')\n"
            "(await question.response())['text']"
        )
    if kind == "subscription":
        return (
            "async def file_it(event):\n"
            "    return event['text']\n"
            "await me.dashboard.send('Which file?')\n"
            "await events.subscribe(events.source.messages("
            "channel=me.dashboard.channel_id), file_it, name='Filing')"
        )
    return "await me.dashboard.send('Which file?')"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind",
    ["code", "subscription", None],
    ids=["awaiting-code", "subscription", "later-inference"],
)
async def test_a_message_sent_during_an_inference_names_what_took_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str | None,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with _HoldingInference(
        code_tool_turn("Ask for the file.", _asking_program(kind), background=True),
        _HELD,
        *(["Noted."] * 6),
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            channel = operator_channel_id(ContextId(context))
            await post_directed_message(host, context, "Ask me for a file")
            assert await anyio.to_thread.run_sync(
                inference.holding.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            asked = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _question(state) is not None
                and (
                    kind == "code"
                    or any(not run.claimed_inline for run in state.code_runs.settled)
                ),
                what="the question to be asked",
            )
            posted = await host.http.post(
                f"/api/v1/contexts/{context}/channels/{channel}/messages",
                json={
                    "message": "invoice.pdf",
                    "reply_to_message_id": _question(asked),
                },
                headers=headers("the-file", "the-file"),
            )
            assert posted.status_code == 200, posted.text
            reply = MessageId(posted.json()["message_id"])
            (held,) = _deliveries((await _conversation(host, context))[reply])
            assert held["phase"] == "pending"
            inference.release.set()
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=_quiet,
                what="the message to be taken",
            )
            before = _deliveries((await _conversation(host, context))[reply])
            assert {row["phase"] for row in before} == {"consumed"}
            assert all(row["step_id"] is None for row in before)
            if kind is None:
                assert len({row["inference_operation_id"] for row in before}) == 1
            else:
                (row,) = before
                assert row["run_id"] == held["run_id"]
                claim = row["claimed_by"]
                assert isinstance(claim, dict)
                assert claim["kind"] == kind

        async with open_lane_host(tmp_path) as host:
            assert _deliveries((await _conversation(host, context))[reply]) == before


def _cards(state: ContextState) -> list[MessageId]:
    return [
        message.message_id
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
    ]


def _question(state: ContextState) -> str | None:
    return next(
        (
            str(message.message_id)
            for message in state.communication.messages
            if getattr(message.content, "text", None) == "Which file?"
        ),
        None,
    )
