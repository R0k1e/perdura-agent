"""Code runs under the security flags of the request that started it.

An operator can state a sandbox for one new Agent's opening request. Code that
request submits may write where that sandbox allows, whatever the Instance's
own setting is, also once the request goes on after its context was full. The
next request runs under the Instance's setting again.
"""

import json
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRefusal,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.sdk import IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_OVERFLOW = ProviderRefusal(
    status=400,
    body={
        "error": {
            "message": "This model's maximum context length was exceeded",
            "type": "invalid_request_error",
            "code": "context_length_exceeded",
        }
    },
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a fixed file name is quoted into a fixed write attempt; no process or installer is generated.",
)
def _write(name: str) -> str:
    return f"""from pathlib import Path
try:
    Path({name!r}).write_text("written", encoding="utf-8")
    refused = False
except (OperationFailed, PermissionError):
    refused = True
refused"""


async def _settled(host: LaneHost, context_id: str, count: int) -> str | None:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda current: len(current.code_runs.settled) >= count
        and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
        what=f"CodeRun {count} and its request to end",
    )
    ended = state.code_runs.settled[count - 1]
    assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return ended.value_excerpt


def _states_refused(payload: object) -> bool:
    """Whether the request tells the model its code may not write its folder."""

    text = json.dumps(payload)
    stated = text[text.index("# write: ") :].partition("\\n")[0]
    return "me.workspace allowed" not in stated


async def _request(
    host: LaneHost, folder: Path, instance_sandbox: str, requested: SandboxMode | None
) -> str:
    """Create an Agent whose opening request states this sandbox."""

    changed = await host.http.patch(
        "/ui-api/v1/settings/instance",
        json={"execution": {"sandbox": instance_sandbox, "approval": "never"}},
        headers=headers("instance-policy", "instance-policy"),
    )
    assert changed.status_code == 200, changed.text
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Write the effect file",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
                folder=str(folder),
                sandbox=requested,
                approval=ApprovalPolicy.NEVER,
            ),
        ),
        idempotency_key=IdempotencyKey("operator-flags"),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


@pytest.fixture
def folder() -> Iterator[Path]:
    """A workspace folder outside the temporary directories every sandbox may write."""

    with tempfile.TemporaryDirectory(
        prefix="perdura-request-flags-", dir="/var/tmp"
    ) as directory:
        yield Path(directory)


@pytest.mark.parametrize(
    ("instance_sandbox", "requested", "refused", "later_refused"),
    [
        pytest.param(
            "workspace-write", SandboxMode.READ_ONLY, True, False, id="narrowed"
        ),
        pytest.param(
            "read-only", SandboxMode.WORKSPACE_WRITE, False, True, id="widened"
        ),
        pytest.param("read-only", None, True, True, id="unstated"),
    ],
)
async def test_the_sandbox_of_a_request_bounds_its_code(
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_sandbox: str,
    requested: SandboxMode | None,
    refused: bool,
    later_refused: bool,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                execute_python_turn("Write it.", _write("first.txt")),
                "Noted.",
                execute_python_turn("Again.", _write("later.txt")),
                "Noted.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        context_id = await _request(host, folder, instance_sandbox, requested)
        assert await _settled(host, context_id, 1) == str(refused)
        assert (folder / "first.txt").exists() is not refused
        await post_directed_message(host, context_id, "Write another file")
        assert await _settled(host, context_id, 2) == str(later_refused)
        assert (folder / "later.txt").exists() is not later_refused
        # Each request states what its own code met.
        assert [_states_refused(item) for item in inference.received_payloads] == [
            refused,
            refused,
            later_refused,
            later_refused,
        ]


@pytest.mark.parametrize(
    ("instance_sandbox", "requested", "refused"),
    [
        pytest.param("workspace-write", SandboxMode.READ_ONLY, True, id="narrowed"),
        pytest.param("read-only", SandboxMode.WORKSPACE_WRITE, False, id="widened"),
    ],
)
async def test_a_request_keeps_its_sandbox_after_its_context_was_full(
    tmp_path: Path,
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    instance_sandbox: str,
    requested: SandboxMode,
    refused: bool,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    async with (
        scripted_inference(
            root,
            monkeypatch,
            (
                execute_python_turn("Write it.", _write("first.txt")),
                _OVERFLOW,
                "Maintained.",
                execute_python_turn("Go on.", _write("continued.txt")),
                "Noted.",
            ),
        ) as inference,
        open_lane_host(root) as host,
    ):
        context_id = await _request(host, folder, instance_sandbox, requested)
        continued = await _settled(host, context_id, 2)
        state = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda current: len(current.runs) == 3,
            what="the full inference, its Maintenance and the one that goes on",
        )
        assert [is_idle_maintenance(run.invocation) for run in state.runs] == [
            False,
            True,
            False,
        ]
        assert continued == str(refused)
        assert (folder / "first.txt").exists() is not refused
        assert (folder / "continued.txt").exists() is not refused
        assert _states_refused(inference.received_payloads[3]) is refused
