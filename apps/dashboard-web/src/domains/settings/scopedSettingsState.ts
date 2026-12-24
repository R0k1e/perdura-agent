import type {
  DashboardScopedSettingsDocumentView,
  ScopedSettingsPatch,
} from "@/generated/ui/schemas";
import type { ScopedSettingsTarget } from "@/domains/settings/scopedSettingsTarget";

export type DraftRecord = Record<string, unknown>;

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export function getByPath(source: DraftRecord, path: string): unknown {
  return path.split(".").reduce<unknown>((node, key) => {
    return isRecord(node) ? node[key] : undefined;
  }, source);
}

export function setByPath(source: DraftRecord, path: string, value: unknown): DraftRecord {
  const [head, ...rest] = path.split(".");
  if (rest.length === 0) {
    return { ...source, [head]: value };
  }
  const child = source[head];
  const childRecord = isRecord(child) ? child : {};
  return { ...source, [head]: setByPath(childRecord, rest.join("."), value) };
}

export function scopedSettingsDocumentMatchesTarget(document: DashboardScopedSettingsDocumentView, target: ScopedSettingsTarget): boolean {
  if (document.scope !== target.scope) return false;
  return target.scope === "instance" ? document.context_id == null && document.inference_id == null : document.context_id === target.contextId && (document.inference_id ?? null) === target.inferenceId;
}

export function buildScopedSettingsDraft(
  document: DashboardScopedSettingsDocumentView,
  fieldKeys: readonly string[],
): DraftRecord {
  let draft: DraftRecord = {};
  const visibleFields = new Set(fieldKeys);
  for (const field of document.fields) {
    if (!visibleFields.has(field.key)) {
      continue;
    }
    draft = setByPath(draft, field.key, field.local_value);
  }
  return draft;
}

export function buildScopedSettingsPatch(
  draft: DraftRecord,
  baseline: DraftRecord,
): ScopedSettingsPatch {
  const patch: ScopedSettingsPatch = {};

  const diagnosticsPatch: NonNullable<ScopedSettingsPatch["diagnostics"]> = {};
  for (const fieldName of ["trace_enabled", "evaluation_preset"] as const) {
    const path = `diagnostics.${fieldName}`;
    const draftValue = getByPath(draft, path);
    if (draftValue !== getByPath(baseline, path)) {
      if (typeof draftValue !== "boolean") throw new Error("Diagnostic flags require boolean values");
      diagnosticsPatch[fieldName] = draftValue;
    }
  }
  const retention = getByPath(draft, "diagnostics.retention_max_diagnostics");
  if (retention !== getByPath(baseline, "diagnostics.retention_max_diagnostics")) {
    if (typeof retention !== "number") throw new Error("Diagnostic retention requires a number");
    diagnosticsPatch.retention_max_diagnostics = retention;
  }
  if (Object.keys(diagnosticsPatch).length > 0) patch.diagnostics = diagnosticsPatch;

  const profilePatch: NonNullable<ScopedSettingsPatch["profile"]> = {};
  if (getByPath(draft, "profile.user_timezone") !== getByPath(baseline, "profile.user_timezone")) {
    profilePatch.user_timezone = getByPath(draft, "profile.user_timezone") as string | null;
  }
  if (Object.keys(profilePatch).length > 0) {
    patch.profile = profilePatch;
  }

  const notificationPatch: NonNullable<ScopedSettingsPatch["notifications"]> = {};
  for (const fieldName of [
    "interaction_popup_enabled",
    "interaction_sound_enabled",
  ] as const) {
    const path = `notifications.${fieldName}`;
    const draftValue = getByPath(draft, path);
    if (draftValue === getByPath(baseline, path)) {
      continue;
    }
    notificationPatch[fieldName] = draftValue === true;
  }
  if (Object.keys(notificationPatch).length > 0) {
    patch.notifications = notificationPatch;
  }

  if (
    getByPath(draft, "models.default_model_id") !==
    getByPath(baseline, "models.default_model_id")
  ) {
    patch.models = {
      default_model_id: getByPath(draft, "models.default_model_id") as string | null,
    };
  }

  const executionPatch: NonNullable<ScopedSettingsPatch["execution"]> = {};
  const scalarExecutionFields = [
    "temperature",
    "seed",
    "context_budget_measured_factor",
    "context_budget_estimated_factor",
    "code_context_keep_steps",
    "observation_window",
    "observation_window_ceiling",
  ] as const;
  for (const fieldName of scalarExecutionFields) {
    const path = `execution.${fieldName}`;
    const draftValue = getByPath(draft, path);
    const baselineValue = getByPath(baseline, path);
    if (draftValue === baselineValue) {
      continue;
    }
    executionPatch[fieldName] =
      typeof draftValue === "number" || draftValue === null ? draftValue : null;
  }
  for (const fieldName of ["subagents_enabled"] as const) {
    const path = `execution.${fieldName}`;
    const draftValue = getByPath(draft, path);
    if (draftValue === getByPath(baseline, path)) {
      continue;
    }
    if (typeof draftValue !== "boolean") {
      throw new Error("Subagent creation requires a boolean value");
    }
    executionPatch[fieldName] = draftValue;
  }

  const retryPaths = [
    "execution.retry.max_attempts",
    "execution.retry.wait_min",
    "execution.retry.wait_max",
    "execution.retry.wait_multiplier",
  ] as const;
  const retryChanged = retryPaths.some(
    (path) => getByPath(draft, path) !== getByPath(baseline, path),
  );
  if (retryChanged) {
    const retryDraft = getByPath(draft, "execution.retry");
    executionPatch.retry = isRecord(retryDraft)
      ? {
          max_attempts: Number(retryDraft.max_attempts),
          wait_min: Number(retryDraft.wait_min),
          wait_max: Number(retryDraft.wait_max),
          wait_multiplier: Number(retryDraft.wait_multiplier),
        }
      : null;
  }

  if (Object.keys(executionPatch).length > 0) {
    patch.execution = executionPatch;
  }

  return patch;
}

export function hasScopedSettingsPatch(patch: ScopedSettingsPatch): boolean {
  return Object.keys(patch).length > 0;
}
