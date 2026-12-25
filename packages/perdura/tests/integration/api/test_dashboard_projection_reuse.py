"""Dashboard reads follow each change and leave immutable bytes off-loop."""

import threading
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.context_view import view_context
from helpers.http_sdk_lane_app import application_services, open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.abi.resource_attachment import SubmittedResource
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.resource.store import ContentAddressedResourceStore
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


async def test_a_changed_title_shows_in_the_next_directory_and_attention_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with scripted_inference(tmp_path, monkeypatch, ()):
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Unchanged sibling"},
                headers={"Idempotency-Key": "row-sibling"},
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            directory = await host.http.get("/ui-api/v1/workspaces")
            assert directory.status_code == 200, directory.text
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
