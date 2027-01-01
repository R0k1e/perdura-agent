"""A keychain that is locked for reads and writes at once delays only who needs it.

On a real Host a write of a secret and a model request wait for the store
together. Meanwhile pages open, another Agent is created, and the Host can stop.
A page that shows a failure withholds its text until it can mask what the store has.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRefusal,
    ScriptedTurn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.waiting_secret_store import LockedStore, page_showing, reached
from perdura.kernel.context.code_run_state import (
    InferencePhase,
    inference_public_id,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def _host(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *first: ScriptedTurn,
) -> AsyncIterator[tuple[LaneHost, str]]:
    root.mkdir()
    async with (
        scripted_inference(root, monkeypatch, [*first, *["Noted."] * 8]),
        open_lane_host(root) as host,
    ):
        yield host, await permitted_workspace_context(host)


async def _write(
    host: LaneHost, context_id: str, revision: int, answers: list[httpx.Response]
) -> None:
    answers.append(
        await host.http.patch(
            f"/ui-api/v1/contexts/{context_id}/secrets/API_KEY",
            json={
                "expected_revision": revision,
                "decision": "bind",
                "value": "fake-value",
            },
            headers=headers("bind", "bind"),
        )
    )


async def _revision(host: LaneHost, context_id: str) -> int:
    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    assert settings.status_code == 200, settings.text
    return settings.json()["revision"]


async def test_the_host_goes_on_while_a_write_and_a_model_request_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _host(tmp_path / "instance", monkeypatch) as (host, context_id):
        revision = await _revision(host, context_id)
        store = LockedStore(monkeypatch)
        answers: list[httpx.Response] = []
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(_write, host, context_id, revision, answers)
                await reached(store.written)
                await post_directed_message(host, context_id, "hello")
                await reached(store.read)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    pages = [
                        await host.http.get(path)
                        for path in (
                            "/ui-api/v1/settings/instance",
                            f"/ui-api/v1/contexts/{context_id}/settings",
                            f"/ui-api/v1/contexts/{context_id}/progress",
                        )
                    ]
                    created = await host.sdk.contexts.create(
                        ContextCreateRequest(
                            instructions="Stay quiet",
                            spec=ContextCreateSpec(
                                model_id=SCRIPTED_MODEL_ID, mcp_servers=()
                            ),
                        ),
                        idempotency_key=IdempotencyKey("other"),
                    )
                assert not answers
                store.released.set()
        finally:
            store.released.set()
        assert [page.status_code for page in pages] == [200] * 3
        assert isinstance(created, Success), created
        assert store.on_loop == 0
        assert answers[0].status_code == 200, answers[0].text
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: any(
                admission.lifecycle is not None
                and admission.lifecycle.phase is InferencePhase.SUCCEEDED
                for admission in state.inferences
            ),
            what="the model to answer",
        )


async def test_the_host_stops_while_a_write_and_a_model_request_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with anyio.create_task_group() as group:
        async with _host(tmp_path / "instance", monkeypatch) as (host, context_id):
            revision = await _revision(host, context_id)
            store = LockedStore(monkeypatch)
            answers: list[httpx.Response] = []
            group.start_soon(_write, host, context_id, revision, answers)
            await reached(store.written)
            await post_directed_message(host, context_id, "hello")
            await reached(store.read)
        try:
            assert not store.released.is_set()
            assert store.on_loop == 0
        finally:
            store.released.set()
            group.cancel_scope.cancel()


async def _refused(host: LaneHost, context_id: str) -> str:
    """Let the model refuse this Context, and give the address of the Inference."""

    await post_directed_message(host, context_id, "hello")
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: any(
            admission.lifecycle is not None
            and admission.lifecycle.phase is InferencePhase.FAILED
            for admission in state.inferences
        ),
        what="the model to refuse",
    )
    return str(inference_public_id(state.inferences[-1].origin))


async def test_a_page_withholds_a_failure_while_the_store_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The value is stored elsewhere later, so nothing is written here since."""

    refused = ProviderRefusal(400, {"error": {"message": "refused fake-value"}})
    async with _host(tmp_path / "instance", monkeypatch, refused) as (host, failed):
        created = await host.http.post(
            "/ui-api/v1/contexts",
            json={"name": "Other"},
            headers=headers("other", "other"),
        )
        other = created.json()["context_id"]
        inference = await _refused(host, failed)
        await page_showing(host.http, "/ui-api/v1/workspaces", "refused fake-value")
        stored: list[httpx.Response] = []
        await _write(host, other, await _revision(host, other), stored)
        assert stored[0].status_code == 200, stored[0].text
        paths = (
            "/ui-api/v1/workspaces",
            "/ui-api/v1/workspaces?include_home=true",
            "/ui-api/v1/attention",
            f"/ui-api/v1/contexts/{failed}/progress",
            f"/ui-api/v1/contexts/{failed}/inferences",
            f"/ui-api/v1/contexts/{failed}/inferences/{inference}",
        )
        store = LockedStore(monkeypatch)
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                pages = [await host.http.get(path) for path in paths]
            assert store.read.is_set()
        finally:
            store.released.set()
        for page in pages:
            assert page.status_code == 200, page.text
            assert "withheld until the stored secrets" in page.text
            assert "refused" not in page.text
            assert "fake-value" not in page.text
        for path in paths:
            shown = await page_showing(host.http, path, "refused")
            assert "fake-value" not in shown
            assert "withheld" not in shown
        assert store.on_loop == 0


async def test_the_host_stops_while_a_withheld_text_waits_for_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = ProviderRefusal(400, {"error": {"message": "refused fake-value"}})
    async with _host(tmp_path / "instance", monkeypatch, refused) as (host, failed):
        await _refused(host, failed)
        store = LockedStore(monkeypatch)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            page = await host.http.get("/ui-api/v1/workspaces")
        assert "withheld until the stored secrets" in page.text
    try:
        assert not store.released.is_set()
    finally:
        store.released.set()
