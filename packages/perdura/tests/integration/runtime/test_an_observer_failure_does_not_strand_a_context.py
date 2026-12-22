"""A Context whose observers fail recovers without help, or says it has not.

A waiting Context has nothing but its observers to wake it, so a failure there
would leave it waiting with no public sign. The failure is injected at the
source-binding reconcile, which runs inside the Context's observer lifetime.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    wait_for_store_completion,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.plugin.events import FileEventSource
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.context_observer_supervisor import ObserverRestartPolicy
from perdura.infra.runtime.event_source_binding import EventSourceBindingRuntime
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]

_WAITED = "inbox/*.txt"


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Builds a fixed directory/file-watch subscription; replacement supplies only the fixture glob, with no dependency installation.",
)
def _build_subscribe_and_park() -> ExecutePythonTurn:
    return execute_python_turn(
        "Watching an inbox.",
        """from pathlib import Path

(Path(me.workspace) / "inbox").mkdir(parents=True, exist_ok=True)
waited = await events.subscribe(
    source=events.source.file.watch(["__WAITED__"], changes=["created"]),
)""".replace("__WAITED__", _WAITED),
    )


_SUBSCRIBE_AND_PARK = _build_subscribe_and_park()
_READ_THE_FIRES = execute_python_turn(
    "Reading how often the inbox fired.",
    """report = {
    row["source"]["paths"][0]: row["fire_count"]
    for row in await events.list_subscriptions()
    if row["origin"] == "agent"
}
report""",
)


def _fire_count(snapshot: ContextState) -> int:
    return next(
        record.fire_count
        for record in snapshot.events.subscriptions
        if isinstance(record.subscription.source, FileEventSource)
        and record.subscription.source.paths == (_WAITED,)
    )


def _parked(snapshot: ContextState) -> bool:
    return bool(snapshot.runs) and snapshot.runs[-1].phase is RunPhase.SUCCEEDED


async def _advance_the_log(
    http: httpx.AsyncClient, snapshot: ContextState, title: str
) -> None:
    """Commit a public change, whose advance reaches the source-binding reconcile."""

    changed = await http.patch(
        f"/ui-api/v1/contexts/{snapshot.record.context_id}",
        headers={"Idempotency-Key": f"change:{title}"},
        json={"expected_revision": snapshot.record.revision, "title": title},
    )
    assert changed.status_code == 200, changed.text


async def test_a_waiting_context_still_wakes_after_its_observers_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    original = EventSourceBindingRuntime.reconcile
    failing: dict[ContextId, anyio.Event] = {}

    async def fail_once(self: EventSourceBindingRuntime, context_id: ContextId) -> None:
        failed = failing.pop(context_id, None)
        if failed is not None:
            failed.set()
            raise ValueError("injected Context observer failure")
        await original(self, context_id)

    monkeypatch.setattr(EventSourceBindingRuntime, "reconcile", fail_once)
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (_SUBSCRIBE_AND_PARK, "Watching.", _READ_THE_FIRES, "Count recorded."),
        ) as inference,
        open_lane_host(root) as host,
    ):
        created = await host.sdk.contexts.create(
            ContextCreateRequest(
                instructions="Watch an inbox through an observer failure",
                spec=ContextCreateSpec(
                    model_id="fake-model",
                    mcp_servers=(),
                ),
            ),
            idempotency_key=IdempotencyKey("observer-failure-wake"),
        )
        assert isinstance(created, Success), created
        context_id = ContextId(created.unwrap().context_id)
        state = host_server_state(host.app)
        parked = await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=_parked,
            what="the Context to park on its inbox",
        )

        failed = anyio.Event()
        failing[context_id] = failed
        await _advance_the_log(host.http, parked, "an observer fails here")
        await failed.wait()

        inbox = context_workspace_root(root, context_id) / "inbox"
        (inbox / "after-the-failure.txt").write_text("a match\n", encoding="utf-8")

        await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: _fire_count(snapshot) > 0,
            what="the inbox to fire after the observer failure",
        )
        woke = await wait_for_context_state(
            state,
            context_id=str(context_id),
            predicate=lambda snapshot: inference.unserved_turns == 0
            and all(run.phase in SETTLED_RUN_PHASES for run in snapshot.runs),
            what="the wake's inference to finish",
        )
        fire_id = next(
            record.last_fired_message_id
            for record in woke.events.subscriptions
            if isinstance(record.subscription.source, FileEventSource)
            and record.subscription.source.paths == (_WAITED,)
        )
        assert fire_id is not None
        assert woke.runs[-1].invocation.wake_message_id == fire_id
        completed = await wait_for_store_completion(
            host.store_root, SDKContextIdentity(str(context_id))
        )
        assert isinstance(completed, Success), completed
        run = completed.unwrap()
        assert run.status is RunOutcomeStatus.RETURNED, run.error
        assert run.output == {_WAITED: 1}


async def test_past_the_ceiling_a_context_says_so_and_a_sibling_keeps_working(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    attempts = 2
    monkeypatch.setattr(
        "perdura.bootstrap.context_background_services.OBSERVER_RESTART_POLICY",
        ObserverRestartPolicy(
            attempts=attempts, first_delay_seconds=0.01, stable_seconds=3600.0
        ),
    )
    original = EventSourceBindingRuntime.reconcile
    target: list[str] = []
    attempted: list[str] = []

    async def fail_the_target(
        self: EventSourceBindingRuntime, context_id: ContextId
    ) -> None:
        if str(context_id) in target:
            attempted.append(str(context_id))
            raise ValueError("injected Context observer failure")
        await original(self, context_id)

    monkeypatch.setattr(EventSourceBindingRuntime, "reconcile", fail_the_target)
    published: list[RuntimeDiagnosticDraft] = []
    original_publish = BindableRuntimeDiagnosticSink.publish

    def publish(
        self: BindableRuntimeDiagnosticSink, diagnostic: RuntimeDiagnosticDraft
    ) -> None:
        published.append(diagnostic)
        original_publish(self, diagnostic)

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", publish)

    async def directory_row(http: httpx.AsyncClient, context_id: str) -> dict[str, Any]:
        directory = await http.get("/ui-api/v1/workspaces")
        assert directory.status_code == 200, directory.text
        return next(
            item
            for item in directory.json()["items"]
            if item["context_id"] == context_id
        )

    root = tmp_path / "instance"
    async with (
        scripted_inference(root, monkeypatch, ()),
        open_lane_host(root) as host,
    ):
        created = await host.http.post(
            "/ui-api/v1/contexts",
            headers={"Idempotency-Key": "create:always-failing"},
            json={"name": "always failing"},
        )
        assert created.status_code == 200, created.text
        context_id = created.json()["context_id"]
        state = host_server_state(host.app)
        snapshot = await wait_for_context_state(
            state,
            context_id=context_id,
            predicate=lambda _snapshot: True,
            what="the new Context to be readable",
        )

        target.append(context_id)
        await _advance_the_log(host.http, snapshot, "observers fail from here on")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while (await directory_row(host.http, context_id))[
                "availability"
            ] == "available":
                await anyio.sleep(0.05)

        row = await directory_row(host.http, context_id)
        assert row["unavailable_reason"]
        assert row["title"] == "observers fail from here on"
        assert len(attempted) == attempts + 1
        failures = [
            diagnostic
            for diagnostic in published
            if diagnostic.code is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED
            and diagnostic.context_id == ContextId(context_id)
        ]
        assert len(failures) == attempts + 1

        sibling = await host.http.post(
            "/ui-api/v1/contexts",
            headers={"Idempotency-Key": "create:healthy-sibling"},
            json={"name": "healthy sibling"},
        )
        assert sibling.status_code == 200, sibling.text
        sibling_row = await directory_row(host.http, sibling.json()["context_id"])
        assert sibling_row["availability"] == "available"
        assert (await host.http.get("/health")).status_code == 200
