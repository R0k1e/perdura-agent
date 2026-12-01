import { Grid, Text } from "@/primitives/StyleUtilities";
import type { ApprovalRequestOutput } from "@/generated/ui/schemas";
import { localizedText } from "@/infra/i18n/localizedText";
import { pluginSourceLine } from "@/infra/i18n/pluginRequest";
import { t } from "@/infra/i18n/t";
import { DisclosurePanel } from "@/primitives/DisclosurePanel";

/**
 * A plugin install or enable request in plain words: what the plugin is, its
 * version and where it comes from. The exact package identity stays in a
 * collapsed detail; the Agent's own reason is shown when it wrote one.
 */
export function PluginRequestSummary({ permission }: { permission: ApprovalRequestOutput["permissions"][number] }) {
  const facts = permission.plugin ?? null;
  const packageNames = permission.requirements.flatMap(requirement => requirement.object.kind === "plugin_binding" ? [requirement.object.package_name] : []);
  const reason = permission.boundaries.length === 0 ? permission.reason.trim() : "";
  return <Grid columns="single" gap="tight" className="plugin-request">
    {reason === "" ? null : <Text as="p" role="prose" tone="loud" className="agent-ask-reason">{reason}</Text>}
    {facts === null ? null : <Text as="p" role="prose" tone="loud" className="plugin-request-description">{localizedText(facts.description)}</Text>}
    {facts === null ? null : <Text as="small" role="metadata">{pluginSourceLine(facts)}</Text>}
    {facts === null && packageNames.length > 0 ? <Text as="p" role="prose" tone="loud" className="plugin-request-description">{packageNames.join(", ")}</Text> : null}
    {facts === null && packageNames.length === 0 ? null : <DisclosurePanel className="plugin-request-details" summaryClassName="activity-technical-summary" summary={t("chat.interactionCards.pluginRequest.details")}>
      <Grid as="dl" columns="implicit" gap="tight" className="activity-recorded-details">
        {packageNames.map(name => <div key={name}><dt>{t("chat.interactionCards.pluginRequest.package")}</dt><dd>{name}</dd></div>)}
        {facts === null ? null : <div><dt>{t("chat.interactionCards.pluginRequest.digest")}</dt><dd>{facts.content_digest}</dd></div>}
      </Grid>
    </DisclosurePanel>}
  </Grid>;
}
