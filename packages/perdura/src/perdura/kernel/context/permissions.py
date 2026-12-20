"""Decide whether an effect is inside the sandbox or one of five leavings."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path, PurePath

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    CommandSelector,
    EscalationKind,
    GrantExtent,
    allow_covers,
    boundary_refusal,
    command_item_target,
    command_runs_any_code,
    command_text,
    path_is_protected,
    path_is_temporary,
    protected_path_roots,
)
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    AuthorizationBlock,
    ChannelPermissionObject,
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    McpServerPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    NetworkEndpointPermissionObject,
    ObjectPermissionDecision,
    ObjectPermissionRule,
    PermissionLevel,
    PermissionObject,
    PermissionRequirement,
    PluginBindingPermissionObject,
    PythonEnvironmentPermissionObject,
    is_person_answered_object,
)
from perdura.kernel.context.authorization import (
    STALE_SETUP_REFUSAL,
    authorization_blocks,
    setup_proof_is_stale,
    setup_proof_owns,
)
from perdura.kernel.context.permission_match import (
    level_covers,
    object_covers,
    rule_applies_to_context,
)
from perdura.kernel.context.resolution import ContextLineage

_allow_once: ContextVar[tuple[AlwaysAllowEntry, ...]] = ContextVar(
    "perdura_allow_once",
    default=(),
)


@dataclass
class _ContextGrants:
    goal_epoch: int
    # Workspace answers given on this Host, read at once; the Context records
    # the same grants durably.
    workspace: tuple[AlwaysAllowEntry, ...] = ()
    # Allow once answers not yet taken by a call, by their card.
    once: dict[str, tuple[AlwaysAllowEntry, ...]] = field(default_factory=dict)
    # Cards whose Allow once a call took. A later copy of the answer is ignored.
    spent: set[str] = field(default_factory=set)
    # Allow once grants a Step took, read by every later call of that Step.
    taken: dict[str, list[AlwaysAllowEntry]] = field(default_factory=dict)
    # Allow once grants a subscription's registration took, read by every
    # observation and action of that subscription while the epoch lasts.
    subscriptions: dict[str, list[AlwaysAllowEntry]] = field(default_factory=dict)


class HostApprovalGrants:
    """Approvals one Host holds in memory, never the process.

    An Allow once grant waits for the one call that takes it, and then holds
    for that call's Step, or for the subscription the call registers until
    the subscription ends or the authorization epoch advances. A workspace
    answer given on this Host is held here too, so calls read it before they
    read the Context's snapshot again; the Context records it durably. A
    newer epoch retires the prior epoch's grants. A late answer or read of an
    older epoch cannot revive its authority or clear the newer epoch.
    """

    def __init__(self) -> None:
        self._contexts: dict[str, _ContextGrants] = {}

    def _current(self, context_id: str, goal_epoch: int) -> _ContextGrants | None:
        current = self._contexts.get(context_id)
        if current is not None and current.goal_epoch == goal_epoch:
            return current
        if current is None or current.goal_epoch < goal_epoch:
            fresh = _ContextGrants(goal_epoch)
            self._contexts[context_id] = fresh
            return fresh
        return None

    def entries_for(
        self, context_id: str, goal_epoch: int
    ) -> tuple[AlwaysAllowEntry, ...]:
        current = self._current(context_id, goal_epoch)
        return () if current is None else current.workspace

    def grant(
        self,
        context_id: str,
        goal_epoch: int,
        entries: tuple[AlwaysAllowEntry, ...],
    ) -> None:
        current = self._current(context_id, goal_epoch)
        if current is None:
            return
        current.workspace = tuple(dict.fromkeys((*current.workspace, *entries)))

    def grant_once(
        self,
        context_id: str,
        goal_epoch: int,
        message_id: str,
        entries: tuple[AlwaysAllowEntry, ...],
    ) -> None:
        current = self._current(context_id, goal_epoch)
        if current is None or not entries or message_id in current.spent:
            return
        current.once[message_id] = entries

    def take_once(
        self, context_id: str, goal_epoch: int, message_id: str
    ) -> tuple[AlwaysAllowEntry, ...]:
        """Spend one card's Allow once for the calling operation."""
        current = self._current(context_id, goal_epoch)
        if current is None:
            return ()
        current.spent.add(message_id)
        return current.once.pop(message_id, ())

    def taken_by(
        self, context_id: str, goal_epoch: int, holder: str
    ) -> list[AlwaysAllowEntry]:
        """The Allow once grants one Step took, shared by its calls."""
        current = self._current(context_id, goal_epoch)
        if current is None:
            return []
        return current.taken.setdefault(holder, [])

    def held_by_subscription(
        self, context_id: str, goal_epoch: int, subscription_id: str
    ) -> list[AlwaysAllowEntry]:
        """The Allow once grants a subscription's registration took."""
        current = self._current(context_id, goal_epoch)
        if current is None:
            return []
        return current.subscriptions.setdefault(subscription_id, [])

    def hold_for_subscription(
        self,
        context_id: str,
        goal_epoch: int,
        subscription_id: str,
        entries: tuple[AlwaysAllowEntry, ...],
    ) -> None:
        """Hold an Allow once answered on a card that subscription raised."""
        held = self.held_by_subscription(context_id, goal_epoch, subscription_id)
        held.extend(entry for entry in entries if entry not in held)

    def subscription_entries(
        self, context_id: str, goal_epoch: int, subscription_id: str
    ) -> tuple[AlwaysAllowEntry, ...]:
        """What one subscription's observation or action may use: the
        workspace answers held here and the Allow once grants its registration
        took."""
        current = self._current(context_id, goal_epoch)
        if current is None:
            return ()
        return tuple(
            dict.fromkeys(
                (*current.workspace, *current.subscriptions.get(subscription_id, ()))
            )
        )

    def unspent_once(
        self, context_id: str, goal_epoch: int
    ) -> tuple[tuple[str, tuple[AlwaysAllowEntry, ...]], ...]:
        current = self._current(context_id, goal_epoch)
        return () if current is None else tuple(current.once.items())


