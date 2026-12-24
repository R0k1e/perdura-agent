"""A killed namespace writer restores only the Context's committed values."""

from __future__ import annotations

import asyncio
import os
from multiprocessing.connection import Connection
from pathlib import Path

import httpx
import perdura.infra.runtime.sandbox.namespace_generation_store as namespace_store
import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import headers
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    return_expression,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.sandbox.namespace_generation_store import (
    FilesystemNamespaceGenerationStore,
    namespace_generation_dir,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_definitions import SettleCodeRun
from perdura.kernel.context.code_run_state import CodeRunOutcome, inference_public_id
from perdura.kernel.execution.namespace_generation import (
    NamespaceCodeRunOwner,
    NamespaceGenerationManifest,
    NamespaceGenerationOwner,
    NamespaceGenerationRef,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.commands import RecordStepExit
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, MessageId, RunId
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from pydantic import BaseModel, ConfigDict, model_validator
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.namespace")

_SEED = execute_python_turn(
    "Binding the committed namespace.",
    """import os
import sys
from pathlib import Path
# A restored namespace never carries the binder's interpreter state, so the
# reader seeing no marker shows it is a fresh process. PIDs cannot: inside the
# sandbox's private PID namespace every sandbox process has the same one.
sys.namespace_binder_marker = True
reconstruction_log = str(Path(me.agentdir) / "reconstruction-pids.txt")
def restore_reduction():
    with Path(reconstruction_log).open("a") as reconstruction:
        reconstruction.write(f"{os.getpid()}\\n")
    restored = Reduction()
    restored.decoded_pid = os.getpid()
    return restored
class Reduction:
    def __reduce__(self):
        return (restore_reduction, ())
value = Reduction()
bound_pid = os.getpid()
marker = "committed"
shared = [7]
alias = shared
cycle = []
cycle.append(cycle)
report = {"seeded": True}
"""
    + return_expression("report"),
)
# One recorded operation first: a Step that recorded none is judged not to have
# started its code, and is retried as the same Run rather than failed.
_MUTATE = execute_python_turn(
    "Changing the marker before the Host dies.",
    "await me.dashboard.send(text='Changing the marker.')\nmarker = \"new\"",
)
_READ = execute_python_turn(
    "Reading the namespace after the Host restarted.",
    """report = {
    "marker": marker,
    "shared": alias is shared,
    "cycle": cycle[0] is cycle,
    "values": shared,
    "decoded_pid": value.decoded_pid,
    "pid": os.getpid(),
    "bound_pid": bound_pid,
    "fresh_process": not hasattr(__import__("sys"), "namespace_binder_marker"),
    "decoded_pids": [int(pid) for pid in Path(reconstruction_log).read_text().splitlines()],
}
"""
    + written_report_return(),
)


class _NamespaceCut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    host_pid: int
    seed_run_id: RunId
    run_id: RunId | None = None
    code_claim_id: MessageId | None = None
    terminal_message_id: MessageId
    staging_name: str | None = None

    @model_validator(mode="after")
    def _require_one_execution_owner(self) -> _NamespaceCut:
        if (self.run_id is None) == (self.code_claim_id is None):
            raise ValueError("A namespace cut needs exactly one execution owner")
        return self


def _namespace_host_at_cut(root: Path, connection: Connection, cut: str) -> None:
    async def run() -> None:
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with (
                Client.connect(
                    "http://perdura.test",
                    token=http_app_token(app),
                    transport=transport,
                ) as client,
                httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    base_url="http://perdura.test",
                    transport=transport,
                ) as http,
            ):
                seeded = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="seed a namespace before writer death",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("namespace-crash-seed"),
                )
                assert isinstance(seeded, Success), seeded
                created = seeded.unwrap()
                context_id = ContextId(created.context_id)
                snapshot = await wait_for_context_state(
                    host_server_state(app),
                    context_id=str(context_id),
                    predicate=lambda state: run_outcome(state).status
                    is not RunOutcomeStatus.PENDING
                    and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                    what="the seeded Context's Run to settle",
                )
                first = run_outcome(snapshot)
                assert first.status is RunOutcomeStatus.RETURNED
                assert first.output == {"seeded": True}
                (seed,) = snapshot.code_runs.admissions
                seed_run_id = RunId(str(inference_public_id(seed.origin)))
                active: _NamespaceCut | None = None
                original_write = namespace_store.write_new_file
                original_generation = (
                    FilesystemNamespaceGenerationStore.write_generation
                )
                original_submit = ContextSupervisor.submit

                def hold(evidence: _NamespaceCut) -> None:
                    hold_host_at_cut(connection, evidence.model_dump_json().encode())

                def write_lane(path: Path, payload: bytes, *, permissions: int) -> None:
                    original_write(path, payload, permissions=permissions)
                    if (
                        cut == "lane-writing"
                        and active is not None
                        and path.name == "observation.json"
                    ):
                        hold(
                            _NamespaceCut(
                                context_id=active.context_id,
                                host_pid=os.getpid(),
                                seed_run_id=seed_run_id,
                                run_id=active.run_id,
                                code_claim_id=active.code_claim_id,
                                terminal_message_id=active.terminal_message_id,
                                staging_name=path.parent.name,
                            )
                        )

                def write_generation(
                    self: FilesystemNamespaceGenerationStore,
                    context: ContextId,
                    owner: NamespaceGenerationOwner,
                    manifest: NamespaceGenerationManifest,
                    *,
                    base: NamespaceGenerationRef | None = None,
                ) -> NamespaceGenerationRef:
                    nonlocal active
                    if (
                        isinstance(owner, NamespaceCodeRunOwner)
                        and not native_execution()
                    ):
                        return original_generation(
                            self, context, owner, manifest, base=base
                        )
                    # The seed has settled before these hooks are installed.
                    # A native generation names its CodeRun claim; a legacy
                    # generation names the Run that owns its terminal Step.
                    code_claim = (
                        owner.claim_id
                        if isinstance(owner, NamespaceCodeRunOwner)
                        else None
                    )
                    run_id = None if isinstance(owner, NamespaceCodeRunOwner) else owner
                    selected = context == context_id and run_id != seed_run_id
                    if selected:
                        active = _NamespaceCut(
                            context_id=context,
                            host_pid=os.getpid(),
                            seed_run_id=seed_run_id,
                            run_id=run_id,
                            code_claim_id=code_claim,
                            terminal_message_id=manifest.step_terminal_message_id,
                        )
                    reference = original_generation(
                        self, context, owner, manifest, base=base
                    )
                    if selected and cut == "published-before-terminal":
                        assert active is not None
                        hold(active)
                    active = None
                    return reference

                async def submit(
                    self: ContextSupervisor,
                    context: ContextId,
                    command: Command,
                    **arguments,
                ) -> AppendReceipt:
                    receipt = await original_submit(self, context, command, **arguments)
                    data = command.data
                    if (
                        cut == "after-terminal"
                        and isinstance(data, RecordStepExit)
                        and data.context_id == context_id
                        and data.run_id != seed_run_id
                        and data.terminal.namespace_manifest_sha256 is not None
                    ):
                        hold(
                            _NamespaceCut(
                                context_id=context_id,
                                host_pid=os.getpid(),
                                seed_run_id=seed_run_id,
                                run_id=data.run_id,
                                terminal_message_id=data.message_id,
                            )
                        )
                    if (
                        cut == "after-terminal"
                        and native_execution()
                        and isinstance(data, SettleCodeRun)
                        and context == context_id
                        and data.settlement.namespace_commit is not None
                    ):
                        hold(
                            _NamespaceCut(
                                context_id=context_id,
                                host_pid=os.getpid(),
                                seed_run_id=seed_run_id,
                                code_claim_id=data.settlement.claim.claim_id,
                                terminal_message_id=data.message_id,
                            )
                        )
                    return receipt

                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(namespace_store, "write_new_file", write_lane)
                    patch.setattr(
                        FilesystemNamespaceGenerationStore,
                        "write_generation",
                        write_generation,
                    )
                    patch.setattr(ContextSupervisor, "submit", submit)
                    channel_id = operator_channel_id(context_id)
                    response = await http.post(
                        f"/api/v1/contexts/{context_id}/channels/{channel_id}/messages",
                        json={"message": "Change the marker and then report it."},
                        headers=headers(
                            "namespace-crash-follow-up", "namespace-crash-follow-up"
                        ),
                    )
                    assert response.status_code == 200, response.text
                    await asyncio.Event().wait()

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cut", ["lane-writing", "published-before-terminal", "after-terminal"]
)
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The fixed namespace scripts write local fixture observations and the existing crash helper launches a prepared Host at three named persistence cuts; no dependencies are acquired.",
)
async def test_a_killed_namespace_writer_restores_only_committed_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root, monkeypatch, (_SEED, _MUTATE, _READ)
    ) as inference:
        evidence = _NamespaceCut.model_validate_json(
            await kill_host_at_cut(_namespace_host_at_cut, root, cut)
        )
        published = namespace_generation_dir(
            root, evidence.context_id, evidence.terminal_message_id
        )
        assert published.is_dir() == (cut != "lane-writing")
        staging = (
            None
            if evidence.staging_name is None
            else published.parent / evidence.staging_name
        )
        if staging is not None:
            assert staging.is_dir()
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            async with (
                httpx.AsyncClient(
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                    base_url="http://perdura.test",
                    transport=httpx.ASGITransport(app=app),
                ) as http,
            ):
                reopened = await http.get(f"/ui-api/v1/contexts/{evidence.context_id}")
                assert reopened.status_code == 200, reopened.text
                if native_execution():
                    claim_id = evidence.code_claim_id
                    assert claim_id is not None
                    snapshot = await wait_for_context_state(
                        host_server_state(app),
                        context_id=evidence.context_id,
                        predicate=lambda state: any(
                            item.claim.claim_id == claim_id
                            for item in state.code_runs.settled
                        )
                        and inference.unserved_turns == 0
                        and run_outcome(state).status is RunOutcomeStatus.RETURNED
                        and all(run.phase in SETTLED_RUN_PHASES for run in state.runs),
                        what="the interrupted CodeRun and recovery inference to settle",
                    )
                else:
                    old_run_id = evidence.run_id
                    assert old_run_id is not None
                    snapshot = await wait_for_context_state(
                        host_server_state(app),
                        context_id=evidence.context_id,
                        predicate=lambda state: run_by_id(state, old_run_id).phase
                        in SETTLED_RUN_PHASES
                        and any(
                            run.invocation.run_id != evidence.seed_run_id
                            and (run.invocation.run_id == old_run_id)
                            == (cut == "after-terminal")
                            and run.phase is RunPhase.SUCCEEDED
                            for run in state.runs
                        ),
                        what="a fresh namespace recovery execution to settle",
                    )
                # A kill after a committed settlement preserves that generation;
                # the in-flight writer has no committed generation before it.
                # The legacy Run may continue or need a successor, while a
                # native interruption ends the individual CodeRun.
                between_steps = cut == "after-terminal"
                result = run_outcome(snapshot)
                assert result.status is RunOutcomeStatus.RETURNED
                assert result.output is True
                report = await read_written_json_object(
                    root, evidence.context_id, context="the recovered namespace report"
                )
                assert report == {
                    "marker": "new" if cut == "after-terminal" else "committed",
                    "shared": True,
                    "cycle": True,
                    "values": [7],
                    "decoded_pid": report["pid"],
                    "pid": report["pid"],
                    "bound_pid": report["bound_pid"],
                    "fresh_process": True,
                    "decoded_pids": report["decoded_pids"],
                }
                decoded_pids = report["decoded_pids"]
                assert isinstance(decoded_pids, list)
                assert decoded_pids
                assert all(
                    pid not in {os.getpid(), evidence.host_pid} for pid in decoded_pids
                )
                assert report["pid"] != os.getpid()
                if native_execution():
                    (interrupted_code,) = (
                        item
                        for item in snapshot.code_runs.settled
                        if item.claim.claim_id == evidence.code_claim_id
                    )
                    assert interrupted_code.outcome is (
                        CodeRunOutcome.SUCCEEDED
                        if between_steps
                        else CodeRunOutcome.INTERRUPTED
                    )
                    assert (
                        interrupted_code.namespace_commit is not None
                    ) == between_steps
                    if interrupted_code.namespace_commit is not None:
                        assert (
                            interrupted_code.namespace_commit.generation.step_terminal_message_id
                            == evidence.terminal_message_id
                        )
                    assert len(snapshot.code_runs.records) == 3
                else:
                    assert evidence.run_id is not None
                    assert len(snapshot.steps_of(evidence.run_id)) == (
                        2 if between_steps else 1
                    )
                    if between_steps:
                        assert {run.invocation.run_id for run in snapshot.runs} == {
                            evidence.seed_run_id,
                            evidence.run_id,
                        }
                    interrupted = snapshot.steps_of(evidence.run_id)[0]
                    assert interrupted.terminal is not None
                    assert (
                        interrupted.terminal.namespace_manifest_sha256 is not None
                    ) == (cut == "after-terminal")
                if cut != "after-terminal":
                    assert not published.exists()
                if staging is not None:
                    assert not staging.exists()
        assert inference.request_count == 3 + 2 * int(native_execution())
        assert inference.exhausted_requests == 0
