"""Manual work creation provisions a Context and starts when it has instructions.

One Host serves the named creation, every automatic title and invalid body,
and the personal Context's instructions edit; each case keeps its own idempotency key.
The retry across a recovery keeps a Host of its own, because it restarts it.
"""

from pathlib import Path

import httpx
import pytest
from helpers.conversation_runs import permitted_personal_context, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.context import ContextLifecycle
from perdura.abi.json import JsonObject
from perdura.app.context_creation import WORKSPACE_AGENT_ROLE
from perdura.infra.persistence.context.layout import context_shared_root
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_SHARED_HOST = "dashboard-context-creation"
_OPENING_TURN = execute_python_turn("Completing the opening Run.", "return")
# Named, three automatic titles, and the whitespace-instructions create each admit one
# opening run. Spare turns cover a later wake that still consumes a Step.
_OPENING_TURNS = (_OPENING_TURN,) * 8

_AUTOMATIC_TITLES = (
    (" \n 核对\u2003原始\t证据  ", "核对 原始 证据"),
    ("研" * 80, "研" * 80),
    ("🧭" * 81, "🧭" * 79 + "…"),
)

_INVALID_BODIES: tuple[dict[str, str | None], ...] = (
    {},
    {"instructions": " \n "},
    {"name": "  ", "instructions": "Valid instructions"},
    {"name": None, "instructions": "Valid instructions"},
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only scenario-owned Context identifiers and temporary paths are inserted into the fixed workspace-list, authority and file-refusal program.",
)
@pytest.mark.parametrize("native", [False, True], ids=["step", "native"])
async def test_manual_workspace_control_is_explicit_revocable_and_not_file_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1" if native else "0")
    turn = code_tool_turn if native else execute_python_turn
    work_refs = "" if native else "refs=[me.context], "
    conclusion = "" if native else "return"
    root = tmp_path / "manual-control"
    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            body = {"name": "Manual workspace"}
            headers = {"Idempotency-Key": "manual-control"}
            created = await host.http.post(
                "/ui-api/v1/contexts", json=body, headers=headers
            )
            assert created.status_code == 200, created.text
            owner = created.json()["context_id"]
            initial_grants = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/resource-grants"
            )
            assert initial_grants.status_code == 200, initial_grants.text
            assert len(initial_grants.json()["resource_grants"]) == 1
            secret = context_shared_root(root, ContextId(owner)) / "private.txt"
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("private workspace bytes", encoding="utf-8")
            inference.enqueue_response(
                turn(
                    "Inspect manual work without acquiring its private files.",
                    f"""listed = await workspace.list()
child = next(item for item in listed if item.context_id == {owner!r})
assert (await child.state())["lifecycle"] == "open"
report = await work.create("File boundary", {work_refs}done_when="Check isolation")
await report.start()
try:
    await report.complete(title="Private bytes", files=[{str(secret)!r}])
except OperationFailed as error:
    assert error.error.code == "file_source_unpublished", error
else:
    raise RuntimeError("Control granted private file access")
await report.cancel()
await child.send("Continue this manual" + " workspace")
{conclusion}""",
                )
            )
            if native:
                inference.enqueue_response("Manual workspace inspected.")
                inference.answer_when(
                    "Continue this manual workspace", "Ready for another request."
                )
            else:
                # Keep the workspace open while the operator edits its grants.
                inference.enqueue_response(
                    execute_python_turn("Hold the requested work.", "await suspend()")
                )
            await post_directed_message(
                host, personal_id, "Inspect the manually created workspace"
            )
            state = host_server_state(host.app)
            opening_step = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                if native
                else bool(snapshot.steps) and snapshot.steps[0].terminal is not None,
                what="Personal's manual workspace traversal",
            )
            if native:
                (opened,) = opening_step.code_runs.settled
                assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
            else:
                assert opening_step.steps[0].terminal is not None
                assert opening_step.steps[0].terminal.kind.value == "completed", (
                    opening_step.steps[0].model_dump_json()
                )
            personal = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase.value in {"succeeded", "failed"},
                what="Personal to control manually created work",
            )
            assert personal.runs[-1].error is None
            child = await wait_for_context_state(
                state,
                context_id=owner,
                predicate=lambda snapshot: any(
                    note.text == "Ready for another request."
                    for note in snapshot.code_runs.notes
                )
                and snapshot.runs[-1].phase.value == "succeeded"
                if native
                else bool(snapshot.runs)
                and snapshot.runs[-1].phase.value in {"waiting", "failed"},
                what="manual workspace to receive Personal's message",
            )
            assert child.runs[-1].error is None
            path = f"/ui-api/v1/contexts/{owner}/resource-grants"
            before = await host.http.get(path)
            assert before.status_code == 200, before.text
            grants = before.json()["resource_grants"]
            assert grants == [
                {
                    "resource": "context",
                    "audience": "context",
                    "grantee_context_id": personal_id,
                    "export_id": None,
                    "access": "read_write",
                    "extent": "node",
                }
            ]
            revoked = await host.http.patch(
                path,
                json={
                    "expected_revision": before.json()["revision"],
                    "resource_grants": [],
                },
                headers={"Idempotency-Key": "revoke-manual-control"},
            )
            assert revoked.status_code == 200, revoked.text
            retry = await host.http.post(
                "/ui-api/v1/contexts", json=body, headers=headers
            )
            assert retry.status_code == 200, retry.text
            retained = await host.http.get(path)
            assert retained.json()["resource_grants"] == []
            native_refusals = (
                """try:
    await child.delegate("This delegation must be refused")
except OperationFailed:
    pass
else:
    raise RuntimeError("Revoked control retained delegation")
try:
    await child.reopen()
except OperationFailed:
    pass
else:
    raise RuntimeError("Revoked control retained reopening")
try:
    await child.close()
except OperationFailed:
    pass
else:
    raise RuntimeError("Revoked control retained closing")
"""
                if native
                else ""
            )
            inference.enqueue_response(
                turn(
                    "Respect revoked control.",
                    f"""again = await work.create("File boundary after revoke", {work_refs}done_when="Check isolation")
await again.start()
try:
    await again.complete(title="Private bytes", files=[{str(secret)!r}])
except OperationFailed as error:
    assert error.error.code == "file_source_unpublished", error
else:
    raise RuntimeError("Revoked control granted private file access")
await again.cancel()
try:
    await child.send("This must be refused")
except OperationFailed:
    pass
else:
    raise RuntimeError("Revoked control was retained")
{native_refusals}{conclusion}""",
                )
            )
            if native:
                inference.enqueue_response("Revoked control respected.")
            previous_runs = len(personal.runs)
            await post_directed_message(host, personal_id, "Check revoked control")
            revoked_personal = await wait_for_context_state(
                state,
                context_id=personal_id,
                predicate=lambda snapshot: len(snapshot.runs) > previous_runs
                and snapshot.runs[-1].phase.value in {"succeeded", "failed"},
                what="Personal to observe control revocation",
            )
            assert revoked_personal.runs[-1].error is None
            if native:
                rejected = revoked_personal.code_runs.settled[-1]
                assert rejected.outcome is CodeRunOutcome.SUCCEEDED, rejected.traceback
                after = await state.services.runtime.snapshot(ContextId(owner))
                assert after.record.lifecycle is ContextLifecycle.OPEN
                assert after.communication.messages == child.communication.messages
                assert after.work.items == child.work.items
        async with open_lane_host(root) as host:
            recovered = await host.http.get(path)
            assert recovered.status_code == 200, recovered.text
            assert recovered.json()["resource_grants"] == []
            retried_after_restart = await host.http.post(
                "/ui-api/v1/contexts", json=body, headers=headers
            )
            assert retried_after_restart.status_code == 200, retried_after_restart.text
            retained_after_restart = await host.http.get(path)
            assert retained_after_restart.json()["resource_grants"] == []
            restored = await host.http.patch(
                path,
                json={
                    "expected_revision": retained_after_restart.json()["revision"],
                    "resource_grants": grants,
                },
                headers={"Idempotency-Key": "operator-grants-control"},
            )
            assert restored.status_code == 200, restored.text
            assert restored.json()["resource_grants"] == grants


