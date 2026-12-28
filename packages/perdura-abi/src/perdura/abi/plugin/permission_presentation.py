"""Human-readable names for the canonical object-level permission contract."""

from pathlib import PurePosixPath
from typing import assert_never

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    EscalationKind,
    command_text,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.permission import (
    AllPermissionObjects,
    BrowserWorkspacePermissionObject,
    ChannelPermissionObject,
    CommandAction,
    CommandOperation,
    CommandRunsAs,
    CommandScript,
    CommandScriptSource,
    ContextPermissionObject,
    ExecutionEnvironmentPermissionObject,
    FileAction,
    FilesystemPermissionObject,
    McpServerPermissionObject,
    MessagingAccountPermissionObject,
    MessagingCounterpartPermissionObject,
    NetworkEndpointPermissionObject,
    PageAction,
    PermissionLevel,
    PermissionObject,
    PermissionRequest,
    PluginBindingPermissionObject,
    PluginCatalogPermissionObject,
    PythonEnvironmentPermissionObject,
    RuntimeResourcePermissionObject,
    SecretBindingPermissionObject,
    ServicePermissionObject,
    SubscriptionAction,
    SubscriptionSourceKind,
    WebhookEndpointPermissionObject,
    WebRequestAction,
)
from perdura.primitive.identities import InstanceId


def _owner_label(owner: IMProfileOwner, instance_id: InstanceId) -> str:
    if owner.scope is OwnerScopeKind.INSTANCE:
        return f"Instance {instance_id}"
    return f"Context {owner.owner_id}"


def permission_level_label(level: PermissionLevel) -> str:
    return {
        PermissionLevel.NONE: "None",
        PermissionLevel.READ: "Read",
        PermissionLevel.READ_WRITE: "Read-write",
    }[level]


def permission_object_label(target: PermissionObject) -> str:
    match target:
        case AllPermissionObjects():
            return "All objects in this instance"
        case FilesystemPermissionObject():
            extent = (
                "Directory"
                if target.extent is FilesystemObjectExtent.DIRECTORY
                else "Path"
            )
            realm = (
                "Host"
                if target.namespace is FilesystemNamespace.HOST
                else f"Task of Context {target.owner_context_id}"
            )
            return f"{realm} {extent.lower()} {target.path!r}"
        case ContextPermissionObject():
            return f"Context {target.context_id}"
        case ChannelPermissionObject():
            return f"Channel {target.channel_id} in Context {target.context_id}"
        case MessagingAccountPermissionObject():
            return f"{target.platform} account {target.account_identity!r} via profile {target.profile_name!r} ({target.owner.scope.value}/{target.owner.owner_id}; service {target.service_identity})"
        case MessagingCounterpartPermissionObject():
            return f"{target.counterpart_kind.value} counterpart {target.counterpart_id!r} through {permission_object_label(target.account)}"
        case NetworkEndpointPermissionObject():
            host = f"[{target.host}]" if ":" in target.host else target.host
            return f"{target.namespace.value} endpoint {host}:{target.port}"
        case BrowserWorkspacePermissionObject():
            return f"Browser workspace {target.profile_identity!r} in Context {target.context_id}"
        case McpServerPermissionObject():
            return f"MCP server {target.name!r} at {target.endpoint_identity!r} owned by {target.owner.scope.value} {target.owner.owner_id}"
        case PluginBindingPermissionObject():
            return f"Plugin {target.package_name!r} in Context {target.context_id}"
        case PluginCatalogPermissionObject():
            return f"Plugin catalog {target.catalog_identity!r}"
        case PythonEnvironmentPermissionObject():
            return f"Python environment {target.environment_identity!r} in Context {target.context_id}"
        case ExecutionEnvironmentPermissionObject():
            command = (
                f" of {command_text(target.argv)!r} in {target.cwd!r}"
                if target.argv
                else ""
            )
            return f"{target.boundary.value} execution{command} as {target.principal_identity!r} in Context {target.context_id}"
        case SecretBindingPermissionObject():
            return f"Secret binding {target.name!r} owned by {target.owner.scope.value} {target.owner.owner_id} ({target.binding_identity})"
        case WebhookEndpointPermissionObject():
            return f"Webhook {target.endpoint_identity!r} owned by {_owner_label(target.owner, target.instance_id)}"
        case RuntimeResourcePermissionObject():
            return f"{target.resource_kind} {target.resource_identity!r} in Context {target.context_id}"
        case ServicePermissionObject():
            return f"Service {target.service_identity!r} at {target.endpoint_identity!r} owned by {_owner_label(target.owner, target.instance_id)}"
        case _:
            assert_never(target)