def record_answer_grants(
    grants: HostApprovalGrants,
    context_id: str,
    goal_epoch: int,
    *,
    message_id: str,
    once: bool,
    entries: tuple[AlwaysAllowEntry, ...],
    subscription: str | None = None,
) -> None:
    """Hold one answered card's sandbox grants on this Host.

    Allow once waits for the one call that takes it; on a card a
    subscription raised, that subscription holds it for its later firings in
    this epoch. A workspace or always answer is held for the current epoch;
    the Context records a workspace answer durably as well.
    """

    if once and subscription is not None:
        grants.hold_for_subscription(context_id, goal_epoch, subscription, entries)
    elif once:
        grants.grant_once(context_id, goal_epoch, message_id, entries)
    else:
        grants.grant(context_id, goal_epoch, entries)


@dataclass(frozen=True)
class _ApprovalScope:
    grants: HostApprovalGrants
    context_id: str
    goal_epoch: int
    # The workspace grants the Context's snapshot held when the call bound.
    workspace: tuple[AlwaysAllowEntry, ...]
    # Allow once grants this call, or its Step, took; every later check of
    # it reads them, and no other call or Step does.
    taken: list[AlwaysAllowEntry]
    # The same grants, held for the subscription this call registers.
    held: list[AlwaysAllowEntry] | None = None

    def take(self, entries: tuple[AlwaysAllowEntry, ...]) -> None:
        for holder in (self.taken, self.held):
            if holder is not None:
                holder.extend(entry for entry in entries if entry not in holder)


_approval_scope: ContextVar[_ApprovalScope | None] = ContextVar(
    "perdura_approval_scope", default=None
)


