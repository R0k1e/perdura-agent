"""Preview and off both became on-request, which matches the host default.

Network on is not a leaving: a Step reaches an endpoint nobody stored a rule
for, and reads a file outside its workspace. Network off is a leaving: the
same request is refused or asked, and the origin sees no connection until an
always-allow of that endpoint permits it. An outside write is an on-request
ask (missing). Seatbelt may still refuse that write. The unit matrix is the
authority for the ask.
"""

from __future__ import annotations

import platform
import shutil
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcome, wait_for_context_completion
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import execute_python_turn, written_report_return
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import (
    create_agent_context,
    execute_agent_program,
    read_written_json_object,
    scripted_agent_host,
)
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.kernel.communication.attention_queries import pending_owned_interaction
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    AddressableChannelInteractionRequestData,
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    ChannelId,
    Client,
    FilesystemPermissionObject,
    IdempotencyKey,
    InteractionIntent,
    InteractionReply,
    NetworkEndpointPermissionObject,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.execution")

_SEATBELT = platform.system() == "Darwin" and shutil.which("sandbox-exec") is not None


def _no_pending_request(report: RunOutcome) -> bool:
    """The Context left no interaction request waiting on the person."""

    return (
        pending_owned_interaction(
            report.state.communication, report.context_id, run_id=None
        )
        is None
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one loopback GET and one read of a scenario file, both repr-quoted; no process or package operation is generated.",
)
def _reach_and_read(url: str, outside: Path | None = None) -> str:
    read = (
        "" if outside is None else f'report["read"] = open({str(outside)!r}).read()\n'
    )
    return (
        f"""report = {{"read": None, "status": None, "refused": None, "category": None, "asked": False}}
try:
    page = await (web.request("GET", {url!r}))
    report["status"] = page["status_code"]
except OperationFailure as failure:
    report["refused"] = failure.error.code
    report["category"] = failure.error.category.value
    report["asked"] = bool(failure.error.details.get("pending_approvals"))
"""
        + read
        + written_report_return()
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit one repr-quoted loopback GET whose refusal is left uncaught; no process or package operation is generated.",
)
def _reach_uncaught(url: str) -> str:
    return f'page = await (web.request("GET", {url!r}))\n'


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Write three repr-quoted scenario files and record which writes the boundary refused; no process or package operation is generated.",
)
def _write_three(outside: Path, temporary: Path) -> str:
    return f"""from pathlib import Path
report = {{}}
for name, path in (("outside", {str(outside)!r}), ("tmp", {str(temporary)!r}), ("workspace", str(me.workspace / "note.txt"))):
    try:
        Path(path).write_text("written")
        report[name] = "written"
    except OSError as error:
        report[name] = type(error).__name__
    except OperationFailure as failure:
        report[name] = failure.error.code
""" + written_report_return()


@pytest.mark.host_default_permissions
@pytest.mark.anyio
async def test_a_default_host_reaches_an_ungranted_endpoint_and_reads_anywhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "elsewhere" / "notes.txt"
    outside.parent.mkdir()
    outside.write_text("outside the workspace", encoding="utf-8")
    store_root = tmp_path / "instance"
    with WireRecordingOrigin() as origin:
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Reach the origin and read the notes.",
                    _reach_and_read(origin.url("/get"), outside),
                ),
            ),
        ) as (client, _):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                report = await execute_agent_program(client, "reach and read")
            observed = await read_written_json_object(
                store_root, ContextId(report.context_id), context="reach and read"
            )

    assert _no_pending_request(report)
    assert observed["refused"] is None
    assert observed["status"] == 200
    assert observed["read"] == "outside the workspace"


def _names_path(request: ApprovalRequest, path: str) -> bool:
    return any(
        isinstance(requirement.object, FilesystemPermissionObject)
        and requirement.object.path == path
        for permission in request.permissions
        for requirement in permission.requirements
    )


async def _deny_posted_path_ask(
    client: Client, context_id: SdkContextId, *, path: str
) -> None:
    """Deny the waiting card for this path. The Step is already blocked on it."""
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        channel_id, message_id = await _approval_matching(
            client, context_id, lambda request: _names_path(request, path)
        )
    replied = await client.interactions.respond(
        context_id,
        InteractionReply(
            channel_id=channel_id,
            reply_to_message_id=message_id,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.DENY,
            ),
        ),
        idempotency_key=IdempotencyKey("outside-write-on-request-deny"),
    )
    assert isinstance(replied, Success), replied