def _response(response: httpx.Response) -> JsonObject:
    return {
        "status": response.status_code,
        "text": response.text,
        "json": response.json() if response.content else None,
    }


async def _wait_for_opening_run(host: LaneHost, context_id: str) -> None:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: bool(snapshot.runs),
        what="the opening wake to admit a run",
    )


async def _named_context(host: LaneHost) -> JsonObject:
    personal = (await host.http.get("/ui-api/v1/personal-context")).json()
    headers = {"Idempotency-Key": "manual-work"}
    body = {"name": "  Review the observations  ", "instructions": "Compare evidence"}
    created = await host.http.post("/ui-api/v1/contexts", json=body, headers=headers)
    assert created.status_code == 200, created.text
    owner = created.json()["context_id"]
    await _wait_for_opening_run(host, owner)
    runs = await host.http.get(f"/ui-api/v1/contexts/{owner}/inferences")
    retried = await host.http.post("/ui-api/v1/contexts", json=body, headers=headers)
    conflict = await host.http.post(
        "/ui-api/v1/contexts", json={"name": "Another work"}, headers=headers
    )
    blank = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "  "},
        headers={"Idempotency-Key": "blank-work"},
    )
    without_instructions = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "Read later"},
        headers={"Idempotency-Key": "no-instructions-work"},
    )
    assert without_instructions.status_code == 200, without_instructions.text
    without_instructions_runs = await host.http.get(
        f"/ui-api/v1/contexts/{without_instructions.json()['context_id']}/inferences"
    )
    return {
        "personal_context_id": personal["context_id"],
        "created": _response(created),
        "runs": _response(runs),
        "retried": _response(retried),
        "conflict": _response(conflict),
        "blank": _response(blank),
        "without_instructions": _response(without_instructions),
        "without_instructions_runs": _response(without_instructions_runs),
    }


