"""Native activity reads traverse the real Host and its owning Context log.

Two Hosts serve the reads that need no Instance of their own. One holds the
global query and the personal Context's opening fact, and one restart of it
proves both pages are frozen; the other holds the two executed Contexts. The
submission versions keep their own Host, because their fixture-author mode
exports that Instance whole.
"""

import json
import os
import shutil
import traceback
from collections.abc import Awaitable, Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.subprocess_environment import host_subprocess_environment
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.context import ContextLifecycle
from perdura.abi.json import JsonObject
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    McpServerPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
    DashboardContextPermissionsView,
)
from perdura.infra.runtime.context_activity_reads import LocalContextActivityReads
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_READ_HOST = "context-activity-read-host"
_RUN_HOST = "context-activity-run-host"


async def _attempt(facet: Callable[[], Awaitable[JsonObject]]) -> JsonObject:
    """Run one facet of a shared Host, keeping its failure for its own test.

    The facets of one Host are independent reads, so one that fails leaves the
    others' verdicts standing; its test reports its own traceback.
    """
    try:
        return {"failure": None, "value": await facet()}
    except AssertionError:
        return {"failure": traceback.format_exc(), "value": None}


async def _after_restart(
    live: JsonObject, facet: Callable[[JsonObject], Awaitable[None]]
) -> JsonObject:
    """Run a facet's read after the restart, once its live part passed."""
    value = live["value"]
    if not isinstance(value, dict):
        return live

    async def checked() -> JsonObject:
        await facet(value)
        return value

    return await _attempt(checked)


def _facet_value(observation: JsonObject, facet: str) -> JsonObject:
    outcome = observation[facet]
    assert isinstance(outcome, dict), facet
    failure = outcome["failure"]
    if failure is not None:
        pytest.fail(f"facet {facet!r} of the shared Host failed:\n{failure}")
    value = outcome["value"]
    assert isinstance(value, dict), facet
    return value


