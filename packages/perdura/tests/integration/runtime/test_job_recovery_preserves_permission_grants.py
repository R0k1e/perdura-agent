"""In-sandbox approval stores no rule, and always-allow survives SQLite recovery.

Allow once is host memory for the current goal. It is not an object rule and
does not survive recovery. Always is an instance always-allow entry. A
filesystem or network object rule is not sandbox admission.
"""

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.native_active_run import admit_active_run
from helpers.native_external_runs import native_external_runs
from helpers.native_permission_approval import resolve_native_approval
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, EscalationKind
from perdura.abi.plugin.interaction_protocol import ApprovalDecision
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionObject,
    PermissionRequest,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.app.always_allow_settings import AlwaysAllowSettings
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import MessageId

pytestmark = [
    pytest.mark.contract_family("runtime.context"),
    pytest.mark.no_dashboard_release_input,
]


def _permission(kind, opened, tmp_path):
    instance_id = LOCAL_INSTANCE_ID
    obj: PermissionObject
    if kind == "file":
        selected = tmp_path / "approved-data"
        selected.mkdir(exist_ok=True)
        resources = HostFilesystemResources(None, instance_id=instance_id)
        target = resources.prepare_host_target(
            str(selected), FilesystemObjectExtent.DIRECTORY
        )
        try:
            obj = FilesystemPermissionObject(
                **target.identity.model_dump(), extent=FilesystemObjectExtent.DIRECTORY
            )
        finally:
            target.close()
            resources.close()
    elif kind == "network":
        obj = NetworkEndpointPermissionObject(
            instance_id=instance_id,
            namespace=NetworkNamespace.TASK,
            host="api.example.com",
            port=443,
        )
    elif kind == "context":
        personal_id = opened.instance.state.contexts.personal_context_id
        assert personal_id is not None
        obj = ContextPermissionObject(instance_id=instance_id, context_id=personal_id)
    else:
        raise ValueError(kind)
    return PermissionRequest(
        requirements=(PermissionRequirement(object=obj, level=PermissionLevel.READ),),
        reason="Use this selected object",
    )


async def _lineage(opened, state, *, network: bool | None = None):
    records = [state.record]
    while records[-1].parent_context_id is not None:
        parent = await view_context(opened.contexts, records[-1].parent_context_id)
        records.append(parent.record)
    settings = opened.instance.state.settings
    return ContextLineage(
        nodes=tuple(reversed(records)),
        sandbox=settings.sandbox,
        approval=settings.approval,
        network=settings.network if network is None else network,
        always_allow=tuple(settings.always_allow),
    )


def _approval_rules(state, request_ids):
    return tuple(
        rule
        for rule in state.record.declarations.permissions.rules
        if rule.approval_message_id in request_ids
    )


def _requirements(permissions):
    return tuple(
        requirement
        for permission in permissions
        for requirement in permission.requirements
    )


def _domain_rule_facts(state, request_ids):
    """What a granted domain object stored on the requesting Context."""

    return tuple(
        (rule.object, rule.level, rule.lifetime, rule.provenance, rule.owner_context_id)
        for rule in _approval_rules(state, request_ids)
    )


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ("file", "network"))
async def test_an_in_sandbox_approval_stores_no_rule(tmp_path: Path, kind: str) -> None:
    async with native_external_runs(tmp_path / "instance") as first:
        context_id, _, claim = await admit_active_run(first)
        permissions = (_permission(kind, first, tmp_path),)
        key = f"granted-{kind}"
        approved, _ = await resolve_native_approval(
            first,
            context_id,
            claim,
            permissions=permissions,
            decision=ApprovalDecision.APPROVE,
            request_key=key,
        )
        request_ids = (MessageId(f"{key}:request"),)
        requirements = _requirements(permissions)
        assert _approval_rules(approved, request_ids) == ()
        # Allow once is not a stored task grant, so the next goal epoch is
        # the same sandbox decision.
        for epoch in (
            approved.record.permission_goal_epoch,
            approved.record.permission_goal_epoch + 1,
        ):
            decision = resolve_context_permissions(
                await _lineage(first, approved),
                requirements,
                goal_epoch=epoch,
            )
            assert decision.allowed == requirements
            assert decision.missing == decision.denied == ()
        if kind == "network":
            leaving = resolve_context_permissions(
                await _lineage(first, approved, network=False),
                requirements,
                goal_epoch=approved.record.permission_goal_epoch,
            )
            assert leaving.missing == requirements
            assert leaving.allowed == ()
    async with native_external_runs(tmp_path / "instance", recover=True) as restarted:
        recovered = await view_context(restarted.contexts, context_id)
        assert _approval_rules(recovered, request_ids) == ()
        decision = resolve_context_permissions(
            await _lineage(restarted, recovered),
            requirements,
            goal_epoch=recovered.record.permission_goal_epoch,
        )
        assert decision.allowed == requirements
        assert decision.missing == decision.denied == ()
        if kind == "network":
            leaving = resolve_context_permissions(
                await _lineage(restarted, recovered, network=False),
                requirements,
                goal_epoch=recovered.record.permission_goal_epoch,
            )
            assert leaving.missing == requirements
            assert leaving.allowed == ()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("decision", "stores_rule"),
    ((ApprovalDecision.APPROVE, False), (ApprovalDecision.ALWAYS, True)),
)
async def test_a_domain_object_approval_stores_one_rule_on_the_requesting_context(
    tmp_path: Path, decision: ApprovalDecision, stores_rule: bool
) -> None:
    """Always allow stores one rule; Allow once on code's card admits one call."""
    async with native_external_runs(tmp_path / "instance") as first:
        context_id, _, claim = await admit_active_run(first)
        permissions = (_permission("context", first, tmp_path),)
        key = f"granted-domain-{decision.value}"
        approved, _ = await resolve_native_approval(
            first,
            context_id,
            claim,
            permissions=permissions,
            decision=decision,
            request_key=key,
        )
        request_ids = (MessageId(f"{key}:request"),)
        (requirement,) = _requirements(permissions)
        expected = (
            (
                (
                    requirement.object,
                    requirement.level,
                    PermissionRuleLifetime.CONTINUING,
                    PermissionRuleProvenance.APPROVED_REQUEST,
                    context_id,
                ),
            )
            if stores_rule
            else ()
        )
        assert _domain_rule_facts(approved, request_ids) == expected
    async with native_external_runs(tmp_path / "instance", recover=True) as restarted:
        recovered = await view_context(restarted.contexts, context_id)
        assert _domain_rule_facts(recovered, request_ids) == expected


