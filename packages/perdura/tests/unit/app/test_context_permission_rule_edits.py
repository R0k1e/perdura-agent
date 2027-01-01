"""Operator rule drafts traverse canonical commands and retain their actual intent."""

from pathlib import Path

import pytest
from helpers.config_service import build_test_config_service
from helpers.context_plugin_services import _call, _harness
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    McpServerPermissionObject,
    ObjectPermissionRule,
    ObjectPermissionRuleDraft,
    PermissionConfiguration,
    PermissionLevel,
    PermissionObject,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionRulesDraft,
    RuntimeResourcePermissionObject,
)
from perdura.app.application_boundary import (
    BoundarySourcePlane,
    ConflictBoundaryError,
    ForbiddenBoundaryError,
    IdempotencyConflictBoundaryError,
    ValidationBoundaryError,
)
from perdura.app.context_settings_use_cases import ContextSettingsUseCases
from perdura.app.settings_use_cases import SettingsUseCases
from perdura.contracts.dashboard.context_permissions import (
    ContextPermissionsPatchRequest,
)
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.security_commands import ChangeContextPermissions
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_ingress_command_id,
    derive_message_id,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    InstanceId,
    MessageId,
    RuntimeComponentId,
)
from returns.result import Failure, Success

pytestmark = pytest.mark.anyio
LEAF = ContextId("leaf")
PARENT = ContextId("parent")
TARGET = McpServerPermissionObject(
    instance_id=InstanceId("instance"),
    owner=IMProfileOwner.instance(),
    name="resource",
    endpoint_identity="endpoint",
)


def _service(tmp_path: Path):
    _plugins, runtime, backend, _materializer = _harness(tmp_path)
    config = build_test_config_service(
        tmp_path, secret_backend=backend, instance_state=lambda: runtime.state
    )
    return ContextSettingsUseCases(
        runtime,
        config,
        settings=SettingsUseCases(backend, config),
    ), runtime


def _draft(
    *,
    id: str | None = None,
    level: PermissionLevel = PermissionLevel.READ,
    lifetime: PermissionRuleLifetime = PermissionRuleLifetime.TASK,
) -> ObjectPermissionRuleDraft:
    return ObjectPermissionRuleDraft(
        id=id, object=TARGET, level=level, lifetime=lifetime
    )


def _request(
    revision: int, *rules: ObjectPermissionRuleDraft
) -> ContextPermissionsPatchRequest:
    return ContextPermissionsPatchRequest(
        expected_revision=revision, permissions=PermissionRulesDraft(rules=rules)
    )


def _source() -> RuntimeMessageSource:
    return RuntimeMessageSource(
        kind=MessageSourceKind.RUNTIME,
        content_authority=MessageAuthority.RUNTIME,
        component_id=RuntimeComponentId("permission-edit-test"),
    )


async def _seed(runtime, owner: ContextId, *rules: ObjectPermissionRule) -> None:
    call = _call(f"seed-{owner}")
    name = CommandName("context.change_permissions")
    command_id = derive_ingress_command_id(call.idempotency_key, name)
    async with runtime.hold():
        await runtime.submit(
            call,
            owner,
            Command(
                command_id=command_id,
                name=name,
                data=ChangeContextPermissions(
                    context_id=owner,
                    expected_revision=runtime.states[owner].record.revision,
                    permissions=PermissionConfiguration(rules=rules),
                    edit_intent_digest=None,
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=runtime.command_time(),
                    source=_source(),
                ),
            ),
        )


async def _revise_goal(runtime) -> None:
    call = _call("revise-goal")
    command_id = derive_ingress_command_id(
        call.idempotency_key, CHANGE_CONTEXT_METADATA
    )
    async with runtime.hold():
        await runtime.submit(
            call,
            LEAF,
            Command(
                command_id=command_id,
                name=CHANGE_CONTEXT_METADATA,
                data=ChangeContextMetadata(
                    context_id=LEAF,
                    expected_revision=runtime.states[LEAF].record.revision,
                    instructions="A different task",
                    message_id=derive_message_id(command_id, 0),
                    occurred_at=runtime.command_time(),
                    source=_source(),
                ),
            ),
        )


