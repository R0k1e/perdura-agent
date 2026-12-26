"""Typed authorization grants, blocking rules, and authenticated-setup proof.

Sandbox leavings stay on the instance Always-allow list. An account,
counterpart, or other non-leaving object uses an object permission rule.
A credential admission is not itself that grant.
"""

from __future__ import annotations

from perdura.abi.plugin.credential_admission import (
    MessagingCredentialAdmission,
    MessagingCredentialAdmissionOrigin,
    authenticated_setup_proof_holds,
)
from perdura.abi.plugin.im_profile import IMPluginConfig, IMPluginProfileConfig
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalRuleChange,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    AuthorizationBlock,
    ChannelPermissionObject,
    ContextPermissionObject,
    ExecutionEnvironmentPermissionObject,
    FilesystemPermissionObject,
    McpServerPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    NetworkEndpointPermissionObject,
    ObjectPermissionRule,
    PermissionDeniedError,
    PermissionLevel,
    PermissionObject,
    PermissionRequirement,
    PermissionRuleLifetime,
    PermissionRuleProvenance,
    PluginBindingPermissionObject,
    RuntimeResourcePermissionObject,
    SecretBindingPermissionObject,
    ServicePermissionObject,
    is_person_answered_object,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permission_match import (
    object_covers,
    rule_applies_to_context,
)
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import ContextId, MessageId, SecretRevision

_LEAVING_OBJECTS = (
    FilesystemPermissionObject,
    NetworkEndpointPermissionObject,
    PluginBindingPermissionObject,
    ExecutionEnvironmentPermissionObject,
)

_REACHED_OBJECTS = (
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    ChannelPermissionObject,
    McpServerPermissionObject,
    ServicePermissionObject,
    SecretBindingPermissionObject,
)

STALE_SETUP_REFUSAL = (
    "Messaging authentication evidence changed before use. "
    "Approve a fresh provider setup; a permission card cannot repair it."
)


def is_domain_authorization(requirement: PermissionRequirement) -> bool:
    """Whether a card grant is an object rule rather than a sandbox leaving.

    Filesystem, network, Plugin binding, and execution-environment objects
    are the sandbox leaving families. They keep Always-allow authority even
    when a card lists them. Every other concrete object is a domain grant.
    """

    return not isinstance(requirement.object, _LEAVING_OBJECTS)


def runs_the_agent(target: PermissionObject) -> bool:
    """Whether an Agent itself runs on this object, so no NONE decides it."""

    return isinstance(
        target, (ContextPermissionObject, RuntimeResourcePermissionObject)
    ) and not is_person_answered_object(target)


def authorization_blocks(
    lineage: ContextLineage, requirement: PermissionRequirement
) -> tuple[AuthorizationBlock, ...]:
    """The NONE rules that refuse this object, with their writer.

    A rule that names the object refuses it. A rule for all objects refuses
    what work reaches outside its Context, not what the Context itself runs
    on, such as its Python environment. A sandbox leaving has no rule, nor has
    a Context or the Agent's own running work.
    """

    target = requirement.object
    if isinstance(target, _LEAVING_OBJECTS) or runs_the_agent(target):
        return ()
    reached = is_person_answered_object(target) or isinstance(target, _REACHED_OBJECTS)
    leaf = lineage.nodes[-1]
    return tuple(
        AuthorizationBlock(
            rule_id=rule.id,
            writer_context_id=node.context_id,
            writer_revision=node.revision,
            object=rule.object,
            level=rule.level,
            lifetime=rule.lifetime,
            goal_epoch=rule.goal_epoch,
            broader=_rule_is_broader(rule.object, target, node, leaf),
            requesting_context_id=leaf.context_id,
        )
        for node in lineage.nodes
        for rule in node.declarations.permissions.rules
        if rule.level is PermissionLevel.NONE
        and rule_applies_to_context(
            rule, node.context_id, leaf.context_id, leaf.permission_goal_epoch
        )
        and object_covers(rule.object, target)
        and (reached or not isinstance(rule.object, AllPermissionObjects))
    )


