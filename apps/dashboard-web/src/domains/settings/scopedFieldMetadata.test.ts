import { describe, expect, it } from "vitest";
import type {
  LocalizedSettingsDocument as DashboardScopedSettingsDocumentView,
  LocalizedSettingsField as DashboardScopedSettingsFieldView,
} from "./settingsPresentation";
import type { ScopedSettingsTarget } from "@/domains/settings/scopedSettingsTarget";
import {
  fieldEditableAtTarget,
  findScopedField,
  inheritedValueOptionLabel,
  ownerScopeResetOptionLabel,
  scopeSourceLabel,
} from "./scopedFieldMetadata";

function buildField(
  overrides: Partial<DashboardScopedSettingsFieldView> & Pick<DashboardScopedSettingsFieldView, "key">,
): DashboardScopedSettingsFieldView {
  return {
    key: overrides.key,
    section: overrides.section ?? "models",
    title: overrides.title ?? overrides.key,
    description: overrides.description ?? `${overrides.key} description`,
    control_kind: overrides.control_kind ?? "text",
    editable: overrides.editable ?? true,
    secret: overrides.secret ?? false,
    supported_scopes: overrides.supported_scopes ?? ["instance"],
    local_value: overrides.local_value ?? null,
    effective_value: overrides.effective_value ?? null,
    inherited_from: overrides.inherited_from ?? "builtin",
    origin: overrides.origin ?? null,
  };
}

function buildDocument(fields: readonly DashboardScopedSettingsFieldView[]): DashboardScopedSettingsDocumentView {
  return {
    scope: "context",
    context_id: "context-123",
    inference_id: null,
    revision: 7,
    lineage: [],
    read_only: false,
    surfaces: [{
      id: "models",
      title: "Models",
      groups: [
        { id: "default-model", title: "Default model", kind: "default-model", field_keys: ["models.default_model_id"] },
        { id: "model-registry", title: "Model registry", kind: "model-registry", field_keys: ["models.models"] },
      ],
    }],
    fields: [...fields],
  };
}

describe("findScopedField", () => {
  it("returns null when a field is absent from the current scoped document", () => {
    const document = buildDocument([
      buildField({
        key: "models.default_model_id",
        supported_scopes: ["instance", "context"],
      }),
    ]);

    expect(findScopedField(document, "models.models")).toBeNull();
  });
});

describe("fieldEditableAtTarget", () => {
  it("uses backend-declared supported scopes instead of assuming Instance-only editability", () => {
    const contextTarget: ScopedSettingsTarget = { scope: "context", contextId: "context-123", inferenceId: null };
    const frozenRunTarget: ScopedSettingsTarget = {
      scope: "context",
      contextId: "context-123",
      inferenceId: "run-123",
    };
    const defaultField = buildField({
      key: "models.default_model_id",
      supported_scopes: ["instance", "context"],
    });
    const registryField = buildField({
      key: "models.models",
      supported_scopes: ["instance"],
    });

    expect(fieldEditableAtTarget(defaultField, contextTarget)).toBe(true);
    expect(fieldEditableAtTarget(defaultField, frozenRunTarget)).toBe(false);
    expect(fieldEditableAtTarget(registryField, contextTarget)).toBe(false);
    expect(fieldEditableAtTarget(registryField, frozenRunTarget)).toBe(false);
  });
});

describe("scopeSourceLabel", () => {
  it("normalizes builtin and scoped source labels in one place", () => {
    expect(scopeSourceLabel("builtin")).toBe("builtin defaults");
    expect(scopeSourceLabel("context")).toBe("context scope");
  });
});

// The setting the host answers for, with the display form its stored value
// has. A zone name is already its own display form.
const hostSuppliedFields = [
  {
    controlKind: "timezone",
    display: "Asia/Shanghai",
    key: "profile.user_timezone",
    value: "Asia/Shanghai",
  },
] as const;

describe("inheritedValueOptionLabel", () => {
  it("includes the effective inherited value for owner-scoped selectors", () => {
    const field = buildField({
      key: "models.default_model_id",
      effective_value: "gpt-5",
      inherited_from: "instance",
      local_value: null,
    });

    expect(inheritedValueOptionLabel(field)).toBe("gpt-5 (inherit)");
  });

  it.each(hostSuppliedFields)(
    "names the inherited value of $key the way the control names it",
    ({ controlKind, display, key, value }) => {
      const field = buildField({
        control_kind: controlKind,
        effective_value: value,
        inherited_from: "builtin",
        key,
        local_value: null,
      });

      expect(inheritedValueOptionLabel(field)).toBe(`${display} (default)`);
    },
  );
});

describe("ownerScopeResetOptionLabel", () => {
  // One function answers "what does clearing this scope give me?" for every
  // control kind. It used to be two, and the per-field copy answered Instance
  // with the name of a source instead of a value.
  it.each(hostSuppliedFields)(
    "offers the builtin default at Instance scope when $key is set there",
    ({ controlKind, key, value }) => {
      const field = buildField({
        control_kind: controlKind,
        effective_value: value,
        inherited_from: "instance",
        key,
        local_value: value,
      });

      expect(ownerScopeResetOptionLabel(field, "instance")).toBe(
        "Use the builtin default",
      );
    },
  );

  it("states the resolved value of the host-supplied field at every scope", () => {
    const scopes = ["instance", "context"] as const;
    for (const scope of scopes) {
      for (const { controlKind, display, key, value } of hostSuppliedFields) {
        const field = buildField({
          control_kind: controlKind,
          effective_value: value,
          inherited_from: "builtin",
          key,
          local_value: null,
        });

        expect(
          ownerScopeResetOptionLabel(field, scope),
          `${key} at ${scope} scope`,
        ).toBe(`${display} (default)`);
      }
    }
  });
});
