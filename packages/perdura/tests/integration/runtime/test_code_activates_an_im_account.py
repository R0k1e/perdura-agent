"""Native activation waits for the same durable greeting and exact first sender."""

from __future__ import annotations

import threading
from pathlib import Path

import anyio
import pytest
from helpers.context_store import open_context_store
from helpers.context_view import ContextView
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.im_activation import SCANNER_OPEN_ID, FeishuDouble, install_feishu_doubles
from helpers.queued_inference import (
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    code_tool_turn,
    configure_local_provider,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.plugin.gateway import (
    IMAccountPermissionIdentity,
    IMChatType,
    IMDirectConversation,
    IMEvent,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import TextMessageContent
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.operation.outbound_rows import (
    Activation,
    activation_awaiting_person,
    latest_activation,
)
from perdura.primitive.identities import ChannelId, ContextId

pytestmark = pytest.mark.anyio

_BEGIN = """setup = comms.feishu.setup.begin(name="work", scope="context")
challenge = await setup
settled = setup.settle()
challenge["status"]"""

_ACTIVATE = """profile = next(p for p in await comms.list_configured() if p.name == "work")
activation = profile.activate_for_context(greeting="Connection ready.")
outcome = await activation
assert await activation == outcome
[outcome["status"], outcome["attached_session_id"], outcome["verification_delivered"]]"""


_ACTIVATE_UNANSWERED = """profile = next(p for p in await comms.list_configured() if p.name == "work")
try:
    ended = await profile.activate_for_context(greeting="Connection ready.")
except Exception as error:
    ended = [type(error).__name__, str(error), error.error.details["next_action"]]
ended"""


class _ActivationInference(QueuedInferenceServer):
    def _answer_outside_the_script(self, request: ProviderRequest) -> ScriptedTurn:
        response = super()._answer_outside_the_script(request)
        return response if response is not None else "I will wait for the account."


async def _unsupported_first_send(
    self: FeishuDouble, person: str, text: str, *, idempotency_key: str = ""
) -> IMDirectConversation | None:
    self.greeted.append(person)
    self.greeting_texts.append(text)
    self.send_entered.set()
    return None


async def _silent_first_send(
    self: FeishuDouble, person: str, text: str, *, idempotency_key: str = ""
) -> IMDirectConversation | None:
    self.greeted.append(person)
    await anyio.sleep_forever()


async def _snapshot(host: LaneHost, context: str, predicate, what: str):
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=predicate,
        what=what,
    )


async def _authorize_account(host: LaneHost, context: str) -> None:
    state = await _snapshot(
        host,
        context,
        lambda current: any(
            operation.request.name == "im.setup.lifecycle"
            and operation.outcome is OperationOutcome.SUCCEEDED
            for operation in current.operations
        ),
        "the scanned account to be configured",
    )
    (account,) = (
        admission.account
        for configuration in state.record.declarations.plugin_configurations
        if str(configuration.name) == "feishu"
        for admission in configuration.credential_admissions
        if admission.account.profile_name == "work"
    )
    path = f"/ui-api/v1/contexts/{context}/permissions"
    current = await host.http.get(path)
    assert current.status_code == 200, current.text
    granted = await host.http.patch(
        path,
        headers=headers("grant-activation-account", "grant-activation-account"),
        json={
            "expected_revision": current.json()["revision"],
            "permissions": {
                "rules": [
                    {
                        "object": account.model_dump(mode="json"),
                        "level": "read_write",
                        "lifetime": "continuing",
                    }
                ]
            },
        },
    )
    assert granted.status_code == 200, granted.text


async def _incoming_messages_find_the_activation(
    root: Path, state: ContextView
) -> None:
    """The rows this Host wrote answer what an incoming message asks of them."""

    (activation,) = (
        operation
        for operation in state.operations
        if operation.request.name == "im.activation"
    )
    (send,) = state.sends
    target = send.delivery.provider_target
    greeted = send.delivery.activation
    assert isinstance(target, ImDeliveryTarget) and greeted is not None
    assert isinstance(target.binding, PreparedAccountDeliveryBinding)
    assert target.profile_id is not None and target.profile_owner is not None
    account = target.binding.account
    profile_id, owner = target.profile_id, target.profile_owner
    store = await open_context_store(root / "asked.sqlite3", activation, send.operation)

    awaited = await store.read(
        lambda rows: activation_awaiting_person(
            rows,
            profile_id=profile_id,
            profile_owner=owner,
            platform=target.provider,
            account=IMAccountPermissionIdentity(
                principal=account.account_identity, service=account.service_identity
            ),
            person_id=SCANNER_OPEN_ID,
        )
    )
    assert awaited is not None
    assert awaited.operation_id == activation.operation_id
    for channel_id, sender_id in (
        (greeted.channel_id, "another"),
        (ChannelId("another"), SCANNER_OPEN_ID),
    ):
        found = await store.read(
            lambda rows, channel_id=channel_id, sender_id=sender_id: latest_activation(
                rows,
                platform=target.provider,
                name=account.profile_name,
                channel_id=channel_id,
                sender_id=sender_id,
            )
        )
        assert found == Activation(activation.operation_id, None)


@pytest.mark.parametrize(
    "bot_first", [True, False], ids=["provider-accepts", "person-first"]
)
async def test_native_activation_finishes_from_its_canonical_greeting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bot_first: bool
) -> None:
    scanned = threading.Event()
    doubles = install_feishu_doubles(monkeypatch, scanned)
    if not bot_first:
        monkeypatch.setattr(FeishuDouble, "greet_setup_person", _unsupported_first_send)
    with _ActivationInference(()) as inference:
        inference.answer_when(
            "Set up an account", code_tool_turn("Begin setup.", _BEGIN)
        )
        inference.answer_when(
            "Activate this account",
            code_tool_turn("Bind its conversation.", _ACTIVATE, background=True),
        )
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Set up an account")
            await _snapshot(
                host,
                context,
                lambda state: len(state.code_run_ends) == 1,
                "the setup challenge to be read",
            )
            scanned.set()
            await _authorize_account(host, context)
            await post_directed_message(host, context, "Activate this account")
            if not bot_first:
                pending = await _snapshot(
                    host,
                    context,
                    lambda current: any(
                        record.progress == "abandoned" for record in current.sends
                    )
                    and any(
                        operation.request.name == "im.activation"
                        and operation.outcome is None
                        for operation in current.operations
                    ),
                    "the unsupported greeting to leave its activation waiting",
                )
                assert len(pending.code_run_ends) == 1
                await _incoming_messages_find_the_activation(tmp_path, pending)
                transport = next(
                    double for double in doubles if double.app_id == "cli_scanned"
                )
                transport.inbound.put_nowait(
                    IMEvent(
                        chat_id="oc_required_action",
                        sender_id=SCANNER_OPEN_ID,
                        sender_name="Person",
                        text="My first message.",
                        message_id="activation-first-message",
                        chat_type=IMChatType.DIRECT,
                        raw={},
                    )
                )
            final = await _snapshot(
                host,
                context,
                lambda current: len(current.code_run_ends) >= 2,
                "the native activation Handle to settle",
            )
            activation = final.code_run_ends[-1]
            assert activation.outcome is CodeRunOutcome.SUCCEEDED, activation.traceback
            assert activation.value_excerpt == (
                "['connected', 'oc_direct', True]"
                if bot_first
                else "['attached_by_first_message', 'oc_required_action', False]"
            )
            (operation,) = (
                operation
                for operation in final.operations
                if operation.request.name == "im.activation"
            )
            assert operation.run_id is None
            assert operation.outcome is OperationOutcome.SUCCEEDED
            transport = next(
                double for double in doubles if double.app_id == "cli_scanned"
            )
            assert transport.greeted == [SCANNER_OPEN_ID]
            assert transport.sent == []
            if not bot_first:
                assert (
                    sum(
                        isinstance(message.content, TextMessageContent)
                        and message.content.text == "My first message."
                        for message in final.messages
                    )
                    == 1
                )


