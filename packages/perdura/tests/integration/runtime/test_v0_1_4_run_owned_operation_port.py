"""All 29 v0.1.4 RunOwnedOperationPort methods tested strictly through the package."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, first_turn_ends
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.im_activation import install_feishu_doubles
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    WAIT_FOR_RESULT_SECONDS,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.search_configuration import configure_search
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import gateway_profile_id
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    MessagingAccountPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    SecretBindingPermissionObject,
    ServicePermissionObject,
)
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.secret_binding_permission import secret_binding_object
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.selected_model import selected_model_service_object
from perdura.app.im_session_attachment import im_session_channel_id
from perdura.infra.persistence.context.layout import context_store_root
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CREATE_CHANNEL,
    AddChannelMember,
    CreateChannel,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    ImEndpointDescriptor,
)
from perdura.kernel.context.value_index import StoredValue
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    OccurredAt,
)
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

# The local double answers as this account. Under any other name the Host would
# reconnect in vain during the whole test, and tell the Agent so.
_FEISHU_APP_ID = "cli_local_fake"
_V014_FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "v0_1_4_plugins"


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    return home


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Persists one Python value in the Context store for python_value_fingerprint.",
)
def _keep_one_python_value_turn():
    return execute_python_turn(
        "Store one oversized value in the Context store.",
        'big_probe_value = {"rows": list(range(60000))}\n'
        'await me.dashboard.send(text="L" * 40000)',
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls the immutable v0.1.4 probe-run-owned-ops package in the sandbox.",
)
def _run_28_port_probes_turn():
    code = """
import json
from pathlib import Path

inputs = json.loads(Path("probe_inputs.json").read_text(encoding="utf-8"))
account = inputs["account"]
email_account = inputs["email_account"]
channel_id = inputs["channel_id"]
python_value_id = inputs["python_value_id"]

steps = [
    ("require_permissions", "require_permissions", {}),
    ("publish_file_shown", "publish_file_shown", {}),
    ("publish_observation_shown", "publish_observation_shown", {}),
    (
        "submit_handle_operation",
        "submit_handle_operation",
        {"operation_id": "probe-h1", "call_id": "c1", "defer_start": True},
    ),
    (
        "handle_operation_record_before_start",
        "handle_operation_record",
        {"operation_id": "probe-h1"},
    ),
    (
        "record_handle_operation_started",
        "record_handle_operation_started",
        {"operation_id": "probe-h1"},
    ),
    (
        "handle_operation_record",
        "handle_operation_record",
        {"operation_id": "probe-h1"},
    ),
    ("handle_operation_records", "handle_operation_records", {}),
    (
        "complete_handle_operation",
        "complete_handle_operation",
        {"operation_id": "probe-h1", "call_id": "c1"},
    ),
    (
        "submit_handle_operation_2",
        "submit_handle_operation",
        {
            "operation_id": "probe-h2",
            "call_id": "c2",
            "operation": "probe_run_owned_ops.deferred2",
            "defer_start": False,
        },
    ),
    (
        "complete_context_handle_operation",
        "complete_context_handle_operation",
        {"operation_id": "probe-h2", "call_id": "c2"},
    ),
    ("stage_attachments", "stage_attachments", {}),
    ("require_callable_availability", "require_callable_availability", {}),
    ("permission_revision", "permission_revision", {}),
    ("read_web_search_service", "read_web_search_service", {"provider": "tavily"}),
    ("prepare_search_service", "prepare_search_service", {"provider": "tavily"}),
    (
        "read_messaging_secret_bindings",
        "read_messaging_secret_bindings",
        {"account": account},
    ),
    ("materialize_secrets", "materialize_secrets", {"from_web_search": True}),
    (
        "resolve_secret_inputs",
        "resolve_secret_inputs",
        {"secret_name": "CTX_LOCAL_SECRET"},  # pragma: allowlist secret
    ),
    ("secret_replacements", "secret_replacements", {}),
    (
        "python_value_fingerprint",
        "python_value_fingerprint",
        {"python_value_id": python_value_id},
    ),
    ("tool_call_operations", "tool_call_operations", {}),
    ("context_secret_revisions", "context_secret_revisions", {}),
    (
        "im_session_binding",
        "im_session_binding",
        {"platform": "feishu", "name": "main", "chat_id": "chat-1"},
    ),
    ("im_session_of_channel", "im_session_of_channel", {"channel_id": channel_id}),
    (
        "owned_message_delivery",
        "owned_message_delivery",
        {"channel_id": channel_id, "identity": "probe-owned-1"},
    ),
    (
        "post_owned_message",
        "post_owned_message",
        {
            "channel_id": channel_id,
            "identity": "probe-owned-1",
            "text": "hello from probe package",
            "account": account,
        },
    ),
    (
        "post_owned_message_same",
        "post_owned_message",
        {
            "channel_id": channel_id,
            "identity": "probe-owned-1",
            "text": "hello from probe package",
            "account": account,
        },
    ),
    (
        "post_owned_message_other",
        "post_owned_message",
        {
            "channel_id": channel_id,
            "identity": "probe-owned-1",
            "text": "another text",
            "account": account,
        },
    ),
    (
        "owned_message_delivery_after",
        "owned_message_delivery",
        {"channel_id": channel_id, "identity": "probe-owned-1"},
    ),
    ("submit_outbound_email", "submit_outbound_email", {"account": email_account}),
    ("setup_conversations", "setup_conversations", {"account": account}),
    (
        "setup_person_for_conversation",
        "setup_person_for_conversation",
        {"account": account, "chat_id": "chat-1"},
    ),
]