def always_allow_from_rules(
    rules: tuple[ObjectPermissionRule, ...],
    *,
    home: PurePath,
    instance_private_root: PurePath | None = None,
) -> tuple[AlwaysAllowEntry, ...]:
    """Turn stored permission rules that name a leaving into always-allow entries.

    A rule that names no leaving, and every stored denial, is dropped. The
    result replaces those rules; it does not consult them again.
    """

    entries: list[AlwaysAllowEntry] = []
    for rule in rules:
        if rule.level is PermissionLevel.NONE:
            continue
        for entry in _entries_for_rule(
            rule, home=home, instance_private_root=instance_private_root
        ):
            if entry not in entries:
                entries.append(entry)
    return tuple(entries)


def _entries_for_rule(
    rule: ObjectPermissionRule,
    *,
    home: PurePath,
    instance_private_root: PurePath | None,
) -> tuple[AlwaysAllowEntry, ...]:
    target = rule.object
    if isinstance(target, AllPermissionObjects):
        return tuple(AlwaysAllowEntry(kind=kind, target="*") for kind in EscalationKind)
    if isinstance(target, FilesystemPermissionObject):
        protected = path_is_protected(
            PurePath(target.path),
            home=home,
            instance_private_root=instance_private_root,
        )
        extent = (
            GrantExtent.CONTAINING
            if target.extent is FilesystemObjectExtent.DIRECTORY
            else GrantExtent.EXACT
        )
        if rule.level is PermissionLevel.READ:
            if not protected:
                return ()
            return (
                AlwaysAllowEntry(
                    kind=EscalationKind.READ_PROTECTED,
                    target=target.path,
                    extent=extent,
                ),
            )
        entries = [
            AlwaysAllowEntry(
                kind=EscalationKind.WRITE_OUTSIDE, target=target.path, extent=extent
            )
        ]
        if protected:
            entries.append(
                AlwaysAllowEntry(
                    kind=EscalationKind.READ_PROTECTED,
                    target=target.path,
                    extent=extent,
                )
            )
        return tuple(entries)
    if isinstance(target, ExecutionEnvironmentPermissionObject):
        if target.boundary is ExecutionEnvironmentBoundary.SANDBOX:
            return ()
        return (
            escalation_item(EscalationKind.SHELL_EXTERNAL, target_requirement(rule)),
        )
    if isinstance(target, PluginBindingPermissionObject):
        if rule.level is not PermissionLevel.READ_WRITE:
            return ()
        return (
            AlwaysAllowEntry(
                kind=EscalationKind.PLUGIN_CHANGE, target=target.package_name
            ),
        )
    if isinstance(target, NetworkEndpointPermissionObject):
        return (
            AlwaysAllowEntry(
                kind=EscalationKind.NETWORK, target=f"{target.host}:{target.port}"
            ),
        )
    return ()


def note_allow_once(
    entries: tuple[AlwaysAllowEntry, ...],
    *,
    spent: tuple[str, ...] = (),
) -> None:
    """Admit the calling operation on Allow once answers to its cards.

    ``spent`` names those cards, so the same answer cannot admit a later call.
    """
    scope = _approval_scope.get()
    if scope is not None:
        for message_id in spent:
            scope.grants.take_once(scope.context_id, scope.goal_epoch, message_id)
        scope.take(entries)
        return
    if entries:
        _allow_once.set((*_allow_once.get(), *entries))


def note_workspace_grants(entries: tuple[AlwaysAllowEntry, ...]) -> None:
    """Admit this Context's later calls within the scopes a person chose."""
    if not entries:
        return
    scope = _approval_scope.get()
    if scope is not None:
        scope.grants.grant(scope.context_id, scope.goal_epoch, entries)
        return
    _allow_once.set((*_allow_once.get(), *entries))


def current_allow_once() -> tuple[AlwaysAllowEntry, ...]:
    """The workspace grants and the Allow once grants this call already took."""
    scope = _approval_scope.get()
    if scope is not None:
        return (
            *scope.workspace,
            *scope.grants.entries_for(scope.context_id, scope.goal_epoch),
            *scope.taken,
            *(scope.held or ()),
        )
    return _allow_once.get()


