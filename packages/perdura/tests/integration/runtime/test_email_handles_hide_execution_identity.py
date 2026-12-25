"""Email capabilities name exact canonical leases through a real sandbox and servers."""

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import converse, permitted_personal_context
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    return_expression,
    scripted_inference,
)
from helpers.scripted_mail_servers import ScriptedIMAPServer, ScriptedSMTPServer
from helpers.scripted_mailbox_run import setup_program
from helpers.tool_sandbox_lane_support import patch_context_permission_rules
from perdura.abi.plugin.im_profile import IMPluginConfig
from perdura.abi.plugin.messaging_identity import email_account_from_profile
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.gateway")]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Append a constant return to setup_program's fixed scripted loopback mailbox configuration; only typed IMAP/SMTP port data is forwarded, never executable code.",
)
def _configure_program(*, imap_port: int, smtp_port: int):
    setup = setup_program(imap_port=imap_port, smtp_port=smtp_port)
    return execute_python_turn(
        "Saving the mailbox profile.", setup.code + "\n" + return_expression()
    )


async def test_email_handles_continue_across_executions_and_refuse_a_replaced_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "email-identity"
    with ScriptedSMTPServer() as smtp, ScriptedIMAPServer(idle_silent=True) as imap:
        configure = _configure_program(imap_port=imap.port, smtp_port=smtp.port)
        connect = execute_python_turn(
            "Reading exact email capabilities without execution identities.",
            'connecting = comms.email.connect("default")\n'
            "account = await connecting\n"
            "messages = await account.list()\n"
            'execution_fields = {"run_id", "owner_run_id", "lease_run_id"}\n'
            "for handle in [connecting, account, *messages]:\n"
            "    assert set(handle.model_dump()) & execution_fields == set()\n"
            "    assert set(handle.identity_data()) & execution_fields == set()\n"
            'assert await account.list_folders() == ["INBOX", "Archive"]\n'
            + return_expression(),
        )
        reconnect = execute_python_turn(
            "Reading a retained connection, then explicitly replacing it.",
            'new_connecting = comms.email.connect("default")\n'
            "current_account = await new_connecting\n"
            "assert current_account.connection_id == account.connection_id\n"
            'assert await account.list_folders() == ["INBOX", "Archive"]\n'
            "await account.disconnect()\n"
            'replacement_connecting = comms.email.connect("default")\n'
            "replacement_account = await replacement_connecting\n"
            "assert replacement_account.connection_id != account.connection_id\n"
            "refused = False\n"
            "try:\n"
            "    await account.list_folders()\n"
            "except Exception:\n"
            "    refused = True\n"
            'assert refused, "A superseded email lease was admitted"\n'
            'assert await replacement_account.list_folders() == ["INBOX", "Archive"]\n'
            + return_expression(),
        )
        async with scripted_inference(
            root, monkeypatch, (configure, connect, reconnect)
        ):
            async with open_lane_host(root) as host:
                context_id = await permitted_personal_context(host)
                for message in (
                    "Save the mailbox profile",
                    "Read the mailbox",
                    "Reconnect the mailbox",
                ):
                    await converse(host, context_id, message)
                    state = await view_context(
                        host_server_state(host.app).services.runtime,
                        ContextId(context_id),
                    )
                    ended = state.code_run_ends[-1]
                    assert ended.outcome is CodeRunOutcome.SUCCEEDED, ended.traceback
                    if message == "Save the mailbox profile":
                        configuration = next(
                            item.config
                            for item in state.record.declarations.plugin_configurations
                            if str(item.name) == "email"
                        )
                        profile = next(
                            item
                            for item in IMPluginConfig.model_validate(
                                configuration.values
                            ).profiles
                            if item.name == "default"
                        )
                        account = email_account_from_profile(
                            instance_id=LOCAL_INSTANCE_ID,
                            owner=IMProfileOwner.context(ContextId(context_id)),
                            name=profile.name,
                            profile=profile.fields,
                        )
                        await patch_context_permission_rules(
                            host.http,
                            context_id,
                            PermissionRulesDraft.model_validate(
                                {
                                    "rules": [
                                        {
                                            "object": account.model_dump(mode="json"),
                                            "level": "read_write",
                                            "lifetime": "continuing",
                                        }
                                    ]
                                }
                            ),
                            idempotency_key="allow-configured-mailbox-lease",
                        )
            await smtp.until(
                lambda: smtp.closed_connections == smtp.accepted_connections,
                what="Host shutdown released its SMTP leases",
            )
            await imap.until(
                lambda: imap.closed_connections == imap.accepted_connections,
                what="Host shutdown released its IMAP leases",
            )
            assert smtp.accepted_connections == 2
            assert imap.accepted_connections >= 2
