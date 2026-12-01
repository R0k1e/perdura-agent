import type { LocalizedSettingsDocument, LocalizedSettingsField } from "./settingsPresentation";

export type SettingsSearchTarget = {
  id: string;
  kind: "surface" | "group" | "field";
  surfaceId: string;
  groupId: string | null;
  anchorId: string | null;
  label: string;
  path: readonly string[];
  searchText: string;
};

export function buildSettingsSearchTargets(
  document: LocalizedSettingsDocument,
): SettingsSearchTarget[] {
  const fieldsByKey = new Map<string, LocalizedSettingsField>(
    document.fields.map((field) => [field.key, field]),
  );
  const targets: SettingsSearchTarget[] = [];

  for (const surface of document.surfaces) {
    targets.push({
      id: `surface:${surface.id}`,
      kind: "surface",
      surfaceId: surface.id,
      groupId: null,
      anchorId: null,
      label: surface.title,
      path: [surface.title],
      searchText: normalizeSearchText(surface.title),
    });
    for (const group of surface.groups) {
      targets.push({
        id: `group:${surface.id}:${group.id}`,
        kind: "group",
        surfaceId: surface.id,
        groupId: group.id,
        anchorId: settingsGroupAnchorId(group.id),
        label: group.title,
        path: [surface.title, group.title],
        searchText: normalizeSearchText(`${surface.title} ${group.title}`),
      });
      for (const fieldKey of group.field_keys ?? []) {
        const field = fieldsByKey.get(fieldKey);
        if (field === undefined) {
          continue;
        }
        targets.push({
          id: `field:${surface.id}:${group.id}:${field.key}`,
          kind: "field",
          surfaceId: surface.id,
          groupId: group.id,
          anchorId: settingsFieldAnchorId(field.key),
          label: field.title,
          path: [surface.title, group.title, field.title],
          searchText: normalizeSearchText(
            `${surface.title} ${group.title} ${field.title} ${field.key}`,
          ),
        });
      }
    }
  }
  return targets;
}

export function filterSettingsSearchTargets(
  targets: readonly SettingsSearchTarget[],
  query: string,
): readonly SettingsSearchTarget[] {
  const normalizedQuery = normalizeSearchText(query);
  if (normalizedQuery.length === 0) {
    return targets;
  }
  return targets.filter((target) => target.searchText.includes(normalizedQuery));
}

export function settingsGroupAnchorId(groupId: string): string {
  return `settings-group-${groupId}`;
}

export function settingsFieldAnchorId(fieldKey: string): string {
  return `settings-field-${fieldKey}`;
}

function normalizeSearchText(value: string): string {
  return value.trim().toLocaleLowerCase();
}
