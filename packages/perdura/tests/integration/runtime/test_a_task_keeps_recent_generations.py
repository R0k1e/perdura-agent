"""A Context retains only the namespace generations its lineage still reaches."""

from __future__ import annotations

from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.infra.persistence.context.layout import context_namespace_root
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    context_namespace_generations_root,
)
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextGoalErrorCode,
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
_RETURN = execute_python_turn("Returning.", "return True")
_FAIL = execute_python_turn(
    "Failing after three markers.",
    'raise RunFailed("fail after three markers")',
)


def _run_request(task: str) -> ContextCreateRequest:
    return ContextCreateRequest(
        goal=task,
        spec=ContextCreateSpec(
            model_id=SCRIPTED_MODEL_ID,
            mcp_servers=(),
        ),
    )


async def _execute_run(client: Client, task: str) -> ContextCompletionReport:
    result = await client.contexts.create(
        _run_request(task),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        client, SdkContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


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
                run = await _execute_run(client, "succeed after three markers")
                assert run.execution_status is ContextExecutionStatus.IDLE, (
                    run.execution_error
                )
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


@pytest.mark.anyio
async def test_a_failed_run_keeps_the_configured_newest_generations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store_root = tmp_path / "instance"
    store_root.mkdir()
    (store_root / "config.yml").write_text(_KEEP_ONE_OVERLAY, encoding="utf-8")
    async with scripted_inference(
        store_root, monkeypatch, (_BIND_ONE, _BIND_TWO, _BIND_THREE, _FAIL)
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                run = await _execute_run(client, "fail after three markers")
                assert run.execution_error is not None
                assert run.execution_error.code is ContextGoalErrorCode.RUN_FAILURE, (
                    run.execution_error
                )
                context_id = ContextId(run.context_id)
                remaining = await _wait_for_generation_count(
                    context_namespace_root(store_root, context_id), 1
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
                reopened = await client.contexts.completion(
                    SdkContextId(str(context_id))
                )
                assert isinstance(reopened, Success), reopened
            remaining_after_open = await _wait_for_generation_count(
                context_namespace_root(store_root, context_id), 1
            )
            assert len(remaining_after_open) == 1
            assert remaining_after_open[0].name == remaining[0].name
            assert not orphan.exists()


pytestmark = pytest.mark.contract_family("runtime.namespace")
