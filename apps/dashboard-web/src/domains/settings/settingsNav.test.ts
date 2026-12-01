import { describe, expect, it } from "vitest";
import type { LocalizedSettingsSurface as DashboardSettingsSurfaceView } from "./settingsPresentation";
import {
  buildSettingsNavItems,
  resolveSettingsSurface,
} from "./settingsSurfaceRegistry";

const surfaces: DashboardSettingsSurfaceView[] = [
  { id: "general", title: "General", groups: [] },
  { id: "execution", title: "Execution", groups: [] },
  { id: "models", title: "Models", groups: [] },
  { id: "secrets", title: "Secrets", groups: [] },
];

describe("settings surface navigation", () => {
  it("renders only backend-declared surface order and titles", () => {
    expect(buildSettingsNavItems(surfaces)).toEqual([
      { id: "general", label: "General" },
      { id: "execution", label: "Execution" },
      { id: "models", label: "Models" },
      { id: "secrets", label: "Secrets" },
    ]);
  });

  it("resolves a declared selection to that surface", () => {
    expect(resolveSettingsSurface("models", surfaces)?.id).toBe("models");
  });

  // Asserted against a document whose first surface is deliberately not the
  // one a wrong answer would land on, and as an equality between two
  // observations rather than against a surface name. A document declares its
  // surfaces in whatever order it likes, so naming the winner records this
  // fixture's order rather than the contract. The form this replaces asserted
  // a result for the literal `"backend"` — a section id no document declares
  // — and would have passed for any unknown string at all.
  it("resolves a selection the document does not declare exactly as it resolves no selection", () => {
    const reordered: DashboardSettingsSurfaceView[] = [
      { id: "execution", title: "Execution", groups: [] },
      { id: "general", title: "General", groups: [] },
    ];

    expect(resolveSettingsSurface("no-such-surface", reordered)?.id).toBe(
      resolveSettingsSurface(null, reordered)?.id,
    );
  });

  it("has no frontend fallback catalog while backend metadata is unavailable", () => {
    expect(buildSettingsNavItems([])).toEqual([]);
    expect(resolveSettingsSurface("models", [])).toBeNull();
  });
});
