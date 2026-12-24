import type {
  OwnerScopeKind,
  ConfigValueSource,
  ProviderDescriptor,
} from "@/generated/ui/schemas";
import type { ScopedSettingsTarget } from "@/domains/settings/scopedSettingsTarget";
import type { LocalizedSettingsDocument, LocalizedSettingsField } from "./settingsPresentation";
import { t } from "@/infra/i18n";
import {
  presentScopedValue,
  type ScopedValuePresentation,
} from "@/primitives/scopedValuePresentation";

export type ModelsFieldMetadataView = {
  protocol_details: ProviderDescriptor[];
};

/** How one scoped field's value reads, whichever scope owns it. */
export function presentScopedFieldValue(
  field: LocalizedSettingsField,
): ScopedValuePresentation {
  return presentScopedValue({
    effectiveValue: field.effective_value,
    inheritedFrom: field.inherited_from,
    localValue: field.local_value,
  });
}

/**
 * The default-model field carries the model ids the Instance registers so the
 * picker can offer them at every scope without re-fetching the Instance registry.
 */
export function availableModelIds(
  field: LocalizedSettingsField | null,
): string[] {
  const metadata = field?.metadata;
  if (!isRecord(metadata)) {
    return [];
  }
  const ids = metadata.available_model_ids;
  if (!Array.isArray(ids)) {
    return [];
  }
  return ids.filter((id): id is string => typeof id === "string");
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function findScopedField(
  document: LocalizedSettingsDocument,
  key: string,
): LocalizedSettingsField | null {
  return document.fields.find((field) => field.key === key) ?? null;
}

export function fieldEditableAtTarget(
  field: LocalizedSettingsField | null,
  target: ScopedSettingsTarget,
): boolean {
  if (field === null || (target.scope === "context" && target.inferenceId !== null)) {
    return false;
  }
  if (!field.editable) {
    return false;
  }
  return field.supported_scopes.includes(target.scope);
}

export function scopeSourceLabel(source: ConfigValueSource): string {
  return source === "builtin"
    ? t("settings.fieldMetadata.builtinDefaults")
    : t("settings.fieldMetadata.scopeSource", { source });
}

export function inheritedValueOptionLabel(field: LocalizedSettingsField): string {
  if (field.local_value !== null && field.local_value !== undefined) {
    return t("settings.fieldMetadata.setAtScope");
  }
  return presentScopedFieldValue(field).text;
}

export function ownerScopeResetOptionLabel(
  field: LocalizedSettingsField,
  scope: OwnerScopeKind,
): string {
  if (field.local_value === null || field.local_value === undefined) {
    return inheritedValueOptionLabel(field);
  }
  // The Instance has no parent, so clearing here returns to the builtin default —
  // which for the two fields the host answers for is whatever the host reports
  // now, not whatever it reported when this instance first ran.
  if (scope === "instance") {
    return t("settings.fieldMetadata.useBuiltinDefault");
  }
  return t("settings.fieldMetadata.inheritParent");
}
