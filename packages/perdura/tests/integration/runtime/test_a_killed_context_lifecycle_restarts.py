"""A killed close cascade and partial explicit deletion resume on the same Instance."""

from __future__ import annotations

import asyncio
import shutil
from multiprocessing.connection import Connection
from pathlib import Path

import httpx
import pytest
from helpers.context_view import view_context
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.deadline import LocalDeadline
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_root,
)
from perdura.kernel.context.lifecycle_commands import REQUEST_CONTEXT_CLOSE
from perdura.kernel.instance.context_provisioning import (
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ContextId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from pydantic import BaseModel, ConfigDict
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.context")

_CLOSE_KEY = {"Idempotency-Key": "crash-lifecycle-close"}
_DELETE_KEY = {"Idempotency-Key": "crash-lifecycle-delete"}
_PROVISION = execute_python_turn(
    "Provision two children and wait for the operator to close this Context.",
    """children = [
    await agents.create("Wait until this Context closes."),
    await agents.create("Wait until this Context closes."),
]
from pathlib import Path
(Path(me.agentdir) / "retained.txt").write_text("retained until explicit deletion")
None""",
)
# Each of the three Contexts keeps a subscription, so Perdura does not reclaim
# it as idle, and its inference ends with the scripted reply to this code.
_PARK = execute_python_turn(
    "Keep this Context open until it is closed.",
    "keep = await events.subscribe(source=events.source.timer.after(3600.0))\n"
    + return_expression(),
)


class _Evidence(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    entries: tuple[ContextDirectoryEntry, ...]
    close_revision: int


def _lifecycle_writer(root: Path, connection: Connection, cut: str) -> None:
    async def run(monkeypatch: pytest.MonkeyPatch) -> None:
        async with scripted_inference(
            root, monkeypatch, (_PROVISION, _PARK, _PARK, _PARK)
        ):
            app = create_test_http_app(root)
            async with app.router.lifespan_context(app):
                state = host_server_state(app)
                transport = httpx.ASGITransport(app=app)
                async with (
                    Client.connect(
                        "http://perdura.test",
                        token=http_app_token(app),
                        transport=transport,
                    ) as client,
                    httpx.AsyncClient(
                        headers={"Authorization": f"Bearer {http_app_token(app)}"},
                        transport=transport,
                        base_url="http://perdura.test",
                    ) as http,
                ):
                    started = await client.contexts.create(
                        ContextCreateRequest(
                            instructions="Provision a subtree for interrupted lifecycle recovery.",
                            spec=ContextCreateSpec(
                                model_id="fake-model",
                                mcp_servers=(),
                            ),
                        ),
                        idempotency_key=IdempotencyKey("crash-lifecycle-parent"),
                    )
                    assert isinstance(started, Success), started
                    created = started.unwrap()
                    parent = ContextId(created.context_id)
                    await wait_for_context_state(
                        state,
                        context_id=created.context_id,
                        predicate=parked,
                        what="the parent Context to wait",
                    )
                    runtime = state.services.runtime
                    directory = runtime.state.contexts
                    members = (parent, *directory.descendant_context_ids(parent))
                    assert len(members) == 3
                    for member in members[1:]:
                        await view_context(runtime, member)
                        waiting = await wait_for_context_state(
                            state,
                            context_id=str(member),
                            predicate=parked,
                            what="the child Context to wait",
                        )
                        (opening,) = waiting.inferences
                        assert opening.lifecycle is not None
                        assert opening.lifecycle.settled_at is not None
                    entries = tuple(
                        entry
                        for member in members
                        if (entry := directory.entry(member)) is not None
                    )
                    assert len(entries) == len(members)
                    evidence = _Evidence(
                        entries=entries,
                        close_revision=(
                            await view_context(runtime, parent)
                        ).record.revision,
                    )
                    if cut == "cascade":
                        original_submit = ContextCommandAdmission.submit_held

                        async def submit(
                            self: ContextCommandAdmission,
                            context_id: ContextId,
                            command: Command,
                            *,
                            deadline: LocalDeadline,
                        ) -> AppendReceipt:
                            receipt = await original_submit(
                                self, context_id, command, deadline=deadline
                            )
                            if (
                                context_id == members[1]
                                and command.name == REQUEST_CONTEXT_CLOSE
                            ):
                                # The archive closes the children before the
                                # parent: the first is closing, the second is
                                # still open.
                                lifecycles = tuple(
                                    (
                                        await view_context(runtime, member)
                                    ).record.lifecycle
                                    for member in members
                                )
                                assert lifecycles[1] is not ContextLifecycle.OPEN
                                assert lifecycles[2] is ContextLifecycle.OPEN
                                hold_host_at_cut(
                                    connection, evidence.model_dump_json().encode()
                                )
                            return receipt

                        monkeypatch.setattr(
                            ContextCommandAdmission, "submit_held", submit
                        )
                    closed = await http.post(
                        f"/api/v1/workspaces/{parent}:archive",
                        params={"wait_for_archived": "true"},
                        headers=_CLOSE_KEY,
                        json={"expected_revision": evidence.close_revision},
                    )
                    assert closed.status_code == 200, closed.text
                    assert closed.json()["lifecycle"] == "closed"
                    original_unlink = Path.unlink
                    original_rmtree = shutil.rmtree
                    parent_root = context_store_root(root, parent)

                    def removed(path: Path) -> None:
                        if path.parent != parent_root:
                            return
                        reached = (
                            cut == "partial-root"
                            and path == context_shared_root(root, parent)
                        ) or (cut == "removed-log" and path.name == "domain.db")
                        if reached:
                            assert parent_root.exists()
                            assert not path.exists()
                            for member in members:
                                entry = runtime.state.contexts.entry(member)
                                assert entry is not None
                                assert entry.phase is ContextProvisioningPhase.DELETING
                            hold_host_at_cut(
                                connection, evidence.model_dump_json().encode()
                            )

                    def unlink(path, *args, **kwargs):
                        result = original_unlink(path, *args, **kwargs)
                        removed(path)
                        return result

                    def rmtree(path, *args, **kwargs):
                        result = original_rmtree(path, *args, **kwargs)
                        removed(Path(path))
                        return result

                    monkeypatch.setattr(Path, "unlink", unlink)
                    monkeypatch.setattr(shutil, "rmtree", rmtree)
                    response = await http.post(
                        f"/api/v1/workspaces/{parent}:delete",
                        headers=_DELETE_KEY,
                        json={},
                    )
                    raise AssertionError(f"Writer never reached cut: {response.text}")

    with pytest.MonkeyPatch.context() as monkeypatch:
        asyncio.run(run(monkeypatch))


async def _history(http: httpx.AsyncClient, path: str) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    after = 0
    while True:
        response = await http.get(path, params={"after_position": after, "limit": 200})
        assert response.status_code == 200, response.text
        page = response.json()
        records.extend(page["records"])
        if page["next_after_position"] is None:
            return records
        after = page["next_after_position"]


@pytest.mark.anyio
@pytest.mark.parametrize("cut", ["cascade", "partial-root", "removed-log"])
async def test_a_killed_context_lifecycle_resumes_on_the_same_instance(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    evidence = _Evidence.model_validate_json(
        await kill_host_at_cut(_lifecycle_writer, root, cut)
    )
    members = tuple(entry.intent.context_id for entry in evidence.entries)
    parent = members[0]
    if cut == "partial-root":
        assert (context_store_root(root, parent) / "domain.db").is_file()
        assert not context_shared_root(root, parent).exists()
    elif cut == "removed-log":
        assert context_store_root(root, parent).is_dir()
        assert not (context_store_root(root, parent) / "domain.db").exists()
    app = create_test_http_app(root)
    async with app.router.lifespan_context(app):
        runtime = host_server_state(app).services.runtime
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
        ) as http:
            if cut == "cascade":
                state = host_server_state(app)
                for member in members:
                    if member == parent:
                        response = await http.get(
                            f"/api/v1/workspaces/{member}/lifecycle",
                            params={"wait_for_archived": "true"},
                        )
                        assert response.status_code == 200, response.text
                        assert response.json()["lifecycle"] == "closed"
                    else:
                        await wait_for_context_state(
                            state,
                            context_id=str(member),
                            predicate=lambda snapshot: snapshot.record.lifecycle
                            is ContextLifecycle.CLOSED,
                            what="closed nested child after workspace archive",
                        )
                    assert context_store_root(root, member).is_dir()
                    history = await _history(
                        http, f"/ui-api/v1/contexts/{member}/history/messages"
                    )
                    for message_name in ("context.close_requested", "context.closed"):
                        assert (
                            sum(row["message_name"] == message_name for row in history)
                            == 1
                        )
                parent_history = await _history(
                    http, f"/ui-api/v1/contexts/{parent}/history/messages"
                )
                retried = await http.post(
                    f"/api/v1/workspaces/{parent}:archive",
                    params={"wait_for_archived": "true"},
                    headers=_CLOSE_KEY,
                    json={"expected_revision": evidence.close_revision},
                )
                assert retried.status_code == 200, retried.text
                assert retried.json()["lifecycle"] == "closed"
                assert (
                    await _history(
                        http, f"/ui-api/v1/contexts/{parent}/history/messages"
                    )
                    == parent_history
                )
                return
            directory_before_retry = runtime.state.contexts
            history_before_retry = await _history(
                http, "/ui-api/v1/instance/history/messages"
            )
            for entry in evidence.entries:
                member = entry.intent.context_id
                assert not context_store_root(root, member).exists()
                assert directory_before_retry.entry(member) is None
                tombstone = directory_before_retry.tombstone(member)
                assert tombstone is not None
                assert (
                    tombstone.provisioning_message_id == entry.provisioning_message_id
                )
                assert (
                    tombstone.source_operation_identity
                    == entry.intent.source_operation_identity
                )
                record = next(
                    row
                    for row in history_before_retry
                    if row["message_id"] == entry.provisioning_message_id
                )
                assert record["message_name"] == "instance.context_tombstone"
                assert record["data"] == {
                    "context_id": member,
                    "deleted_at": tombstone.deleted_at,
                }
                for path in (
                    f"/api/v1/workspaces/{member}/lifecycle",
                    f"/ui-api/v1/contexts/{member}",
                ):
                    response = await http.get(path)
                    assert response.status_code == 410, response.text
                    assert response.json()["detail"]["code"] == "context_deleted"
            for _ in range(2):
                retried = await http.post(
                    f"/api/v1/workspaces/{parent}:delete", headers=_DELETE_KEY, json={}
                )
                assert retried.status_code == 200, retried.text
                assert retried.json() == {
                    "workspace_id": parent,
                    "deleted_context_ids": list(members),
                    "phase": "deleted",
                }
            assert runtime.state.contexts == directory_before_retry
            assert (
                await _history(http, "/ui-api/v1/instance/history/messages")
                == history_before_retry
            )
