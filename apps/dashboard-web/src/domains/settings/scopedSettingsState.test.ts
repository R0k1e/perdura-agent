import { describe, expect, it } from "vitest";
import {
  buildScopedSettingsDraft,
  buildScopedSettingsPatch,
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

describe("buildScopedSettingsPatch", () => {
  it("produces a scoped patch from changed local values only", () => {
    const baseline = buildScopedSettingsDraft(document, [
      "profile.user_timezone",
      "execution.seed",
    ]);
    const draft = {
      ...baseline,
      profile: { user_timezone: "America/New_York" },
      execution: {
        ...((baseline.execution as Record<string, unknown>) ?? {}),
        temperature: 0.6,
        retry: {
          max_attempts: 5,
          wait_min: 2,
          wait_max: 30,
          wait_multiplier: 3,
        },
      },
    };

    expect(buildScopedSettingsPatch(draft, baseline)).toEqual({
      profile: {
        user_timezone: "America/New_York",
      },
      execution: {
        temperature: 0.6,
        retry: {
          max_attempts: 5,
          wait_min: 2,
          wait_max: 30,
          wait_multiplier: 3,
        },
      },
    });
  });

  it("writes a changed observation window ceiling into the execution patch", () => {
    const baseline = { execution: { observation_window: 10, observation_window_ceiling: 40 } };
    const draft = { execution: { observation_window: 10, observation_window_ceiling: 60 } };

    expect(buildScopedSettingsPatch(draft, baseline)).toEqual({
      execution: { observation_window_ceiling: 60 },
    });
  });

  it("writes a changed subagent creation boolean into the execution patch", () => {
    const baseline = { execution: { subagents_enabled: true } };
    const draft = { execution: { subagents_enabled: false } };

    expect(buildScopedSettingsPatch(draft, baseline)).toEqual({
      execution: { subagents_enabled: false },
    });
  });

  it("writes notification preferences into the backend settings patch", () => {
    const baseline = {
      notifications: {
        interaction_popup_enabled: false,
        interaction_sound_enabled: false,
      },
    };
    const draft = {
      notifications: {
        interaction_popup_enabled: true,
        interaction_sound_enabled: true,
      },
    };

    expect(buildScopedSettingsPatch(draft, baseline)).toEqual({
      notifications: {
        interaction_popup_enabled: true,
        interaction_sound_enabled: true,
      },
    });
  });
});

it("builds native diagnostic patches from boolean and number controls", () => {
  expect(buildScopedSettingsPatch(
    { diagnostics: { trace_enabled: true, retention_max_diagnostics: 900, evaluation_preset: true } },
    { diagnostics: { trace_enabled: false, retention_max_diagnostics: 500, evaluation_preset: false } },
  )).toEqual({ diagnostics: { trace_enabled: true, retention_max_diagnostics: 900, evaluation_preset: true } });
});
