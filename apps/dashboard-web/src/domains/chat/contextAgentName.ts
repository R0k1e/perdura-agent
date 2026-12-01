import { t } from "@/infra/i18n/t";

/**
 * What the Dashboard calls a Context's Agent, wherever it names one as a speaker or a
 * source. The runtime records one default endpoint name for every Context, so the
 * name is the Personal Context title for Personal and Perdura for every workspace.
 * The page a workspace's Agent appears on already names the workspace.
 */
export function contextAgentName(contextId: string | null, personalContextId: string | null | undefined, personalTitle?: string): string {
  return contextId !== null && contextId === personalContextId ? personalTitle ?? t("personal.personalAgent") : t("personal.personalAgent");
}
