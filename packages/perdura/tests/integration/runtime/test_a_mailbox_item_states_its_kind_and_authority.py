"""A mailbox row states whether it is a message or a record, and where its content came from.

Three Contexts through the real Host, sandbox and scripted provider. A web request
reads a page from an origin outside the runtime: its rows are records whose
authority is external, and reply on them is refused. An email posted into the
Context's Channel is a message with external authority that can be answered.
Shell output is a record of the runtime. The rendered header the provider
receives and the recorded item meta are both observed.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.scripted_mailbox_run import (
    a_started_run,
    mailbox_permission_setup,
    setup_program,
)
from helpers.tool_sandbox_lane_support import (
    network_endpoint_rule,
)
from helpers.wire_recording_origin import WireRecordingOrigin
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailEvent,
    EmailExecutionOwner,
    email_connection_identity,
)
from perdura.abi.plugin.gateway import GatewayProfile, GatewayProfileId
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.app.gateway_ingress_use_cases import (
    CommunicationIngressService,
    normalize_email_event,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.primitive.identities import ChannelId as KernelChannelId
from perdura.primitive.identities import ContextId as KernelContextId
from perdura.primitive.identities import OccurredAt, OperationId
from perdura.primitive.identities import RunId as KernelRunId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalStatus,
    ContextId,
    IdempotencyKey,
    MessageRequest,
    NetworkNamespace,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.mailbox")

_WEB_RESULT = "plugin.tool-web.tool_result"
_SHELL_RESULT = "plugin.tool-shell.tool_result"
_POSTED = "communication.message_posted"
_READY = "handle.ready"
_HEADER = re.compile(
    r"^# (?P<kind>\S+) name=(?P<name>\S+) authority=(?P<authority>\S+)"
)

_PROBE = """for item in me.mailbox[me.step]:
    try:
        item.reply
        reply_error = None
    except AttributeError as error:
        reply_error = str(error)
    probes.append(
        {
            "name": item.meta["name"],
            "authority": item.meta["authority"],
            "reply_error": reply_error,
        }
    )
