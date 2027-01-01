"""Context observer races and failures leave the Host and siblings available."""

from contextvars import ContextVar
from pathlib import Path

import anyio
import httpx
import pytest
from helpers.context_view import ContextView, view_context
from helpers.host_context_observation import PARK_PROGRAM, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticCode
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.plugin.context_package_materialization import ContextPluginRuntime
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.context_observer_supervisor import ContextObserverSupervisor
from perdura.infra.runtime.event_source_binding import (
    EventSourceBindingRuntime,
)
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.no_dashboard_release_input

# Without anything to observe a Context rests, and nothing observes it.
_WATCH = execute_python_turn(
    "Watch the workspace.",
    """await events.subscribe(
    source=events.source.file.watch(["*.txt"], changes=["created"]),
)""",
)


def _parked(snapshot: ContextView) -> bool:
    """The opening code settled and its inference ended."""

    return bool(snapshot.code_run_ends) and snapshot.active_inference is None


@pytest.mark.anyio
async def test_an_observer_failure_does_not_end_the_host_or_a_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered = anyio.Event()
    release = anyio.Event()
    original = EventSourceBindingRuntime.reconcile
    target: ContextId | None = None
    diagnosed = anyio.Event()
    diagnostics = []
    original_publish = BindableRuntimeDiagnosticSink.publish

    def publish(self, diagnostic):
        original_publish(self, diagnostic)
        if diagnostic.context_id == target:
            diagnostics.append(diagnostic)
            diagnosed.set()

    monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", publish)
    started: dict[ContextId, anyio.Event] = {}
    original_start = ContextObserverSupervisor.start

    async def start(self, context_id):
        await original_start(self, context_id)
        started.setdefault(context_id, anyio.Event()).set()

    monkeypatch.setattr(ContextObserverSupervisor, "start", start)

    async def fail_observer(self: EventSourceBindingRuntime, context_id: ContextId):
        if context_id == target and not entered.is_set():
            entered.set()
            await release.wait()
            raise ValueError("injected Context observer failure")
        await original(self, context_id)

    monkeypatch.setattr(EventSourceBindingRuntime, "reconcile", fail_observer)
    async with scripted_inference(tmp_path, monkeypatch, (_WATCH, "Watching.")):
        app = create_test_http_app(tmp_path)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as http:
                created = await http.post(
                    "/ui-api/v1/contexts",
                    headers={"Idempotency-Key": "create:observer-fault"},
                    json={"name": "fault source", "instructions": "Watch"},
                )
                assert created.status_code == 200, created.text
                watching = ContextId(created.json()["context_id"])
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await started.setdefault(watching, anyio.Event()).wait()
                rested = await wait_for_context_state(
                    state,
                    context_id=str(watching),
                    predicate=_parked,
                    what="the end of the program that watches",
                )
                target = watching
                revision = rested.record.revision
                changed = await http.patch(
                    f"/ui-api/v1/contexts/{target}",
                    headers={"Idempotency-Key": "change:observer-fault"},
                    json={"expected_revision": revision, "title": "trigger observer"},
                )
                assert changed.status_code == 200, changed.text
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                release.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await diagnosed.wait()
                assert (
                    diagnostics[0].code
                    is RuntimeDiagnosticCode.CONTEXT_RESIDENCY_FAILED
                )
                # A public write after the gated failure must remain usable.
                sibling = await http.post(
                    "/ui-api/v1/contexts",
                    headers={"Idempotency-Key": "create:healthy-sibling"},
                    json={"name": "healthy sibling"},
                )
                assert sibling.status_code == 200, sibling.text
                health = await http.get("/health")
                assert health.status_code == 200, health.text


