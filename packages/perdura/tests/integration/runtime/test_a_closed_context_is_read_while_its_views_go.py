"""Every read of a closed Context is answered while its Plugin views are released.

A closed Context holds no Plugin view, so a read builds one, and the residency
pass that finds the Context closed releases it. Here that release starts with
every build and waits for the build alone: whatever a read does with its view
after another await finds it gone. The routes come from the application, so a
new read of a Context is covered when it is added.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import answered, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.abi.context import ContextLifecycle
from perdura.api.http.plane import HttpPlane
from perdura.api.http.router_catalog import PLANE_ROUTES
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

# A stream of projections has no end to read to.
_STREAMS = ("/events",)
_UNNAMED_READS = ("/ui-api/v1/workspaces", "/ui-api/v1/search?q=minutes")
_ALWAYS_ANSWERED = (
    "/ui-api/v1/contexts/{context_id}",
    "/ui-api/v1/contexts/{context_id}/applications",
    "/ui-api/v1/contexts/{context_id}/settings",
    "/ui-api/v1/contexts/{context_id}/permissions",
    "/ui-api/v1/contexts/{context_id}/plugins",
    "/ui-api/v1/contexts/{context_id}/plugins/{name}/config",
    "/ui-api/v1/contexts/{context_id}/memory",
    "/ui-api/v1/contexts/{context_id}/files/roots",
    "/ui-api/v1/contexts/{context_id}/observability",
    "/ui-api/v1/contexts/{context_id}/history/messages",
    "/ui-api/v1/workspaces/{workspace_id}/lifecycle",
)


def _reads(values: dict[str, str]) -> dict[str, str]:
    """Each read route that these values complete, and its address."""

    return {
        route.path: route.path.format(**values)
        for plane in (HttpPlane.PUBLIC, HttpPlane.DASHBOARD)
        for route in PLANE_ROUTES[plane]
        if "GET" in (route.methods or ())
        and not route.path.endswith(_STREAMS)
        and set(route.param_convertors) <= set(values)
        and {"context_id", "workspace_id"} & set(route.param_convertors)
    } | {path: path for path in _UNNAMED_READS}


@asynccontextmanager
async def _views_released_as_built(
    monkeypatch: pytest.MonkeyPatch, closed: ContextId
) -> AsyncIterator[None]:
    ensure = ContextPluginRuntime.ensure
    async with anyio.create_task_group() as releases:

        async def released(
            self: ContextPluginRuntime, configuration: ResolvedContext
        ) -> None:
            if configuration.lineage[-1].context_id == closed:
                releases.start_soon(self.release_views, closed)
            await ensure(self, configuration)

        with monkeypatch.context() as patched:
            patched.setattr(ContextPluginRuntime, "ensure", released)
            yield


async def _statuses(host: LaneHost, reads: dict[str, str]) -> dict[str, int]:
    return {
        path: (await host.http.get(address)).status_code
        for path, address in reads.items()
    }


async def _answers_every_read(
    host: LaneHost, monkeypatch: pytest.MonkeyPatch, closed: ContextId, inference: str
) -> None:
    values = {
        "context_id": str(closed),
        "workspace_id": str(closed),
        "inference_id": inference,
        "name": "tool-web",
    }
    reads = _reads(values)
    async with _views_released_as_built(monkeypatch, closed):
        disturbed = await _statuses(host, reads)
    undisturbed = await _statuses(host, reads)
    assert {
        path: (disturbed[path], status)
        for path, status in undisturbed.items()
        if disturbed[path] != status
    } == {}
    assert {path: undisturbed[path] for path in _ALWAYS_ANSWERED} == dict.fromkeys(
        _ALWAYS_ANSWERED, 200
    )
    assert {undisturbed[path] for path in _UNNAMED_READS} == {200}


async def test_a_closed_context_is_read_while_its_views_are_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ("Kept.",)):
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep the minutes",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("create"),
            )
            assert isinstance(created, Success), created
            closed = ContextId(created.unwrap().context_id)
            asked = await post_directed_message(host, str(closed), "The minutes")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(closed),
                predicate=lambda current: answered(current, asked),
                what="the workspace to answer",
            )
            inference = str(inference_read_facts(state)[-1].inference_id)
            archived = await host.sdk.workspaces.archive(
                SdkContextId(str(closed)),
                PublicWorkspaceArchiveRequest(expected_revision=state.record.revision),
                wait_for_archived=True,
                idempotency_key=IdempotencyKey("archive"),
            )
            assert isinstance(archived, Success), archived
            await _answers_every_read(host, monkeypatch, closed, inference)
        async with open_lane_host(root) as host:
            await _answers_every_read(host, monkeypatch, closed, inference)
            runtime = host_server_state(host.app).services.runtime
            assert (await runtime.current(closed)).record.lifecycle is (
                ContextLifecycle.CLOSED
            )
