"""A declared return shape is named in the same paragraph as user-visible output.

The caller receives that value from the return. The test does not pin the
teaching sentence: it checks that the output paragraph also names
``me.context.returns``, and that the first Step's ``[Me]`` binds a shape.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_steps,
    read_test_run_step_context,
)
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.contracts.dashboard.steps import DashboardPromptRole
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
)
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

_RETURN = execute_python_turn(
    "Return the answer.",
    'return {"answer": 1}',
)


def _paragraphs(text: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in text.split("\n\n") if part.strip())


@pytest.mark.anyio
async def test_a_declared_return_is_named_in_the_output_paragraph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_RETURN,)):
        async with open_test_http_client(store_root) as client:
            created = await client.contexts.create(
                ContextCreateRequest(
                    goal="Return one answer.",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("declared-return-once"),
            )
            assert isinstance(created, Success), created
            completed = await wait_for_context_completion(
                client, RemoteContextId(created.unwrap().context_id)
            )
            assert isinstance(completed, Success), completed
            run = completed.unwrap()
            assert run.status is ContextGoalStatus.RETURNED, run.error
            assert run.output == {"answer": 1}
            context_id = ContextId(run.context_id)
            steps = await read_test_context_steps(store_root, context_id)
            view = await read_test_run_step_context(
                store_root, context_id, steps[0].run_id, steps[0].step_id
            )

    system = [
        message.content
        for message in view.full_context
        if message.role is DashboardPromptRole.SYSTEM
        and isinstance(message.content, str)
    ]
    assert len(system) == 1
    # The output paragraph is one line. The capability catalog also names
    # me.dashboard, across many lines, so a multi-line block is not this rule.
    delivery = [
        paragraph
        for paragraph in _paragraphs(system[0])
        if "\n" not in paragraph
        and "me.dashboard" in paragraph
        and "me.context.returns" in paragraph
    ]
    assert len(delivery) == 1

    me_messages = [
        message.content
        for message in view.full_context
        if isinstance(message.content, str) and "[Me]\n" in message.content
    ]
    assert len(me_messages) == 1
    bindings = [
        line
        for line in me_messages[0].splitlines()
        if line.startswith("me.context.returns = ")
    ]
    assert len(bindings) == 1
    value = bindings[0].removeprefix("me.context.returns = ").split("  #", 1)[0]
    assert value.strip()
    assert value.strip() != "None"


pytestmark = pytest.mark.contract_family("runtime.context")