async def test_operator_drafts_stamp_local_identity_lifetime_and_none(
    tmp_path: Path,
) -> None:
    service, runtime = _service(tmp_path)
    result = await service.patch_permissions(
        _call("add"),
        LEAF,
        _request(
            runtime.states[LEAF].record.revision,
            _draft(),
            _draft(
                level=PermissionLevel.NONE, lifetime=PermissionRuleLifetime.CONTINUING
            ),
        ),
    )
    assert isinstance(result, Success), result
    rules = result.unwrap().local_permissions.rules
    assert len({rule.id for rule in rules}) == 2
    assert all(
        rule.owner_context_id == LEAF
        and rule.provenance is PermissionRuleProvenance.OPERATOR_EDIT
        and rule.approval_message_id is None
        for rule in rules
    )
    assert rules[0].goal_epoch == runtime.states[LEAF].record.permission_goal_epoch
    assert rules[1].level is PermissionLevel.NONE
    assert rules[1].goal_epoch is None
    call = _call("not-operator")
    rejected = await service.patch_permissions(
        call.model_copy(
            update={
                "call": call.call.model_copy(
                    update={"source_plane": BoundarySourcePlane.HOST}
                )
            }
        ),
        LEAF,
        _request(result.unwrap().revision),
    )
    assert isinstance(rejected, Failure)
    assert isinstance(rejected.failure(), ForbiddenBoundaryError)
    view = await service.permissions(_call().call, LEAF)
    assert isinstance(view, Success)
    assert view.unwrap().local_permissions.rules == rules


