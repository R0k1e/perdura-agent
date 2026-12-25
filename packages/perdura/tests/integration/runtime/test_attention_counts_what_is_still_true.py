"""Attention counts a stored diagnostic only while what it records is still true.

A heartbeat one Host run missed says nothing about the next Host run, and a
Context residency failure stops counting once that Context opens. Neither
deletes the stored record.
"""

from __future__ import annotations

from pathlib import Path
from time import time
from typing import Any

import anyio
import httpx
import pytest
from anyio.abc import TaskGroup
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.runtime.context_observer_supervisor import ObserverRestartPolicy
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.telemetry.runtime_diagnostics import (
    BindableRuntimeDiagnosticSink,
    RuntimeDiagnosticFileReader,
    RuntimeDiagnosticLatest,
    RuntimeDiagnosticSink,
    resolve_runtime_diagnostic_file_path,
)
from perdura.primitive.identities import ContextId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.host"),
    pytest.mark.no_dashboard_release_input,
]

_HEARTBEAT = RuntimeDiagnosticCode.HOST_HEARTBEAT_OVERDUE.value
_RESIDENCY = RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED.value


async def _attention(http: httpx.AsyncClient) -> list[dict[str, Any]]:
    response = await http.get("/ui-api/v1/diagnostics/attention")
    assert response.status_code == 200, response.text
    return response.json()


def _groups(
    attention: list[dict[str, Any]], subject: str, context_id: str | None
) -> list[dict[str, Any]]:
    return [
        group
        for group in attention
        if group["subject"] == subject and group["context_id"] == context_id
    ]


async def _until_groups(
    http: httpx.AsyncClient, subject: str, context_id: str | None, *, present: bool
) -> list[dict[str, Any]]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            groups = _groups(await _attention(http), subject, context_id)
            if bool(groups) is present:
                return groups
            await anyio.sleep(0.05)


def _stored(root: Path, code: RuntimeDiagnosticCode) -> int:
    store = RuntimeDiagnosticFileReader(resolve_runtime_diagnostic_file_path(root))
    return sum(record.code is code for record in store.list_records())


async def test_a_heartbeat_another_host_run_missed_is_not_attention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound: list[RuntimeDiagnosticSink] = []
    original_bind = BindableRuntimeDiagnosticSink.bind

    def bind(
        self: BindableRuntimeDiagnosticSink,
        target: RuntimeDiagnosticSink,
        *,
        latest: RuntimeDiagnosticLatest | None = None,
    ) -> None:
        original_bind(self, target, latest=latest)
        bound.append(self)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "bind", bind)
    root = tmp_path / "instance"
    async with scripted_inference(root, monkeypatch, ()):
        async with open_lane_host(root) as first:
            # The Host's own sink records it, as its loop watchdog would.
            bound[-1].publish(
                RuntimeDiagnosticDraft(
                    severity=RuntimeDiagnosticSeverity.ERROR,
                    code=RuntimeDiagnosticCode.HOST_HEARTBEAT_OVERDUE,
                    occurred_at=time(),
                    summary="[loop_watchdog] heartbeat deadline missed",
                )
            )
            (group,) = await _until_groups(first.http, _HEARTBEAT, None, present=True)
            assert group["kind"] == "diagnostic"
            assert group["severity"] == "error"

        async with open_lane_host(root) as next_run:
            attention = await _attention(next_run.http)
            assert _groups(attention, _HEARTBEAT, None) == []
            assert _stored(root, RuntimeDiagnosticCode.HOST_HEARTBEAT_OVERDUE) == 1


_WATCH_INBOX = code_tool_turn(
    "Watch the inbox.",
    """await events.subscribe(
    source=events.source.file.watch(["inbox/*.txt"], changes=["created"]),
    name="the inbox changed",
)""",
)


async def test_a_residency_failure_leaves_attention_once_its_context_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "perdura.bootstrap.context_background_services.OBSERVER_RESTART_POLICY",
        ObserverRestartPolicy(
            attempts=3, first_delay_seconds=0.01, stable_seconds=3600.0
        ),
    )
    original_reconcile = EventSourceBindingRuntime.reconcile
    original_start = EventSourceBindingRuntime.start
    failing: dict[ContextId, anyio.Event] = {}
    held: dict[ContextId, anyio.Event] = {}
    bound: dict[ContextId, anyio.Event] = {}

    async def fail_once(self: EventSourceBindingRuntime, context_id: ContextId) -> None:
        failed = failing.pop(context_id, None)
        if failed is not None:
            failed.set()
            raise ValueError("injected Context observer failure")
        await original_reconcile(self, context_id)

    async def hold_reopen(
        self: EventSourceBindingRuntime, context_id: ContextId, task_group: TaskGroup
    ) -> None:
        release = held.pop(context_id, None)
        if release is not None:
            await release.wait()
        await original_start(self, context_id, task_group)
        bound.setdefault(context_id, anyio.Event()).set()

    monkeypatch.setattr(EventSourceBindingRuntime, "reconcile", fail_once)
    monkeypatch.setattr(EventSourceBindingRuntime, "start", hold_reopen)
    root = tmp_path / "instance"
    async with (
        scripted_inference(root, monkeypatch, (_WATCH_INBOX, "Watching.")),
        open_lane_host(root) as host,
    ):
        created = await host.http.post(
            "/ui-api/v1/contexts",
            headers={"Idempotency-Key": "create:residency"},
            json={"name": "residency"},
        )
        assert created.status_code == 200, created.text
        context_id = created.json()["context_id"]
        # A Context at rest has no observers. One that watches a folder keeps
        # them, so the change below reaches them.
        await post_directed_message(host, context_id, "Watch the inbox")
        snapshot = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: bool(state.subscriptions)
            and state.latest_phase is RunPhase.SUCCEEDED,
            what="the Context to watch its inbox",
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await bound.setdefault(ContextId(context_id), anyio.Event()).wait()

        failed = anyio.Event()
        release = anyio.Event()
        failing[ContextId(context_id)] = failed
        held[ContextId(context_id)] = release
        changed = await host.http.patch(
            f"/ui-api/v1/contexts/{context_id}",
            headers={"Idempotency-Key": "change:residency"},
            json={"expected_revision": snapshot.record.revision, "title": "fails"},
        )
        assert changed.status_code == 200, changed.text
        await failed.wait()

        # While the Context has not opened again, its failure needs handling.
        (group,) = await _until_groups(host.http, _RESIDENCY, context_id, present=True)
        assert group["severity"] == "error"

        release.set()
        await _until_groups(host.http, _RESIDENCY, context_id, present=False)
        assert _stored(root, RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED) >= 1