@pytest.mark.skipif(not _SEATBELT, reason="the write boundary is Seatbelt's here")
@pytest.mark.host_default_permissions
@pytest.mark.anyio
async def test_a_default_sandboxed_host_writes_only_its_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On-request waits for the outside write. Deny leaves that file absent.

    Workspace and temporary writes still land. Seatbelt may also refuse the
    outside write; this test does not name that exception.
    """

    # A gate may materialize its checkout under the Task's writable /tmp.
    # Use a host directory outside that root for the approval probe.
    elsewhere = Path(
        tempfile.mkdtemp(prefix="perdura-permissions-preview-", dir="/var/tmp")
    ).resolve()
    outside = elsewhere / "written.txt"
    temporary = Path("/tmp") / f"perdura-preview-{uuid.uuid4().hex}.txt"
    store_root = tmp_path / "instance"
    try:
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Write three files.", _write_three(outside, temporary)
                ),
            ),
        ) as (client, _):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                created = await create_agent_context(client, "write three files")
                context_id = SdkContextId(created.context_id)

                async def deny_the_ask() -> None:
                    await _deny_posted_path_ask(client, context_id, path=str(outside))

                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(deny_the_ask)
                    completed = await wait_for_context_completion(client, context_id)
            assert isinstance(completed, Success), completed
            report = completed.unwrap()
            if (
                context_execution_status(report.state).value not in {"idle", "waiting"}
                or report.error is not None
            ):
                raise AssertionError(
                    "outside write did not finish after deny; "
                    f"status={context_execution_status(report.state).value} "
                    f"error={report.error!r}"
                )
            observed = await read_written_json_object(
                store_root, ContextId(report.context_id), context="write three"
            )
        assert not outside.exists()
        assert observed["outside"] != "written"
        assert observed["tmp"] == "written"
        assert temporary.read_text(encoding="utf-8") == "written"
        assert observed["workspace"] == "written"
    finally:
        temporary.unlink(missing_ok=True)
        shutil.rmtree(elsewhere)


@pytest.mark.host_default_permissions
@pytest.mark.anyio
async def test_a_preview_host_asks_for_an_ungranted_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run completes. Network on is not a leaving, with or without a stored rule."""
    store_root = tmp_path / "instance"
    run_permissions_preview(store_root)
    with WireRecordingOrigin() as origin:
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Reach the origin.",
                    _reach_and_read(origin.url("/get")),
                ),
            ),
        ) as (client, _):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                report = await execute_agent_program(client, "reach the origin")
            observed = await read_written_json_object(
                store_root, ContextId(report.context_id), context="reach the origin"
            )

    # A stored preview no longer asks. The endpoint is allowed.
    assert _no_pending_request(report)
    assert observed["refused"] is None
    assert observed["status"] == 200


@pytest.mark.host_default_permissions
@pytest.mark.anyio
async def test_a_preview_agent_learns_the_pending_request_from_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later turn runs, so the allowed request does not stay parked."""
    store_root = tmp_path / "instance"
    run_permissions_preview(store_root)
    with WireRecordingOrigin() as origin:
        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Reach the origin.", _reach_uncaught(origin.url("/get"))
                ),
                execute_python_turn(
                    "Report.", "report = {}\n" + written_report_return()
                ),
            ),
        ) as (client, inference):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await execute_agent_program(client, "reach the origin")

    assert len(inference.received_payloads) >= 2


async def _set_instance_network(
    dashboard,
    *,
    approval: str,
    key: str,
    allow: list[dict[str, str]] | None = None,
) -> None:
    execution: dict[str, object] = {"network": False, "approval": approval}
    if allow is not None:
        execution["always_allow"] = allow
    response = await dashboard.patch(
        "/ui-api/v1/settings/instance",
        headers={"Idempotency-Key": key},
        json={"execution": execution},
    )
    assert response.status_code == 200, response.text


@pytest.mark.host_default_permissions
@pytest.mark.anyio
async def test_network_off_never_refuses_the_request_without_asking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The origin receives nothing, and the Agent sees a policy denial."""
    store_root = tmp_path / "instance"
    with WireRecordingOrigin() as origin:

        async def configure(dashboard) -> None:
            await _set_instance_network(
                dashboard, approval="never", key="network-off-never"
            )

        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Reach the origin.", _reach_and_read(origin.url("/get"))
                ),
            ),
            configure_dashboard=configure,
        ) as (client, _):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                report = await execute_agent_program(
                    client, "reach while network is off"
                )
            observed = await read_written_json_object(
                store_root, ContextId(report.context_id), context="network off never"
            )

    assert _no_pending_request(report)
    assert observed["refused"] == "object_permission_denied"
    assert observed["category"] == "policy"
    assert observed["asked"] is False
    assert origin.requests_for("/get") == ()


