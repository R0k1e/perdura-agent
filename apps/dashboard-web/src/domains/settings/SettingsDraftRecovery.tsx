import { Row } from "@/primitives/StyleUtilities";
import { createContext, useContext, useState } from "react";
import type { DashboardScopedSettingsDocumentView, ScopedSettingsPatch } from "@/generated/ui/schemas";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";

export const SettingsDraftRecoveryContext = createContext<{
  retry: (patch: ScopedSettingsPatch) => Promise<void>;
  reload: () => Promise<DashboardScopedSettingsDocumentView>;
} | null>(null);

export function useSettingsDraftRecovery() { return useContext(SettingsDraftRecoveryContext); }

export function SettingsDraftRecovery({ failure, onRetry, onReload }: { failure: unknown; onRetry: () => Promise<void>; onReload: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  if (failure === null) return null;
  async function recover(action: () => Promise<void>) {
    setBusy(true);
    try { await action(); } finally { setBusy(false); }
  }
  return <div role="alert"><FailureNote failure={failure} /><Row align="center" gap="normal" className="settings-actions settings-actions-start">
    <Button disabled={busy} onClick={() => { void recover(onRetry); }}>{t("settings.scopedSection.retrySave")}</Button>
    <Button disabled={busy} onClick={() => { void recover(onReload); }}>{t("settings.scopedSection.reloadSettings")}</Button>
  </Row></div>;
}
