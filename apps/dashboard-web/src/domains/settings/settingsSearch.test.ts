import { describe, expect, it } from "vitest";
import type { LocalizedSettingsDocument as DashboardScopedSettingsDocumentView } from "./settingsPresentation";
import {
  buildSettingsSearchTargets,
  filterSettingsSearchTargets,
} from "./settingsSearch";

const document: DashboardScopedSettingsDocumentView = {
  scope: "instance",
  context_id: null,
  inference_id: null,
  revision: null,
  lineage: [],
  read_only: false,
  surfaces: [
    {
      id: "general",
      title: "General",
      groups: [
        {
          id: "profile",
          title: "Profile",
          kind: "scoped-fields",
          field_keys: ["profile.user_timezone"],
        },
        {
          id: "connections",
          title: "Connections",
          kind: "connections",
          field_keys: [],
        },
      ],
    },
  ],
  fields: [
    {
      key: "profile.user_timezone",
      section: "profile",
      title: "User timezone",
      description: "Private description needle-description",
      control_kind: "timezone",
      editable: true,
      secret: false,
      supported_scopes: ["instance", "context"],
      metadata: null,
      local_value: "needle-value",
      effective_value: "needle-value",
      inherited_from: "instance",
    },
  ],
};

describe("settings hierarchical search", () => {
  it("indexes surfaces, group headings, field titles, and config keys in document order", () => {
    const targets = buildSettingsSearchTargets(document);

    expect(targets.map((target) => target.label)).toEqual([
      "General",
      "Profile",
      "User timezone",
      "Connections",
    ]);
    expect(filterSettingsSearchTargets(targets, "CONNECTIONS")[0]).toMatchObject({
      surfaceId: "general",
      groupId: "connections",
      anchorId: "settings-group-connections",
    });
    expect(filterSettingsSearchTargets(targets, "profile.user_timezone")[0]).toMatchObject({
      label: "User timezone",
      anchorId: "settings-field-profile.user_timezone",
    });
  });

  it("does not index descriptions or live values", () => {
    const targets = buildSettingsSearchTargets(document);

    expect(filterSettingsSearchTargets(targets, "needle-description")).toEqual([]);
    expect(filterSettingsSearchTargets(targets, "needle-value")).toEqual([]);
  });

  it("returns the unfiltered target order for an empty query", () => {
    const targets = buildSettingsSearchTargets(document);
    expect(filterSettingsSearchTargets(targets, "   ")).toBe(targets);
  });
});
