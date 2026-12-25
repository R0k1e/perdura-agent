from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_step_context,
    read_test_context_steps,
)
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.app.config.host_environment_defaults import HostEnvironmentDefaults
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from perdura.sdk import ContextId as RemoteContextId
from returns.result import Success

_RETURN_CODE = execute_python_turn(
    "Return the requested value.",
    return_expression('{"ok": True}'),
)


@pytest.mark.anyio
async def test_context_prompt_uses_the_host_timezone_without_a_local_declaration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduce the reported Settings/prompt disagreement through the HTTP API."""

    monkeypatch.setattr(
        "perdura.infra.runtime.instance_row_reads.discover_host_environment_defaults",
        lambda: HostEnvironmentDefaults(timezone_name="Asia/Singapore"),
    )
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, (_RETURN_CODE,)):
        async with open_test_http_client(store_root) as client:
            result = await client.contexts.create(
                ContextCreateRequest(
                    instructions="exercise effective task settings",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("effective-task-settings-prompt"),
            )
            assert isinstance(result, Success), result
            result = await wait_for_context_completion(
                client, RemoteContextId(result.unwrap().context_id)
            )

            assert isinstance(result, Success), result
            run = result.unwrap()
            assert run.status is RunOutcomeStatus.RETURNED, run.error
            context_id = ContextId(run.context_id)
            steps = await read_test_context_steps(store_root, context_id)
            context = await read_test_context_step_context(
                store_root, context_id, steps[0].step_id
            )
            # The effective timezone lives on its own `me` access path inside
            # [Me], because a bare `user_timezone` name resolved to nothing in
            # the Agent's namespace (ME-SECTION-003).
            me_messages = [
                message.content
                for message in context.full_context
                if "[Me]\n" in message.content
            ]
            assert len(me_messages) == 1
            assert 'me.settings.user_timezone = "Asia/Singapore"' in me_messages[0]


pytestmark = pytest.mark.contract_family("runtime.context")
