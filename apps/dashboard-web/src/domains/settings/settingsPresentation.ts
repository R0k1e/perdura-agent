import type {
  DashboardScopedSettingsDocumentView,
  DashboardScopedSettingsFieldView,
  DashboardSettingsFieldKey,
  DashboardSettingsGroupId,
  DashboardSettingsGroupView,
  DashboardSettingsSurfaceId,
  DashboardSettingsSurfaceView,
} from "@/generated/ui/schemas";
import { t, type TranslationKey } from "@/infra/i18n";

export type LocalizedSettingsField = DashboardScopedSettingsFieldView & Readonly<{
  title: string;
  description: string;
}>;

export type LocalizedSettingsGroup = DashboardSettingsGroupView & Readonly<{
  title: string;
}>;

export type LocalizedSettingsSurface = Omit<DashboardSettingsSurfaceView, "groups"> & Readonly<{
  title: string;
  groups: LocalizedSettingsGroup[];
}>;

export type LocalizedSettingsDocument = Omit<
  DashboardScopedSettingsDocumentView,
  "fields" | "surfaces"
> & Readonly<{
  fields: LocalizedSettingsField[];
  surfaces: LocalizedSettingsSurface[];
}>;

// Each table is keyed by an identity enum the Runtime's settings contract
// declares (`perdura.contracts.dashboard.scopes`), so an identity without copy,
// or copy for an identity the Runtime does not declare, fails the typecheck.
const SURFACE_TITLE_KEYS: Readonly<Record<DashboardSettingsSurfaceId, TranslationKey>> = {
  general: "settings.builtIn.surfaces.general",
  permissions: "settings.builtIn.surfaces.permissions",
  connection: "settings.builtIn.surfaces.connection",
  execution: "settings.builtIn.surfaces.execution",
  models: "settings.builtIn.surfaces.models",
  secrets: "settings.builtIn.surfaces.secrets", // pragma: allowlist secret
  diagnostics: "personal.runtimeDiagnostics",
};

const GROUP_TITLE_KEYS: Readonly<Record<DashboardSettingsGroupId, TranslationKey>> = {
  "setup-entry": "settings.builtIn.groups.setupEntry",
  "product-updates": "settings.builtIn.groups.productUpdates",
  connections: "settings.builtIn.groups.connections",
  profile: "settings.builtIn.groups.profile",
  "notification-preferences": "settings.builtIn.groups.notificationPreferences",
  "diagnostics-capture": "settings.builtIn.groups.diagnosticsCapture",
  "system-paths": "settings.builtIn.groups.systemPaths",
  inference: "settings.builtIn.groups.inference",
  context: "settings.builtIn.groups.context",
  subagents: "settings.builtIn.groups.subagents",
  policy: "settings.builtIn.groups.policy",
  "default-model": "settings.builtIn.groups.defaultModel",
  "model-registry": "settings.builtIn.groups.modelRegistry",
  "add-secret": "settings.builtIn.groups.addSecret", // pragma: allowlist secret
  "stored-secrets": "settings.builtIn.groups.storedSecrets", // pragma: allowlist secret
};

const FIELD_COPY_KEYS: Readonly<
  Record<DashboardSettingsFieldKey, Readonly<{ title: TranslationKey; description: TranslationKey }>>
