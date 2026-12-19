"""Current File policy source for transient native execution artifacts."""

from pathlib import Path
from typing import Self

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import AlwaysAllowEntry
from perdura.abi.plugin.permission import (
    FilesystemPermissionObject,
    ObjectPermissionDecision,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionRequirement,
    PermissionRuleLifetime,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permission_match import level_covers
from perdura.kernel.context.permissions import resolve_context_permissions
from perdura.kernel.context.resolution import ContextLineage, resolved_secrets
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.primitive.identities import ContextId, InstanceId, SecretName
from pydantic import BaseModel, ConfigDict, Field, model_validator


class CurrentFilePolicy(BaseModel):
    """A full current lineage proof, never another permission evaluator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: InstanceId
    context_id: ContextId
    goal_epoch: int = Field(ge=0)
    lineage: ContextLineage
    agent_root: Path | None = None
    workspace_root: Path | None = None
    personal_root: Path | None = None
    home: Path | None = None
    # Grants of the one subscription this policy observes for: the Context's
    # workspace grants and the Allow once its registration took.
    granted: tuple[AlwaysAllowEntry, ...] = ()
    # The scheduled command this policy launches for. Its process may write
    # the paths outside the writable roots a grant covers for it.
    subscription_id: str | None = None

    @model_validator(mode="after")
    def _require_actual_leaf(self) -> Self:
        leaf = self.lineage.nodes[-1]
        if (
            leaf.context_id != self.context_id
            or leaf.permission_goal_epoch != self.goal_epoch
        ):
            raise ValueError(
                "File policy must describe its actual Context and goal epoch"
            )
        return self

    def keeps_authority_of(self, earlier: Self) -> bool:
        """Whether this policy provably allows everything ``earlier`` allowed.

        Running code and its process stay when this holds. Each declaration
        whose direction can be read is compared as granted or refused; every
        other field must be unchanged, so a mixed, unread or narrowed change
        does not hold. Titles, instructions and control metadata carry no
        authority and are not compared.
        """

        before, after = earlier.lineage, self.lineage
        return (
            _without_judged_fields(self) == _without_judged_fields(earlier)
            and set(earlier.granted) <= set(self.granted)
            and _SANDBOX_ORDER.index(before.sandbox)
            <= _SANDBOX_ORDER.index(after.sandbox)
            and before.network <= after.network
            and set(before.always_allow) <= set(after.always_allow)
            and [_node_identity(node) for node in before.nodes]
            == [_node_identity(node) for node in after.nodes]
            and all(
                set(old.declarations.resource_grants)
                <= set(new.declarations.resource_grants)
                and _rules_keep(
                    old.declarations.permissions.rules,
                    new.declarations.permissions.rules,
                )
                for old, new in zip(before.nodes, after.nodes, strict=True)
            )
            and _secrets_keep(before, after)
        )

    def resolve(
        self,
        requirements: tuple[PermissionRequirement, ...],
        *,
        ownership: tuple[PermissionRequirement, ...] = (),
        refusal_aliases: tuple[
            tuple[PermissionRequirement, tuple[FilesystemPermissionObject, ...]], ...
        ] = (),
    ) -> ObjectPermissionDecision:
        if any(item.object.instance_id != self.instance_id for item in requirements):
            raise ValueError("File execution requirements belong to another Instance")
        return resolve_context_permissions(
            self.lineage,
            requirements,
            goal_epoch=self.goal_epoch,
            ownership=ownership,
            refusal_aliases=refusal_aliases,
            agent_root=self.agent_root,
            workspace_root=self.workspace_root,
            personal_root=self.personal_root,
            home=self.home,
            granted=self.granted,
        )


# Each mode permits everything the one before it permits.
_SANDBOX_ORDER = (
    SandboxMode.READ_ONLY,
    SandboxMode.WORKSPACE_WRITE,
    SandboxMode.FULL_ACCESS,
)


def _without_judged_fields(policy: CurrentFilePolicy) -> tuple[object, ...]:
    """Everything but the fields the comparison reads the direction of."""

    lineage = policy.lineage
    return (
        policy.model_dump(exclude={"lineage", "granted"}),
        lineage.model_dump(exclude={"nodes", "sandbox", "network", "always_allow"}),
        [
            node.declarations.model_dump(
                exclude={
                    "permissions",
                    "resource_grants",
                    "secret_bindings",
                    "disabled_secrets",
                }
            )
            for node in lineage.nodes
        ],
    )


def _node_identity(node: ContextRecord) -> tuple[object, ...]:
    return (
        node.context_id,
        node.parent_context_id,
        node.layer,
        node.lifecycle,
        node.permission_goal_epoch,
    )


def _rules_keep(
    before: tuple[ObjectPermissionRule, ...], after: tuple[ObjectPermissionRule, ...]
) -> bool:
    """Every grant still stands and no new denial appears.

    Rules are read together, never by order: a grant only adds and a denial
    only refuses. A rule's id and provenance decide nothing.
    """

    def same_scope(left: ObjectPermissionRule, right: ObjectPermissionRule) -> bool:
        return (
            left.object == right.object
            and left.lifetime is right.lifetime
            and left.owner_context_id == right.owner_context_id
            and left.goal_epoch == right.goal_epoch
        )

    def keeps_scope(old: ObjectPermissionRule, new: ObjectPermissionRule) -> bool:
        return same_scope(old, new) or (
            new.lifetime is PermissionRuleLifetime.CONTINUING
            and old.object == new.object
            and old.owner_context_id == new.owner_context_id
        )

    return all(
        any(
            keeps_scope(old, new) and level_covers(new.level, old.level)
            for new in after
        )
        for old in before
        if old.level is not PermissionLevel.NONE
    ) and all(
        any(
            same_scope(old, new) and old.level is PermissionLevel.NONE for old in before
        )
        for new in after
        if new.level is PermissionLevel.NONE
    )


def _secrets_keep(before: ContextLineage, after: ContextLineage) -> bool:
    """Every secret the Context could use is still the same binding.

    A new value keeps its binding, but an account proved with the old value
    loses that proof, so with a proved account the value must be unchanged.
    """

    proved = any(
        configuration.credential_admissions
        for node in before.nodes
        for configuration in node.declarations.plugin_configurations
    )
    current = _usable_secrets(after)
    return all(
        (held := current.get(name)) is not None
        and held[0] == owner
        and held[1].binding_identity == binding.binding_identity
        and (not proved or held[1].revision == binding.revision)
        for name, (owner, binding) in _usable_secrets(before).items()
    )


def _usable_secrets(
    lineage: ContextLineage,
) -> dict[SecretName, tuple[ContextId, InstanceSecretBinding]]:
    """The binding each name resolves to, with the Context that declares it."""

    return {
        secret.name: (secret.origin.context_id, secret.binding)
        for secret in resolved_secrets(lineage)
        if secret.binding is not None
    }
