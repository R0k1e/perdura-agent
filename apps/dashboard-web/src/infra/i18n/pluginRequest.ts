import type { ApprovalRequestOutput, PluginRequestFactsOutput } from "@/generated/ui/schemas";
import { t } from "./t";

type Permissions = ApprovalRequestOutput["permissions"];

/** The plugin the request is about, as the Host stated it when the request was created. */
export function pluginFacts(permissions: Permissions): PluginRequestFactsOutput | null {
  return permissions.find(permission => permission.plugin != null)?.plugin ?? null;
}

/** A request whose every requirement is one plugin binding reads as a plugin request, named or not. */
export function isPluginRequest(permissions: Permissions): boolean {
  const requirements = permissions.flatMap(permission => permission.requirements);
  return requirements.length > 0 && requirements.every(requirement => requirement.object.kind === "plugin_binding");
}

export function pluginRequestTitle(facts: PluginRequestFactsOutput): string {
  return t(facts.action === "enable" ? "chat.interactionCards.pluginRequest.enableTitle" : "chat.interactionCards.pluginRequest.installTitle", { name: facts.display_name });
}

/** Version and where the package comes from, in one small line. */
export function pluginSourceLine(facts: PluginRequestFactsOutput): string {
  return t("chat.interactionCards.pluginRequest.sourceLine", {
    version: t("chat.interactionCards.pluginRequest.version", { version: facts.version }),
    source: t(`chat.interactionCards.pluginRequest.sources.${facts.source}`),
  });
}

/** The action as words after "you allowed", for a decision line. */
export function pluginActivityPhrase(facts: PluginRequestFactsOutput): string {
  return t(facts.action === "enable" ? "personal.pluginActivity.enable" : "personal.pluginActivity.install", { name: facts.display_name });
}