def _take_allow_once(item: AlwaysAllowEntry) -> bool:
    """Spend one unspent Allow once that covers this item for this call."""
    scope = _approval_scope.get()
    if scope is None:
        return False
    for message_id, entries in scope.grants.unspent_once(
        scope.context_id, scope.goal_epoch
    ):
        if any(allow_covers(entry, item) for entry in entries):
            scope.take(
                scope.grants.take_once(scope.context_id, scope.goal_epoch, message_id)
            )
            return True
    return False


@contextmanager
def bind_approval_grants(
    grants: HostApprovalGrants,
    context_id: str,
    goal_epoch: int,
    *,
    workspace: tuple[AlwaysAllowEntry, ...] = (),
    step: str | None = None,
    subscription: str | None = None,
    reads_subscription: str | None = None,
) -> Iterator[None]:
    """Project this Context's workspace grants and this Host's Allow once
    answers into one call.

    ``workspace`` is the workspace grants the Context's snapshot holds; a
    workspace answer this Host records while the call runs is read too.
    An Allow once a call takes is read by every later check of that call.
    When the call names its Step, the Step's later calls read it too: one
    Python action such as a file write reaches the Host as several calls.
    When the call registers a subscription, the subscription holds it for
    its observations and actions until it ends or the epoch does. A call one
    subscription makes, such as a scheduled command's firing, reads what
    that subscription holds and holds nothing it takes. No other Step and
    no other binding reads it.
    """
    grants.entries_for(context_id, goal_epoch)
    taken = [] if step is None else grants.taken_by(context_id, goal_epoch, step)
    held = (
        list(grants.held_by_subscription(context_id, goal_epoch, reads_subscription))
        if subscription is None and reads_subscription is not None
        else None
        if subscription is None
        else grants.held_by_subscription(context_id, goal_epoch, subscription)
    )
    token = _allow_once.set(())
    scope_token = _approval_scope.set(
        _ApprovalScope(grants, context_id, goal_epoch, workspace, taken, held)
    )
    try:
        yield
    finally:
        _approval_scope.reset(scope_token)
        _allow_once.reset(token)


#: Where the user's Personal directory is mounted in a Task's namespace.
_PERSONAL_DIRECTORY = PurePath("/workspace")
#: Constructor-owned cache inside the current Context's runtime namespace.
_PACKAGE_CACHE_DIRECTORY = PurePath("/runtime/package-cache")


def _under(path: PurePath, root: PurePath | None) -> bool:
    if root is None:
        return False
    return path == root or path.is_relative_to(root)


def write_inside_sandbox(
    lineage: ContextLineage,
    target: FilesystemPermissionObject,
    ownership: tuple[PermissionRequirement, ...],
    *,
    agent_root: PurePath | None,
    workspace_root: PurePath | None,
    personal_root: PurePath | None,
) -> bool:
    """Whether a write stays inside the sandbox mode's writable roots.

    read-only writes the agentdir, the package cache and /tmp. workspace-write
    also writes the workspace, the Personal directory and any read-write
    ownership root. full-access has no filesystem boundary.
    """

    if lineage.sandbox is SandboxMode.FULL_ACCESS:
        return True
    path = PurePath(target.path)
    if path_is_temporary(path):
        return True
    if (
        target.namespace is FilesystemNamespace.TASK
        and target.owner_context_id == lineage.nodes[-1].context_id
        and path.is_relative_to(_PACKAGE_CACHE_DIRECTORY)
    ):
        return True
    if (
        target.namespace is FilesystemNamespace.TASK
        and target.owner_context_id == lineage.nodes[-1].context_id
        and path.is_relative_to(PurePath("/agent"))
        and any(
            isinstance(item.object, FilesystemPermissionObject)
            and item.object.path == "/agent"
            and item.object.extent is FilesystemObjectExtent.DIRECTORY
            and object_covers(item.object, target)
            and level_covers(item.level, PermissionLevel.READ_WRITE)
            for item in ownership
        )
    ):
        return True
    if _under(path, agent_root):
        return True
    if lineage.sandbox is SandboxMode.READ_ONLY:
        return False
    if _under(path, workspace_root) or _under(path, personal_root):
        return True
    if (
        target.namespace is FilesystemNamespace.TASK
        and target.owner_context_id == lineage.nodes[0].context_id
        and path.is_relative_to(_PERSONAL_DIRECTORY)
    ):
        return True
    return any(
        isinstance(default.object, FilesystemPermissionObject)
        and object_covers(default.object, target)
        and level_covers(default.level, PermissionLevel.READ_WRITE)
        for default in ownership
    )


