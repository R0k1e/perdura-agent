import type { AlwaysAllowEntryOutput, ApprovalRequestOutput } from "@/generated/ui/schemas";
import { permissionLevelLabel, permissionObjectKindLabel, permissionObjectName } from "./permissionObjectLabels";
import { isPluginRequest, pluginActivityPhrase, pluginFacts, pluginRequestTitle } from "./pluginRequest";
import { t, type TranslationKey } from "./t";

const interactionLabels: Readonly<Record<string, TranslationKey>> = {
  "confirmation": "chat.interactionCards.confirmationRequestBadge",
  "choose_one": "chat.interactionCards.chooseOneRequestBadge",
  "choose_many": "chat.interactionCards.chooseManyRequestBadge",
  "approval": "chat.interactionCards.approvalRequestBadge",
  "Confirmation": "chat.interactionCards.confirmationRequestBadge",
  "Choose One": "chat.interactionCards.chooseOneRequestBadge",
  "Choose Many": "chat.interactionCards.chooseManyRequestBadge",
  "Approval": "chat.interactionCards.approvalRequestBadge",
};

/** Project runtime-authored labels while preserving authored titles. */
export function interactionTitle(title: string): string {
  const key = interactionLabels[title];
  return key === undefined ? title : t(key);
}

/** The exact canonical targets of an approval; request grouping does not change their count. */
export function permissionsObject(permissions: ApprovalRequestOutput["permissions"]): string {
  const plugin = pluginFacts(permissions);
  if (plugin !== null) return pluginActivityPhrase(plugin);
  const requirements = permissions.flatMap(permission => permission.requirements);
  const [only] = requirements;
  if (requirements.length === 1 && only !== undefined) {
    if (only.object.kind === "plugin_binding" || only.object.kind === "plugin_catalog") return permissionObjectKindLabel(only.object);
  }
  return requirements.length === 1 && only !== undefined ? permissionObjectName(only.object) : t("personal.activityLine.permissionCount", { count: requirements.length });
}

/** What an approval asks for: a sandbox leaving states its typed boundaries, an authored title stands, else plain words from its permissions. */
export function approvalTitle(title: string | null | undefined, permissions: ApprovalRequestOutput["permissions"]): string {
  const plugin = pluginFacts(permissions);
  if (plugin !== null) return pluginRequestTitle(plugin);
  if (isPluginRequest(permissions)) return t("chat.interactionCards.pluginRequest.genericTitle");
  const boundaries = boundaryHeading(permissions);
  if (boundaries !== null) return boundaries;
  if (title != null) return interactionTitle(title);
  const requirements = permissions.flatMap(permission => permission.requirements);
  const [only] = requirements;
  return requirements.length === 1 && only !== undefined
    ? t("chat.interactionCards.approvalTitle.object", { level: permissionLevelLabel(only.level), name: permissionObjectName(only.object) })
    : t("chat.interactionCards.approvalTitle.many", { count: requirements.length });
}

const diagnosticLabels: Readonly<Record<string, TranslationKey>> = {
  "Instance directory": "settings.builtIn.fields.instanceDirectory.title",
  "Runtime lifecycle": "observability.checkLabels.lifecycle",
  "Model connectivity": "observability.checkLabels.connectivity",
  "Plugin runtime": "observability.checkLabels.pluginRuntime",
  "Plugins": "observability.checkLabels.plugins",
  "Gateways": "observability.checkLabels.gateways",
  "Gateway connection": "observability.checkLabels.gatewayConnection",
  "Default configuration": "observability.checkLabels.defaultConfiguration",
  "User configuration": "observability.checkLabels.userConfiguration",
  "Dashboard static files": "observability.checkLabels.dashboardFiles",
  "Model configuration": "observability.checkLabels.modelConfiguration",
};

/** Localize system diagnostic names; evidence and external names stay verbatim. */
export function diagnosticTitle(title: string): string {
  const key = diagnosticLabels[title];
  if (key !== undefined) return t(key);
  const named = /^(Runtime check|Optional capability|Plugin): (.+)$/.exec(title);
  if (named === null) return title;
  const label = named[1] === "Runtime check" ? "runtimeCheck" : named[1] === "Optional capability" ? "optionalCapability" : "plugin";
  return t(`observability.checkLabels.${label}`, { name: named[2] });
}

const diagnosticMessages: Readonly<Record<string, TranslationKey>> = {
  "Resident runtime state is available.": "observability.checkMessages.runtimeAvailable",
  "Runtime lifecycle is unavailable.": "observability.checkMessages.runtimeUnavailable",
  "Runtime startup completed.": "observability.checkMessages.startupCompleted",
  "Package default config is readable.": "observability.checkMessages.defaultReadable",
  "Local config overlay is valid.": "observability.checkMessages.overlayValid",
  "Dashboard static files are present.": "observability.checkMessages.dashboardPresent",
  "No model is configured.": "observability.checkMessages.noModel",
  "No default provider is configured.": "observability.checkMessages.noProvider",
  "The configured model API key is missing.": "observability.checkMessages.missingKey",
  "Model is configured but its API key is missing.": "observability.checkMessages.modelMissingKey",
  "Model configuration is present but has not been tested.": "observability.checkMessages.modelUntested",
  "Plugin runtime is not available.": "observability.checkMessages.pluginsUnavailable",
  "No IM gateway is enabled.": "observability.checkMessages.noGateway",
  "Choose a default model in Settings.": "observability.checkMessages.chooseModel",
  "Save the default model API key in Settings.": "observability.checkMessages.saveKey",
  "Run the Perdura installer or setup.": "observability.checkMessages.setup",
  "Reinstall Perdura from a complete package or source checkout.": "observability.checkMessages.reinstall",
  "Reinstall Perdura or rebuild dashboard assets from a source checkout.": "observability.checkMessages.rebuild",
  "Start the local Perdura runtime and retry the startup check.": "observability.checkMessages.startRuntime",
  "Restart the Host process to recover the control plane.": "observability.checkMessages.restartHost",
  "Model is configured but its local subscription auth is unavailable.": "observability.checkMessages.authUnavailable",
  "Model is saved, but local subscription auth will be verified during the model health check.": "observability.checkMessages.authUnchecked",
  "Restore the local subscription login or save the required auth artifact.": "observability.checkMessages.restoreAuth",
  "Run the model health check to confirm the local subscription login state.": "observability.checkMessages.checkAuth",
};