"""

_RETURN_REPORT = execute_python_turn(
    "Returning the report the previous Step observed.",
    """return report""",
)


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _rendered_headers(inference: QueuedInferenceServer) -> set[tuple[str, str, str]]:
    """Every (kind, name, authority) header line the provider was sent."""

    headers: set[tuple[str, str, str]] = set()
    for payload in inference.received_payloads:
        for text in _strings(payload):
            for line in text.splitlines():
                match = _HEADER.match(line.strip())
                if match is not None:
                    headers.add((match["kind"], match["name"], match["authority"]))
    return headers


def _origin_permission(origin: WireRecordingOrigin) -> PermissionRulesDraft:
    return PermissionRulesDraft(
        rules=[
            network_endpoint_rule(
                instance_id=str(LOCAL_INSTANCE_ID),
                namespace=NetworkNamespace.TASK,
                host=origin.host,
                port=origin.port,
            )
        ],
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Callers provide the fixed mailbox handle operations of this scenario; dynamic text names handles and reports, not environment or package commands.",
)
def _probing_turns(start_code: str, read_code: str):
    return (
        execute_python_turn("Starting the call and parking on it.", start_code),
        execute_python_turn(
            "Probing the woken mailbox, then reading the result.",
            "probes = []\n" + _PROBE + read_code,
        ),
        execute_python_turn(
            "Probing the result row.",
            _PROBE + 'report = {"probes": probes}',
        ),
        _RETURN_REPORT,
    )


def _probes_named(report: object, name: str) -> list[JsonObject]:
    document = validate_json_object_projection(report, location="mailbox probe report")
    probes = document["probes"]
    assert isinstance(probes, list), report
    return [
        probe
        for probe in probes
        if isinstance(probe, dict) and probe.get("name") == name
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_web_request_result_is_an_external_record_that_cannot_be_answered(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    with WireRecordingOrigin() as origin:
        inference = lane_inference.load(
            _probing_turns(
                f"page = await web.request('GET', {origin.url('/page')!r})\n"
                "await suspend()",
                "body = await page.get()\n",
            )
        )
        result = await host.sdk.contexts.create(
            ContextCreateRequest(
                goal="read one page",
                spec=ContextCreateSpec(
                    model_id=SCRIPTED_MODEL_ID,
                    mcp_servers=(),
                    # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
                ),
            ),
            idempotency_key=IdempotencyKey("run:web-result-is-a-record"),
        )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        host.sdk, ContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is ContextGoalStatus.RETURNED, run.error

    # The only Operation this Run starts is the web request, so every
    # readiness row and every tool-result row it reads is about that page.
    web_rows = [
        *_probes_named(run.output, _READY),
        *_probes_named(run.output, _WEB_RESULT),
    ]
    assert web_rows, run.output
    for probe in web_rows:
        assert probe["authority"] == "external", probe
        refusal = str(probe["reply_error"])
        assert "record" in refusal, probe
        assert str(probe["name"]) in refusal, probe
    web_headers = {
        (kind, authority)
        for kind, name, authority in _rendered_headers(inference)
        if name in {_READY, _WEB_RESULT}
    }
    assert web_headers == {("record", "external")}


@pytest.mark.asyncio(loop_scope="session")
async def test_shell_output_is_a_runtime_record(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    inference = lane_inference.load(
        _probing_turns(
            "session = await shell.new_session()\n"
            "job = await session.spawn(['bash', '-c', 'printf shell-output'])\n"
            "await suspend()",
            "output = await job.get()\nawait session.close()\n",
        )
    )
    result = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="run one command",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID,
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:shell-output-is-a-record"),
    )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        host.sdk, ContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is ContextGoalStatus.RETURNED, run.error

    shell_rows = [
        *_probes_named(run.output, _READY),
        *_probes_named(run.output, _SHELL_RESULT),
    ]
    assert shell_rows, run.output
    assert {probe["authority"] for probe in shell_rows} == {"runtime"}
    shell_headers = {
        (kind, authority)
        for kind, name, authority in _rendered_headers(inference)
        if name in {_READY, _SHELL_RESULT}
    }
    assert shell_headers == {("record", "runtime")}


_REPLY_TEXT = "Answering the correspondent."

_WAIT_FOR_MAIL = execute_python_turn("Waiting for one email.", "await suspend()")

_CORRESPONDENT = "correspondent@example.test"
_GUIDE = (
    f"To answer {_CORRESPONDENT}, open the mail using its folder and IMAP UID, "
    "then await message.reply(body=text)."
)
_INBOUND = (
    f"From: {_CORRESPONDENT}\r\n"
    "To: agent@example.test\r\n"
    "Subject: A question\r\n"
    "Message-ID: <question@example.test>\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n\r\n"
    "Question\r\n"
).encode()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Append a constant return to the fixed loopback mailbox setup with typed IMAP and SMTP ports.",
)
def _configure_mailbox(*, imap_port: int, smtp_port: int):
    setup = setup_program(imap_port=imap_port, smtp_port=smtp_port)
    return execute_python_turn("Saving the mailbox profile.", setup.code + "\nreturn")


_ANSWER_THE_MAIL = execute_python_turn(
    "Trying the Channel reply, then answering the original email.",
    f"""inbound = next(
    item for item in me.mailbox[me.step] if item.meta["name"] == {_POSTED!r}
)
try:
    await inbound.reply("This Channel reply must be refused.")
except Exception as error:
    refusal = str(error)
else:
    raise AssertionError("The Channel accepted an email reply.")