_LEAVING_TITLES: dict[EscalationKind, tuple[str, str]] = {
    EscalationKind.WRITE_OUTSIDE: (
        "Write a file outside the writable folders",
        "Write {count} files outside the writable folders",
    ),
    EscalationKind.READ_PROTECTED: (
        "Read a protected file",
        "Read {count} protected files",
    ),
    EscalationKind.SHELL_EXTERNAL: (
        "Run a command outside the sandbox",
        "Run {count} commands outside the sandbox",
    ),
    EscalationKind.PLUGIN_CHANGE: (
        "Install or enable a plugin",
        "Install or enable {count} plugins",
    ),
    EscalationKind.NETWORK: (
        "Connect to a website while the network is off",
        "Connect to {count} websites while the network is off",
    ),
}


SCRIPT_PREVIEW_LINES = 20
"""The lines of a command's script a plain-text card shows before it counts the rest."""


def _command_place(action: CommandAction) -> str:
    """Where an approved command runs, and as root when it does.

    ``shell.sudo`` starts under the sandbox setting in force at that moment,
    which full access leaves without a sandbox, so its card names the setting.
    """

    where = (
        "outside the sandbox"
        if action.operation is CommandOperation.EXTERNAL
        else "under the current sandbox setting"
    )
    return f"as root {where}" if action.runs_as is CommandRunsAs.ROOT else where


def _script_title(action: CommandAction, where: str) -> str | None:
    script = action.script
    if script is None or not action.runs_any_code:
        return None
    program = PurePosixPath(action.argv[0]).name
    lines = "1 line" if script.line_count == 1 else f"{script.line_count} lines"
    return f"Run a {program} script {where} ({lines})"


def leaving_title(
    items: tuple[AlwaysAllowEntry, ...],
    action: CommandAction
    | WebRequestAction
    | SubscriptionAction
    | PageAction
    | FileAction
    | None,
) -> str | None:
    """The one action a sandbox card asks for, in plain words.

    None when the card is not one kind of leaving; a surface then words its
    own title from the permissions.
    """

    kinds = tuple(dict.fromkeys(item.kind for item in items))
    if len(kinds) != 1:
        return None
    (kind,) = kinds
    if isinstance(action, CommandAction) and kind is EscalationKind.SHELL_EXTERNAL:
        where = _command_place(action)
        return _script_title(action, where) or f"Run a command {where}"
    if isinstance(action, WebRequestAction) and len(items) == 1:
        return "Send a web request while the network is off"
    if isinstance(action, SubscriptionAction) and kind is EscalationKind.READ_PROTECTED:
        return "Watch a protected folder"
    one, many = _LEAVING_TITLES[kind]
    title = one if len(items) == 1 else many.format(count=len(items))
    if (
        isinstance(action, SubscriptionAction)
        and action.source is SubscriptionSourceKind.SCHEDULED_COMMAND
    ):
        return f"Scheduled command: {title}"
    return title


