"""A workspace on an existing Host folder works in it and never owns it."""

import json
from collections.abc import Sequence
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import permitted_personal_context
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_store_root,
)
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    InferenceAdmission,
    InferencePhase,
    inference_public_id,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.inbox.inputs import conversation_input
from perdura.primitive.identities import ContextId, MessageId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_REPORT = "report.json"
_CHILD_ACTIVATION = "Observe the child directories now."


class _FolderInference(QueuedInferenceServer):
    """Route concurrent child requests by Agent identity and current input."""

    def __init__(
        self, workspace_turns: Sequence[ScriptedTurn], child_turn: ScriptedTurn
    ) -> None:
        super().__init__(workspace_turns)
        self.child_turn = child_turn

    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        payload = request.payload
        if isinstance(payload, dict):
            messages = payload.get("messages")
            if isinstance(messages, list) and len(messages) == 3:
                stable = messages[1].get("content")
                volatile = messages[2].get("content")
                if (
                    isinstance(stable, str)
                    and stable.startswith("[Agent]\nContext ")
                    and "role child." in stable.splitlines()[1]
                    and isinstance(volatile, str)
                    and "[Input]\n" in volatile
                ):
                    current = volatile.rsplit("[Input]\n", 1)[1]
                    if current.startswith('{"opening":'):
                        return "Ready to observe the shared folder."
                    if current.startswith(('{"message_id":', '{"message":')) and (
                        _CHILD_ACTIVATION in volatile
                    ):
                        return self.child_turn
        return super()._answer_outside_the_script(request)


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


async def _create(host: LaneHost, key: str, folder: Path) -> str:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": key, "instructions": f"Work on {key}.", "folder": str(folder)},
        headers=headers(key, key),
    )
    assert created.status_code == 200, created.text
    return created.json()["context_id"]


def _latest_inference(state: ContextState) -> InferenceAdmission:
    admitted = tuple(item for item in state.code_runs.admissions if item.lifecycle)
    assert admitted, "no Inference was admitted"
    return max(admitted, key=lambda item: float(item.admitted_at))


