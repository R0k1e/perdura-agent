"""Exact endpoint fixtures using the real live resolver, without card persistence."""

from collections.abc import Mapping
from types import MappingProxyType

from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkDestinationRequirement,
    NetworkStreamPolicy,
    TaskEgressUpstreamProxy,
)
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry, ApprovalPolicy
from perdura.abi.plugin.network_permission import network_endpoint_requirement
from perdura.abi.plugin.permission import (
    NetworkNamespace,
    ObjectPermissionRule,
    PermissionConfiguration,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequiredError,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PermissionUnavailableError,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.resolution import ContextLineage
from perdura.primitive.identities import ContextId, InstanceId, MessageId

_INSTANCE = InstanceId("web-network-fixture")
_CONTEXT = ContextId("web-network-context")


class _Lineage:
    def __init__(
        self,
        rules: tuple[ObjectPermissionRule, ...],
        *,
        network: bool = True,
        approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    ):
        self.network = network
        self.approval = approval
        self.current = ContextLineage(
            nodes=(
                ContextRecord(
                    context_id=_CONTEXT,
                    parent_context_id=None,
                    layer=AgentRole.PERSONAL,
                    title="Web network fixture",
                    instructions="",
                    declarations=ContextDeclarations(
                        permissions=PermissionConfiguration(rules=rules)
                    ),
                ),
            ),
            network=network,
            approval=approval,
        )

    async def lineage(self, context_id: ContextId) -> ContextLineage:
        assert context_id == _CONTEXT
        return self.current


class _Admission:
    def __init__(
        self,
        rules: tuple[ObjectPermissionRule, ...],
        *,
        network: bool = True,
        approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    ):
        self.live = ContextLivePermissions(
            _CONTEXT, _Lineage(rules, network=network, approval=approval)
        )

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> None:
        decision = await self.live.resolve(requirements, ownership=ownership)
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            # These IDs identify this unit fixture's refusal, not committed cards.
            raise PermissionRequiredError(
                requirements=decision.missing,
                request_message_ids=tuple(
                    MessageId(f"web-fixture-card-{index}")
                    for index, _ in enumerate(decision.missing)
                ),
            )


def task_http_authority(
    *allowed: NetworkDestinationRequirement,
    denied: tuple[NetworkDestinationRequirement, ...] = (),
    network: bool = True,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
) -> TaskEgressAuthority:
    rules = tuple(
        ObjectPermissionRule(
            id=f"endpoint-{index}",
            object=network_endpoint_requirement(
                destination,
                instance_id=_INSTANCE,
                namespace=NetworkNamespace.TASK,
                level=PermissionLevel.READ_WRITE,
            ).object,
            level=level,
            lifetime=PermissionRuleLifetime.CONTINUING,
            owner_context_id=_CONTEXT,
            provenance=PermissionRuleProvenance.OPERATOR_EDIT,
        )
        for index, (level, destination) in enumerate(
            (level, destination)
            for level, endpoints in (
                (PermissionLevel.READ_WRITE, allowed),
                (PermissionLevel.NONE, denied),
            )
            for destination in endpoints
        )
    )
    return TaskEgressAuthority(
        admission=_Admission(rules, network=network, approval=approval),
        instance_id=_INSTANCE,
    )


class EndpointPolicyAdmission:
    """Resolve current exact endpoint rules without pretending a card was stored."""

    def __init__(
        self,
        rules: tuple[ObjectPermissionRule, ...] = (),
        *,
        network: bool = True,
        approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
        always_allow: tuple[AlwaysAllowEntry, ...] = (),
    ) -> None:
        self.source = _Lineage(rules, network=network, approval=approval)
        self.source.current = self.source.current.model_copy(
            update={"always_allow": always_allow}
        )
        self.live = ContextLivePermissions(_CONTEXT, self.source)

    def set_rules(self, rules: tuple[ObjectPermissionRule, ...]) -> None:
        record = self.source.current.nodes[-1]
        current = record.model_copy(
            update={
                "declarations": record.declarations.model_copy(
                    update={"permissions": PermissionConfiguration(rules=rules)}
                )
            }
        )
        self.source.current = self.source.current.model_copy(
            update={"nodes": (current,)}
        )

    def set_policy(
        self,
        *,
        network: bool | None = None,
        approval: ApprovalPolicy | None = None,
    ) -> None:
        """Replace the sandbox network switch or approval policy the resolver reads."""

        update: dict[str, object] = {}
        if network is not None:
            update["network"] = network
            self.source.network = network
        if approval is not None:
            update["approval"] = approval
            self.source.approval = approval
        if update:
            self.source.current = self.source.current.model_copy(update=update)

    async def require_permissions(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        reason: str,
        ownership: tuple[PermissionRequirement, ...] = (),
    ) -> None:
        decision = await self.live.resolve(requirements, ownership=ownership)
        if decision.denied:
            raise PermissionDeniedError(decision.denied)
        if decision.missing:
            raise PermissionUnavailableError(decision.missing)


def endpoint_rule(
    host: str,
    port: int,
    *,
    namespace: NetworkNamespace = NetworkNamespace.TASK,
    level: PermissionLevel = PermissionLevel.READ_WRITE,
) -> ObjectPermissionRule:
    requirement = network_endpoint_requirement(
        NetworkDestinationRequirement(host=host, port=port),
        instance_id=_INSTANCE,
        namespace=namespace,
        # A declaration can refuse an object; an effect requirement cannot.
        level=PermissionLevel.READ_WRITE,
    )
    return ObjectPermissionRule(
        id=f"{namespace.value}:{host}:{port}:{level.value}",
        object=requirement.object,
        level=level,
        lifetime=PermissionRuleLifetime.CONTINUING,
        owner_context_id=_CONTEXT,
        provenance=PermissionRuleProvenance.OPERATOR_EDIT,
    )


def endpoint_authority(
    *,
    rules: tuple[ObjectPermissionRule, ...] = (),
    policy: NetworkStreamPolicy = DEFAULT_NETWORK_STREAM_POLICY,
    task_environment: Mapping[str, str] = MappingProxyType({}),
    upstream_proxy: TaskEgressUpstreamProxy | None = None,
    network: bool = True,
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST,
    always_allow: tuple[AlwaysAllowEntry, ...] = (),
) -> TaskEgressAuthority:
    return TaskEgressAuthority(
        admission=EndpointPolicyAdmission(
            rules, network=network, approval=approval, always_allow=always_allow
        ),
        instance_id=_INSTANCE,
        policy=policy,
        task_environment=task_environment,
        upstream_proxy=upstream_proxy,
    )
