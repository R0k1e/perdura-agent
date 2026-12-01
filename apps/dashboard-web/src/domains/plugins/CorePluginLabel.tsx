import { Inline, Text } from "@/primitives/StyleUtilities";
import { t } from "@/infra/i18n";
import { HelpMark } from "@/primitives/HelpMark";

/** What a core plugin shows where a disable control would be. */
export function CorePluginLabel() {
  return <Inline as="span" align="center" gap="tight" className="plugin-core-label"><Text role="prose" tone="loud" className="plugin-effective-state">{t("plugins.detail.coreLabel")}</Text><HelpMark text={t("plugins.detail.coreHelp")} /></Inline>;
}