def target_requirement(rule: ObjectPermissionRule) -> PermissionRequirement:
    return PermissionRequirement(object=rule.object, level=PermissionLevel.READ_WRITE)


def escalation_item(
    kind: EscalationKind, requirement: PermissionRequirement
) -> AlwaysAllowEntry:
    """The exact item one leaving asks for: what Allow once admits."""

    target = requirement.object
    if isinstance(target, FilesystemPermissionObject):
        return AlwaysAllowEntry(kind=kind, target=target.path)
    if isinstance(target, ExecutionEnvironmentPermissionObject):
        if target.argv and target.cwd is not None:
            return AlwaysAllowEntry(
                kind=kind,
                target=command_item_target(target.argv, target.input_digest),
                command=CommandSelector(
                    argv=target.argv,
                    cwd=target.cwd,
                    elevated=target.boundary is ExecutionEnvironmentBoundary.ELEVATED,
                    input_digest=target.input_digest,
                ),
            )
        return AlwaysAllowEntry(kind=kind, target=target.boundary.value)
    if isinstance(target, PluginBindingPermissionObject):
        return AlwaysAllowEntry(kind=kind, target=target.package_name)
    if isinstance(target, NetworkEndpointPermissionObject):
        return AlwaysAllowEntry(kind=kind, target=f"{target.host}:{target.port}")
    return AlwaysAllowEntry(kind=kind, target="*")


def grant_scope_options(
    lineage: ContextLineage,
    asks: tuple[AlwaysAllowEntry, ...],
    *,
    home: Path,
) -> tuple[AlwaysAllowEntry, ...]:
    """The wider grants a person may choose instead of the exact items.

    A path widens to a containing folder that exists as itself, never home,
    a filesystem root, or a folder that holds or lies in protected storage.
    A web endpoint widens to its host. A command widens to a leading part of
    its argv of at least two words in the same directory, whatever it reads
    on standard input. A command run as root, a program that runs any code
    and a plugin do not widen.
    """

    private = (
        None
        if lineage.instance_private_root is None
        else PurePath(lineage.instance_private_root)
    )
    protected = (
        *protected_path_roots(home, private),
        *(PurePath(root) for root in lineage.protected_read_roots),
    )
    options: list[AlwaysAllowEntry] = []
    for item in asks:
        for option in _item_scope_options(item, home=home, protected=protected):
            if option not in options and option not in asks:
                options.append(option)
    return tuple(options)


def _item_scope_options(
    item: AlwaysAllowEntry, *, home: Path, protected: tuple[PurePath, ...]
) -> tuple[AlwaysAllowEntry, ...]:
    if item.target == "*":
        return ()
    if item.kind in {EscalationKind.WRITE_OUTSIDE, EscalationKind.READ_PROTECTED}:
        options: list[AlwaysAllowEntry] = []
        for directory in Path(item.target).parents:
            if directory == home or directory == Path(directory.anchor):
                continue
            if any(
                directory.is_relative_to(root) or root.is_relative_to(directory)
                for root in protected
            ):
                continue
            try:
                if (
                    directory.resolve(strict=True) != directory
                    or not directory.is_dir()
                ):
                    continue
            except (OSError, RuntimeError):
                continue
            options.append(
                AlwaysAllowEntry(
                    kind=item.kind,
                    target=str(directory),
                    extent=GrantExtent.CONTAINING,
                )
            )
        return tuple(options)
    if item.kind is EscalationKind.NETWORK:
        host = item.target.rpartition(":")[0]
        if not host:
            return ()
        return (
            AlwaysAllowEntry(
                kind=item.kind, target=host, extent=GrantExtent.CONTAINING
            ),
        )
    command = item.command
    if item.kind is EscalationKind.SHELL_EXTERNAL and command is not None:
        if command.elevated or command_runs_any_code(command.argv):
            return ()
        # One word would grant every use of a program.
        return tuple(
            AlwaysAllowEntry(
                kind=item.kind,
                target=f"{command_text(command.argv[:length])} *",
                extent=GrantExtent.CONTAINING,
                command=command.model_copy(
                    update={"argv": command.argv[:length], "input_digest": None}
                ),
            )
            for length in range(len(command.argv), 1, -1)
        )
    return ()