report = {}
for label, probe_name, payload in steps:
    try:
        val = await probe_run_owned_ops(probe_name, payload)
        report[label] = {"ok": True, "value": val}
    except Exception as exc:
        report[label] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

Path("probe_report.json").write_text(json.dumps(report, sort_keys=True), encoding="utf-8")
"""
    # The test reads the report once this program's turn has ended.
    return code_tool_turn(
        "Probe 28 RunOwnedOperationPort methods via v0.1.4 package.",
        code,
        wait=WAIT_FOR_RESULT_SECONDS,
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Calls the immutable v0.1.4 probe-run-owned-ops package for prepare_provider_search.",
)
def _run_provider_search_probe_turn():
    code = """
import json
from pathlib import Path

try:
    val = await probe_run_owned_ops("prepare_provider_search", {})
    report = {"prepare_provider_search": {"ok": True, "value": val}}
except Exception as exc:
    report = {"prepare_provider_search": {"ok": False, "error": f"{type(exc).__name__}: {exc}"}}
Path("provider_search_report.json").write_text(json.dumps(report, sort_keys=True), encoding="utf-8")
"""
    return execute_python_turn(
        "Probe prepare_provider_search via v0.1.4 package.", code
    )


async def test_v0_1_4_run_owned_operation_port_28_methods_through_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise 28 of the 29 working v0.1.4 port methods strictly through the package."""
    _isolate_home(tmp_path, monkeypatch)
    install_feishu_doubles(monkeypatch, threading.Event())
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            (
                _keep_one_python_value_turn(),
                "Value stored.",
                _run_28_port_probes_turn(),
                "Done.",
            ),
        ) as inference,
        open_lane_host(store_root) as host,
    ):
        # Configure local fake Tavily keyed search (no outside connection).
        search_rules = await configure_search(
            host.app,
            provider=WebSearchProvider.TAVILY,
            api_key="local-fake-tavily-token",  # pragma: allowlist secret
        )

        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Probe v0.1.4 RunOwnedOperationPort methods.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        plugins=[_V014_FIXTURES / "probe_run_owned_ops"],
                    ),
                ),
                idempotency_key=IdempotencyKey("v014-port-probe-ctx"),
            )
        ).unwrap()
        await first_turn_ends(host, str(created.context_id))
        ctx_id = ContextId(str(created.context_id))

        # Bind local fake Context secrets and local fake Feishu profile (pure in-memory double).
        for seq, (name, value) in enumerate(
            (
                ("CTX_LOCAL_SECRET", "ctx-secret-value-1"),
                ("FEISHU_APP_SECRET", "local-fake-feishu-secret"),
            ),
            1,
        ):
            settings = await host.http.get(f"/ui-api/v1/contexts/{ctx_id}/settings")
            assert settings.status_code == 200, settings.text
            bound = await host.http.patch(
                f"/ui-api/v1/contexts/{ctx_id}/secrets/{name}",
                json={
                    "expected_revision": settings.json()["revision"],
                    "decision": "bind",
                    "value": value,
                },
                headers={"Idempotency-Key": f"bind-secret-{seq}"},
            )
            assert bound.status_code == 200, bound.text

        im_cfg_get = await host.http.get(
            f"/ui-api/v1/contexts/{ctx_id}/plugins/feishu/config"
        )
        assert im_cfg_get.status_code == 200, im_cfg_get.text
        im_cfg_patch = await host.http.patch(
            f"/ui-api/v1/contexts/{ctx_id}/plugins/feishu/config",
            json={
                "expected_revision": im_cfg_get.json()["revision"],
                "values": {
                    "profiles": [
                        {
                            "name": "main",
                            "enabled": True,
                            "account_identity": {
                                "principal": _FEISHU_APP_ID,
                                "service": "https://open.feishu.cn",
                            },
                            "fields": {"app_id": _FEISHU_APP_ID},
                            "secret_refs": {
                                "app_secret": {
                                    "kind": "opaque_secret_ref",
                                    "name": "FEISHU_APP_SECRET",
                                }
                            },
                        }
                    ]
                },
                "removals": [],
            },
            headers={"Idempotency-Key": "configure-feishu-double"},
        )
        assert im_cfg_patch.status_code == 200, im_cfg_patch.text

        # Grant Task permissions for keyed search + CTX_LOCAL_SECRET.
        runtime = host_server_state(host.app).services.runtime
        ctx_state = await view_context(runtime, ctx_id)
        stored_python_values = [
            entry for entry in ctx_state.values if isinstance(entry, StoredValue)
        ]
        assert stored_python_values, "Turn 1 must index a StoredValue for the probe"
        stored_python_value_id = str(stored_python_values[0].ref.python_value_id)

        all_rules = list(search_rules.rules)
        for sb in ctx_state.record.declarations.secret_bindings:
            if str(sb.name) == "CTX_LOCAL_SECRET":
                meta = SecretBindingMetadata(
                    name=sb.name,
                    owner=IMProfileOwner.context(ctx_id),
                    binding_identity=sb.binding_identity,
                )
                all_rules.append(
                    ObjectPermissionRuleDraft(
                        object=SecretBindingPermissionObject.model_validate(
                            secret_binding_object(LOCAL_INSTANCE_ID, meta).model_dump(
                                mode="json"
                            )
                        ),
                        level=PermissionLevel.READ,
                        lifetime=PermissionRuleLifetime.TASK,
                    )
                )
        await patch_context_permission_rules(
            host.http,
            str(ctx_id),
            PermissionRulesDraft(rules=all_rules),
            idempotency_key="grant-v014-port-probe-rules",
        )

        # Attach one local fake IM session channel.
        im_owner = IMProfileOwner.context(ctx_id)
        im_account = MessagingAccountPermissionObject(
            instance_id=LOCAL_INSTANCE_ID,
            platform="feishu",
            profile_name="main",
            owner=im_owner,
            account_identity=_FEISHU_APP_ID,
            service_identity="https://open.feishu.cn",
        )
        im_ep_id = im_session_endpoint_id("feishu", "main", "chat-1")
        im_ch_id = im_session_channel_id(ctx_id, im_ep_id)
        agent_ep = context_endpoint_id(ctx_id)
        now = OccurredAt(time.time())
        for cid_str, cname, cdata in (
            (
                "probe-reg-ep",
                REGISTER_ENDPOINT,
                RegisterEndpoint(
                    endpoint=CommunicationEndpoint(
                        endpoint_id=im_ep_id,
                        descriptor=ImEndpointDescriptor(
                            kind=EndpointKind.IM,
                            platform="feishu",
                            profile_owner=im_owner,
                            profile_id=gateway_profile_id(im_owner, "feishu", "main"),
                            connection="main",
                            name="Local Fake Chat",
                            session="chat-1",
                            owner_context_id=ctx_id,
                            setup_account=im_account,
                            setup_person="alice-local",
                        ),
                    ),
                    message_id=derive_message_id(CommandId("probe-reg-ep"), 0),
                    occurred_at=now,
                ),
            ),
            (
                "probe-create-ch",
                CREATE_CHANNEL,
                CreateChannel(
                    channel=ChannelDefinition(
                        channel_id=im_ch_id,
                        name="Local Fake IM",
                    ),
                    message_id=derive_message_id(CommandId("probe-create-ch"), 0),
                    occurred_at=now,
                ),
            ),
            (
                "probe-add-agent",
                ADD_MEMBER,
                AddChannelMember(
                    channel_id=im_ch_id,
                    endpoint_id=agent_ep,
                    message_id=derive_message_id(CommandId("probe-add-agent"), 0),
                    occurred_at=now,
                ),
            ),
            (
                "probe-add-im",
                ADD_MEMBER,
                AddChannelMember(
                    channel_id=im_ch_id,
                    endpoint_id=im_ep_id,
                    message_id=derive_message_id(CommandId("probe-add-im"), 0),
                    occurred_at=now,
                ),
            ),
        ):
            await runtime.submit(
                ctx_id,
                Command(command_id=CommandId(cid_str), name=cname, data=cdata),
                deadline=create_local_deadline(10.0),
            )

        workspace = context_store_root(store_root, ctx_id) / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "probe_inputs.json").write_text(
            json.dumps(
                {
                    "account": {
                        "platform": im_account.platform,
                        "profile_name": im_account.profile_name,
                        "owner": {
                            "scope": im_account.owner.scope.value,
                            "owner_id": im_account.owner.owner_id,
                        },
                        "account_identity": im_account.account_identity,
                        "service_identity": im_account.service_identity,
                    },
                    "email_account": {
                        "platform": "email",
                        "profile_name": "main",
                        "owner": {
                            "scope": im_account.owner.scope.value,
                            "owner_id": im_account.owner.owner_id,
                        },
                        "account_identity": "probe-sender@example.invalid",
                        "service_identity": "smtp://mail.example.invalid:587",
                    },
                    "channel_id": str(im_ch_id),
                    "python_value_id": stored_python_value_id,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

        # Two probes send something, and the Agent is told how each send ended.
        for _send in ("IM", "email"):
            inference.answer_when("communication.delivery_", "Noted.")
        await converse(host, str(ctx_id), "Run all 28 port probes.")

    report_path = workspace / "probe_report.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))

    refused = report.pop("post_owned_message_other")
    assert refused["ok"] is False
    assert "Nothing was sent: identity 'probe-owned-1'" in refused["error"]
    failures = {k: v for k, v in report.items() if not v.get("ok")}
    assert not failures, (
        "Failed probes on host:\n"
        f"{json.dumps(failures, indent=2)}\n"
        f"Full report:\n{json.dumps(report, indent=2)}"
    )

    assert report["require_permissions"]["value"] == {
        "method": "require_permissions",
        "granted_type": "GrantedObject",
        "object_kind": "context",
    }
    assert report["publish_file_shown"]["value"] == {
        "method": "publish_file_shown",
        "result_is_none": True,
    }
    assert report["publish_observation_shown"]["value"] == {
        "method": "publish_observation_shown",
        "result_is_none": True,
    }
    assert report["submit_handle_operation"]["value"] == {
        "method": "submit_handle_operation",
        "result_is_none": True,
        "operation_id": "probe-h1",
        "defer_start": True,
    }
    assert report["handle_operation_record_before_start"]["value"] == {
        "method": "handle_operation_record",
        "found": True,
        "operation_id": "probe-h1",
        "phase": "request_committed",
        "outcome": None,
        "missing_is_none": True,
    }
    assert report["record_handle_operation_started"]["value"] == {
        "method": "record_handle_operation_started",
        "result_is_none": True,
        "operation_id": "probe-h1",
    }
    assert report["handle_operation_record"]["value"] == {
        "method": "handle_operation_record",
        "found": True,
        "operation_id": "probe-h1",
        "phase": "executing",
        "outcome": None,
        "missing_is_none": True,
    }
    assert report["handle_operation_records"]["value"]["is_tuple"] is True
    assert "probe-h1" in report["handle_operation_records"]["value"]["ids"]
    assert report["complete_handle_operation"]["value"] == {
        "method": "complete_handle_operation",
        "result_is_none": True,
        "operation_id": "probe-h1",
    }
    assert report["complete_context_handle_operation"]["value"] == {
        "method": "complete_context_handle_operation",
        "result_is_none": True,
        "operation_id": "probe-h2",
    }
    assert report["stage_attachments"]["value"] == {
        "method": "stage_attachments",
        "empty_count": 0,
        "staged_count": 1,
        "staged_name": "probe_attachment.txt",
        "has_resource_id": True,
    }
    assert report["require_callable_availability"]["value"] == {
        "method": "require_callable_availability",
        "result_is_none": True,
    }
    assert report["permission_revision"]["value"] == {
        "method": "permission_revision",
        "not_none": True,
        "stable": True,
    }
    assert report["read_web_search_service"]["value"] == {
        "method": "read_web_search_service",
        "provider": "tavily",
        "service_identity": '["plugin_configuration","tool-web","providers","tavily"]',
        "endpoint_identity": "https://api.tavily.com/search",
        "credential_name": "TAVILY_API_KEY",
    }
    assert report["prepare_search_service"]["value"] == {
        "method": "prepare_search_service",
        "provider": "tavily",
        "service_identity": '["plugin_configuration","tool-web","providers","tavily"]',
        "endpoint_identity": "https://api.tavily.com/search",
        "binding_names": ["TAVILY_API_KEY"],
    }
    assert report["read_messaging_secret_bindings"]["value"] == {
        "method": "read_messaging_secret_bindings",
        "binding_names": ["FEISHU_APP_SECRET"],
    }
    assert report["materialize_secrets"]["value"] == {
        "method": "materialize_secrets",
        "empty_plain": "plain-text",
        "resolved_value": "local-fake-tavily-token",
    }
    assert report["resolve_secret_inputs"]["value"] == {
        "method": "resolve_secret_inputs",
        "plain_is_none": True,
        "filled_not_none": True,
        "filled_value": "ctx-secret-value-1",
    }
    assert report["secret_replacements"]["value"] == {
        "method": "secret_replacements",
        "is_tuple": True,
        "pairs": [
            ["probe-inline-secret", "<secret:agent-input>"],
        ],
    }
    assert report["python_value_fingerprint"]["value"] == {
        "method": "python_value_fingerprint",
        "is_str": True,
        "length": 64,
        "is_hex": True,
    }
    assert report["tool_call_operations"]["value"] == {
        "method": "tool_call_operations",
        "is_tuple": True,
        "count": 1,
        "includes_current": True,
    }
    assert report["context_secret_revisions"]["value"] == {
        "method": "context_secret_revisions",
        "keys": ["CTX_LOCAL_SECRET", "FEISHU_APP_SECRET"],
        "all_nonempty": True,
    }
    assert report["im_session_binding"]["value"] == {
        "method": "im_session_binding",
        "status": "attached",
        "channel_id": str(im_ch_id),
    }
    assert report["im_session_of_channel"]["value"] == {
        "method": "im_session_of_channel",
        "session": str(im_ep_id),
    }
    assert report["owned_message_delivery"]["value"] == {
        "method": "owned_message_delivery",
        "found": False,
        "state": None,
    }
    assert report["post_owned_message"]["value"]["has_message_id"] is True
    assert report["post_owned_message"]["value"]["state"] in ("pending", "delivered")
    assert report["post_owned_message_same"]["value"]["has_message_id"] is True
    # A later call finds what an earlier call of the Context posted.
    after = report["owned_message_delivery_after"]["value"]
    assert after["found"] is True
    # The send may still be on its way when the next method asks.
    assert after["state"] in ("pending", "delivered")
    assert report["submit_outbound_email"]["value"] == {
        "method": "submit_outbound_email",
        "status": "queued",
        "has_message_id": True,
        "has_delivery_id": True,
    }
    assert report["setup_conversations"]["value"] == {
        "method": "setup_conversations",
        "is_tuple": True,
        "sessions": ["chat-1"],
    }
    assert report["setup_person_for_conversation"]["value"] == {
        "method": "setup_person_for_conversation",
        "person": "alice-local",
    }


async def test_v0_1_4_run_owned_operation_port_prepare_provider_search_through_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise prepare_provider_search (method #29) strictly through the package."""
    _isolate_home(tmp_path, monkeypatch)
    store_root = tmp_path / "instance"
    async with (
        scripted_inference(
            store_root,
            monkeypatch,
            ("Ready.", _run_provider_search_probe_turn(), "Done."),
        ),
        open_lane_host(store_root) as host,
    ):
        created = (
            await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Probe v0.1.4 prepare_provider_search.",
                    spec=ContextCreateSpec(
                        model_id=SCRIPTED_MODEL_ID,
                        mcp_servers=[],
                        plugins=[_V014_FIXTURES / "probe_run_owned_ops"],
                    ),
                ),
                idempotency_key=IdempotencyKey("v014-provider-search-probe-ctx"),
            )
        ).unwrap()
        await first_turn_ends(host, str(created.context_id))
        ctx_id = ContextId(str(created.context_id))

        runtime = host_server_state(host.app).services.runtime
        model = selected_provider_model_metadata(
            runtime.state.settings, SCRIPTED_MODEL_ID
        )
        assert model is not None
        rules = [
            ObjectPermissionRuleDraft(
                object=ServicePermissionObject.model_validate(
                    selected_model_service_object(LOCAL_INSTANCE_ID, model).model_dump(
                        mode="json"
                    )
                ),
                level=PermissionLevel.READ,
                lifetime=PermissionRuleLifetime.TASK,
            )
        ]
        if model.api_key_binding is not None:
            rules.append(
                ObjectPermissionRuleDraft(
                    object=SecretBindingPermissionObject.model_validate(
                        secret_binding_object(
                            LOCAL_INSTANCE_ID, model.api_key_binding
                        ).model_dump(mode="json")
                    ),
                    level=PermissionLevel.READ,
                    lifetime=PermissionRuleLifetime.TASK,
                )
            )
        await patch_context_permission_rules(
            host.http,
            str(ctx_id),
            PermissionRulesDraft(rules=rules),
            idempotency_key="grant-v014-provider-search-rules",
        )

        await converse(host, str(ctx_id), "Run prepare_provider_search probe.")

    report_path = (
        context_store_root(store_root, ctx_id)
        / "workspace"
        / "provider_search_report.json"
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["prepare_provider_search"] == {
        "ok": True,
        "value": {
            "method": "prepare_provider_search",
            "service_identity": f'["model_configuration","{SCRIPTED_MODEL_ID}"]',
            "has_admission": True,
        },
    }
