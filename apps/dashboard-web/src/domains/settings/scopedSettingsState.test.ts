import { describe, expect, it } from "vitest";
import {
  buildScopedSettingsDraft,
  scopedSettingsPatch,
  scopedSettingsDocumentMatchesTarget,
} from "./scopedSettingsState";
import type { DashboardScopedSettingsDocumentView } from "@/generated/ui/schemas";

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
      groups: [{ id: "profile", kind: "scoped-fields", field_keys: ["profile.user_timezone"] }],
    },
    {
      id: "execution",
      groups: [{ id: "inference", kind: "scoped-fields", field_keys: ["execution.temperature", "execution.retry"] }],
    },
  ],
  fields: [
    {
      key: "profile.user_timezone",
      section: "profile",
      control_kind: "timezone",
      editable: true,
      secret: false,
      supported_scopes: ["instance", "context"],
      local_value: null,
      effective_value: "Asia/Shanghai",
      inherited_from: "instance",
    },
    {
      key: "execution.temperature",
      section: "execution",
      control_kind: "number",
      editable: true,
      secret: false,
      supported_scopes: ["instance", "context"],
      local_value: 0.2,
      effective_value: 0.2,
      inherited_from: "instance",
    },
    {
      key: "execution.retry",
      section: "execution",
      control_kind: "retry",
      editable: true,
      secret: false,
      supported_scopes: ["instance", "context"],
      local_value: null,
      effective_value: {
        max_attempts: 3,
        wait_min: 1,
        wait_max: 60,
        wait_multiplier: 2,
      },
      inherited_from: "instance",
    },
  ],
};

describe("native Settings document ownership", () => {
  it("matches the exact live or frozen owner and refuses another execution", () => {
    const owner = { ...document, scope: "context" as const, context_id: "work", inference_id: "run-a", revision: 7, read_only: true };
    expect(scopedSettingsDocumentMatchesTarget(owner, { scope: "context", contextId: "work", inferenceId: "run-a" })).toBe(true);
    expect(scopedSettingsDocumentMatchesTarget(owner, { scope: "context", contextId: "work", inferenceId: "run-b" })).toBe(false);
    expect(scopedSettingsDocumentMatchesTarget(owner, { scope: "instance" })).toBe(false);
  });
});

describe("scopedSettingsPatch", () => {
  it("states the edited keys of every kind and nothing else", () => {
    const draft = {
      ...buildScopedSettingsDraft(document, ["profile.user_timezone", "execution.temperature"]),
      diagnostics: { trace_enabled: true, retention_max_diagnostics: 900 },
      execution: { temperature: 0.2, observation_window_ceiling: 60, subagents_enabled: false, seed: null },
      notifications: { interaction_popup_enabled: true },
    };

    expect(scopedSettingsPatch(draft, [
      "profile.user_timezone",
      "execution.observation_window_ceiling",
      "execution.subagents_enabled",
      "execution.seed",
      "diagnostics.retention_max_diagnostics",
      "notifications.interaction_popup_enabled",
    ])).toEqual({
      diagnostics: { retention_max_diagnostics: 900 },
      execution: { observation_window_ceiling: 60, seed: null, subagents_enabled: false },
      notifications: { interaction_popup_enabled: true },
      profile: { user_timezone: null },
    });
  });
});
