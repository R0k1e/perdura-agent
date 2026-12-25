"""The rules of an archived Agent become Always allow entries once.

An archived Agent keeps its stored rules, so every start of the Host reads
them again. What a person removed from Settings since must stay removed.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.person_at_the_host import AgentScript, Person
from helpers.queued_inference import configure_local_provider
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionRuleDraft,
    PermissionLevel,
    PermissionRuleLifetime,
    PermissionRulesDraft,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.instance.settings_models import (
    CHANGE_INSTANCE_SETTINGS_NAME,
    ChangeInstanceSettings,
    InstanceSettingsPatch,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    PublicWorkspaceArchiveRequest,
)
from perdura.sdk import ContextId as SdkContextId
from perdura.sdk import IdempotencyKey as SdkIdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_ENTRY = AlwaysAllowEntry(kind=EscalationKind.WRITE_OUTSIDE, target="/srv/notes.txt")


async def _archive_an_agent_with_a_rule(host: LaneHost, person: Person) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Keep the notes",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=SdkIdempotencyKey("create"),
    )
    assert isinstance(created, Success), created
    context = str(created.unwrap().context_id)
    await person.rests(context)
    held = await person.view(f"/ui-api/v1/contexts/{context}/permissions")
    draft = PermissionRulesDraft(
        rules=(
            ObjectPermissionRuleDraft(
                object=FilesystemPermissionObject(
                    instance_id=LOCAL_INSTANCE_ID,
                    namespace=FilesystemNamespace.HOST,
                    owner_context_id=None,
                    path=_ENTRY.target,
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
        )
    )
    await person.change(
        "PATCH",
        f"/ui-api/v1/contexts/{context}/permissions",
        {
            "expected_revision": held["revision"],
            "permissions": draft.model_dump(mode="json"),
        },
    )
    runtime = host_server_state(host.app).services.runtime
    record = (await runtime.snapshot(ContextId(context))).record
    archived = await host.sdk.workspaces.archive(
        SdkContextId(context),
        PublicWorkspaceArchiveRequest(expected_revision=record.revision),
        wait_for_archived=True,
        idempotency_key=SdkIdempotencyKey("archive"),
    )
    assert isinstance(archived, Success), archived
    return ContextId(context)


async def _store_as_released(host: LaneHost, context_id: ContextId) -> None:
    """Store the entry with the command the start of version 0.1.4 sent."""

    runtime = host_server_state(host.app).services.runtime
    rules = (await runtime.snapshot(context_id)).record.declarations.permissions.rules
    seed = (
        f"permission-rules:{context_id}:{','.join(sorted(rule.id for rule in rules))}"
    )
    command_id = derive_ingress_command_id(
        IdempotencyKey(sha256(f"always-allow:{seed}".encode()).hexdigest()),
        CHANGE_INSTANCE_SETTINGS_NAME,
    )
    await runtime.submit_instance(
        Command(
            command_id=command_id,
            name=CHANGE_INSTANCE_SETTINGS_NAME,
            data=ChangeInstanceSettings(
                patch=InstanceSettingsPatch(always_allow=(_ENTRY,)),
                message_id=derive_message_id(command_id, 0),
                occurred_at=runtime.command_time(),
                caused_by=None,
            ),
        )
    )


@pytest.mark.parametrize("stored_by", ["this version", "0.1.4", "an answer"])
async def test_a_removed_entry_does_not_return_at_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stored_by: str
) -> None:
    with AgentScript() as script:
        await configure_local_provider(tmp_path, script.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            person = Person(host)
            context_id = await _archive_an_agent_with_a_rule(host, person)
            if stored_by == "0.1.4":
                await _store_as_released(host, context_id)
            elif stored_by == "an answer":
                # The entry is already there when the rule is read for the first time.
                await person.change(
                    "PATCH",
                    "/ui-api/v1/settings/instance",
                    {"execution": {"always_allow": [_ENTRY.model_dump(mode="json")]}},
                )
        for start in range(3):
            async with open_lane_host(tmp_path) as host:
                settings = host_server_state(host.app).services.runtime.state.settings
                assert settings.always_allow == (() if start else (_ENTRY,))
                if not start:
                    await Person(host).change(
                        "PATCH",
                        "/ui-api/v1/settings/instance",
                        {"revoke_always_allow": [_ENTRY.model_dump(mode="json")]},
                    )
