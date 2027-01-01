"""A keychain that waits for a person before it gives a value stops one reader.

On a real Host the store gives one value only once released. Meanwhile another
Agent is created, which needs the admission of the Instance, a page opens, and
the Host can stop.
"""

import hashlib
import hmac
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.mcp_fixture import running_mcp_fixture
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    SCRIPTED_PROVIDER_API_KEY,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import allow_instance_leavings
from helpers.waiting_secret_store import WaitingReads, reached
from mcp.server.fastmcp import FastMCP
from perdura.abi.plugin.security import secret_placeholder
from perdura.infra.config.paths import instance_secrets_dir
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = pytest.mark.anyio

_VALUE = "Bearer waiting-fake-value"


@dataclass(frozen=True)
class _Reader:
    """One use of a stored value: what it reads, its start and its good end."""

    word: str
    use: Callable[[], Awaitable[None]]
    ended: Callable[[], Awaitable[None]]


async def _create(host: LaneHost, key: str) -> None:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Stay quiet",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created


async def _bind(host: LaneHost, context_id: str) -> None:
    settings = await host.http.get(f"/ui-api/v1/contexts/{context_id}/settings")
    bound = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/OWN_KEY",
        json={
            "expected_revision": settings.json()["revision"],
            "decision": "bind",
            "value": _VALUE,
        },
        headers=headers("bind", "bind"),
    )
    assert bound.status_code == 200, bound.text


def _stored(root: Path) -> set[str]:
    store = LocalSecretBackend(instance_secrets_dir(root) / "secrets.json")
    return {
        store.get(name) or ""
        for name in store.list_names()
        if name.startswith("perdura-operation:")
    }


async def _said(host: LaneHost, context_id: str, text: str) -> None:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: any(
            text in getattr(message.content, "text", "") for message in state.messages
        ),
        what=f"the Agent to say {text!r}",
    )


async def _replied(host: LaneHost, context_id: str) -> None:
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


@asynccontextmanager
async def _reader(
    root: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> AsyncIterator[tuple[LaneHost, _Reader]]:
    received: list[str | None] = []
    root.mkdir()
    (root / "config.yml").write_text(
        "public_base_url: https://hooks.example.com\n", encoding="utf-8"
    )
    async with (
        running_mcp_fixture(FastMCP("origin", stateless_http=True), received) as url,
        scripted_inference(root, monkeypatch, ["Noted."] * 12) as inference,
        open_lane_host(root) as host,
    ):
        for marker, code in (
            (
                "send-the-key",
                f'await web.request("GET", {url!r}, headers='
                f'{{"Authorization": {secret_placeholder("OWN_KEY")!r}}})\n'
                'await me.dashboard.send("The request ended.")',
            ),
            (
                "start-the-shell",
                'await shell.spawn(["true"], '
                f'env={{"KEY": {secret_placeholder("OWN_KEY")!r}}})\n'
                'await me.dashboard.send("The shell began.")',
            ),
            (
                "open-the-hook",
                'await events.webhook.register("hook", endpoint_id="hook")\n'
                'await me.dashboard.send("The hook is open.")',
            ),
        ):
            inference.answer_when(marker, execute_python_turn("Run it.", code))
        await allow_instance_leavings(
            host.http, (("network", "*"),), idempotency_key="allow-network"
        )
        workspace = await permitted_workspace_context(host)
        await _bind(host, workspace)

        async def told(text: str) -> None:
            await post_directed_message(host, workspace, text)

        if kind == "model":
            yield (
                host,
                _Reader(
                    SCRIPTED_PROVIDER_API_KEY,
                    lambda: told("hello"),
                    lambda: _replied(host, workspace),
                ),
            )
        elif kind in ("request", "shell"):
            marker, end = {
                "request": ("send-the-key", "The request ended."),
                "shell": ("start-the-shell", "The shell began."),
            }[kind]
            yield (
                host,
                _Reader(
                    _VALUE,
                    lambda: told(marker),
                    lambda: _said(host, workspace, end),
                ),
            )
        else:
            before = _stored(root)
            await told("open-the-hook")
            await _said(host, workspace, "The hook is open.")
            (secret,) = _stored(root) - before
            body = b'{"event":"once"}'
            signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
            answers: list[httpx.Response] = []

            async def deliver() -> None:
                answers.append(
                    await host.http.post(
                        "/ingress/v1/webhooks/hook",
                        content=body,
                        headers={
                            "content-type": "application/json",
                            "x-webhook-signature": signature,
                        },
                    )
                )

            async def delivered() -> None:
                assert [answer.status_code for answer in answers] == [200]

            yield host, _Reader(secret, deliver, delivered)


_KINDS = ("model", "request", "shell", "webhook")


@pytest.mark.parametrize("kind", _KINDS)
async def test_the_host_goes_on_while_one_value_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async with _reader(tmp_path / "instance", monkeypatch, kind) as (host, reader):
        store = WaitingReads(monkeypatch, reader.word)
        try:
            async with anyio.create_task_group() as group:
                group.start_soon(reader.use)
                await reached(store.asked)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    page = await host.http.get("/ui-api/v1/settings/instance")
                    await _create(host, "other")
                store.released.set()
        finally:
            store.released.set()
        assert page.status_code == 200, page.text
        assert store.on_loop == 0
        await reader.ended()
        assert store.on_loop == 0


@pytest.mark.parametrize("kind", _KINDS)
async def test_the_host_stops_while_one_value_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    async with anyio.create_task_group() as group:
        async with _reader(tmp_path / "instance", monkeypatch, kind) as (_, reader):
            store = WaitingReads(monkeypatch, reader.word)
            group.start_soon(reader.use)
            await reached(store.asked)
        try:
            assert not store.given.is_set()
            assert store.on_loop == 0
        finally:
            store.released.set()
            group.cancel_scope.cancel()
