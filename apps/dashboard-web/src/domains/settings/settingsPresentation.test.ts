import { describe, expect, it } from "vitest";
import {
  DashboardSettingsFieldKey,
  DashboardSettingsGroupId,
  DashboardSettingsSurfaceId,
  type DashboardScopedSettingsDocumentView,
} from "@/generated/ui/schemas";
import { localizeSettingsDocument } from "./settingsPresentation";

// Every identity the Runtime's settings contract declares, read from the
// generated schema rather than listed again here.
const everyIdentityDocument: DashboardScopedSettingsDocumentView = {
  scope: "instance",
  context_id: null,
  inference_id: null,
  revision: null,
  lineage: [],
  read_only: false,
  surfaces: DashboardSettingsSurfaceId.options.map((surfaceId) => ({
    id: surfaceId,
    groups: DashboardSettingsGroupId.options.map((groupId) => ({
      id: groupId,
      kind: "scoped-fields",
      field_keys: [],
    })),
  })),
  fields: DashboardSettingsFieldKey.options.map((key) => ({
    key,
    section: key.split(".")[0],
    control_kind: "number",
    editable: true,
    secret: false,
    supported_scopes: ["instance"],
    local_value: null,
    effective_value: 1,
    inherited_from: "builtin",
  })),
};

describe("localizeSettingsDocument", () => {
  it("presents every settings identity the Runtime contract declares", () => {
    const localized = localizeSettingsDocument(everyIdentityDocument);

    expect(localized.fields.map((field) => field.key)).toEqual(
      DashboardSettingsFieldKey.options,
    );
    for (const field of localized.fields) {
      expect(field.title.length, field.key).toBeGreaterThan(0);
    }
    for (const surface of localized.surfaces) {
      expect(surface.title.length, surface.id).toBeGreaterThan(0);
      for (const group of surface.groups) {
        expect(group.title.length, group.id).toBeGreaterThan(0);
      }
    }
  });
});
