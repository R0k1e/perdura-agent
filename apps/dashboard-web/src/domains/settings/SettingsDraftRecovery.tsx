import { Row } from "@/primitives/StyleUtilities";
import { mergePatches } from "./scopedSettingsSaveQueue";
import { createContext, useContext, useState, type ReactNode } from "react";
import type { DashboardScopedSettingsDocumentView, ScopedSettingsPatch } from "@/generated/ui/schemas";
import { FailureNote } from "@/infra/platform/failurePresentation";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";

export const SettingsDraftRecoveryContext = createContext<{
  retry: (patch: ScopedSettingsPatch) => Promise<void>;
  reload: () => Promise<DashboardScopedSettingsDocumentView>;
} | null>(null);

export function useSettingsDraftRecovery() { return useContext(SettingsDraftRecoveryContext); }

export function SettingsDraftRecovery({ failure, holdsDraft = true, onRetry, onReload }: { failure: unknown; holdsDraft?: boolean; onRetry: () => Promise<void>; onReload: () => Promise<void> }) {
  const [busy, setBusy] = useState(false);
  if (failure === null) return null;
  async function recover(action: () => Promise<void>) {
    setBusy(true);
    try { await action(); } finally { setBusy(false); }
  }
  return <div role="alert"><FailureNote failure={failure} /><Row align="center" gap="normal" className="settings-actions settings-actions-start">
    <Button disabled={busy} onClick={() => { void recover(onRetry); }}>{t("settings.scopedSection.retrySave")}</Button>
    <Button disabled={busy} onClick={() => { void recover(onReload); }}>{t(holdsDraft ? "settings.scopedSection.reloadSettings" : "settings.scopedSection.reloadStoredSettings")}</Button>
  </Row></div>;
}

/**
 * Saves a control that holds no draft: it shows the stored value, so a failed
 * change leaves it there and the note states the failure. The next change is a
 * new attempt, sent past the failure the save queue holds.
 */
export function useImmediateSettingsSave(
  onSave: (patch: ScopedSettingsPatch) => Promise<void> | void,
  onFailure?: (failure: unknown) => void,
): { save: (patch: ScopedSettingsPatch) => void; note: ReactNode } {
  const recovery = useSettingsDraftRecovery();
  const [failed, setFailed] = useState<{ patch: ScopedSettingsPatch; failure: unknown } | null>(null);
  async function attempt(patch: ScopedSettingsPatch) {
    const send = failed === null ? onSave : recovery?.retry ?? onSave;
    try {
      await send(patch);
      setFailed(null);
    } catch (failure) {
      onFailure?.(failure);
      // A change queued behind the failed one is refused with it; a retry sends both.
      setFailed((current) => ({ patch: current !== null && current.failure === failure ? mergePatches(current.patch, patch) : patch, failure }));
    }
  }
  async function reload() {
    try {
      await recovery?.reload();
      setFailed(null);
    } catch (failure) {
      setFailed((current) => current === null ? null : { ...current, failure });
    }
  }
  return {
    save: (patch) => { void attempt(patch); },
    note: failed === null ? null : <SettingsDraftRecovery failure={failed.failure} holdsDraft={false} onRetry={() => attempt(failed.patch)} onReload={reload} />,
  };
}