async def _automatic_title(host: LaneHost, index: int, instructions: str) -> JsonObject:
    response = await host.http.post(
        "/ui-api/v1/contexts",
        json={"instructions": instructions},
        headers={"Idempotency-Key": f"automatic-work-{index}"},
    )
    assert response.status_code == 200, response.text
    owner = response.json()["context_id"]
    await _wait_for_opening_run(host, owner)
    runs = await host.http.get(f"/ui-api/v1/contexts/{owner}/inferences")
    return {"created": _response(response), "runs": _response(runs)}


async def _invalid_body(
    host: LaneHost, index: int, body: dict[str, str | None]
) -> JsonObject:
    response = await host.http.post(
        "/ui-api/v1/contexts",
        json=body,
        headers={"Idempotency-Key": f"invalid-work-{index}"},
    )
    return _response(response)


async def _personal_instructions_edit(host: LaneHost) -> JsonObject:
    personal = await host.http.get("/ui-api/v1/personal-context")
    assert personal.status_code == 200, personal.text
    path = f"/ui-api/v1/contexts/{personal.json()['context_id']}"
    original = await host.http.get(path)
    assert original.status_code == 200, original.text
    scheduling = await host.http.get(f"{path}/state")
    assert scheduling.status_code == 200, scheduling.text
    paused = await host.http.post(
        f"{path}:pause",
        json={"expected_revision": scheduling.json()["control_revision"]},
        headers={"Idempotency-Key": "pause-before-instructions"},
    )
    assert paused.status_code == 200, paused.text
    changed = await host.http.patch(
        path,
        json={
            "expected_revision": original.json()["revision"],
            "instructions": "First explicit user instructions",
        },
        headers={"Idempotency-Key": "unknown-instructions"},
    )
    current = await host.http.get(path)
    return {
        "original": _response(original),
        "changed": _response(changed),
        "current": _response(current),
    }


async def _whitespace_instructions(host: LaneHost) -> JsonObject:
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "Instruction controls", "instructions": " plan "},
        headers={"Idempotency-Key": "valid-instructions"},
    )
    assert created.status_code == 200, created.text
    before = created.json()
    path = f"/ui-api/v1/contexts/{before['context_id']}"
    invalid_create = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": "Invalid instructions", "instructions": "   "},
        headers={"Idempotency-Key": "invalid-instructions"},
    )
    invalid_patch = await host.http.patch(
        path,
        json={
            "expected_revision": before["revision"],
            "title": before["title"],
            "instructions": "\t",
        },
        headers={"Idempotency-Key": "invalid-instructions-patch"},
    )
    current = await host.http.get(path)
    return {
        "before": _response(created),
        "create": _response(invalid_create),
        "patch": _response(invalid_patch),
        "current": _response(current),
    }