def classify_escalation(
    lineage: ContextLineage,
    requirement: PermissionRequirement,
    ownership: tuple[PermissionRequirement, ...],
    *,
    agent_root: PurePath | None = None,
    workspace_root: PurePath | None = None,
    personal_root: PurePath | None = None,
    home: PurePath | None = None,
) -> EscalationKind | None:
    """The leaving this requirement is, or none when the sandbox allows it."""

    target = requirement.object
    if isinstance(target, ExecutionEnvironmentPermissionObject):
        if target.boundary is ExecutionEnvironmentBoundary.SANDBOX:
            return None
        return EscalationKind.SHELL_EXTERNAL
    if isinstance(target, PluginBindingPermissionObject):
        if requirement.level is PermissionLevel.READ_WRITE:
            return EscalationKind.PLUGIN_CHANGE
        return None
    if isinstance(target, PythonEnvironmentPermissionObject):
        # A read-only sandbox reads its packages; installing or removing one
        # writes outside it.
        if (
            requirement.level is PermissionLevel.READ_WRITE
            and lineage.sandbox is SandboxMode.READ_ONLY
        ):
            return EscalationKind.WRITE_OUTSIDE
        return None
    if isinstance(target, NetworkEndpointPermissionObject):
        if lineage.network:
            return None
        return EscalationKind.NETWORK
    if not isinstance(target, FilesystemPermissionObject):
        return None
    if lineage.sandbox is SandboxMode.FULL_ACCESS:
        return None
    path = PurePath(target.path)
    protected_home = home if home is not None else Path.home()
    private = (
        None
        if lineage.instance_private_root is None
        else PurePath(lineage.instance_private_root)
    )
    protected = path_is_protected(
        path, home=protected_home, instance_private_root=private
    )
    writing = requirement.level is PermissionLevel.READ_WRITE
    if not writing:
        protected = protected or any(
            path == PurePath(root) or path.is_relative_to(PurePath(root))
            for root in lineage.protected_read_roots
        )
    if protected and not writing:
        return EscalationKind.READ_PROTECTED
    inside = write_inside_sandbox(
        lineage,
        target,
        ownership,
        agent_root=agent_root,
        workspace_root=workspace_root,
        personal_root=personal_root,
    )
    if writing and not inside:
        return EscalationKind.WRITE_OUTSIDE
    if protected:
        return EscalationKind.READ_PROTECTED
    return None


def _lineage_permission_rules(
    lineage: ContextLineage,
) -> tuple[ObjectPermissionRule, ...]:
    leaf = lineage.nodes[-1]
    epoch = leaf.permission_goal_epoch
    selected: list[ObjectPermissionRule] = []
    for node in lineage.nodes:
        for rule in node.declarations.permissions.rules:
            if rule_applies_to_context(rule, node.context_id, leaf.context_id, epoch):
                selected.append(rule)
    return tuple(selected)


def _rules_named(
    lineage: ContextLineage, blocks: tuple[AuthorizationBlock, ...]
) -> list[ObjectPermissionRule]:
    wanted = {(block.writer_context_id, block.rule_id) for block in blocks}
    named: list[ObjectPermissionRule] = []
    for node in lineage.nodes:
        for rule in node.declarations.permissions.rules:
            if (node.context_id, rule.id) in wanted and rule not in named:
                named.append(rule)
    return named


