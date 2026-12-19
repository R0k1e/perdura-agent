"""Running code goes on when a permission is widened and stops when one is taken away.

A real Host runs code that waits for the person. The person changes a
permission through the Dashboard's requests while it waits, then answers.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from pydantic import JsonValue

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

type Rule = dict[str, JsonValue]

_INSTANCE_OWNER: dict[str, JsonValue] = {"scope": "instance", "owner_id": "instance"}
_ACCOUNT: Rule = {
    "kind": "messaging_account",
    "instance_id": str(LOCAL_INSTANCE_ID),
    "owner": _INSTANCE_OWNER,
    "platform": "feishu",
    "profile_name": "main",
    "account_identity": "robot",
    "service_identity": "https://open.feishu.cn",
}
_TOOL: Rule = {
    "kind": "mcp_server",
    "instance_id": str(LOCAL_INSTANCE_ID),
    "owner": _INSTANCE_OWNER,
    "name": "ledger",
    "endpoint_identity": "ledger-endpoint",
}
_DESTINATION: Rule = {"kind": "network", "target": "billing.example:443"}


def _rule(target: Rule, level: str) -> Rule:
    return {"object": target, "level": level, "lifetime": "continuing"}


_NOTHING: tuple[Rule, list[Rule]] = ({}, [])


async def _apply(
    host: LaneHost, context: str, settings: Rule, rules: list[Rule] | None, key: str
) -> None:
    if settings:
        changed = await host.http.patch(
            "/ui-api/v1/settings/instance",
            json={"execution": settings},
            headers=headers(f"{key}-settings", f"{key}-settings"),
        )
        assert changed.status_code == 200, changed.text
    if rules is not None:
        path = f"/ui-api/v1/contexts/{context}/permissions"
        current = await host.http.get(path)
        assert current.status_code == 200, current.text
        changed = await host.http.patch(
            path,
            json={
                "expected_revision": current.json()["revision"],
                "permissions": {"rules": rules},
            },
            headers=headers(f"{key}-rules", f"{key}-rules"),
        )
        assert changed.status_code == 200, changed.text


def _idle(state: ContextState) -> bool:
    return not state.code_runs.pending and all(
        run.phase in SETTLED_RUN_PHASES for run in state.runs
    )


async def _code_outcome_after(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: tuple[Rule, list[Rule] | None],
    after: tuple[Rule, list[Rule] | None],
    answered: bool,
) -> tuple[CodeRunOutcome, str | None]:
    """The waiting code's outcome, and whether the next code has its process."""

    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    with QueuedInferenceServer(["Noted."] * 8) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.answer_when(
            "note-the-process",
            execute_python_turn("Note it.", "import os\nfirst_pid = os.getpid()"),
        )
        inference.answer_when(
            "wait-for-me",
            execute_python_turn(
                "Ask and wait.",
                "question = await me.dashboard.send('Ready?')\n"
                "(await question.response())['text']",
            ),
        )
        inference.answer_when(
            "same-process",
            execute_python_turn("Compare.", "import os\nos.getpid() == first_pid"),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            server = host_server_state(host.app)
            await _apply(host, context, *before, key="before")
            await post_directed_message(host, context, "note-the-process")
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 1
                and _idle(state),
                what="the first code to leave its process idle",
            )
            await post_directed_message(host, context, "wait-for-me")
            waiting = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: _question(state) is not None,
                what="the code to wait for the person",
            )
            await _apply(host, context, *after, key="after")
            if answered:
                channel = operator_channel_id(ContextId(context))
                posted = await host.http.post(
                    f"/api/v1/contexts/{context}/channels/{channel}/messages",
                    json={
                        "message": "go",
                        "reply_to_message_id": _question(waiting),
                    },
                    headers=headers("ready", "ready"),
                )
                assert posted.status_code == 200, posted.text
            await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 2
                and _idle(state),
                what="the waiting code to end",
            )
            await post_directed_message(host, context, "same-process")
            ended = await wait_for_context_state(
                server,
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 3,
                what="the next code to look at its process",
            )
            _, waited, last = ended.code_runs.settled
            assert last.outcome is CodeRunOutcome.SUCCEEDED, last.traceback
            return waited.outcome, last.value_excerpt


def _question(state: ContextState) -> str | None:
    return next(
        (
            str(message.message_id)
            for message in state.communication.messages
            if getattr(message.content, "text", None) == "Ready?"
        ),
        None,
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(
            ({"sandbox": "read-only"}, None),
            ({"sandbox": "workspace-write"}, None),
            id="process-isolation",
        ),
        pytest.param(
            ({"network": False}, None), ({"network": True}, None), id="network"
        ),
        pytest.param(
            _NOTHING, ({"always_allow": [_DESTINATION]}, None), id="destination"
        ),
        pytest.param(_NOTHING, ({}, [_rule(_TOOL, "read_write")]), id="tool-granted"),
        pytest.param(({}, [_rule(_ACCOUNT, "none")]), _NOTHING, id="account-unblocked"),
    ],
)
async def test_a_widened_permission_leaves_running_code_and_its_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: tuple[Rule, list[Rule] | None],
    after: tuple[Rule, list[Rule] | None],
) -> None:
    assert await _code_outcome_after(
        tmp_path, monkeypatch, before=before, after=after, answered=True
    ) == (CodeRunOutcome.SUCCEEDED, "True")


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(_NOTHING, ({}, [_rule(_ACCOUNT, "none")]), id="account-blocked"),
        pytest.param(
            ({}, [_rule(_ACCOUNT, "read_write")]), _NOTHING, id="account-grant-removed"
        ),
        pytest.param(_NOTHING, ({}, [_rule(_TOOL, "none")]), id="tool-blocked"),
        pytest.param(
            ({"always_allow": [_DESTINATION]}, None),
            ({"always_allow": []}, None),
            id="destination",
        ),
        pytest.param(_NOTHING, ({"network": False}, None), id="network"),
        pytest.param(
            ({"sandbox": "workspace-write"}, None),
            ({"sandbox": "read-only"}, None),
            id="process-isolation",
        ),
        pytest.param(
            _NOTHING,
            ({}, [_rule(_TOOL, "read_write"), _rule(_ACCOUNT, "none")]),
            id="one-change-grants-a-tool-and-blocks-an-account",
        ),
        pytest.param(
            ({"sandbox": "read-only"}, None),
            ({"sandbox": "workspace-write", "network": False}, None),
            id="one-change-widens-isolation-and-closes-the-network",
        ),
    ],
)
async def test_a_narrowed_permission_stops_running_code_and_replaces_its_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: tuple[Rule, list[Rule] | None],
    after: tuple[Rule, list[Rule] | None],
) -> None:
    assert await _code_outcome_after(
        tmp_path, monkeypatch, before=before, after=after, answered=False
    ) == (CodeRunOutcome.CANCELLED, "False")


__all__: list[str] = []