async def _settled(
    host: LaneHost,
    context_id: str,
    what: str,
    *,
    input_message_id: MessageId | None = None,
) -> dict[str, object]:
    settled = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: run_outcome(snapshot).status
        is not RunOutcomeStatus.PENDING
        and (
            input_message_id is None
            or _latest_inference(snapshot).origin.input_message_id == input_message_id
        ),
        what=what,
    )
    if native_execution():
        outcome = run_outcome(settled)
        assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
        records = settled.code_runs.records_of(
            inference_public_id(_latest_inference(settled).origin)
        )
        assert records
        for record in records:
            code = settled.code_runs.settlement(record.code_run_id)
            assert code is not None and code.outcome is CodeRunOutcome.SUCCEEDED
    return json.loads(
        (
            context_shared_root(host.store_root, ContextId(context_id)) / _REPORT
        ).read_text()
    )


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent scripts read and modify the test-owned folder, write memory, create and activate a child and record paths; they launch no process or dependency installation.",
)
async def test_workspaces_share_a_folder_and_its_memory_and_deletion_keeps_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    folder = tmp_path / "project"
    (folder / "src").mkdir(parents=True)
    (folder / "notes.txt").write_text("first line\n")
    (folder / "src" / "app.py").write_text("print('app')\n")
    report = (
        f'import json\n(me.agentdir / "{_REPORT}").write_text(json.dumps(report))\n'
    )
    turns = (
        execute_python_turn(
            "Look at the existing folder.",
            "import os\n"
            'listing = sorted(str(p.relative_to(me.workspace)) for p in me.workspace.rglob("*") if p.is_file() and ".perdura" not in p.parts)\n'
            "cwd = os.getcwd()\n"
            'await show(path=me.workspace / "notes.txt")',
        ),
        execute_python_turn(
            "Edit the shown file, remember, and delegate.",
            'before = (me.workspace / "notes.txt").read_text()\n'
            '(me.workspace / "notes.txt").write_text(before + "second line\\n")\n'
            'await wiki.write("shared.md", type="insight", title="Folder note", content="folder-marker", description="Folder memory")\n'
            'child = await agents.create("Look at the folder")\n'
            + (
                f"activation = await child.send({_CHILD_ACTIVATION!r})\n"
                if native_execution()
                else ""
            )
            + 'report = {"workspace": str(me.workspace), "cwd": cwd, "listing": listing, "child_id": str(child.context_id)}\n'
            + (
                "report['child_request_id'] = activation.message_id\n"
                if native_execution()
                else ""
            )
            + report
            + return_expression(),
        ),
        execute_python_turn(
            "Observe the child's directories.",
            "import os\n"
            'report = {"workspace": str(me.workspace), "cwd": os.getcwd(), "agentdir": str(me.agentdir)}\n'
            + report,
        ),
        execute_python_turn("Finish.", return_expression()),
        execute_python_turn(
            "Read the memory the other workspace wrote.",
            'note = await wiki.read(me.workspace / ".perdura" / "memory" / "shared.md")\n'
            'report = {"memory": note["content"]}\n' + report,
        ),
        execute_python_turn("Finish.", return_expression()),
    )
    server = (
        _FolderInference(
            (turns[0], turns[1], turns[4], turns[5]),
            execute_python_turn(turns[2].summary, turns[2].code + return_expression()),
        )
        if native_execution()
        else QueuedInferenceServer(turns)
    )
    with server:
        await configure_local_provider(store_root, server.port, monkeypatch)
        async with open_lane_host(store_root) as host:
            await permitted_personal_context(host)
            first_id = await _create(host, "folder-first", folder)
            first = await _settled(host, first_id, "the first folder workspace")
            resolved = str(folder.resolve())
            assert first["workspace"] == resolved
            assert first["cwd"] == resolved
            assert first["listing"] == ["notes.txt", "src/app.py"]
            child_id = first["child_id"]
            assert isinstance(child_id, str)
            child_request_id = None
            if native_execution():
                request_id = first["child_request_id"]
                assert isinstance(request_id, str)
                child_request_id = MessageId(request_id)
            child = await _settled(
                host,
                child_id,
                "the child in the folder workspace",
                input_message_id=child_request_id,
            )
            assert child["workspace"] == resolved
            assert child["cwd"] == resolved
            assert not str(child["agentdir"]).startswith(resolved)
            directory = host_server_state(host.app).services.runtime.state.contexts
            child_entry = directory.entry(ContextId(child_id))
            assert child_entry.intent.parent_context_id == ContextId(first_id)
            if native_execution():
                assert child_request_id is not None
                child_state = await host.read(
                    read_test_context_state, ContextId(child_id)
                )
                (child_inference_id,) = {
                    code.inference_id for code in child_state.code_runs.records
                }
                assert child_inference_id is not None
                child_inference = child_state.code_runs.inference_admission(
                    child_inference_id
                )
                assert child_inference is not None
                assert child_inference.origin.input_message_id == child_request_id
                incoming = conversation_input(child_state, child_request_id)
                assert incoming is not None
                assert incoming.source_context_id == ContextId(child_id)
                assert incoming.source_message_id == child_request_id
                parent_channel = parent_context_channel_id(
                    ContextId(child_id), ContextId(first_id)
                )
                assert incoming.channel_id == parent_channel
                activation = child_state.communication.posted_message(child_request_id)
                assert activation.sender_endpoint_id == context_endpoint_id(
                    ContextId(first_id)
                )
                assert activation.channel_id == parent_channel
                assert tuple(
                    message.message_id
                    for message in child_state.communication.all_messages()
                    if message.channel_id == parent_channel
                ) == (child_request_id,)
                assert child_state.work.items == ()
                (opening,) = (
                    admission
                    for admission in child_state.code_runs.admissions
                    if admission.origin.operation_id != child_inference_id
                )
                assert opening.lifecycle is not None
                assert opening.lifecycle.phase is InferencePhase.SUCCEEDED
                assert (
                    child_state.code_runs.records_of(
                        inference_public_id(opening.origin)
                    )
                    == ()
                )
            assert (folder / "notes.txt").read_text() == "first line\nsecond line\n"
            assert (folder / ".perdura" / "memory" / "shared.md").is_file()
            assert {path.name for path in folder.iterdir()} == {
                "notes.txt",
                "src",
                ".perdura",
            }
            assert {path.name for path in (folder / ".perdura").iterdir()} == {"memory"}

            second_id = await _create(host, "folder-second", folder)
            second = await _settled(host, second_id, "the second folder workspace")
            assert second["memory"] == "folder-marker"

            detail = await host.http.get(f"/ui-api/v1/contexts/{first_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["workspace_folder"] == {
                "path": resolved,
                "git_repository": False,
            }

            kept = _snapshot(folder)
            if native_execution():
                # The continuing workspace stays open after its execution.
                # Explicitly archive it before deleting its retained state.
                lifecycle = await host.http.get(
                    f"/ui-api/v1/workspaces/{first_id}/lifecycle"
                )
                assert lifecycle.status_code == 200, lifecycle.text
                assert lifecycle.json()["lifecycle"] == ContextLifecycle.OPEN.value
                archived = await host.http.post(
                    f"/ui-api/v1/workspaces/{first_id}:archive",
                    params={"wait_for_archived": "true"},
                    json={"expected_revision": lifecycle.json()["revision"]},
                    headers=headers("archive-folder", f"archive:{first_id}"),
                )
                assert archived.status_code == 200, archived.text
            # The legacy returned goal is reclaimed; the native path above
            # explicitly requested archival.
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=first_id,
                predicate=lambda current: current.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="Perdura reclaimed the first folder workspace",
            )
            deleted = await host.http.post(
                f"/api/v1/workspaces/{first_id}:delete",
                headers=headers("delete-folder", f"delete:{first_id}"),
                json={},
            )
            assert deleted.status_code == 200, deleted.text
            assert not context_store_root(store_root, ContextId(first_id)).exists()
            assert _snapshot(folder) == kept