def _messaging_requirement(requirement: PermissionRequirement) -> bool:
    return isinstance(
        requirement.object,
        (MessagingAccountPermissionObject, MessagingCounterpartPermissionObject),
    )


def _channel_requirement(requirement: PermissionRequirement) -> bool:
    return isinstance(requirement.object, ChannelPermissionObject)


def _mcp_server_requirement(requirement: PermissionRequirement) -> bool:
    return isinstance(requirement.object, McpServerPermissionObject)


def _exact_messaging_object(
    rule_object: PermissionObject, target: PermissionObject
) -> bool:
    """An all-objects grant names no account or counterpart."""

    if isinstance(rule_object, AllPermissionObjects):
        return False
    return object_covers(rule_object, target)


def messaging_object_allows(
    lineage: ContextLineage,
    requirement: PermissionRequirement,
    ownership: tuple[PermissionRequirement, ...],
) -> bool:
    """Whether this exact account or counterpart is authorized.

    A positive grant of that object authorizes it. An explicit revocation,
    including a blanket denial, refuses it. A Host-proved owned effect of
    that same object stays authorized. An all-objects grant does not. This
    is not a sandbox leaving and does not ask under the approval policy.
    """

    rules = _lineage_permission_rules(lineage)
    target = requirement.object
    if any(
        object_covers(rule.object, target) and rule.level is PermissionLevel.NONE
        for rule in rules
    ):
        return False
    if any(
        _exact_messaging_object(rule.object, target)
        and level_covers(rule.level, requirement.level)
        for rule in rules
    ):
        return True
    return any(
        _exact_messaging_object(item.object, target)
        and level_covers(item.level, requirement.level)
        for item in ownership
    )


