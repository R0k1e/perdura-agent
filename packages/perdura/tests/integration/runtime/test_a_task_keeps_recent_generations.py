"""A Context retains only the namespace generations its lineage still reaches.

A successful execution commits its newest generation. A legacy failed Run or
an uncaught native CodeRun exception retains the configured committed lineage;
reopening removes an orphan without discarding the selected head.
"""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_store_outcome,
)
from helpers.execution_path import native_execution
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_state,
)
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.infra.persistence.context.layout import context_namespace_root
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    context_namespace_generations_root,
    namespace_generation_dir,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

_KEEP_ONE_OVERLAY = """runtime:
  residency:
    namespace_generation_keep: 1
"""

_BIND_ONE = execute_python_turn("Binding the first marker.", "marker = 'one'")
_BIND_TWO = execute_python_turn("Binding the second marker.", "marker = 'two'")
_BIND_THREE = execute_python_turn("Binding the third marker.", "marker = 'three'")
_RETURN = execute_python_turn("Returning.", return_expression("True"))
_FAIL = execute_python_turn(
    "Failing after three markers.",
    'raise RuntimeError("fail after three markers")'
    if native_execution()
    else 'raise RunFailed("fail after three markers")',
)
_FAIL_TURNS = (_BIND_ONE, _BIND_TWO, _BIND_THREE, _FAIL) + (
    ("The code failure has been recorded.",) if native_execution() else ()
)


def _run_request(task: str) -> ContextCreateRequest:
    return ContextCreateRequest(
        instructions=task,
        spec=ContextCreateSpec(
            model_id=SCRIPTED_MODEL_ID,
            mcp_servers=(),
        ),
    )


async def _execute_run(client: Client, store_root: Path, task: str) -> RunOutcome:
    result = await client.contexts.create(
        _run_request(task),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    return await wait_for_store_outcome(
        store_root, ContextId(result.unwrap().context_id)
    )


def _generation_directories(root: Path) -> tuple[Path, ...]:
    if not root.exists():
        return ()
    return tuple(
        path
        for path in root.iterdir()
        if path.is_dir() and not path.name.startswith(".")
    )


async def _wait_for_generation_count(root: Path, count: int) -> tuple[Path, ...]:
    deadline = anyio.current_time() + RUNTIME_OBSERVATION_BUDGET_SECONDS
    remaining = _generation_directories(root)
    while len(remaining) != count and anyio.current_time() < deadline:
        await anyio.sleep(0.05)
        remaining = _generation_directories(root)
    assert len(remaining) == count, remaining
    return remaining


@pytest.mark.anyio
async def test_a_succeeded_run_leaves_its_newest_generation_as_the_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    (store_root / "config.yml").write_text(_KEEP_ONE_OVERLAY, encoding="utf-8")
    async with scripted_inference(
        store_root, monkeypatch, (_BIND_ONE, _BIND_TWO, _BIND_THREE, _RETURN)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                run = await _execute_run(
                    client, store_root, "succeed after three markers"
                )
                assert run.status is RunOutcomeStatus.RETURNED, run.error
                context_id = ContextId(run.context_id)
                await _wait_for_generation_count(
                    context_namespace_root(store_root, context_id), 1
                )
                assert (
                    _generation_directories(
                        context_namespace_generations_root(store_root, context_id)
                    )
                    == ()
                )
                if native_execution():
                    head = run.state.namespace_head
                    assert head is not None
                    final = run.state.code_runs.settled[-1]
                    assert final.outcome is CodeRunOutcome.SUCCEEDED
                    assert head.code_run_claim_id == final.claim.claim_id
                    assert namespace_generation_dir(
                        store_root, context_id, head.generation.step_terminal_message_id
                    ).is_dir()


@pytest.mark.anyio
async def test_a_failed_run_keeps_the_configured_newest_generations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    (store_root / "config.yml").write_text(_KEEP_ONE_OVERLAY, encoding="utf-8")
    async with scripted_inference(store_root, monkeypatch, _FAIL_TURNS):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                run = await _execute_run(client, store_root, "fail after three markers")
                if native_execution():
                    answered = run.after_failed_program()
                    assert answered.status is RunOutcomeStatus.RETURNED, answered.error
                    final = run.state.code_runs.settled[-1]
                    assert final.outcome is CodeRunOutcome.FAILED
                    assert final.exception_type == "RuntimeError"
                    assert final.traceback is not None
                    assert "fail after three markers" in final.traceback
                    head = run.state.namespace_head
                    assert (
                        head is not None
                        and head.code_run_claim_id == final.claim.claim_id
                    )
                else:
                    assert run.error is not None
                    assert run.failure_origin is RunFailureClaimOrigin.AGENT_CLAIMED, (
                        run.error
                    )
                context_id = ContextId(run.context_id)
                remaining = await _wait_for_generation_count(
                    context_namespace_root(store_root, context_id), 1
                )

                if native_execution():
                    assert head is not None
                    assert remaining == (
                        namespace_generation_dir(
                            store_root,
                            context_id,
                            head.generation.step_terminal_message_id,
                        ),
                    )
                orphan = remaining[0].parent / "orphan-generation"
                orphan.mkdir()
                (orphan / "manifest.json").write_text("{}", encoding="utf-8")

        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                reopened = await client.contexts.state(SdkContextId(str(context_id)))
                assert isinstance(reopened, Success), reopened
                if native_execution():
                    # Startup only reads CurrentContextState. Request the
                    # history explicitly so the runtime reconciles generations
                    # against its committed CodeRun lineage.
                    recovered = await read_test_context_state(store_root, context_id)
                    assert recovered.namespace_head == head
            remaining_after_open = await _wait_for_generation_count(
                context_namespace_root(store_root, context_id), 1
            )
            assert len(remaining_after_open) == 1
            assert remaining_after_open[0].name == remaining[0].name
            assert not orphan.exists()


pytestmark = pytest.mark.contract_family("runtime.namespace")
