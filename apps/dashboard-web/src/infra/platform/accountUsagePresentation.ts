import type { AccountUsageWindow, DashboardRuntimeAccountUsageView } from "@/generated/ui/schemas";
import { t } from "@/infra/i18n/t";
import { CapacityMeterTone } from "@/primitives/CapacityMeter";
import { formatRelativeInstant } from "@/primitives/timeFormat";

type AccountUsageWindowView = {
  label: string;
  remainingPercent: number | null;
  usedPercent: number | null;
  resetDetail: string | null;
  tone: CapacityMeterTone;
};

/**
 * One display row per structured `DashboardRuntimeAccountUsageView.windows`
 * entry -- the real `used_percent`/`reset_at` numbers a provider reported,
 * read directly rather than reconstructed by parsing the parallel `lines`
 * prose.
 */
export function accountUsageWindowViews(usage: DashboardRuntimeAccountUsageView, alertThresholdPercent?: number): AccountUsageWindowView[] {
  return (usage.windows ?? []).map(window => accountUsageWindowView(window, alertThresholdPercent));
}

function accountUsageWindowView(window: AccountUsageWindow, alertThresholdPercent: number | undefined): AccountUsageWindowView {
  const usedPercent = window.used_percent ?? null;
  if (usedPercent === null) {
    return {
      label: accountUsageLabel(window.label),
      remainingPercent: null,
      usedPercent: null,
      resetDetail: accountUsageWindowResetDetail(window),
      tone: CapacityMeterTone.Neutral,
    };
  }
  const remainingPercent = Math.max(0, Math.round(100 - usedPercent));
  return {
    label: accountUsageLabel(window.label),
    remainingPercent,
    usedPercent: Math.max(0, Math.round(usedPercent)),
    resetDetail: accountUsageWindowResetDetail(window),
    tone: alertThresholdPercent === undefined
      ? usageToneFromRemainingPercent(remainingPercent)
      : usedPercent >= alertThresholdPercent ? CapacityMeterTone.Warn : CapacityMeterTone.Ok,
  };
}

/** A real `reset_at` instant outranks a provider's free-form `detail` note --
 * matching `render_account_usage_lines`' own precedence -- and is rendered
 * through this codebase's one relative-time authority rather than the
 * backend's own compact-timestamp text. */
function accountUsageWindowResetDetail(window: AccountUsageWindow): string | null {
  if (window.reset_at !== null && window.reset_at !== undefined) {
    return t("settings.modelsSection.accountUsage.resetsRelativeTemplate", {
      instant: formatRelativeInstant(window.reset_at),
    });
  }
  return window.detail ?? null;
}

function usageToneFromRemainingPercent(remainingPercent: number): CapacityMeterTone {
  if (remainingPercent >= 60) {
    return CapacityMeterTone.Ok;
  }
  if (remainingPercent >= 30) {
    return CapacityMeterTone.Warn;
  }
  return CapacityMeterTone.Danger;
}

export function accountUsageLabel(label: string | undefined): string {
  switch (label) {
    case "Unavailable": return t("settings.modelsSection.accountUsage.unavailable");
    case "Account limits": return t("settings.modelsSection.accountUsage.limits");
    case undefined:
    case "Account usage": return t("settings.modelsSection.accountUsage.usage");
    case "Session": return t("settings.modelsSection.accountUsage.session");
    case "Weekly": return t("settings.modelsSection.accountUsage.weekly");
    case "Weekly (Opus)": return t("settings.modelsSection.accountUsage.weeklyOpus");
    case "Weekly (Sonnet)": return t("settings.modelsSection.accountUsage.weeklySonnet");
    case "Credits balance": return t("settings.modelsSection.accountUsage.credits");
    default: return label;
  }
}