@pytest.mark.anyio
async def test_close_joins_delayed_fanout_before_releasing_its_plugin_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    in_declarations = ContextVar("observer_declarations", default=False)
    entered, release, settled = anyio.Event(), anyio.Event(), anyio.Event()
    target: ContextId | None = None
    original_defaults = EventSourceBindingRuntime.reconcile
    original_read = ContextHostRuntime.read
    original_stop = ContextObserverSupervisor.stop
    original_release_views = ContextPluginRuntime.release_views
    order: list[str] = []

    async def release_views(self, context_id):
        if context_id == target:
            order.append("views-released")
        await original_release_views(self, context_id)

    async def defaults(self, context_id):
        token = in_declarations.set(True)
        try:
            await original_defaults(self, context_id)
        finally:
            in_declarations.reset(token)

    async def read(self, context_id, question):
        answer = await original_read(self, context_id, question)
        if context_id == target and in_declarations.get() and not entered.is_set():
            entered.set()
            # Model an accepted read that cannot abandon its dependency until
            # its underlying operation returns, even after stop cancellation.
            with anyio.CancelScope(shield=True):
                await release.wait()
            order.append("read-finished")
        return answer

    async def stop(self, context_id):
        try:
            await original_stop(self, context_id)
        finally:
            if context_id == target:
                settled.set()

    monkeypatch.setattr(ContextPluginRuntime, "release_views", release_views)
    monkeypatch.setattr(EventSourceBindingRuntime, "reconcile", defaults)
    monkeypatch.setattr(ContextHostRuntime, "read", read)
    monkeypatch.setattr(ContextObserverSupervisor, "stop", stop)
    parked = execute_python_turn("Park until close.", PARK_PROGRAM)
    async with scripted_inference(tmp_path, monkeypatch, (parked,)) as inference:
        # The sibling opens with its instructions while the Host still runs.
        inference.answer_when("Advance residency after release", "Nothing to do.")
        # The observer's stop gives up on the held read at this bound.
        app = create_test_http_app(tmp_path, shutdown_deadline=5.0)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://perdura.test",
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
            ) as http:
                result = await http.post(
                    "/api/v1/contexts",
                    headers={"Idempotency-Key": "run:delayed-observer"},
                    json={
                        "instructions": "park",
                        "spec": {"model_id": "fake-model", "mcp_servers": []},
                    },
                )
                assert result.status_code == 200, result.text
                owner = ContextId(result.json()["context_id"])
                await wait_for_context_state(
                    state,
                    context_id=str(owner),
                    predicate=_parked,
                    what="the Context creation execution to park",
                )
                target = owner
                revision = (
                    await view_context(state.services.runtime, target)
                ).record.revision
                changed = await http.patch(
                    f"/ui-api/v1/contexts/{target}",
                    headers={"Idempotency-Key": "change:delayed-observer"},
                    json={
                        "expected_revision": revision,
                        "title": "gate the fanout",
                    },
                )
                assert changed.status_code == 200, changed.text
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                revision = (
                    await view_context(state.services.runtime, target)
                ).record.revision
                try:
                    closed = await http.post(
                        f"/api/v1/workspaces/{target}:archive",
                        headers={"Idempotency-Key": "close:delayed-observer"},
                        json={"expected_revision": revision},
                    )
                    assert closed.status_code == 200, closed.text
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await settled.wait()
                finally:
                    release.set()
                sibling = await http.post(
                    "/ui-api/v1/contexts",
                    headers={"Idempotency-Key": "create:after-delayed-observer"},
                    json={
                        "name": "sibling",
                        "instructions": "Advance residency after release",
                    },
                )
                assert sibling.status_code == 200, sibling.text
                await wait_for_context_state(
                    state,
                    context_id=str(target),
                    predicate=lambda snapshot: snapshot.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="closed after observer release",
                )
                assert order.index("read-finished") < order.index("views-released")


