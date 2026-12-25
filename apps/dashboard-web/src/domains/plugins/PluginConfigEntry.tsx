import { Grid, Text } from "@/primitives/StyleUtilities";
import { useState, type ReactNode } from "react";
import type { JsonObjectOutput, PluginConfigEntryRemovalOutput } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n";
import { Button } from "@/primitives/Button";
import { pluginScopeLabel } from "./pluginDetailModel";
import {
  pluginConfigEntries,
  pluginConfigEntryGroups,
  pluginConfigValueOrigin,
  pluginConfigWithField,
  type PluginConfigOrigin,
  type PluginConfigOriginView,
} from "./pluginConfigOrigin";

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

/** Where a flat field's value comes from, following the unsaved edit in `values`. */
export function PluginConfigFieldOrigin({ field, values, view }: { field: string; values: JsonObjectOutput; view: PluginConfigOriginView }) {
  return <PluginConfigOriginNote origin={pluginConfigValueOrigin({ ...view, local_values: values }, field, null)} />;
}

/** What names an entry, in every list a plugin configuration declares. */
const ENTRY_IDENTITY = "name";

/**
 * One declared list as its editor holds it: the entries this scope sets, those
 * that reach it from an ancestor, and the ones it states do not apply. Only the
 * first and the last are what the editor writes back.
 */
export function usePluginConfigEntries<Entry extends { name: string }>(view: PluginConfigOriginView, fieldName: string, effective: readonly Entry[]) {
  const [entries, setEntries] = useState<readonly Entry[]>(
    () => pluginConfigEntries(view.local_values, fieldName, ENTRY_IDENTITY) as unknown as readonly Entry[],
  );
  const [removals, setRemovals] = useState<readonly PluginConfigEntryRemovalOutput[]>(view.removals);
  const values = pluginConfigWithField({ ...view.local_values }, fieldName, entries);
  const groups = pluginConfigEntryGroups({ ...view, local_values: values, removals }, effective, fieldName);
  return {
    ...groups,
    draft: { removals, values },
    empty: entries.length === 0 && groups.inherited.length === 0 && groups.removed.length === 0,
    entries,
    remove: (entry_key: string) => setRemovals((current) => [...current, { entry_key, field_name: fieldName }]),
    restore: (entry_key: string) => setRemovals((current) => current.filter((removal) => removal.entry_key !== entry_key || removal.field_name !== fieldName)),
    setEntries,
    update: (index: number, change: (entry: Entry) => Entry) => setEntries((current) => current.map((entry, at) => at === index ? change(entry) : entry)),
  };
}

/**
 * The entries this scope did not set. One that applies offers the one statement
 * a scope can make about it: that it does not apply here. One it removed stays,
 * because "removed here" and "never inherited" are different facts.
 */
export function PluginAncestorEntries<Entry extends { name: string }>({ list, summary }: {
  list: Pick<ReturnType<typeof usePluginConfigEntries<Entry>>, "inherited" | "remove" | "removed" | "restore">;
  summary: (entry: Entry) => string;
}) {
  const card = (name: string, origin: string, state: string, body: ReactNode, label: string, act: (name: string) => void) => (
    <Grid as="fieldset" columns="implicit" gap="normal" className={`plugin-config-group ${state}`} data-config-entry={name} data-config-entry-origin={origin} key={`${state}-${name}`}>
      <legend>{name}</legend>
      {body}
      <Button aria-label={label} onClick={() => act(name)} size="sm" type="button" variant="ghost">{label}</Button>
    </Grid>
  );
  return <>
    {list.inherited.map(({ entry, scope, contextOrigin }) => card(entry.name, scope, "is-inherited", <>
      <PluginConfigOriginNote origin={{ kind: "inherited", scope, contextOrigin }} />
      <Text as="p" role="supporting" className="plugin-capability-note">{summary(entry)}</Text>
    </>, t("plugins.detail.removeInheritedEntry", { name: entry.name }), list.remove))}
    {list.removed.map((name) => card(name, "removed", "is-removed", <p className="status-note">{t("plugins.detail.entryRemovedHere")}</p>, t("plugins.detail.restoreInheritedEntry", { name }), list.restore))}
  </>;
}
