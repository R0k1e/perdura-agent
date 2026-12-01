import type { LocalizedSettingsSurface } from "./settingsPresentation";

export type SettingsNavItem = {
  id: string;
  label: string;
};

export function buildSettingsNavItems(
  surfaces: readonly LocalizedSettingsSurface[],
): SettingsNavItem[] {
  return surfaces.map((surface) => ({ id: surface.id, label: surface.title }));
}

/**
 * Two questions, answered separately because they are separate. A reader who
 * has selected nothing gets the document's own first surface, which is the
 * default the document decides. A selection the document does not declare —
 * a stale bookmark, a hand-typed `?section=` — gets that same default, because
 * there is nothing else to show and the settings view's own effect
 * (`SettingsRouteView.tsx`) then corrects the selection to what it resolved to.
 *
 * They used to be one `??` chain, which could not tell the two apart and so
 * kept two production call sites alive that named sections no document
 * declares. Both are deleted; only a URL can carry an unknown id now.
 */
export function resolveSettingsSurface(
  selectedSurfaceId: string | null,
  surfaces: readonly LocalizedSettingsSurface[],
): LocalizedSettingsSurface | null {
  const defaultSurface = surfaces[0] ?? null;
  if (selectedSurfaceId === null) {
    return defaultSurface;
  }
  const selectedSurface = surfaces.find(
    (surface) => surface.id === selectedSurfaceId,
  );
  return selectedSurface ?? defaultSurface;
}
