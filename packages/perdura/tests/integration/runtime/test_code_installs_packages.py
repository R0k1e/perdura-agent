"""Native code uses me.packages under its request's flags.

A CodeRun lists its environment's packages on any Host. The two install
cases run in the hosted installation selection: a CodeRun installs a local
wheel it builds itself, so no package index is used, and the next CodeRun of
the same Agent imports it; a request whose sandbox is read-only cannot install.
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    scripted_inference,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.contracts.public.context_creation import (
    ContextCreateRequest,
    ContextCreateSpec,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.sdk import IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.namespace")]

_WHEEL = """import base64, hashlib, io, zipfile
from pathlib import Path

def digest(data):
    encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode()
    return "sha256=" + encoded.rstrip("=")

info = "ledgerprobe-1.0.0.dist-info"
members = {
    "ledgerprobe/__init__.py": b"VALUE = 'installed'\\n",
    f"{info}/METADATA": b"Metadata-Version: 2.1\\nName: ledgerprobe\\nVersion: 1.0.0\\n",
    f"{info}/WHEEL": b"Wheel-Version: 1.0\\nGenerator: probe\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
}
record = [f"{name},{digest(data)},{len(data)}" for name, data in members.items()]
members[f"{info}/RECORD"] = ("\\n".join([*record, f"{info}/RECORD,,"]) + "\\n").encode()
buffer = io.BytesIO()
with zipfile.ZipFile(buffer, "w") as archive:
    for name, data in members.items():
        archive.writestr(name, data)
# The private agent directory is writable even with a read-only sandbox.
# The install itself is the effect the read-only case must refuse.
wheel = Path(me.agentdir) / "ledgerprobe-1.0.0-py3-none-any.whl"
wheel.write_bytes(buffer.getvalue())
"""

_INSTALL = (
    _WHEEL
    + """installed = await me.packages.install(str(wheel))
sorted(installed)"""
)

_TRY_INSTALL = (
    _WHEEL
    + """import importlib.util
try:
    await me.packages.install(str(wheel))
    refused = False
except (OperationFailed, PermissionError):
    refused = True
[refused, importlib.util.find_spec("ledgerprobe") is None]"""
)


@pytest.fixture(autouse=True)
def native_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")


async def _values(host: LaneHost, context: str, count: int) -> list[str | None]:
    state = await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda current: len(current.code_runs.settled) >= count
        and all(run.phase in SETTLED_RUN_PHASES for run in current.runs),
        what=f"{count} CodeRuns to end",
    )
    for ended in state.code_runs.settled:
        assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
    return [ended.value_excerpt for ended in state.code_runs.settled]


async def test_code_lists_the_packages_of_its_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn(
            "List the packages.",
            "listed = await me.packages.list()\n"
            "['me.packages' in str(await man('me')), sorted(listed)]",
        ),
        "Listed.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "List the packages")
            values = await _values(host, context, 1)
    assert values == ["[True, ['stderr', 'stdout', 'warning']]"], values


@pytest.mark.environment_install
async def test_a_package_one_code_run_installs_is_importable_by_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = (
        code_tool_turn("Install the ledger probe.", _INSTALL),
        "Installed.",
        code_tool_turn(
            "Use it.",
            "import ledgerprobe\n['me.packages' in str(await man('me')), ledgerprobe.VALUE]",
        ),
        "It works.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await converse(host, context, "Install the probe")
            await converse(host, context, "Use the probe")
            values = await _values(host, context, 2)
    assert values[0] == "['stderr', 'stdout', 'warning']"
    assert values[1] == "[True, 'installed']"


@pytest.fixture
def folder() -> Iterator[Path]:
    """A workspace folder outside the temporary directories every sandbox may write."""

    with tempfile.TemporaryDirectory(
        prefix="perdura-package-flags-", dir="/var/tmp"
    ) as directory:
        yield Path(directory)


@pytest.mark.environment_install
async def test_a_read_only_request_cannot_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: Path
) -> None:
    script = (
        code_tool_turn("Try to install the ledger probe.", _TRY_INSTALL),
        "Refused.",
    )
    async with scripted_inference(tmp_path, monkeypatch, script):
        async with open_lane_host(tmp_path) as host:
            changed = await host.http.patch(
                "/ui-api/v1/settings/instance",
                json={"execution": {"sandbox": "workspace-write", "approval": "never"}},
                headers=headers("instance-policy", "instance-policy"),
            )
            assert changed.status_code == 200, changed.text
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Install the probe",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=(),
                        folder=str(folder),
                        sandbox=SandboxMode.READ_ONLY,
                        approval=ApprovalPolicy.NEVER,
                    ),
                ),
                idempotency_key=IdempotencyKey("read-only-install"),
            )
            assert isinstance(created, Success), created
            values = await _values(host, str(created.unwrap().context_id), 1)
    assert values == ["[True, True]"], values