async def _shared_host(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(store_root, monkeypatch, _OPENING_TURNS) as inference:
        async with open_lane_host(store_root) as host:
            observation: JsonObject = {
                "instructions_edit": await _personal_instructions_edit(host),
                "whitespace": await _whitespace_instructions(host),
                "named": await _named_context(host),
                "automatic": [
                    await _automatic_title(host, index, instructions)
                    for index, (instructions, _title) in enumerate(_AUTOMATIC_TITLES)
                ],
                "invalid": [
                    await _invalid_body(host, index, body)
                    for index, body in enumerate(_INVALID_BODIES)
                ],
            }
            observation["inference_requests"] = inference.request_count
    return observation


async def _observation(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        _SHARED_HOST,
        lambda attempt_root: _shared_host(attempt_root, monkeypatch),
    )


def _read(observation: JsonObject, name: str) -> dict[str, dict[str, object]]:
    facet = observation[name]
    assert isinstance(facet, dict), name
    return {key: dict(value) for key, value in facet.items() if isinstance(value, dict)}


def _json(read: dict[str, object]) -> dict[str, object]:
    body = read["json"]
    assert isinstance(body, dict), read["text"]
    return {str(key): value for key, value in body.items()}


@pytest.mark.xdist_group(_SHARED_HOST)
async def test_dashboard_creates_named_context_and_starts_when_it_has_instructions(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    named = _read(observation, "named")

    context = _json(named["created"])
    assert context["title"] == "Review the observations"
    assert context["title_source"] == "manual"
    assert context["instructions"] == "Compare evidence"
    assert context["parent_context_id"] == observation["named"]["personal_context_id"]
    assert context["responsible"]["role"] == WORKSPACE_AGENT_ROLE
    assert context["responsible"]["driver"]["description"] == ""
    assert named["runs"]["status"] == 200, named["runs"]["text"]
    assert len(_json(named["runs"])["items"]) >= 1
    assert named["retried"]["status"] == 200, named["retried"]["text"]
    assert _json(named["retried"])["context_id"] == context["context_id"]
    assert named["conflict"]["status"] == 409, named["conflict"]["text"]
    assert named["blank"]["status"] == 400, named["blank"]["text"]
    assert named["without_instructions"]["status"] == 200, named[
        "without_instructions"
    ]["text"]
    assert _json(named["without_instructions"])["instructions"] == ""
    assert named["without_instructions_runs"]["status"] == 200, named[
        "without_instructions_runs"
    ]["text"]
    assert _json(named["without_instructions_runs"])["items"] == []


@pytest.mark.xdist_group(_SHARED_HOST)
@pytest.mark.parametrize(
    ("index", "instructions", "expected_title"),
    [(index, *case) for index, case in enumerate(_AUTOMATIC_TITLES)],
)
async def test_an_unnamed_context_shows_its_clipped_instructions_and_starts(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    index: int,
    instructions: str,
    expected_title: str,
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    automatic = observation["automatic"]
    assert isinstance(automatic, list)
    case = automatic[index]
    assert isinstance(case, dict)
    created, runs = case["created"], case["runs"]
    assert isinstance(created, dict)
    assert isinstance(runs, dict)

    context = _json(dict(created))
    assert context["title"] == expected_title
    assert context["title_source"] == "unknown"
    assert context["instructions"] == instructions
    assert runs["status"] == 200, runs["text"]
    assert len(_json(dict(runs))["items"]) >= 1


async def test_dashboard_create_retry_preserves_instructions_and_manual_title_after_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "automatic-context-retry"
    body = {"instructions": "  Compare\noriginal evidence  "}
    headers = {"Idempotency-Key": "automatic-work-retry"}
    async with scripted_inference(store_root, monkeypatch, (_OPENING_TURN,)):
        async with open_lane_host(store_root) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts", json=body, headers=headers
            )
            assert created.status_code == 200, created.text
            context = created.json()
            path = f"/ui-api/v1/contexts/{context['context_id']}"
            await _wait_for_opening_run(host, context["context_id"])
            started = await host.http.get(f"{path}/inferences")
            assert started.status_code == 200, started.text
            assert len(started.json()["items"]) >= 1
            retried = await host.http.post(
                "/ui-api/v1/contexts", json=body, headers=headers
            )
            assert retried.status_code == 200, retried.text
            for field in ("context_id", "title", "title_source", "instructions"):
                assert retried.json()[field] == context[field]
            scheduling = await host.http.get(f"{path}/state")
            assert scheduling.status_code == 200, scheduling.text
            paused = await host.http.post(
                f"{path}:pause",
                json={"expected_revision": scheduling.json()["control_revision"]},
                headers={"Idempotency-Key": "pause-before-instructions"},
            )
            assert paused.status_code == 200, paused.text
            current = await host.http.get(path)
            assert current.status_code == 200, current.text
            changed_instructions = await host.http.patch(
                path,
                json={
                    "expected_revision": current.json()["revision"],
                    "instructions": "Later explicit instructions",
                },
                headers={"Idempotency-Key": "later-instructions"},
            )
            assert changed_instructions.status_code == 200, changed_instructions.text
            assert (
                changed_instructions.json()["instructions"]
                == "Later explicit instructions"
            )
            current_instructions = await host.http.get(path)
            assert current_instructions.status_code == 200, current_instructions.text
            assert (
                current_instructions.json()["instructions"]
                == "Later explicit instructions"
            )
            renamed = await host.http.patch(
                path,
                json={
                    "expected_revision": changed_instructions.json()["revision"],
                    "title": "User chosen title",
                },
                headers={"Idempotency-Key": "manual-title"},
            )
            assert renamed.status_code == 200, renamed.text
            assert renamed.json()["title_source"] == "manual"
            stale = await host.http.patch(
                path,
                json={
                    "expected_revision": context["revision"],
                    "title": "An obsolete title",
                },
                headers={"Idempotency-Key": "stale-instructions"},
            )
            assert stale.status_code == 409, stale.text
            replay = await host.http.post(
                "/ui-api/v1/contexts", json=body, headers=headers
            )
            assert replay.status_code == 200, replay.text
            current = replay.json()
            assert current["context_id"] == context["context_id"]
            assert current["title"] == "User chosen title"
            assert current["title_source"] == "manual"
            assert current["instructions"] == "Later explicit instructions"
            conflict = await host.http.post(
                "/ui-api/v1/contexts",
                json={"instructions": "Different input"},
                headers=headers,
            )
            assert conflict.status_code == 409, conflict.text
        async with open_lane_host(store_root) as recovered:
            replay = await recovered.http.post(
                "/ui-api/v1/contexts", json=body, headers=headers
            )
            assert replay.status_code == 200, replay.text
            assert replay.json()["title"] == "User chosen title"
            assert replay.json()["title_source"] == "manual"
            assert replay.json()["instructions"] == "Later explicit instructions"
            assert replay.json()["context_id"] == context["context_id"]


@pytest.mark.xdist_group(_SHARED_HOST)
@pytest.mark.parametrize("index", range(len(_INVALID_BODIES)))
async def test_dashboard_create_requires_a_name_or_explicit_nonblank_instructions(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, index: int
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    invalid = observation["invalid"]
    assert isinstance(invalid, list)
    response = invalid[index]
    assert isinstance(response, dict)

    assert response["status"] == 400, (_INVALID_BODIES[index], response["text"])


@pytest.mark.xdist_group(_SHARED_HOST)
async def test_dashboard_revises_the_personal_instructions_without_changing_the_title(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    edit = _read(observation, "instructions_edit")

    original = _json(edit["original"])
    assert original["title_source"] == "unknown"
    assert edit["changed"]["status"] == 200, edit["changed"]["text"]
    changed = _json(edit["changed"])
    assert changed["instructions"] == "First explicit user instructions"
    assert changed["title"] == original["title"]
    assert changed["revision"] == original["revision"] + 1
    assert edit["current"]["status"] == 200, edit["current"]["text"]
    current = _json(edit["current"])
    assert current["instructions"] == changed["instructions"]
    assert current["title"] == original["title"]
    assert current["revision"] == changed["revision"]


@pytest.mark.xdist_group(_SHARED_HOST)
async def test_whitespace_instructions_are_refused_without_changing_contexts(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = await _observation(module_temp_root, monkeypatch)
    reads = _read(observation, "whitespace")
    for name in ("create", "patch"):
        refused = reads[name]
        assert refused["status"] == 400, refused["text"]
        detail = _json(refused)["detail"]
        assert isinstance(detail, dict)
        assert detail["code"] == "validation"
        assert detail["detail"]["issues"] == [
            {"location": ["body", "instructions"], "category": "value_error"}
        ]
    before = _json(reads["before"])
    current = _json(reads["current"])
    assert current["instructions"] == " plan "
    assert current["revision"] == before["revision"]
