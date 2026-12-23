"""A delegator holds the WorkItems it delegated, and an Agent its opening.

A real Host runs Personal and two Workspaces on the CodeRun path; the model's
turns are scripted. Personal declares that its own WorkItem waits for each
delegated item, by Handle and by id, and awaits both through
``asyncio.gather``. After a Host restart ``me.get`` still returns the delegated
item. A new Workspace's first inference reaches the opening its input names.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkWaitKind
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChooseOneResponse,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the canonical WorkItem id is quoted into a fixed read program; no process or installer is generated.",
)
def _read_held(work_item_id: str) -> str:
    """Get the delegated WorkItem by id, then name its type and await it."""

    return f"held = me.get({work_item_id!r})\n[type(held).__name__, await held]"


_OPEN = (
    "alpha_ws = await workspace.open('Keep alpha, opening-' + 'probe')\n"
    "beta_ws = await workspace.open('Keep beta')\n"
    "'opened'"
)

_DELEGATE = """import asyncio
mine = await work.create("Reconcile both", done_when="Both results are in.")
alpha = await alpha_ws.delegate('alpha-' + 'task')
beta = await beta_ws.delegate('beta-' + 'task')
await mine.update(waiting_for=alpha)
await mine.update(waiting_for=beta.work_item_id)
results = await asyncio.gather(alpha, beta)
item = await mine.state()
ledger = await alpha_ws.state()
[results, item.get("waiting_for"), "current" in item, "current" in ledger, len(ledger["plan"])]"""

_WAIT_FOR_A_CHOICE = """card = me.dashboard.request_choice(
    "Choose", "Pick one.", question="Which?",
    options=[{"value": "main", "label": "Main"}, {"value": "side", "label": "Side"}],
)
await item.update(waiting_for=card)
await item.complete(result=(await card)["value"])"""


def _card(state: ContextState) -> str:
    (card,) = (
        str(message.message_id)
        for message in state.communication.messages
        if isinstance(message.content, InteractionRequestContent)
    )
    return card


@pytest.mark.anyio
async def test_a_delegator_waits_for_gathers_and_gets_its_delegated_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference(
        execute_python_turn("Open both ledgers.", _OPEN),
        *("Noted.",) * 12,
        tasks={"alpha-task": _WAIT_FOR_A_CHOICE, "beta-task": _WAIT_FOR_A_CHOICE},
        openings={"opening-probe": "type(me.get(opening)).__name__"},
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Open my ledgers")
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: bool(state.code_runs.settled),
                what="Personal to open both Workspaces",
            )

            inference.answer_when(
                "delegate-now", execute_python_turn("Delegate both.", _DELEGATE)
            )
            await post_directed_message(host, personal_id, "delegate-now")
            declared = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(state.delegations) == 2
                and any(
                    item.waiting_for is not None
                    and item.waiting_for.target_id
                    == str(state.delegations[1].work_item_id)
                    for item in state.work.items
                ),
                what="Personal to wait for its second delegation",
            )
            alpha, beta = declared.delegations
            (mine,) = (item for item in declared.work.items if item.waiting_for)
            assert mine.waiting_for is not None
            assert mine.waiting_for.kind is WorkWaitKind.WORK_ITEM

            alpha_state = await wait_for_context_state(
                server,
                context_id=str(alpha.receiver_context_id),
                predicate=lambda state: any(
                    item.waiting_for is not None for item in state.work.items
                ),
                what="alpha to wait for the person's choice",
            )
            opened = next(
                run
                for run in alpha_state.code_runs.settled
                if run.value_excerpt is not None
            )
            assert opened.value_excerpt == repr("AgentHandle")

            for delegation in (alpha, beta):
                workspace = str(delegation.receiver_context_id)
                waiting = await wait_for_context_state(
                    server,
                    context_id=workspace,
                    predicate=lambda state: any(
                        item.waiting_for is not None for item in state.work.items
                    ),
                    what="the Workspace to wait for the person's choice",
                )
                replied = await host.sdk.interactions.respond(
                    SdkContextId(workspace),
                    InteractionReply(
                        channel_id=str(operator_channel_id(ContextId(workspace))),
                        reply_to_message_id=_card(waiting),
                        response=ChooseOneResponse(
                            intent=InteractionIntent.CHOOSE_ONE,
                            selected_value="main",
                        ),
                    ),
                    idempotency_key=IdempotencyKey(f"choice-{workspace}"),
                )
                assert isinstance(replied, Success), replied

            gathered = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(state.code_runs.settled) == 2,
                what="Personal's gather to return both results",
            )
            # Each declared wait cleared when the delegated item it named
            # ended, and both Handles read that from the Host rather than
            # from the fields they received before it.
            assert gathered.work.require(mine.work_item_id).waiting_for is None
            assert gathered.code_runs.settled[-1].value_excerpt == repr(
                [["main", "main"], None, False, False, 1]
            )

        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            inference.answer_when(
                "after-restart",
                execute_python_turn(
                    "Read it again.",
                    _read_held(str(alpha.work_item_id)),
                ),
            )
            await post_directed_message(host, personal_id, "after-restart")
            read = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(state.code_runs.settled) == 3,
                what="Personal to get its delegated item after the restart",
            )
            assert read.code_runs.settled[-1].value_excerpt == repr(
                ["WorkItemHandle", "main"]
            )


__all__: list[str] = []