def resolve_context_permissions(
    lineage: ContextLineage,
    requirements: tuple[PermissionRequirement, ...],
    *,
    goal_epoch: int,
    ownership: tuple[PermissionRequirement, ...] = (),
    refusal_aliases: tuple[
        tuple[PermissionRequirement, tuple[FilesystemPermissionObject, ...]], ...
    ] = (),
    granted: tuple[AlwaysAllowEntry, ...] = (),
    agent_root: PurePath | None = None,
    workspace_root: PurePath | None = None,
    personal_root: PurePath | None = None,
    home: PurePath | None = None,
) -> ObjectPermissionDecision:
    """Allow what the sandbox allows. A leaving is missing or denied.

    ``goal_epoch`` and ``refusal_aliases`` stay in the signature so callers
    keep one call. Grants are the instance always-allow list plus the Context's
    workspace grants and the Allow once entries this call took. Permission rules are not a sandbox authority.
    An account or counterpart is a separate authorization object. A positive
    grant of that exact object, or the requesting Context's current
    authenticated setup of that same object, authorizes it. An explicit
    revocation refuses it and names the blocking rule. Absence is missing,
    so the caller can ask. An all-objects grant does not authorize it, and
    neither does the sandbox mode, the approval policy, or an always-allow
    entry. An exact channel revocation refuses that channel. Any other
    channel use, and every other typed object inside the sandbox, stays
    allowed. A stale authenticated setup is a structural refusal, not a card.
    """

    del goal_epoch
    grants = (*lineage.always_allow, *granted, *current_allow_once())
    allowed: list[PermissionRequirement] = []
    missing: list[PermissionRequirement] = []
    denied: list[PermissionRequirement] = []
    origins: list[ObjectPermissionRule] = []
    blocks: list = []
    structural = False
    asks: list[AlwaysAllowEntry] = []
    remediations: list[AlwaysAllowEntry] = []
    refusal = ""
    for requirement in dict.fromkeys(requirements):
        if is_person_answered_object(requirement.object):
            # Only an exact grant from the person's answer authorizes it: a
            # workspace folder, a workspace deletion or an instance change.
            # Ownership, the sandbox and always-allow never do.
            if messaging_object_allows(lineage, requirement, ()):
                allowed.append(requirement)
            else:
                missing.append(requirement)
            continue
        if _messaging_requirement(requirement):
            if setup_proof_is_stale(lineage, requirement):
                denied.append(requirement)
                structural = True
                if not refusal:
                    refusal = STALE_SETUP_REFUSAL
                continue
            found = authorization_blocks(lineage, requirement)
            if found:
                denied.append(requirement)
                blocks.extend(found)
                origins.extend(_rules_named(lineage, found))
                if not refusal:
                    refusal = (
                        "An explicit revocation blocks this account or "
                        "counterpart. Change that rule to authorize it."
                    )
                continue
            proved = (
                (requirement.model_copy(update={"level": PermissionLevel.READ_WRITE}),)
                if setup_proof_owns(lineage, requirement)
                else ()
            )
            if messaging_object_allows(lineage, requirement, (*ownership, *proved)):
                allowed.append(requirement)
            else:
                missing.append(requirement)
            continue
        if _mcp_server_requirement(requirement):
            found = authorization_blocks(lineage, requirement)
            if found:
                denied.append(requirement)
                blocks.extend(found)
                origins.extend(_rules_named(lineage, found))
                if not refusal:
                    refusal = (
                        "This MCP server is revoked. Change that revocation to use it."
                    )
            else:
                allowed.append(requirement)
            continue
        if _channel_requirement(requirement):
            found = authorization_blocks(lineage, requirement)
            if found:
                denied.append(requirement)
                blocks.extend(found)
                origins.extend(_rules_named(lineage, found))
                if not refusal:
                    refusal = (
                        "This channel is revoked. Change that revocation to use it."
                    )
            else:
                allowed.append(requirement)
            continue
        kind = classify_escalation(
            lineage,
            requirement,
            ownership,
            agent_root=agent_root,
            workspace_root=workspace_root,
            personal_root=personal_root,
            home=home,
        )
        target: str | None = None
        if (
            kind is not EscalationKind.READ_PROTECTED
            and isinstance(requirement.object, FilesystemPermissionObject)
            and requirement.level is PermissionLevel.READ
        ):
            # A held source proves both its canonical target and the spelling
            # used to reach it. Resolving a protected symlink to an ordinary
            # target does not turn that requested read into an ordinary read.
            for original, aliases in refusal_aliases:
                if original != requirement:
                    continue
                for alias in aliases:
                    candidate = requirement.model_copy(update={"object": alias})
                    if (
                        classify_escalation(
                            lineage,
                            candidate,
                            ownership,
                            agent_root=agent_root,
                            workspace_root=workspace_root,
                            personal_root=personal_root,
                            home=home,
                        )
                        is EscalationKind.READ_PROTECTED
                    ):
                        kind = EscalationKind.READ_PROTECTED
                        target = alias.path
                        break
                if kind is EscalationKind.READ_PROTECTED:
                    break
        if kind is None:
            allowed.append(requirement)
            continue
        entry = escalation_item(kind, requirement)
        if target is not None:
            entry = entry.model_copy(update={"target": target})
        if any(allow_covers(grant, entry) for grant in grants) or _take_allow_once(
            entry
        ):
            allowed.append(requirement)
            continue
        if lineage.approval is ApprovalPolicy.NEVER:
            denied.append(requirement)
            if entry not in remediations:
                remediations.append(entry)
            if not refusal:
                refusal = boundary_refusal(kind, denied_by="never")
            continue
        missing.append(requirement)
        if entry not in asks:
            asks.append(entry)
    return ObjectPermissionDecision(
        allowed=tuple(allowed),
        missing=tuple(missing),
        denied=tuple(denied),
        origins=tuple(origins),
        blocks=tuple(blocks),
        structural=structural,
        refusal=refusal,
        asks=tuple(asks),
        remediations=tuple(remediations),
        writable_roots_only=any(
            classify_escalation(
                lineage,
                requirement,
                ownership,
                agent_root=agent_root,
                workspace_root=workspace_root,
                personal_root=personal_root,
                home=home,
            )
            is EscalationKind.WRITE_OUTSIDE
            for requirement in denied
        ),
    )