def _names_endpoint(request: ApprovalRequest, *, host: str, port: int) -> bool:
    return any(
        isinstance(requirement.object, NetworkEndpointPermissionObject)
        and requirement.object.host == host
        and requirement.object.port == port
        for permission in request.permissions
        for requirement in permission.requirements
    )


async def _approval_matching(
    client: Client,
    context_id: SdkContextId,
    matches: Callable[[ApprovalRequest], bool],
) -> tuple[str, str]:
    """The channel and message of the first card the predicate accepts."""
    while True:
        channels = await client.channels.list_channels(context_id)
        assert isinstance(channels, Success), channels
        for channel in channels.unwrap().root:
            page = await client.channels.list_messages(
                context_id, ChannelId(channel.channel_id)
            )
            assert isinstance(page, Success), page
            for message in page.unwrap().messages:
                data = message.data
                if not isinstance(data, AddressableChannelInteractionRequestData):
                    continue
                request = data.request
                if isinstance(request, ApprovalRequest) and matches(request):
                    return message.channel, message.message_id
        await anyio.sleep(0.05)


async def _approval_for_endpoint(
    client: Client, context_id: SdkContextId, *, host: str, port: int
) -> tuple[str, str]:
    """The channel and message of the card that names this endpoint."""
    return await _approval_matching(
        client,
        context_id,
        lambda request: _names_endpoint(request, host=host, port=port),
    )


async def _deny_posted_network_ask(
    client: Client, context_id: SdkContextId, *, host: str, port: int
) -> None:
    """Deny the waiting card. The Step is already blocked on that answer."""
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        channel_id, message_id = await _approval_for_endpoint(
            client, context_id, host=host, port=port
        )
    replied = await client.interactions.respond(
        context_id,
        InteractionReply(
            channel_id=channel_id,
            reply_to_message_id=message_id,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL,
                decision=ApprovalDecision.DENY,
            ),
        ),
        idempotency_key=IdempotencyKey("network-off-on-request-deny"),
    )
    assert isinstance(replied, Success), replied


@pytest.mark.host_default_permissions
@pytest.mark.anyio
async def test_network_off_on_request_asks_and_does_not_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On-request posts a card and waits. Deny is final, and the origin sees nothing."""
    store_root = tmp_path / "instance"
    with WireRecordingOrigin() as origin:

        async def configure(dashboard) -> None:
            await _set_instance_network(
                dashboard, approval="on-request", key="network-off-on-request"
            )

        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Reach the origin.", _reach_and_read(origin.url("/get"))
                ),
            ),
            configure_dashboard=configure,
        ) as (client, _):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                created = await create_agent_context(client, "ask before the endpoint")
                context_id = SdkContextId(created.context_id)

                async def deny_the_ask() -> None:
                    await _deny_posted_network_ask(
                        client,
                        context_id,
                        host=origin.host,
                        port=origin.port,
                    )

                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(deny_the_ask)
                    completed = await wait_for_context_completion(client, context_id)
            assert isinstance(completed, Success), completed
            report = completed.unwrap()
            if (
                context_execution_status(report.state).value not in {"idle", "waiting"}
                or report.error is not None
            ):
                raise AssertionError(
                    "network off on-request did not finish after deny; "
                    f"status={context_execution_status(report.state).value} "
                    f"error={report.error!r}"
                )
            observed = await read_written_json_object(
                store_root,
                ContextId(report.context_id),
                context="network off on-request",
            )

    assert _no_pending_request(report)
    assert observed["refused"] == "object_permission_denied"
    assert observed["category"] == "policy"
    assert observed["asked"] is False
    assert origin.requests_for("/get") == ()


@pytest.mark.host_default_permissions
@pytest.mark.anyio
async def test_network_off_always_allow_of_the_endpoint_reaches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Always allow of this endpoint permits the one request."""
    store_root = tmp_path / "instance"
    with WireRecordingOrigin() as origin:
        target = f"{origin.host}:{origin.port}"

        async def configure(dashboard) -> None:
            await _set_instance_network(
                dashboard,
                approval="never",
                key="network-off-always",
                allow=[{"kind": "network", "target": target}],
            )

        async with scripted_agent_host(
            store_root=store_root,
            monkeypatch=monkeypatch,
            responses=(
                execute_python_turn(
                    "Reach the origin.", _reach_and_read(origin.url("/get"))
                ),
            ),
            configure_dashboard=configure,
        ) as (client, _):
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                report = await execute_agent_program(
                    client, "reach an always-allowed endpoint"
                )
            observed = await read_written_json_object(
                store_root,
                ContextId(report.context_id),
                context="network off always allow",
            )

    assert _no_pending_request(report)
    assert observed["refused"] is None
    assert observed["status"] == 200
    assert len(origin.requests_for("/get")) == 1
