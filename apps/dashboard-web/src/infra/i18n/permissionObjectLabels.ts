import type { PermissionRequirementOutput } from "@/generated/ui/schemas";
import { t } from "./t";

/** Presentation of canonical identities only; permission matching belongs to the Host. */
export function permissionObjectName(object: PermissionRequirementOutput["object"]): string {
  switch (object.kind) {
    case "all": return t("personal.permissionObjects.all");
    case "filesystem": return `${t(`personal.permissionFilesystemNamespace.${object.namespace}`)}${object.owner_context_id === null ? "" : ` · ${object.owner_context_id}`} · ${object.path} · ${t(`personal.permissionObjectExtent.${object.extent}`)}`;
    case "context": return object.context_id;
    case "channel": return `${object.context_id} · ${object.channel_id}`;
    case "messaging_account": return `${object.platform} · ${object.profile_name} · ${object.account_identity} · ${object.service_identity} · ${object.owner.scope}:${object.owner.owner_id}`;
    case "messaging_counterpart": return `${object.counterpart_id} · ${object.account.platform} · ${object.account.profile_name} · ${object.account.account_identity} · ${object.account.service_identity} · ${object.account.owner.scope}:${object.account.owner.owner_id}`;
    case "network_endpoint": return `${object.host.includes(":") ? `[${object.host}]` : object.host}:${object.port} · ${t(`personal.permissionNetworkNamespace.${object.namespace}`)}`;
    case "browser_workspace": return `${object.profile_identity} · ${object.context_id}`;
    case "mcp_server": return `${object.name} · ${object.endpoint_identity} · ${object.owner.scope}:${object.owner.owner_id}`;
    case "plugin_binding": return `${object.package_name} · ${object.context_id}`;
    case "plugin_catalog": return object.catalog_identity;
    case "python_environment": return `${object.environment_identity} · ${object.context_id}`;
    case "execution_environment": return `${t(`personal.permissionExecutionBoundary.${object.boundary}`)} · ${object.principal_identity} · ${object.context_id}`;
    case "secret_binding": return `${object.name} · ${object.owner.scope}:${object.owner.owner_id} · ${object.binding_identity}`;
    case "webhook_endpoint": return `${object.endpoint_identity} · ${object.owner.scope}:${object.owner.scope}:${object.owner.owner_id}`;
    case "runtime_resource": return `${object.resource_kind} · ${object.resource_identity} · ${object.context_id}`;
    case "service": return `${object.service_identity} · ${object.endpoint_identity} · ${object.owner.scope}:${object.owner.scope}:${object.owner.owner_id}`;
  }
}

export function permissionObjectKindLabel(object: PermissionRequirementOutput["object"]): string {
  return t(`personal.permissionObjects.${object.kind}`);
}

export function permissionLevelLabel(level: PermissionRequirementOutput["level"]): string {
  return t(`personal.permissionLevels.${level}`);
}
