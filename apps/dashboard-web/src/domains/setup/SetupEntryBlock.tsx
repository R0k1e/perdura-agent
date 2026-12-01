import { useWorkspaceShellStore } from "@/app/workspaceShellStore";
import { t } from "@/infra/i18n/t";
import { Button } from "@/primitives/Button";
import { SettingsRow } from "@/primitives/settingsDisplay";

/**
 * A way back into the first-run flow, nothing more. Setup progress belongs to
 * the overlay and the route gate; reporting it here would only add copy the
 * operator cannot act on.
 */
export function SetupEntryBlock({
  anchorId,
}: {
  anchorId: string;
}) {
  const shell = useWorkspaceShellStore();

  return (
    <SettingsRow anchorId={anchorId} className="setting-row setting-row--field" label={t("setup.setupEntryBlock.rowLabel")}>
      <Button onClick={() => shell.setSetupOverlayOpen(true)} variant="secondary">
        {t("setup.setupEntryBlock.reopenButton")}
      </Button>
    </SettingsRow>
  );
}
