"""Webhook admission shares Network policy and the Context's one-time grants.

These component cases execute the canonical command/reducer. Host composition
and provider delivery are verified at their separate public boundaries.
"""

from dataclasses import dataclass, replace

import pytest
from helpers.native_run_communication import (
    FamilyContext,
    FamilyKernelContext,
    families,
)
from helpers.reset_origin import ResetThenServeOrigin
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.network import NetworkDestinationRequirement
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.execution.run_webhook_network import (
    RunWebhookNetworkAdmission,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.directives import RunActivation
from perdura.primitive.identities import ContextId, MessageId, RunId, StepId


@dataclass(frozen=True)
class Access:
    context: FamilyContext
    coordinator: ContextAdmissionCoordinator

    async def snapshot(self, caller: ContextCaller):
        self.coordinator.require_held()
        assert (caller.context_id, caller.run_id) == (
            self.context.context_id,
            self.context.run_id,
        )
        return self.context.state


@pytest.fixture
def origin():
    with ResetThenServeOrigin(resets_before_success=0) as running:
        yield running


def _policy(
    context: FamilyContext, rule: ObjectPermissionRule, level: PermissionLevel | None
):
    record = context.state.record
    rules = (
        (rule,)
        if level is None
        else (
            rule,
            rule.model_copy(
                update={
                    "id": "current-endpoint-rule",
                    "level": level,
                    "lifetime": PermissionRuleLifetime.CONTINUING,
                    "goal_epoch": None,
                    "provenance": PermissionRuleProvenance.OPERATOR_EDIT,
                }
            ),
        )
    )
    record = record.model_copy(
        update={
            "declarations": record.declarations.model_copy(
                update={"permissions": PermissionConfiguration(rules=rules)}
            )
        }
    )
    context.state = context.state.model_copy(update={"record": record})
    return resolve_context(ContextLineage(nodes=(record,)))


def _fixture(
    tmp_path,
    origin,
    level: PermissionLevel | None = None,
    *,
    network: bool = True,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
):
    context, _, interactions = families(tmp_path)
    requirement = network_endpoint_requirement(
        NetworkDestinationRequirement(host=origin.host, port=origin.port),
        instance_id=LOCAL_INSTANCE_ID,
        namespace=NetworkNamespace.HOST,
        level=PermissionLevel.READ_WRITE,
    )
    grant = ObjectPermissionRule(
        id="approved-webhook",
        object=requirement.object,
        level=requirement.level,
        lifetime=PermissionRuleLifetime.TASK,
        owner_context_id=context.context_id,
        goal_epoch=context.state.record.permission_goal_epoch,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )
    configuration = _policy(context, grant, level)
    source = OperationRecord(
        context_id=context.context_id,
        run_id=context.run_id,
        operation_id=context.operation_id,
        origin=StepOperationOrigin(step_id=context.step_id),
        request=SyscallRequest(
            name=SyscallName("event.webhook.register"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("source-request"),
        requested_at=context.clock(),
        deadline_at=None,
        phase=OperationPhase.EXECUTING,
    )
    context.state = context.state.model_copy(
        update={
            "operations": context.state.operations.model_copy(
                update={"operations": (source,)}
            )
        }
    )
    run = context.state.run(context.run_id).model_copy(
        update={"configuration": configuration}
    )
    run = run.model_copy(
        update={
            "configuration": run.configuration.model_copy(
                update={
                    "settings": run.configuration.settings.model_copy(
                        update={"network": network, "approval": approval}
                    )
                }
            )
        }
    )
    context.state = context.state.with_execution(run)
    coordinator = ContextAdmissionCoordinator()
    adapter = RunWebhookNetworkAdmission(
        caller=ContextCaller(
            context_id=context.context_id,
            run_id=context.run_id,
            operation_id=context.operation_id,
        ),
        step_id=context.step_id,
        activation=RunActivation(
            file_policy=CurrentFilePolicy(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=context.state.record.context_id,
                goal_epoch=context.state.record.permission_goal_epoch,
                lineage=ContextLineage(nodes=(context.state.record,)),
            ),
            goal_signature=context.state.record.goal_signature,
            run=run,
            attempt=run.attempt,
            settings=configuration.settings,
        ),
        access=Access(context, coordinator),
        coordinator=coordinator,
        network_admission=FamilyKernelContext(interactions),
    )
    return adapter, context, grant


async def test_a_matching_grant_admits_every_registration_of_its_task(tmp_path, origin):
    adapter, context, grant = _fixture(tmp_path, origin)
    async with adapter.coordinator.hold():
        await adapter.admit_held(origin.url, reason="Receive updates")
        await adapter.admit_held(origin.url, reason="Retry")
    assert grant in context.state.record.declarations.permissions.rules
    assert context.commands == []
    assert origin.connection_count == 0


async def test_network_on_admits_without_a_stored_rule(tmp_path, origin):
    adapter, context, grant = _fixture(tmp_path, origin)
    record = context.state.record
    permissions = record.declarations.permissions
    record = record.model_copy(
        update={
            "declarations": record.declarations.model_copy(
                update={
                    "permissions": permissions.model_copy(
                        update={
                            "rules": tuple(
                                rule for rule in permissions.rules if rule != grant
                            )
                        }
                    )
                }
            )
        }
    )
    context.state = context.state.model_copy(update={"record": record})
    async with adapter.coordinator.hold():
        await adapter.admit_held(origin.url, reason="Receive updates")
    assert grant not in context.state.record.declarations.permissions.rules
    assert context.commands == []
    assert origin.connection_count == 0


async def test_network_off_never_denies_even_when_a_positive_rule_is_stored(
    tmp_path, origin
):
    adapter, context, grant = _fixture(
        tmp_path,
        origin,
        network=False,
        approval=ApprovalPolicy.NEVER,
    )
    async with adapter.coordinator.hold():
        with pytest.raises(PermissionDeniedError):
            await adapter.admit_held(origin.url, reason="Receive updates")
    assert grant in context.state.record.declarations.permissions.rules
    [admission] = context.commands
    assert not admission.data.post.content.request.waits_for_decision
    assert admission.data.operation_id is None
    assert origin.connection_count == 0


@pytest.mark.parametrize(
    "target",
    [
        "https://other.example.test",
        "https://hooks.example.test:8443",
        "http://169.254.169.254",
    ],
)
async def test_an_unmatched_or_unaddressable_endpoint_is_not_admitted_by_the_grant(
    tmp_path, origin, target
):
    adapter, context, grant = _fixture(tmp_path, origin, network=False)
    async with adapter.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as refused:
            await adapter.admit_held(target, reason="Receive updates")
    assert grant in context.state.record.declarations.permissions.rules
    assert refused.value.pending_approvals
    assert context.commands
    assert all(
        item.requirement.object != grant.object
        for item in refused.value.pending_approvals
    )


@pytest.mark.parametrize("owner", ["context", "run", "step", "attempt"])
async def test_admission_refuses_a_foreign_or_expired_owner(tmp_path, origin, owner):
    adapter, context, grant = _fixture(tmp_path, origin)
    if owner == "context":
        adapter = replace(
            adapter,
            caller=adapter.caller.model_copy(
                update={"context_id": ContextId("foreign")}
            ),
        )
    elif owner == "run":
        adapter = replace(
            adapter,
            caller=adapter.caller.model_copy(update={"run_id": RunId("foreign")}),
        )
    elif owner == "step":
        adapter = replace(adapter, step_id=StepId("foreign"))
    else:
        adapter = replace(
            adapter,
            activation=adapter.activation.model_copy(
                update={"attempt": adapter.activation.attempt + 1}
            ),
        )
    async with adapter.coordinator.hold():
        with pytest.raises(PermissionError):
            await adapter.admit_held(origin.url, reason="Receive updates")
    assert grant in context.state.record.declarations.permissions.rules


async def test_a_task_grant_from_another_goal_epoch_does_not_admit_registration(
    tmp_path, origin
):
    adapter, context, grant = _fixture(tmp_path, origin, network=False)
    expired = grant.model_copy(update={"goal_epoch": grant.goal_epoch + 1})
    _policy(context, expired, None)
    async with adapter.coordinator.hold():
        with pytest.raises(PermissionRequiredError) as refused:
            await adapter.admit_held(origin.url, reason="Receive updates")
    assert refused.value.requirements[0].object.host == origin.host
    assert context.commands
    assert origin.connection_count == 0