async def test_unchanged_approval_origin_survives_but_an_edit_is_operator_owned(
    tmp_path: Path,
) -> None:
    service, runtime = _service(tmp_path)
    approved = ObjectPermissionRule(
        id="approved",
        object=TARGET,
        level=PermissionLevel.READ,
        lifetime=PermissionRuleLifetime.TASK,
        owner_context_id=LEAF,
        goal_epoch=0,
        provenance=PermissionRuleProvenance.APPROVED_REQUEST,
        approval_message_id=MessageId("approval"),
    )
    await _seed(runtime, LEAF, approved)
    unchanged = await service.patch_permissions(
        _call("unchanged"),
        LEAF,
        _request(runtime.states[LEAF].record.revision, _draft(id=approved.id)),
    )
    assert isinstance(unchanged, Success), unchanged
    assert unchanged.unwrap().local_permissions.rules == (approved,)
    edited = await service.patch_permissions(
        _call("edit"),
        LEAF,
        _request(
            unchanged.unwrap().revision,
            _draft(
                id=approved.id,
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
        ),
    )
    assert isinstance(edited, Success), edited
    rule = edited.unwrap().local_permissions.rules[0]
    assert rule.id == approved.id
    assert rule.provenance is PermissionRuleProvenance.OPERATOR_EDIT
    assert rule.approval_message_id is None
    assert rule.goal_epoch is None
    assert rule.level is PermissionLevel.NONE


async def test_existing_ids_are_local_distinct_and_revision_checked(
    tmp_path: Path,
) -> None:
    service, runtime = _service(tmp_path)
    parent = await service.patch_permissions(
        _call("parent"),
        PARENT,
        _request(
            runtime.states[PARENT].record.revision,
            _draft(lifetime=PermissionRuleLifetime.CONTINUING),
        ),
    )
    assert isinstance(parent, Success), parent
    foreign = await service.patch_permissions(
        _call("foreign"),
        LEAF,
        _request(
            runtime.states[LEAF].record.revision,
            _draft(id=parent.unwrap().local_permissions.rules[0].id),
        ),
    )
    assert isinstance(foreign, Failure)
    assert isinstance(foreign.failure(), ValidationBoundaryError)
    added = await service.patch_permissions(
        _call("local"), LEAF, _request(runtime.states[LEAF].record.revision, _draft())
    )
    assert isinstance(added, Success), added
    own = _draft(id=added.unwrap().local_permissions.rules[0].id)
    duplicate = await service.patch_permissions(
        _call("duplicate"), LEAF, _request(added.unwrap().revision, own, own)
    )
    assert isinstance(duplicate, Failure)
    assert isinstance(duplicate.failure(), ValidationBoundaryError)
    stale = await service.patch_permissions(
        _call("stale"), LEAF, _request(added.unwrap().revision - 1, own)
    )
    assert isinstance(stale, Failure)
    assert isinstance(stale.failure(), ConflictBoundaryError)


async def test_retry_uses_original_fact_after_goal_revision_and_rejects_changed_intent(
    tmp_path: Path,
) -> None:
    service, runtime = _service(tmp_path)
    request = _request(runtime.states[LEAF].record.revision, _draft())
    call = _call("retry")
    first = await service.patch_permissions(call, LEAF, request)
    assert isinstance(first, Success), first
    recorded_id = first.unwrap().local_permissions.rules[0].id
    await _revise_goal(runtime)
    revision = runtime.states[LEAF].record.revision
    retried = await service.patch_permissions(call, LEAF, request)
    assert isinstance(retried, Success), retried
    assert retried.unwrap().revision == revision
    assert [rule.id for rule in retried.unwrap().local_permissions.rules] == [
        recorded_id
    ]
    for changed in (_draft(id=recorded_id), _draft(level=PermissionLevel.READ_WRITE)):
        refused = await service.patch_permissions(
            call, LEAF, _request(request.expected_revision, changed)
        )
        assert isinstance(refused, Failure)
        assert isinstance(refused.failure(), IdempotencyConflictBoundaryError)
    final = await service.permissions(call.call, LEAF)
    assert isinstance(final, Success)
    assert final.unwrap().revision == revision
    assert [rule.id for rule in final.unwrap().local_permissions.rules] == [recorded_id]


async def test_effective_rules_share_task_scope_and_use_the_frozen_run_epoch(
    tmp_path: Path,
) -> None:
    service, runtime = _service(tmp_path)
    parent = await service.patch_permissions(
        _call("parent-rules"),
        PARENT,
        _request(
            runtime.states[PARENT].record.revision,
            _draft(),
            _draft(lifetime=PermissionRuleLifetime.CONTINUING),
        ),
    )
    leaf = await service.patch_permissions(
        _call("leaf-rules"),
        LEAF,
        _request(runtime.states[LEAF].record.revision, _draft()),
    )
    assert isinstance(parent, Success), parent
    assert isinstance(leaf, Success), leaf
    own_rule = leaf.unwrap().local_permissions.rules[0]
    parent_continuing = parent.unwrap().local_permissions.rules[1]
    assert {
        rule.id
        for scope in leaf.unwrap().effective_scopes
        for rule in scope.permissions.rules
    } == {own_rule.id, parent_continuing.id}
    frozen_at = runtime.admit(LEAF, "frozen")
    await _revise_goal(runtime)
    live = await service.permissions(_call().call, LEAF)
    frozen = await service.permissions(_call().call, LEAF, frozen_at)
    assert isinstance(live, Success), live
    assert isinstance(frozen, Success), frozen
    assert own_rule.id in {
        rule.id
        for scope in live.unwrap().effective_scopes
        for rule in scope.permissions.rules
    }
    assert frozen.unwrap().read_only
    assert {
        rule.id
        for scope in frozen.unwrap().effective_scopes
        for rule in scope.permissions.rules
    } == {own_rule.id, parent_continuing.id}


@pytest.mark.parametrize(
    "target",
    [
        ContextPermissionObject(instance_id=InstanceId("instance"), context_id=LEAF),
        RuntimeResourcePermissionObject(
            instance_id=InstanceId("instance"),
            context_id=LEAF,
            resource_kind="operation",
            resource_identity="open",
        ),
    ],
    ids=["workspace", "running-work"],
)
async def test_a_rule_that_forbids_what_the_agent_runs_on_is_refused(
    target: PermissionObject, tmp_path: Path
) -> None:
    service, runtime = _service(tmp_path)
    revision = runtime.states[LEAF].record.revision
    refused = await service.patch_permissions(
        _call("forbid-workspace"),
        LEAF,
        _request(
            revision,
            ObjectPermissionRuleDraft(
                object=target,
                level=PermissionLevel.NONE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
        ),
    )
    assert isinstance(refused, Failure)
    assert "cannot forbid a workspace" in refused.failure().problem.message
    assert runtime.states[LEAF].record.revision == revision
