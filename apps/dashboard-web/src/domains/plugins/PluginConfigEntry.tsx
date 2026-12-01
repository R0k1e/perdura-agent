import { Grid, Text } from "@/primitives/StyleUtilities";
import type { ReactNode } from "react";
import type { ContextRevisionOutput, OwnerScopeKind, PluginConfigEntryRemovalOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import { Button } from "@/primitives/Button";
import { pluginScopeLabel } from "./pluginDetailModel";
import type { PluginConfigEntry, PluginConfigOrigin } from "./pluginConfigOrigin";

/**
 * Where one rendered value came from, as one line. A value no owner set says
 * nothing: what shows is the package's own default, and naming a scope for it
 * would claim a decision nobody made.
 */
export function PluginConfigOriginNote({ origin }: { origin: PluginConfigOrigin }) {
  if (origin.kind === "inherited") {
    return (
      <Text role="supporting" className="plugin-capability-note plugin-config-origin">
        {t("plugins.detail.inheritedFromScope", { scope: origin.contextOrigin === null ? pluginScopeLabel(origin.scope) : `${origin.contextOrigin.context_id} @ ${origin.contextOrigin.revision}` })}
      </Text>
    );
  }
  if (origin.kind === "local") {
    return (
      <Text role="supporting" className="plugin-capability-note plugin-config-origin">
        {t("plugins.detail.setAtThisScope")}
      </Text>
    );
  }
  return null;
}

/**
 * One entry of a declared inheritance unit that this scope did not set. It is
 * shown as it applies here and offers the one statement a scope can make about
 * it: that it does not apply. Editing it is not offered, because a scope that
 * wants its own version declares one under the same identity.
 */
export function PluginInheritedConfigEntry({
  entry,
  entryKey,
  fieldName,
  onRemove,
  scope,
  contextOrigin,
  summary,
}: {
  entry: PluginConfigEntry;
  entryKey: string;
  fieldName: string;
  onRemove: (removal: PluginConfigEntryRemovalOutput) => void;
  scope: OwnerScopeKind;
  contextOrigin: ContextRevisionOutput | null;
  summary: (entry: PluginConfigEntry) => ReactNode;
}) {
  return (
    <Grid as="fieldset" columns="implicit" gap="normal"
      className="plugin-config-group is-inherited"
      data-config-entry={entryKey}
      data-config-entry-origin={scope}
    >
      <legend>{entryKey}</legend>
      <PluginConfigOriginNote origin={{ kind: "inherited", scope, contextOrigin }} />
      {summary(entry)}
      <Button
        aria-label={t("plugins.detail.removeInheritedEntry", { name: entryKey })}
        onClick={() => onRemove({ entry_key: entryKey, field_name: fieldName })}
        size="sm"
        type="button"
        variant="ghost"
      >
        {t("plugins.detail.removeInheritedEntry", { name: entryKey })}
      </Button>
    </Grid>
  );
}

/**
 * An inherited entry this scope stated does not apply. It stays on the surface
 * because "removed here" and "never inherited" are different facts, and only a
 * rendered statement tells them apart.
 */
export function PluginRemovedConfigEntry({
  entryKey,
  fieldName,
  onRestore,
}: {
  entryKey: string;
  fieldName: string;
  onRestore: (removal: PluginConfigEntryRemovalOutput) => void;
}) {
  return (
    <Grid as="fieldset" columns="implicit" gap="normal"
      className="plugin-config-group is-removed"
      data-config-entry={entryKey}
      data-config-entry-origin="removed"
    >
      <legend>{entryKey}</legend>
      <p className="status-note">{t("plugins.detail.entryRemovedHere")}</p>
      <Button
        aria-label={t("plugins.detail.restoreInheritedEntry", { name: entryKey })}
        onClick={() => onRestore({ entry_key: entryKey, field_name: fieldName })}
        size="sm"
        type="button"
        variant="ghost"
      >
        {t("plugins.detail.restoreInheritedEntry", { name: entryKey })}
      </Button>
    </Grid>
  );
}
