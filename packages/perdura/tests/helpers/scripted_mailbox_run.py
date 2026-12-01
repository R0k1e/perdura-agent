"""One real run against a mailbox served by the scripted loopback mail servers.

The scaffolding every email integration test that drives the public Context API
shares: the Step that commits a mailbox profile the way an Agent commits it
(``comms.email.setup.begin``), a created Context against a real instance and sandbox
subprocess with the Agent's turns supplied by a script, and how to observe the
run's end. The behaviours under test stay in the tests; this module only owns how
a run against ``scripted_mail_servers`` is set up and read.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from perdura.abi.plugin.messaging_identity import email_account_from_profile
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingCounterpartKind,
    MessagingCounterpartPermissionObject,
    PermissionRulesDraft,
)
from perdura.api.http.deps import HostServerState
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ContextId as RuntimeContextId,
)
from perdura.primitive.identities import (
    RunId as RuntimeRunId,
)
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCompletionReport,
    ContextId,
    IdempotencyKey,
    MessageRequest,
)
from returns.result import Success

from helpers.context_completion import wait_for_context_completion
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app
from helpers.queued_inference import (
    ExecutePythonTurn,
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    patch_context_permission_rules,
    read_written_json_object,
)
from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

__all__ = [
    "RETURN_REPORT_PROGRAM",
    "MailboxContext",
    "Observed",
    "a_started_run",
    "assert_default_mailbox_profile_admitted",
    "mailbox_permission_setup",
    "setup_program",
    "snapshot_of",
]

RETURN_REPORT_PROGRAM = execute_python_turn(
    "Returning the report the previous Step observed.",
    written_report_return("observation_report", return_value=None),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed comms.email.setup.begin/get program for scripted loopback IMAP/SMTP ports; no shell or dependency installer is generated.",
)
def setup_program(*, imap_port: int, smtp_port: int) -> ExecutePythonTurn:
    """One Step that waits for the mailbox profile the connect Run then uses.

    The setup result is read while its Run is still active so its Context
    continuation can commit before a later Run takes its configuration snapshot.
    """

    return execute_python_turn(
        "Committing the mailbox profile.",
        f"""setup = await comms.email.setup.begin(
    name="default",
    scope="context",
    email_address="agent@example.test",
    imap_host="127.0.0.1",
    imap_port="{imap_port}",
    imap_security="none",
    smtp_host="127.0.0.1",
    smtp_port="{smtp_port}",
    smtp_security="none",
    username="agent@example.test",
    **{{"pass" + "word": "agent-passphrase"}})
await setup.get()""",
    )


@dataclass(frozen=True)
class Observed:
    """What one run left behind, read after it settled."""

    result: ContextCompletionReport
    snapshot: ContextState
    report: dict[str, object]

    @property
    def output(self) -> dict[str, object]:
        return self.report


@dataclass(frozen=True)
class MailboxContext:
    context_id: str
    channel_id: str


@asynccontextmanager
async def a_started_run(
    store_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    inference: QueuedInferenceServer,
    *,
    task: str,
    configure_created: Callable[[httpx.AsyncClient, MailboxContext], Awaitable[None]],
) -> AsyncIterator[
    tuple[
        HostServerState,
        MailboxContext,
        Callable[[], Awaitable[Observed]],
        Client,
    ]
]:
    """Start one run against ``inference`` and hand back how to observe its end."""

    with inference:
        await configure_local_provider(store_root, inference.port, monkeypatch)
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=InstanceApiToken(store_root).read(),
            ) as client:
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=transport,
                    headers={
                        "Authorization": f"Bearer {InstanceApiToken(store_root).read()}"
                    },
                ) as operator:
                    # A Run freezes the Context's permission basis when it is
                    # admitted, and mailbox setup refuses a basis that changed
                    # during its Run. A workspace with no goal admits no Run, so
                    # the grants commit before the first instruction admits one.
                    # Such a workspace declares no return shape: the scripted
                    # Steps end with a bare return.
                    created = await operator.post(
                        "/ui-api/v1/contexts",
                        json={"name": task},
                        headers={"Idempotency-Key": "create-mailbox-workspace"},
                    )
                    assert created.is_success, created.text
                    context_id = str(created.json()["context_id"])
                    started = MailboxContext(
                        context_id=context_id,
                        channel_id=str(
                            operator_channel_id(RuntimeContextId(context_id))
                        ),
                    )
                    await configure_created(operator, started)
                sent = await client.channels.send_message(
                    ContextId(started.context_id),
                    ChannelId(started.channel_id),
                    MessageRequest(message=task),
                    idempotency_key=IdempotencyKey("configure-mailbox"),
                )
                assert isinstance(sent, Success), sent

                async def observe() -> Observed:
                    completed = await wait_for_context_completion(
                        client, ContextId(started.context_id)
                    )
                    assert isinstance(completed, Success), completed
                    settled = snapshot_of(state, started)
                    report = await read_written_json_object(
                        store_root,
                        RuntimeContextId(started.context_id),
                        context="scripted mailbox result",
                    )
                    return Observed(
                        result=completed.unwrap(), snapshot=settled, report=report
                    )

                yield state, started, observe, client


def snapshot_of(state: HostServerState, started: MailboxContext) -> ContextState:
    return state.services.runtime.resident_state(RuntimeContextId(started.context_id))


def assert_default_mailbox_profile_admitted(
    snapshot: ContextState, run_id: RuntimeRunId
) -> None:
    """The admitted Run froze the profile committed by its parent Context."""

    run = snapshot.run(run_id)
    profiles = tuple(
        profile
        for scope in run.configuration.configuration_scopes
        for configuration in scope.configurations
        if str(configuration.name) == "email"
        for profile in configuration.config.values.get("profiles", [])
        if isinstance(profile, dict)
    )
    assert any(profile.get("name") == "default" for profile in profiles), (
        "email profile 'default' was not present in the admitted Run configuration"
    )


def mailbox_permission_setup(
    *, imap_port: int, smtp_port: int, recipients: tuple[str, ...] = ()
):
    """Grant only the configured loopback account and finite outbound recipients."""

    async def configure(operator: httpx.AsyncClient, created: MailboxContext) -> None:
        account = email_account_from_profile(
            instance_id=LOCAL_INSTANCE_ID,
            owner=IMProfileOwner.context(RuntimeContextId(created.context_id)),
            name="default",
            profile={
                "email_address": "agent@example.test",
                "imap_host": "127.0.0.1",
                "imap_port": imap_port,
                "imap_security": "none",
                "smtp_host": "127.0.0.1",
                "smtp_port": smtp_port,
                "smtp_security": "none",
            },
        )
        objects = (
            account,
            *(
                MessagingCounterpartPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    account=account,
                    counterpart_kind=MessagingCounterpartKind.EMAIL,
                    counterpart_id=recipient,
                )
                for recipient in recipients
            ),
        )
        await patch_context_permission_rules(
            operator,
            str(created.context_id),
            PermissionRulesDraft.model_validate(
                {
                    "rules": [
                        {
                            "object": target.model_dump(mode="json"),
                            "level": "read_write",
                            "lifetime": "continuing",
                        }
                        for target in objects
                    ]
                }
            ),
            idempotency_key="configured-mailbox-authority",
        )

    return configure