def prohibition_sentence(
    blocks: tuple[AuthorizationBlock, ...], target: PermissionObject
) -> str:
    """What a stored NONE refused, one rule that did and who can change it."""

    block = min(blocks, key=lambda item: item.rule_id)
    named = target.kind.value.replace("_", " ")
    if isinstance(target, SecretBindingPermissionObject):
        named = f"{named} {target.name!r}"
    scope = (
        "all objects" if isinstance(block.object, AllPermissionObjects) else "this one"
    )
    return (
        f"A stored permission rule forbids this {named}. Rule {block.rule_id} for "
        f"{scope} is in the permissions of Context {block.writer_context_id}; "
        "only a person can change it there."
    )


def require_not_forbidden(
    lineage: ContextLineage, *targets: PermissionObject, by_name: bool = False
) -> None:
    """Refuse a use that no call asks for when a stored NONE forbids it.

    ``by_name`` leaves out a rule for all objects.
    """

    for target in targets:
        requirement = PermissionRequirement(object=target, level=PermissionLevel.READ)
        blocks = tuple(
            block
            for block in authorization_blocks(lineage, requirement)
            if not (by_name and isinstance(block.object, AllPermissionObjects))
        )
        if blocks:
            raise PermissionDeniedError(
                (requirement,), refusal=prohibition_sentence(blocks, target)
            )


def _rule_is_broader(
    rule_object: PermissionObject,
    target: PermissionObject,
    node: ContextRecord,
    leaf: ContextRecord,
) -> bool:
    return (
        node.context_id != leaf.context_id
        or isinstance(rule_object, AllPermissionObjects)
        or rule_object != target
    )


def setup_proof_owns(
    lineage: ContextLineage, requirement: PermissionRequirement
) -> bool:
    """Whether this Context's current authenticated setup owns the exact object.

    The owner on the account must be the requesting Context. An Instance or
    ancestor profile is not copied here. A stale revision is a structural
    refusal. A counterpart also needs the profile's setup principal.
    """

    account = _account_of(requirement)
    if account is None or not _account_proof_holds(lineage, account):
        return False
    if isinstance(requirement.object, MessagingAccountPermissionObject):
        return True
    counterpart = requirement.object
    if not isinstance(counterpart, MessagingCounterpartPermissionObject):
        return False
    profile = _selected_profile(lineage.nodes[-1], account)
    return profile is not None and profile.setup_principal == counterpart.counterpart_id


def setup_proof_is_stale(
    lineage: ContextLineage, requirement: PermissionRequirement
) -> bool:
    """An authenticated admission exists for this Context but the proof no longer holds."""

    account = _account_of(requirement)
    if account is None:
        return False
    leaf = lineage.nodes[-1]
    if account.owner != IMProfileOwner.context(leaf.context_id):
        return False
    admission = _admission_for(leaf, account)
    if admission is None or not admission.is_account_setup_proof:
        return False
    return not _account_proof_holds(lineage, account)


def _account_of(
    requirement: PermissionRequirement,
) -> MessagingAccountPermissionObject | None:
    target = requirement.object
    if isinstance(target, MessagingAccountPermissionObject):
        return target
    if isinstance(target, MessagingCounterpartPermissionObject):
        return target.account
    return None


def _account_proof_holds(
    lineage: ContextLineage, account: MessagingAccountPermissionObject
) -> bool:
    leaf = lineage.nodes[-1]
    return authenticated_setup_proof_holds(
        account=account,
        profile=_selected_profile(leaf, account),
        admission=_admission_for(leaf, account),
        owner_context_id=str(leaf.context_id),
        current_revisions=_revision_map(leaf),
    )


def _admission_for(
    node: ContextRecord, account: MessagingAccountPermissionObject
) -> MessagingCredentialAdmission | None:
    """Prefer the authenticated admission when an operator write shares the account."""

    fallback: MessagingCredentialAdmission | None = None
    for configuration in node.declarations.plugin_configurations:
        if str(configuration.name) != account.platform:
            continue
        for admission in configuration.credential_admissions:
            if admission.account != account:
                continue
            if (
                admission.origin
                is MessagingCredentialAdmissionOrigin.AUTHENTICATED_SETUP
            ):
                return admission
            if fallback is None:
                fallback = admission
    return fallback


def _selected_profile(
    node: ContextRecord, account: MessagingAccountPermissionObject
) -> IMPluginProfileConfig | None:
    for configuration in node.declarations.plugin_configurations:
        if str(configuration.name) != account.platform:
            continue
        try:
            parsed = IMPluginConfig.model_validate(configuration.config.values)
        except ValueError:
            return None
        for profile in parsed.profiles:
            if profile.name == account.profile_name and profile.enabled:
                return profile
        return None
    return None