@pytest.mark.anyio
async def test_creation_refuses_a_guarded_folder_and_provisions_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    link = tmp_path / "into-instance"
    async with scripted_inference(store_root, monkeypatch, ()):
        async with open_lane_host(store_root) as host:
            await permitted_personal_context(host)
            link.symlink_to(store_root)
            before = host_server_state(host.app).services.runtime.state.contexts
            for key, path, reason in (
                ("instance", store_root, "instance"),
                ("link", link, "instance"),
                ("missing", tmp_path / "absent", "missing"),
                ("root", Path("/"), "system"),
            ):
                refused = await host.http.post(
                    "/ui-api/v1/contexts",
                    json={"name": key, "folder": str(path)},
                    headers=headers(key, key),
                )
                assert refused.status_code == 400, refused.text
                assert refused.json()["detail"]["detail"] == {"reason": reason}
            after = host_server_state(host.app).services.runtime.state.contexts
            assert after == before


def _public_creation(key: str, folder: Path | None) -> dict[str, object]:
    spec: dict[str, object] = {"model_id": "fake-model", "mcp_servers": []}
    if folder is not None:
        spec["folder"] = str(folder)
    return {"instructions": f"Work on {key}.", "spec": spec}


@pytest.mark.anyio
async def test_a_started_context_works_in_its_prepared_folder_from_its_first_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    folder = tmp_path / "prepared"
    folder.mkdir()
    (folder / "input.txt").write_text("prepared before the start\n")
    observe = (
        "import json, os\n"
        'inputs = sorted(p.name for p in me.workspace.iterdir() if p.name != ".perdura")\n'
        'report = {"workspace": str(me.workspace), "cwd": os.getcwd(), "inputs": inputs}\n'
        'if "input.txt" in inputs:\n'
        '    report["input"] = (me.workspace / "input.txt").read_text()\n'
        f'(me.agentdir / "{_REPORT}").write_text(json.dumps(report))'
    )
    turns = (
        execute_python_turn("Look at the prepared folder.", observe),
        execute_python_turn("Finish.", return_expression('"done"')),
        execute_python_turn("Look at the own workspace.", observe),
        execute_python_turn("Finish.", return_expression('"done"')),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            await permitted_personal_context(host)
            body = _public_creation("prepared", folder)
            created = await host.http.post(
                "/api/v1/contexts", json=body, headers=headers("start", "start")
            )
            assert created.status_code == 200, created.text
            context_id = created.json()["context_id"]
            report = await _settled(host, context_id, "the started folder Context")
            resolved = str(folder.resolve())
            assert report == {
                "workspace": resolved,
                "cwd": resolved,
                "inputs": ["input.txt"],
                "input": "prepared before the start\n",
            }

            replayed = await host.http.post(
                "/api/v1/contexts", json=body, headers=headers("replay", "start")
            )
            assert replayed.status_code == 200, replayed.text
            assert replayed.json()["context_id"] == context_id
            other = tmp_path / "other"
            other.mkdir()
            conflicting = await host.http.post(
                "/api/v1/contexts",
                json=_public_creation("prepared", other),
                headers=headers("conflict", "start"),
            )
            assert conflicting.status_code == 409, conflicting.text

            own = await host.http.post(
                "/api/v1/contexts",
                json=_public_creation("own", None),
                headers=headers("own", "own"),
            )
            assert own.status_code == 200, own.text
            own_report = await _settled(
                host, own.json()["context_id"], "the started Context without a folder"
            )
            assert own_report["workspace"] != resolved
            assert own_report["cwd"] == own_report["workspace"]


@pytest.mark.anyio
async def test_a_start_naming_a_refused_folder_fails_and_provisions_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, ()):
        async with open_lane_host(store_root) as host:
            await permitted_personal_context(host)
            before = host_server_state(host.app).services.runtime.state.contexts
            for key, path, reason in (
                ("missing", tmp_path / "absent", "missing"),
                ("tmp", Path("/tmp"), "system"),
                ("instance", store_root, "instance"),
            ):
                refused = await host.http.post(
                    "/api/v1/contexts",
                    json=_public_creation(key, path),
                    headers=headers(key, key),
                )
                assert refused.status_code == 400, refused.text
                assert refused.json()["detail"]["detail"] == {"reason": reason}
            after = host_server_state(host.app).services.runtime.state.contexts
            assert after == before