@pytest.mark.anyio
async def test_always_allow_survives_instance_recovery_and_covers_a_leaving(
    tmp_path: Path,
) -> None:
    async with native_external_runs(tmp_path / "instance") as first:
        context_id, _, claim = await admit_active_run(first)
        permissions = tuple(
            _permission(kind, first, tmp_path)
            for kind in ("file", "network", "context")
        )
        parent_id = (
            await view_context(first.contexts, context_id)
        ).record.parent_context_id
        assert parent_id is not None
        parent = await view_context(first.contexts, parent_id)
        approved, _ = await resolve_native_approval(
            first,
            context_id,
            claim,
            permissions=permissions,
            decision=ApprovalDecision.ALWAYS,
            request_key="continuing-selected-objects",
        )
        request_ids = (MessageId("continuing-selected-objects:request"),)
        requirements = _requirements(permissions)
        context_object = next(
            requirement.object
            for requirement in requirements
            if isinstance(requirement.object, ContextPermissionObject)
        )
        # Only the domain object is stored; the sandbox leavings are not.
        assert [rule.object for rule in _approval_rules(approved, request_ids)] == [
            context_object
        ]
        assert first.instance.state.settings.always_allow == ()
        assert (
            await view_context(first.contexts, parent.record.context_id)
        ).record == parent.record
        open_decision = resolve_context_permissions(
            await _lineage(first, approved),
            requirements,
            goal_epoch=approved.record.permission_goal_epoch,
        )
        assert open_decision.allowed == requirements
        network = next(
            requirement
            for requirement in requirements
            if isinstance(requirement.object, NetworkEndpointPermissionObject)
        )
        blocked = resolve_context_permissions(
            await _lineage(first, approved, network=False),
            (network,),
            goal_epoch=approved.record.permission_goal_epoch,
        )
        assert blocked.missing == (network,)
        entry = AlwaysAllowEntry(
            kind=EscalationKind.NETWORK, target="api.example.com:443"
        )
        await AlwaysAllowSettings(first.instance).save(
            (entry,), seed="selected-network-leaving"
        )
        assert first.instance.state.settings.always_allow == (entry,)
        covered = resolve_context_permissions(
            await _lineage(first, approved, network=False),
            (network,),
            goal_epoch=approved.record.permission_goal_epoch + 1,
        )
        assert covered.allowed == (network,)
        assert covered.missing == covered.denied == ()
    async with native_external_runs(tmp_path / "instance", recover=True) as restarted:
        recovered = await view_context(restarted.contexts, context_id)
        assert [rule.object for rule in _approval_rules(recovered, request_ids)] == [
            context_object
        ]
        assert restarted.instance.state.settings.always_allow == (entry,)
        covered = resolve_context_permissions(
            await _lineage(restarted, recovered, network=False),
            (network,),
            goal_epoch=recovered.record.permission_goal_epoch,
        )
        assert covered.allowed == (network,)
        assert covered.missing == covered.denied == ()