async def _global_activity(
    host: LaneHost, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    instance_before = await host.http.get(
        "/ui-api/v1/instance/history/messages", params={"limit": 200}
    )
    assert instance_before.status_code == 200, instance_before.text
    empty = await host.http.post("/ui-api/v1/activity/query", json={})
    assert empty.status_code == 200, empty.text
    assert {source["context_id"] for source in empty.json()["sources"]} == {
        (await host.http.get("/ui-api/v1/personal-context")).json()["context_id"]
    }
    assert empty.json()["items"] == []
    instance_after = await host.http.get(
        "/ui-api/v1/instance/history/messages", params={"limit": 200}
    )
    assert instance_after.status_code == 200, instance_after.text
    assert instance_after.json() == instance_before.json()
    personal = await host.http.get("/ui-api/v1/personal-context")
    assert personal.status_code == 200, personal.text
    owners = []
    for identity in ("first", "second"):
        created = await host.http.post(
            "/ui-api/v1/contexts",
            headers=headers(f"global-{identity}", f"global-{identity}"),
            json={"name": identity},
        )
        assert created.status_code == 200, created.text
        owners.append(created.json()["context_id"])
    history_paths = [
        "/ui-api/v1/instance/history/messages",
        *(f"/ui-api/v1/contexts/{owner}/history/messages" for owner in owners),
    ]
    before_queries = []
    for history_path in history_paths:
        history = await host.http.get(history_path, params={"limit": 200})
        assert history.status_code == 200, history.text
        assert history.json()["next_after_position"] is None
        before_queries.append(history.json())
    response = await host.http.post(
        "/ui-api/v1/activity/query", json={"filter": "work", "limit": 1}
    )
    assert response.status_code == 200, response.text
    for history_path, before_query in zip(history_paths, before_queries, strict=True):
        history = await host.http.get(history_path, params={"limit": 200})
        assert history.status_code == 200, history.text
        assert history.json() == before_query
    first = response.json()
    assert {source["context_id"] for source in first["sources"]} == {
        *owners,
        personal.json()["context_id"],
    }
    assert first["ordering"] == "recorded_time_desc"
    assert len(first["items"]) == 1
    continuation = first["next_cursor"]
    assert continuation is not None
    future_cursor = {
        **continuation,
        "sources": [
            {**source, "high_water": source["high_water"] + 100}
            for source in continuation["sources"]
        ],
    }
    future = await host.http.post(
        "/ui-api/v1/activity/query",
        json={"filter": "work", "cursor": future_cursor},
    )
    assert future.status_code == 400, future.text
    read = LocalContextActivityReads.read

    async def unavailable_read(reader, call, context_id, question):
        if str(context_id) == owners[0]:
            raise ContextRuntimeUnavailableError(context_id)
        return await read(reader, call, context_id, question)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(LocalContextActivityReads, "read", unavailable_read)
        partial = await host.http.post(
            "/ui-api/v1/activity/query",
            json={"filter": "work", "cursor": continuation},
        )
    # One Context that cannot open is named; the page keeps what the others hold.
    assert partial.status_code == 200, partial.text
    page = partial.json()
    assert [item["context_id"] for item in page["unavailable"]] == [owners[0]]
    assert page["sources"] == first["sources"]
    assert {row["context_id"] for row in first["items"] + page["items"]} == {
        *(row["context_id"] for row in first["items"]),
        owners[1],
    }
    created = await host.http.post(
        "/ui-api/v1/contexts",
        headers=headers("global-later", "global-later"),
        json={"name": "later"},
    )
    assert created.status_code == 200, created.text
    later_owner = created.json()["context_id"]
    mismatched = await host.http.post(
        "/ui-api/v1/activity/query",
        json={"filter": "code_runs", "cursor": continuation},
    )
    assert mismatched.status_code == 400, mismatched.text
    earlier = await host.http.post(
        "/ui-api/v1/activity/query",
        json={"filter": "work", "limit": 1, "cursor": continuation},
    )
    assert earlier.status_code == 200, earlier.text
    frozen_earlier = earlier.json()
    assert frozen_earlier["sources"] == first["sources"]
    assert frozen_earlier["next_cursor"] is None
    rows = first["items"] + frozen_earlier["items"]
    assert {row["context_id"] for row in rows} == set(owners)
    assert [row["kind"] for row in rows] == ["creation", "creation"]
    assert [
        (row["recorded_at"], row["context_id"], row["source_seq"]) for row in rows
    ] == sorted(
        (row["recorded_at"], row["context_id"], row["source_seq"]) for row in rows
    )[::-1]
    fresh = await host.http.post("/ui-api/v1/activity/query", json={})
    assert fresh.status_code == 200, fresh.text
    assert {source["context_id"] for source in fresh.json()["sources"]} == {
        *owners,
        later_owner,
        personal.json()["context_id"],
    }
    scoped = await host.http.post(
        "/ui-api/v1/activity/query", json={"workspace_id": owners[0]}
    )
    assert scoped.status_code == 200, scoped.text
    assert {source["context_id"] for source in scoped.json()["sources"]} == {owners[0]}
    assert [(row["context_id"], row["kind"]) for row in scoped.json()["items"]] == [
        (owners[0], "creation")
    ]
    wrong_scope = await host.http.post(
        "/ui-api/v1/activity/query",
        json={"workspace_id": owners[0], "cursor": continuation},
    )
    assert wrong_scope.status_code == 400, wrong_scope.text
    return {"continuation": continuation, "frozen_earlier": frozen_earlier}


async def _global_activity_after_restart(restarted: LaneHost, live: JsonObject) -> None:
    earlier = await restarted.http.post(
        "/ui-api/v1/activity/query",
        json={"filter": "work", "limit": 1, "cursor": live["continuation"]},
    )
    assert earlier.status_code == 200, earlier.text
    assert earlier.json() == live["frozen_earlier"]


async def _opening_fact(host: LaneHost) -> JsonObject:
    personal = await host.http.get("/ui-api/v1/personal-context")
    assert personal.status_code == 200, personal.text
    context_id = personal.json()["context_id"]
    path = f"/ui-api/v1/contexts/{context_id}/activity"
    response = await host.http.get(path)
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["context_id"] == context_id
    assert first["creation_evidence"] == "available"
    assert [item["kind"] for item in first["items"]] == ["creation"]
    assert first["next_cursor"] is None
    results = await host.http.get(path, params={"filter": "results"})
    assert results.status_code == 200, results.text
    assert results.json()["items"] == []
    assert results.json()["creation_evidence"] == "not_applicable"
    for query in (
        {"cursor": "malformed"},
        {"filter": "invalid"},
        {"limit": "0"},
        {"limit": "1001"},
    ):
        invalid = await host.http.get(path, params=query)
        assert invalid.status_code == 400, invalid.text
        assert invalid.json()["detail"]["code"] == "validation"
    return {"path": path, "first": first}


async def _opening_fact_after_restart(restarted: LaneHost, live: JsonObject) -> None:
    path = live["path"]
    assert isinstance(path, str)
    response = await restarted.http.get(path)
    assert response.status_code == 200, response.text
    assert response.json() == live["first"]


async def _read_host(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    """The global query runs first, while no Context has any activity yet."""
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(store_root, monkeypatch, ()):
        async with open_lane_host(store_root) as host:
            global_live = await _attempt(lambda: _global_activity(host, monkeypatch))
            opening_live = await _attempt(lambda: _opening_fact(host))
        async with open_lane_host(store_root) as restarted:
            return {
                "global": await _after_restart(
                    global_live,
                    lambda live: _global_activity_after_restart(restarted, live),
                ),
                "opening": await _after_restart(
                    opening_live,
                    lambda live: _opening_fact_after_restart(restarted, live),
                ),
            }


async def _work_changes(host: LaneHost) -> JsonObject:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Review evidence",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("activity-work-changes"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_store_completion(
        host.store_root, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    completed = result.unwrap()
    assert completed.status is RunOutcomeStatus.RETURNED, completed
    if native_execution():
        # The native inference stopped but its continuing Agent remains open.
        assert completed.state.record.lifecycle is ContextLifecycle.OPEN
    else:
        # The old executor reclaims a returned workspace before the frozen read.
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=str(completed.context_id),
            predicate=lambda state: state.record.lifecycle is ContextLifecycle.CLOSED,
            what="Perdura reclaimed the returned workspace",
        )
    path = f"/ui-api/v1/contexts/{completed.context_id}/activity"
    response = await host.http.get(path, params={"filter": "all"})
    assert response.status_code == 200, response.text
    rows = response.json()["items"]
    changes = [row for row in rows if row["kind"] == "work_change"]
    assert [row["message_name"] for row in changes] == [
        "work.completed",
        "work.created",
    ]
    step = next(row for row in rows if row["kind"] == "code_run")
    # The Step that returned ended the Run: the job finished, and says so.
    returned = [row for row in rows if row["kind"] == "inference_returned"]
    assert [row["inference_id"] for row in returned] == [step["inference_id"]]
    identities = {identity for row in changes for identity in row["work_item_ids"]}
    assert len(identities) == 1
    for row in changes:
        assert row["execution"]["inference_id"] == step["inference_id"]
        assert row["execution"]["code_run_id"] == step["code_run_id"]
        assert row["detail"]["message_id"] == row["message_id"]
        assert {
            reference["work_item_id"]
            for reference in row["associations"]["plans"]["references"]
        } == identities
    identity = next(iter(identities))
    dynamics = await host.http.get(path, params={"filter": "work"})
    assert dynamics.status_code == 200, dynamics.text
    assert [row["kind"] for row in dynamics.json()["items"]] == [
        "inference_returned",
        "work_change",
        "work_change",
        "creation",
    ]
    plan = await host.http.get(path, params={"filter": "plan"})
    assert plan.status_code == 200, plan.text
    assert plan.json()["creation_evidence"] == "not_applicable"
    assert [row["message_id"] for row in plan.json()["items"]] == [
        row["message_id"] for row in changes
    ]
    scoped = await host.http.get(
        path, params={"filter": "work", "work_item_id": identity, "limit": 1}
    )
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["creation_evidence"] == "not_applicable"
    scoped_cursor = scoped.json()["next_cursor"]
    assert scoped_cursor is not None
    changed_scope = await host.http.get(
        path, params={"filter": "work", "cursor": scoped_cursor}
    )
    assert changed_scope.status_code == 400, changed_scope.text
    steps = await host.http.get(
        path, params={"filter": "code_runs", "work_item_id": identity}
    )
    assert steps.status_code == 200, steps.text
    assert [row["code_run_id"] for row in steps.json()["items"]] == [
        step["code_run_id"]
    ]
    unrelated = await host.http.get(
        path, params={"filter": "work", "work_item_id": "unrelated"}
    )
    assert unrelated.status_code == 200, unrelated.text
    assert unrelated.json()["items"] == []
    events = await host.http.get(
        path, params={"filter": "events", "event_id": "unrelated"}
    )
    assert events.status_code == 200, events.text
    assert events.json()["items"] == []
    mixed = await host.http.get(
        path, params={"work_item_id": identity, "event_id": "unrelated"}
    )
    assert mixed.status_code == 400, mixed.text
    frozen = response.json()
    return {"path": path, "frozen": frozen}


async def _work_changes_after_restart(restarted: LaneHost, live: JsonObject) -> None:
    path = live["path"]
    assert isinstance(path, str)
    response = await restarted.http.get(path, params={"filter": "all"})
    assert response.status_code == 200, response.text
    assert response.json() == live["frozen"]


async def _frozen_cursor(host: LaneHost) -> JsonObject:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Record one execution",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("activity-run"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_store_completion(
        host.store_root, SdkContextId(created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    completed = result.unwrap()
    assert completed.status is RunOutcomeStatus.RETURNED, completed
    if native_execution():
        # The native inference stopped but its continuing Agent remains open.
        assert completed.state.record.lifecycle is ContextLifecycle.OPEN
    else:
        # The old executor reclaims a returned workspace before the frozen read.
        await wait_for_context_state(
            host_server_state(host.app),
            context_id=str(completed.context_id),
            predicate=lambda state: state.record.lifecycle is ContextLifecycle.CLOSED,
            what="Perdura reclaimed the returned workspace",
        )
    path = f"/ui-api/v1/contexts/{completed.context_id}/activity"
    first_response = await host.http.get(path, params={"filter": "all", "limit": 2})
    assert first_response.status_code == 200, first_response.text
    first = first_response.json()
    assert [item["kind"] for item in first["items"]] == [
        "inference_returned",
        "code_run",
    ]
    continuation = first["next_cursor"]
    assert continuation is not None
    personal = await host.http.get("/ui-api/v1/personal-context")
    assert personal.status_code == 200, personal.text
    foreign = await host.http.get(
        f"/ui-api/v1/contexts/{personal.json()['context_id']}/activity",
        params={"filter": "all", "cursor": continuation},
    )
    filtered = await host.http.get(
        path, params={"cursor": continuation, "filter": "results"}
    )
    for refused in (foreign, filtered):
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"]["code"] == "validation"
    detail = await host.http.get(f"/ui-api/v1/contexts/{completed.context_id}")
    assert detail.status_code == 200, detail.text
    renamed = await host.http.patch(
        f"/ui-api/v1/contexts/{completed.context_id}",
        json={
            "expected_revision": detail.json()["revision"],
            "title": "Later title",
        },
        headers=headers("activity-later-title", "activity-later-title"),
    )
    assert renamed.status_code == 200, renamed.text
    tail = await host.http.get(
        path, params={"filter": "all", "cursor": continuation, "limit": 1}
    )
    assert tail.status_code == 200, tail.text
    assert tail.json()["source_high_water"] == first["source_high_water"]
    assert [item["kind"] for item in tail.json()["items"]] == ["creation"]
    assert tail.json()["next_cursor"] is None
    newest = await host.http.get(path, params={"filter": "all"})
    assert newest.status_code == 200, newest.text
    assert newest.json()["source_high_water"] > first["source_high_water"]
    assert [item["kind"] for item in newest.json()["items"]] == [
        "inference_returned",
        "code_run",
        "creation",
    ]
    return {"path": path}


async def _time_window(host: LaneHost, live: JsonObject) -> JsonObject:
    path = live["path"]
    assert isinstance(path, str)
    whole = await host.http.get(path, params={"filter": "all"})
    assert whole.status_code == 200, whole.text
    returned, step, creation = whole.json()["items"]
    after = await host.http.get(
        path, params={"filter": "all", "since": returned["recorded_at"] + 1}
    )
    before = await host.http.get(
        path, params={"filter": "all", "until": creation["recorded_at"]}
    )
    for empty in (after, before):
        assert empty.status_code == 200, empty.text
        assert empty.json()["items"] == []
        assert empty.json()["next_cursor"] is None
    window = {
        "filter": "all",
        "since": creation["recorded_at"],
        "until": returned["recorded_at"] + 1,
    }
    first = await host.http.get(path, params={**window, "limit": 2})
    assert first.status_code == 200, first.text
    assert [item["message_id"] for item in first.json()["items"]] == [
        returned["message_id"],
        step["message_id"],
    ]
    continuation = first.json()["next_cursor"]
    assert continuation is not None
    widened = await host.http.get(
        path, params={"filter": "all", "cursor": continuation, "limit": 1}
    )
    assert widened.status_code == 400, widened.text
    tail = await host.http.get(
        path, params={**window, "cursor": continuation, "limit": 1}
    )
    assert tail.status_code == 200, tail.text
    assert [item["message_id"] for item in tail.json()["items"]] == [
        creation["message_id"]
    ]
    assert tail.json()["next_cursor"] is None
    return {}


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed shared Host scripts create and settle a WorkItem and record a literal result before reading activity; no process or dependency acquisition is scripted.",
)
async def _run_host(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    work_turn = execute_python_turn(
        "Create, start and complete the review.",
        'tracked = await work.create(goal="Review evidence", refs=[opening_request], '
        'done_when=["The evidence has been reviewed."])\n'
        "await tracked.complete()\n" + return_expression('{"done": True}'),
        opening_reference=True,
    )
    record_turn = execute_python_turn(
        "Record one real execution.", return_expression('{"done": True}')
    )
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with scripted_inference(store_root, monkeypatch, (work_turn, record_turn)):
        async with open_lane_host(store_root) as host:
            work_live = await _attempt(lambda: _work_changes(host))
            cursor = await _attempt(lambda: _frozen_cursor(host))
            window = await _after_restart(cursor, lambda live: _time_window(host, live))
        async with open_lane_host(store_root) as restarted:
            return {
                "work": await _after_restart(
                    work_live,
                    lambda live: _work_changes_after_restart(restarted, live),
                ),
                "cursor": cursor,
                "window": window,
            }


async def _read_host_facet(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, facet: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _READ_HOST,
        lambda attempt_root: _read_host(attempt_root, monkeypatch),
    )
    return _facet_value(observation, facet)


async def _run_host_facet(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, facet: str
) -> JsonObject:
    observation = await observed_once(
        module_temp_root,
        _RUN_HOST,
        lambda attempt_root: _run_host(attempt_root, monkeypatch),
    )
    return _facet_value(observation, facet)


@pytest.mark.anyio
@pytest.mark.xdist_group(_READ_HOST)
async def test_global_activity_freezes_owners_and_pages_across_restart(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _read_host_facet(module_temp_root, monkeypatch, "global")


@pytest.mark.anyio
@pytest.mark.xdist_group(_RUN_HOST)
async def test_activity_projects_recorded_work_changes_with_exact_step_ownership(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run_host_facet(module_temp_root, monkeypatch, "work")


@pytest.mark.anyio
async def test_briefing_pages_completed_work_results_and_returns_before_step_noise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "briefing-host"
    turns = (
        execute_python_turn(
            "Complete the review and submit its report.",
            'tracked = await work.create(goal="Review evidence", refs=[opening_request], '
            'done_when=["The review report is ready."])\n'
            '(me.agentdir / "report.md").write_text("Reviewed evidence")\n'
            'submitted = await tracked.complete(title="Review report", '
            'files=[str(me.agentdir / "report.md")])\n'
            "observation_index = 0",
            opening_reference=True,
        ),
        execute_python_turn(
            "Publish the revised report as a separate immutable version.",
            "await tracked.reopen()\n"
            '(me.agentdir / "report.md").write_text("Revised evidence")\n'
            'submitted = await tracked.complete(title="Revised review report", '
            'files=[str(me.agentdir / "report.md")])',
        ),
        *(
            execute_python_turn(
                "Keep the next observation in the working state.",
                "observation_index += 1",
            )
            for _ in range(52)
        ),
        execute_python_turn(
            "Return the completed review.", return_expression('{"done": True}')
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        # So many steps cross the observation ceiling once.
        inference.answer_when("This inference is Maintenance", "Maintained.")
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Review evidence and keep later observations until finished",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("briefing-noisy-review"),
            )
            assert isinstance(created, Success), created
            completed = await wait_for_store_completion(
                host.store_root, SdkContextId(created.unwrap().context_id)
            )
            assert isinstance(completed, Success), completed
            assert completed.unwrap().status is RunOutcomeStatus.RETURNED
            owner = completed.unwrap().context_id
            ordinary = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/activity",
                params={"filter": "all", "limit": 50},
            )
            assert ordinary.status_code == 200, ordinary.text
            ordinary_rows = ordinary.json()["items"]
            assert sum(row["kind"] == "code_run" for row in ordinary_rows) > 1
            first = await host.http.post(
                "/ui-api/v1/activity/query", json={"filter": "briefing", "limit": 1}
            )
            assert first.status_code == 200, first.text
            page = first.json()
            rows = page["items"]
            continuation = page["next_cursor"]
            assert continuation is not None
            legacy_cursor = {**continuation, "projection_version": 2}
            legacy = await host.http.post(
                "/ui-api/v1/activity/query",
                json={"filter": "briefing", "cursor": legacy_cursor, "limit": 1},
            )
            assert legacy.status_code == 400, legacy.text
            changed_filter = await host.http.post(
                "/ui-api/v1/activity/query",
                json={"filter": "all", "cursor": continuation, "limit": 1},
            )
            assert changed_filter.status_code == 400, changed_filter.text
            changed_window = await host.http.post(
                "/ui-api/v1/activity/query",
                json={
                    "filter": "briefing",
                    "cursor": continuation,
                    "limit": 1,
                    "since": 0,
                },
            )
            assert changed_window.status_code == 400, changed_window.text
            while continuation is not None:
                following = await host.http.post(
                    "/ui-api/v1/activity/query",
                    json={"filter": "briefing", "cursor": continuation, "limit": 1},
                )
                assert following.status_code == 200, following.text
                page = following.json()
                rows.extend(page["items"])
                continuation = page["next_cursor"]
            assert {(row["kind"], row.get("message_name")) for row in rows} == {
                ("inference_returned", None),
                ("result_submission", None),
                ("work_change", "work.completed"),
            }
            assert all(row["kind"] != "code_run" for row in rows)
            returned = next(row for row in rows if row["kind"] == "inference_returned")
            assert returned["inference_title"]
            assert returned["produced"] is True
            assert returned["result_count"] == 2
            submissions = sorted(
                (row for row in rows if row["kind"] == "result_submission"),
                key=lambda row: row["version"],
            )
            assert [row["version"] for row in submissions] == [1, 2]
            assert (
                submissions[0]["result"]["series_id"]
                == submissions[1]["result"]["series_id"]
            )
            for submitted in submissions:
                assert submitted["result"]["version"] == submitted["version"]
                assert submitted["result"]["resources"][0]["name"]
            assert submissions[0]["result"]["title"] == "Review report"
            assert submissions[1]["result"]["title"] == "Revised review report"
            assert (
                submissions[0]["result"]["resources"][0]["resource_id"]
                != submissions[1]["result"]["resources"][0]["resource_id"]
            )
            revision_at = submissions[1]["recorded_at"]
            for bounds, versions in (
                ({"until": revision_at}, [1]),
                ({"since": revision_at}, [2]),
                ({"until": submissions[0]["recorded_at"]}, []),
            ):
                window = await host.http.post(
                    "/ui-api/v1/activity/query",
                    json={"filter": "briefing", "limit": 50, **bounds},
                )
                assert window.status_code == 200, window.text
                assert (
                    sorted(
                        row["version"]
                        for row in window.json()["items"]
                        if row["kind"] == "result_submission"
                    )
                    == versions
                )
            assert {row["context_id"] for row in rows} == {str(owner)}
            assert len({row["message_id"] for row in rows}) == len(rows)
            returned_at = next(
                row["recorded_at"]
                for row in rows
                if row["kind"] == "inference_returned"
            )
            bounded = await host.http.post(
                "/ui-api/v1/activity/query",
                json={
                    "filter": "briefing",
                    "since": 0,
                    "until": returned_at,
                    "limit": 50,
                },
            )
            assert bounded.status_code == 200, bounded.text
            assert {row["message_id"] for row in bounded.json()["items"]} == {
                row["message_id"] for row in rows if row["recorded_at"] < returned_at
            }
            local = await host.http.get(
                f"/ui-api/v1/contexts/{owner}/activity",
                params={"filter": "briefing", "limit": 50},
            )
            assert local.status_code == 200, local.text
            assert {row["message_id"] for row in local.json()["items"]} == {
                row["message_id"] for row in rows
            }


@pytest.mark.anyio
@pytest.mark.xdist_group(_READ_HOST)
async def test_context_activity_reads_the_opening_fact_and_survives_restart(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _read_host_facet(module_temp_root, monkeypatch, "opening")


@pytest.mark.anyio
@pytest.mark.xdist_group(_RUN_HOST)
async def test_activity_cursor_is_frozen_and_bound_to_its_actual_context_and_category(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run_host_facet(module_temp_root, monkeypatch, "cursor")


@pytest.mark.anyio
@pytest.mark.xdist_group(_RUN_HOST)
async def test_activity_time_window_bounds_recorded_time_before_paging(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _run_host_facet(module_temp_root, monkeypatch, "window")


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The resolved uv executable runs --no-sync perdura settings set to adjust observation retention; it never synchronizes or acquires dependencies.",
)
@pytest.mark.anyio
async def test_activity_results_preserve_each_submission_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "activity-submissions-host"
    export_path = os.environ.get("PERDURA_ACTIVITY_FIXTURE_OUTPUT")
    export_root = None if export_path is None else Path(export_path).resolve()
    evidence: dict[str, object] | None = None
    visual_evidence: dict[str, object] | None = None
    if export_root is not None:
        if export_root.exists() or export_root.is_relative_to(store_root.resolve()):
            raise ValueError(
                "Activity fixture export requires a new private destination"
            )
        uv_executable = shutil.which("uv")
        if uv_executable is None:
            raise RuntimeError("Activity fixture author requires uv")
        await anyio.run_process(
            [
                uv_executable,
                "run",
                "--no-sync",
                "perdura",
                "settings",
                "set",
                "--no-trace-enabled",
                "--retention-max-diagnostics",
                "800",
                "--no-evaluation-preset",
            ],
            env=host_subprocess_environment(PERDURA_INSTANCE_DIR=str(store_root)),
            check=True,
        )
    turns = (
        execute_python_turn(
            "Submit the first version.",
            'tracked = await work.create("Publish result", refs=[opening_request], done_when="The content is published.")\n(me.agentdir / "first.md").write_text("First recorded content")\ninitial = await tracked.complete(title="First version", files=[str(me.agentdir / "first.md")])',
            opening_reference=True,
        ),
        execute_python_turn(
            "Replace the submission.",
            '(me.agentdir / "second.md").write_text("Second recorded content")\nawait tracked.reopen()\nreplacement = await tracked.complete(title="Second version", files=[str(me.agentdir / "second.md")])',
        ),
        execute_python_turn(
            "Return the replacement.", return_expression("replacement")
        ),
    )
    if export_root is not None:
        turns = (
            execute_python_turn(
                "Record the evidence review plan and submit its first result.",
                """tracked = await work.create(
    goal="Review the recorded evidence.",
    refs=[opening_request],
    done_when=["The evidence has been reviewed."],
)
follow_up = await work.create(
    goal="Review the next set of observations.",
    refs=[opening_request],
    done_when=["The next observations have been reviewed."],
)
subscription = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires=2),
)
(me.agentdir / "first.md").write_text("First recorded content")
initial = await tracked.complete(
    title="First version", files=[str(me.agentdir / "first.md")]
)""",
                opening_reference=True,
            ),
            execute_python_turn(
                "Replace the submitted evidence review.",
                '(me.agentdir / "second.md").write_text("Second recorded content")\nawait tracked.reopen()\nreplacement = await tracked.complete(title="Second version", files=[str(me.agentdir / "second.md")])',
            ),
            execute_python_turn(
                "Return the replacement.", return_expression("replacement")
            ),
        )

    inference_responses = (
        ("Setup verification succeeded.", *turns) if export_root is not None else turns
    )
    async with scripted_inference(
        store_root, monkeypatch, inference_responses
    ) as inference:
        async with open_lane_host(store_root) as host:
            if export_root is not None:
                setup_config = await host.http.post(
                    "/ui-api/v1/setup/config",
                    headers=headers("activity-fixture-setup", "activity-fixture-setup"),
                    json={
                        "models": {
                            "default_model_id": SCRIPTED_MODEL_ID,
                            "models": [
                                {
                                    "model_id": SCRIPTED_MODEL_ID,
                                    "model_name": SCRIPTED_MODEL_ID,
                                    "protocol": "openai",
                                    "api_base": f"http://127.0.0.1:{inference.port}/v1",
                                    "api_key": "local-test-key",  # pragma: allowlist secret
                                }
                            ],
                        }
                    },
                )
                assert setup_config.status_code == 200, setup_config.text
                setup_completion = await host.http.post(
                    "/ui-api/v1/setup/complete",
                    headers=headers(
                        "activity-fixture-complete", "activity-fixture-complete"
                    ),
                )
                assert setup_completion.status_code == 200, setup_completion.text
                assert setup_completion.json()["completed"] is True
                setup_status = await host.http.get("/ui-api/v1/setup/status")
                assert setup_status.status_code == 200, setup_status.text
                assert setup_status.json() == {"phase": "complete"}
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Review the recorded evidence and prepare the next observations."
                    if export_root is not None
                    else "Submit and replace a user result",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                    ),
                ),
                idempotency_key=IdempotencyKey("activity-result-versions"),
            )
            assert isinstance(created, Success), created
            result = await wait_for_store_completion(
                host.store_root, SdkContextId(created.unwrap().context_id)
            )
            assert isinstance(result, Success), result
            completed = result.unwrap()
            assert completed.status is RunOutcomeStatus.RETURNED, completed
            path = f"/ui-api/v1/contexts/{completed.context_id}/activity"
            latest = await host.http.get(path, params={"filter": "results", "limit": 1})
            assert latest.status_code == 200, latest.text
            first_page = latest.json()
            assert [row["title"] for row in first_page["items"]] == ["Second version"]
            assert first_page["next_cursor"] is not None
            earlier = await host.http.get(
                path,
                params={
                    "filter": "results",
                    "limit": 1,
                    "cursor": first_page["next_cursor"],
                },
            )
            assert earlier.status_code == 200, earlier.text
            assert (
                earlier.json()["source_high_water"] == first_page["source_high_water"]
            )
            assert [row["title"] for row in earlier.json()["items"]] == [
                "First version"
            ]
            assert earlier.json()["next_cursor"] is None
            if export_root is not None:
                personal = await host.http.get("/ui-api/v1/personal-context")
                assert personal.status_code == 200, personal.text
                context_path = f"/ui-api/v1/contexts/{completed.context_id}"
                detail = await host.http.get(context_path)
                assert detail.status_code == 200, detail.text
                metadata = await host.http.patch(
                    context_path,
                    headers=headers(
                        "activity-fixture-metadata", "activity-fixture-metadata"
                    ),
                    json={
                        "expected_revision": detail.json()["revision"],
                        "title": "Evidence review",
                    },
                )
                assert metadata.status_code == 200, metadata.text
                stress = await host.http.post(
                    "/ui-api/v1/contexts",
                    headers=headers(
                        "activity-fixture-stress", "activity-fixture-stress"
                    ),
                    json={
                        "instructions": "Review the complete evidence trail, preserve every original observation, and explain the remaining decisions. "
                        * 8,
                    },
                )
                assert stress.status_code == 200, stress.text
                permission_response = await host.http.get(f"{context_path}/permissions")
                assert permission_response.status_code == 200, permission_response.text
                current_permissions = DashboardContextPermissionsView.model_validate(
                    permission_response.json()
                )
                authored_permissions = PermissionRulesDraft(
                    rules=(
                        *(
                            ObjectPermissionRuleDraft(
                                id=rule.id,
                                object=rule.object,
                                level=rule.level,
                                lifetime=rule.lifetime,
                            )
                            for rule in current_permissions.local_permissions.rules
                        ),
                        ObjectPermissionRuleDraft(
                            object=ContextPermissionObject(
                                instance_id=LOCAL_INSTANCE_ID,
                                context_id=ContextId(stress.json()["context_id"]),
                            ),
                            level=PermissionLevel.READ,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                        ObjectPermissionRuleDraft(
                            object=McpServerPermissionObject(
                                instance_id=LOCAL_INSTANCE_ID,
                                owner=IMProfileOwner.context(
                                    ContextId(str(completed.context_id))
                                ),
                                name="review-tools",
                                endpoint_identity="https://api.example.com/mcp",
                            ),
                            level=PermissionLevel.READ_WRITE,
                            lifetime=PermissionRuleLifetime.CONTINUING,
                        ),
                    )
                )
                patched_permissions = await host.http.patch(
                    f"{context_path}/permissions",
                    headers=headers(
                        "activity-fixture-permissions", "activity-fixture-permissions"
                    ),
                    json=ContextPermissionsPatchRequest(
                        expected_revision=current_permissions.revision,
                        permissions=authored_permissions,
                    ).model_dump(mode="json"),
                )
                assert patched_permissions.status_code == 200, patched_permissions.text
                plan = await host.http.get(f"{context_path}/progress")
                assert plan.status_code == 200, plan.text
                assert sorted(item["phase"] for item in plan.json()["work_items"]) == [
                    "active",
                    "completed",
                ]
                event_response = await host.http.get(f"{context_path}/events")
                assert event_response.status_code == 200, event_response.text
                executions = await host.http.get(
                    f"/ui-api/v1/contexts/{completed.context_id}/inferences"
                )
                assert executions.status_code == 200, executions.text
                (execution,) = executions.json()["items"]
                visual_evidence = {
                    "schema_version": 1,
                    "normal_context_id": str(completed.context_id),
                    "stress_context_id": stress.json()["context_id"],
                    "personal_context_id": personal.json()["context_id"],
                    "inference_id": execution["inference_id"],
                    "work_item_ids": [
                        item["work_item_id"] for item in plan.json()["work_items"]
                    ],
                    "event_ids": [item["event_id"] for item in event_response.json()],
                }
                progress = await host.http.get(
                    path, params={"filter": "work", "limit": 1000}
                )
                assert progress.status_code == 200, progress.text
                creation = [
                    row["message_id"]
                    for row in progress.json()["items"]
                    if row["kind"] == "creation"
                ]
                assert len(creation) == 1
                evidence = {
                    "schema_version": 1,
                    "context_id": str(completed.context_id),
                    "foreign_context_id": personal.json()["context_id"],
                    "result_ids": [
                        first_page["items"][0]["message_id"],
                        earlier.json()["items"][0]["message_id"],
                    ],
                    "creation_message_id": creation[0],
                }
        if export_root is not None:
            async with open_lane_host(store_root) as restarted:
                setup_status = await restarted.http.get("/ui-api/v1/setup/status")
                assert setup_status.status_code == 200, setup_status.text
                assert setup_status.json() == {"phase": "complete"}
    if export_root is not None:
        if evidence is None or visual_evidence is None:
            raise RuntimeError(
                "Activity fixture author did not collect its canonical identities"
            )
        export_root.mkdir(parents=True, exist_ok=False)
        shutil.copytree(store_root, export_root / "instance")
        (export_root / "activity-proof.json").write_text(
            json.dumps(evidence), encoding="utf-8"
        )
        (export_root / "visual-proof.json").write_text(
            json.dumps(visual_evidence), encoding="utf-8"
        )