@pytest.mark.anyio
async def test_a_closing_context_keeps_its_plugin_configuration_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closing, release, released = anyio.Event(), anyio.Event(), anyio.Event()
    reading = ContextVar("configuration_read", default=False)
    target: ContextId | None = None
    original_release = ContextPluginRuntime.release_views
    original_lineage = ContextRuntimeQueries.lineage_for_held

    async def release_views(self, context_id):
        if context_id != target or released.is_set():
            await original_release(self, context_id)
            return
        closing.set()
        await release.wait()
        await original_release(self, context_id)
        released.set()

    async def lineage(self, state):
        result = await original_lineage(self, state)
        if reading.get() and state.record.context_id == target:
            release.set()
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await released.wait()
        return result

    monkeypatch.setattr(ContextPluginRuntime, "release_views", release_views)
    monkeypatch.setattr(ContextRuntimeQueries, "lineage_for_held", lineage)
    park = execute_python_turn("Park until close.", PARK_PROGRAM)
    async with scripted_inference(tmp_path, monkeypatch, (park,)):
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            created = await host.http.post(
                "/api/v1/contexts",
                headers=headers(
                    "create-configuration-read", "create-configuration-read"
                ),
                json={
                    "instructions": "Park until close",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
            )
            assert created.status_code == 200, created.text
            target = ContextId(created.json()["context_id"])
            await wait_for_context_state(
                state,
                context_id=str(target),
                predicate=_parked,
                what="the Context creation execution to park",
            )
            path = f"/ui-api/v1/contexts/{target}/plugins/email/config"
            before = await host.http.get(path)
            assert before.status_code == 200, before.text
            try:
                archived = await host.http.post(
                    f"/api/v1/workspaces/{target}:archive",
                    headers=headers(
                        "archive-configuration-read", "archive-configuration-read"
                    ),
                    json={"expected_revision": before.json()["revision"]},
                )
                assert archived.status_code == 200, archived.text
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await closing.wait()
                token = reading.set(True)
                try:
                    during_close = await host.http.get(path)
                finally:
                    reading.reset(token)
                assert during_close.status_code == 200, during_close.text
                view = during_close.json()["config"]
                assert view["read_only"] is True
                assert view["local_values"] == before.json()["config"]["local_values"]
            finally:
                release.set()
            await wait_for_context_state(
                state,
                context_id=str(target),
                predicate=lambda snapshot: snapshot.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the Context to close after reading its Plugin configuration",
            )


_WATCH_AND_PARK = f"""from pathlib import Path
(Path(me.workspace) / "inbox").mkdir(exist_ok=True)
await events.subscribe(source=events.source.file.watch(["inbox/*.txt"]))
{PARK_PROGRAM}"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed program creates one workspace folder and subscribes to it; it launches no process and acquires no dependency.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ("prepared", "failed"))
async def test_residency_joins_plugin_preparation_with_a_context_owned_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A restarted Host prepares a watching Context's Plugin view in its residency.

    A person changes the Context meanwhile, without waiting for the view.
    A failed preparation is the Context's diagnostic: the Host and a sibling
    stay available.
    """

    entered, release, diagnosed = anyio.Event(), anyio.Event(), anyio.Event()
    prepared = anyio.Event()
    target: ContextId | None = None
    original_ensure = ContextPluginRuntime.ensure
    original_publish = BindableRuntimeDiagnosticSink.publish

    async def ensure(self, configuration):
        gated = (
            configuration.lineage[-1].context_id == target
            and "._reconcile_watching." in anyio.get_current_task().name
            and not entered.is_set()
        )
        if gated:
            entered.set()
            await release.wait()
            if outcome == "failed":
                raise ValueError("injected Plugin preparation failure")
        await original_ensure(self, configuration)
        if gated:
            prepared.set()

    def publish(self, diagnostic):
        original_publish(self, diagnostic)
        if diagnostic.context_id == target:
            diagnosed.set()

    park = execute_python_turn("Watch the inbox and park.", _WATCH_AND_PARK)
    async with scripted_inference(tmp_path, monkeypatch, (park,)):
        async with open_lane_host(tmp_path) as host:
            created = await host.http.post(
                "/api/v1/contexts",
                headers=headers("run:observer-preparation", "run:observer-preparation"),
                json={
                    "instructions": "park",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            watching = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(owner),
                predicate=_parked,
                what="the Context to hold its watch and park",
            )
            (watched,) = watching.code_run_ends
            assert watched.traceback is None, watched.traceback
            assert watching.subscriptions

        # The restarted Host holds no Plugin view: its residency prepares one.
        monkeypatch.setattr(ContextPluginRuntime, "ensure", ensure)
        monkeypatch.setattr(BindableRuntimeDiagnosticSink, "publish", publish)
        target = owner
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            try:
                revision = (
                    await view_context(state.services.runtime, target)
                ).record.revision
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                    # The view is being built: a person's change is not held back.
                    changed = await host.http.patch(
                        f"/ui-api/v1/contexts/{target}",
                        headers=headers(
                            "change:observer-preparation", "change:observer-preparation"
                        ),
                        json={
                            "expected_revision": revision,
                            "title": "prepare declarations",
                        },
                    )
                    assert changed.status_code == 200, changed.text
                    assert not prepared.is_set()
                    assert not diagnosed.is_set()
                release.set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    if outcome == "failed":
                        await diagnosed.wait()
                    else:
                        await prepared.wait()
                sibling = await host.http.post(
                    "/ui-api/v1/contexts",
                    headers=headers(
                        "create:after-observer-preparation",
                        "create:after-observer-preparation",
                    ),
                    # Name only: instructions would start work that asks the
                    # provider for a turn this script does not hold.
                    json={"name": "sibling"},
                )
                assert sibling.status_code == 200, sibling.text
            finally:
                release.set()
