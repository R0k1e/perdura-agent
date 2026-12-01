import type { ApprovalRequestOutput, ApprovalRuleChangeOutput, AuthorizationBlockOutput, PermissionRequirementOutput } from "@/generated/ui/schemas";
import { isPluginRequest } from "@/infra/i18n/pluginRequest";
import { t } from "@/infra/i18n/t";

/** Sandbox leavings stay on the instance Always-allow authority. Other objects are workspace grants. */
const SANDBOX_OBJECT_KINDS = new Set(["filesystem", "network_endpoint", "plugin_binding", "execution_environment"]);

export type ApprovalChoice = "approve" | "always" | "deny";

function stable(value: unknown): string {
  if (value === null || typeof value !== "object") return JSON.stringify(value) ?? "null";
  if (Array.isArray(value)) return `[${value.map(stable).join(",")}]`;
  const record = value as Record<string, unknown>;
  return `{${Object.keys(record).sort().map((key) => `${JSON.stringify(key)}:${stable(record[key])}`).join(",")}}`;
}

function sameObject(left: PermissionRequirementOutput["object"], right: AuthorizationBlockOutput["object"]): boolean {
  return stable(left) === stable(right);
}

/** The level a replacement must reach. A blanket rule is not the requested object, so it stays a read replacement. */
export function replacementLevel(request: ApprovalRequestOutput, block: AuthorizationBlockOutput): "read" | "read_write" {
  if (block.level === "read_write") return "read_write";
  let matched = false;
  let readWrite = false;
  for (const permission of request.permissions) {
    for (const requirement of permission.requirements) {
      if (!sameObject(requirement.object, block.object)) continue;
      matched = true;
      if (requirement.level === "read_write") readWrite = true;
    }
  }
  if (!matched) return "read";
  return readWrite ? "read_write" : "read";
}

export function ruleChangesFor(request: ApprovalRequestOutput, decision: Exclude<ApprovalChoice, "deny">, acknowledgedBroader: boolean): ApprovalRuleChangeOutput[] {
  const lifetime = decision === "always" ? "continuing" : "task";
  return request.blocks.map((block) => ({
    acknowledged_broader: block.broader && acknowledgedBroader,
    expected_revision: block.writer_revision,
    level: replacementLevel(request, block),
    lifetime,
    rule_id: block.rule_id,
    writer_context_id: block.writer_context_id,
  }));
}

export function broaderAcknowledgementRequired(request: ApprovalRequestOutput): boolean {
  return request.blocks.some((block) => block.broader);
}

export function durationSentence(request: ApprovalRequestOutput): string {
  if (request.blocks.length > 0) return t("chat.interactionCards.durationRuleReview");
  if (isPluginRequest(request.permissions)) return t("chat.interactionCards.pluginRequest.duration");
  const kinds = request.permissions.flatMap((permission) => permission.requirements.map((requirement) => requirement.object.kind));
  const sandbox = kinds.some((kind) => SANDBOX_OBJECT_KINDS.has(kind));
  const domain = kinds.some((kind) => !SANDBOX_OBJECT_KINDS.has(kind));
  if (sandbox && domain) return t("chat.interactionCards.durationMixed");
  if (domain) return t("chat.interactionCards.durationDomain");
  return t("chat.interactionCards.durationSandbox");
}

export function workspaceName(contextId: string, cardContextId: string): string {
  return contextId === cardContextId ? t("chat.interactionCards.thisWorkspace") : `${t("chat.interactionCards.anotherWorkspace")} · ${contextId}`;
}

export function ownerName(object: PermissionRequirementOutput["object"], cardContextId: string): string {
  if (object.kind === "all" || object.kind === "plugin_catalog") return t("chat.interactionCards.ownerInstance");
  if (object.kind === "filesystem") {
    return object.owner_context_id === null ? t("chat.interactionCards.ownerHost") : workspaceName(object.owner_context_id, cardContextId);
  }
  if ("owner" in object && object.owner.scope === "instance") return t("chat.interactionCards.ownerInstance");
  if ("owner" in object) return workspaceName(object.owner.owner_id, cardContextId);
  if ("context_id" in object) return workspaceName(object.context_id, cardContextId);
  return t("chat.interactionCards.anotherWorkspace");
}

export function uncoveredRequirements(request: ApprovalRequestOutput): PermissionRequirementOutput[] {
  const blocked = new Set(request.blocks.map((block) => stable(block.object)));
  const seen = new Set<string>();
  const uncovered: PermissionRequirementOutput[] = [];
  for (const permission of request.permissions) {
    for (const requirement of permission.requirements) {
      if (requirement.level === "none") continue;
      const key = stable(requirement.object);
      if (blocked.has(key) || seen.has(key)) continue;
      seen.add(key);
      uncovered.push(requirement);
    }
  }
  return uncovered;
}

export type LivePermissionScope = Readonly<{
  origin: Readonly<{ context_id: string; revision: number }>;
  permissions: Readonly<{ rules: ReadonlyArray<Readonly<{ id: string; object: AuthorizationBlockOutput["object"]; level: AuthorizationBlockOutput["level"]; lifetime: AuthorizationBlockOutput["lifetime"]; goal_epoch?: number | null }>> }>;
}>;

/** The writer's current revision, or a conflict when that rule no longer names this object. */
export function refreshedBlock(
  scopes: readonly LivePermissionScope[],
  block: AuthorizationBlockOutput,
): { revision: number; conflict: boolean; block: AuthorizationBlockOutput } | null {
  const scope = scopes.find((item) => item.origin.context_id === block.writer_context_id);
  if (scope === undefined) return null;
  const rule = scope.permissions.rules.find((item) => item.id === block.rule_id);
  if (rule === undefined) return null;
  const conflict = !sameObject(rule.object, block.object);
  return { revision: scope.origin.revision, conflict, block: conflict ? block : {
    ...block, writer_revision: scope.origin.revision, level: rule.level,
    lifetime: rule.lifetime, goal_epoch: rule.goal_epoch ?? null,
  } };
}

export function blockKey(block: AuthorizationBlockOutput): string {
  return JSON.stringify([block.writer_context_id, block.rule_id]);
}

export function sameBlockAuthority(left: AuthorizationBlockOutput, right: AuthorizationBlockOutput): boolean {
  return left.writer_context_id === right.writer_context_id && left.rule_id === right.rule_id
    && sameObject(left.object, right.object) && left.level === right.level
    && left.lifetime === right.lifetime && (left.goal_epoch ?? null) === (right.goal_epoch ?? null);
}