report = {{"authority": inbound.meta["authority"], "refusal": refusal}}
connecting = await comms.email.connect(name="default")
account = await connecting.get()
message = await account.open("INBOX", "1")
await message.reply(body={_REPLY_TEXT!r})
await suspend()""",
)


@pytest.mark.anyio
async def test_an_email_is_an_external_message_that_can_be_answered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        ScriptedIMAPServer(mailbox={1: _INBOUND}, idle_silent=True) as imap,
        ScriptedSMTPServer() as smtp,
    ):
        inference = QueuedInferenceServer(
            (
                _configure_mailbox(imap_port=imap.port, smtp_port=smtp.port),
                _WAIT_FOR_MAIL,
                _ANSWER_THE_MAIL,
                execute_python_turn(
                    "Recording the refusal after delivery.",
                    written_report_return("report", return_value=None),
                ),
            )
        )
        async with a_started_run(
            tmp_path / "email-message-instance",
            monkeypatch,
            inference,
            task="Configure the mailbox.",
            configure_created=mailbox_permission_setup(
                imap_port=imap.port, smtp_port=smtp.port, recipients=(_CORRESPONDENT,)
            ),
        ) as (state, started, observe, client):
            configured = await wait_for_context_completion(
                client, ContextId(started.context_id)
            )
            assert isinstance(configured, Success), configured
            directed = await client.channels.send_message(
                ContextId(started.context_id),
                ChannelId(started.channel_id),
                MessageRequest(message="Wait for one email and answer it."),
                idempotency_key=IdempotencyKey("wait-for-mail"),
            )
            assert isinstance(directed, Success), directed
            await wait_for_context_state(
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.WAITING,
                what="mailbox waiting for incoming message",
            )
            runtime = state.services.plugin_library_runtime
            context_id = KernelContextId(str(started.context_id))
            envelope = normalize_email_event(
                GatewayProfile(
                    profile_id=GatewayProfileId("email:default"),
                    owner=IMProfileOwner.context(context_id),
                    platform="email",
                    connection_name="default",
                ),
                EmailEvent(
                    uidvalidity="1",
                    imap_uid="1",
                    folder="INBOX",
                    subject="A question",
                    sender=EmailAddress(address=_CORRESPONDENT),
                ),
                occurred_at=OccurredAt(runtime.command_time()),
            )
            await CommunicationIngressService(
                runtime, goal_grants=GoalApprovalGrants()
            ).ingest_bound(
                envelope,
                context_id=context_id,
                channel_id=KernelChannelId(str(started.channel_id)),
            )
            await inference.await_script_consumed()
            report = (await observe()).output
            (sent,) = smtp.accepted_messages

    assert report["authority"] == "external"
    assert (
        "This message came by mail. A Channel reply cannot reach its sender, "
        f"so nothing was sent. {_GUIDE}"
    ) in str(report["refusal"])
    assert sent.recipients == (_CORRESPONDENT,)
    assert sent.parsed["In-Reply-To"] == "<question@example.test>"
    assert _REPLY_TEXT.encode() in sent.raw
    assert any(
        _GUIDE in text
        for payload in inference.received_payloads
        for text in _strings(payload)
    )
    posted_headers = {
        (kind, authority)
        for kind, name, authority in _rendered_headers(inference)
        if name == _POSTED
    }
    assert ("message", "external") in posted_headers


@pytest.mark.anyio
async def test_the_same_mail_stays_one_message_after_its_run_lease_rotates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "email-lease-rotation"
    turns = (
        _WAIT_FOR_MAIL,
        execute_python_turn("Accepting the email.", 'return "processed"'),
        _WAIT_FOR_MAIL,
        _WAIT_FOR_MAIL,
        execute_python_turn(
            "Accepting the other Context's email.", 'return "processed independently"'
        ),
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                result = await client.contexts.create(
                    ContextCreateRequest(
                        goal="watch the mailbox",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("mail-lease:first-run"),
                )
                assert isinstance(result, Success), result
                started = result.unwrap()
                parked = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and snapshot.runs[-1].phase is RunPhase.WAITING,
                    what="the initial mailbox execution to wait",
                )
                first_run_id = parked.runs[-1].invocation.run_id
                runtime = state.services.plugin_library_runtime
                context_id = KernelContextId(str(started.context_id))
                channel_id = KernelChannelId(str(started.channel_id))
                profile = GatewayProfile(
                    profile_id=GatewayProfileId("email:stable-account"),
                    owner=IMProfileOwner.instance(),
                    platform="email",
                    connection_name="work",
                )
                event = EmailEvent(
                    uidvalidity="1",
                    imap_uid="7",
                    folder="INBOX",
                    subject="One external email",
                    sender=EmailAddress(address="source@example.test"),
                )

                leases: list[str] = []

                async def deliver(
                    run_id: str,
                    destination_context: KernelContextId = context_id,
                    destination_channel: KernelChannelId = channel_id,
                ) -> None:
                    owner = EmailExecutionOwner(
                        context_id=destination_context, run_id=KernelRunId(run_id)
                    )
                    leases.append(
                        str(
                            email_connection_identity(
                                profile.owner,
                                profile.connection_name,
                                owner,
                                acquisition_id=OperationId(f"email-acquire:{run_id}"),
                            )
                        )
                    )
                    envelope = normalize_email_event(
                        profile,
                        event,
                        occurred_at=OccurredAt(runtime.command_time()),
                    )
                    await CommunicationIngressService(
                        runtime, goal_grants=GoalApprovalGrants()
                    ).ingest_bound(
                        envelope,
                        context_id=destination_context,
                        channel_id=destination_channel,
                        receiving_run_id=owner.run_id,
                    )

                await deliver(str(first_run_id))
                completed = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
                    what="the mailbox Context goal to return",
                )
                completed_run_ids = frozenset(
                    run.invocation.run_id for run in completed.runs
                )
                renewed = await client.channels.send_message(
                    ContextId(started.context_id),
                    started.channel_id,
                    MessageRequest(message="Watch the same mailbox in a new Run."),
                    idempotency_key=IdempotencyKey("mail-lease:renew-watch"),
                )
                assert isinstance(renewed, Success), renewed
                second = await wait_for_context_state(
                    state,
                    context_id=started.context_id,
                    predicate=lambda current: any(
                        run.invocation.run_id not in completed_run_ids
                        and run.phase is RunPhase.WAITING
                        for run in current.runs
                    ),
                    what="the second mailbox Run to wait",
                )
                second_run = next(
                    run
                    for run in second.runs
                    if run.invocation.run_id not in completed_run_ids
                )
                await deliver(str(second_run.invocation.run_id))
                history = await client.channels.list_messages(
                    ContextId(started.context_id), started.channel_id
                )
                assert isinstance(history, Success), history
                snapshot = await runtime.snapshot(context_id)
                observed = [
                    message
                    for message in snapshot.communication.messages
                    if message.content
                    == normalize_email_event(
                        profile,
                        event,
                        occurred_at=OccurredAt(0),
                    ).content
                ]
                assert len(observed) == 1
                assert len(set(leases)) == 2
                assert (
                    snapshot.run(second_run.invocation.run_id).phase is RunPhase.WAITING
                )
                other_result = await client.contexts.create(
                    ContextCreateRequest(
                        goal="independently watch the same account",
                        spec=ContextCreateSpec(
                            model_id=SCRIPTED_MODEL_ID,
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("mail-lease:independent-context"),
                )
                assert isinstance(other_result, Success), other_result
                other = other_result.unwrap()
                other_parked = await wait_for_context_state(
                    state,
                    context_id=other.context_id,
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and snapshot.runs[-1].phase is RunPhase.WAITING,
                    what="the independent mailbox execution to wait",
                )
                other_context = KernelContextId(str(other.context_id))
                await deliver(
                    str(other_parked.runs[-1].invocation.run_id),
                    other_context,
                    KernelChannelId(str(other.channel_id)),
                )
                await wait_for_context_state(
                    state,
                    context_id=other.context_id,
                    predicate=lambda snapshot: snapshot.record.goal_outcome is not None,
                    what="the independent mailbox Context goal to return",
                )
                other_snapshot = await runtime.snapshot(other_context)
                assert [
                    message.message_id
                    for message in other_snapshot.communication.messages
                    if message.content == observed[0].content
                ] == [observed[0].message_id]
                assert other_context != context_id