> = {
  "diagnostics.trace_enabled": {
    title: "settings.builtIn.fields.diagnosticsTraceEnabled.title",
    description: "settings.builtIn.fields.diagnosticsTraceEnabled.description",
  },
  "diagnostics.retention_max_traces": {
    title: "settings.builtIn.fields.diagnosticsRetentionMaxTraces.title",
    description: "settings.builtIn.fields.diagnosticsRetentionMaxTraces.description",
  },
  "diagnostics.retention_max_diagnostics": {
    title: "settings.builtIn.fields.diagnosticsRetentionMaxDiagnostics.title",
    description: "settings.builtIn.fields.diagnosticsRetentionMaxDiagnostics.description",
  },
  "diagnostics.evaluation_preset": {
    title: "settings.builtIn.fields.diagnosticsEvaluationPreset.title",
    description: "settings.builtIn.fields.diagnosticsEvaluationPreset.description",
  },
  "profile.user_timezone": {
    title: "settings.builtIn.fields.userTimezone.title",
    description: "settings.builtIn.fields.userTimezone.description",
  },
  "notifications.interaction_popup_enabled": {
    title: "settings.builtIn.fields.interactionPopup.title",
    description: "settings.builtIn.fields.interactionPopup.description",
  },
  "notifications.interaction_sound_enabled": {
    title: "settings.builtIn.fields.interactionSound.title",
    description: "settings.builtIn.fields.interactionSound.description",
  },
  "models.default_model_id": {
    title: "settings.builtIn.fields.defaultModel.title",
    description: "settings.builtIn.fields.defaultModel.description",
  },
  "models.models": {
    title: "settings.builtIn.fields.modelRegistry.title",
    description: "settings.builtIn.fields.modelRegistry.description",
  },
  "execution.temperature": {
    title: "settings.builtIn.fields.temperature.title",
    description: "settings.builtIn.fields.temperature.description",
  },
  "execution.seed": {
    title: "settings.builtIn.fields.seed.title",
    description: "settings.builtIn.fields.seed.description",
  },
  "execution.context_budget_measured_factor": {
    title: "settings.builtIn.fields.contextBudgetMeasuredFactor.title",
    description: "settings.builtIn.fields.contextBudgetMeasuredFactor.description",
  },
  "execution.context_budget_estimated_factor": {
    title: "settings.builtIn.fields.contextBudgetEstimatedFactor.title",
    description: "settings.builtIn.fields.contextBudgetEstimatedFactor.description",
  },
  "execution.observation_window": {
    title: "settings.builtIn.fields.observationWindow.title",
    description: "settings.builtIn.fields.observationWindow.description",
  },
  "execution.observation_window_ceiling": {
    title: "settings.builtIn.fields.observationWindowCeiling.title",
    description: "settings.builtIn.fields.observationWindowCeiling.description",
  },
  "execution.retry": {
    title: "settings.builtIn.fields.retryPolicy.title",
    description: "settings.builtIn.fields.retryPolicy.description",
  },
  "execution.sandbox": {
    title: "settings.builtIn.fields.sandbox.title",
    description: "settings.builtIn.fields.sandbox.description",
  },
  "execution.approval": {
    title: "settings.builtIn.fields.approval.title",
    description: "settings.builtIn.fields.approval.description",
  },
  "execution.network": {
    title: "settings.builtIn.fields.network.title",
    description: "settings.builtIn.fields.network.description",
  },
  "execution.subagents_enabled": {
    title: "settings.builtIn.fields.subagentsEnabled.title",
    description: "settings.builtIn.fields.subagentsEnabled.description",
  },
  "execution.always_allow": {
    title: "settings.builtIn.fields.alwaysAllow.title",
    description: "settings.builtIn.fields.alwaysAllow.description",
  },
  "secrets.locators": {
    title: "settings.builtIn.fields.secretLocators.title",
    description: "settings.builtIn.fields.secretLocators.description",
  },
  "system.repo_root": {
    title: "settings.builtIn.fields.repoRoot.title",
    description: "settings.builtIn.fields.repoRoot.description",
  },
  "system.instance_dir": {
    title: "settings.builtIn.fields.instanceDirectory.title",
    description: "settings.builtIn.fields.instanceDirectory.description",
  },
  "system.config_path": {
    title: "settings.builtIn.fields.configPath.title",
    description: "settings.builtIn.fields.configPath.description",
  },
};

const INSTANCE_FIELD_COPY_KEYS: Partial<
  Record<DashboardSettingsFieldKey, Readonly<{ title: TranslationKey; description: TranslationKey }>>
> = {};

export function localizeSettingsDocument(
  document: DashboardScopedSettingsDocumentView,
): LocalizedSettingsDocument {
  const fields = document.fields.map((field) => {
    const keys = (document.scope === "instance" ? INSTANCE_FIELD_COPY_KEYS[field.key] : undefined) ?? FIELD_COPY_KEYS[field.key];
    return { ...field, title: t(keys.title), description: t(keys.description) };
  });
  const surfaces = document.surfaces.map((surface) => ({
    ...surface,
    title: t(SURFACE_TITLE_KEYS[surface.id]),
    groups: surface.groups.map((group) => ({
      ...group,
      title: t(GROUP_TITLE_KEYS[group.id]),
    })),
  }));
  return { ...document, fields, surfaces };
}