const diagnosticMessagePatterns: readonly (readonly [RegExp, TranslationKey])[] = [
  [/^Instance directory is available at (.+)\.$/, "observability.checkMessages.instanceAvailable"],
  [/^Instance directory is missing: (.+)\.$/, "observability.checkMessages.instanceMissing"],
  [/^Package default config is missing: (.+)\.$/, "observability.checkMessages.defaultMissing"],
  [/^Dashboard static files are missing: (.+)\.$/, "observability.checkMessages.dashboardMissing"],
  [/^Model (.+) is configured and ready for connectivity test\.$/, "observability.checkMessages.modelReady"],
  [/^(\d+) plugin\(s\) loaded without reported failures\.$/, "observability.checkMessages.pluginsLoaded"],
  [/^(.+) is configured but not tested\.$/, "observability.checkMessages.gatewayUntested"],
];

/** Translate only runtime-authored descriptions; unknown errors retain exact evidence. */
export function diagnosticText(text: string): string {
  const key = diagnosticMessages[text];
  if (key !== undefined) return t(key);
  for (const [pattern, messageKey] of diagnosticMessagePatterns) {
    const match = pattern.exec(text);
    if (match !== null) return t(messageKey, { value: match[1] });
  }
  return text;
}

type ApprovalAction = ApprovalRequestOutput["permissions"][number]["action"];

/** Where an approved command runs: `shell.sudo` starts under the sandbox setting in force then, any other command outside the sandbox. */
function commandPlace(action: ApprovalAction | undefined): string {
  return t(`chat.interactionCards.commandPlace.${action?.kind === "command" ? action.operation : "external"}`);
}

/** The sandbox boundaries a request leaves, in each kind's own label; null when it leaves none. */
function boundaryHeading(permissions: ApprovalRequestOutput["permissions"]): string | null {
  const labels = new Set(permissions.flatMap(permission => permission.boundaries.map(kind => kind === "shell-external" ? t("chat.interactionCards.escalationKind.shell-external", { place: commandPlace(permission.action) }) : t(`chat.interactionCards.escalationKind.${kind}`))));
  return labels.size === 0 ? null : [...labels].join(" · ");
}

/** Why one permission is asked: its typed boundary labels when it leaves the sandbox, else the reason its author wrote. */
export function approvalReason(permission: ApprovalRequestOutput["permissions"][number]): string {
  return boundaryHeading([permission]) ?? permission.reason;
}

/** The one action a sandbox card asks for: its leaving kind and how many items it holds. */
export function sandboxApprovalTitle(
  items: readonly AlwaysAllowEntryOutput[],
  actions: readonly ApprovalAction[],
): string {
  const script = items.length === 1 ? actions.find(action => action?.kind === "command" && action.runs_any_code && action.script != null) : undefined;
  if (script?.kind === "command" && script.script != null) {
    const program = script.argv[0]?.split("/").at(-1) ?? "";
    return t(script.runs_as === "root" ? "chat.interactionCards.sandbox.title.rootScript" : "chat.interactionCards.sandbox.title.script", { program, place: commandPlace(script), count: script.script.line_count });
  }
  const places = new Set(actions.map(commandPlace));
  const place = commandPlace(actions[0]);
  if (items.length === 1 && actions.some(action => action?.kind === "command" && action.runs_as === "root")) return t("chat.interactionCards.sandbox.title.root", { place });
  if (items.length === 1 && items[0]?.kind === "read-protected" && actions.some(action => action?.kind === "subscription")) return t("chat.interactionCards.sandbox.title.watchProtected");
  const kinds = [...new Set(items.map(item => item.kind))];
  const [only] = kinds;
  const title = kinds.length !== 1 || only === undefined || (items.length > 1 && places.size > 1)
    ? t("chat.interactionCards.sandbox.titleMany.mixed", { count: items.length })
    : only === "shell-external" ? items.length === 1 ? t("chat.interactionCards.sandbox.title.shell-external", { place }) : t("chat.interactionCards.sandbox.titleMany.shell-external", { count: items.length, place })
    : items.length === 1 ? t(`chat.interactionCards.sandbox.title.${only}`) : t(`chat.interactionCards.sandbox.titleMany.${only}`, { count: items.length });
  // A scheduled command's refused firing asks for what it lacked.
  return actions.some(action => action?.kind === "subscription" && action.source === "scheduled_command")
    ? t("chat.interactionCards.sandbox.title.scheduledCommand", { action: title })
    : title;
}