def permission_action_lines(
    action: CommandAction
    | WebRequestAction
    | SubscriptionAction
    | PageAction
    | FileAction,
) -> str:
    """The frozen action a card asks for, one fact per line."""

    if isinstance(action, WebRequestAction):
        return f"Request: {action.method} {action.url}"
    if isinstance(action, PageAction):
        return "\n".join(
            (
                f"Page: {action.url}",
                f"Allow once covers this page until it leaves {action.host}.",
            )
        )
    if isinstance(action, FileAction):
        return "\n".join(
            (
                f"File: {action.path}",
                "Allow once covers this file until it is closed.",
            )
        )
    if (
        isinstance(action, SubscriptionAction)
        and action.source is SubscriptionSourceKind.SCHEDULED_COMMAND
    ):
        return "\n".join(
            (
                f"Scheduled command: {action.subscription or action.target}",
                f"Command: {action.target}",
                "Allow once covers this scheduled command's later firings until "
                "the subscription is cancelled.",
            )
        )
    if isinstance(action, SubscriptionAction):
        return "\n".join(
            (
                f"Watch: {action.target}",
                "Allow once covers the firings of this watch until it is cancelled, "
                "and no other read.",
            )
        )
    runs_as = (
        "root" if action.runs_as is CommandRunsAs.ROOT else "you (your own account)"
    )
    return "\n".join(
        (
            f"Command: {command_text(action.argv)}",
            *(() if action.script is None else _script_lines(action.script)),
            *(
                ()
                if action.stdin_secret is None
                else (f"Standard input: the secret {action.stdin_secret}",)
            ),
            f"Directory: {action.cwd}",
            f"Runs as: {runs_as}",
            f"Why (the Agent's words): {action.justification}",
            *_command_scope_lines(action),
        )
    )


def _script_lines(script: CommandScript) -> tuple[str, ...]:
    """A script's first lines, then how much of it the card leaves out."""

    where = (
        "Script on standard input"
        if script.source is CommandScriptSource.STDIN
        else "Inline script"
    )
    lines = script.text.splitlines()
    shown = lines[:SCRIPT_PREVIEW_LINES]
    counted = "1 line" if script.line_count == 1 else f"{script.line_count} lines"
    hidden = script.line_count - len(shown)
    return (
        f"{where} ({counted}):",
        *(f"  {line}" for line in shown),
        *(
            (f"  … {hidden} more lines not shown",)
            if hidden > 0 or script.omitted_characters
            else ()
        ),
    )


def _command_scope_lines(action: CommandAction) -> tuple[str, ...]:
    """What approving allows, when the command runs code or reads input."""

    once_only = action.operation is CommandOperation.SUDO
    if action.runs_any_code:
        warning = (
            "This program runs any code it is given. Read the script before "
            "you allow it."
        )
        if once_only:
            return (warning, "Allow once runs it this one time.")
        return (
            warning,
            "Allow once runs it this one time. Allowing it for this task "
            "covers only this exact command and script in this directory.",
        )
    if not once_only and (action.script is not None or action.stdin_secret is not None):
        return (
            "Allowing it for this task or always covers this exact command "
            "with this exact input in this directory.",
        )
    return ()


def _requirement_lines(permission: PermissionRequest) -> str:
    return "\n".join(
        f"{permission_level_label(requirement.level)} — "
        f"{permission_object_label(requirement.object)}"
        for requirement in permission.requirements
    )


def _refused_by_a_scheduled_command(permission: PermissionRequest) -> bool:
    action = permission.action
    return (
        isinstance(action, SubscriptionAction)
        and action.source is SubscriptionSourceKind.SCHEDULED_COMMAND
    )


def permission_request_body(permissions: tuple[PermissionRequest, ...]) -> str:
    return "\n\n".join(
        (
            # A scheduled command's card names the subscription and the
            # exact access its firing was refused.
            f"{permission_action_lines(permission.action)}\n{_requirement_lines(permission)}"
            if permission.action is not None
            and _refused_by_a_scheduled_command(permission)
            else permission_action_lines(permission.action)
            if permission.action is not None
            else _requirement_lines(permission)
        )
        # A sandbox leaving's reason is its kind, which the title already names.
        + ("" if permission.boundaries else f"\n{permission.reason}")
        for permission in permissions
    )