def _revision_map(node: ContextRecord) -> dict[str, SecretRevision]:
    return {str(item.name): item.revision for item in node.declarations.secret_bindings}


def domain_rules_for_approval(
    request: ApprovalRequest,
    *,
    decision: ApprovalDecision,
    owner_context_id: ContextId,
    request_message_id: MessageId,
) -> tuple[ObjectPermissionRule, ...]:
    """Object rules a positive domain answer stores on the requesting Context.

    Sandbox leavings are omitted. A blocked object is omitted too: only an
    explicit rule change may replace its NONE, and that replacement keeps the
    operator provenance of the existing rule.
    """

    if decision is ApprovalDecision.DENY:
        return ()
    blocked = {block.object for block in request.blocks}
    lifetime = (
        PermissionRuleLifetime.TASK
        if decision in {ApprovalDecision.APPROVE, ApprovalDecision.TASK}
        else PermissionRuleLifetime.CONTINUING
    )
    rules: list[ObjectPermissionRule] = []
    for permission in request.permissions:
        for requirement in permission.requirements:
            if (
                not is_domain_authorization(requirement)
                or requirement.object in blocked
            ):
                continue
            rules.append(
                ObjectPermissionRule(
                    id=derive_intent_digest(
                        "approved-object-grant",
                        str(request_message_id),
                        requirement.model_dump_json(),
                        decision.value,
                    ),
                    object=requirement.object,
                    level=requirement.level,
                    lifetime=lifetime,
                    owner_context_id=owner_context_id,
                    goal_epoch=request.goal_epoch
                    if lifetime is PermissionRuleLifetime.TASK
                    else None,
                    provenance=PermissionRuleProvenance.APPROVED_REQUEST,
                    approval_message_id=request_message_id,
                )
            )
    return tuple(rules)


def replace_rules(
    existing: tuple[ObjectPermissionRule, ...],
    changes: tuple[ApprovalRuleChange, ...],
    *,
    writer_context_id: ContextId,
    writer_revision: int,
    goal_epoch: int,
    blocks: tuple[AuthorizationBlock, ...],
) -> tuple[ObjectPermissionRule, ...]:
    """Replace this writer's rules. Refuse a stale revision or a silent NONE bypass."""

    selected = tuple(
        change for change in changes if change.writer_context_id == writer_context_id
    )
    if not selected:
        return existing
    expected = {
        block.rule_id: block
        for block in blocks
        if block.writer_context_id == writer_context_id
    }
    for change in selected:
        block = expected.get(change.rule_id)
        if block is None:
            raise ValueError("Permission review must name the blocking rule")
        if change.lifetime is not PermissionRuleLifetime.CONTINUING:
            raise ValueError(
                "Changing a recorded refusal requires a continuing operator edit; "
                "a task grant cannot restore that refusal when the task ends"
            )
        if change.expected_revision != writer_revision:
            raise ValueError("Permission rule revision is stale")
        if block.broader and not change.acknowledged_broader:
            raise ValueError("A broader permission change must be acknowledged")
    replaced: list[ObjectPermissionRule] = []
    seen: set[str] = set()
    for rule in existing:
        change = next((item for item in selected if item.rule_id == rule.id), None)
        if change is None:
            replaced.append(rule)
            continue
        block = expected[change.rule_id]
        if rule.object != block.object:
            raise ValueError("Permission review target no longer matches this card")
        if rule.owner_context_id != writer_context_id:
            raise ValueError("Permission rule belongs to another Context")
        seen.add(rule.id)
        replaced.append(
            rule.model_copy(
                update={
                    "level": change.level,
                    "lifetime": change.lifetime,
                    "goal_epoch": goal_epoch
                    if change.lifetime is PermissionRuleLifetime.TASK
                    else None,
                    "provenance": PermissionRuleProvenance.OPERATOR_EDIT,
                    "approval_message_id": None,
                }
            )
        )
    if seen != {change.rule_id for change in selected}:
        raise ValueError("Permission review must name a rule this Context stores")
    if len({rule.id for rule in replaced}) != len(replaced):
        raise ValueError("Permission rule identities must be unique within their owner")
    return tuple(replaced)
