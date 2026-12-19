"""Home lists what Agents sent the person, across workspaces, until it is read.

A message an Agent sends is an ordinary Dashboard channel Message. The
deliveries read gathers them from every workspace, archived ones included, unread
first; Perdura keeps a returned workspace open while its messages are unread and
reclaims it once they are read.
"""

from __future__ import annotations

import time

import anyio
import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.contracts.dashboard.deliveries import (
    DashboardDeliveryPage,
    DashboardDeliveryView,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.contract_family("runtime.messaging"),
]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only fixed message text is inserted into one fixed send program.",
)
def _sends(*texts: str) -> object:
    lines = "".join(f"await me.dashboard.send({text!r})\n" for text in texts)
    return execute_python_turn("Tell the person.", f"{lines}return")


async def _deliveries(host: LaneHost, **params: object) -> DashboardDeliveryPage:
    response = await host.http.get("/ui-api/v1/deliveries", params=params)
    assert response.status_code == 200, response.text
    return DashboardDeliveryPage.model_validate(response.json())


async def _workspace(
    host: LaneHost, inference: QueuedInferenceServer, key: str, *texts: str
) -> ContextId:
    inference.load((_sends(*texts),))
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": key, "instructions": f"Handle {key}"},
        headers={"Idempotency-Key": key},
    )
    assert created.status_code == 200, created.text
    context_id = str(created.json()["context_id"])
    completed = await wait_for_store_completion(
        host.store_root, SdkContextId(context_id)
    )
    assert isinstance(completed, Success), completed
    return ContextId(context_id)


async def _lifecycle(host: LaneHost, context_id: ContextId) -> tuple[str, int]:
    reading = await host.http.get(f"/api/v1/workspaces/{context_id}/lifecycle")
    assert reading.status_code == 200, reading.text
    return reading.json()["lifecycle"], int(reading.json()["revision"])


async def _closed(host: LaneHost, context_id: ContextId, what: str) -> None:
    """Wait over HTTP until the workspace is closed; the Host runs on its own loop."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while (await _lifecycle(host, context_id))[0] != "closed":
            await anyio.sleep(0.2)


async def _read_through(host: LaneHost, item: DashboardDeliveryView, key: str) -> None:
    seen = await host.http.post(
        f"/ui-api/v1/contexts/{item.context_id}/channels/{item.channel_id}/seen",
        json={"through_message_id": str(item.message_id)},
        headers={"Idempotency-Key": key},
    )
    assert seen.status_code == 200, seen.text


def _of(
    page: DashboardDeliveryPage, context_id: ContextId
) -> list[DashboardDeliveryView]:
    return [item for item in page.items if item.context_id == context_id]


def _mine(
    page: DashboardDeliveryPage, *owners: ContextId
) -> list[tuple[ContextId, str, bool]]:
    """This test's deliveries in page order; the shared Host holds others'."""

    return [
        (item.context_id, item.excerpt, item.unread)
        for item in page.items
        if item.context_id in owners
    ]


async def _all(
    host: LaneHost, *, limit: int = 200, **params: object
) -> DashboardDeliveryPage:
    """Every page of one read, as one page, following its cursor."""

    first = await _deliveries(host, limit=limit, **params)
    items = list(first.items)
    cursor = first.next_cursor
    while cursor is not None:
        step = await _deliveries(host, limit=limit, cursor=cursor, **params)
        items.extend(step.items)
        cursor = step.next_cursor
    return first.model_copy(update={"items": tuple(items), "next_cursor": None})


async def test_agent_messages_are_listed_unread_first_and_keep_their_workspace_open(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    before = await _deliveries(host)
    # The oldest workspace stays unread; the newest is read first, so the order
    # shows unread before read and not recency alone.
    older = await _workspace(host, lane_inference, "deliveries-older", "Older news.")
    newer = await _workspace(
        host, lane_inference, "deliveries-newer", "First note.", "Second note."
    )
    witness = await _workspace(host, lane_inference, "deliveries-witness")
    # The witness settled after both, so its reclaim shows the rule was asked of them.
    await _closed(host, witness, "the quiet workspace was reclaimed")
    assert (await _lifecycle(host, older))[0] == "open"
    assert (await _lifecycle(host, newer))[0] == "open"

    page = await _all(host)
    assert _mine(page, older, newer, witness) == [
        (newer, "Second note.", True),
        (newer, "First note.", True),
        (older, "Older news.", True),
    ]
    assert page.unread_count == before.unread_count + 3
    assert page.period_count == before.period_count + 3
    assert all(
        item.channel_id == operator_channel_id(item.context_id)
        for item in page.items
        if item.context_id in {older, newer}
    )

    # Reading the newer workspace through its newest message reads both of its
    # messages; its returned workspace is then reclaimed and stays listed.
    newest = next(item for item in page.items if item.context_id == newer)
    await _read_through(host, newest, "deliveries-read-newer")
    await _closed(host, newer, "the read workspace was reclaimed")
    assert (await _lifecycle(host, older))[0] == "open"

    after = await _all(host)
    assert _mine(after, older, newer) == [
        (older, "Older news.", True),
        (newer, "Second note.", False),
        (newer, "First note.", False),
    ]
    assert after.unread_count == before.unread_count + 1
    assert after.period_count == before.period_count + 3


async def test_a_page_continues_unread_then_period_and_the_period_bounds_the_count(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    unread = await _workspace(
        host, lane_inference, "deliveries-page-unread", "Waiting."
    )
    archived = await _workspace(
        host, lane_inference, "deliveries-page-archived", "Done one.", "Done two."
    )

    # A person archives the workspace while its messages are unread; they stay
    # listed, are read where the person opens them, and then count as read.
    _, revision = await _lifecycle(host, archived)
    archive = await host.http.post(
        f"/ui-api/v1/workspaces/{archived}:archive",
        json={"expected_revision": revision},
        headers={"Idempotency-Key": "deliveries-page-archive"},
    )
    assert archive.status_code == 200, archive.text
    await _closed(host, archived, "the person's archive closed the workspace")
    page = await _all(host)
    newest = next(item for item in page.items if item.context_id == archived)
    assert newest.unread
    await _read_through(host, newest, "deliveries-page-read")
    read = await _all(host)
    expected = [
        (unread, "Waiting.", True),
        (archived, "Done two.", False),
        (archived, "Done one.", False),
    ]
    assert _mine(read, unread, archived) == expected

    # Paged one at a time, the sequence is the same and each item appears once.
    one_at_a_time = await _all(host, limit=1)
    assert _mine(one_at_a_time, unread, archived) == expected
    keys = [(item.context_id, item.message_id) for item in one_at_a_time.items]
    assert len(keys) == len(set(keys)) == len(read.items)

    # The period bounds the read messages and the count; unread stays listed.
    now = time.time()
    future = await _all(host, since=now + 3600)
    assert _mine(future, unread, archived) == [(unread, "Waiting.", True)]
    assert future.period_count == 0 and future.unread_count == read.unread_count
    window = await _all(host, since=now - 3600, until=now + 3600)
    assert _mine(window, unread, archived) == expected
    assert window.period_count >= 3
    bad = await host.http.get(
        "/ui-api/v1/deliveries", params={"cursor": "not-a-cursor"}
    )
    assert bad.status_code in {400, 422}, bad.text
