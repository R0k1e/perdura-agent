"""Dashboard reads share current projections and leave immutable bytes off-loop."""

import threading
from collections import Counter
from pathlib import Path

import anyio
import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import view_context
from helpers.http_sdk_lane_app import application_services, open_lane_host
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.resource_attachment import SubmittedResource
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    WorkItemOrigin,
    WorkResultInput,
)
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    WorkItemId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


@pytest.mark.parametrize("first_outcome", ("complete", "cancel", "unavailable"))
async def test_overlapping_directory_and_attention_join_one_row_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_outcome: str,
) -> None:
    entered = anyio.Event()
    competing = anyio.Event()
    release = anyio.Event()
    first_finished = anyio.Event()
    counts: Counter[ContextId] = Counter()
    read_work = ContextSupervisor.read_receipt_work
    original_attention = ContextDashboardQueries.attention

    async def gated(self, owner, through):
        counts[owner] += 1
        entered.set()
        await release.wait()
        if first_outcome == "unavailable" and counts[owner] == 1:
            raise ContextRuntimeUnavailableError(owner)
        return await read_work(self, owner, through)

    async def observed_attention(self, call):
        competing.set()
        return await original_attention(self, call)

    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            monkeypatch.setattr(ContextSupervisor, "read_receipt_work", gated)
            monkeypatch.setattr(
                ContextDashboardQueries, "attention", observed_attention
            )
            responses = []
            first_scopes = []

            async def read(path):
                response = await host.http.get(path)
                responses.append(response)

            async def first_read():
                try:
                    with anyio.CancelScope() as scope:
                        first_scopes.append(scope)
                        await read("/ui-api/v1/workspaces")
                finally:
                    first_finished.set()

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with anyio.create_task_group() as group:
                    group.start_soon(first_read)
                    await entered.wait()
                    group.start_soon(read, "/ui-api/v1/attention")
                    await competing.wait()
                    if first_outcome == "cancel":
                        first_scopes[0].cancel()
                        await first_finished.wait()
                    release.set()
            assert len(responses) == (1 if first_outcome == "cancel" else 2)
            assert all(response.status_code == 200 for response in responses)
            assert counts
            assert set(counts.values()) == {1 if first_outcome == "complete" else 2}


async def test_directory_and_attention_reuse_only_unchanged_authorized_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counts: Counter[ContextId] = Counter()
    read_work = ContextSupervisor.read_receipt_work

    async def counted(self, owner, through):
        counts[owner] += 1
        return await read_work(self, owner, through)

    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Unchanged sibling"},
                headers={"Idempotency-Key": "row-sibling"},
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            personal = (await host.http.get("/ui-api/v1/personal-context")).json()[
                "context_id"
            ]
            monkeypatch.setattr(ContextSupervisor, "read_receipt_work", counted)
            directory = await host.http.get("/ui-api/v1/workspaces")
            assert directory.status_code == 200, directory.text
            baseline = counts.copy()
            attention = await host.http.get("/ui-api/v1/attention")
            assert attention.status_code == 200, attention.text
            assert counts == baseline
            row = next(
                item
                for item in directory.json()["items"]
                if item["context_id"] == owner
            )
            changed = await host.http.patch(
                f"/ui-api/v1/contexts/{owner}",
                json={"expected_revision": row["revision"], "title": "Changed sibling"},
                headers={"Idempotency-Key": "row-change"},
            )
            assert changed.status_code == 200, changed.text
            refreshed = await host.http.get("/ui-api/v1/attention")
            assert refreshed.status_code == 200, refreshed.text
            assert counts[ContextId(personal)] == baseline[ContextId(personal)]
            assert counts[owner] == baseline[owner] + 1
            assert (
                next(
                    item
                    for item in refreshed.json()["sources"]
                    if item["context_id"] == owner
                )["title"]
                == "Changed sibling"
            )


async def test_result_metadata_does_not_read_resource_bytes_and_content_verifies_off_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            personal = await host.http.get("/ui-api/v1/personal-context")
            owner = ContextId(personal.json()["context_id"])
            uploaded = await host.http.post(
                f"/api/v1/contexts/{owner}/upload",
                files={"file": ("report.txt", b"immutable report", "text/plain")},
                headers={"Idempotency-Key": "projection-resource"},
            )
            assert uploaded.status_code == 200, uploaded.text
            resource_id = ResourceId(uploaded.json()["resource_id"])
            runtime = application_services(host).runtime
            await runtime.submit(
                owner,
                Command(
                    command_id=CommandId("projection-work"),
                    name=CREATE_WORK,
                    data=CreateWorkItem(
                        context_id=owner,
                        work_item_id=WorkItemId("result-work"),
                        goal="Publish report",
                        initial_refs=(),
                        origin=WorkItemOrigin.RUNTIME,
                        message_id=MessageId("projection-work"),
                        occurred_at=OccurredAt(1),
                    ),
                ),
                deadline=actor_test_deadline(),
            )
            for operation, model in ((COMPLETE_WORK, CompleteWorkItem),):
                identity = str(operation)
                data = model(
                    work_item_id=WorkItemId("result-work"),
                    message_id=MessageId(identity),
                    occurred_at=runtime.command_time(),
                )
                if isinstance(data, CompleteWorkItem):
                    data = data.model_copy(
                        update={
                            "result": WorkResultInput(
                                title="Published report",
                                resources=(
                                    SubmittedResource(
                                        resource_id=resource_id, name="report.txt"
                                    ),
                                ),
                            )
                        }
                    )
                await runtime.submit(
                    owner,
                    Command(command_id=CommandId(identity), name=operation, data=data),
                    deadline=actor_test_deadline(),
                )
            read_threads: list[int] = []
            original = ContentAddressedResourceStore.read

            def tracked(store, record):
                read_threads.append(threading.get_ident())
                return original(store, record)

            monkeypatch.setattr(ContentAddressedResourceStore, "read", tracked)
            result = await host.http.get(f"/ui-api/v1/contexts/{owner}/results")
            assert result.status_code == 200, result.text
            assert result.json()["items"][0]["resources"][0]["name"] == "report.txt"
            assert read_threads == []
            content = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/resources/{resource_id}"
            )
            assert content.status_code == 200, content.text
            assert content.content == b"immutable report"
            assert read_threads
            assert all(identity != threading.get_ident() for identity in read_threads)
            state = await view_context(runtime, owner)
            (record,) = (
                item for item in state.resources if item.resource_id == resource_id
            )
            store = ContentAddressedResourceStore(
                context_resources_root(tmp_path, owner)
            )
            store.resolve_content_path(record.locator).write_bytes(b"tampered")
            metadata = await host.http.get(f"/ui-api/v1/contexts/{owner}/results")
            assert metadata.status_code == 200, metadata.text
            assert metadata.json()["items"] == result.json()["items"]
            refused = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/resources/{resource_id}"
            )
            assert refused.status_code == 400, refused.text