async def test_a_greeting_the_service_never_confirmed_is_no_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Agent reads an unknown outcome, the person that it may have arrived."""

    scanned = threading.Event()
    doubles = install_feishu_doubles(monkeypatch, scanned)
    monkeypatch.setattr(FeishuDouble, "greet_setup_person", _silent_first_send)
    declared = PluginRegistry.resolve_delivery_policy
    monkeypatch.setattr(
        PluginRegistry,
        "resolve_delivery_policy",
        lambda self, provider: declared(self, provider).model_copy(
            update={"timeout_seconds": 1.0}
        ),
    )
    with _ActivationInference(()) as inference:
        inference.answer_when(
            "Set up an account", code_tool_turn("Begin setup.", _BEGIN)
        )
        inference.answer_when(
            "Activate this account",
            code_tool_turn(
                "Bind its conversation.", _ACTIVATE_UNANSWERED, background=True
            ),
        )
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Set up an account")
            await _snapshot(
                host,
                context,
                lambda state: len(state.code_run_ends) == 1,
                "the setup challenge to be read",
            )
            scanned.set()
            await _authorize_account(host, context)
            await post_directed_message(host, context, "Activate this account")
            final = await _snapshot(
                host,
                context,
                lambda current: len(current.code_run_ends) >= 2,
                "the unanswered activation to end",
            )

            ended = final.code_run_ends[-1]
            assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
            assert "OperationOutcomeUnknown" in ended.value_excerpt
            assert "may or may not have arrived" in ended.value_excerpt
            assert "Ask the person to write to the bot" in ended.value_excerpt
            assert "ask_person_to_write" in ended.value_excerpt
            attention = await host.http.get("/ui-api/v1/attention")
            assert attention.status_code == 200, attention.text
            (alert,) = attention.json()["alerts"]
            assert alert["excerpt"] == "Connection ready."
            assert alert["possibly_delivered"] is True
            assert [double.greeted for double in doubles if double.greeted] == [
                [SCANNER_OPEN_ID]
            ]


async def _shown_account(host: LaneHost, *, refused: bool) -> dict[str, object]:
    """The account as the Dashboard shows it, once it is or is not refused."""

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            shown = await host.http.get("/ui-api/v1/plugins/im/presence")
            assert shown.status_code == 200, shown.text
            rows = [row for row in shown.json() if row["name"] == "work"]
            if len(rows) == 1 and bool(rows[0]["refusal"]) is refused:
                return rows[0]
            await anyio.sleep(0.05)


def _texts(state: ContextView) -> list[str]:
    return [
        message.content.text
        for message in state.messages
        if isinstance(message.content, TextMessageContent)
    ]


@pytest.mark.parametrize("named", ["secret", "account"])
async def test_an_open_account_hears_nothing_while_a_rule_forbids_it(
    named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scanned = threading.Event()
    doubles = install_feishu_doubles(monkeypatch, scanned)

    def incoming(text: str) -> IMEvent:
        return IMEvent(
            chat_id="oc_direct",
            sender_id=SCANNER_OPEN_ID,
            sender_name="Person",
            text=text,
            message_id=text,
            chat_type=IMChatType.DIRECT,
            raw={},
        )

    with _ActivationInference(()) as inference:
        inference.answer_when(
            "Set up an account", code_tool_turn("Begin setup.", _BEGIN)
        )
        inference.answer_when(
            "Activate this account",
            code_tool_turn("Bind its conversation.", _ACTIVATE, background=True),
        )
        for asked in ("Look at the account", "Look after the restart"):
            inference.answer_when(
                asked,
                code_tool_turn(
                    "Read its state.",
                    "[p.last_error for p in await comms.list_configured() "
                    'if p.name == "work"][0]',
                ),
            )
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Set up an account")
            await _snapshot(
                host,
                context,
                lambda state: len(state.code_run_ends) == 1,
                "the setup challenge to be read",
            )
            scanned.set()
            await _authorize_account(host, context)
            await post_directed_message(host, context, "Activate this account")
            state = await _snapshot(
                host,
                context,
                lambda current: len(current.code_run_ends) >= 2,
                "the account to be activated",
            )
            opened = next(item for item in doubles if item.app_id == "cli_scanned")
            opened.inbound.put_nowait(incoming("Before the rule."))
            await _snapshot(
                host,
                context,
                lambda current: "Before the rule." in _texts(current),
                "the message before the rule",
            )

            (granted,) = (
                ObjectPermissionRuleDraft(
                    object=rule.object, level=rule.level, lifetime=rule.lifetime
                )
                for rule in state.record.declarations.permissions.rules
                if isinstance(rule.object, MessagingAccountPermissionObject)
            )
            (secret,) = state.record.declarations.secret_bindings
            forbidden = ObjectPermissionRuleDraft(
                object=(
                    granted.object
                    if named == "account"
                    else secret_binding_object(
                        LOCAL_INSTANCE_ID,
                        SecretBindingMetadata(
                            name=secret.name,
                            owner=IMProfileOwner.context(ContextId(context)),
                            binding_identity=secret.binding_identity,
                        ),
                    )
                ),
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            )
            await patch_context_permission_rules(
                host.http,
                context,
                PermissionRulesDraft(
                    rules=(forbidden,) if named == "account" else (granted, forbidden)
                ),
                idempotency_key="forbid",
            )
            shown = await _shown_account(host, refused=True)
            assert "A stored permission rule forbids" in str(shown["refusal"])
            assert opened.disconnected.is_set()
            opened.inbound.put_nowait(incoming("Under the rule."))
            await post_directed_message(host, context, "Look at the account")
            looked = await _snapshot(
                host,
                context,
                lambda current: len(current.code_run_ends) >= 3,
                "the Agent to read the account",
            )
            assert looked.code_run_ends[-1].value_excerpt == shown["refusal"]

            assert opened.inbound.qsize() == 1
            assert "Under the rule." not in _texts(looked)

        connected = len(doubles)
        async with open_lane_host(tmp_path) as host:
            # A Host that starts under the rule opens nothing either.
            await post_directed_message(host, context, "Look after the restart")
            looked = await _snapshot(
                host,
                context,
                lambda current: len(current.code_run_ends) >= 4,
                "the Agent to read the account after the restart",
            )
            shown = await _shown_account(host, refused=True)
            assert looked.code_run_ends[-1].value_excerpt == shown["refusal"]
            assert len(doubles) == connected
            await patch_context_permission_rules(
                host.http,
                context,
                PermissionRulesDraft(rules=(granted,)),
                idempotency_key="lift",
            )
            await _shown_account(host, refused=False)
            (again,) = doubles[connected:]
            again.inbound.put_nowait(incoming("After the rule."))
            await _snapshot(
                host,
                context,
                lambda current: "After the rule." in _texts(current),
                "the message after the rule",
            )
